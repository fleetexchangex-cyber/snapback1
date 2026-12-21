"""Daily unusual-options scan (free Yahoo data via yfinance).

Once a day, late in the regular session, looks at each stock's options expiring in the next
5 weeks and flags out-of-the-money calls (or puts) trading far above their open interest
(contracts already held). Sends one FYI Telegram message with the top names and logs them.

This is a forward test: there is no free history, so judge it after a few months.

Run: python options_scan.py            (only acts in the daily window, once a day)
     python options_scan.py --force    (run now, ignore the window)
     DRY_RUN=1 python options_scan.py --force   (print, do not send)
"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta

import pandas as pd
import yfinance as yf

import snapback as sb

MIN_VOL = int(os.getenv("OPT_MIN_VOL", "1000"))           # contracts traded today in one contract
MIN_RATIO = float(os.getenv("OPT_MIN_RATIO", "5"))        # volume / open interest
MIN_PREMIUM = float(os.getenv("OPT_MIN_PREMIUM", "250000"))  # dollars spent on one contract today
MIN_SHARE = float(os.getenv("OPT_MIN_SHARE", "0.25"))     # flagged volume as share of the stock's calls (or puts)
MAX_DAYS = int(os.getenv("OPT_MAX_DAYS", "35"))           # expiries within this many days
OTM = float(os.getenv("OPT_OTM", "0.05"))                  # at least 5% out of the money
MAX_NAMES = int(os.getenv("OPT_MAX_NAMES", "10"))
WINDOW = ("15:15", "16:30")                                # New York time: end-of-day list
INTRADAY_WINDOW = ("10:30", "15:14")                       # hourly scans for new bets
INTRADAY_EVERY_MIN = int(os.getenv("OPT_EVERY_MIN", "60"))


FAILED = []


def scan_one(t):
    """Return a dict for a stock with unusual options, or None. Retries when Yahoo rate-limits."""
    for attempt in range(3):
        try:
            return _scan_one(t)
        except Exception as e:
            if "Too Many Requests" in str(e) or "429" in str(e):
                time.sleep(8 * (attempt + 1))
                continue
            sb.log(f"options {t}: {e}")
            return None
    FAILED.append(t)
    return None


def _scan_one(t):
    """One stock: dict with its unusual calls/puts, or None. Raises on download errors."""
    tk = yf.Ticker(t.replace(".", "-"))
    today_ny = datetime.now(sb.NY).date()
    exps = [e for e in tk.options if 1 <= (date.fromisoformat(e) - datetime.now(sb.NY).date()).days <= MAX_DAYS][:3]
    if not exps:
        return None
    spot = tk.fast_info.get("lastPrice") or tk.fast_info.get("last_price")
    if not spot:
        return None
    out = {"t": t, "spot": float(spot), "calls": [], "puts": [], "call_vol": 0, "put_vol": 0}
    for e in exps:
        ch = tk.option_chain(e)
        for side, df in (("calls", ch.calls), ("puts", ch.puts)):
            if df is None or df.empty:
                continue
            # Yahoo keeps the previous session's volume on contracts not yet traded today:
            # only count contracts whose last trade was today (New York date)
            if "lastTradeDate" in df:
                ltd = pd.to_datetime(df["lastTradeDate"], utc=True, errors="coerce").dt.tz_convert(sb.NY).dt.date
                df = df[ltd == today_ny]
                if df.empty:
                    continue
            df = df.fillna({"volume": 0, "openInterest": 0, "lastPrice": 0})
            out["call_vol" if side == "calls" else "put_vol"] += int(df.volume.sum())
            otm = df.strike >= spot * (1 + OTM) if side == "calls" else df.strike <= spot * (1 - OTM)
            hit = df[otm & (df.volume >= MIN_VOL)
                     & (df.volume >= MIN_RATIO * df.openInterest.clip(lower=1))
                     & (df.volume * df.lastPrice * 100 >= MIN_PREMIUM)]
            for _, r in hit.iterrows():
                out[side].append({"exp": e, "strike": float(r.strike), "vol": int(r.volume),
                                  "oi": int(r.openInterest), "prem": float(r.volume * r.lastPrice * 100)})
    res = {}
    for side, tot in (("calls", out["call_vol"]), ("puts", out["put_vol"])):
        v = sum(c["vol"] for c in out[side])
        if out[side] and tot and v / tot >= MIN_SHARE:
            res[side] = {"share": v / tot, "prem": sum(c["prem"] for c in out[side]),
                         "top": sorted(out[side], key=lambda c: -c["prem"])[:2]}
    if not res:
        return None
    return {"t": t, "spot": out["spot"], **res}


def fmt_money(x):
    return f"${x / 1e6:.1f}M" if x >= 1e6 else f"${x / 1e3:.0f}K"


def main(force=False, intraday=False):
    """Hourly during the day (INTRADAY_WINDOW): new unusual bets, once per stock and side per day.
    Once near the close (WINDOW): the day's full list, marking stocks already flagged earlier."""
    now = datetime.now(sb.NY)
    state = sb.load_state()
    today = now.date().isoformat()
    hm = now.strftime("%H:%M")
    seen = state.setdefault("options_seen", {})
    for d in [d for d in seen if d != today]:
        del seen[d]
    seen_today = seen.setdefault(today, [])
    if not force:
        if now.weekday() >= 5:
            return
        if INTRADAY_WINDOW[0] <= hm <= INTRADAY_WINDOW[1]:
            last = state.get("options_last_scan", "")
            if last and datetime.fromisoformat(last) > now - timedelta(minutes=INTRADAY_EVERY_MIN - 5):
                return
            intraday = True
        elif WINDOW[0] <= hm <= WINDOW[1]:
            if state.get("options_done") == today:
                return
            intraday = False
        else:
            return
    uni = sb.load_universe()
    name = dict(zip(uni.ticker, uni.name))
    with ThreadPoolExecutor(4) as ex:
        hits = [h for h in ex.map(scan_one, list(uni.ticker)) if h]
    rows = []
    for h in hits:
        for side in ("calls", "puts"):
            if side in h:
                rows.append((h["t"], side, h["spot"], h[side]))
    rows.sort(key=lambda r: -r[3]["prem"])
    if intraday:
        rows = [r for r in rows if f"{r[0]}|{r[1]}" not in seen_today]
    rows = rows[:MAX_NAMES]
    sb.log(f"options scan ({'hourly' if intraday else 'close'}): {len(hits)} stocks flagged, sending {len(rows)}; "
           f"{len(FAILED)} stocks skipped after Yahoo rate limits")
    if rows:
        head = ("SNAPBACK OPTIONS - NEW unusual short-dated options (during the day)" if intraday
                else "SNAPBACK OPTIONS - unusual short-dated options today (end-of-day list)")
        lines = [head, f"Out-of-the-money {OTM * 100:.0f}%+, expiring within {MAX_DAYS} days, volume {MIN_RATIO:.0f}x+ open interest"
                 + (" so far today:" if intraday else ":")]
        for t, side, spot, s in rows:
            tops = "; ".join(f"{c['exp'][5:]} ${c['strike']:g} {c['vol']:,} vs OI {c['oi']:,}" for c in s["top"])
            earlier = " (flagged earlier today)" if not intraday and f"{t}|{side}" in seen_today else ""
            lines.append(f"- {t} {name.get(t, t)} ${spot:.2f}: {side.upper()} {fmt_money(s['prem'])} spent, "
                         f"{s['share'] * 100:.0f}% of its {side} volume. {tops}{earlier}")
        lines += [f"Time: {datetime.now(sb.STHLM):%d %b %Y %H:%M} Stockholm",
                  "Often earnings bets, hedges or one big trader. Check for an upcoming earnings date first.",
                  "Paste this into Claude for the full picture. Facts only, not advice."]
        label = "Options (hourly)" if intraday else "Options"
        try:
            sb.send("\n".join(lines), loud=False,
                    track=[(t, f"{label} {side}", None, spot) for t, side, spot, _ in rows])
        except Exception as e:
            sb.log(f"options: could not send: {e}")
            return   # not marked: the next run tries again
        for t, side, _, _ in rows:
            if f"{t}|{side}" not in seen_today:
                seen_today.append(f"{t}|{side}")
    if intraday:
        state["options_last_scan"] = now.isoformat(timespec="minutes")
    else:
        state["options_done"] = today
    sb.save_state(state)


if __name__ == "__main__":
    main(force="--force" in sys.argv, intraday="--hourly" in sys.argv)
