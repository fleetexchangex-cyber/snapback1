"""Polymarket war-market watcher (forward test, FYI only).

Research (tracker Research log rows 16-20): before US military strikes, clusters of brand-new or
long-dormant Polymarket wallets bet "yes" on the strike market, sometimes 1-2 days early. Single
suspicious bets are common and mean little; only several signals together stood out (about 3x chance,
3 hits in 18 surprise events, ~5% false alarms, and some alarms were early on timing).

Every ~30 minutes this checks open Polymarket markets on US military action and sends a silent FYI
when 2+ of these fire in the last 24 hours:
  S1 surge:   8+ fresh-or-sleeper "yes" wallets ($200+), and 3x their daily average of the 6 days before
  S2 big bet: a fresh-or-sleeper wallet bet $2,000+ on "yes" at an average 20c or less
  S3 cluster: 3+ brand-new wallets created within 6 hours of each other, each betting $500+ on "yes"
fresh   = first Polymarket activity under 7 days before its bet, and 80%+ of its bets on this country
sleeper = 14+ days old, 30 or fewer past actions, none in the 14 days before its bet
Markets already pricing escalation above 60% (up to 90%) need a 5x surge AND a new-wallet cluster, and are labelled.
"""
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import snapback as sb

STATE = Path("pm_state.json")
DATA = "https://data-api.polymarket.com/v2"
GAMMA = "https://gamma-api.polymarket.com"
H = {"User-Agent": "Mozilla/5.0 (snapback watcher)"}
D = 86400
RUN_EVERY_MIN = 28
SEARCHES = ["US strike", "US military action", "strikes on", "invade", "invasion", "military engagement",
            "US troops", "attack", "ceasefire", "Cuba", "Iran", "Venezuela", "Mexico", "Colombia", "Greenland",
            "North Korea", "China Taiwan"]
WAR = re.compile(r"\b(strikes?|military action|military engagement|invade|invasion|troops|attack|bomb|"
                 r"airstrike|ground operation)\b", re.I)
USA = re.compile(r"(\bus\b|u\.s\.|\bunited states\b|\bamerica|\btrump\b|\bpentagon\b)", re.I)
SKIP = re.compile(r"\b(say|tweet|post|mention|nba|nfl|vs\.?)\b", re.I)
EXPOSED = "LMT, NOC, RTX, GD (defence); XOM, CVX, USO (oil); DAL, UAL, CCL (travel)"


