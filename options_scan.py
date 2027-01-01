"""Daily unusual-options scan (free Yahoo data via yfinance).

Once a day, late in the regular session, looks at each stock's options expiring in the next
5 weeks and flags out-of-the-money calls (or puts) trading far above their open interest
(contracts already held). Sends one FYI Telegram message with the top names and logs them.

This is a forward test: there is no free history, so judge it after a few months.

Run: python options_scan.py            (only acts in the daily window, once a day)
     python options_scan.py --force    (run now, ignore the window)
     DRY_RUN=1 python options_scan.py --force   (print, do not send)
"""
import math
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
                                  "oi": int(r.openInterest), "prem": float(r.volume * r.lastPrice * 100),
                                  "sym": str(r.get("contractSymbol", "")), "last": float(r.lastPrice),
                                  "bid": float(r.get("bid", 0) or 0), "ask": float(r.get("ask", 0) or 0)})
    res = {}
    for side, tot in (("calls", out["call_vol"]), ("puts", out["put_vol"])):
        v = sum(c["vol"] for c in out[side])
        if out[side] and tot and v / tot >= MIN_SHARE:
            res[side] = {"share": v / tot, "prem": sum(c["prem"] for c in out[side]),
                         "top": sorted(out[side], key=lambda c: -c["prem"])[:2]}
    if not res:
        return None
    return {"t": t, "spot": out["spot"], **res}


# ---------- bought or sold? (free estimate; Yahoo has no trade-by-trade data) ----------
# Three clues, each a vote:
#  1. where the volume traded between our scans: near the ask = buyers, near the bid = sellers
#     (we only see the last price at each scan, so this is approximate)
#  2. implied volatility vs the previous close, recomputed by us from prices: buyers push it up,
#     sellers push it down (needs a 2-point change to count)
#  3. next session: open interest up = new positions were opened (shown as a follow-up, not a vote)
_STOCK_HIST = {}
IV_STEP = float(os.getenv("OPT_IV_STEP", "0.02"))


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _bs(S, K, T, v, call):
    d1 = (math.log(S / K) + (0.04 + v * v / 2) * T) / (v * math.sqrt(T))
    d2 = d1 - v * math.sqrt(T)
    return S * _ncdf(d1) - K * math.exp(-0.04 * T) * _ncdf(d2) if call else \
        K * math.exp(-0.04 * T) * _ncdf(-d2) - S * _ncdf(-d1)


def implied_vol(price, S, K, T, call):
    if not price or price <= 0 or not S or T <= 0:
        return None
    lo, hi = 0.01, 5.0
    for _ in range(60):
        m = (lo + hi) / 2
        if _bs(S, K, T, m, call) > price:
            hi = m
        else:
            lo = m
    return m if 0.011 < m < 4.99 else None


def quote_pos(c):
    """0 = traded at the bid, 1 = at the ask; None if no usable quote (e.g. after hours)."""
    if c["ask"] > c["bid"] > 0:
        return max(0.0, min(1.0, (c["last"] - c["bid"]) / (c["ask"] - c["bid"])))
    return None


def iv_change(t, c, spot, call):
    """Implied volatility now minus at the previous close (points, e.g. +0.05 = +5 pts)."""
    try:
        h = yf.Ticker(c["sym"]).history(period="7d")["Close"]
        if t not in _STOCK_HIST:
            _STOCK_HIST[t] = yf.Ticker(t.replace(".", "-")).history(period="7d")["Close"]
        s = _STOCK_HIST[t]
        today = datetime.now(sb.NY).date()
        h = h[[d.date() < today for d in h.index]]
        s = s[[d.date() < today for d in s.index]]
        if h.empty or s.empty:
            return None
        d_prev = h.index[-1].date()
        exp = date.fromisoformat(c["exp"])
        iv0 = implied_vol(float(h.iloc[-1]), float(s.iloc[-1]), c["strike"], max((exp - d_prev).days, 0.5) / 365, call)
        iv1 = implied_vol(c["last"], spot, c["strike"], max((exp - today).days, 0.5) / 365, call)
        return None if iv0 is None or iv1 is None else iv1 - iv0
    except Exception as e:
        sb.log(f"options iv {c.get('sym')}: {e}")
        return None


