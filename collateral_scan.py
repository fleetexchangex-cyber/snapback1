"""Daily collateral-drop scan (forward test of the backtested setup).

Setup, from the 2015-2026 backtest (Research log in the tracker):
- A big company (the "leader") falls 7%+ vs the S&P 500 on heavy volume and its own news,
  on a calm market day (S&P 500 within 1.5%, at most 3 such leaders).
- One of its 10 most similar stocks (highest 1-year daily-return correlation) falls 4-10% vs the
  S&P 500 the same day, on normal volume, with no earnings of its own within 3 days.
- Best when the leader's news is not earnings. Strongest when the peer falls another 2%+ next day.

Runs once a day late in the regular session (15:15-16:30 New York), like the options scan.
Sends "COLLATERAL SETUP" alerts (day 1) and "COLLATERAL SETUP - DAY 2" (peer fell again), logged.

Run: python collateral_scan.py            (acts once a day in the window)
     python collateral_scan.py --force    (run now)
     DRY_RUN=1 python collateral_scan.py --force
"""
import os
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import yfinance as yf

import snapback as sb

LEADER_PCT = float(os.getenv("COLL_LEADER_PCT", "7"))     # leader fell this much vs S&P 500
LEADER_VOL = float(os.getenv("COLL_LEADER_VOL", "3"))     # leader volume vs normal (time-of-day adjusted)
PEER_MIN = float(os.getenv("COLL_PEER_MIN", "4"))         # peer fell at least this much vs S&P 500
PEER_MAX = float(os.getenv("COLL_PEER_MAX", "10"))        # ...but not more than this
PEER_VOL = float(os.getenv("COLL_PEER_VOL", "3"))         # peer volume below this vs normal
TOP_N = int(os.getenv("COLL_TOP_N", "10"))                # closest peers per leader
DAY2_PCT = float(os.getenv("COLL_DAY2_PCT", "2"))         # day-2 flag: peer fell again this much
WINDOW = ("15:15", "16:30")


def day_fraction(now):
    """Share of the regular session elapsed (volume so far is compared with this share of a normal day)."""
    start = now.replace(hour=9, minute=30, second=0, microsecond=0)
    mins = (now - start).total_seconds() / 60
    return min(max(mins / 390, 0.15), 1.0)


def earnings_near(t, day, days=3):
    """True if the stock reports within `days` calendar days of `day` (Yahoo dates)."""
    try:
        ed = yf.Ticker(t.replace(".", "-")).get_earnings_dates(limit=8)
        if ed is None:
            return False
        return any(abs((pd.Timestamp(x).tz_localize(None).normalize() - pd.Timestamp(day)).days) <= days
                   for x in ed.index)
    except Exception:
        return False


