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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date

import yfinance as yf

import snapback as sb

MIN_VOL = int(os.getenv("OPT_MIN_VOL", "1000"))           # contracts traded today in one contract
MIN_RATIO = float(os.getenv("OPT_MIN_RATIO", "5"))        # volume / open interest
MIN_PREMIUM = float(os.getenv("OPT_MIN_PREMIUM", "250000"))  # dollars spent on one contract today
MIN_SHARE = float(os.getenv("OPT_MIN_SHARE", "0.25"))     # flagged volume as share of the stock's calls (or puts)
MAX_DAYS = int(os.getenv("OPT_MAX_DAYS", "35"))           # expiries within this many days
OTM = float(os.getenv("OPT_OTM", "0.05"))                  # at least 5% out of the money
MAX_NAMES = int(os.getenv("OPT_MAX_NAMES", "10"))
WINDOW = ("15:15", "16:30")                                # New York time


def scan_one(t):
    """Return a dict for a stock with unusual options, or None."""
    try:
        tk = yf.Ticker(t.replace(".", "-"))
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
    except Exception as e:
        sb.log(f"options {t}: {e}")
        return None


def fmt_money(x):
    return f"${x / 1e6:.1f}M" if x >= 1e6 else f"${x / 1e3:.0f}K"


def main(force=False):
    now = datetime.now(sb.NY)
    state = sb.load_state()
    today = now.date().isoformat()
    if not force:
        if now.weekday() >= 5 or not (WINDOW[0] <= now.strftime("%H:%M") <= WINDOW[1]):
            return
        if state.get("options_done") == today:
            return
    uni = sb.load_universe()
    name = dict(zip(uni.ticker, uni.name))
    with ThreadPoolExecutor(8) as ex:
        hits = [h for h in ex.map(scan_one, list(uni.ticker)) if h]
    rows = []
    for h in hits:
        for side in ("calls", "puts"):
            if side in h:
                rows.append((h["t"], side, h["spot"], h[side]))
    rows.sort(key=lambda r: -r[3]["prem"])
    rows = rows[:MAX_NAMES]
    sb.log(f"options scan: {len(hits)} stocks flagged, sending {len(rows)}")
    if rows:
        lines = ["SNAPBACK OPTIONS - unusual short-dated options today",
                 f"Out-of-the-money {OTM * 100:.0f}%+, expiring within {MAX_DAYS} days, volume {MIN_RATIO:.0f}x+ open interest:"]
        for t, side, spot, s in rows:
            tops = "; ".join(f"{c['exp'][5:]} ${c['strike']:g} {c['vol']:,} vs OI {c['oi']:,}" for c in s["top"])
            lines.append(f"- {t} {name.get(t, t)} ${spot:.2f}: {side.upper()} {fmt_money(s['prem'])} spent, "
                         f"{s['share'] * 100:.0f}% of its {side} volume. {tops}")
        lines += [f"Time: {datetime.now(sb.STHLM):%d %b %Y %H:%M} Stockholm",
                  "Often earnings bets, hedges or one big trader. Check for an upcoming earnings date first.",
                  "Paste this into Claude for the full picture. Facts only, not advice."]
        try:
            sb.send("\n".join(lines), loud=False,
                    track=[(t, f"Options {side}", None, spot) for t, side, spot, _ in rows])
        except Exception as e:
            sb.log(f"options: could not send: {e}")
            return   # not marked done: the next run in the window tries again
    state["options_done"] = today
    sb.save_state(state)


if __name__ == "__main__":
    main(force="--force" in sys.argv)
