"""Snapback - free market alert bot for large US stocks.

Every run it checks two things and sends a Telegram message for each new event:

1. Big price moves: an S&P 500 / Nasdaq 100 stock down DROP_PCT (default 7%) or up UP_PCT (default 7%)
   or more versus the last close - in the regular session, pre-market (from 4:00 New York)
   and after-hours (until 20:00 New York). Each alert ends with a Read line: sector move,
   company news, or no news found.
1b. Follow-up: a stock flagged with no news gets one "NEWS NOW OUT" message as soon as a
   filing or headline appears (checked for 36 hours).
2. Important SEC filings: a new 8-K from one of those companies with a material item
   (CEO/CFO change, deal, bankruptcy, accounting restatement, impairment, ...).

Each message is written so it can be pasted straight into Claude for a full analysis.
It gives facts only, never a trade call.

Environment variables:
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID  required unless DRY_RUN=1
  SEC_USER_AGENT     "Your Name your@email.com" - the SEC requires a contact in the user agent
  DROP_PCT           drop size that triggers a price alert, in percent (default 7)
  UP_PCT             rise size that triggers a price alert, in percent (default 7)
  PEER_PCT           a peer counts as "also down" at this fall, in percent (default 4)
  REALERT_STEP       alert again on the same day if the move grows by this many points (default 5)
  DIGEST_OVER        more price alerts than this in one run -> one summary message (default 10)
  DRY_RUN=1          print messages instead of sending them
Command line:
  python snapback.py            normal run
  python snapback.py --test     send a test message to Telegram
  python snapback.py --force    run the price scan even if the market is closed (uses last session)
"""
import json
import re
import math
import os
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

HERE = Path(__file__).parent
STATE_FILE = HERE / "state.json"
ALERT_LOG = HERE / "alerts_log.csv"   # one row per stock per alert sent, for tracking what happened next
NY = ZoneInfo("America/New_York")
STHLM = ZoneInfo("Europe/Stockholm")

DROP_PCT = float(os.getenv("DROP_PCT", "7"))
UP_PCT = float(os.getenv("UP_PCT", "7"))
PEER_PCT = float(os.getenv("PEER_PCT", "4"))
REALERT_STEP = float(os.getenv("REALERT_STEP", "5"))
# Size of a move vs the stock's normal day (std of daily returns, last 60 trading days).
# No company news and under QUIET_X times normal: the alert arrives silently (SNDK/COHR-type stocks
# routinely swing 6-7% a day). Calm stocks moving CALM_PCT%+ and CALM_X+ times normal also alert (regular hours).
QUIET_X = float(os.getenv("QUIET_X", "2.5"))
CALM_PCT = float(os.getenv("CALM_PCT", "5"))
CALM_X = float(os.getenv("CALM_X", "3"))
REPEAT_DAYS = int(os.getenv("REPEAT_DAYS", "14"))   # calendar days (about 10 trading days)
DIGEST_OVER = int(os.getenv("DIGEST_OVER", "10"))
DRY_RUN = os.getenv("DRY_RUN") == "1"
TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
def _clean_header(value):
    """HTTP headers must be plain ASCII on one line: turn a/a/o-style letters into a/a/o and drop the rest."""
    import unicodedata
    value = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    return " ".join(value.split())


SEC_UA = _clean_header(os.getenv("SEC_USER_AGENT")) or "Snapback alert bot admin@example.com"

# 8-K items worth an alert. Routine items (results 2.02, Reg FD 7.01, other events 8.01,
# exhibits 9.01, shareholder votes 5.07, bylaws 5.03) are skipped to keep the noise down.
IMPORTANT_ITEMS = {
    "1.01": "Entered a material agreement",
    "1.02": "Ended a material agreement",
    "1.03": "Bankruptcy or receivership",
    "1.05": "Material cybersecurity incident",
    "2.01": "Completed an acquisition or sale of assets",
    "2.04": "Event that accelerates a debt obligation",
    "2.05": "Restructuring or exit costs (often layoffs)",
    "2.06": "Material impairment (write-down)",
    "3.01": "Delisting notice or failure to meet listing rules",
    "4.01": "Change of auditor",
    "4.02": "Past financial statements can no longer be relied on",
    "5.01": "Change in control of the company",
    "5.02": "Director or senior officer departure or appointment",
}
ITEM_NAMES = {**IMPORTANT_ITEMS, "2.02": "Results of operations (earnings)",
              "7.01": "Regulation FD disclosure", "8.01": "Other events", "9.01": "Exhibits"}

# ---- alert tiers: PRIORITY alerts buzz, FYI alerts arrive silently
# Filing items that make a price move "company news" worth a PRIORITY alert.
STRONG_ITEMS = {"1.01", "1.03", "1.05", "2.01", "2.02", "2.05", "2.06", "4.02", "5.01"}
# A move this big with no news found at all is a PRIORITY alert (smaller no-news moves are FYI).
LOUD_NO_NEWS_PCT = float(os.getenv("LOUD_NO_NEWS_PCT", "7"))
# Stocks that mostly follow bitcoin: always FYI unless they report earnings.
CRYPTO = set(os.getenv("CRYPTO_TICKERS", "MSTR,COIN,HOOD").split(","))
# Pre-market / after-hours: the last this-many traded 15-minute bars must all show the move,
# so a stray print (Colgate -7.5%, CF -8.8% on 14 Dec) does not alert.
EXT_CONFIRM_BARS = int(os.getenv("EXT_CONFIRM_BARS", "3"))
# Filings with item 2.01 (deal closed) and nothing outside these items are dropped: a deal closing
# that was announced long ago, plus the delisting, change of control and board changes that follow it.
DROP_ONLY_ITEMS = {"2.01", "3.01", "5.01", "5.02"}


def alert_tier(t, r, real_news, new_filings, sector_like, earnings, any_headlines=True):
    """True = PRIORITY (buzz), False = FYI (silent)."""
    strong_filing = any(set(f["items"]) & STRONG_ITEMS for f in new_filings)
    if t in CRYPTO:
        return earnings
    if strong_filing:
        return True                      # earnings, deal, write-down etc. filed with the move
    if real_news:
        return not sector_like           # own headline, unless the whole group moved with it
    if not new_filings:
        if any_headlines:
            return True                  # NO FRESH NEWS (only commentary / older stories): buzz
        return abs(r) * 100 >= LOUD_NO_NEWS_PCT   # NO NEWS FOUND at all: buzz from 7%
    return False                         # only a routine filing


BACKTEST = (
    "Backtest base rates (S&P 500 + Nasdaq 100 stocks, 2014 to Nov 2025, 10 trading days "
    "after the drop vs the S&P 500): earnings drops -0.4%, 45% up; collateral drops 7%+ "
    "+1.6% to +2.6%, 56-57% up; company-specific roughly flat, about half up; headline-risk "
    "drops over 10% +0.4%, 39% up. About half fell another 5%+ first. Small samples."
)


# ---------------------------------------------------------------- helpers

def log(msg):
    print(f"[{datetime.now(STHLM):%H:%M:%S}] {msg}", flush=True)


# ---- feed health: counts of working / failed calls per data source, saved weekly in state.json
HEALTH = {}


def health(feed, ok):
    h = HEALTH.setdefault(feed, [0, 0])
    h[0 if ok else 1] += 1


