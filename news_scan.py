"""Breaking market news: big headlines that move whole groups of US stocks, sent within minutes.

Nine categories (PRIORITY: military, sanctions/tariffs/export controls, Trump posts on companies,
Fed emergencies and banking stress, oil supply; FYI: industry-wide regulation, market halts and outages,
FDA and drug pricing, natural disasters).

How a story qualifies
- Headlines come from Google News searches (one or two per category, last ~2 hours) and the Fed's own
  press-release feed.
- A headline must come from a known outlet, contain the category's key words, and not read like
  opinion, an explainer or speculation.
- The same story must be reported by at least 2 different outlets (the Fed's own feed counts on its own).
- A story is sent once: later headlines that share most words with a story already sent are skipped,
  for 48 hours. At most MAX_PER_DAY alerts per New York day.

Each alert lists the stocks most exposed to that kind of news, their move since the last close
(pre-market and after-hours included) and, for military news, the base rates from the strike backtest.

Run: python news_scan.py                (normal)
     DRY_RUN=1 python news_scan.py      (print only)
     python news_scan.py --hours 24     (look further back, for testing)
"""
import re
import sys
import time
from datetime import datetime
from urllib.parse import quote_plus

import pandas as pd
import yfinance as yf

import snapback as sb

LOOKBACK_H = 2.0          # a story needs a headline this recent to be new
CONFIRM_H = 12            # outlets confirming a story count if they reported within this many hours
MIN_SOURCES = 2
MAX_PER_DAY = 6           # FYI alerts per New York day
MAX_PRIORITY_PER_DAY = 25 # PRIORITY alerts: a war day needs more than 6 (2 Jan 2027 had 6 by the afternoon)
ESC_GAP_H = 2             # at most one escalation update per story in this many hours (a war night moves fast)
SAME_STORY = 0.34
STORY_MUTE_H = 72         # a story already sent stays muted this long, unless it escalates         # word overlap (Jaccard) at which two headlines are the same story

OUTLETS = {
    "reuters": "Reuters", "associated press": "AP", "ap news": "AP", "bloomberg": "Bloomberg", "cnbc": "CNBC",
    "the wall street journal": "WSJ", "wsj": "WSJ", "financial times": "FT", "nbc news": "NBC News",
    "cbs news": "CBS News", "abc news": "ABC News", "fox news": "Fox News", "fox business": "Fox Business",
    "cnn": "CNN", "politico": "Politico", "axios": "Axios", "the new york times": "NYT", "nytimes": "NYT",
    "the washington post": "Washington Post", "marketwatch": "MarketWatch", "barron's": "Barron's",
    "yahoo finance": "Yahoo Finance", "al jazeera": "Al Jazeera", "bbc": "BBC", "the guardian": "Guardian",
    "npr": "NPR", "the hill": "The Hill", "investing.com": "Investing.com", "s&p global": "S&P Global",
    "the economist": "Economist", "nikkei asia": "Nikkei", "south china morning post": "SCMP",
    "stat": "STAT", "fierce pharma": "Fierce Pharma", "endpoints news": "Endpoints",
    "american banker": "American Banker", "oilprice.com": "OilPrice", "argus media": "Argus",
    # energy and shipping trade press: the Hormuz tanker ban (2 Jan 2027) ran mostly here and was missed
    "lloyd's list": "Lloyd's List", "tradewinds": "TradeWinds", "gcaptain": "gCaptain", "splash247": "Splash247",
    "marine insight": "Marine Insight", "energynow.com": "EnergyNow", "kpler": "Kpler",
    "rigzone": "Rigzone", "hellenic shipping news": "Hellenic Shipping News",
    # Gulf and Israeli newsrooms that report regional attacks first
    "the national": "The National", "gulf news": "Gulf News", "khaleej times": "Khaleej Times",
    "arab news": "Arab News", "times of israel": "Times of Israel", "the jerusalem post": "Jerusalem Post",
    "jerusalem post": "Jerusalem Post", "haaretz": "Haaretz", "the economic times": "Economic Times",
}
SKIP = ("opinion", "analysis:", "explainer", "what to know", "what we know", "here's what", "how to ",
        "why ", "what is", "what are", "?", "podcast", "live updates", "live:", "watch:", "video:",
        "could ", "might ", "may ", "would ", "considering", "weighs ", "mulls", "if ", "preview",
        "week ahead", "years ago", "anniversary", "recap", "lessons", "history of", "timeline",
        " | ", "test for", "what it means", "means for", "reactions", "react to", "hail ", "celebrate",
        # ("slams"/"defends" were removed: "missile slams into Tel Aviv", "hurricane slams Florida" are news)
        "condemn", "criticis", "criticiz", "praises", "warns of", "editorial", "column",
        # roundups, not news: "Latest from Israel after Iran launches..." was sent as the escalation headline
        "latest from", "latest developments", "latest on ", "live blog", "in pictures", "in photos")

SKIP_RE = re.compile("|".join(("" if not k[:1].isalnum() else r"(?<![a-z])") + re.escape(k) for k in SKIP))
# ^ each skip phrase must start at a word boundary: "may " was matching "dismay ", "if " matched "Sharif "


def skipped(low):
    return bool(SKIP_RE.search(low))


