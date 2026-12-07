# AGENTS.md — Dime! Investment Tracking (`dime-investment-tracking`)

> **Role Split:**
> - **Google AI Studio Build:** Implements Python modules, tests, and CLI/cron scripts in this repo.
> - **Gemini (Planner & Reviewer):** Owns architecture, Notion schemas, and audits code before live runs.
> - **Oracle Cloud Ubuntu VPS:** Runs the scheduled cron jobs and stores the local SQLite ledger (`data/portfolio.db`).

---

## 1. Project Goal & Architecture

Automate tracking of a personal US stock & ETF portfolio (KKP Dime! Securities) from Gmail confirmation emails into a local SQLite ledger and sync live prices, FX P/L, and daily snapshots to Notion.

**Core Principle:**
- **SQLite (`data/portfolio.db`)** is the operational source of truth for processed emails, raw trades, and weighted-average cost basis (`Current Shares`, `Cost ($)`, `Cost (฿)`).
- **Notion** is the dashboard and AI/MCP query layer.
- **Zero-Drift Anchor:** Never update portfolio values incrementally. Always compute `Value ($) = Current Shares * Live Price` and `Value (฿) = Value ($) * Live USD/THB` from scratch.

```text
Gmail (no-reply@dime.co.th)
   ├── Confirmation Note PDFs ──▶ [sync_trades.py]  ──▶ SQLite (trades, holdings) ──▶ Notion Trade Logs + Holdings ──▶ Auto Price/KPI Refresh
   └── Monthly Statement PDFs ──▶ [sync_monthly.py] ──▶ Mutual Funds + Page 3 USD-CASH/Dividends + Offshore Share Reconciler
Yahoo Finance (yfinance)      ──▶ [sync_prices.py]  ──▶ Notion Holdings (US + Gold GC=F + Cash FX) + KPI Cards + data/summary.json
Daily EOD (06:00 ICT)         ──▶ [sync_history.py]   ──▶ Notion Portfolio History (incl. VOO Benchmark)
Weekly/Daily Catalysts        ──▶ [sync_catalysts.py] ──▶ Notion Dime Catalysts (Earnings + Ex-Div + FOMC/CPI Macro)
Unified CLI                   ──▶ [python -m src.cli] (health, status, add-split, rename-ticker, sync-* wrappers)
```

---

## 2. Environment & Credentials (`.env`)

Never commit `.env` or `data/`. Keep both in `.gitignore`.

```env
NOTION_TOKEN=ntn_...
NOTION_HOLDINGS_DB_ID=
NOTION_TRADES_DB_ID=
NOTION_HISTORY_DB_ID=
NOTION_KPI_DB_ID=
NOTION_CATALYSTS_DB_ID=

GMAIL_ADDRESS=your_email@gmail.com
GMAIL_APP_PASSWORD=xxxx_xxxx_xxxx_xxxx
DIME_PDF_PASSWORD=                  # Optional: only used if PDF is encrypted
INCLUDE_FEES_IN_COST=true           # true = Total Amount ($147.05), false = Gross Amount ($146.81)
IGNORED_TICKERS=                    # Optional: comma-separated tickers to skip in sync_monthly.py (e.g., KKP US500-UH-E)
FRED_API_KEY=                       # Optional: FRED API key for CPI, NFP and PCE dates
```

---

## 3. Gmail Ingestion & PDF Parsing Rules

### Email Filters
- **Sender:** `no-reply@dime.co.th`
- **Trade Confirmations Subject:** Contains `Confirmation Note` or `ใบยืนยันการซื้อขาย`
- **Monthly Statements Subject:** Contains `Monthly Statement` or `สรุปข้อมูลการลงทุน`
- **Header-First IMAP Fetch:** Fetch headers first via `BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID DATE)]`, filter by Confirmation Note subject and already-processed `Message-ID`s, and only download full `(RFC822)` bodies for unprocessed Confirmation Notes.
- **Empty Confirmation Guard & Non-US Skip:** If a matched Confirmation Note has `0` PDF attachments or parses `0` trades without non-US markers, log a warning and do NOT mark it in `processed_emails`. If the PDF contains Thai Mutual Fund / non-offshore markers (e.g., `กองทุนรวม` or `Mutual Fund`) and `0` USD offshore order rows, log at `INFO` (`"Skipped non-US confirmation note"`) and mark its `Message-ID` in `processed_emails` so it is skipped at header phase on future runs.

### Critical PDF Extraction Rule
- **Use `pdfplumber` for text extraction — DO NOT use `pypdf` for text extraction.** Dime! PDFs use custom font encodings where `pypdf` inserts spaces between every character (`0 1 3 1 5 6`). `pdfplumber` extracts clean tokens (`013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05`).
- If a PDF is password-protected (`reader.is_encrypted`), decrypt in-memory first (e.g., via `pikepdf` or `pypdf` into `BytesIO`) using `DIME_PDF_PASSWORD`, then open with `pdfplumber`.
- Silence `pdfminer` stderr spam with `logging.getLogger("pdfminer").setLevel(logging.ERROR)`.
- **Monthly Statement Faux-Bold Doubling & Latest-Only Parsing:** Dime! Monthly Statement PDFs simulate bold text by doubling every character in bold tokens (e.g., `KKKKPPNNDDQQ110000--UUHH--EE`, `SSCCHHGG`, `++55..4455%%`, `77,,338811..3366`). `src/dime_parser.py` collapses any token `t` where `len(t) >= 2`, `len(t) % 2 == 0`, and `t[0::2] == t[1::2]` to `t[::2]` via `_dedupe_faux_bold_line` (applied once per line) before parsing Mutual Fund and Offshore rows, skips subtotal rows like `รวม Common Stock` to continue through Page 6 `กองทุน ETF` / `ETF`, and `src/sync_monthly.py` normalizes tickers with `re.sub(r"\s+", "", name).upper()` while defaulting to only the most recent Monthly Statement email (`--all` scans older ones) and logging the matched subject + PDF filename at `INFO`.

