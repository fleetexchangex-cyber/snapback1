"""IPO day-2 breakdown scan (forward test).

Rule: a new US IPO (not a SPAC) whose second trading day CLOSES below its first day's LOW.
Tracked from the day-3 open to the close 20 trading days later (day 22), measured against the S&P 500.
Only IPOs with $50M+ traded on day one and a day-1 close of $5+ count; $200M+ is tagged LARGE.

Alerts (all from the bot's normal runs):
- IPO DAY-2 WATCH     - during day 2 (12:00-15:14 New York) the stock trades below its day-1 low
- IPO DAY-2 BREAKDOWN - after the day-2 close (16:00-17:30 New York) it closed below the day-1 low
- IPO WATCH ENDED     - a watched stock closed back above the day-1 low (FYI)
- IPO RESULT          - 20 trading days after day 3's open: how it did vs the S&P 500, plus the running tally
- IPO FORWARD TEST CHECK - after 15 results, if the average is below +2% vs the S&P 500 (once per crossing)

New IPOs come from SEC full-text search for final prospectuses (424B4) in the last 14 days; a filer
counts as an IPO only if its first Yahoo price bar is within 10 days of the filing.

Run: python ipo_scan.py              (picks the mode from the New York time)
     python ipo_scan.py --refresh    (rebuild the IPO list now)
     python ipo_scan.py --replay CAVA,CART   (print what the alerts would have been for past IPOs)
     DRY_RUN=1 ... to print instead of sending
"""
import re
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import yfinance as yf

import snapback as sb

MIN_DV = 50e6          # day-1 dollar volume
LARGE_DV = 200e6
MIN_PRICE = 5.0
HOLD = 20              # trading days from the day-3 open
CHECK_AFTER = 15       # results before the forward-test check
CHECK_MIN = 2.0        # % vs S&P 500
WATCH_WINDOW = ("12:00", "15:14")     # New York time
CONFIRM_WINDOW = ("16:00", "17:30")
SPAC = re.compile(r"acquisition|capital corp|merger|blank check|spac\b|\bcorp\.?\s+[IVX]+$", re.I)

STAMP = lambda: f"Time: {datetime.now(sb.STHLM):%d %b %Y %H:%M} Stockholm"
TAIL = "Paste this into Claude for the full picture. Facts only, not advice."


# ---------------------------------------------------------------- IPO list

def _ticker_map():
    try:
        j = sb.sec_get("https://www.sec.gov/files/company_tickers_exchange.json").json()
        return {int(r[0]): r[2] for r in j["data"] if r[3] in ("Nasdaq", "NYSE", "NYSE American")}
    except Exception as e:
        sb.log(f"ipo: ticker map failed: {e}")
        return {}


def refresh_list(state, now):
    """Add 424B4 filers from the last 14 days to state['ipo'] (status 'new')."""
    end = now.date()
    start = end - timedelta(days=14)
    hits, offset = [], 0
    while True:
        d = sb.sec_get("https://efts.sec.gov/LATEST/search-index", forms="424B4", dateRange="custom",
                       startdt=start.isoformat(), enddt=end.isoformat(), **{"from": offset}).json()
        h = d["hits"]["hits"]
        hits += h
        offset += len(h)
        if not h or offset >= d["hits"]["total"]["value"] or offset >= 1000:
            break
    tmap = None
    ipo = state.setdefault("ipo", {})
    pending = state.setdefault("ipo_pending", {})
    known = {v.get("cik") for v in ipo.values()}
    for x in hits:
        s = x["_source"]
        if not s.get("ciks"):
            continue
        cik = int(s["ciks"][0])
        disp = (s.get("display_names") or [""])[0]
        name = re.sub(r"\s*\(.*$", "", disp).strip()
        if cik in known or SPAC.search(name):
            continue
        m = re.search(r"\(([A-Z][A-Z0-9.\-]{0,6})(?:,[^)]*)?\)\s*\(CIK", disp)
        tk = m.group(1) if m else None
        if not tk:
            tmap = tmap if tmap is not None else _ticker_map()
            tk = tmap.get(cik)
        if not tk:
            pending[str(cik)] = {"name": name, "filed": s.get("file_date", "")}
            continue
        if tk.endswith("U") and len(tk) == 5:       # units
            continue
        pending.pop(str(cik), None)
        ipo[tk] = {"name": name, "cik": cik, "filed": s.get("file_date", ""), "status": "new"}
        known.add(cik)
    keep = (end - timedelta(days=21)).isoformat()
    state["ipo_pending"] = {k: v for k, v in pending.items() if v.get("filed", "") >= keep}
    state["ipo_list_day"] = end.isoformat()
    sb.log(f"ipo: list refreshed, {len(ipo)} tracked, {len(state['ipo_pending'])} without ticker yet")


# ---------------------------------------------------------------- logic

def day1_numbers(b):
    o, h, l, c, v = (float(b[k].iloc[0]) for k in ("Open", "High", "Low", "Close", "Volume"))
    return {"o": o, "h": h, "l": l, "c": c, "dv": c * v}


