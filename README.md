# Snapback

A free alert bot for large US stocks. Every 15 minutes on weekdays it checks the
S&P 500 and Nasdaq 100 (510 stocks, listed in `universe.csv`) and sends a Telegram
message when something important happens. Each message is written to be pasted
into Claude, which then writes the full analysis.

It gives facts only, never a trade call.

## PRIORITY and FYI alerts

Every message starts with PRIORITY or FYI. PRIORITY messages notify you as usual;
FYI messages arrive silently (no sound or buzz), so they are there when you scroll but
do not interrupt you.

PRIORITY:
- A 7%+ move with fresh company news: an 8-K with earnings, a deal, a write-down, a
  restructuring, a restatement, bankruptcy or a change of control, or a fresh company
  headline when the rest of its sector is not moving the same way.
- A 7%+ move with no news found, or with only commentary or older stories.
- "NEWS NOW OUT" follow-ups where the news came within 6 hours of the move and does not
  point the other way.
- Market-wide summaries (more than 10 stocks at once).
- Important SEC filings (see the list below).

FYI:
- Sector bundles, and stocks whose only headline is shared with a sector-wide move.
- A move whose only filing is a routine one.
- Crypto-linked stocks (MSTR, COIN, HOOD), which mostly follow bitcoin, unless they report earnings.
  This includes their "NEWS NOW OUT" follow-ups.
- "NEWS NOW OUT" follow-ups marked LATE (news more than 6 hours after the move) or where the
  headline points the other way to the move (for example a breach after a jump). Both are
  probably not the cause of the move.

Dropped completely: director appointments and lower-level executive changes, routine
loan and bond paperwork, and deals closing that were announced earlier (with the delisting
or board changes that follow).

## What triggers an alert

**1. Big price moves** (pre-market from 4:00, regular session, after-hours until 20:00 New York)
- A stock down 7% or more, or up 7% or more, versus the last regular-session close.
- Pre-market and after-hours alerts are labelled as such; trading is thin then, so the move can
  change at the open. To filter out stray prints, the last 3 traded 15-minute periods must all
  show the move before it alerts. A stock flagged after-hours or pre-market only alerts again if the move
  grows by another 5 points.
- Alerted once per stock per session, and again only if the move grows by another 5 points.
- If more than 10 stocks trigger at once (a market-wide day), you get one summary instead.

Each price alert contains: the move, price, volume against normal (regular session only),
the S&P 500's move, same-sector stocks moving 4%+ the same way, a first-pass drop type, any
SEC 8-K filings from the last 3 days, recent headlines with links, (for drops) the backtest
base rates, and a Read line:
- SECTOR MOVE - several peers moved the same way.
- COMPANY NEWS - a filing or headline explains it.
- NO NEWS FOUND - the stock moved on its own. The bot keeps checking this stock for 36 hours
  and sends one "SNAPBACK UPDATE - NEWS NOW OUT" message as soon as a filing or headline appears,
  so you can see whether the move came before the news.

**2. Important SEC filings** (also before the open)
A new 8-K from one of these companies with one of these items:

| Item | Meaning |
|---|---|
| 1.01 / 1.02 | Entered or ended a material agreement (routine loan deals are skipped) |
| 1.03 | Bankruptcy or receivership |
| 1.05 | Material cybersecurity incident |
| 2.01 | Completed an acquisition or sale of assets (skipped when it is just an announced deal closing) |
| 2.04 | Event that accelerates a debt obligation |
| 2.05 | Restructuring or exit costs |
| 2.06 | Material impairment |
| 3.01 | Delisting notice |
| 4.01 | Change of auditor |
| 4.02 | Past financial statements can no longer be relied on |
| 5.01 | Change in control |
| 5.02 | CEO, CFO, COO or President leaving, named in the same sentence as the departure (board, pay, deputy and accounting roles are skipped) |

Earnings releases (item 2.02) are not alerted on their own; the Claude morning briefing covers earnings.

## Where the data comes from (all free)

- Prices: Yahoo Finance (via the `yfinance` library)
- Filings: SEC EDGAR full-text search
- Headlines: Yahoo Finance and Google News RSS feeds

## Setup

1. **Telegram bot.** In Telegram, message @BotFather, send `/newbot` and copy the token.
   Send any message to your new bot, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy the `chat` `id`.
2. **Secrets.** In this repository: Settings > Secrets and variables > Actions > New repository secret.
   - `TELEGRAM_TOKEN` - the bot token
   - `TELEGRAM_CHAT_ID` - the chat id
   - `SEC_USER_AGENT` - your name and an email address, for example `Jane Doe jane@example.com`.
     The SEC requires automated tools to identify themselves this way; it is only sent to sec.gov.
3. **Test.** Actions tab > Snapback scan > Run workflow, with mode `test`. You should get a
   Telegram message within a minute. Mode `dry` prints what it would send to the run log.

After that it runs on its own schedule.

## Settings