### Confirmation Note (`Order History`) Layout
Each trade row spans 2 lines in `pdfplumber` output:
```text
013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05
[ARCX] 4,952.24 8.10 0.00 4,960.33
```
- **Line 1:** `Order ID`, `Settlement Date` (`DD/MM/YYYY` → convert to ISO `YYYY-MM-DD`), `Transaction Type` (`BUY` | `SEL` | `SELL` | `REW` | `EXC` | `EXP`), `Ticker` (`SCHG`), `Unit` (`4.4193257`), `Unit Price` (`33.22`), `Currency` (`USD`), `Gross USD` (`146.81`), `Fee incl. VAT USD` (`0.24`), `Withholding Tax USD` (`0.00`), `Total USD` (`147.05`).
- **Line 2:** `[Exchange]` (`[ARCX]`, `[NASDAQ]`, `[NYSE]` — strip/ignore for ticker matching), `Gross THB` (`4,952.24`), `Fee incl. VAT THB` (`8.10`), `Withholding Tax THB` (`0.00`), `Total THB` (`4,960.33`).
- **Effective Date & Partial Fills:** Extract `Effective Date` (or `Trade Date` / `วันที่ทำรายการ`) from the Confirmation Note header when present (falling back to row `Settlement Date`) so T+1 settlement does not misalign with ex-split dates. If the same `(order_id, ticker)` appears multiple times in one PDF (partial fills), disambiguate subsequent fills as `f"{order_id}#{idx}"` (`#2`, `#3`, ...) so SQLite `INSERT OR IGNORE` never drops a fill.
- **Multi-order PDFs:** A single PDF can contain multiple rows under `Order History`. Always parse every row in `Order History`; never read from the Page 2 summary box (`Total Buy` / `Total Sell`).
- **Transaction Type mapping:** Map `SEL` → `SELL`, `BUY` → `BUY`.
- **Monthly Statement Page 3 Cash & Dividends:** `parse_monthly_statement_pages` also extracts `Cash Balance` (USD) and `Cumulative Dividends` (USD) from Page 3 (`Offshore Securities Account Monthly Statement`, handling faux-bold doubled characters) plus `statement_month` (`YYYY-MM`). `sync_monthly.py` stores them in SQLite `monthly_snapshots`, upserts `USD-CASH` in Notion `Dime Investment`, and emits a detailed diagnostic `WARNING` (subject, date, PDF filename, page count) whenever a Monthly Statement parses `0` mutual funds.

---

## 4. Local SQLite Schema (`data/portfolio.db`)

```sql
CREATE TABLE IF NOT EXISTS processed_emails (
  message_id TEXT PRIMARY KEY,
  subject TEXT,
  processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
  order_id TEXT NOT NULL,
  ticker TEXT NOT NULL,
  trade_date TEXT NOT NULL,             -- YYYY-MM-DD
  trade_type TEXT NOT NULL,             -- BUY, SELL, REW, DIVIDEND
  shares REAL NOT NULL,
  price_usd REAL NOT NULL,
  gross_usd REAL NOT NULL,
  fee_usd REAL NOT NULL,
  total_usd REAL NOT NULL,
  gross_thb REAL NOT NULL,
  total_thb REAL NOT NULL,
  fee_thb REAL NOT NULL,
  fx_rate_at_buy REAL NOT NULL,         -- total_thb / total_usd
  withholding_tax_usd REAL DEFAULT 0,
  notion_page_id TEXT,
  PRIMARY KEY (order_id, ticker)
);

CREATE TABLE IF NOT EXISTS holdings (
  ticker TEXT PRIMARY KEY,
  asset_type TEXT,
  status TEXT NOT NULL DEFAULT 'Active',
  current_shares REAL NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  cost_thb REAL NOT NULL DEFAULT 0,
  avg_price_usd REAL NOT NULL DEFAULT 0,
  avg_buy_fx REAL NOT NULL DEFAULT 0,
  realized_pl_usd REAL NOT NULL DEFAULT 0, -- internal SQLite only (never synced to Notion)
  notion_page_id TEXT
);

CREATE TABLE IF NOT EXISTS stock_splits (
  ticker TEXT NOT NULL,
  split_date TEXT NOT NULL,             -- YYYY-MM-DD
  ratio REAL NOT NULL,                  -- e.g., 8.0 for 8:1 split
  PRIMARY KEY (ticker, split_date)
);

CREATE TABLE IF NOT EXISTS monthly_snapshots (
  statement_month TEXT PRIMARY KEY,     -- YYYY-MM
  cash_usd REAL NOT NULL DEFAULT 0,
  cumulative_dividends_usd REAL NOT NULL DEFAULT 0,
  usd_thb REAL,
  recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_state (
  key TEXT PRIMARY KEY,                 -- e.g., last_usd_thb, last_price_sync_at, voo_base_price, portfolio_base_pl_pct
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

---

## 5. Accounting & FX Math Rules

1. **Cost Convention (`INCLUDE_FEES_IN_COST`):**
   - If `true`: `trade_cost_usd = total_usd`, `trade_cost_thb = total_thb`.
   - If `false`: `trade_cost_usd = gross_usd`, `trade_cost_thb = gross_thb`.
2. **Weighted-Average Cost Basis (matches Dime! app):**
   - On `BUY`:
     - `current_shares += shares`
     - `cost_usd += trade_cost_usd`
     - `cost_thb += trade_cost_thb`
     - `avg_price_usd = cost_usd / current_shares`
     - `avg_buy_fx = cost_thb / cost_usd`
   - On `REW` (reward shares):
     - `current_shares += shares` (at `$0` / `฿0` cost)
     - `avg_price_usd = cost_usd / current_shares`
     - `avg_buy_fx = cost_thb / cost_usd` (if `cost_usd > 0`, else `0`)
     - `status = 'Active'`
   - On `SELL`:
     - `realized_pl_usd += sell_proceeds_usd - (min(shares, max(current_shares, 0)) * avg_price_usd)` (accumulated and preserved in SQLite only, even across full exits and re-buys; `cost_thb`, `avg_buy_fx`, and `realized_pl_usd` remain internal to SQLite)
     - `cost_usd -= shares * avg_price_usd`
     - `cost_thb -= shares * avg_price_usd * avg_buy_fx`
     - `current_shares -= shares`
     - (`avg_price_usd` and `avg_buy_fx` remain unchanged on partial sells.)
   - **Replay Ordering:** `recompute_holding` orders trades by `trade_date ASC, CAST(order_id AS INTEGER) ASC, order_id ASC`, placing `BUY`/`REW` before `SELL` on identical date & order_id, and `SPLIT` events before same-day trades.
   - On `SPLIT` (merged chronologically with trades by `date ASC`; split precedes same-day trades):
     - `current_shares *= ratio`
     - `avg_price_usd /= ratio`
     - (`cost_usd`, `cost_thb`, and `avg_buy_fx` remain unchanged.)
   - **Full Exit Guard:** If `current_shares <= 1e-6`, clamp `current_shares = 0`, `cost_usd = 0`, `cost_thb = 0`, `avg_price_usd = 0`, `avg_buy_fx = 0`, and set `status = 'Closed'` (and emit a warning log if `current_shares < -1e-6`). Never delete closed rows (preserves `Trade Logs` relations and enables clean `Closed` → `Active` reactivation on re-buy without duplicating Notion rows).
3. **FX Gain/Loss Decomposition (Live Sync):**
   - `Value ($) = current_shares * live_price_usd`
   - `Value (฿) = Value ($) * live_usd_thb`
   - `Stock P/L (฿) = (Value ($) - cost_usd) * live_usd_thb`
   - `FX P/L (฿) = cost_usd * (live_usd_thb - avg_buy_fx)`
   - `Total P/L (฿) = Stock P/L (฿) + FX P/L (฿) = Value (฿) - cost_thb`

---

## 6. Notion Database Schemas (Exact Property Names)

### `Dime Investment` (`NOTION_HOLDINGS_DB_ID`)
- `Ticker` (title) — Clean symbol (`SCHG`, `VOO`, `BRK.B`; note Yahoo Finance uses `BRK-B`, so map `.` → `-` when querying `yfinance`!)
- `Asset Name` (rich_text)
- `Asset Type` (select) — `Individual Stock`, `Equity ETF`, `Bond / Cash ETF`, `Mutual Fund`, `DR`, `Gold`, `Crypto`, `Cash`
- `Status` (select) — `Active`, `Closed`
- `Current Shares` (number)
- `Avg Price USD` (number)
- `Cost ($)` (number)
- `Current Price USD` (number)
- `Value ($)` (number)
- `Value (฿)` (number)
- `P/L ($)` (formula — **read-only**, do NOT write via API)
- `P/L %` (number — store as decimal, e.g., `0.1145` for `11.45%`)
- `Daily %` (number — store as decimal, e.g., `0.0052` for `0.52%`)
- `Notes` (rich_text — used e.g. by `USD-CASH` `"As of YYYY-MM statement"`)
- `Last Synced` (date)
- `Trade Logs` (relation → `Dime Trade Logs`)

> **Asset Type Guard:** `sync_prices.py` MUST ONLY fetch Yahoo Finance prices for rows where `Status == "Active"` AND `Asset Type` is in `{"Individual Stock", "Equity ETF", "Bond / Cash ETF", "Gold"}` (mapping `Gold` rows such as `MTS-GOLD` to `GC=F` in the single `yf.download` batch, pricing `Value ($) = Current Shares * GC=F` and `Value (฿) = Value ($) * USDTHB=X`). For active `Asset Type == "Cash"` rows (such as `USD-CASH`), `sync_prices.py` keeps `Value ($) = Current Shares`, `Current Price USD = 1.0`, `P/L % = 0`, and live-updates `Value (฿) = Value ($) * USDTHB=X` without querying `yfinance` for them. Never patch `Mutual Fund`, `DR`, or `Crypto` in `sync_prices.py` (`Mutual Fund` and `USD-CASH` balances are synced via `sync_monthly.py`). When computing portfolio totals (`total_value_usd`, `total_value_thb`, `total_cost_usd`, `active_count`) for `Dime KPI Cards` and `Dime Portfolio History`, both `sync_prices.py` and `sync_history.py` MUST also include existing `Value ($)`, `Value (฿)`, and `Cost ($)` from all other `Status == "Active"` non-priced rows so KPI totals and daily snapshots match the full Notion dashboard.
>
> **Auto-Logo & Metadata on New Tickers:** When `sync_trades.py` creates a brand-new `Dime Investment` page, it performs a one-time `yf.Ticker(yahoo_sym).info` lookup to populate the page external icon (`https://www.google.com/s2/favicons?domain={domain}&sz=128`, omitted gracefully if unavailable), `Asset Name` (`shortName` / `longName`), and `Asset Type` (`Equity ETF` if `quoteType == "ETF"`, else `Individual Stock`).