def describe_day1(t, info, d1):
    tag = "LARGE IPO" if d1["dv"] >= LARGE_DV else "IPO"
    return [f"{t} {info['name']} ({tag}, first traded {info['first']}).",
            f"Day 1: open ${d1['o']:.2f}, high ${d1['h']:.2f}, low ${d1['l']:.2f}, close ${d1['c']:.2f}; "
            f"${d1['dv'] / 1e6:,.0f}M traded."]


def tally(state):
    res = [v["excess"] for v in state.get("ipo", {}).values() if v.get("status") == "done" and "excess" in v]
    res += state.get("ipo_results_archive", [])
    return res


def step(t, info, b, spy, now, mode, state, msgs):
    """Advance one IPO. b: its daily bars (index = dates); mode: 'watch', 'confirm' or None."""
    today = now.date()
    last = b.index[-1].date()
    n = len(b)
    first = b.index[0].date()
    info.setdefault("first", first.isoformat())
    filed = pd.Timestamp(info["filed"]).date() if info.get("filed") else today
    if info["status"] == "new":
        if abs((first - filed).days) > 10:
            info["status"] = "not_ipo"            # follow-on offering of an older listing
            return
        if n < 2 or (n == 2 and last != today):
            if n >= 2:                             # day 2 already over without us seeing it
                info["status"] = "missed"
            return
        d1 = day1_numbers(b)
        if d1["dv"] < MIN_DV or d1["c"] < MIN_PRICE:
            info["status"] = "too_small"
            return
        if n > 2:
            info["status"] = "missed"
            return
        px = float(b["Close"].iloc[1])
        if mode == "watch" and not info.get("watch_sent") and px < d1["l"]:
            msgs.append((t, "IPO day-2 watch", px, True, ["SNAPBACK IPO DAY-2 WATCH - breakdown forming"]
                         + describe_day1(t, info, d1) + [
                f"Now ${px:.2f}: {(px / d1['l'] - 1) * 100:+.1f}% vs the day-1 low.",
                "Not confirmed: you'll get IPO DAY-2 BREAKDOWN after the close if it closes below the day-1 low.",
                STAMP(), TAIL]))
            info["watch_sent"] = True
        elif mode == "confirm":
            if px < d1["l"]:
                lines = ["SNAPBACK IPO DAY-2 BREAKDOWN - closed below the day-1 low"] + describe_day1(t, info, d1) + [
                    f"Day 2 close ${px:.2f}: {(px / d1['l'] - 1) * 100:+.1f}% vs the day-1 low, "
                    f"{(px / d1['c'] - 1) * 100:+.1f}% vs the day-1 close.",
                    f"Forward test: tracked from tomorrow's open (day 3) for {HOLD} trading days vs the S&P 500; "
                    "you'll get a RESULT message then.",
                    STAMP(), TAIL]
                msgs.append((t, "IPO day-2 breakdown", px, True, lines))
                info.update(status="signal", d1=d1, d2_close=px, signal_date=today.isoformat())
            else:
                if info.get("watch_sent"):
                    msgs.append((t, "IPO watch ended", px, False, [
                        "SNAPBACK IPO WATCH ENDED",
                        f"{t} {info['name']} closed day 2 at ${px:.2f}, back above the day-1 low "
                        f"(${d1['l']:.2f}). No setup.", STAMP(), TAIL]))
                info["status"] = "no_setup"
        return
    if info["status"] == "signal":
        if n >= 3 and "entry" not in info:
            d3 = b.index[2]
            info["entry"] = float(b["Open"].iloc[2])
            info["entry_date"] = d3.date().isoformat()
            info["spy_entry"] = float(spy["Open"].asof(d3))
        k = 2 + HOLD - 1
        if "entry" in info and n > k and (b.index[k].date() < today or mode == "confirm"):
            ex_date = b.index[k]
            stock = float(b["Close"].iloc[k]) / info["entry"] - 1
            spy_r = float(spy["Close"].asof(ex_date)) / info["spy_entry"] - 1
            excess = -(stock - spy_r)
            info.update(status="done", exit=float(b["Close"].iloc[k]), exit_date=ex_date.date().isoformat(),
                        stock_ret=stock, spy_ret=spy_r, excess=excess)
            res = tally(state)
            avg = float(np.mean(res)) * 100
            wins = sum(r > 0 for r in res)
            msgs.append((t, "IPO result", float(b["Close"].iloc[k]), True, [
                f"SNAPBACK IPO RESULT - {t} {info['name']}",
                f"Day-2 breakdown on {info['signal_date']}. From the day-3 open ${info['entry']:.2f} "
                f"({info['entry_date']}) to the close ${info['exit']:.2f} ({info['exit_date']}): "
                f"stock {stock * 100:+.1f}%, S&P 500 {spy_r * 100:+.1f}%.",
                f"For a short: {excess * 100:+.1f}% vs the S&P 500 ({'win' if excess > 0 else 'loss'}).",
                f"Forward test so far: {len(res)} results, average {avg:+.1f}% vs the S&P 500, "
                f"{wins} of {len(res)} wins.",
                STAMP()]))
            check_tally(state, res, msgs)