Repository variables (Settings > Secrets and variables > Actions > Variables):
- `DROP_PCT` - size of drop that triggers a price alert, in percent (default 7)
- `UP_PCT` - size of rise that triggers a price alert, in percent (default 7)
- `LOUD_NO_NEWS_PCT` - a no-news move this big is PRIORITY instead of FYI (default 7)
- `LATE_NEWS_HOURS` - news this many hours after a move is marked LATE in follow-ups (default 6)
- `CRYPTO_TICKERS` - stocks treated as crypto-linked, comma-separated (default MSTR,COIN,HOOD)
- `EXT_CONFIRM_BARS` - pre-market/after-hours periods that must confirm a move (default 3)

Other settings are listed at the top of `snapback.py`.

## Using it with Claude

Copy a whole alert message and paste it into a Claude chat. The "Snapback alert analysis"
skill turns it into the full picture: what happened, why it matters, what the headline leaves
out, who else is affected, the drop type with its historical base rates, and what to watch next.

## Costs and limits

- Free. GitHub gives private repositories 2,000 Actions minutes a month. If every scheduled run
  happened this schedule would use about 1,900; in practice GitHub skips many, so real use is far
  lower. Making the repository public removes the limit.
- GitHub's scheduler can start runs a few minutes late, and Yahoo prices can lag up to 15 minutes,
  so expect alerts 5-30 minutes after a move.
- Yahoo occasionally blocks requests; a failed price scan is retried by the next run.
- `universe.csv` is a fixed list; update it when index membership changes.
- `state.json` records what has already been alerted, so nothing is sent twice. Deleting it
  makes the next run treat all recent filings as already seen (no flood of old alerts).

**Unusual-options scan** (`options_scan.py`, FYI)
Free Yahoo options data for the next 5 weeks of expiries. Flags out-of-the-money (5%+) calls or
puts where one contract traded 1,000+ times, 5x+ its open interest, with $250K+ spent, and these
make up 25%+ of the stock's call (or put) volume.
- Hourly 10:30-15:14 New York (16:30-21:14 Stockholm): NEW bets only, once per stock and side per day.
- Once 15:15-16:30 New York: the day's full list (up to 10 names), marking stocks already flagged earlier.
Retries when Yahoo rate-limits; the log line says how many stocks were skipped. This is a forward test.
Settings: OPT_MIN_VOL, OPT_MIN_RATIO, OPT_MIN_PREMIUM, OPT_MIN_SHARE, OPT_MAX_DAYS, OPT_OTM, OPT_MAX_NAMES, OPT_EVERY_MIN.