def get(url, params=None):
    for i in range(4):
        try:
            r = requests.get(url, params=params, headers=H, timeout=30)
            if r.status_code == 429:
                time.sleep(5 * (i + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception:
            time.sleep(2 * (i + 1))
    return None


def find_markets():
    seen = {}
    for q in SEARCHES:
        d = get(f"{GAMMA}/public-search", {"q": q, "limit_per_type": 20, "events_status": "active"}) or {}
        for e in d.get("events", []):
            for m in e.get("markets", []):
                ques = m.get("question") or ""
                if m.get("closed") or not m.get("active", True) or SKIP.search(ques):
                    continue
                inverse = bool(re.search(r"ceasefire|truce", ques, re.I))   # 'No' = fighting resumes
                if not ((WAR.search(ques) or inverse) and USA.search(ques)):
                    continue
                try:
                    oc = json.loads(m["outcomes"])
                    yes = float(json.loads(m["outcomePrices"])[oc.index("No" if inverse else "Yes")])
                except Exception:
                    continue
                if float(m.get("volume") or 0) < 100_000 or not 0.01 <= yes <= 0.9:
                    continue
                seen[m["conditionId"]] = {"q": ques, "yes": yes, "slug": e.get("slug", ""), "side": "No" if inverse else "Yes"}
    return seen


def topic_words(q):
    stop = {"x", "ceasefire", "effective", "continues", "through", "will", "the", "us", "u.s.", "united", "states", "strike", "strikes", "military", "action", "by",
            "before", "against", "on", "in", "invade", "invasion", "troops", "attack", "engagement", "trump"}
    return [w.lower() for w in re.findall(r"[A-Z][a-z]{2,}", q) if w.lower() not in stop][:3] or ["xx"]


def trades(cond, since):
    rows, cur = [], None
    for _ in range(30):
        d = get(f"{DATA}/trades", {"condition": cond, "limit": 1000, **({"cursor": cur} if cur else {})})
        if not d:
            break
        b = d.get("data", [])
        rows += b
        cur = (d.get("pagination") or {}).get("next_cursor")
        if not b or not cur or b[-1]["timestamp"] < since:
            break
    return [r for r in rows if r["timestamp"] >= since]


def wallet(w, before, cache):
    key = f"{w}|{before // 3600}"
    if key in cache:
        return cache[key]
    d = get(f"{DATA}/activity", {"user": w, "end": before - 1, "limit": 100})
    if d is None:
        return None
    a = d.get("data", [])
    ts = [x["timestamp"] for x in a]
    info = {"n": len(a), "more": bool((d.get("pagination") or {}).get("has_more")),
            "first": min(ts) if ts else None, "last": max(ts) if ts else None,
            "titles": [(x.get("title") or "")[:60].lower() for x in a if x.get("type") == "TRADE"][:100],
            "t": int(time.time())}
    cache[key] = info
    return info


def classify(info, bet, kws):
    if info is None:
        return None
    if info["first"] is None or (not info["more"] and info["first"] >= bet - 7 * D):
        tl = info["titles"]
        focused = (not tl) or sum(any(k in s for k in kws) for s in tl) / len(tl) >= 0.8
        return "fresh" if focused else None
    if not info["more"] and info["n"] <= 30 and info["first"] < bet - 14 * D and \
            (info["last"] is None or info["last"] < bet - 14 * D):
        return "sleeper"
    return None


def check(cond, m, cache, now):
    kws = topic_words(m["q"])
    rows = trades(cond, now - 7 * D)
    bets = {}
    for r in rows:
        want = m["side"]
        other = "No" if want == "Yes" else "Yes"
        yb = (r["side"] == "BUY" and r["outcome"] == want) or (r["side"] == "SELL" and r["outcome"] == other)
        if not yb:
            continue
        yp = r["price"] if r["outcome"] == want else 1 - r["price"]
        b = bets.setdefault(r["proxy_wallet"], {"usd": 0.0, "t": r["timestamp"], "px": []})
        b["usd"] += r["size"] * r["price"]
        b["t"] = min(b["t"], r["timestamp"])
        b["px"].append(yp)
    daily = [0] * 7
    s2, newborn, recent = [], [], []
    for w, b in bets.items():
        if b["usd"] < 200:
            continue
        kind = classify(wallet(w, b["t"], cache), b["t"], kws)
        if not kind:
            continue
        day = int((now - b["t"]) // D)
        if day < 7:
            daily[day] += 1
        if day == 0:
            avg = sum(b["px"]) / len(b["px"])
            recent.append((kind, round(b["usd"]), round(avg, 2)))
            if b["usd"] >= 2000 and avg <= 0.2:
                s2.append((kind, round(b["usd"]), round(avg, 2)))
            info = cache.get(f"{w}|{b['t'] // 3600}")
            if kind == "fresh" and b["usd"] >= 500 and info and info["first"]:
                newborn.append(info["first"])
    base = sum(daily[1:]) / 6
    hot = m["yes"] > 0.6   # escalation already expected: hot news brings new wallets anyway, so ask for more
    s1 = daily[0] >= 8 and daily[0] >= (5 if hot else 3) * max(1, base)
    newborn.sort()
    s3 = any(sum(1 for t in newborn[i:] if t < newborn[i] + 6 * 3600) >= 3 for i in range(len(newborn)))
    fired = [n for n, f in (("surge", s1), ("big cheap bet", bool(s2)), ("new-wallet cluster", s3)) if f]
    return fired, daily, base, s2, recent


def main():
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = int(time.time())
    if now - st.get("last_run", 0) < RUN_EVERY_MIN * 60 and not os.getenv("FORCE"):
        print("polymarket watch: ran recently, skipping")
        return
    cache = {k: v for k, v in st.get("wallets", {}).items() if now - v.get("t", 0) < 10 * D}
    alerted = {k: v for k, v in st.get("alerted", {}).items() if now - v["t"] < 14 * D}
    markets = find_markets()
    sb.health("Polymarket", bool(markets))
    print(f"polymarket watch: {len(markets)} open US military markets")
    for cond, m in markets.items():
        try:
            fired, daily, base, s2, recent = check(cond, m, cache, now)
        except Exception as e:
            print("  error", m["q"][:60], e)
            continue
        print(f"  {m['q'][:70]} | yes {m['yes']:.2f} | fresh/sleeper wallets last 24h {daily[0]} "
              f"(avg {base:.1f}/day) | fired {fired}")
        if len(fired) < 2:
            continue
        if m["yes"] > 0.6 and not ("surge" in fired and "new-wallet cluster" in fired):
            continue   # already-expected market: only a 5x surge plus a new-wallet cluster counts
        prev = alerted.get(cond)
        if prev and now - prev["t"] < D and daily[0] < 1.5 * prev["n"]:
            continue
        big = "; ".join(f"{k} ${u:,} at {int(p * 100)}c" for k, u, p in sorted(s2, key=lambda x: -x[1])[:4])
        lines = [
            "POLYMARKET WATCH - unusual new/dormant wallets betting on US military action",
            f"Market: {m['q']}",
            f"Betting on: '{m['side']}'" + (" (= the ceasefire breaks)" if m["side"] == "No" else "") +
            f", price now {m['yes'] * 100:.0f}c (market's odds)",
            f"Signals: {', '.join(fired)}",
            *(["ALREADY EXPECTED BY THE MARKET (odds above 60%): the move may be partly priced in"] if m["yes"] > 0.6 else []),
            f"New or dormant wallets betting that way in the last 24h: {daily[0]} (normal {base:.1f} a day)",
        ]
        if big:
            lines.append(f"Big cheap bets: {big}")
        lines += [
            f"Exposed if it happens: {EXPOSED}",
            "Forward test. In past tests this fired before the Iran (Feb 2026) and Cuba strikes, but also "
            "early before Venezuela and Iran (deadline missed by days/weeks); about 1 false alarm per 20 markets.",
            f"https://polymarket.com/event/{m['slug']}" if m["slug"] else "",
        ]
        sb.send("\n".join(x for x in lines if x), loud=False)
        alerted[cond] = {"t": now, "n": daily[0]}
    st.update({"last_run": now, "wallets": cache, "alerted": alerted})
    STATE.write_text(json.dumps(st))


if __name__ == "__main__":
    main()