def load_state():
    today = datetime.now(NY).date().isoformat()
    state = {"date": today, "price_alerted": {}, "filings_seen": [], "ext_alerted": {}, "no_news": {}, "groups_alerted": {}}
    if STATE_FILE.exists():
        try:
            old = json.loads(STATE_FILE.read_text())
            state["filings_seen"] = old.get("filings_seen", [])[-2000:]
            state["ext_alerted"] = old.get("ext_alerted", {})
            state["no_news"] = old.get("no_news", {})
            state["groups_alerted"] = old.get("groups_alerted", {})
            state["filings_cache"] = old.get("filings_cache", [])
            state["options_done"] = old.get("options_done", "")
            state["collateral_done"] = old.get("collateral_done", "")
            state["collateral"] = old.get("collateral", {})
            state["collateral_watch"] = old.get("collateral_watch", {})
            state["options_seen"] = old.get("options_seen", {})
            state["options_last_scan"] = old.get("options_last_scan", "")
            for k in ("ipo", "ipo_pending", "ipo_list_day", "ipo_done", "ipo_results_archive", "ipo_check_warned",
                      "scorecard_week", "news", "silent_no_news", "feed_health"):
                if k in old:
                    state[k] = old[k]
            if old.get("date") == today:
                state["price_alerted"] = old.get("price_alerted", {})
        except Exception as e:  # corrupt file: start clean rather than crash
            log(f"could not read state.json ({e}); starting fresh")
    return state


def save_state(state):
    state["filings_seen"] = state["filings_seen"][-2000:]
    if HEALTH:
        now = datetime.now(NY)
        wk = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
        fh = state.setdefault("feed_health", {})
        for k in sorted(fh)[:-3]:      # keep the last 4 weeks
            del fh[k]
        w = fh.setdefault(wk, {})
        for feed, (ok, bad) in HEALTH.items():
            e = w.setdefault(feed, {"ok": 0, "fail": 0, "last_ok": ""})
            e["ok"] += ok
            e["fail"] += bad
            if ok:
                e["last_ok"] = now.astimezone(STHLM).strftime("%d %b %H:%M")
        HEALTH.clear()
    STATE_FILE.write_text(json.dumps(state, indent=1))


LOG_COLUMNS = ["time_utc", "time_stockholm", "ticker", "alert", "session", "move_pct", "price", "tier", "headline"]


def log_alert(track, loud, text):
    """Append one row per stock in a sent alert to alerts_log.csv (committed to the repo by the workflow).
    track: list of (ticker, alert type, move as a fraction or None, price or None)."""
    import csv
    now = datetime.now(NY)
    session = session_now() or "closed"
    new = not ALERT_LOG.exists()
    with ALERT_LOG.open("a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(LOG_COLUMNS)
        for t, kind, move, price in track:
            w.writerow([now.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"),
                        now.astimezone(STHLM).strftime("%Y-%m-%d %H:%M"), t, kind, session,
                        "" if move is None else round(move * 100, 2),
                        "" if price is None or pd.isna(price) else round(float(price), 4),
                        "PRIORITY" if loud else "FYI", text.splitlines()[0][:120]])


def send(text, loud=True, track=None):
    """loud=True: normal notification, first line starts PRIORITY.
    loud=False: delivered silently (no sound or buzz), first line starts FYI.
    track: stocks in this alert, logged to alerts_log.csv once the message is sent."""
    text = ("PRIORITY | " if loud else "FYI | ") + text
    if DRY_RUN:
        print(text + "\n" + "-" * 70, flush=True)
        return
    last_err = None
    for attempt in range(4):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                json={"chat_id": CHAT_ID, "text": text[:4000], "disable_web_page_preview": True,
                      "disable_notification": not loud},
                timeout=20,
            )
        except requests.RequestException as e:      # connection reset, timeout...: wait and retry
            last_err = f"{type(e).__name__}"
            log(f"Telegram send failed ({last_err}), retry {attempt + 1}")
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code == 429:  # Telegram rate limit
            last_err = "rate limit"
            time.sleep(int(r.json().get("parameters", {}).get("retry_after", 3)) + 1)
            continue
        if r.status_code >= 500:   # Telegram server error: retry
            last_err = f"HTTP {r.status_code}"
            time.sleep(3 * (attempt + 1))
            continue
        r.raise_for_status()
        health("Telegram", True)
        time.sleep(0.5)
        if track:
            try:
                log_alert(track, loud, text)
            except Exception as e:   # logging must never stop alerts
                log(f"could not write alert log: {e}")
        return True
    health("Telegram", False)
    raise SendError(f"gave up sending a message ({last_err})")


class SendError(Exception):
    """A message could not be delivered after retries. Callers don't mark it as alerted, so the next run retries."""


def recent_alerts(t, days):
    """Earlier price alerts for this stock (before today) within `days`: list of (date text, price)."""
    import csv
    if not ALERT_LOG.exists():
        return []
    today = datetime.now(STHLM).strftime("%Y-%m-%d")
    cutoff = (datetime.now(STHLM) - timedelta(days=days)).strftime("%Y-%m-%d")
    out = []
    try:
        with ALERT_LOG.open() as fh:
            for row in csv.DictReader(fh):
                kind = row.get("alert", "")
                if row.get("ticker") != t or not kind.startswith(("Price move", "Pre-market", "After-hours", "Summary")):
                    continue
                d = row.get("time_stockholm", "")[:10]
                if cutoff <= d < today:
                    try:
                        price = float(row.get("price") or "nan")
                    except ValueError:
                        price = float("nan")
                    out.append((datetime.strptime(d, "%Y-%m-%d").strftime("%d %b"), price if price == price else None))
    except Exception:
        return []
    # one entry per day
    seen, uniq = set(), []
    for d, px in out:
        if d not in seen:
            seen.add(d)
            uniq.append((d, px))
    return uniq


def pct(x):
    return f"{x * 100:+.1f}%"


def market_open_now():
    now = datetime.now(NY)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 35 <= minutes <= 16 * 60 + 10


def sec_get(url, **params):
    try:
        r = requests.get(url, params=params, headers={"User-Agent": SEC_UA}, timeout=30)
        r.raise_for_status()
    except Exception:
        health("SEC", False)
        raise
    health("SEC", True)
    time.sleep(0.15)  # SEC asks for at most 10 requests per second
    return r


JUNK = ("stock price, news, quote", "stock forecast", "should you buy", "price forecast",
        "stock quote", "price target", "stock price today", "buy, sell, or hold", "stock analysis")


def _rss(url, max_age_h=48):
    """Return (title, link, published) from an RSS feed, newest first, skipping junk and old items."""
    feed = ("Yahoo news" if "yahoo" in url else "Google News" if "news.google" in url
            else "Fed feed" if "federalreserve" in url else "other feeds")
    try:
        root = ET.fromstring(requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"}).content)
    except Exception as e:
        log(f"feed failed: {url[:60]}... {e}")
        health(feed, False)
        return []
    health(feed, True)
    out, cutoff = [], pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=max_age_h)
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        try:
            ts = pd.Timestamp(item.findtext("pubDate") or "")
            ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        except Exception:
            continue
        if not title or ts < cutoff or any(j in title.lower() for j in JUNK):
            continue
        out.append((ts, title, link))
    out.sort(reverse=True)
    return [(t, l, ts.tz_convert(STHLM).strftime("%d %b %H:%M"), ts) for ts, t, l in out]