# category: (priority, google news queries, headline must match one of these, exposed tickers, note)
CATS = {
    "Military / conflict": (True,
        ["US strike OR strikes OR attack military", "war missile attack troops invasion",
         # named hot spots get their own queries: a busy story (e.g. Cuba) can fill the generic ones
         "Iran strikes OR explosions OR attack", "Israel strikes OR attack", "China Taiwan military",
         "Venezuela OR Cuba OR Mexico US strike", "North Korea missile"],
        r"\b(strikes?|struck|attack(s|ed)?|missiles?|bomb(s|ed|ing)?|invad(es|ed|ing)|invasion|airstrikes?|"
        r"war\b|troops|military operation|drones?|rockets?|shoots? down|declares? war|explosions?|blasts?|"
        r"\bhits?\b|shell(s|ed|ing)|killed|casualties|assassinat|supreme leader.{0,60}\b(dead|dies|died)\b|intercept(s|ed|ion)?)",
        ["LMT", "NOC", "RTX", "GD", "XOM", "CVX", "USO", "DAL", "UAL", "CCL", "RCL", "GLD"],
        "Strike backtest (12 shocks 2017-2026, vs S&P 500): defence +2.0% on day 1 then flat; airlines -1.8% "
        "and kept falling (-1.5% more in 5 days); cruise -1.8% then flat; oil stocks +0.7% then faded. "
        "S&P 500 itself moved little (worst day -1.1%) unless oil supply was at risk."),
    "De-escalation / airspace reopened": (False,
        ["FAA lifts OR eases OR narrows airspace restrictions", "airspace reopened OR flight ban lifted",
         "ceasefire OR truce agreed"],
        r"((airspace|flights?|flight (ban|restrictions?)|notam|no-fly).*\b(lift(s|ed|ing)?|eas(es|ed|ing)|narrow(s|ed|ing)?|"
        r"reopen(s|ed|ing)?|loosen(s|ed|ing)?|relax(es|ed|ing)?|scal(es|ed|ing) back)\b|"
        r"\b(lift(s|ed)?|eas(es|ed)|narrow(s|ed)?|reopen(s|ed)?|loosen(s|ed)?|relax(es|ed)?|scal(es|ed) back)\b.*"
        r"(airspace|flight (ban|restrictions?)|restrictions on flights|flights over|no-fly)|"
        r"\b(ceasefire|truce)\b)",
        ["DAL", "UAL", "AAL", "CCL", "RCL", "NCLH", "LMT", "NOC", "XOM", "USO"],
        "De-escalation signal: watch whether the strike-day moves (airlines and cruise down, defence and oil up) "
        "reverse. No backtest for reopenings yet."),
    "Sanctions / tariffs / export controls": (True,
        ["tariff OR tariffs announced", "sanctions OR export controls OR chip ban", "China Taiwan"],
        r"(tariffs?|import dut(y|ies)|sanction(s|ed)?|export (control|ban|curbs|restriction|bill|rules?)|entity list|chip (ban|bill|export)|chips act|"
        r"rare earths?|trade war|blockade|taiwan strait|import ban|retaliat)",
        ["NVDA", "AMD", "AVGO", "QCOM", "AMAT", "LRCX", "KLAC", "TSM", "AAPL", "TSLA", "CAT", "DE", "WMT"],
        "Example: the 21-22 Dec chip export bill sent semis and AI hardware down 5-14% in a day."),
    "Trump post on a company or sector": (True,
        ["Trump Truth Social post company", "Trump says company OR stock OR shares"],
        r"\btrump\b.*\b(truth social|posts?|post on|says|slams|blasts|attacks|threatens|orders|demands|praises)",
        [], "Companies named in the headline are listed below when found."),
    "Fed emergency / banking stress": (True,
        ["Federal Reserve emergency OR unscheduled", "bank failure OR bank run OR FDIC seizes"],
        r"(emergency (rate|cut|meeting|lending|facility)|unscheduled|inter-meeting|bank (failure|run|collapse)|"
        r"fdic (seizes|takes over|closes)|bailout|liquidity facility|discount window|deposit (flight|outflows))",
        ["SPY", "KRE", "JPM", "BAC", "WFC", "C", "SCHW", "TLT", "GLD"],
        "Banking stress spreads fast to regional banks (KRE); March 2023 saw KRE fall ~30% in two weeks."),
    "Oil supply shock": (True,
        ["OPEC+ output OR production cut", "oil tanker attack OR Strait of Hormuz OR Red Sea shipping",
         "oil field OR refinery attack OR pipeline"],
        r"(opec|strait of hormuz|red sea|tankers?|oil (field|facility|facilities|supply|output|production|"
        r"exports?)|refiner(y|ies)|pipeline|crude (output|supply|exports?)|houthis?)",
        ["USO", "XOM", "CVX", "COP", "OXY", "SLB", "DAL", "UAL", "AAL", "FDX"],
        "Oil was what made military shocks big: Abqaiq 2019 oil +12% in a day, Iran war 2026 S&P -7.7% in 20 days."),
    "Industry-wide regulation": (False,
        ["antitrust lawsuit OR DOJ sues OR FTC sues", "EU fine OR regulators ban company"],
        r"(antitrust|doj sues|ftc sues|ftc (bans|blocks)|sues to block|break ?up|monopoly|eu fines?|"
        r"fined|ban on|bans |regulators? (block|ban|order))",
        ["GOOGL", "AAPL", "META", "AMZN", "MSFT", "NVDA"], "Companies named in the headline are listed below when found."),
    "Market halt / major outage": (False,
        ["trading halted exchange OR NYSE OR Nasdaq glitch", "global outage OR cyberattack companies"],
        r"(trading (halt|halted|suspended)|circuit breaker|exchange (outage|glitch)|nyse|nasdaq outage|"
        r"global outage|outage hits|cyberattack|ransomware|systems down)",
        ["SPY", "ICE", "NDAQ", "CRWD", "MSFT", "AMZN"], ""),
    "FDA / drug pricing": (False,
        ["FDA rule OR drug pricing OR Medicare negotiation", "pharma tariffs OR Medicare Advantage rates"],
        r"(drug pric|medicare|medicaid|pharma(ceutical)? tariffs?|most.favou?red.nation|fda (bans|rule|"
        r"rejects|halts|warns|pulls)|pbm|insulin price|vaccine (policy|approval))",
        ["UNH", "HUM", "CVS", "ELV", "CI", "PFE", "MRK", "LLY", "BMY", "ABBV", "MRNA"],
        "Insurer news hits the group at once (Humana and UnitedHealth fell 9-11% on Medicare news in 2024-25)."),
    "Natural disaster / weather": (False,
        ["hurricane landfall Gulf OR Florida", "wildfire utility OR earthquake OR major storm"],
        r"(hurricane|landfall|wildfires?|earthquake|tsunami|tornado outbreak|flooding|winter storm)",
        ["XOM", "VLO", "MPC", "PSX", "ALL", "TRV", "PGR", "EIX", "PCG", "HD", "LOW"],
        "Wildfires hit utilities fast (Edison International -10% in a day, Jan 2025); hurricanes are forecast days ahead."),
}
# market-wrap headlines: they summarise stories already out ("X and Y threaten the year-end rally")
WRAP = ("rally", "year-end", "stocks ", "stock market", "wall street", "futures", "dow ", "s&p 500", "s&p",
        "nasdaq composite", "markets ", "market wrap", "investors ", "traders ", "sell-off", "selloff", "rout",
        "threatening to", "threaten to", "weigh on", "weighs on", "what's moving", "movers", "morning brief",
        "stock market today", "markets today", "trading day", "biggest movers")
