"""Weekly scorecard of the bot's forward tests, sent every Friday after the US close (16:00-17:30 New York).

For each forward test: how many signals have run their full time, their average result vs the S&P 500,
the share that beat it, how many are still running, and the backtest figure to compare with.

- Collateral setups and DAY 2 alerts: 5 trading days after the alert (bought at the alert price).
- Unusual options flags: 5 trading days, counted in the bet's direction (calls: up is a win, puts: down).
- IPO day-2 breakdowns: the bot's own 20-day results (as a short), from state.json.
- Price drops of 7%+ (own alerts, pre-market and after-hours included): 10 trading days, bought at the alert price.

The S&P 500 is measured from its price at the alert time (15-minute bars, kept ~60 days by Yahoo; older
alerts fall back to the previous close). One signal per stock per day. Small samples: read as a trend only.

Run: python scorecard.py            (sends only on Fridays 16:00-17:30 New York, once a week)
     python scorecard.py --force    (build and send now; with DRY_RUN=1 it only prints)
"""
import sys
from datetime import datetime

import numpy as np
import pandas as pd
import yfinance as yf

import snapback as sb

WINDOW = ("16:00", "17:30")

TESTS = [
    # name, alert types, trading days, direction, backtest note
    ("Collateral setups", ("Collateral setup",), 5, +1, "backtest +1.8%, 66% beat it"),
    ("Collateral DAY 2", ("Collateral day 2",), 5, +1, "backtest +4.1%, 71%"),
    ("Unusual options (in the bet's direction)", "options", 5, None, "no backtest yet (running)"),
    ("Price drops 7%+ (bought at the alert)", ("Price move down", "Pre-market down", "After-hours down"), 10, +1,
     "backtest about flat, collateral-type +1.6% to +2.6%"),
]


def alert_time_price(intr, t, ts):
    s = intr[t].dropna() if t in intr else pd.Series(dtype=float)
    s = s[s.index <= ts]
    return float(s.iloc[-1]) if len(s) else None


def evaluate(log, daily, intr, types, n, direction, now):
    if types == "options":
        rows = log[log.alert.str.contains("Options", na=False)].copy()
        rows["dir"] = np.where(rows.alert.str.contains("puts"), -1, 1)
    else:
        rows = log[log.alert.isin(types)].copy()
        rows["dir"] = direction
    if rows.empty:
        return [], 0
    rows["day"] = rows.time.dt.date
    rows = rows.drop_duplicates(["ticker", "day", "dir"])
    days = [d.date() for d in daily.index]
    done, running = [], 0
    for _, a in rows.iterrows():
        t, ts, d0 = a.ticker, a.time, a.day
        if t not in daily:
            continue
        p0 = pd.to_numeric(a.price, errors="coerce")
        if not p0 or pd.isna(p0):
            continue
        i = next((k for k, d in enumerate(days) if d >= d0), None)
        if i is None:
            running += 1
            continue
        j = i + n if days[i] == d0 else i + n - 1
        if j >= len(days) or (days[j] == now.date() and now.hour < 16) or pd.isna(daily[t].iloc[j]):
            running += 1
            continue
        s0 = alert_time_price(intr, "SPY", ts)
        if s0 is None:   # older than the 15-minute data: previous close (or that day's close after hours)
            k = i if ts.hour >= 16 and days[i] == d0 else i - 1
            s0 = float(daily["SPY"].iloc[max(k, 0)])
        stock = float(daily[t].iloc[j]) / p0 - 1
        spy = float(daily["SPY"].iloc[j]) / s0 - 1
        done.append(a.dir * (stock - spy) if types == "options" else (stock - spy))
    return done, running


def line(name, res, running, note, n_days):
    if not res:
        return f"- {name}: no finished signals yet ({running} running, {n_days}-day check). {note}"
    r = np.array(res) * 100
    return (f"- {name} ({n_days} days): {len(r)} finished, average {r.mean():+.1f}% vs S&P 500, "
            f"{(r > 0).mean():.0%} beat it; {running} still running. {note}")


def health_line(state, now):
    """Did each data source work this week? Flags a source that failed often or never worked."""
    wk = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    w = state.get("feed_health", {}).get(wk, {})
    expected = ["Yahoo prices", "Yahoo news", "Google News", "SEC"]   # Telegram shown when used
    parts, warn = [], []
    for feed in expected + sorted(k for k in w if k not in expected):
        e = w.get(feed)
        if not e:
            if feed in expected:
                warn.append(f"{feed}: no calls recorded")
            continue
        total = e["ok"] + e["fail"]
        rate = e["fail"] / total if total else 0
        parts.append(f"{feed} {e['ok']}/{total} ok")
        if e["ok"] == 0 or rate > 0.2:
            warn.append(f"{feed}: {e['fail']} of {total} failed (last worked {e['last_ok'] or 'never'})")
    text = "Data feeds this week: " + ("; ".join(parts) if parts else "no data recorded")
    if warn:
        text += ". WARNING - " + "; ".join(warn) + ". Alerts that depend on these may have been missed."
    else:
        text += ". All working."
    return "- " + text