def side_verdict(t, side, spot, s, track):
    """Adds buy/sell clues to each top contract and returns ('LIKELY BOUGHT'|'LIKELY SOLD'|'UNCLEAR', detail)."""
    call = side == "calls"
    votes, parts = [], []
    for c in s["top"]:
        pos = quote_pos(c)
        tr = track.setdefault(c["sym"], {"vol": 0, "buy": 0, "sell": 0, "mid": 0})
        delta = max(c["vol"] - tr["vol"], 0)
        if pos is not None and delta:
            tr["buy" if pos >= 0.7 else "sell" if pos <= 0.3 else "mid"] += delta
        tr["vol"] = c["vol"]
        tot = tr["buy"] + tr["sell"] + tr["mid"]
        ivc = iv_change(t, c, spot, call)
        c["ivc"] = ivc
        c["ask_share"] = tr["buy"] / tot if tot else None
        c["bid_share"] = tr["sell"] / tot if tot else None
        w = c["prem"]
        if tot:
            if tr["buy"] >= 0.6 * tot:
                votes.append(w)
            elif tr["sell"] >= 0.6 * tot:
                votes.append(-w)
        if ivc is not None and abs(ivc) >= IV_STEP:
            votes.append(w if ivc > 0 else -w)
        bits = []
        if tot:
            bits.append(f"{tr['buy'] / tot * 100:.0f}% near ask / {tr['sell'] / tot * 100:.0f}% near bid")
        if ivc is not None:
            bits.append(f"IV {ivc * 100:+.0f} pts")
        parts.append(f"${c['strike']:g}: " + (", ".join(bits) if bits else "no clues"))
    up = sum(v for v in votes if v > 0)
    down = -sum(v for v in votes if v < 0)
    if up and up >= 2 * down:
        verdict = "LIKELY BOUGHT"
    elif down and down >= 2 * up:
        verdict = "LIKELY SOLD"
    else:
        verdict = "UNCLEAR"
    return verdict, "; ".join(parts)


def oi_followup(state):
    """Open interest now for yesterday's flagged contracts: up = new positions opened."""
    prev = state.get("options_flags_prev", [])
    lines = []
    for f in prev:
        try:
            ch = yf.Ticker(f["t"].replace(".", "-")).option_chain(f["exp"])
            df = ch.calls if f["side"] == "calls" else ch.puts
            r = df[df.contractSymbol == f["sym"]]
            if r.empty:
                continue
            oi = int(r.iloc[0].openInterest or 0)
            lines.append(f"- {f['t']} {f['exp'][5:]} ${f['strike']:g} {f['side']}: open interest {f['oi']:,} -> {oi:,} "
                         f"({'new positions opened' if oi > f['oi'] + 0.5 * f['vol'] else 'mostly closed or day trades'}; "
                         f"flagged {f['verdict'].lower()})")
        except Exception as e:
            sb.log(f"options oi follow-up {f.get('sym')}: {e}")
    return lines


