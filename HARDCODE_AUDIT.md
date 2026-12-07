# Source Hardcode Audit

December 7, 2026. Locations refer to the pre-change checkout at `bb7c697` so removed values remain traceable. The audit covers all 18 tracked files in `src/`. The environment template also contained a deployment-specific Notion database ID, which was removed. Credentials and personal ticker exclusions already came from the environment.

## Deployment settings and schedule logic

| Original location | Hardcoded item and purpose | Change |
| --- | --- | --- |
| `src/config.py:33,76–78`, `src/ledger.py:280,329`, `src/ops.py:39–43,54,132–143` | Repeated `data/portfolio.db` and its `data` directory for database, lock, and backup defaults | Centralized the database default. `PORTFOLIO_DB_PATH` selects the active database and adjacent operational files. |
| `src/gmail_client.py:19–21,191–192` | Gmail IMAP host, TLS port 993, and broker sender address | Exposed `GMAIL_IMAP_HOST`, `GMAIL_IMAP_PORT`, and `DIME_SENDER`. CLI health and both ingest paths use the configured connection. |
| `src/gmail_client.py:231–232,310–311,330–331,356–357,379–380`, `src/backfill.py:77,131`, `src/sync_trades.py:191,562`, `src/sync_monthly.py:372,781` | `INBOX` selected for mail scans, with the same sender defaults repeated in the client | `GMAIL_MAILBOX` and `DIME_SENDER` supply sync defaults. The existing `--mailbox` flag overrides the environment. |
| `src/market_data.py:22,546,561–574`, `src/cli.py:243–255` | `USDTHB=X` identifies the Yahoo USD/THB quote, including health messages | `YAHOO_USD_THB_TICKER` supplies the symbol used by price, history, monthly, and health calls. The quote still needs to represent THB per USD. |
| `src/market_data.py:23`, `src/sync_prices.py:139–145` | Gold assets map to Yahoo `GC=F` | `YAHOO_GOLD_TICKER` supplies the quote for the existing Gold asset class. The quote still needs to represent USD per troy ounce. |
| `src/sync_monthly.py:49,326,337,348`, `src/notion_sync.py:411` | `USD-CASH` names the monthly USD cash holding | `USD_CASH_TICKER` selects the Notion row. Installations that change it should first rename the existing cash row. |
| `src/sync_history.py:31,121,166,304–309`, `src/ledger.py:949–978`, `src/notion_sync.py:59–62,497–503,817–824` | VOO quote and labels plus its SQLite price and portfolio baselines and Notion columns | `BENCHMARK_TICKER` selects the benchmark. VOO keeps its existing columns and SQLite keys. Other benchmarks use their own columns and baselines. |
| `src/sync_monthly.py:48,152,726` | A 0.0001-share discrepancy threshold for statement reconciliation | `SHARE_RECONCILE_TOLERANCE` controls the threshold, including warnings for missing holdings. |
| `src/ops.py:28–31,80,158–160,190–193` and live sync callers | 14-day backup retention, 2 MiB log limit, and default lock, backup, and log paths | `BACKUP_KEEP_DAYS` and `CRON_LOG_MAX_BYTES` control retention and log trimming. Routine filenames remain adjacent to the selected ledger. The health check still previews a fixed tail of the log. |
| `src/sync_catalysts.py:46–47,259,268,447` | 60-day lookahead and 0.5-second delay between Yahoo equity requests | `CATALYST_DAYS_AHEAD` and `CATALYST_REQUEST_DELAY_SECONDS` supply the defaults. `--days-ahead` overrides the horizon for a run. |
| `src/sync_prices.py:51–63,301–305,773` and `src/market_data.py:18–20,355–364` | Fixed Bangkok UTC+7 offset, weekday-only 09:30–16:30 ET price guard, and 09:30/16:00 earnings cutoffs | Bangkok uses its IANA timezone. The NYSE calendar computes sessions, holidays, and early closes for both guards. `PRICE_POST_CLOSE_MINUTES` sets the price grace period. |
| `src/dime_parser.py:204–206,248–256,350–359` and `src/macro_fetcher.py:80–85` | USD/THB statement regex assumed exactly two digits before the decimal. Date regexes limited years to `20xx` and, for some statements, `25xx`. | Statement FX accepts other widths and grouping separators. Date regexes accept four-digit years. The existing unmarked Buddhist-era convention is named explicitly. |
| `src/macro_fetcher.py:36–44,499–503` | Fixed Chrome 131 version advertised to schedule sites. FRED responses were truncated to 50 dates. | The HTML client identifies the project. FRED uses the API response limit and requests future releases explicitly. |
| `src/macro_fetcher.py:450–460,511–515,548–550`, `src/sync_catalysts.py:209–225` | Macro JSON loaded on every run, FRED CPI merged with stale bundled dates, other bundled events always appended, and the direct catalyst helper defaulted to offline data | Live schedules now run by default. Missing months go to live publisher calendars before the emergency JSON is read. Published months keep their live dates. |
| `src/macro_calendar.json:3–240` | 40 specific 2026–2027 FOMC and CPI dates, including repeats inside keys and CPI reference-period text | Emergency data only. Corrected February, July, and October 2027 CPI dates and the late-2027 FOMC meeting against the official schedules. [BLS CPI schedule](https://www.bls.gov/schedule/news_release/cpi.htm) · [Federal Reserve meetings](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm) |

## Provider contracts and fixed project rules

| Original location | Literal and purpose |
| --- | --- |
| `src/notion_sync.py:26–27,589–594,676–806` | `https://api.notion.com/v1`, the `2022-06-28` Notion API version, and the database/page query paths form the API contract the client implements. The version is a protocol pin. |
| `src/notion_sync.py:29–31,571,618–668,690` | 0.35-second Notion write spacing, five retries, a 0.5-second initial backoff, a 30-second request timeout, status codes 429 and 502–504, and 100-row pagination are transport policy and protocol values. |
| `src/macro_fetcher.py:30–35,40–44,98–113,236–245,329–336` | The Federal Reserve FOMC calendar, BLS CPI calendar, FRED release-date endpoint, CPI release ID 10, 10-second timeout, HTML content/language headers, and the 14:00 FOMC and 08:30 CPI Eastern release times are provider contracts. The Fed and BLS parsers use their published HTML headings and selectors. [FRED API](https://fred.stlouisfed.org/docs/api/fred/release_dates.html) |
| `src/macro_fetcher.py:48–85,207–229,375–383`, `src/gmail_client.py:26–40,65–68`, `src/dime_parser.py:220–256,350–359` | HTML void tags, month names, month/day arithmetic, date formats, and the 543-year Buddhist-era conversion describe language and calendar formats. The parser uses year 2400 as the existing heuristic for an unmarked Buddhist year in a textual statement header. |
| `src/gmail_client.py:22–24,244–276` | English/Thai mail subject markers and `FROM`, `SINCE`, header-first PEEK, and RFC822 fetch strings implement the Dime and IMAP formats. |
| `src/dime_parser.py:30–94,95–202,208–218,591–609,753–815` | Dime PDF transaction codes, currency, section/header labels, row shape, subtotal/header token exclusions and faux-bold rules describe the broker format. The offshore ticker pattern admits up to 10 characters. The statement parser prefers pages 2, 3, and 5 onward for funds, cash, and shares, respectively. A material PDF format change can require updates to this parser. |
| `src/market_data.py:24,83–100,113–145` | Yahoo ticker dot-to-hyphen conversion and quote-type mapping to `Equity ETF` or `Individual Stock` follow provider and Notion schemas. Web metadata supplies the favicon domain, with HTTPS as the default scheme and Google's `/s2/favicons` endpoint at size 128. |
| `src/market_data.py:208,519,548–558` | The `1e-9` near-1:1 split tolerance removes numerical noise. The 5-day daily unadjusted quote request supplies the latest and previous closes. |
| `src/ledger.py:17,19–78,80–86,615–669` | The `1e-6` full-exit rule, transaction priorities, status and schema defaults, and zero cost for rewards define accounting behavior and ledger storage. |
| `src/notion_sync.py:33–62,341–503`, `src/sync_prices.py:206–242,502–608`, `src/sync_splits.py:158–164`, `src/sync_trades.py:472–476` | Fixed Notion field names, supported asset classes, ticker metadata labels, schema-defined number precision, and KPI row orders 1–4 are dashboard contracts. Active USD cash uses a unit USD price of 1 and zero USD price return by definition. |
| `src/sync_catalysts.py:49–52,97–118,123–130,166–203` | Emoji defaults, macro and stock event key prefixes, and million/billion/trillion display scales are presentation or deduplication rules. Catalyst collection now admits active individual stocks. |
| `src/ops.py:28–32,55,174,190–207`, `src/cli.py:152,257–262`, `src/sync_prices.py:55,677` | Lock permissions, backup filename matching, keeping half the previous log at a trim, a 200-line error scan with a 120-character preview, and the `cron.log` and `summary.json` names are local operational conventions. |
| `src/notion_sync.py:184–185`, `src/macro_fetcher.py:101–102,354–355`, `src/dime_parser.py:455` | Date literals in examples illustrate timezone equivalence, reference-month rollover, and PDF layouts. They never schedule an event. |

`src/__init__.py` contains only its module docstring. There were no embedded API key values, fixed holding/watchlist tickers, or dated split records in the Python source. Holdings and ticker lists come from SQLite, Notion, broker inputs, or explicit command arguments. The audit also checked `backfill.py`, `sync_splits.py`, and `sync_trades.py` for additional schedule, ticker, and credential literals.

## Original bundled calendar entries

Each source line points to the original date field in `src/macro_calendar.json`. The key with the same date is three lines below it. CPI descriptions contain the preceding reference month.

| Date line | Release | Original date |
| ---: | --- | --- |
| 3 | CPI | 2026-01-13 |
| 9 | FOMC | 2026-01-28 |
| 15 | CPI | 2026-02-11 |
| 21 | CPI | 2026-03-11 |
| 27 | FOMC | 2026-03-18 |
| 33 | CPI | 2026-04-10 |
| 39 | FOMC | 2026-04-29 |
| 45 | CPI | 2026-05-12 |
| 51 | CPI | 2026-06-10 |
| 57 | FOMC | 2026-06-17 |
| 63 | CPI | 2026-07-14 |
| 69 | FOMC | 2026-07-29 |
| 75 | CPI | 2026-08-12 |
| 81 | CPI | 2026-09-11 |
| 87 | FOMC | 2026-09-16 |
| 93 | CPI | 2026-10-14 |
| 99 | FOMC | 2026-10-28 |
| 105 | CPI | 2026-11-10 |
| 111 | FOMC | 2026-12-09 |
| 117 | CPI | 2026-12-10 |
| 123 | CPI | 2027-01-13 |
| 129 | FOMC | 2027-01-27 |
| 135 | CPI | 2027-02-10 |
| 141 | CPI | 2027-03-10 |
| 147 | FOMC | 2027-03-17 |
| 153 | CPI | 2027-04-13 |
| 159 | FOMC | 2027-04-28 |
| 165 | CPI | 2027-05-12 |
| 171 | FOMC | 2027-06-09 |
| 177 | CPI | 2027-06-10 |
| 183 | CPI | 2027-07-13 |
| 189 | FOMC | 2027-07-28 |
| 195 | CPI | 2027-08-11 |
| 201 | CPI | 2027-09-14 |
| 207 | FOMC | 2027-09-15 |
| 213 | CPI | 2027-10-13 |
| 219 | FOMC | 2027-10-27 |
| 225 | CPI | 2027-11-10 |
| 231 | FOMC | 2027-12-08 |
| 237 | CPI | 2027-12-10 |

## New dynamic macro calendar sources

| Catalyst | Source and time |
| --- | --- |
| NFP | FRED release 50 at 08:30 New York time, with coverage from BLS and then the official OMB federal indicators calendar when FRED has not published a month. [FRED Employment Situation](https://fred.stlouisfed.org/release?rid=50) · [BLS Employment Situation](https://www.bls.gov/schedule/news_release/empsit.htm) · [OMB release calendar](https://statspolicy.gov/assets/fcsm/files/docs/OMB_pfei_schedule_release_dates_cy2027.pdf#page=4) |
| PCE | FRED release 54 at 08:30 New York time. BEA's current-year and next-year calendars can supply unpublished months. [FRED Personal Income and Outlays](https://fred.stlouisfed.org/release?rid=54) · [BEA release calendar](https://www.bea.gov/news/schedule/next-year) |
| BOT | The decision date from the official MPC schedule. The parser finds the decision column by its heading and uses a date-only value. [Bank of Thailand MPC schedule](https://www.bot.or.th/en/our-roles/monetary-policy/mpc-meeting.html) |
| Quadruple Witching | The third Friday of March, June, September, or December computed for each year in the requested window. |