def headlines(name, ticker, n=4):
    """Recent headlines: Yahoo Finance's ticker feed (direct links) first, Google News to fill up."""
    items = _rss(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US")
    # Always check Google News too: Yahoo's feed can lag the wires by hours (Moderna's court win, 29 Dec:
    # Reuters 15:58 Stockholm, first in Yahoo's feed 17:54). Newest first.
    short_q = re.sub(r"\b(inc|corp|corporation|co|company|plc|ltd|holdings|group|class [a-c])\b\.?", "", name,
                     flags=re.I).strip(" ,.&")
    q = f'"{short_q}" when:1d'
    items += _rss("https://news.google.com/rss/search?q=" + urllib.parse.quote(q) + "&hl=en-US&gl=US&ceid=US:en")
    items.sort(key=lambda x: x[3], reverse=True)
    # keep only headlines that name the company or ticker (Yahoo's feed also carries general market stories)
    short = name.lower()
    for suffix in (" inc.", " inc", " corporation", " corp.", " corp", " co.", " plc", " ltd", " holdings",
                   " group", " technologies", " company", ","):
        short = short.replace(suffix, "")
    short = short.strip().split(" ")[0] if len(short.strip().split(" ")[0]) >= 4 else short.strip()
    seen, out = set(), []
    for title, link, pub, ts in items:
        base = title.rsplit(" - ", 1)[0] if " - " in title else title
        low = f" {base.lower()} "
        if short not in low and f"({ticker.lower()})" not in low and f" {ticker.lower()} " not in low:
            continue
        key = base.lower()[:60]
        if key not in seen:
            seen.add(key)
            out.append((title, link, pub, ts))
        if len(out) >= n:
            break
    return out


DEPART = ("resign", "retire", "step down", "stepping down", "will depart", "departure of", "no longer serve",
          "terminated as", "has been terminated", "will leave", "leaving the company", "separation",
          # companies often word an exit as a "transition" (Aon's CFO left effective immediately this way)
          "transition from his role", "transition from her role", "transition from the role",
          "will transition from", "cease to serve", "ceased to serve", "relinquish")
# Only the top two jobs count. COO/President/unit heads leaving never moved stocks in the tracker.
SENIOR = ("chief executive officer", "chief financial officer", "principal executive officer",
          "principal financial officer")
# Signs that an exit was not planned (these are the ones that move stocks)
ABRUPT = ("effective immediately", "investigation", "misconduct", "violation", "code of conduct", "health reasons",
          "interim chief", "interim ceo", "interim cfo", "on an interim basis", "search for a permanent",
          "search for a successor", "leave of absence", "termination of employment", "was terminated")
# weaker signs: also appear in employment-contract boilerplate ("may be terminated ... for cause")
ABRUPT_WEAK = ("terminated", "for cause", "without cause", "personal reasons")
# Pay and contract clauses that name a resignation without one happening ("the bonus will not be payable if ...
# his resignation"): Aon's interim-CFO pay 8-K was sent as a sudden CFO exit
CONTRACT_TERMS = (" if ", "in the event", "will not be payable", "payable", "entitled to", "eligible for",
                  "severance", "offer letter", "agreement provides", "would be", "unless")
# Signs of an orderly, planned handover
PLANNED = ("retire", "retirement", "succession", "successor", "transition", "will continue to serve",
           "to accept another", "advisor", "adviser", "through the end of", "will remain")


def departure_kind(url):
    """For an 8-K item 5.02: 'abrupt' (CEO/CFO leaving suddenly), 'planned' (orderly CEO/CFO handover) or
    None (directors, unit heads, appointments, pay changes - no alert)."""
    try:
        text = sec_get(url).text.lower()
    except Exception:
        return "planned"  # cannot check: send it quietly rather than miss it
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&#?\w+;", " ", text)
    text = re.sub(r"\s+", " ", text)
    # drop boilerplate that names departures without any happening
    for junk in ("departure of directors or certain officers", "departure of directors or principal officers",
                 "earlier resignation", "earlier death, resignation", "resignation or removal",
                 "death, resignation or removal", "terminated without cause", "termination without cause"):
        text = text.replace(junk, " ")
    # deputy and accounting titles contain "chief financial officer" etc. but are not the top job
    for junk in ("deputy chief", "chief accounting officer", "principal accounting officer"):
        text = text.replace(junk, " ")
    start = text.find("5.02")
    section = text[start:start + 6000] if start >= 0 else text
    # The departure and the senior title must be in the same sentence, so "X retires; his team now
    # reports to the chief executive officer" does not count as a CEO leaving.
    hit = [sn for sn in re.split(r"\.\s+", section)
           if any(d in sn for d in DEPART) and any(t in sn for t in SENIOR)
           and not any(c in sn for c in CONTRACT_TERMS)]
    if not hit:
        return None
    if any(a in section for a in ABRUPT):
        return "abrupt"
    if any(pl in section for pl in PLANNED):
        return "planned"
    return "abrupt"     # a CEO/CFO exit with no successor or plan described (ABRUPT_WEAK words or none)


def is_senior_departure(url):
    return departure_kind(url) is not None


# ---------------------------------------------------------------- SEC filings

def load_universe():
    uni = pd.read_csv(HERE / "universe.csv")
    try:
        tick = sec_get("https://www.sec.gov/files/company_tickers.json").json()
    except Exception as e:  # filings are a bonus: never let the SEC stop the price alerts
        log(f"SEC company list failed ({e}); filing alerts skipped this run")
        uni["cik"] = float("nan")
        return uni
    cik_of = {v["ticker"].upper(): int(v["cik_str"]) for v in tick.values()}
    uni["cik"] = uni.ticker.str.upper().map(lambda t: cik_of.get(t) or cik_of.get(t.replace("-", ".")))
    missing = uni[uni.cik.isna()].ticker.tolist()
    if missing:
        log(f"no SEC CIK for {len(missing)} tickers: {missing[:10]}")
    return uni


def recent_8ks(days_back=3):
    """All 8-K filings from the last few days, one row per filing, from SEC full-text search."""
    end = datetime.now(NY).date()
    start = end - timedelta(days=days_back)
    filings, offset = {}, 0
    while True:
        data = sec_get("https://efts.sec.gov/LATEST/search-index", forms="8-K",
                       dateRange="custom", startdt=start.isoformat(), enddt=end.isoformat(),
                       **{"from": offset}).json()
        hits = data["hits"]["hits"]
        for h in hits:
            s = h["_source"]
            adsh = s.get("adsh") or h["_id"].split(":")[0]
            if adsh in filings or not s.get("ciks"):
                continue
            cik = int(s["ciks"][0])
            doc = h["_id"].split(":", 1)[1] if ":" in h["_id"] else ""
            folder = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}"
            filings[adsh] = {
                "adsh": adsh, "cik": cik, "form": s.get("form", "8-K"),
                "date": s.get("file_date", ""), "items": s.get("items") or [],
                "name": (s.get("display_names") or [""])[0],
                "url": f"{folder}/{doc}" if doc else folder,
                "index": f"{folder}/{adsh}-index.htm",
            }
        offset += len(hits)
        total = data["hits"]["total"]["value"]
        if not hits or offset >= total or offset >= 2000:
            break
    log(f"8-K filings fetched: {len(filings)} ({start} to {end})")
    return list(filings.values())


# ---------------------------------------------------------------- prices

def load_prices(tickers):
    px = yf.download(tickers + ["SPY"], period="3mo", interval="1d", auto_adjust=False,
                     progress=False, threads=True)
    close = px["Close"].dropna(how="all")
    vol = px["Volume"]
    # working = most stocks came back with a price
    health("Yahoo prices", len(close) > 0 and close.iloc[-1].notna().mean() > 0.8)
    return close, vol