### `Dime Trade Logs` (`NOTION_TRADES_DB_ID`)
- `Name` (title) — e.g. `BUY SCHG · 2026-11-17`
- `Order ID` (rich_text)
- `Date` (date)
- `Type` (select) — `BUY`, `SELL`, `DIVIDEND`, `DEPOSIT`, `WITHDRAWAL`
- `Investment` (relation → `Dime Investment`)
- `Shares` (number)
- `Price USD` (number)
- `Total USD` (number)
- `Total THB` (number)
- `FX Rate` (number)
- `Fee & VAT (THB)` (number)
- `Withholding Tax USD` (number)

### `Dime Portfolio History` (`NOTION_HISTORY_DB_ID`)
- `Snapshot` (title) — `YYYY-MM-DD`
- `Date` (date)
- `Value USD` (number)
- `Value THB` (number)
- `Cost USD` (number)
- `P/L USD` (number)
- `P/L %` (number — decimal)
- `USD/THB` (number)
- `Portfolio Return %` (number — 6 decimals; `(1 + current_pl_pct) / (1 + portfolio_base_pl_pct) - 1`, starting at `0.00%` on baseline date)
- `VOO Price` (number — 2 decimals; always fetched in `sync_history.py`)
- `VOO Return %` (number — 6 decimals; `(voo_price - voo_base_price) / voo_base_price`, starting at `0.00%` on baseline date)
- `Alpha vs VOO %` (number — 6 decimals; `portfolio_return_pct - voo_return_pct`)

### `Dime KPI Cards` (`NOTION_KPI_DB_ID`)
Update the 4 existing rows matched by `Order` (`1..4`):
- `Order = 1`: `Metric = "Total Value (USD)"`, `Value = "$9,388.56"`, `Detail = "Cost $9,046.91"`
- `Order = 2`: `Metric = "Total Value (THB)"`, `Value = "฿316,395"`, `Detail = "FX 33.70 THB/USD"`
- `Order = 3`: `Metric = "Unrealized P/L"`, `Value = "+$106.79 (+1.18%)"`, `Detail = "+฿3,633 · 23 active holdings"`
- `Order = 4`: `Metric = "Sync Status"`, `Value = "Live · 16:45 ICT"`, `Detail = "Today +$24.10 (+0.26%)"`