def main(force=False):
    now = datetime.now(sb.NY)
    state = sb.load_state()
    today = now.date().isoformat()
    if not force:
        if now.weekday() >= 5 or not (WINDOW[0] <= now.strftime("%H:%M") <= WINDOW[1]):
            return
        if state.get("collateral_done") == today:
            return
    uni = sb.load_universe()
    name = dict(zip(uni.ticker, uni.name))
    tickers = list(uni.ticker)
    px = yf.download(tickers + ["SPY"], period="14mo", interval="1d", auto_adjust=False,
                     progress=False, threads=True)
    close, vol = px["Close"], px["Volume"]
    if force and close.index[-1].date() != now.date():   # test run outside market hours: replay the last session
        now = datetime.combine(close.index[-1].date(), datetime.min.time(), sb.NY).replace(hour=16)
        today = now.date().isoformat()
    if close.index[-1].date() != now.date():
        sb.log("collateral scan: no bar for today yet")
        return
    ret = close.pct_change(fill_method=None)
    spy_r = ret["SPY"].iloc[-1]
    ex = ret.drop(columns="SPY").sub(ret["SPY"], axis=0)
    today_ex = ex.iloc[-1]
    frac = day_fraction(now)
    base_vol = vol.iloc[-21:-1].median()
    volr = (vol.iloc[-1] / (base_vol * frac)).drop("SPY", errors="ignore")
    msgs = []

    # ---- day 2: peers flagged yesterday that fell again today
    prev = state.get("collateral", {})
    for t, info in list(prev.items()):
        if info.get("day2_sent") or info.get("date") == today:
            continue
        flagged = pd.Timestamp(info["date"])
        days_since = len(close.index[close.index > flagged])
        if days_since == 1 and t in today_ex and today_ex[t] <= -DAY2_PCT / 100:
            px_now = close[t].iloc[-1]
            msgs.append((t, "Collateral day 2", px_now, True,
                         [f"SNAPBACK COLLATERAL SETUP - DAY 2",
                          f"{t} {name.get(t, t)} fell again: {today_ex[t] * 100:+.1f}% vs S&P 500 today "
                          f"(${px_now:.2f}), after being dragged down yesterday by {info['leader']}.",
                          "Backtest: buying at the close of this second down day beat the S&P 500 by about "
                          "+4% over 5 days (71% of 77 cases), but the sample is small; expect less.",
                          "Check that it still has no news of its own."]))
            info["day2_sent"] = True
    # forget old entries
    cutoff = (now.date() - timedelta(days=10)).isoformat()
    state["collateral"] = {t: i for t, i in prev.items() if i.get("date", "") >= cutoff}

    # ---- day 1: today's leaders and their dragged-down peers
    if abs(spy_r) < 0.015:
        lead = today_ex[(today_ex <= -LEADER_PCT / 100) & (volr.reindex(today_ex.index) >= LEADER_VOL)]
        if 0 < len(lead) <= 3:
            hist = ret.drop(columns="SPY").iloc[-260:-1]
            corr = hist.corr(min_periods=150)
            try:
                fl = [f for f in sb.recent_8ks(days_back=2)]
            except Exception:
                fl = []
            cik = dict(zip(uni.ticker, uni.cik))
            for L in lead.index:
                l_fil = [f for f in fl if cik.get(L) == f["cik"]]
                l_earn = any("2.02" in f["items"] for f in l_fil) or earnings_near(L, now.date(), days=1)
                news = sb.fresh_company_news(sb.headlines(name.get(L, L), L), hours=24)
                if not (l_fil or news or l_earn):
                    continue          # no own news found for the leader: not a clean setup
                cause = "earnings" if l_earn else (news[0][0] if news else "8-K filing")
                if L not in corr:
                    continue
                peers = corr[L].drop(L).dropna().sort_values(ascending=False).index[:TOP_N]
                for p in peers:
                    x = today_ex.get(p)
                    if x is None or not np.isfinite(x) or p in lead.index:
                        continue
                    if not (-PEER_MAX / 100 <= x <= -PEER_MIN / 100):
                        continue
                    if volr.get(p, 0) >= PEER_VOL or earnings_near(p, now.date(), days=3):
                        continue
                    if p in state["collateral"]:
                        continue
                    p_news = sb.fresh_company_news(sb.headlines(name.get(p, p), p), hours=24)
                    px_now = close[p].iloc[-1]
                    strength = ("Weaker version: the leader's news is earnings, which the market often reads "
                                "across to peers" if l_earn else "Stronger version: the leader's news is not earnings")
                    stats = ("Backtest (2015-2026), earnings-led cases: about +0.8% vs S&P 500 over 5 days, 56% of the time."
                             if l_earn else
                             "Backtest (2015-2026): such peers beat the S&P 500 by about +1.8% over 5 days, "
                             "66% of the time (254 cases); weaker since 2023.")
                    lines = ["SNAPBACK COLLATERAL SETUP",
                             f"{p} {name.get(p, p)} ${px_now:.2f}: {x * 100:+.1f}% vs S&P 500 today, "
                             f"volume {volr.get(p, 0):.1f}x normal, no earnings within 3 days.",
                             f"Dragged down by {L} {name.get(L, L)} ({lead[L] * 100:+.1f}% vs S&P 500, "
                             f"volume {volr.get(L, 0):.1f}x) on: {cause}",
                             f"{p} is one of {L}'s {TOP_N} most similar stocks (1-year correlation "
                             f"{corr.at[L, p]:.2f}). {strength}.",
                             stats,
                             f"If {p} falls another {DAY2_PCT:.0f}%+ tomorrow you'll get a DAY 2 alert."]
                    if p_news:
                        lines.append(f"Note: {p} has its own headline today, check it: {p_news[0][0]}")
                    msgs.append((p, "Collateral setup", px_now, not l_earn, lines))
                    state["collateral"][p] = {"date": today, "leader": L, "price": float(px_now)}

    for t, label, price, loud, lines in msgs:
        lines += [f"Time: {datetime.now(sb.STHLM):%d %b %Y %H:%M} Stockholm",
                  "Paste this into Claude for the full picture. Facts only, not advice."]
        sb.send("\n".join(lines), loud=loud, track=[(t, label, None, float(price))])
    sb.log(f"collateral scan: {len(msgs)} alerts")
    state["collateral_done"] = today
    sb.save_state(state)


if __name__ == "__main__":
    main(force="--force" in sys.argv)
