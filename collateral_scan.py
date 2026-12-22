"""Collateral-drop scan (forward test of the backtested setup).

Setup, from the 2015-2026 backtest (Research log in the tracker):
- A big company (the "leader") falls 7%+ vs the S&P 500 on heavy volume and its own news,
  on a calm market day (S&P 500 within 1.5%, at most 3 such leaders).
- One of its 10 most similar stocks (highest 1-year daily-return correlation) falls 4-10% vs the
  S&P 500 the same day, on normal volume, with no earnings of its own within 3 days.
- Best when the leader's news is not earnings. Strongest when the peer falls another 2%+ next day.

Three alerts:
- COLLATERAL WATCH  - setup forming during the day (every run 10:00-15:14 New York, once per stock per day)
- COLLATERAL SETUP  - confirmed near the close (one run 15:15-16:30 New York); a watched stock that no
                      longer fits gets a short "watch ended" note instead
- COLLATERAL SETUP - DAY 2 - the confirmed stock fell another 2%+ the next day (checked near the close)

Run: python collateral_scan.py                 (picks the mode from the New York time)
     python collateral_scan.py --force         (confirm run now; replays the last session outside hours)
     python collateral_scan.py --force --watch (watch run now)
     DRY_RUN=1 ... to print instead of sending
"""
import os
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import yfinance as yf

import snapback as sb

LEADER_PCT = float(os.getenv("COLL_LEADER_PCT", "7"))
LEADER_VOL = float(os.getenv("COLL_LEADER_VOL", "3"))
PEER_MIN = float(os.getenv("COLL_PEER_MIN", "4"))
PEER_MAX = float(os.getenv("COLL_PEER_MAX", "10"))
PEER_VOL = float(os.getenv("COLL_PEER_VOL", "3"))
TOP_N = int(os.getenv("COLL_TOP_N", "10"))
DAY2_PCT = float(os.getenv("COLL_DAY2_PCT", "2"))
WATCH_WINDOW = ("10:00", "15:14")     # New York time
CONFIRM_WINDOW = ("15:15", "16:30")


def day_fraction(now):
    """Share of the regular session elapsed (volume so far is compared with this share of a normal day)."""
    start = now.replace(hour=9, minute=30, second=0, microsecond=0)
    mins = (now - start).total_seconds() / 60
    return min(max(mins / 390, 0.15), 1.0)


_earn_cache = {}


def earnings_near(t, day, days=3):
    """True if the stock reports within `days` calendar days of `day` (Yahoo dates)."""
    key = (t, day, days)
    if key in _earn_cache:
        return _earn_cache[key]
    out = False
    try:
        ed = yf.Ticker(t.replace(".", "-")).get_earnings_dates(limit=8)
        if ed is not None:
            out = any(abs((pd.Timestamp(x).tz_localize(None).normalize() - pd.Timestamp(day)).days) <= days
                      for x in ed.index)
    except Exception:
        pass
    _earn_cache[key] = out
    return out


SECTOR_PHRASES = ("chip stocks", "chipmakers", "semiconductor stocks", "tech stocks", "ai stocks", "stocks sell off",
                  "stocks sell-off", "sell off", "sell-off", "selloff", "sector", "stocks fall", "stocks slide",
                  "stocks drop", "stocks sink", "stocks tumble", "peers", "market rout", "broader market")


def sector_story(title):
    """True if a headline is about a sector or market move rather than the company's own news."""
    low = " " + title.rsplit(" - ", 1)[0].lower() + " "
    return any(p in low for p in SECTOR_PHRASES)


