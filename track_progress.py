"""Progress of every alert since it was sent: after 1 hour, 6 hours, 1 day and 1 week.

Usage:  python track_progress.py [alerts_log.csv] [out.csv]

Hours count trading time only: 4:00-20:00 New York on weekdays (pre-market, regular session
and after-hours), so "6 hours" after a 15:00 alert runs into the next morning's pre-market.
1 day = close of the next trading day after the alert date; 1 week = close 5 trading days after.
Prices for the hourly checks come from Yahoo 15-minute bars (kept for about 60 days).
Each change is measured from the price at the alert; "vs S&P" subtracts SPY's change over the same span.
"""
import sys
from datetime import timedelta

import pandas as pd
import yfinance as yf
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
OPEN_MIN, CLOSE_MIN = 4 * 60, 20 * 60


def advance(ts, minutes):
    """Move ts forward by this many minutes of 4:00-20:00 weekday trading time."""
    t = ts
    left = minutes
    while left > 0:
        m = t.hour * 60 + t.minute
        if t.weekday() >= 5 or m >= CLOSE_MIN:
            t = (t + timedelta(days=1)).replace(hour=4, minute=0, second=0)
            continue
        if m < OPEN_MIN:
            t = t.replace(hour=4, minute=0, second=0)
            continue
        step = min(left, CLOSE_MIN - m)
        t = t + timedelta(minutes=step)
        left -= step
    return t


def price_at(bars, ts):
    """Close of the last completed 15-minute bar at or before ts."""
    s = bars.dropna()
    s = s[s.index <= ts - pd.Timedelta(minutes=15)]
    return float(s.iloc[-1]) if len(s) else None


def main(log_path="alerts_log.csv", out_path=None):
    log = pd.read_csv(log_path)
    if log.empty:
        print("no alerts logged yet")
        return log
    log["time"] = pd.to_datetime(log.time_utc, utc=True).dt.tz_convert(NY)
    tickers = sorted(set(log.ticker)) + ["SPY"]
    intr = yf.download(tickers, period="60d", interval="15m", prepost=True, auto_adjust=False,
                       progress=False, threads=True)["Close"]
    intr.index = intr.index.tz_convert(NY)
    start = (log.time.min() - pd.Timedelta(days=5)).date()
    daily = yf.download(tickers, start=str(start), auto_adjust=False, progress=False, threads=True)["Close"]
    days = [d.date() for d in daily.index]
    now = pd.Timestamp.now(tz=NY)
    rows = []
    for _, a in log.iterrows():
        t, t0 = a.ticker, a.time
        p0 = a.price if pd.notna(a.get("price")) and a.price != "" else price_at(intr[t], t0)
        s0 = price_at(intr["SPY"], t0)
        r = {"time_stockholm": a.time_stockholm, "ticker": t, "alert": a.alert, "tier": a.tier,
             "move_pct": a.move_pct, "price": p0}
        for lab, mins in (("1h", 60), ("6h", 360)):
            tt = advance(t0, mins)
            if tt > now:
                r[lab] = None
                continue
            p = price_at(intr[t], tt)
            r[lab] = p / p0 - 1 if p and p0 else None
        d0 = t0.date()
        i = next((k for k, d in enumerate(days) if d >= d0), None)
        for lab, n in (("1d", 1), ("1w", 5)):
            j = None if i is None else (i + n if days[i] == d0 else i + n - 1)
            unfinished = j is not None and j < len(days) and days[j] == now.date() and now.hour < 16
            if j is None or j >= len(days) or unfinished or pd.isna(daily[t].iloc[j]) or not p0:
                r[lab] = None
                continue
            r[lab] = float(daily[t].iloc[j]) / p0 - 1
            if lab == "1w" and s0:
                r["1w_vs_spy"] = r[lab] - (float(daily["SPY"].iloc[j]) / s0 - 1)
        last = intr[t].dropna()
        r["now"] = float(last.iloc[-1]) / p0 - 1 if len(last) and p0 else None
        rows.append(r)
    out = pd.DataFrame(rows)
    if out_path:
        out.to_csv(out_path, index=False)
    return out


if __name__ == "__main__":
    args = sys.argv[1:]
    res = main(*(args or ["alerts_log.csv"]))
    pd.set_option("display.width", 250)
    pct = lambda x: "" if x is None or pd.isna(x) else f"{x * 100:+.1f}%"
    for c in ("1h", "6h", "1d", "1w", "1w_vs_spy", "now"):
        if c in res:
            res[c] = res[c].map(pct)
    print(res.to_string(index=False))