### `Dime Catalysts` (`NOTION_CATALYSTS_DB_ID` — optional)
Idempotently upserted by `Event Key` via `python -m src.cli sync-catalysts [--dry-run] [--days-ahead 60]`.
- `Event` (title) — e.g., `NVDA Earnings`, `MA Ex-Dividend`, `FOMC Rate Decision`
- `Date` (date) — ISO date or a timezone-aware US macro release timestamp.
- `Type` (select) — `Earnings`, `Ex-Dividend`, `Macro`
- `Ticker` (relation → `Dime Investment` — set for individual stock events, omitted for Macro)
- `Details` (rich_text) — EPS/revenue estimates (prefixed with `BMO` / `AMC` when confirmed), dividend pay date, or macro release note
- `Event Key` (rich_text) — deterministic key (e.g., `EARNINGS:NVDA:2027-02-26`, `EXDIV:MA:2027-01-08`, `MACRO:FOMC:2026-12-09`)
- Individual stock events inherit normalized external or emoji holding icons, with 📈 and 💵 fallbacks. FOMC and BOT use 🏛️. CPI, NFP, PCE, and Quadruple Witching use 📊.
- FOMC comes from the Federal Reserve. CPI, NFP, and PCE use FRED release IDs 10, 50, and 54, respectively. BLS and the OMB federal indicator schedule can supply unpublished CPI and NFP months. BEA can supply unpublished PCE months. The bundled JSON is an emergency schedule.
- US releases use New York time, at 14:00 for FOMC and 08:30 for CPI, NFP, and PCE. BOT uses the decision date from the official MPC schedule. Quadruple Witching uses the third Friday of each quarter-end month. The default horizon is 60 days.

---

## 7. Engineering & API Constraints

- **Rate Limiting:** Notion API limit is ~3 req/s. Sleep `0.35s` between write requests, implement exponential backoff on HTTP `429`, and diff rounded values before patching so unchanged rows are skipped.
- **NY Market-Hours Guard & Silent-Failure Visibility:** `sync_prices.py` uses the NYSE session calendar for regular sessions, holidays, and early closes, plus a configurable 30-minute post-close refresh window. `--force` bypasses the guard. It caches the last known live `USD/THB` rate in SQLite `app_state` (`last_usd_thb`) and falls back to it with a `WARNING` if `USDTHB=X` transiently fails. KPI Card #4 (`Sync Status`) is only updated when at least one holding changed, `--force` is set, or a warning/error occurred — appending ` · ⚠️ Check cron.log` in `Detail` whenever fallback FX or a sync error happens. Live `sync_prices.py` runs also write an atomic `data/summary.json` snapshot.
- **Auto Post-Trade/Split Price Refresh:** Live `sync_trades.py --sync-notion` and `sync_splits.py` runs automatically invoke `run_sync_prices(..., force=True)` whenever `>= 1` trade or split was synced to Notion (skipped in `--dry-run`).
- **OCI Operational Safety (`src/ops.py` & `src/cli.py`):** All live sync/mutation commands acquire an `fcntl.flock` lock (`data/.sync.lock`), take rolling 14-day SQLite backups (`data/backups/portfolio-YYYY-MM-DD.db`, auto-pruned) before live writes, and keep `data/cron.log` trimmed under 2 MB. `python -m src.cli` provides unified commands: `health`, `status`, `add-split TICKER YYYY-MM-DD RATIO`, `rename-ticker OLD NEW`, plus `sync-trades`, `sync-prices`, `sync-splits`, `sync-history`, `sync-monthly`, `sync-catalysts`, and `backfill`.
- **Ticker Mapping:** Dime! uses `BRK.B`; Yahoo Finance uses `BRK-B`. Always normalize `.` → `-` when calling `yfinance`, while keeping the Notion `Ticker` as `BRK.B`. `Asset Type == "Gold"` rows map to `GC=F` in the single `yf.download` batch.
- **Dry-Run Flag:** Every sync/mutation script (`sync_trades.py`, `sync_prices.py`, `sync_history.py`, `sync_monthly.py`, `sync_splits.py`, `sync_catalysts.py`, `backfill.py`, `cli.py add-split`, `cli.py rename-ticker`) must support `--dry-run` so changes can be audited before writing to SQLite or Notion.

---

## 8. Implementation Milestones

1. **Milestone 1 — Core Ledger & PDF Parser:** `config.py`, `ledger.py` (SQLite), `dime_parser.py` (`pdfplumber`), + `pytest` unit tests using sample `Order History` text.
2. **Milestone 2 — Gmail Ingestion & Backfill:** `gmail_client.py` (IMAP + App Password), `sync_trades.py`, `backfill.py` (with `--dry-run`).
3. **Milestone 3 — Market Data & Notion Sync:** `market_data.py` (`yfinance` + `USDTHB=X`), `notion_sync.py`, `sync_prices.py`, `sync_history.py`.
4. **Milestone 4 — KPI THB, Auto-Logos, Live Gold & Monthly Statement Reconciler:** THB P/L on KPI Card #3, one-time `yfinance` favicon/metadata on new tickers, quiet INFO skip + `processed_emails` marking for non-US confirmation notes, live Gold (`GC=F`) pricing, and `sync_monthly.py` (Page 2 Mutual Fund sync + Pages 5–6 Offshore share reconciler + `IGNORED_TICKERS`).
5. **v2.0 Polish & Hardening:** Page 3 USD Cash/Dividends + `monthly_snapshots` + `USD-CASH` Notion upsert & live Cash FX sync, numeric Order ID sorting, internal `realized_pl_usd`, Effective Date + same-PDF partial fills, auto post-trade/split price refresh, cached `USD/THB` fallback + KPI Card #4 `⚠️ Check cron.log`, `data/summary.json`, `ops.py` (`flock`, 14-day rolling backups, 2 MB log trim), and unified `cli.py` (`health`, `status`, `add-split`, `rename-ticker`, sync wrappers).
6. **v3.0 Catalysts Calendar & VOO Benchmark + Alpha:** Optional `NOTION_CATALYSTS_DB_ID`, `Portfolio Return %` + `VOO Price` + `VOO Return %` + `Alpha vs VOO %` benchmark tracking in `sync_history.py` (persisting `voo_base_price` and `portfolio_base_pl_pct` in SQLite `app_state`), `src/macro_calendar.json` (2026–2027 FOMC & US CPI dates), `src/sync_catalysts.py` (polite 0.5s per-ticker `yfinance` `.calendar` extraction + macro events + idempotent `Event Key` Notion upserts), and `python -m src.cli sync-catalysts`.
7. **v3.1 Catalysts Polish:** Auto-icons & automatic icon backfills on `Dime Catalysts` (copying normalized `external`/`emoji` icons from `Dime Investment` with `📈`/`💵`/`🏛️`/`📊` fallbacks while ignoring expiring Notion `file` S3 icons), live official Federal Reserve FOMC & BLS US CPI HTML fetching via `src/macro_fetcher.py` with independent per-source fallback to `src/macro_calendar.json`, DST-aware `America/New_York` release timestamps (`14:00 ET` FOMC, `08:30 ET` CPI) with UTC-instant Notion date diff normalization, and confirmed `BMO`/`AMC` earnings timing prefixing.