def find_setups(now, uni, name, close, vol, ret):
    """Today's setups: list of dicts (peer, leader, numbers, cause...), plus today's moves vs S&P 500."""
    ex = ret.drop(columns="SPY").sub(ret["SPY"], axis=0)
    today_ex = ex.iloc[-1]
    if abs(ret["SPY"].iloc[-1]) >= 0.015:
        return [], today_ex
    frac = day_fraction(now)
    volr = (vol.iloc[-1] / (vol.iloc[-21:-1].median() * frac)).drop("SPY", errors="ignore")
    lead = today_ex[(today_ex <= -LEADER_PCT / 100) & (volr.reindex(today_ex.index) >= LEADER_VOL)]
    if not (0 < len(lead) <= 3):
        return [], today_ex
    corr = ret.drop(columns="SPY").iloc[-260:-1].corr(min_periods=150)
    try:
        fl = sb.recent_8ks(days_back=2)
    except Exception:
        fl = []
    cik = dict(zip(uni.ticker, uni.cik))
    out = []
    for L in lead.index:
        l_fil = [f for f in fl if cik.get(L) == f["cik"]]
        l_earn = any("2.02" in f["items"] for f in l_fil) or earnings_near(L, now.date(), days=1)
        if L not in corr:
            continue
        # Leader rule = the backtest's rule: 7%+ below the S&P 500 on 3x volume, calm S&P, at most 3 such
        # stocks today. The backtest had no headline check, so a headline is NOT required here either;
        # it is only used to describe the cause. Sector/market sell-off stories don't count as the
        # leader's own news (e.g. "X tumbles as chip stocks sell off").
        news = [h for h in sb.fresh_company_news(sb.headlines(name.get(L, L), L), hours=24)
                if not sector_story(h[0])]
        if l_earn:
            cause = "earnings"
        elif news:
            cause = news[0][0]
        elif l_fil:
            cause = "8-K filing"
        else:
            cause = "no company-specific headline found (not required: the backtest used price and volume only)"
        for p in corr[L].drop(L).dropna().sort_values(ascending=False).index[:TOP_N]:
            x = today_ex.get(p)
            if x is None or not np.isfinite(x) or p in lead.index:
                continue
            if not (-PEER_MAX / 100 <= x <= -PEER_MIN / 100) or volr.get(p, 0) >= PEER_VOL:
                continue
            if earnings_near(p, now.date(), days=3):
                continue
            out.append({"p": p, "L": L, "x": float(x), "lx": float(lead[L]), "pvol": float(volr.get(p, 0)),
                        "lvol": float(volr.get(L, 0)), "corr": float(corr.at[L, p]), "l_earn": bool(l_earn),
                        "cause": cause, "price": float(close[p].iloc[-1])})
    return out, today_ex


def describe(s, name):
    p, L = s["p"], s["L"]
    return [f"{p} {name.get(p, p)} ${s['price']:.2f}: {s['x'] * 100:+.1f}% vs S&P 500 today, "
            f"volume {s['pvol']:.1f}x normal so far, no earnings within 3 days.",
            f"Dragged down by {L} {name.get(L, L)} ({s['lx'] * 100:+.1f}% vs S&P 500, volume "
            f"{s['lvol']:.1f}x) on: {s['cause']}",
            f"{p} is one of {L}'s {TOP_N} most similar stocks (1-year correlation {s['corr']:.2f}). "
            + ("Weaker version: the leader's news is earnings, which the market often reads across to peers."
               if s["l_earn"] else "Stronger version: the leader's news is not earnings.")]