def classify(t, ret, spy_ret, peers_down, need, earn_8k, similar_down=()):
    if earn_8k:
        return "Earnings (results filed with the SEC in the last 2 days)"
    if spy_ret <= -0.02:
        return "Market-wide (S&P 500 down 2% or more today)"
    if ret < 0 and len(peers_down) >= need:
        return "Collateral? (several same-sector stocks also down; check whether the cause is someone else's news)"
    if ret < 0 and similar_down:
        return ("Collateral? (its most similar stock" + ("s " if len(similar_down) > 1 else " ")
                + ", ".join(similar_down) + " also down 4%+; check whether the cause is someone else's news)")
    return "Company-specific? (no earnings filing, peers mostly calm; check the cause)"


def day_fraction(now):
    """Share of the regular session elapsed, for comparing volume so far with a normal day's pace."""
    start = now.replace(hour=9, minute=30, second=0, microsecond=0)
    mins = (now - start).total_seconds() / 60
    return min(max(mins / 390, 0.15), 1.0)


EVENT_WORDS = ("acquire", "acquisition", "to buy", "buyout", "merger", "merge", "takeover", "bid for", "agrees",
               "agreement", "guidance", "outlook", "raises", "lowers", "cuts", "beats", "misses",
               "results", "earnings", "quarter", "lawsuit", "sues", "sued", "probe", "investigation", "subpoena",
               "sec", "doj", "ftc", "fda", "approval", "approves", "rejects", "recall", "downgrade", "downgrades",
               "upgrade", "upgrades", "resign", "resigns", "steps down", "names new", "contract", "wins", "awarded",
               "order", "orders", "deal", "taps", "selects", "picks", "signs", "partnership", "partners", "offering",
               "stake", "buyback", "layoff", "layoffs", "job cuts", "bankruptcy", "delay", "delays", "halt",
               "breach", "hack", "outage", "tariff", "ban", "strike", "trial", "short seller", "short report",
               "restate", "spin-off", "spinoff", "split", "dividend", "plant", "gigawatt", "gw",
               "reported", "report", "bloomberg", "reuters", "wsj",
               # courts and legal outcomes (Moderna's appeal win, 29 Dec)
               "appeal", "appeals court", "court", "ruling", "rules", "ruled", "judge", "verdict", "jury",
               "settlement", "patent", "injunction", "supreme court",
               # government and regulation (GNRC was labelled 'no fresh news' on a DOE headline)
               "doe", "department of energy", "epa", "ferc", "fcc", "executive order", "proposes", "proposed rule",
               "rule", "regulation", "regulators", "exemption", "tax credit", "tax credits", "subsidy", "subsidies",
               "grant", "government contract", "congress", "senate passes", "house passes", "bill", "medicare",
               "cms", "white house", "pentagon", "federal")
PRICE_VERBS = ("gain", "gains", "jumps", "jump", "rises", "rise", "rallies", "rally", "soars", "surges", "climbs",
               "pops", "rockets", "falls", "fall", "drops", "drop", "slides", "slumps", "plunges", "sinks", "tumbles",
               "shares up", "shares down", "stock up", "stock down")
STRONG_EVENTS = ("acquire", "acquisition", "to buy", "buyout", "merger", "takeover", "bid for", "deal", "agreement",
                 "order", "orders", "contract", "taps", "selects", "awarded", "lawsuit", "sues", "sued", "probe",
                 "investigation", "subpoena", "sec", "doj", "ftc", "fda", "approval", "recall", "downgrade",
                 "downgrades", "upgrade", "upgrades", "resigns", "steps down", "guidance", "cuts", "raises",
                 "bankruptcy", "breach", "hack", "outage", "tariff", "ban", "short seller", "gigawatt", "gw",
                 "layoffs", "halt", "delay", "misses", "beats",
                 "appeals court", "court", "ruling", "ruled", "judge", "verdict", "jury", "settlement", "patent",
                 "injunction",
                 "doe", "department of energy", "epa", "ferc", "fcc", "executive order", "proposed rule",
                 "exemption", "tax credit", "subsidy", "grant", "government contract", "senate passes",
                 "house passes", "medicare", "cms")
COMMENTARY = ("?", "market forecast", "market report", "profiling", "key players", "market size", "is it", "should you", "buy now", "a buy", "prediction", "stocks that", "here's why",
              "here’s why", "how hard", "what is driving", "explain")


CAUSE = re.compile(r"\b(after|following|amid|as|on|over|thanks to|due to|on news|on report)\s+(.+)")
# causes that say nothing about the company (the move itself, the market, the calendar)
VAGUE = ("investor", "trader", "momentum", "rally", "market", "wall street", "broader", "sector", "stocks ",
         "shares ", "buying", "selling", "profit-taking", "profit taking", "volume", "trading", "session",
         "monday", "tuesday", "wednesday", "thursday", "friday", "today", "week", "year", "record high",
         "all-time high", "52-week", "rebound", "short squeeze", "short covering", "gains", "losses", "rotation",
         "tech stocks", "ai trade", "risk appetite", "dip", "the day", "early trading", "premarket", "pre-market")


def names_cause(low):
    """A price headline that says WHY ("X jumps after Y", "X falls on Z") with a real cause."""
    for m in CAUSE.finditer(low):
        clause = m.group(2).strip()
        if len(clause.split()) >= 2 and not any(v in clause[:60] for v in VAGUE):
            return True
    return False


WIRE_SKIP = ("to announce", "to report", "to present", "to participate", "conference", "webcast", "conference call",
             "declares quarterly", "declares dividend", "regular dividend", "schedules", "to host", "fireside",
             "investor day date", "annual meeting", "to ring", "sustainability report", "named to", "recognized",
             "award", "best places", "honored")


def press_releases(name, ticker, hours=24):
    """The company's own press releases (Business Wire, PR Newswire, GlobeNewswire) from the last `hours`,
    excluding routine ones (event dates, conferences, regular dividends, awards)."""
    short = re.sub(r"\b(inc|corp|corporation|co|company|plc|ltd|holdings|group|class [a-c])\b\.?", "", name,
                   flags=re.I).strip(" ,.&")
    q = (f'"{short}" (site:businesswire.com OR site:prnewswire.com OR site:globenewswire.com) when:{max(1, round(hours / 24))}d')
    items = _rss("https://news.google.com/rss/search?q=" + urllib.parse.quote(q) + "&hl=en-US&gl=US&ceid=US:en",
                 max_age_h=hours)
    out = []
    for title, link, pub, ts in items:
        low = title.lower()
        if not low.endswith(("business wire", "pr newswire", "globenewswire", "globe newswire")):
            continue
        if any(w in low for w in WIRE_SKIP):
            continue
        nm = short.lower()
        base = low.rsplit(" - ", 1)[0]
        if " " in nm:      # multi-word name: anywhere, as whole words
            if not re.search(r"\b" + re.escape(nm) + r"\b", base):
                continue
        else:              # one-word name (Strategy, Moderna): must start the title or follow "and"
            first = base.split()[:6]
            if not (first and first[0].strip(",:'") == nm or re.search(r"\b(and|&)\s+" + re.escape(nm) + r"\b", " ".join(first))):
                continue
        out.append(("PRESS RELEASE: " + title, link, pub, ts))
    return out[:2]