def log_flags(rows):
    import csv
    path = sb.HERE / "options_flags.csv"
    new = not path.exists()
    with open(path, "a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["date", "time_ny", "ticker", "side", "verdict", "spot", "contract", "exp", "strike",
                        "volume", "oi", "premium", "near_ask", "near_bid", "iv_change"])
        now = datetime.now(sb.NY)
        for t, side, spot, s, verdict, _ in rows:
            for c in s["top"]:
                w.writerow([now.date().isoformat(), now.strftime("%H:%M"), t, side, verdict, round(spot, 2), c["sym"],
                            c["exp"], c["strike"], c["vol"], c["oi"], round(c["prem"]),
                            "" if c.get("ask_share") is None else round(c["ask_share"], 2),
                            "" if c.get("bid_share") is None else round(c["bid_share"], 2),
                            "" if c.get("ivc") is None else round(c["ivc"], 3)])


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
    trk = state.setdefault("options_track", {})
    for d in [d for d in trk if d != today]:
        del trk[d]
    track_today = trk.setdefault(today, {})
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
    # every scan updates the bought/sold tracking of all hits (even ones not sent now)
    rows = rows[:2 * MAX_NAMES]
    rows = [(t, side, spot, s, *side_verdict(t, side, spot, s, track_today)) for t, side, spot, s in rows]
    rank = {"LIKELY BOUGHT": 0, "UNCLEAR": 1, "LIKELY SOLD": 2}
    rows.sort(key=lambda r: (rank[r[4]], -r[3]["prem"]))
    if intraday:
        rows = [r for r in rows if f"{r[0]}|{r[1]}" not in seen_today]
    rows = rows[:MAX_NAMES]
    sb.log(f"options scan ({'hourly' if intraday else 'close'}): {len(hits)} stocks flagged, sending {len(rows)}; "
           f"{len(FAILED)} stocks skipped after Yahoo rate limits")
    follow = oi_followup(state) if not intraday and state.get("options_prev_day") != today else []
    if rows or follow:
        bought = [r for r in rows if r[4] == "LIKELY BOUGHT"]
        head = ("SNAPBACK OPTIONS - NEW unusual short-dated options (during the day)" if intraday
                else "SNAPBACK OPTIONS - unusual short-dated options today (end-of-day list)")
        lines = [head, f"Out-of-the-money {OTM * 100:.0f}%+, expiring within {MAX_DAYS} days, volume {MIN_RATIO:.0f}x+ open interest"
                 + (" so far today:" if intraday else ":")]
        for t, side, spot, s, verdict, detail in rows:
            tops = "; ".join(f"{c['exp'][5:]} ${c['strike']:g} {c['vol']:,} vs OI {c['oi']:,}" for c in s["top"])
            earlier = " (flagged earlier today)" if not intraday and f"{t}|{side}" in seen_today else ""
            lines.append(f"- [{verdict}] {t} {name.get(t, t)} ${spot:.2f}: {side.upper()} {fmt_money(s['prem'])} traded, "
                         f"{s['share'] * 100:.0f}% of its {side} volume. {tops}{earlier}\n   Clues: {detail}")
        if follow:
            lines += ["Yesterday's flags, open interest this session:"] + follow
        lines += [f"Time: {datetime.now(sb.STHLM):%d %b %Y %H:%M} Stockholm",
                  "Bought/sold is an estimate from free data (where trades hit the bid/ask between scans, and the "
                  "change in implied volatility). LIKELY SOLD calls/puts are usually premium selling, not a bet.",
                  "Often earnings bets, hedges or one big trader. Check for an upcoming earnings date first.",
                  "Paste this into Claude for the full picture. Facts only, not advice."]
        if not rows:
            lines = ["SNAPBACK OPTIONS - follow-up on yesterday's flags"] + follow + lines[-4:]
        label = "Options (hourly)" if intraday else "Options"
        try:
            sb.send("\n".join(lines), loud=bool(bought),
                    track=[(t, f"{label} {side} ({verdict.lower()})", None, spot) for t, side, spot, _, verdict, _ in rows])
        except Exception as e:
            sb.log(f"options: could not send: {e}")
            return   # not marked: the next run tries again
        for t, side, _, _, _, _ in rows:
            if f"{t}|{side}" not in seen_today:
                seen_today.append(f"{t}|{side}")
        log_flags(rows)
    if intraday:
        state["options_last_scan"] = now.isoformat(timespec="minutes")
    else:
        state["options_done"] = today
        state["options_prev_day"] = today
        state["options_flags_prev"] = [
            {"t": t, "side": side, "verdict": verdict, "sym": c["sym"], "exp": c["exp"], "strike": c["strike"],
             "oi": c["oi"], "vol": c["vol"]} for t, side, _, s, verdict, _ in rows for c in s["top"]]
    sb.save_state(state)


if __name__ == "__main__":
    main(force="--force" in sys.argv, intraday="--hourly" in sys.argv)