---

## 9. Continuous Working Memory

> **Update Often:** Append to this section every time you edit code, finish a milestone, fix a bug, or discover a quirk/gotcha (PDF edge cases, Notion API behavior, accounting nuances, or test findings). Keep entries concise, factual, and date-stamped so future sessions start with full context.

### 2026-11-28 — Workspace Setup & Milestone 1 (Core Ledger + PDF Parser)
- **Implemented:** `.gitignore` (ignores `.env`, `data/`, `.venv/`, `__pycache__/`, `.pytest_cache/`, `*.py[cod]`), `requirements.txt` (`pdfplumber`, `pypdf`, `python-dotenv`, `pytest`, `yfinance`, `httpx`), `src/__init__.py`, `src/config.py`, `src/dime_parser.py`, `src/ledger.py`, `tests/test_parser.py`, `tests/test_ledger.py`.
- **Key Design Decisions:**
  - Added `gross_thb REAL NOT NULL` to SQLite `trades` (plus a `PRAGMA table_info` migration check) so `INCLUDE_FEES_IN_COST=false` cleanly uses `gross_thb` alongside `gross_usd`.
  - `Ledger.record_trade()` uses idempotent `INSERT OR IGNORE` on `PRIMARY KEY (order_id, ticker)` and triggers `recompute_holding(ticker)` which replays all trades ordered by `trade_date ASC, order_id ASC` (making backfills 100% order-independent).
  - `compute_position_valuation()` computes zero-drift USD/THB values and verifies `Stock P/L (฿) + FX P/L (฿) == Value (฿) - Cost (฿)`.
- **Audit Findings (Real `dimebuy.pdf` passed):**
  - Added `REW` (reward shares) support in `src/ledger.py`: adds shares at `$0` / `฿0` cost, updates `avg_price_usd`, preserves `avg_buy_fx` (or `0.0` if `cost_usd == 0`), and sets `status = 'Active'`.
  - Tightened `SELL` full-exit guard to `current_shares <= 1e-6` (clamping to `0` and `Closed`) and added a warning log whenever `current_shares < -1e-6` (oversell).
  - Silenced noisy `pdfminer` stderr logs in `src/dime_parser.py` via `logging.getLogger("pdfminer").setLevel(logging.ERROR)`.

### 2026-11-28 — Milestone 2 (Gmail IMAP → SQLite & Backfill)
- **Implemented:** `src/gmail_client.py`, `src/sync_trades.py`, `src/backfill.py`, `tests/test_gmail_sync.py`.
- **Key Design Decisions:**
  - `GmailClient` opens `INBOX` read-only (`readonly=True`), searches via `FROM "no-reply@dime.co.th"` (plus locale-independent `SINCE DD-Mon-YYYY` when `--since` is passed), decodes RFC 2047 UTF-8/MIME headers (`Confirmation Note` or `ใบยืนยันการซื้อขาย`), and extracts all `.pdf` / `application/pdf` attachments while ignoring Monthly Statements and non-PDF attachments.
  - `--dry-run` uses `Ledger.open_dry_run_copy()` (`sqlite3` URI `mode=ro` + `backup()` into `:memory:`) so zero writes happen to disk and nonexistent DB paths aren't created, while still previewing exact weighted-average holdings.
  - `sync_trades.py` supports `--dry-run`, `--limit N`, `--since YYYY-MM-DD`, `--db`, and `--mailbox`; failed PDF parses are logged and NOT marked in `processed_emails` so they can be retried.
  - `backfill.py` wraps full historical sync and prints a cross-check holdings table (`ticker`, `current_shares`, `avg_price_usd`, `cost_usd`, `cost_thb`, `avg_buy_fx`, `status`) for verification against `Dimemonth.pdf`.
- **Verification:** All 19 `pytest` tests pass locally (mocked IMAP, no live Gmail/Notion calls). Next up: Milestone 3 (`market_data.py`, `notion_sync.py`, `sync_prices.py`, `sync_history.py`).

### 2026-11-28 — IMAP Hardening & Milestone 3 (Market Data + Notion Sync)
- **IMAP Hardening:**
  - Updated `src/gmail_client.py` to fetch headers first (`BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID DATE)]`), filter by Confirmation Note subject + `skip_message_ids` callback, and only download `(RFC822)` for unprocessed Confirmation Notes.
  - Updated `src/sync_trades.py` so Confirmation Notes with `0` PDF attachments or `0` parsed trades log a warning and are NOT marked in `processed_emails`.
- **Milestone 3 Implemented:** `src/market_data.py`, `src/notion_sync.py`, `src/sync_prices.py`, `src/sync_history.py`, `--sync-notion` support in `src/sync_trades.py` and `src/backfill.py`, SQLite `notion_page_id` helpers in `src/ledger.py`, and `tests/test_market_and_notion.py`.
- **Key Design Decisions:**
  - `market_data.py` batch-downloads US equities/ETFs + `USDTHB=X` via `yfinance`, normalizes `.` → `-` (`BRK.B` → `BRK-B`) while keeping original Notion ticker keys, and computes `Daily %` from latest vs previous close.
  - `notion_sync.py` enforces a `0.35s` throttle between Notion write requests (`POST`/`PATCH`), exponential backoff on HTTP `429` (respecting `Retry-After`), never writes read-only formula `P/L ($)`, and diffs rounded values (`volatile_keys={"Last Synced"}` for price updates) to skip unchanged rows.
  - `sync_prices.py` strictly guards updates to `Status == "Active"` AND `Asset Type in {"Individual Stock", "Equity ETF", "Bond / Cash ETF"}`, computes zero-drift `Value ($)`, `Value (฿)`, `P/L %`, `Daily %`, `Last Synced`, plus Stock/FX P/L decomposition, and updates the 4 rows in `Dime KPI Cards` (`Order 1..4`).
  - `sync_history.py` upserts one daily snapshot row (`Snapshot = YYYY-MM-DD`) into `Dime Portfolio History` with `--dry-run` and diff-skip.