def check_tally(state, res, msgs):
    if len(res) < CHECK_AFTER:
        return
    avg = float(np.mean(res)) * 100
    if avg < CHECK_MIN and not state.get("ipo_check_warned"):
        msgs.append(("IPO", "IPO forward test check", None, True, [
            "SNAPBACK IPO FORWARD TEST CHECK",
            f"After {len(res)} IPO day-2 breakdowns the average is {avg:+.1f}% vs the S&P 500 for a short "
            f"(the bar was +{CHECK_MIN:.0f}%). {sum(r > 0 for r in res)} of {len(res)} won.",
            "The alert stays on. Paste this into Claude to review whether to keep it.", STAMP()]))
        state["ipo_check_warned"] = True
    elif avg >= CHECK_MIN:
        state["ipo_check_warned"] = False


def archive(state, today):
    """Drop finished entries after 60 days (results kept in ipo_results_archive)."""
    keep, arch = {}, state.setdefault("ipo_results_archive", [])
    cut = (today - timedelta(days=60)).isoformat()
    for t, v in state.get("ipo", {}).items():
        end = v.get("exit_date") or v.get("first") or v.get("filed", "")
        if v.get("status") in ("done", "not_ipo", "too_small", "no_setup", "missed") and end and end < cut:
            if v.get("status") == "done" and "excess" in v:
                arch.append(v["excess"])
            continue
        keep[t] = v
    state["ipo"] = keep


# ---------------------------------------------------------------- runs

def bars(tickers):
    px = yf.download([t.replace(".", "-") for t in tickers] + ["SPY"], period="3mo", interval="1d",
                     auto_adjust=False, progress=False, threads=True, group_by="ticker")
    out = {}
    for t in tickers:
        try:
            x = px[t.replace(".", "-")].dropna(subset=["Close"])
            if len(x):
                out[t] = x
        except KeyError:
            pass
    return out, px["SPY"].dropna(subset=["Close"])


def main(refresh=False):
    now = datetime.now(sb.NY)
    state = sb.load_state()
    today = now.date().isoformat()
    hm = now.strftime("%H:%M")
    if now.weekday() >= 5 and not refresh:
        return
    try:
        if refresh or (hm >= "08:00" and state.get("ipo_list_day") != today):
            refresh_list(state, now)
        mode = "watch" if WATCH_WINDOW[0] <= hm <= WATCH_WINDOW[1] else \
               "confirm" if CONFIRM_WINDOW[0] <= hm <= CONFIRM_WINDOW[1] else None
        active = [t for t, v in state.get("ipo", {}).items() if v.get("status") in ("new", "signal")]
        if mode is None or not active:
            return
        if mode == "confirm" and state.get("ipo_done") == today:
            return
        b, spy = bars(active)
        msgs = []
        for t in active:
            if t in b:
                try:
                    step(t, state["ipo"][t], b[t], spy, now, mode, state, msgs)
                except Exception as e:
                    sb.log(f"ipo: {t} failed: {e}")
        if mode == "confirm":
            state["ipo_done"] = today
            archive(state, now.date())
        for t, label, price, loud, lines in msgs:
            try:
                sb.send("\n".join(lines), loud=loud,
                        track=[(t, label, None, float(price))] if price is not None else None)
            except Exception as e:
                sb.log(f"ipo: could not send {t} {label}: {e}")
        sb.log(f"ipo scan ({mode}): {len(msgs)} alerts, {len(active)} active")
    finally:
        sb.save_state(state)


def replay(tickers):
    """Print the alerts the scan would have sent for past IPOs (DRY run, no state saved)."""
    for t in tickers:
        x = yf.download(t.replace(".", "-"), period="max", interval="1d", auto_adjust=False,
                        progress=False).droplevel(1, axis=1).dropna(subset=["Close"])
        if not len(x):
            print(t, "no data")
            continue
        start = x.index[0]
        sp = yf.download("SPY", start=start.date().isoformat(), interval="1d", auto_adjust=False,
                         progress=False).droplevel(1, axis=1)
        state = {"ipo": {t: {"name": t, "cik": 0, "filed": start.date().isoformat(), "status": "new"}}}
        msgs = []
        for k in range(1, min(len(x), 2 + HOLD + 1)):
            day = x.index[k]
            for mode in ("watch", "confirm"):
                now = datetime.combine(day.date(), datetime.min.time(), sb.NY).replace(
                    hour=13 if mode == "watch" else 16, minute=30)
                step(t, state["ipo"][t], x.iloc[:k + 1], sp, now, mode, state, msgs)
        for m in msgs:
            print("\n".join(m[4]) + "\n" + "-" * 60)
        print(t, "final status:", state["ipo"][t]["status"], "\n" + "=" * 60)


if __name__ == "__main__":
    if "--replay" in sys.argv:
        replay(sys.argv[sys.argv.index("--replay") + 1].split(","))
    else:
        main(refresh="--refresh" in sys.argv)