STOP = set("a an the of to in on for and or as at by with from after over says say said us u.s. new is are was be "
           "has have its it this that will amid against into up down more than he she they his her who what".split())


def similar(a, b):
    """Two word sets describe the same story: 3+ shared key words and decent overlap, or high overlap."""
    j = len(a & b) / max(1, len(a | b))
    return j >= SAME_STORY or (len(a & b) >= 3 and j >= 0.2)


def _stem(w):
    for suf in ("ing", "ies", "es", "ed", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def words(title):
    """Key words of a headline, lightly stemmed so 'imposes'/'impose' and 'tariffs'/'tariff' match."""
    return {_stem(w) for w in re.findall(r"[a-z0-9']+", title.lower()) if w not in STOP and len(w) > 2}


def outlet_of(source_text, title):
    s = (source_text or title.rsplit(" - ", 1)[-1]).strip().lower()
    for k, v in OUTLETS.items():
        if s == k or s.startswith(k):
            return v
    return None


def gnews(query, hours):
    when = "1h" if hours <= 1 else ("1d" if hours > 6 else f"{int(hours + 0.99)}h")
    url = f"https://news.google.com/rss/search?q={quote_plus(query + ' when:' + when)}&hl=en-US&gl=US&ceid=US:en"
    try:
        root = sb.ET.fromstring(sb.requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"}).content)
    except Exception as e:
        sb.log(f"news feed failed ({query}): {e}")
        sb.health("Google News", False)
        return []
    sb.health("Google News", True)
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        src = item.find("source")
        try:
            ts = pd.Timestamp(item.findtext("pubDate") or "").tz_convert("UTC")
        except Exception:
            continue
        out.append(dict(title=title.rsplit(" - ", 1)[0].strip(), outlet=outlet_of(src.text if src is not None else "", title),
                        link=(item.findtext("link") or "").strip(), ts=ts))
    return out


def fed_feed(hours):
    out = []
    for t, link, when, ts in sb._rss("https://www.federalreserve.gov/feeds/press_all.xml", max_age_h=hours):
        out.append(dict(title=t, outlet="Federal Reserve", link=link, ts=ts, official=True))
    return out


COMMON_CAPS = set("Missile Missiles Attack Attacks Strike Strikes War Drone Drones Explosion Explosions Fire Blast "
                  "Bombing Airstrike Airstrikes Troops Military Navy Army Government Officials Ministry Bank Banks "
                  "Crude Gas Tanker Tankers Shipping Ships Ship Chip Chips Chipmakers Tariff Tariffs Sanctions Trade "
                  "Exports Export Prices Price Shares Rates Rate Inflation Jobs Report Earnings Hurricane Storm "
                  "American Americans Stocks Stock Shares Oil Gold Markets Market Dow Wall Street Investors Traders Global World "
                  "Breaking Exclusive Analysis Watch Here How Why What When Who This That These Top Big "
                  "US U.S U.S. UK EU UN Trump Biden President White House Pentagon Fed Federal Reserve Congress Senate House "
                  "Monday Tuesday Wednesday Thursday Friday Saturday Sunday January February March April May June July "
                  "August September October November December New Breaking Update Live Report Reports Says Officials".split())
ESCALATION = ("retaliat", "declares war", "ground troops", "ground invasion", "second wave", "new strikes",
              "fresh strikes", "more strikes", "launches attack on", "fires missiles", "shoots down", "nuclear",
              "closes strait", "blockade", "invades", "invasion", "launch strikes", "launches strikes",
              "launched strikes", "launch major", "launches major", "launch fresh", "launches fresh", "resumes strikes",
              "resumed strikes", "explosions hit", "explosions rock", "blasts hit", "blasts rock",
              "air defenses activated", "air defences activated")


HEDGED = ("weigh", "consider", "mull", "options", "plans for", "review", "risk of", "avoid", "threat of", "threaten", "fear", "warn", "could", "might", "if ", "vow", "pulling punches",
          "would", "possible", "potential", "prepares for", "brace", "worries of", "worry", "nothing imminent",
          "amid fears", "fears of", "concern")
REACTION = ("uneven support", "support for", "pulling punches", "lawmakers", "democrats", "republicans", " poll",
            "voters", "split over", "divided over", " backs ", "approval", "protest", "reaction", "responds to criticism",
            # a side defending or denying, not a new military action (kept narrow on purpose: "strikes in
            # self-defense" or "denies ceasefire request" must still count, so no bare "defense"/"denies")
            "strictly for defense", "strictly for defence", "only for defense", "only for defence",
            "for defensive purposes", "purely defensive", "rejects claims", "rejects accusations", "rejects us claims",
            "rejects u.s. claims", "dismisses claims", "claims ridiculous", "completely ridiculous", "baseless claims",
            "denies that", "denies it ")


# an actual hit on energy infrastructure is always an escalation (the Ras Tanura / Ruwais attacks on 2 Jan 2027
# were merged into the earlier tanker-ban story and muted as a repeat)
ENERGY_HIT = re.compile(
    r"(strik|struck|attack|hit|drone|missile|fire|blaze|explosion|blast|ablaze)\w*\b.{0,60}\b("
    r"refiner|oil (site|facilit|field|terminal|port|plant|infrastructure)|petrochemical|pipeline|gas (field|plant|facilit)"
    r"|lng (plant|terminal|facilit)|ras tanura|ruwais|abqaiq|fujairah|jubail|ras laffan|yanbu|khurais)"
    r"|(refiner\w*|oil (site|facilit|field|terminal|port)\w*|petrochemical\w*|ras tanura|ruwais|abqaiq|fujairah|jubail"
    r"|ras laffan|yanbu)\b.{0,40}\b(attacked|struck|hit|ablaze|on fire|targeted)")


# a head of state, supreme leader or top commander killed is always an escalation, even when reported as
# "believed killed" (2 Jan 2027: Trump confirming Mojtaba Khamenei's death sent nothing - no escalation word)
LEADER_HIT = re.compile(
    r"\b(supreme leader|ayatollah|khamenei|president|prime minister|head of state|commander|army chief|military chief"
    r"|irgc chief|defen[cs]e minister|leader)\b.{0,80}\b(killed|dead|dies|died|death|assassinat\w*|eliminated|slain)\b"
    r"|\b(kill(s|ed)?|assassinat\w*|eliminat\w*)\b.{0,60}\b(supreme leader|ayatollah|khamenei|president|prime minister"
    r"|irgc chief|army chief|military chief)\b")
LEADER_DENIED = ("alive", "denies", "deny", "not dead", "rumou", "false report", "fake")


def leader_hit(low):
    return bool(LEADER_HIT.search(low)) and not any(d in low for d in LEADER_DENIED)


def esc_pos(low):
    """Position of the first escalation word/phrase in a lower-case headline, or None."""
    pos = [low.find(k) for k in ESCALATION if k in low]
    m = ENERGY_HIT.search(low)
    if m:
        pos.append(m.start())
    return min(pos) if pos else None


def is_escalation(title):
    """Escalation wording that is not hedged. A hedge only counts if it comes before the escalation word:
    "Trump weighs fresh strikes" is hedged, "Iran strikes Ras Tanura, vows more if attacked" is not."""
    low = title.lower()
    if leader_hit(low):
        return True
    p = esc_pos(low)
    if p is None:
        return False
    return not any(0 <= low.find(h) < p for h in HEDGED)


def escalation(g):
    """A real escalation: at least 2 different outlets use escalation words in their headlines, not hedged
    ("avoids risk of retaliation" is not an escalation)."""
    hits = [x for x in g if is_escalation(x["title"])]
    return len({x["outlet"] for x in hits}) >= 2, hits


DEMONYM = {"cuban": "cuba", "cubans": "cuba", "venezuelan": "venezuela", "venezuelans": "venezuela",
           "iranian": "iran", "iranians": "iran", "chinese": "china", "israeli": "israel", "israelis": "israel",
           "russian": "russia", "russians": "russia", "ukrainian": "ukraine", "mexican": "mexico",
           "taiwanese": "taiwan", "saudi": "saudi arabia", "yemeni": "yemen", "syrian": "syria", "havana": "cuba",
           "caracas": "venezuela", "tehran": "iran", "emirati": "uae", "emirates": "uae", "bahraini": "bahrain",
           "kuwaiti": "kuwait", "omani": "oman", "jordanian": "jordan", "qatari": "qatar", "iraqi": "iraq",
           "lebanese": "lebanon", "egyptian": "egypt", "turkish": "turkey", "riyadh": "saudi arabia",
           "baghdad": "iraq", "beirut": "lebanon", "doha": "qatar", "manama": "bahrain", "beijing": "china", "moscow": "russia", "kyiv": "ukraine",
           "taipei": "taiwan", "north korean": "north korea", "pyongyang": "north korea"}


PLACES = set(DEMONYM.values()) | {"israel", "gaza", "lebanon", "iraq", "qatar", "panama", "greenland", "colombia",
                                   "japan", "india", "pakistan", "korea", "philippines", "hormuz", "red sea",
                                   "uae", "bahrain", "kuwait", "oman", "jordan", "egypt", "turkey", "abu dhabi",
                                   "dubai", "erbil", "sharjah"}
# named energy sites: a headline naming one is about that site, whatever else it says
SITES = {"ras tanura", "ruwais", "abqaiq", "fujairah", "jubail", "ras laffan", "yanbu", "khurais", "kharg",
         "bandar abbas", "asaluyeh", "south pars", "shazand", "abadan", "sohar", "jebel ali"}


def entities(title):
    """Proper nouns (places, companies, people) that tell which story a headline is about.
    Headlines Written In Title Case only give known places (Cuba, Iran...), since every word is capitalised there."""
    ws = re.findall(r"[A-Za-z][A-Za-z\.&'-]*", title)
    lowp = " " + re.sub(r"[^a-z ]", " ", title.lower()) + " "
    sites = {x for x in SITES if f" {x} " in lowp}
    return _entities(title, ws) | sites


def _entities(title, ws):
    if not ws or sum(w[0].isupper() for w in ws) / len(ws) > 0.6:
        # Title Case: only known places count, so follow-ups still match the story ("... Cuba Strike")
        low = " " + re.sub(r"[^a-z ]", " ", title.lower()) + " "
        return {v for k, v in DEMONYM.items() if f" {k} " in low} | {p for p in PLACES if f" {p} " in low}
    out = set()
    for i, w in enumerate(ws):
        t = w.strip(".'")
        # the first word counts too (a sentence-case headline often starts with the place: "Cuba warns ..."),
        # unless it is a common word
        if not t[:1].isupper() or len(t) < 3 or t in COMMON_CAPS or t.lower() in STOP:
            continue
        if i == 0 and t.lower() not in DEMONYM and t.lower().endswith(("s", "ing", "ed")):
            continue   # an opening plural or verb ("Explosions heard...", "Rising...") is not a place or company
        out.add(DEMONYM.get(t.lower(), t.lower()))
    return out


MILITARY_MATTERS = re.compile(
    r"(\bu\.?s\.?\b|united states|american|pentagon|trump|nato|china|chinese|taiwan|iran|tehran|israel|saudi|gulf|"
    r"hormuz|red sea|houthi|north korea|venezuela|cuba|declares? war|invad|invasion|nuclear|"
    r"tel aviv|jerusalem|haifa|uae|emirat|abu dhabi|dubai|bahrain|qatar|kuwait|iraq|baghdad|erbil|riyadh|oman|irgc)")
ONGOING_ONLY = re.compile(r"\b(ukraine|ukrainian|kyiv|gaza|sudan|myanmar)\b")


def military_ok(title):
    """Skip the daily headlines of ongoing wars unless the US, NATO, oil or a nuclear angle is involved."""
    low = title.lower()
    if ONGOING_ONLY.search(low) and not re.search(r"(\bu\.?s\.?\b|united states|american|nato|nuclear|oil|declares? war)", low):
        return False
    return bool(MILITARY_MATTERS.search(low))


# actors in almost every US headline: they must not tie two stories together ("Trump ... Cuba" vs "Trump ... Iran")
GENERIC_ENTS = {"trump", "donald", "white", "house", "pentagon", "washington", "u.s", "u.s.", "usa", "america",
                "american", "hegseth", "rubio", "vance", "congress", "senate", "cia", "centcom"}


def story_ents(title):
    return entities(title) - GENERIC_ENTS


def core_ents(g):
    per = [story_ents(x["title"]) for x in g]
    return {p for p in set().union(*per) if sum(p in q for q in per) >= max(1, len(per) / 2)}


def clusters(items):
    groups = []
    for it in sorted(items, key=lambda x: x["ts"]):
        w = words(it["title"])
        e = story_ents(it["title"])
        for g in groups:
            # the story's own places: those in at least half its headlines. Using every place ever named let
            # one bridging headline ("Did Iran supply Cuba with drones?") merge the Iran strikes into the Cuba story
            ge = core_ents(g)
            if e and ge:   # both name a place/company: same story only if they share one
                if e & ge:
                    g.append(it)
                    break
                continue
            if any(similar(w, words(x["title"])) for x in g):
                g.append(it)
                break
        else:
            groups.append([it])
    merged = []
    for g in groups:      # same category + same place/company = same story, however it is worded
        e = core_ents(g)
        for m in merged:
            if e & m[1]:
                m[0].extend(g); m[1] = core_ents(m[0])
                break
        else:
            merged.append([g, e])
    return [m[0] for m in merged]


# company short names that are also everyday words ("national security team" is not Atlassian)
COMMON_NAMES = {"team", "target", "visa", "block", "match", "best", "global", "general", "united", "public",
                "american", "national", "first", "energy", "power", "solar", "health", "southern", "dollar",
                "williams", "baker", "ross", "ralph", "realty", "booking", "progressive", "public storage"}
# commodities in a tariff headline: the stocks most exposed
COMMODITY = {"copper": ["FCX", "SCCO"], "steel": ["NUE", "STLD", "CLF"], "aluminum": ["AA", "CENX"],
             "aluminium": ["AA", "CENX"], "lumber": ["WY", "LPX"], "solar": ["FSLR", "ENPH"],
             "pharmaceutical": ["LLY", "PFE", "MRK", "JNJ"], "drug": ["LLY", "PFE", "MRK", "JNJ"],
             "semiconductor": ["NVDA", "AMD", "AVGO", "TSM", "INTC"], "chip": ["NVDA", "AMD", "AVGO", "TSM", "INTC"],
             "auto": ["GM", "F", "TSLA", "STLA"], "car": ["GM", "F", "TSLA", "STLA"], "vehicle": ["GM", "F", "TSLA", "STLA"],
             "oil": ["XOM", "CVX", "USO"], "rare earth": ["MP"], "uranium": ["CCJ"], "lithium": ["ALB"]}


def name_map():
    m = {}
    try:
        uni = pd.read_csv(sb.HERE / "universe.csv")
    except Exception:
        return m
    for t, n in zip(uni.ticker, uni.name):
        short = re.sub(r"\b(inc|corp|corporation|co|company|plc|ltd|holdings|group|the|class [a-c]|n\.v\.|s\.a\.)\b\.?",
                       "", str(n), flags=re.I).strip(" ,.&")
        if len(short) >= 4 and short.lower() not in COMMON_NAMES:
            m[short.lower()] = t
    m.update({"google": "GOOGL", "alphabet": "GOOGL", "facebook": "META", "meta": "META", "tesla": "TSLA",
              "apple": "AAPL", "amazon": "AMZN", "nvidia": "NVDA", "intel": "INTC", "boeing": "BA",
              "microsoft": "MSFT", "netflix": "NFLX", "walmart": "WMT", "lockheed": "LMT", "exxon": "XOM"})
    return m


INTEL_SPY = re.compile(r"\b(us|u\.s\.|american|israeli|military|pentagon|western|ukrainian|russian|british|uk|"
                       r"defen[cs]e|classified|secret|new|leaked|allied|iranian|chinese)\s+intel\b"
                       r"|\bintel\s+(officials?|reports?|agenc(y|ies)|community|chiefs?|assessments?|sources?|"
                       r"suggests?|shows?|says|indicates?|briefing|failure|sharing)\b", re.I)
INTEL_CO = re.compile(r"\bIntel(\s+(corp|shares?|stock|chips?|ceo|foundry|earnings|inc)\b|'s\s+(chip|ceo|foundry|shares|stock|earnings))", re.I)


def intel_company(titles):
    """'Intel' the company, not 'intel' as in intelligence ("US intel says Iran...")."""
    for t in titles:
        if INTEL_CO.search(t):
            return True
        if re.search(r"\bIntel\b", t) and not INTEL_SPY.search(t):
            return True
    return False


def named_tickers(titles, names):
    found = []
    text = " ".join(titles).lower()
    for n, t in names.items():
        if re.search(r"\b" + re.escape(n) + r"\b", text) and t not in found:
            if n == "intel" and not intel_company(titles):
                continue
            found.append(t)
    return found[:8]


def moves(tickers):
    """Move since the last regular close, using the latest pre-market / regular / after-hours price."""
    if not tickers:
        return ""
    try:
        d = yf.download(tickers, period="5d", interval="5m", prepost=True, progress=False, auto_adjust=False,
                        threads=False)["Close"]
        daily = yf.download(tickers, period="10d", interval="1d", progress=False, auto_adjust=False,
                            threads=False)["Close"]
    except Exception as e:
        sb.log(f"price lookup failed: {e}")
        return ""
    if isinstance(d, pd.Series):
        d, daily = d.to_frame(tickers[0]), daily.to_frame(tickers[0])
    today = datetime.now(sb.NY).date()
    parts = []
    for t in tickers:
        try:
            last = d[t].dropna().iloc[-1]
            dc = daily[t].dropna()
            prev = dc[dc.index.date < today].iloc[-1] if dc.index[-1].date() >= today else dc.iloc[-1]
            parts.append(f"{t} {last / prev - 1:+.1%}")
        except Exception:
            continue
    return ", ".join(parts)


def session_note():
    """Which US session it is now, and what that means for the prices shown."""
    ny = datetime.now(sb.NY)
    hm = ny.hour * 60 + ny.minute
    if ny.weekday() >= 5 or (ny.weekday() == 4 and hm >= 20 * 60):
        return ("Weekend: US exchanges and 24/5 CFDs are closed until the overnight session reopens Sunday "
                "evening New York time. Prices above are Friday's last trades.")
    if 9 * 60 + 30 <= hm < 16 * 60:
        return ""
    if 4 * 60 <= hm < 9 * 60 + 30:
        return "Pre-market session: thin trading, prices above include pre-market trades."
    if 16 * 60 <= hm < 20 * 60:
        return "After-hours session: thin trading, prices above include after-hours trades."
    return ("Overnight: US exchanges closed. Prices above are the last after-hours trades, not your broker's "
            "overnight CFD price - check the live quote. Spreads are wider and stops can gap.")


def main():
    hours = LOOKBACK_H
    if "--hours" in sys.argv:
        hours = float(sys.argv[sys.argv.index("--hours") + 1])
    state = sb.load_state()
    ns = state.setdefault("news", {"sent": [], "day": "", "count": 0})
    today = datetime.now(sb.NY).date().isoformat()
    if ns.get("day") != today:
        ns["day"], ns["count"], ns["fyi"] = today, 0, 0
    cutoff_keep = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=96)
    ns["sent"] = [s for s in ns["sent"] if pd.Timestamp(s["ts"]) > cutoff_keep]
    sent_words = [set(s["words"]) for s in ns["sent"]]
    now = pd.Timestamp.now(tz="UTC")
    names = name_map()
    candidates = []
    for cat, (loud, queries, pattern, exposed, note) in CATS.items():
        items, seen = [], set()
        for q in queries:
            for it in gnews(q, max(hours, CONFIRM_H)):
                key = it["title"].lower()
                if key in seen or it["ts"] < now - pd.Timedelta(hours=max(hours, CONFIRM_H)):
                    continue
                seen.add(key)
                low = " " + it["title"].lower() + " "
                if not it["outlet"] or skipped(low) or not re.search(pattern, low):
                    continue
                if cat != "Market halt / major outage" and any(wd in low for wd in WRAP):
                    continue
                if cat in ("Military / conflict", "De-escalation / airspace reopened") and not military_ok(it["title"]):
                    continue
                if cat == "Military / conflict" and any(r in low for r in REACTION):
                    continue   # political reaction to a strike, not new military action
                items.append(it)
            time.sleep(0.5)
        if cat == "Fed emergency / banking stress":
            items += [it for it in fed_feed(hours) if re.search(pattern, it["title"].lower())]
        for g in clusters(items):
            if max(x["ts"] for x in g) < now - pd.Timedelta(hours=hours):
                continue   # nothing new on this story in the last run window
            outlets = sorted({x["outlet"] for x in g})
            if len(outlets) < MIN_SOURCES and not any(x.get("official") for x in g):
                continue
            w = set().union(*(words(x["title"]) for x in g))
            per = [entities(x["title"]) for x in g]
            ents = set().union(*per)
            # entities that run through the story (in half or more of its headlines); a country named in one side
            # headline ("...and bans Chinese cars") must not tie the story to an older one about that country
            core = {e for e in ents if sum(e in p for p in per) >= max(1, len(per) / 2)}
            escal, esc_hits = escalation(g)
            recent = [s for s in ns["sent"] if s["cat"] == cat and pd.Timestamp(s["ts"]) > now - pd.Timedelta(hours=STORY_MUTE_H)]
            same = [s for s in recent if core & set(s.get("ents", []))]
            if escal and same:
                # an escalation only counts if its headlines are newer than what was already sent on the story
                last = max(pd.Timestamp(s["ts"]) for s in same)
                escal = max(x["ts"] for x in esc_hits) > last
            override = None
            # a leader killed is sent once per story straight away, whatever was sent before and however recently
            lead = [x for x in g if leader_hit(x["title"].lower())]
            lead_new = len({x["outlet"] for x in lead}) >= 2 and not any(s.get("leader") for s in recent)
            if lead_new:
                escal, override = True, lead
            if same and not escal:
                # the story spread to a new country or energy site since the last alert ("Iran hits Ras Tanura"
                # after "Iran bans tankers"): 3+ outlets naming it in newer headlines make it an update
                known = set().union(*(set(s.get("ents", [])) for s in same))
                last = max(pd.Timestamp(s["ts"]) for s in same)
                fresh = [x for x in g if x["ts"] > last]
                byp = {}
                for x in fresh:
                    for pl in (entities(x["title"]) & (PLACES | SITES)) - known:
                        byp.setdefault(pl, set()).add(x["outlet"])
                newp = {pl for pl, o in byp.items() if len(o) >= 3}
                if newp:
                    escal = True
                    override = [x for x in fresh if entities(x["title"]) & newp]
                    core = core | newp
            # a story worded like one already sent is a repeat, unless it escalated (the Iran strikes share most
            # words with the earlier "Trump weighs Iran strikes" alert)
            if not escal and any(similar(w, s) for s in sent_words):
                continue
            if any(similar(w, c[4]) and c[1] == cat for c in candidates):
                continue
            if same and not lead_new and (not escal or any(s.get("update") and pd.Timestamp(s["ts"]) > now - pd.Timedelta(hours=ESC_GAP_H)
                                          for s in same)):
                continue   # same story; only one escalation update per ESC_GAP_H hours gets through
            candidates.append((loud, cat, g, outlets, w, exposed, note, core, override))
    candidates.sort(key=lambda c: (not c[0], -len(c[3])))
    for loud, cat, g, outlets, w, exposed, note, ents, override in candidates:
        if ns["count"] >= MAX_PRIORITY_PER_DAY or (not loud and ns.get("fyi", 0) >= MAX_PER_DAY):
            sb.log("daily news cap reached")
            continue
        first = min(g, key=lambda x: x["ts"])
        wire = ("Reuters", "AP", "Bloomberg")
        # headline shown: the one most like the rest of the story (so a side angle isn't picked), wires first
        best = max(g, key=lambda x: (sum(len(words(x["title"]) & words(y["title"])) for y in g), x["outlet"] in wire))
        titles = [x["title"] for x in g]
        named = named_tickers(titles, names)
        if cat in ("Trump post on a company or sector", "Industry-wide regulation") and not named:
            # no company named: file it under another category whose key words it matches, else drop it
            other = [c for c, v in CATS.items() if c not in ("Trump post on a company or sector", "Industry-wide regulation")
                     and any(re.search(v[2], " " + t.lower() + " ") for t in titles)
                     and (c != "Military / conflict" or any(military_ok(t) for t in titles))]
            if not other:
                continue
            cat = other[0]
            loud, _, _, exposed, note = CATS[cat]
            recent = [s for s in ns["sent"] if s["cat"] == cat and pd.Timestamp(s["ts"]) > now - pd.Timedelta(hours=STORY_MUTE_H)]
            escal, _ = escalation(g)
            same = [s for s in recent if ents & set(s.get("ents", []))]
            if same and (not escal or any(s.get("update") and pd.Timestamp(s["ts"]) > now - pd.Timedelta(hours=ESC_GAP_H)
                                          for s in same)):
                continue
        if cat == "Sanctions / tariffs / export controls":
            text = " ".join(titles).lower()
            hit = [t for k, v in COMMODITY.items() if re.search(r"\b" + k + r"s?\b", text) for t in v]
            if hit:
                exposed = list(dict.fromkeys(hit))   # a copper tariff moves miners, not the default chip list
                if not any(k in text for k in ("chip", "semiconductor")):
                    note = ""
        tick = list(dict.fromkeys(named + exposed))[:10]
        is_update, esc_hits = escalation(g)
        prior = [s for s in ns["sent"] if s["cat"] == cat and set(s.get("ents", [])) & ents
                 and pd.Timestamp(s["ts"]) > now - pd.Timedelta(hours=STORY_MUTE_H)]
        is_update = is_update and bool(prior)
        if override:
            is_update, esc_hits = True, override
        if is_update:
            # newest escalation headline (wires first among the last hour's): the update is about what just happened
            newest = max(x["ts"] for x in esc_hits)
            best = max(esc_hits, key=lambda x: (x["ts"] > newest - pd.Timedelta(hours=1),
                                                x["outlet"] in ("Reuters", "AP", "Bloomberg"), x["ts"]))
        lines = [f"NEWS: {cat.upper()}" + (" - ESCALATION UPDATE" if is_update else ""),
                 best["title"],
                 (f"This headline published {best['ts'].tz_convert(sb.STHLM):%d %b %H:%M} Stockholm "
                  f"(story began {first['ts'].tz_convert(sb.STHLM):%d %b %H:%M}), reported by {len(outlets)} "
                  if is_update else
                  f"First seen {first['ts'].tz_convert(sb.STHLM):%d %b %H:%M} Stockholm, reported by {len(outlets)} ")
                 + f"outlets: {', '.join(outlets[:6])}"]
        if named:
            lines.append("Named in the headlines: " + ", ".join(named))
        mv = moves(tick)
        if mv:
            lines.append("Exposed stocks, move since last close (pre-market/after-hours included): " + mv)
        if note:
            lines.append(note)
        sess = session_note()
        if sess:
            lines.append(sess)
        lines.append("Sources:")
        for x in sorted(g, key=lambda x: x["ts"])[:2]:
            lines.append(f"- {x['outlet']}: {x['link']}")
        lines.append("Information only, not investment advice.")
        try:
            sb.send("\n".join(lines), loud=loud, track=[(t, "News: " + cat, None, None) for t in named])
        except sb.SendError as e:
            sb.log(str(e))
            continue   # not marked as sent: the next run tries again
        ns["sent"].append(dict(ts=now.isoformat(), cat=cat, words=sorted(w), ents=sorted(ents), update=is_update,
                                leader=any(leader_hit(x["title"].lower()) for x in g)))
        sent_words.append(w)
        ns["count"] += 1
        if not loud:
            ns["fyi"] = ns.get("fyi", 0) + 1
    sb.save_state(state)
    sb.log(f"news scan done: {len(candidates)} new stories, {ns['count']} sent today")


if __name__ == "__main__":
    main()