- **Verification:** All 27 `pytest` tests pass locally (mocked `yfinance`, `httpx`, and `imaplib` — covering `BRK.B` → `BRK-B`, non-US Asset Type guard, HTTP 429 retry, diff-skip, `--dry-run` zero writes, header-first IMAP skipping, and 0-PDF/0-trade guard; zero live Gmail/Notion calls).

### 2026-11-28 — Milestone 3 Audit Fixes (`sync_prices.py` & `sync_history.py`)
- **NY Market-Hours & KPI #4 Guard (`src/sync_prices.py`):**
  - Added `is_ny_market_hours()` using `zoneinfo.ZoneInfo("America/New_York")`: skips cleanly (zero Notion/yfinance calls) outside Mon–Fri `09:30–16:30 ET` unless `--force` is passed.
  - Guarded KPI Card #4 (`Sync Status`) so it only patches when `updated_count > 0` or `--force` is set.
- **Full-Portfolio Totals (`src/sync_prices.py` & `src/sync_history.py`):**
  - Kept the strict US Asset Type guard for fetching/patching prices, while aggregating existing `Value ($)`, `Value (฿)`, and `Cost ($)` from all other `Status == "Active"` non-US rows (e.g., `Mutual Fund`, `Gold`, `DR`, `Crypto`, `Cash`) into `Dime KPI Cards` and `Dime Portfolio History` totals (`Closed` rows remain excluded).
- **Verification:** Expanded `tests/test_market_and_notion.py` with NY market-hours guard (`--force` vs weekend/off-hours), KPI Card #4 change guard, and non-US active aggregation in both KPI Cards & Portfolio History (all 29 `pytest` tests passing locally).

### 2026-11-28 — Milestone 4 (THB KPI, Auto-Logos, Non-US Quiet Skip, Live Gold & Monthly Statement Sync)
- **KPI Card #3 THB P/L (`src/sync_prices.py`):** Updated `build_kpi_card_specs()` so `Order = 3` (`Unrealized P/L`) displays both USD and THB P/L (`Value = "+$106.79 (+1.18%)"`, `Detail = "+฿3,633 · 23 active holdings"`).
- **Auto-Logo & Metadata on New Tickers (`src/market_data.py`, `src/notion_sync.py`, `src/sync_trades.py`):** Added `fetch_ticker_metadata()` (`yf.Ticker(yahoo_sym).info`) and `icon` support on `NotionSyncClient.create_page()`. Creating a brand-new `Dime Investment` page now sets Google S2 external favicon (omitted gracefully if unavailable), `Asset Name` (`shortName`/`longName`), and `Asset Type` (`Equity ETF` when `quoteType == "ETF"`, else `Individual Stock`).
- **Quiet Non-US Confirmation Skip (`src/dime_parser.py`, `src/sync_trades.py`):** Added `is_non_us_confirmation_text()` detecting Thai Mutual Fund / non-offshore markers (`กองทุนรวม`, `Mutual Fund`, etc.). Matched Confirmation Notes with `0` USD order rows and non-US markers now log at `INFO` (`"Skipped non-US confirmation note"`) and mark `processed_emails` so they are skipped at IMAP header phase on future runs.
- **Live Gold Pricing (`src/market_data.py`, `src/notion_sync.py`, `src/sync_prices.py`, `src/sync_history.py`):** Added `LIVE_PRICED_ASSET_TYPES` (US equities/ETFs + `Gold`) and `symbol_overrides` mapping `Asset Type == "Gold"` (e.g., `MTS-GOLD`, shares in troy oz) to `GC=F` in the single `yf.download` batch (`Value ($) = Current Shares * GC=F`, `Value (฿) = Value ($) * USDTHB=X`).
- **Monthly Statement Mutual Fund Sync + Share Reconciler (`src/config.py`, `.env.example`, `src/dime_parser.py`, `src/gmail_client.py`, `src/sync_monthly.py`):**
  - Added `IGNORED_TICKERS` (comma-separated `.env` list) to `Config.ignored_tickers`.
  - Added Monthly Statement IMAP header-first fetcher (`Monthly Statement` / `สรุปข้อมูลการลงทุน`) and `pdfplumber` page parser (`parse_monthly_statement_pages`) for Page 2 Mutual Funds and Pages 5–6 Offshore US Stock/ETF share counts.
  - `src/sync_monthly.py` (`--dry-run`, `--pdf`, `--since`, `--db`, `--mailbox`) updates matching Notion Mutual Fund rows (`Current Shares`, `Value (฿)`, `Value ($)`, `P/L %`, `Status = Active`, `Last Synced`) with diff-skip while skipping `IGNORED_TICKERS`, and reconciles Offshore US share counts against SQLite (emitting a `WARNING` for any mismatch `> 1e-4`, e.g., stock splits like `SNDK`).
- **Verification:** Added unit tests across `tests/test_ledger.py`, `tests/test_parser.py`, `tests/test_gmail_sync.py`, `tests/test_market_and_notion.py`, and new `tests/test_monthly_sync.py` (all 37 `pytest` tests passing locally with zero live Gmail/Notion calls).

### 2026-11-28 — Milestone 4 Audit Fix (Real Monthly Statement Faux-Bold & Whitespace Normalization)
- **Faux-Bold Deduplication & Column Parsing (`src/dime_parser.py`):** Real Dime! Monthly Statement PDFs simulate bold text by doubling every character in bold tokens (`KKKKPPNNDDQQ110000--UUHH--EE`, `SSCCHHGG`, `++55..4455%%`, `77,,338811..3366`) and include a Portfolio Weight `%` column (and signed Return THB column on Mutual Funds). Added `_dedupe_faux_bold_line()` (applied once per line in `parse_monthly_statement_pages` so both `parse_monthly_statement_text` and `parse_monthly_statement_pdf` clean lines without double-deduping short tokens like `AA`), and updated Mutual Fund / Offshore regexes to accept the optional weight `%` and signed return columns.
- **Whitespace-Normalized Ticker Matching (`src/sync_monthly.py`):** Added `normalize_ticker_key()` (`re.sub(r"\s+", "", name).upper()`) for matching Mutual Fund names against both Notion `Dime Investment` tickers (`KKPNDQ100-UH-E` ↔ `KKP NDQ100-UH-E`) and `IGNORED_TICKERS` (`KKPUS500-UH-E` ↔ `KKP US500-UH-E`).
- **Verification:** Added `test_faux_bold_real_monthly_statement_lines_and_whitespace_normalized_matching` in `tests/test_monthly_sync.py` using the real doubled-character Mutual Fund and Offshore lines (all 38 `pytest` tests passing locally).