def main(force=False, watch=False):
    now = datetime.now(sb.NY)
    state = sb.load_state()
    today = now.date().isoformat()
    hm = now.strftime("%H:%M")
    if not force:
        if now.weekday() >= 5:
            return
        if WATCH_WINDOW[0] <= hm <= WATCH_WINDOW[1]:
            watch = True
        elif CONFIRM_WINDOW[0] <= hm <= CONFIRM_WINDOW[1] and state.get("collateral_done") != today:
            watch = False
        else:
            return
    uni = sb.load_universe()
    name = dict(zip(uni.ticker, uni.name))
    px = yf.download(list(uni.ticker) + ["SPY"], period="14mo", interval="1d", auto_adjust=False,
                     progress=False, threads=True)
    close, vol = px["Close"], px["Volume"]
    if force and close.index[-1].date() != now.date():   # test run outside market hours: replay the last session
        now = datetime.combine(close.index[-1].date(), datetime.min.time(), sb.NY).replace(hour=13 if watch else 16)
        today = now.date().isoformat()
    if close.index[-1].date() != now.date():
        sb.log("collateral scan: no bar for today yet")
        return
    ret = close.pct_change(fill_method=None)
    setups, today_ex = find_setups(now, uni, name, close, vol, ret)
    keep_from = (now.date() - timedelta(days=5)).isoformat()
    state["collateral_watch"] = {d: v for d, v in state.get("collateral_watch", {}).items() if d >= keep_from}
    seen_today = state["collateral_watch"].setdefault(today, [])
    msgs = []
    stamp = f"Time: {datetime.now(sb.STHLM):%d %b %Y %H:%M} Stockholm"
    tail = "Paste this into Claude for the full picture. Facts only, not advice."

    def leader_lines(L, group):
        g0 = group[0]
        return [f"Leader: {L} {name.get(L, L)} {g0['lx'] * 100:+.1f}% vs S&P 500 today (volume {g0['lvol']:.1f}x) "
                f"on: {g0['cause']}",
                ("Weaker version: the leader's news is earnings, which the market often reads across to peers."
                 if g0["l_earn"] else "Stronger version: the leader's news is not earnings.")]

    def stock_line(s):
        p = s["p"]
        return (f"- {p} {name.get(p, p)} ${s['price']:.2f}: {s['x'] * 100:+.1f}% vs S&P 500, volume {s['pvol']:.1f}x "
                f"normal so far, similarity {s['corr']:.2f}")

    by_leader = {}
    for s_ in setups:
        by_leader.setdefault(s_["L"], []).append(s_)
    for L in by_leader:
        by_leader[L].sort(key=lambda s_: -s_["corr"])

    if watch:
        # one message per leader listing every stock it drags down (rule unchanged, only bundled)
        for L, group in by_leader.items():
            new = [s_ for s_ in group if not any(e.split("|")[0] == s_["p"] for e in seen_today)]
            if not new:
                continue
            lines = [f"SNAPBACK COLLATERAL WATCH - setup forming ({len(new)} stock{'s' if len(new) > 1 else ''})"]
            lines += leader_lines(L, new)
            lines.append(f"Dragged down (among {L}'s {TOP_N} most similar stocks, no earnings within 3 days):")
            lines += [stock_line(s_) for s_ in new]
            lines += ["Not confirmed yet: you'll get COLLATERAL SETUP near the close for those that still fit, "
                      "or a note for those that don't.",
                      "Backtest (last 2 years, hourly): entering when the setup first appeared did about as well as "
                      "entering at the close; 42% of daytime setups no longer fitted by the close.",
                      stamp, tail]
            msgs.append(([(s_["p"], "Collateral watch", None, s_["price"]) for s_ in new],
                         not new[0]["l_earn"], lines))
            for s_ in new:
                seen_today.append(f"{s_['p']}|{L}")
    else:
        # day 2: confirmed yesterday, fell again today
        prev = state.get("collateral", {})
        for t, info in prev.items():
            if info.get("day2_sent") or info.get("date") == today:
                continue
            x = today_ex.get(t)
            if len(close.index[close.index > pd.Timestamp(info["date"])]) == 1 and x is not None \
                    and np.isfinite(x) and x <= -DAY2_PCT / 100:
                px_now = float(close[t].iloc[-1])
                msgs.append(([(t, "Collateral day 2", None, px_now)], True, [
                    "SNAPBACK COLLATERAL SETUP - DAY 2",
                    f"{t} {name.get(t, t)} fell again: {x * 100:+.1f}% vs S&P 500 today (${px_now:.2f}), "
                    f"after being dragged down yesterday by {info['leader']}.",
                    "Backtest: buying at the close of this second down day beat the S&P 500 by about +4% over "
                    "5 days (71% of 77 cases), but the sample is small; expect less.",
                    "Check that it still has no news of its own.", stamp, tail]))
                info["day2_sent"] = True
        keep10 = (now.date() - timedelta(days=10)).isoformat()
        state["collateral"] = {t: i for t, i in prev.items() if i.get("date", "") >= keep10}
        confirmed = {s_["p"] for s_ in setups}
        for L, group in by_leader.items():
            new = [s_ for s_ in group if s_["p"] not in state["collateral"]]
            if not new:
                continue
            stats = ("Backtest (2015-2026), earnings-led cases: about +0.8% vs S&P 500 over 5 days, 56% of the time."
                     if new[0]["l_earn"] else
                     "Backtest (2015-2026): such peers beat the S&P 500 by about +1.8% over 5 days, 66% of the "
                     "time (254 cases); weaker since 2023.")
            lines = [f"SNAPBACK COLLATERAL SETUP - confirmed near the close ({len(new)} stock{'s' if len(new) > 1 else ''})"]
            lines += leader_lines(L, new)
            lines.append(f"Dragged down (among {L}'s {TOP_N} most similar stocks, no earnings within 3 days):")
            lines += [stock_line(s_) for s_ in new]
            lines += [stats, f"Any of these that falls another {DAY2_PCT:.0f}%+ tomorrow gets a DAY 2 alert."]
            for s_ in new:
                p_news = sb.fresh_company_news(sb.headlines(name.get(s_["p"], s_["p"]), s_["p"]), hours=24)
                if p_news:
                    lines.append(f"Note: {s_['p']} has its own headline today, check it: {p_news[0][0]}")
            msgs.append(([(s_["p"], "Collateral setup", None, s_["price"]) for s_ in new],
                         not new[0]["l_earn"], lines + [stamp, tail]))
            for s_ in new:
                state["collateral"][s_["p"]] = {"date": today, "leader": L, "price": s_["price"]}
        leaders_now = set(by_leader)
        ended = []
        for entry in seen_today:
            p, L = (entry.split("|") + [""])[:2]
            if p in confirmed:
                continue
            x, lx = today_ex.get(p), today_ex.get(L)
            if x is not None and np.isfinite(x) and not (-PEER_MAX / 100 <= x <= -PEER_MIN / 100):
                why = f"{p} is now {x * 100:+.1f}% vs S&P 500"
            elif L and L not in leaders_now:
                why = (f"{L} is now {lx * 100:+.1f}% vs S&P 500 or its volume is no longer heavy"
                       if lx is not None and np.isfinite(lx) else f"{L} no longer qualifies")
            else:
                why = f"{p}'s volume got too heavy or the market moved too much"
            ended.append((p, why))
        if ended:
            msgs.append(([(p, "Collateral watch ended", None, float(close[p].iloc[-1])) for p, _ in ended], False,
                         [f"SNAPBACK COLLATERAL WATCH ENDED ({len(ended)} stock{'s' if len(ended) > 1 else ''})",
                          "No longer fit the setup at the close:"]
                         + [f"- {p} {name.get(p, p)}: {why}" for p, why in ended] + [stamp, tail]))
        state["collateral_done"] = today

    try:
        for track, loud, lines in msgs:
            try:
                sb.send("\n".join(lines), loud=loud, track=track)
            except Exception as e:   # one failed message must not stop the others
                sb.log(f"collateral: could not send {track[0][0]} {track[0][1]}: {e}")
        sb.log(f"collateral scan ({'watch' if watch else 'confirm'}): {len(msgs)} messages")
    finally:
        sb.save_state(state)


if __name__ == "__main__":
    main(force="--force" in sys.argv, watch="--watch" in sys.argv)