def fresh_company_news(news, hours=24):
    """Headlines from the last `hours` that look like an actual event (deal, results, lawsuit, guidance...),
    not commentary about the price move."""
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=hours)
    out = []
    for title, link, pub, ts in news:
        low = " " + title.rsplit(" - ", 1)[0].lower() + " "
        if ts < cutoff or any(c in low for c in COMMENTARY):
            continue
        has = lambda words: any(re.search(r"\b" + re.escape(w.strip()) + r"\b", low) for w in words)
        # a title that is mainly about the price move ("X jumps after strong quarter") only counts
        # if it names a concrete event (deal, order, lawsuit...), not just results or outlook in general
        if has(PRICE_VERBS) and not has(STRONG_EVENTS):
            if names_cause(low):          # "X jumps after DOE eases rules": the headline names a real cause
                out.append((title, link, pub, ts))
            continue
        if has(EVENT_WORDS):
            out.append((title, link, pub, ts))
    return out


SESSION_LABEL = {"regular": "", "pre": " PRE-MARKET", "post": " AFTER-HOURS"}


def session_now():
    """regular 9:35-16:10, pre 4:00-9:35, post 16:10-20:00 New York time on weekdays, else None."""
    now = datetime.now(NY)
    if now.weekday() >= 5:
        return None
    m = now.hour * 60 + now.minute
    if 9 * 60 + 35 <= m <= 16 * 60 + 10:
        return "regular"
    if 4 * 60 <= m < 9 * 60 + 35:
        return "pre"
    if 16 * 60 + 10 < m <= 20 * 60:
        return "post"
    return None


def extended_moves(tickers, daily_close, now=None):
    """Latest pre-market or after-hours price versus the last regular-session close.
    The reference is the official daily close (not the last intraday bar: Yahoo sometimes prints stray
    bars after a half-day close, which once made a flat stock look -16%).
    Returns (returns, latest price, reference close, number of 15-minute bars with trades, peer returns)
    as Series by ticker. "returns" only has stocks whose move is confirmed (alert candidates); "peer returns"
    has every stock that traded recently, so peers can be compared even when they moved less.
    A stock needs trades in at least 2 bars this session and one in the last 45 minutes,
    so a single stray print does not trigger an alert. (Yahoo does not report extended-hours volume.)"""
    px = yf.download(tickers + ["SPY"], period="5d", interval="15m", prepost=True,
                     auto_adjust=False, progress=False, threads=True)
    cl, vo = px["Close"], px["Volume"]
    idx = cl.index.tz_convert(NY)
    cl.index = vo.index = idx
    mins = idx.hour * 60 + idx.minute
    now = now or datetime.now(NY)
    today = now.date()
    if now.hour < 12:   # pre-market: bars from 4:00 today
        sess = (idx.date == today) & (mins >= 4 * 60) & (mins < 9 * 60 + 30)
    else:               # after-hours: bars from 16:00 today
        sess = (idx.date == today) & (mins >= 16 * 60)
    sess = sess & (idx <= pd.Timestamp(now))   # only bars that have started by now
    dc = daily_close.dropna(how="all")
    dates = pd.Index([d.date() for d in dc.index])
    pick = dc[dates < today] if now.hour < 12 else dc[dates == today]   # pre: last session; post: today's close
    ref = pick.iloc[-1].reindex(cl.columns) if len(pick) else None
    s_cl = cl[sess]
    if ref is None or s_cl.dropna(how="all").empty:
        log("no extended-hours trading data yet")
        return None
    last = s_cl.ffill().iloc[-1]
    last_time = s_cl.apply(lambda c: c.last_valid_index())
    fresh = last_time.apply(lambda ts: ts is not None and (pd.Timestamp(now) - ts) <= pd.Timedelta(minutes=45))
    bars = s_cl.notna().sum()
    ret = last / ref - 1

    def confirmed(col):
        # the last EXT_CONFIRM_BARS traded bars must all be beyond 80% of the alert threshold, same direction
        vals = s_cl[col].dropna().iloc[-EXT_CONFIRM_BARS:]
        if len(vals) < EXT_CONFIRM_BARS or pd.isna(ref.get(col)):
            return False
        rr = vals / ref[col] - 1
        return bool((rr <= -0.8 * DROP_PCT / 100).all() or (rr >= 0.8 * UP_PCT / 100).all())

    conf = pd.Series({c: confirmed(c) for c in s_cl.columns})
    ok = fresh & conf.reindex(fresh.index).fillna(False).astype(bool)
    ok["SPY"] = True
    return ret.where(ok), last, ref, bars, ret.where(fresh)