### 2026-11-28 — Stock Split Support, Latest-Only Monthly Sync & Page 6 ETFs
- **Automatic Stock Split Support (`src/ledger.py`, `src/market_data.py`, `src/sync_splits.py`, `src/sync_trades.py`, `src/sync_prices.py`):**
  - Added `stock_splits (ticker, split_date, ratio)` table, `record_split()`, `get_splits()`, `get_earliest_trade_date()`, and chronological trade+split replay in `recompute_holding()` (`current_shares *= ratio`, `avg_price_usd /= ratio`, cost unchanged).
  - Added `fetch_stock_splits()` (`yf.Ticker(yahoo_sym).splits`, filtered `> earliest_trade_date`) and `src/sync_splits.py` (standalone CLI + `--sync-splits` flag on `sync_trades.py` and `sync_prices.py`) to persist new splits and patch `Current Shares` + `Avg Price USD` to Notion with `--dry-run`.
- **Monthly Statement Latest-Only + Page 6 ETFs (`src/gmail_client.py`, `src/sync_monthly.py`, `src/dime_parser.py`):**
  - `sync_monthly.py` now inspects only the most recent Monthly Statement email by default (`latest_only=True`; `--all` scans older ones), never falling back to historical statements once the latest is processed, and logs the matched subject and PDF filename(s) at `INFO`.
  - `dime_parser.py` skips `รวม Common Stock` subtotals instead of terminating so Page 6 `กองทุน ETF` / `ETF` rows (`AVDV`, `AVUV`, `JAAA`, `SCHG`, `SGOV`, `VOO`) are all parsed and reconciled.
- **Verification:** Added unit tests for SNDK 8:1 split math (`0.0406154 * 8 = 0.3249232`), `sync_splits` Notion patching & `--dry-run`, latest-only vs `--all` Monthly Statement selection + INFO logging, and Page 6 ETF parsing (all 43 `pytest` tests passing locally).

### 2026-11-28 — v2.0 Polish & Hardening Pass
- **Monthly Statement USD Cash, Dividends & Diagnostics (`src/dime_parser.py`, `src/ledger.py`, `src/sync_monthly.py`, `src/sync_prices.py`, `src/notion_sync.py`):**
  - Parsed Page 3 `Cash Balance` and `Cumulative Dividends` (including faux-bold doubled tokens) + `statement_month`, persisted into SQLite `monthly_snapshots`, and upserted `USD-CASH` in Notion `Dime Investment` (`Asset Type = Cash`, `Status = Active`, `Current Price USD = 1.0`, `P/L % = 0`, `Notes = "As of YYYY-MM statement"`).
  - Updated `sync_prices.py` and `sync_history.py` so active `Cash` rows keep `Value ($) = Current Shares` and live-update `Value (฿) = Value ($) * usd_thb` as FX moves without querying `yfinance`.
  - Added rich `WARNING` diagnostics (subject, date, PDF filename, page count) when a Monthly Statement parses `0` mutual funds. Removed `Target Weight %` from `AGENTS.md` and `DEFAULT_ROUNDING_DECIMALS`.
- **Ledger, Splits & Trade Edge Cases (`src/ledger.py`, `src/dime_parser.py`, `src/sync_trades.py`, `src/sync_splits.py`):**
  - Updated `recompute_holding` ordering to `trade_date ASC, CAST(order_id AS INTEGER) ASC, order_id ASC` with `BUY`/`REW` before `SELL` on identical date & order_id.
  - Added internal SQLite-only `holdings.realized_pl_usd` accumulated on every `SELL` and preserved across full exits and re-buys (never written to Notion).
  - Extracted `Effective Date` from Confirmation Note PDFs (falling back to Settlement Date) and disambiguated same-PDF partial fills (`f"{order_id}#{idx}"`).
  - Auto-triggered `run_sync_prices(..., force=True)` at the end of live `sync_trades.py` / `sync_splits.py` when `>= 1` trade or split was synced to Notion (skipped in `--dry-run`).
- **FX Cache Fallback & Silent-Failure Visibility (`src/market_data.py`, `src/ledger.py`, `src/sync_prices.py`):**
  - Added SQLite `app_state` table caching `last_usd_thb` and `last_price_sync_at`; `fetch_market_data` falls back to cached FX with a `WARNING` if `USDTHB=X` fails.
  - KPI Card #4 (`Sync Status`) appends ` · ⚠️ Check cron.log` in `Detail` whenever fallback FX or a live sync error occurs. Live `sync_prices.py` writes atomic `data/summary.json`.
- **OCI Reliability & Unified CLI (`src/ops.py`, `src/cli.py`):**
  - Added `fcntl.flock` locking (`data/.sync.lock`), rolling 14-day SQLite backups (`data/backups/portfolio-YYYY-MM-DD.db`, auto-pruned), and 2 MB log trimming (`data/cron.log`) across all sync commands.
  - Added unified CLI `python -m src.cli` (`health`, `status`, `add-split`, `rename-ticker`, plus `sync-trades`, `sync-prices`, `sync-splits`, `sync-history`, `sync-monthly`, `backfill`).
- **Verification:** Added comprehensive 100% local & mocked `pytest` tests across `tests/test_parser.py`, `tests/test_ledger.py`, `tests/test_market_and_notion.py`, `tests/test_monthly_sync.py`, and new `tests/test_ops_and_cli.py` (all 64 tests passing locally with zero live credentials).

### 2026-11-28 — v3.0 Catalysts Calendar + VOO Benchmark
- **Config (`src/config.py`, `.env.example`):** Added optional `NOTION_CATALYSTS_DB_ID` (`Config.notion_catalysts_db_id`, default `""`. The template initially contained an example database ID).
- **VOO Benchmark & Alpha in Daily History (`src/sync_history.py`, `src/sync_prices.py`, `src/notion_sync.py`, `src/ledger.py`):**
  - `sync_history.py` always ensures `VOO` is included in its market data fetch via `extra_tickers=("VOO",)`.
  - Persists baseline `voo_base_price` and `portfolio_base_pl_pct` in SQLite `app_state` on the first live run (checking earliest Notion `Dime Portfolio History` baseline first if already present, otherwise adopting current `VOO` price and current `P/L %`), computes `voo_return_pct = (voo_price - voo_base_price) / voo_base_price`, `portfolio_return_pct = (1 + current_pl_pct) / (1 + portfolio_base_pl_pct) - 1`, and `alpha_vs_voo_pct = portfolio_return_pct - voo_return_pct`, and writes `Portfolio Return %` (6 decimals), `VOO Price` (2 decimals), `VOO Return %` (6 decimals), and `Alpha vs VOO %` (6 decimals) in `build_history_snapshot_properties()`.