**Collateral-drop scan** (`collateral_scan.py`)
Forward test of the backtested setup: a big company falls 7%+ vs the S&P 500 on 3x+ volume (calm market,
at most 3 such stocks that day - the backtest's way to leave out sector-wide days; like the backtest, no
headline is required, it only describes the cause, and sector sell-off stories are not shown as the
leader's own news); one of its 10 most similar stocks (1-year correlation) falls
4-10% vs the S&P 500 on normal volume (<3x, adjusted for time of day) with no earnings within 3 days.
- COLLATERAL WATCH: setup forming, checked every run 10:00-15:14 New York (16:00-21:14 Stockholm), once per stock per day.
  One message per leader lists every stock it drags down (same for SETUP and WATCH ENDED).
- COLLATERAL SETUP: confirmed near the close (15:15-16:30 New York). A watched stock that no longer fits gets
  a short WATCH ENDED note instead.
- DAY 2: the confirmed stock fell another 2%+ the next day.
PRIORITY when the leader's news is not earnings, FYI when it is (DAY 2 is always PRIORITY).
Telegram send failures are retried (4 tries); a message that still fails is not marked as sent, and the
save step runs even if a scan step failed, so nothing is repeated or forgotten.
Settings: COLL_LEADER_PCT, COLL_LEADER_VOL, COLL_PEER_MIN, COLL_PEER_MAX, COLL_PEER_VOL, COLL_TOP_N, COLL_DAY2_PCT.

**Weekly scorecard** (`scorecard.py`, FYI, Fridays 16:00-17:30 New York = 22:00-23:30 Stockholm)
One message with each forward test so far: finished signals, average result vs the S&P 500, share that beat
it, how many are still running, and the backtest figure to compare with. Collateral setups and DAY 2:
5 trading days; options flags: 5 days in the bet's direction; price drops 7%+: 10 days; IPO day-2
breakdowns: the bot's 20-day short results. Test it now: `DRY_RUN=1 python scorecard.py --force`.

**IPO day-2 breakdown scan** (`ipo_scan.py`, PRIORITY)
Forward test: a new US IPO (no SPACs) whose second trading day closes below its first day's low.
Counts only IPOs with $50M+ traded on day 1 (same filter as the backtest); $200M+ is tagged LARGE.
New IPOs come from SEC full-text search for final prospectuses (424B4, last 14 days, refreshed daily
from 08:00 New York); a filer counts only if its first Yahoo price bar is within 10 days of the filing.
- IPO DAY-2 WATCH: during day 2 (12:00-15:14 New York, 18:00-21:14 Stockholm) the price is below the day-1 low.
- IPO DAY-2 BREAKDOWN: after the day-2 close (16:00-17:30 New York) it closed below the day-1 low.
  A watched stock that closed back above gets an FYI WATCH ENDED note.
- IPO RESULT: 20 trading days after the day-3 open, the stock's move vs the S&P 500 (as a short) and the
  running tally of all results.
- IPO FORWARD TEST CHECK: after 15 results, a message if the average is below +2% vs the S&P 500
  (the alert stays on; sent again only after the average recovers and falls back).
Backtest: worked 2019-2026, failed on 2010-2018 (Research log in the tracker), hence a forward test.
Replay past IPOs without sending: `DRY_RUN=1 python ipo_scan.py --replay CAVA,CART`.


## Breaking market news (news_scan.py)

Every run (and hourly at night and on weekends via `news_offhours.yml`) the bot checks Google News and the Fed's
press feed for big news that moves whole groups of stocks:

| Category | Tier |
|---|---|
| Military / conflict (US, NATO, China/Taiwan, oil region; daily headlines of ongoing wars are skipped) | PRIORITY |
| Sanctions, tariffs, export controls | PRIORITY |
| Trump posts naming a listed company (otherwise filed under the matching category) | PRIORITY |
| Fed emergencies and banking stress | PRIORITY |
| Oil supply shocks (OPEC+, tankers, Hormuz, Red Sea, oil facilities) | PRIORITY |
| Industry-wide regulation naming a listed company | FYI |
| Market halts, major outages, cyberattacks | FYI |
| FDA and drug pricing (insurers, pharma) | FYI |
| Natural disasters (hurricanes, wildfires) | FYI |
| De-escalation: airspace bans lifted, eased, loosened or narrowed, ceasefires (US/oil-region conflicts) | FYI |

Rules: known outlets only, no opinion/explainer/speculation headlines, at least 2 outlets on the same story within 12 hours
(the Fed's own feed counts alone), one alert per story (same place or company in the same category is muted for
72 hours unless it escalates; Title Case headlines still match on known places), at most 6 a day.
An escalation update needs 2+ outlets using escalation words in an unhedged way ("avoids risk of retaliation"
does not count). Political-reaction headlines about a strike (support, lawmakers, polls) are skipped. Each alert lists the exposed stocks with their move since the
last close (pre-market and after-hours included); military alerts add the strike backtest base rates.


## Noise rules (28 Dec 2026)

- **Size vs normal:** every price alert shows the move as a multiple of the stock's normal daily swing (60-day
  standard deviation). With no company news, a move under 2.5x normal arrives silently (FYI). `QUIET_X`.
- **Calm stocks:** in regular hours a 5-7% move that is 3x+ normal also alerts, marked "BIG FOR THIS STOCK"
  (silent unless there is company news). `CALM_PCT`, `CALM_X`.
- **Repeats:** a stock with a price alert in the last 14 days gets a line with the alert count, the last alert
  date and price, and the move since. `REPEAT_DAYS`.
- **Item 5.02 filings on their own:** only CEO/CFO exits alert. Sudden exits (effective immediately,
  investigation, interim replacement, no plan) are PRIORITY; planned retirements and successions are FYI;
  directors, unit heads, appointments and pay changes are skipped.
- **Government and regulation headlines** (DOE, EPA, FERC, FCC, executive orders, proposed rules, tax credits,
  Medicare/CMS, bills passing) count as company news.

## Polymarket war-market watch (forward test, FYI only)

`polymarket_watch.py` runs with the news scan (at most every ~30 minutes, day and night). It checks open
Polymarket markets on US military action (strikes, invasions, and "ceasefire continues" markets, where betting
"No" means fighting resumes) and sends a silent FYI when 2+ of these fire in the last 24 hours:

- **Surge:** 8+ new or dormant wallets betting that way ($200+), and 3x their daily average of the prior 6 days
- **Big cheap bet:** a new or dormant wallet bets $2,000+ at an average price of 20c or less
- **New-wallet cluster:** 3+ brand-new wallets created within 6 hours of each other, each betting $500+

New = first Polymarket activity under 7 days before the bet and 80%+ of its bets on that country.
Dormant = 14+ days old, 30 or fewer past actions, none in the 14 days before the bet.
Markets where escalation is already priced above 60% (up to 90%, e.g. the US-Iran ceasefire markets) are watched too,
but only alert on a 5x surge plus a new-wallet cluster, labelled "already expected by the market".
Based on the tracker's Research log (rows 16-20): fired before the Iran (Feb 2026) and Cuba (Dec 2026) strikes,
sometimes early (Venezuela, Iran Jan 2026), about 1 false alarm per 20 markets. Not a trade signal.
State is kept in `pm_state.json`.