def price_scan(state, uni, name, group, by_ticker, filed_earnings, close, vol, ret_now, spy_ret,
               session, ext=None, prior=None, store_key=None, peer_ret=None):
    """Send alerts for stocks moving DROP_PCT down / UP_PCT up. Returns the number of messages sent."""
    sent = 0
    alerted = state["ext_alerted"][store_key] if store_key else state["price_alerted"]

    def px_now(t):
        try:
            return float(ext[0][t]) if ext else float(close[t].dropna().iloc[-1])
        except Exception:
            return None
    label = SESSION_LABEL[session]
    when = {"regular": "today", "pre": "pre-market", "post": "after-hours"}[session]
    try:   # each stock's normal daily move, last 60 trading days before today
        rets = close.pct_change()
        last_is_today = close.index[-1].date() >= datetime.now(NY).date()
        normal = (rets.iloc[-61:-1] if last_is_today else rets.iloc[-60:]).std()
    except Exception:
        normal = pd.Series(dtype=float)

    def times_normal(t, r):
        sd = normal.get(t)
        return abs(r) / sd if sd and sd == sd and sd > 0 else float("nan")
    hits = []
    for t in uni.ticker:
        r = ret_now.get(t)
        if r is None or pd.isna(r):
            continue
        big = r * 100 <= -DROP_PCT or r * 100 >= UP_PCT
        calm_big = (session == "regular" and abs(r) * 100 >= CALM_PCT and times_normal(t, r) >= CALM_X)
        if not (big or calm_big):
            continue
        prev = alerted.get(t)
        if prev is None and prior:
            prev = prior.get(t)   # already flagged earlier (pre-market / last night): only alert again if the move grows
        if prev is not None and abs(r) * 100 < abs(prev) + REALERT_STEP:
            continue
        hits.append((t, float(r), prev))
    hits.sort(key=lambda h: h[1])
    # one alert per company: drop the second share class (GOOG/GOOGL, FOX/FOXA, NWS/NWSA)
    seen_co, uniq = set(), []
    for h in sorted(hits, key=lambda h: -abs(h[1])):
        co = name[h[0]].split(" (")[0].split(" Class")[0].strip().lower()
        if co in seen_co:
            alerted[h[0]] = round(h[1] * 100, 2)
            continue
        seen_co.add(co)
        uniq.append(h)
    hits = sorted(uniq, key=lambda h: h[1])

    if len(hits) > DIGEST_OVER:
        lines = [f"SNAPBACK SUMMARY{label} - {len(hits)} large US stocks fell {DROP_PCT:.0f}%+ or rose {UP_PCT:.0f}%+ {when}",
                 f"S&P 500 (SPY) {pct(spy_ret)} | time {datetime.now(STHLM):%d %b %H:%M} Stockholm",
                 "Biggest: " + ", ".join(f"{t} {pct(r)}" for t, r, _ in hits[:20]),
                 "By sector: " + ", ".join(f"{g} {n}" for g, n in
                                          pd.Series([group[t] for t, _, _ in hits]).value_counts().head(6).items())]
        try:
            send("\n".join(lines), track=[(t, f"Summary{label.lower()}", r, px_now(t)) for t, r, _ in hits])
        except SendError as e:
            log(f"summary not sent, will retry next run: {e}")
            return 0
        for t, r, _ in hits:
            alerted[t] = round(r * 100, 2)
        return 1

    # most similar stocks by daily price moves over the last ~3 months (catches close rivals the broad
    # sector group misses, e.g. Synopsys/Cadence inside a 24-stock Software group)
    try:
        corrm = close.drop(columns="SPY", errors="ignore").pct_change().iloc[-61:-1].corr(min_periods=40)
    except Exception:
        corrm = None

    def most_similar(t, k=3):
        if corrm is None or t not in corrm:
            return []
        return list(corrm[t].drop(t, errors="ignore").dropna().sort_values(ascending=False).index[:k])

    day = store_key or f"regular:{datetime.now(NY).date()}"
    groups_done = state["groups_alerted"].setdefault(day, [])
    for k in sorted(state["groups_alerted"], key=lambda k: k.split(":")[1])[:-6]:
        del state["groups_alerted"][k]
    yesterday = (datetime.now(NY).date() - timedelta(days=1)).isoformat()
    sector_batches = {}

    for t, r, prev in hits:
        peers = [p for p in uni.ticker if group[p] == group[t] and p != t]
        pr = (peer_ret if peer_ret is not None else ret_now).reindex(peers).dropna()
        peers_down = pr[pr <= -PEER_PCT / 100].sort_values()
        peers_up = pr[pr >= PEER_PCT / 100].sort_values(ascending=False)
        same_way = peers_down if r < 0 else peers_up
        need = max(2, math.ceil(0.05 * len(pr)))
        src = peer_ret if peer_ret is not None else ret_now
        sim = [(p, src.get(p)) for p in most_similar(t)]
        sim = [(p, float(x)) for p, x in sim if x is not None and not pd.isna(x)]
        sim_same = [f"{p} {pct(x)}" for p, x in sim
                    if (x <= -PEER_PCT / 100 if r < 0 else x >= PEER_PCT / 100)]
        direction = "DOWN" if r < 0 else "UP"
        fl = by_ticker.get(t, [])
        new_filings = [f for f in fl if f["date"] >= yesterday]
        news = headlines(name[t], t)
        real_news = fresh_company_news(news)
        try:
            releases = press_releases(name[t], t)
        except Exception as e:
            log(f"press release check failed for {t}: {e}")
            releases = []
        if releases:
            real_news = releases + real_news
            news = releases + [n for n in news if n[1] not in {r[1] for r in releases}]
        has_news = bool(new_filings or real_news)

        # Sector move with nothing company-specific: bundle into one message per sector and direction,
        # and stay quiet for the rest of the day once that sector has been reported.
        if len(same_way) >= need and not has_news:
            gkey = f"{group[t]}|{direction}"
            alerted[t] = round(r * 100, 2)
            if gkey in groups_done:
                log(f"{t} {pct(r)}: part of the {group[t]} {direction} move already reported - no message")
                continue
            sector_batches.setdefault(gkey, {"hits": [], "peers": same_way, "dir": direction, "group": group[t]})
            sector_batches[gkey]["hits"].append((t, r))
            continue

        c = close[t].dropna()
        month_base = c.iloc[-22] if len(c) > 22 else float("nan")
        again = ""
        if prev is not None:
            again = " (moving further)" if t in alerted else f" (flagged earlier at {prev:+.1f}%)"
        xn = times_normal(t, r)
        calm_only = abs(r) * 100 < (DROP_PCT if r < 0 else UP_PCT)
        lines = [f"SNAPBACK ALERT - PRICE MOVE{label}{again}" + (" - BIG FOR THIS STOCK" if calm_only else ""),
                 f"{t} {name[t]} {direction} {pct(r)} {when}"]
        if xn == xn:
            lines.append(f"Size: {xn:.1f}x this stock's normal day (normal +/-{normal[t] * 100:.1f}%)"
                         + (" - an ordinary day for this stock" if xn < QUIET_X else ""))
        rep = recent_alerts(t, REPEAT_DAYS)
        if rep:
            last_t, last_px = rep[-1]
            since = (f", {pct(px_now(t) / last_px - 1)} since" if last_px and px_now(t) else "")
            lines.append(f"Repeat: alert number {len(rep) + 1} in {REPEAT_DAYS} days; last on {last_t} at "
                         f"${last_px:.2f}{since}" if last_px else
                         f"Repeat: alert number {len(rep) + 1} in {REPEAT_DAYS} days; last on {last_t}")
        if ext:
            ext_px, ext_ref, ext_vol = ext
            lines.append(f"Price {ext_px[t]:.2f} vs last close {ext_ref[t]:.2f}; traded in {int(ext_vol[t])} of the "
                         f"{when} 15-minute periods so far (thin trading - moves can change at the open)")
            month = ext_px[t] / month_base - 1 if month_base == month_base else float("nan")
        else:
            v = vol[t].dropna()
            avg_vol = v.iloc[-21:-1].median()
            frac = day_fraction(datetime.now(NY))
            vol_x = v.iloc[-1] / (avg_vol * frac) if avg_vol else float("nan")
            lines.append(f"Price {c.iloc[-1]:.2f} (yesterday's close {c.iloc[-2]:.2f}), volume so far {vol_x:.1f}x a "
                         f"normal day's pace (adjusted for time of day)")
            month = c.iloc[-1] / month_base - 1 if month_base == month_base else float("nan")
        lines += [
            f"Time: {datetime.now(STHLM):%d %b %Y %H:%M} Stockholm",
            f"S&P 500 (SPY) {when} {pct(spy_ret)}; stock over the past month {pct(month)}",
            f"Sector group: {group[t]}. Peers {PEER_PCT:.0f}%+ {'down' if r < 0 else 'up'} {when}: "
            + (", ".join(f"{p} {pct(x)}" for p, x in same_way.head(6).items()) or "none")
            + f" (of {len(pr)})",
        ]
        if sim:
            lines.append("Most similar stocks (by price moves): " + ", ".join(f"{p} {pct(x)}" for p, x in sim))
        if r < 0:
            lines.append("First-pass drop type: " + classify(t, r, spy_ret, peers_down, need, filed_earnings(t), sim_same))
        if fl:
            lines.append("SEC 8-K filings, last 3 days:")
            for f in sorted(fl, key=lambda f: f["date"], reverse=True)[:3]:
                items = "; ".join(f"{i} {ITEM_NAMES.get(i, '')}".strip() for i in f["items"])
                lines.append(f"- {f['date']} {f['form']}: {items or 'items not listed'} {f['url']}")
        if news:
            lines.append("Headlines:")
            lines += [f"- {title} ({pub}) {link}" for title, link, pub, *_ in news]
        else:
            lines.append("Headlines: none found in the last 2 days")
        if has_news:
            what = []
            if new_filings:
                what.append("an SEC filing since yesterday")
            if real_news:
                what.append(f"a news headline in the last 24h ({real_news[0][0][:80]})")
            lines.append("Read: COMPANY NEWS - " + " and ".join(what)
                         + (f"; {len(same_way)} peers also moved" if len(same_way) >= need else ""))
        elif not news:
            lines.append("Read: NO NEWS FOUND - the stock is moving on its own with no filing or headline yet. "
                         "Could be news not yet public or not yet picked up; the bot will message you if news appears")
        else:
            lines.append("Read: NO FRESH NEWS - only commentary or older stories found; the bot will message you if real news appears")
        if r < 0:
            lines.append(BACKTEST)
        lines.append("Paste this into Claude for the full picture. Facts only, not advice.")
        loud = alert_tier(t, r, real_news, new_filings, len(same_way) >= need, filed_earnings(t),
                          any_headlines=bool(news))
        if loud and not has_news and (calm_only or not (xn == xn and xn >= QUIET_X)):
            loud = False     # no company news and an ordinary-sized move for this stock (or a 5-7% calm-stock
                             # move without news): deliver silently
        kind = {"regular": "Price move", "pre": "Pre-market", "post": "After-hours"}[session]
        try:
            send("\n".join(lines), loud=loud, track=[(t, f"{kind} {'up' if r > 0 else 'down'}", r, px_now(t))])
        except SendError as e:
            log(f"{t} alert not sent, will retry next run: {e}")
            continue
        sent += 1
        alerted[t] = round(r * 100, 2)
        if not loud and not has_news:
            sl = state.setdefault("silent_no_news", [])
            sl.append({"day": datetime.now(NY).date().isoformat(), "t": t, "move": round(r * 100, 2),
                       "price": px_now(t), "x": None if xn != xn else round(xn, 1)})
            del sl[:-200]
        if not has_news:
            state["no_news"][t] = {"move": round(r * 100, 2), "at": datetime.now(NY).isoformat(timespec="minutes"),
                                   "when": when}

    for gkey, b in sector_batches.items():
        movers = sorted(b["hits"], key=lambda h: -abs(h[1]))
        names = {t for t, _ in movers}
        # leave out stocks that already had their own alert today (they would be listed twice)
        others = [(p, x) for p, x in b["peers"].items() if p not in names and p not in alerted]
        lines = [f"SNAPBACK SECTOR MOVE{label} - {b['group']} {b['dir']}",
                 f"{len(movers)} stock(s) moved {DROP_PCT if b['dir'] == 'DOWN' else UP_PCT:.0f}%+ {when}: "
                 + ", ".join(f"{t} {pct(r)}" for t, r in movers),
                 f"Also {PEER_PCT:.0f}%+ the same way: " + (", ".join(f"{p} {pct(x)}" for p, x in others[:8]) or "none"),
                 f"S&P 500 (SPY) {when} {pct(spy_ret)}",
                 f"Time: {datetime.now(STHLM):%d %b %Y %H:%M} Stockholm",
                 "No SEC filing since yesterday and no fresh company headline for these - looks like a sector-wide move.",
                 f"Other {b['group']} stocks joining this move today will not get their own alert unless they have their own news."]
        if b["dir"] == "DOWN":
            lines.append(BACKTEST)
        lines.append("Paste this into Claude for the full picture. Facts only, not advice.")
        try:
            send("\n".join(lines), loud=False,
                 track=[(t, f"Sector move {b['dir'].lower()}", r, px_now(t)) for t, r in movers])
        except SendError as e:
            log(f"{b['group']} sector message not sent, will retry next run: {e}")
            for t, _ in movers:
                alerted.pop(t, None)
            continue
        sent += 1
        groups_done.append(gkey)
    return sent