- **Upcoming Catalysts Sync (`src/market_data.py`, `src/macro_calendar.json`, `src/sync_catalysts.py`, `src/notion_sync.py`, `src/cli.py`):**
  - Added 2026–2027 FOMC Rate Decision and US CPI release dates in `src/macro_calendar.json`.
  - Added `fetch_ticker_calendar()` in `src/market_data.py` (handling dict & DataFrame `.calendar` outputs, date lists, and graceful per-ticker error handling).
  - Added `src/sync_catalysts.py` (`--dry-run`, `--days-ahead 60`, `sync_lock`-protected, polite `0.5s` delay between active US holdings) extracting Earnings (Individual Stock only) and Ex-Dividend (all active US holdings) + Macro events within `[today, today + days_ahead]`, and idempotently upserting into Notion `Dime Catalysts` keyed by `Event Key` with `diff_notion_properties` and rate throttling.
  - Wired `sync-catalysts` into `src/cli.py` (`python -m src.cli sync-catalysts [--dry-run] [--days-ahead 60]`).
- **Verification:** Added 100% local & mocked `pytest` tests covering `NOTION_CATALYSTS_DB_ID`, VOO benchmark indexing & persistence across runs, `yfinance` calendar extraction (earnings, ex-div, ETF earnings exclusion, graceful per-ticker failure), macro calendar window filtering, idempotent `Event Key` upserts (`--dry-run`, create, diff-skip, update), and `cli.py sync-catalysts` dispatch.

### 2026-11-28 — v3.1 Catalysts Polish (Auto-Icons, Live Fed/BLS Macro Calendar, ET Timestamps & BMO/AMC)
- **Auto-Icons & Backfill (`src/notion_sync.py`, `src/sync_catalysts.py`):**
  - Added `normalize_notion_icon()` (preserves `external` & `emoji`, ignores expiring Notion `file` S3 icons), populated `NotionHoldingPage.icon` in `parse_holding_page()`, and added `icon` support to `create_page()` & icon-only `update_page()`.
  - `CatalystItem` attaches the holding's icon (falling back to `📈` Earnings / `💵` Ex-Dividend) and `🏛️` (FOMC) / `📊` (CPI) for Macro events; `run_sync_catalysts()` passes icons on create and backfills existing pages whenever their icon is missing or differs (even if properties are unchanged).
- **Dynamic Macro Calendar (`src/macro_fetcher.py`, `src/sync_catalysts.py`):**
  - Added `src/macro_fetcher.py` fetching live schedules from Federal Reserve (`fomccalendars.htm`) and BLS (`cpi.htm`) via `httpx` (10s timeout, standard browser headers) with independent per-source `WARNING` fallback to `src/macro_calendar.json` on network/HTTP errors or empty parses.
- **ET Release Timestamps & BMO/AMC Timing (`src/macro_fetcher.py`, `src/notion_sync.py`, `src/market_data.py`, `src/sync_catalysts.py`):**
  - Formatted Macro events with DST-aware `America/New_York` ISO timestamps (`14:00:00` ET for FOMC, `08:30:00` ET for CPI) and updated `diff_notion_properties()` to upgrade date-only rows while diff-skipping equivalent UTC instants regardless of Notion's `.000-05:00` / `.000Z` formatting.
  - Added confirmed non-midnight ET `BMO` (`<09:30 ET`) / `AMC` (`>=16:00 ET`) detection in `fetch_ticker_calendar()` and prefixed `Details` when confirmed.
- **Verification:** Expanded `tests/test_v3_catalysts_and_benchmark.py` (100% local & mocked, zero live HTTP calls) covering icon normalization/backfills, Fed+BLS HTML parsing & per-source fallback, EST/EDT timestamps & Notion date diffing, and BMO/AMC earnings timing.

### 2026-11-28 — FRED API Support for Live US CPI Release Dates
- **Config (`src/config.py`, `.env.example`):** Added optional `fred_api_key: str = ""` loaded from `FRED_API_KEY` (stripped) and documented blank `FRED_API_KEY=` in `.env.example`.
- **FRED CPI Fetcher (`src/macro_fetcher.py`, `src/sync_catalysts.py`):**
  - Added `FRED_CPI_RELEASE_DATES_URL`, `FRED_CPI_RELEASE_ID = 10`, and `parse_fred_cpi_json()` deriving the prior calendar month as reference month (handling Jan → Dec prior-year rollover).
  - Updated `fetch_macro_events(..., fred_api_key=...)` CPI priority order to: FRED API (if `fred_api_key` configured) → BLS HTML (`BLS_CPI_URL`) → `src/macro_calendar.json`, redacting `api_key=...` and the raw key value from any logged warning/exception.
  - Wired `config.fred_api_key` through `sync_catalysts.py` and silenced `httpx`/`httpcore` loggers to `WARNING` in `sync_catalysts.main()` so query strings with `api_key` never leak to `cron.log`.
- **Verification:** Added local mocked unit tests in `tests/test_v3_catalysts_and_benchmark.py` covering `FRED_API_KEY` config loading, `parse_fred_cpi_json()` (including Jan → Dec rollover), FRED-first CPI fetch, fallback to BLS and static JSON on FRED errors, and verifying the API key never appears in warning logs.

### 2026-12-07 — Hardcode audit and expanded macro catalysts
- Audited every tracked file under `src/`. Moved deployment-specific mail, ticker, backup, log, and sync settings into `config.py` and documented them in `.env.example`. Existing configuration defaults and VOO baselines carry forward. See [the line-by-line audit](HARDCODE_AUDIT.md).
- Added FRED NFP and PCE, BOT MPC decision dates, and calendar-derived Quadruple Witching. BLS returned HTTP 403 during live verification, and the OMB federal indicator calendar supplied the missing CPI and NFP releases. ETF rows are excluded from catalyst collection.
- Replaced fixed NY pricing and earnings timing cutoffs with NYSE sessions from `pandas-market-calendars`. The live 60-day catalyst dry-run detected 25 rows across 17 stocks, including 10 macro events, and previewed 6 creates, 3 updates, and 16 unchanged rows.
- **Verification:** All 90 offline tests passed. The read-only catalyst preview used the existing Notion event keys and live calendars.