def build(state, now):
    log = pd.read_csv(sb.ALERT_LOG)
    if log.empty:
        return None
    log["time"] = pd.to_datetime(log.time_utc, utc=True).dt.tz_convert(sb.NY)
    tickers = sorted(set(log.ticker.dropna())) + ["SPY"]
    start = (log.time.min() - pd.Timedelta(days=7)).date()
    daily = yf.download(tickers, start=str(start), auto_adjust=False, progress=False, threads=True)["Close"]
    intr = yf.download(["SPY"], period="60d", interval="15m", prepost=True, auto_adjust=False,
                       progress=False)["Close"]
    intr.index = intr.index.tz_convert(sb.NY)
    week_ago = now - pd.Timedelta(days=7)
    lines = [f"SNAPBACK WEEKLY SCORECARD - forward tests since {log.time.min():%d %b %Y}",
             "Result = the stock's move after the alert minus the S&P 500's move over the same days."]
    for name, types, n, direction, note in TESTS:
        res, running = evaluate(log, daily, intr, types, n, direction, now)
        lines.append(line(name, res, running, note, n))
    ipo = [v["excess"] for v in state.get("ipo", {}).values() if v.get("status") == "done" and "excess" in v]
    ipo += state.get("ipo_results_archive", [])
    ipo_running = sum(1 for v in state.get("ipo", {}).values() if v.get("status") == "signal")
    lines.append(line("IPO day-2 breakdown, as a short", ipo, ipo_running,
                      "backtest 2019-26 +11.7%, 73%; failed on 2010-18; check after 15 results", 20))
    # silent price alerts with no news found: did they keep moving 5%+? (a check for real news the bot missed)
    sil = [x for x in state.get("silent_no_news", []) if x.get("price")]
    fin, big = 0, []
    days_idx = [d.date() for d in daily.index]
    for x in sil:
        t, d0 = x["t"], pd.Timestamp(x["day"]).date()
        if t not in daily:
            continue
        i = next((k for k, d in enumerate(days_idx) if d >= d0), None)
        if i is None or i + 5 >= len(days_idx) or pd.isna(daily[t].iloc[i + 5]):
            continue
        fin += 1
        move = float(daily[t].iloc[i + 5]) / float(x["price"]) - 1
        if abs(move) >= 0.05:
            big.append((abs(move), f"{t} {x['day'][5:]} {move:+.0%}"))
    if fin:
        big.sort(reverse=True)
        lines.append(f"- Silent 'no news' price alerts: {fin} finished, {len(big)} moved another 5%+ within 5 days"
                     + (": " + ", ".join(b for _, b in big[:6]) if big else "")
                     + ". Jumpy stocks do this about 6 times in 10 by chance; paste to Claude to check for missed news.")
    new = log[log.time >= week_ago]
    counts = new.alert.value_counts()
    keys = {"Collateral setup": "collateral setups", "Collateral watch": "collateral watches",
            "Price move down": "price drops", "Price move up": "price rises", "SEC filing": "SEC filings"}
    week = ", ".join(f"{counts[k]} {v}" for k, v in keys.items() if k in counts)
    opt = int(new.alert.str.contains("Options", na=False).sum())
    lines.append(f"This week: {week or 'no alerts'}" + (f", {opt} options flags" if opt else "") + ".")
    lines.append(health_line(state, now))
    lines.append("Small samples: read these as a trend, not proof. Paste this into Claude to review.")
    lines.append(f"Time: {datetime.now(sb.STHLM):%d %b %Y %H:%M} Stockholm")
    return "\n".join(lines)


def main(force=False):
    now = datetime.now(sb.NY)
    state = sb.load_state()
    week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    if not force:
        hm = now.strftime("%H:%M")
        if now.weekday() != 4 or not (WINDOW[0] <= hm <= WINDOW[1]) or state.get("scorecard_week") == week:
            return
    try:
        text = build(state, now)
        if not text:
            sb.log("scorecard: no alerts logged yet")
            return
        sb.send(text, loud=False)
        if not force:
            state["scorecard_week"] = week
        sb.log("scorecard sent")
    finally:
        sb.save_state(state)


if __name__ == "__main__":
    main(force="--force" in sys.argv)