# Follow-ups: news that lands this long after the move is probably not its cause.
LATE_NEWS_HOURS = float(os.getenv("LATE_NEWS_HOURS", "6"))
NEG_WORDS = ("breach", "hack", "lawsuit", "sued", "probe", "investigat", "subpoena", "downgrade", "cuts ",
             "cut to", "lowers", "miss", "recall", "fraud", "halt", "plunge", "slump", "tumble", "falls",
             "drops", "sinks", "layoff", "job cuts", "resign", "steps down", "warning", "warns", "fine ",
             "fined", "penalty", "outage", "delay", "short seller", "short report", "exposed")
POS_WORDS = ("beat", "raises", "upgrade", "approval", "approved", "acquire", "to buy", "buyout", "takeover",
             "record", "surge", "soar", "jump", "rall", "wins", "partnership", "deal with", "contract",
             "buyback", "outperform", "price target raised")


def headline_direction(title):
    """+1 positive, -1 negative, 0 unclear - crude keyword check on a headline."""
    low = f" {title.lower()} "
    neg = any(w in low for w in NEG_WORDS)
    pos = any(w in low for w in POS_WORDS)
    return 0 if neg == pos else (1 if pos else -1)


def news_followups(state, name, by_ticker, today_ret, keep_hours=36):
    """For stocks alerted with no news: send one update as soon as a filing or headline shows up."""
    sent = 0
    now = datetime.now(NY)
    for t, info in list(state["no_news"].items()):
        at = datetime.fromisoformat(info["at"])
        if now - at > timedelta(hours=keep_hours):
            del state["no_news"][t]
            continue
        fl = [f for f in by_ticker.get(t, []) if f["date"] >= at.date().isoformat()]
        news = [h for h in fresh_company_news(headlines(name.get(t, t), t, n=6)) if h[3] >= pd.Timestamp(at).tz_convert("UTC") - pd.Timedelta(hours=1)][:3]
        if not fl and not news:
            continue
        # How late is the news, and does it point the same way as the move?
        at_utc = pd.Timestamp(at).tz_convert("UTC")
        # a headline carries its time; a filing has only a date, so "now" (when the bot first saw it) stands in
        times = [h[3] for h in news] + ([pd.Timestamp(datetime.now(NY)).tz_convert("UTC")] if fl else [])
        first_news = min(times)
        hours_late = max(0.0, (first_news - at_utc).total_seconds() / 3600)
        late = hours_late > LATE_NEWS_HOURS
        up = info["move"] > 0
        dirs = [headline_direction(h[0]) for h in news]
        opposite = bool(news) and not fl and all(d == (-1 if up else 1) for d in dirs)
        earnings = any("2.02" in f["items"] for f in fl)
        strong = any(set(f["items"]) & STRONG_ITEMS for f in fl)
        if t in CRYPTO:
            loud = earnings
        elif strong and not late:
            loud = True
        else:
            loud = not late and not opposite
        tag = ""
        if late:
            tag = f" - LATE ({hours_late:.0f}h after the move), probably not the cause"
        elif opposite:
            tag = " - headline points the OTHER way to the move, probably not the cause"
        lines = ["SNAPBACK UPDATE - NEWS NOW OUT" + tag,
                 f"{t} {name.get(t, t)}: flagged {info['move']:+.1f}% {info['when']} at "
                 f"{at.astimezone(STHLM):%d %b %H:%M} Stockholm with no news found",
                 f"Now: {datetime.now(STHLM):%d %b %H:%M} Stockholm"]
        if opposite and late:
            lines.append("Also: the headline points the other way to the move.")
        if today_ret is not None and t in today_ret and not pd.isna(today_ret[t]):
            lines.append(f"Stock today {pct(float(today_ret[t]))}")
        if fl:
            lines.append("New SEC 8-K filings:")
            for f in sorted(fl, key=lambda f: f["date"], reverse=True)[:3]:
                items = "; ".join(f"{i} {ITEM_NAMES.get(i, '')}".strip() for i in f["items"])
                lines.append(f"- {f['date']} {f['form']}: {items or 'items not listed'} {f['url']}")
        if news:
            lines.append("Headlines (check the times - the move came before or after these):")
            lines += [f"- {title} ({pub}) {link}" for title, link, pub, *_ in news]
        lines.append("Paste this into Claude for the full picture. Facts only, not advice.")
        try:
            send("\n".join(lines), loud=loud, track=[(t, "News now out", None, None)])
        except SendError as e:
            log(f"{t} news follow-up not sent, will retry next run: {e}")
            continue
        sent += 1
        del state["no_news"][t]
    return sent


# ---------------------------------------------------------------- main

def main(force=False):
    state = load_state()
    try:
        run(state, force)
    finally:
        save_state(state)   # always keep what was already alerted, so a crash never causes repeat messages


def run(state, force=False):
    uni = load_universe()
    name = dict(zip(uni.ticker, uni.name))
    group = dict(zip(uni.ticker, uni.group))
    ticker_of_cik = {int(c): t for t, c in zip(uni.ticker, uni.cik) if not pd.isna(c)}

    try:
        filings = recent_8ks()
        ours = [f for f in filings if f["cik"] in ticker_of_cik]
        state["filings_cache"] = ours          # kept so a failed search next run still knows recent filings
    except Exception as e:
        log(f"SEC filing search failed: {e} - using the last successful filing list")
        ours = [f for f in state.get("filings_cache", []) if f["cik"] in ticker_of_cik]
    by_ticker = {}
    for f in ours:
        by_ticker.setdefault(ticker_of_cik[f["cik"]], []).append(f)
    two_days_ago = (datetime.now(NY).date() - timedelta(days=2)).isoformat()

    def filed_earnings(t):
        return any("2.02" in f["items"] and f["date"] >= two_days_ago for f in by_ticker.get(t, []))

    sent = 0
    today_ret = spy_ret = None
    close = vol = None

    # ---- 1. price moves (regular session, pre-market and after-hours)
    session = "regular" if force else session_now()
    if session:
        try:
            close, vol = load_prices(uni.ticker.tolist())
        except Exception as e:
            log(f"price download failed: {e}")
        if session == "regular" and close is not None and len(close) > 25:
            last_day = close.index[-1].date()
            if last_day != datetime.now(NY).date() and not force:
                log(f"latest price bar is {last_day}, not today - skipping price scan")
            else:
                rets = close.pct_change(fill_method=None)
                today_ret = rets.iloc[-1]
                spy_ret = float(today_ret.get("SPY", 0) or 0)
                # already flagged last night after-hours or this morning pre-market: only alert again if the move grows
                pre_today = {}
                posts = sorted(k for k in state["ext_alerted"]
                               if k.startswith("post:") and k.split(":")[1] < str(datetime.now(NY).date()))
                for src in ([state["ext_alerted"][posts[-1]]] if posts else []) + \
                           [state["ext_alerted"].get(f"pre:{datetime.now(NY).date()}", {})]:
                    for t, v in src.items():
                        if t not in pre_today or abs(v) > abs(pre_today[t]):
                            pre_today[t] = v
                sent += price_scan(state, uni, name, group, by_ticker, filed_earnings, close, vol,
                                   today_ret, spy_ret, "regular", prior=pre_today)
        elif session in ("pre", "post") and close is not None and len(close) > 25:
            try:
                ext = extended_moves(uni.ticker.tolist(), close)
            except Exception as e:
                log(f"extended-hours download failed: {e}")
                ext = None
            if ext is not None:
                ext_ret, ext_px, ext_ref, ext_vol, ext_peer = ext
                key = f"{session}:{datetime.now(NY).date()}"
                state["ext_alerted"].setdefault(key, {})
                for k in sorted(state["ext_alerted"], key=lambda k: k.split(":")[1])[:-4]:
                    del state["ext_alerted"][k]
                spy_e = float(ext_ret.get("SPY", 0) or 0)
                prior = None
                if session == "pre":   # a stock flagged after-hours last night only alerts again if it moves further
                    posts = sorted(k for k in state["ext_alerted"] if k.startswith("post:"))
                    prior = state["ext_alerted"][posts[-1]] if posts else None
                sent += price_scan(state, uni, name, group, by_ticker, filed_earnings, close, vol,
                                   ext_ret, spy_e, session, ext=(ext_px, ext_ref, ext_vol), prior=prior, store_key=key,
                                   peer_ret=ext_peer)
    else:
        log("outside US trading hours (4:00-20:00 New York) - price scan skipped, filings still checked")

    # ---- 1b. stocks flagged with no news: has news come out since?
    sent += news_followups(state, name, by_ticker, today_ret)

    # ---- 2. important filings
    seen = set(state["filings_seen"])
    first_run = not seen
    if first_run:
        log("first run: marking existing filings as seen without alerting")
    for f in sorted(ours, key=lambda f: f["date"]):
        if first_run and os.getenv("ALERT_BACKLOG") != "1":
            state["filings_seen"].append(f["adsh"])
            continue
        if f["adsh"] in seen:
            continue
        state["filings_seen"].append(f["adsh"])
        important = [i for i in f["items"] if i in IMPORTANT_ITEMS]
        if not important:
            continue
        # Item 5.02 on its own: only a CEO or CFO leaving. Sudden exits buzz, planned handovers are quiet,
        # directors / unit heads / appointments / pay changes are skipped.
        loud_filing = True
        if important == ["5.02"]:
            kind = None if f["form"].endswith("/A") else departure_kind(f["url"])
            if kind is None:
                continue
            loud_filing = kind == "abrupt"
        # Item 1.01 together with 2.03 (new debt) or 3.03 (changes to securityholder rights, e.g. a bond
        # indenture) is almost always a routine loan or bond deal.
        if important == ["1.01"] and ("2.03" in f["items"] or "3.03" in f["items"]):
            continue
        # A deal closing (2.01) plus only the delisting / control / board changes that follow it: already known.
        if "2.01" in important and set(important) <= DROP_ONLY_ITEMS:
            continue
        t = ticker_of_cik[f["cik"]]
        lines = [
            "SNAPBACK ALERT - SEC FILING",
            f"{t} {name.get(t, f['name'])} filed a {f['form']} on {f['date']}",
            *([] if important != ["5.02"] else
              ["CEO/CFO exit: " + ("looks SUDDEN (no orderly handover described)" if loud_filing
                                  else "looks PLANNED (retirement or orderly succession)")]),
            "Items: " + "; ".join(f"{i} {ITEM_NAMES.get(i, '')}".strip() for i in f["items"]),
            f"Filing: {f['url']}",
            f"All documents: {f['index']}",
            f"Time: {datetime.now(STHLM):%d %b %Y %H:%M} Stockholm",
        ]
        if today_ret is not None and t in today_ret and not pd.isna(today_ret[t]):
            lines.append(f"Stock today {pct(float(today_ret[t]))}; S&P 500 (SPY) {pct(spy_ret)}")
        news = headlines(name.get(t, t), t, n=3)
        if news:
            lines.append("Headlines:")
            lines += [f"- {title} ({pub}) {link}" for title, link, pub, *_ in news]
        lines.append("Paste this into Claude for the full picture. Facts only, not advice.")
        price = None
        if close is not None and t in close:
            try:
                price = float(close[t].dropna().iloc[-1])   # last close; replaced by the live price when analysed
            except Exception:
                pass
        try:
            send("\n".join(lines), loud=loud_filing, track=[(t, "SEC filing", None, price)])
        except SendError as e:
            log(f"{t} filing alert not sent, will retry next run: {e}")
            state["filings_seen"].remove(f["adsh"])
            continue
        sent += 1

    log(f"done: {sent} message(s) sent")


if __name__ == "__main__":
    if "--test" in sys.argv:
        send("Snapback test message: the bot can reach this chat. This one should make a sound.")
        send("Snapback test message: this one should arrive silently (no sound or buzz).", loud=False)
    else:
        if not DRY_RUN and not (TOKEN and CHAT_ID):
            # Exit cleanly so GitHub does not email a failure every 15 minutes before setup is done.
            log("TELEGRAM_TOKEN and TELEGRAM_CHAT_ID are not set yet - add them as repository secrets. Nothing sent.")
            sys.exit(0)
        main(force="--force" in sys.argv)
