# 📈 Dime! Investment Tracking

> Automated portfolio tracker for **KKP Dime! Securities** — parses trade confirmation & monthly statement PDFs from Gmail into a local **SQLite** accounting ledger, syncs live **Yahoo Finance** prices & **USD/THB** FX P/L, and keeps a **Notion** dashboard up to date on autopilot.

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/ledger-SQLite-003B57?logo=sqlite&logoColor=white)
![Notion](https://img.shields.io/badge/dashboard-Notion_API-000000?logo=notion&logoColor=white)
![Tests](https://img.shields.io/badge/tests-82_passing_(offline)-2ea44f?logo=pytest&logoColor=white)

---

## ✨ Key Features

- **Zero-Drift Accounting Ledger (SQLite):** `data/portfolio.db` is the single source of truth for processed emails, raw trades, stock splits, monthly snapshots, and weighted-average cost basis (`BUY`, `SELL`, `REW`, partial fills, `Closed` → `Active` re-buys, and internal realized P/L tracking).
- **Header-First Gmail PDF Ingestion:** Scans `no-reply@dime.co.th` over read-only IMAP, skips already-processed `Message-ID`s without downloading bodies, decrypts password-protected PDFs in memory, and extracts clean rows with `pdfplumber` (including Effective Date extraction and quiet skipping of non-US confirmation notes).
- **Live Market Data & FX Decomposition:** Batch-fetches US stocks/ETFs (`BRK.B` → `BRK-B`), live Gold futures (`GC=F`), and `USDTHB=X` via `yfinance`; live-updates `USD-CASH` THB valuation as FX moves; decomposes Stock P/L vs. FX P/L; and falls back gracefully to cached SQLite FX with a Notion KPI warning if Yahoo Finance transiently fails.
- **Automatic & Manual Stock Splits:** Detects corporate splits via `yfinance` (e.g., `SNDK` 8:1), replays trades and splits chronologically, patches Notion shares & average price, and auto-refreshes live prices + KPI cards.
- **Monthly Statement Sync & Reconciler:** Handles Dime!'s faux-bold doubled-character PDF encoding to sync Page 2 Mutual Funds (with `IGNORED_TICKERS` support), Page 3 USD Cash (`USD-CASH`) & cumulative dividends, and reconciles Pages 5–6 Offshore US stocks & ETFs against SQLite to flag any share mismatches (`> 1e-4`).
- **Daily EOD History & VOO Benchmark + Alpha:** Records daily portfolio snapshots indexed against `VOO` from a persisted baseline (`Portfolio Return %`, `VOO Price`, `VOO Return %`, `Alpha vs VOO %`) so both curves start at `0.00%` on the same baseline date.
- **Upcoming Catalysts Calendar (Auto-Icons & Live Macro):** Syncs upcoming **Earnings** (with confirmed `BMO`/`AMC` timing), **Ex-Dividend** dates, and **Macro** events (**FOMC** from Federal Reserve HTML + **US CPI** via FRED API → BLS HTML → `src/macro_calendar.json` with year-end rollover merge) into Notion with DST-aware Eastern Time release timestamps (`14:00 ET` FOMC, `08:30 ET` CPI) and automatic icon inheritance & backfills.
- **Built for Unattended Cron (OCI / Linux VPS):** Includes `fcntl.flock` concurrency locking, rolling 14-day crash-safe SQLite backups, automatic 2 MB log trimming, atomic `data/summary.json` snapshots, NY market-hours guarding, Notion 429 backoff + diff-skipping, `--dry-run` on every command, and a unified CLI.

---

## 🏗️ Architecture

```text
Gmail (no-reply@dime.co.th)
 ├── Confirmation Note PDFs ──▶ [sync-trades]    ──▶ SQLite Ledger ──▶ Notion Trade Logs + Holdings ──▶ Auto Price/KPI Refresh
 └── Monthly Statement PDFs ──▶ [sync-monthly]   ──▶ Mutual Funds + USD-CASH/Dividends + Offshore Share Reconciler

Yahoo Finance (yfinance)    ──▶ [sync-prices]    ──▶ Notion Holdings (US + Gold GC=F + Cash FX) + KPI Cards + data/summary.json
                            ──▶ [sync-splits]    ──▶ SQLite stock_splits ──▶ Notion Shares & Avg Price
Daily EOD (06:00 ICT)       ──▶ [sync-history]   ──▶ Notion Portfolio History (incl. VOO Benchmark & Alpha)
Fed + FRED/BLS + yfinance   ──▶ [sync-catalysts] ──▶ Notion Dime Catalysts (Earnings, Ex-Div, FOMC & CPI Macro)

Unified Operations CLI      ──▶ [python -m src.cli] (health | status | add-split | rename-ticker | sync-* | backfill)
```

---

## 🚀 Quick Start

### 1. Clone & Install

```bash
git clone https://github.com/Pera208/dime-investment-tracking.git
cd dime-investment-tracking

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure Environment

```bash
cp .env.example .env
```

Fill in `.env` with your Notion integration token, Notion database IDs, and a [Gmail App Password](https://myaccount.google.com/apppasswords) (never commit `.env` or `data/`):

| Variable | Required | Description |
| --- | :---: | --- |
| `NOTION_TOKEN` | Yes | Notion internal integration secret (`ntn_...`) |
| `NOTION_HOLDINGS_DB_ID` | Yes | Database ID for **Dime Investment** |
| `NOTION_TRADES_DB_ID` | Yes | Database ID for **Dime Trade Logs** |
| `NOTION_HISTORY_DB_ID` | Yes | Database ID for **Dime Portfolio History** |
| `NOTION_KPI_DB_ID` | Yes | Database ID for **Dime KPI Cards** |
| `NOTION_CATALYSTS_DB_ID` | No | Database ID for **Dime Catalysts** (optional upcoming events calendar) |
| `GMAIL_ADDRESS` | Yes | Gmail address receiving Dime! emails |
| `GMAIL_APP_PASSWORD` | Yes | 16-character Gmail App Password for IMAP |
| `DIME_PDF_PASSWORD` | No | Password if your Dime! PDF attachments are encrypted |
| `INCLUDE_FEES_IN_COST` | No | `true` (default, uses Total incl. fees) or `false` (uses Gross) |
| `IGNORED_TICKERS` | No | Comma-separated tickers to skip in `sync-monthly` (e.g., `KKP US500-UH-E`) |
| `FRED_API_KEY` | No | Optional [FRED API key](https://fred.stlouisfed.org/docs/api/api_key.html) for live US CPI release dates (priority before BLS HTML & static JSON) |

### 3. Verify Connectivity & Dry-Run

```bash
# Read-only check of .env, SQLite integrity, Notion API, Gmail IMAP, yfinance FX, and cron.log
python -m src.cli health

# Preview historical trade backfill without writing to SQLite or Notion
python -m src.cli backfill --dry-run

# Commit historical backfill into SQLite + sync to Notion (auto-refreshes live prices & KPIs)
python -m src.cli backfill --sync-notion
```

---

## 💻 CLI Reference (`python -m src.cli`)

Every sync and mutation command supports `--dry-run` so you can audit changes before writing to SQLite or Notion.

| Command | Purpose | Common Flags |
| --- | --- | --- |
| `health` | Read-only system health check (`.env`, SQLite, Notion, Gmail, `USDTHB=X`, `cron.log`) | `--db`, `--log` |
| `status` | Local SQLite summary (active/closed counts, cost basis, realized P/L, last backup/sync) | `--db` |
| `sync-trades` | Ingest new Confirmation Note PDFs from Gmail into SQLite & Notion | `--sync-notion`, `--sync-splits`, `--since YYYY-MM-DD`, `--limit N`, `--dry-run` |
| `sync-prices` | Refresh live US stock/ETF, Gold (`GC=F`), Cash FX & KPI cards + `data/summary.json` | `--force` (override NY market hours), `--sync-splits`, `--dry-run` |
| `sync-splits` | Check `yfinance` for stock splits on active US holdings & patch Notion | `--local-only`, `--dry-run` |
| `sync-monthly` | Sync Mutual Funds, Page 3 `USD-CASH`/dividends & reconcile US shares from latest statement | `--pdf FILE`, `--all`, `--since YYYY-MM-DD`, `--dry-run` |
| `sync-history` | Upsert one daily EOD snapshot + VOO Benchmark & Alpha into Portfolio History | `--date YYYY-MM-DD`, `--dry-run` |
| `sync-catalysts` | Sync upcoming Earnings, Ex-Dividend, FOMC & US CPI events into Dime Catalysts | `--days-ahead 60`, `--dry-run` |
| `backfill` | Full historical Gmail backfill with holdings cross-check table | `--sync-notion`, `--since YYYY-MM-DD`, `--limit N`, `--dry-run` |
| `add-split` | Manual stock split escape hatch (`TICKER YYYY-MM-DD RATIO`) | `--sync-notion`, `--dry-run` |
| `rename-ticker` | Atomically migrate a ticker in SQLite & Notion (`OLD NEW`) | `--local-only`, `--dry-run` |

### Handy Examples

```bash
# Force a live price & KPI refresh outside NY market hours
python -m src.cli sync-prices --force

# Preview upcoming Earnings, Ex-Dividend, FOMC & CPI catalysts (next 60 days)
python -m src.cli sync-catalysts --days-ahead 60 --dry-run

# Manually apply a stock split and patch Notion
python -m src.cli add-split SNDK 2026-11-20 8.0 --sync-notion

# Test a ticker rename before committing
python -m src.cli rename-ticker FB META --dry-run

# Parse a local Monthly Statement PDF without touching Gmail
python -m src.cli sync-monthly --pdf ~/Downloads/Dimemonth.pdf --dry-run
```

---

## 🗂️ Notion Dashboard Overview

The sync engine connects to up to 5 Notion databases (exact property names documented in [`AGENTS.md`](AGENTS.md)):

1. **Dime Investment (`NOTION_HOLDINGS_DB_ID`):** Current holdings across `Individual Stock`, `Equity ETF`, `Bond / Cash ETF`, `Gold`, `Cash`, `Mutual Fund`, `DR`, and `Crypto`. Auto-populates company/ETF favicons and names on new tickers, never overwrites read-only formula `P/L ($)`, and diff-skips unchanged rows.
2. **Dime Trade Logs (`NOTION_TRADES_DB_ID`):** Full trade history (`BUY`, `SELL`, `DIVIDEND`, `DEPOSIT`, `WITHDRAWAL`) linked via relation to **Dime Investment**.
3. **Dime Portfolio History (`NOTION_HISTORY_DB_ID`):** One daily EOD snapshot (`YYYY-MM-DD`) capturing full-portfolio USD/THB value, cost, P/L, `USD/THB`, plus `Portfolio Return %`, `VOO Price`, `VOO Return %`, and `Alpha vs VOO %`.
4. **Dime KPI Cards (`NOTION_KPI_DB_ID`):** Four summary cards (`Order` 1–4): **Total Value (USD)**, **Total Value (THB)**, **Unrealized P/L** (USD + THB), and **Sync Status** (appends `⚠️ Check cron.log` if a fallback FX rate or sync error occurs).
5. **Dime Catalysts (`NOTION_CATALYSTS_DB_ID`, optional):** Upcoming **Earnings** (with confirmed `BMO`/`AMC` prefix), **Ex-Dividend** dates, and **Macro** events (**FOMC** `14:00 ET` + **US CPI** `08:30 ET`), idempotently keyed by `Event Key` with inherited holding icons (`📈`/`💵`/`🏛️`/`📊` fallbacks) and automatic icon backfills.

---

## ⏰ Production Cron Schedule (Linux / OCI VPS)

All sync jobs acquire `data/.sync.lock` via `fcntl.flock` so schedules never overlap, take rolling 14-day SQLite backups in `data/backups/`, and keep `data/cron.log` under 2 MB.

Example `crontab -e` (server set to `Asia/Bangkok` / ICT):

```cron
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
PROJECT=/home/ubuntu/dime-investment-tracking
PY=/home/ubuntu/dime-investment-tracking/.venv/bin/python

# 1. Live prices + KPI cards every 15 min (automatically skips outside NY 09:30–16:30 ET)
*/15 * * * 1-6 cd $PROJECT && $PY -m src.cli sync-prices >> data/cron.log 2>&1

# 2. Trade confirmations + automatic split check twice daily (07:30 & 19:30 ICT)
30 7,19 * * * cd $PROJECT && $PY -m src.cli sync-trades --sync-notion --sync-splits >> data/cron.log 2>&1

# 3. Daily EOD portfolio history snapshot + VOO benchmark/alpha (06:00 ICT after US market close)
0 6 * * * cd $PROJECT && $PY -m src.cli sync-history >> data/cron.log 2>&1

# 4. Upcoming Earnings, Ex-Dividend & Macro catalysts (daily at 07:00 ICT)
0 7 * * * cd $PROJECT && $PY -m src.cli sync-catalysts >> data/cron.log 2>&1

# 5. Monthly statement Mutual Funds, USD Cash & share reconciliation (days 1–10 at 08:30 ICT)
30 8 1-10 * * cd $PROJECT && $PY -m src.cli sync-monthly >> data/cron.log 2>&1
```

---

## 🧪 Testing

All 82 unit tests are **100% offline and mocked** — no live Notion, Gmail, FRED, or Yahoo Finance credentials are needed:

```bash
PYTHONPATH=. .venv/bin/python -m pytest -v
```

---

## 📁 Project Structure

```text
.
├── src/
│   ├── cli.py              # Unified CLI (health, status, add-split, rename-ticker, sync-* wrappers)
│   ├── config.py           # .env loader & typed configuration (incl. optional FRED_API_KEY)
│   ├── dime_parser.py      # pdfplumber parser (Confirmation Notes, faux-bold Monthly Statements)
│   ├── gmail_client.py     # Read-only IMAP header-first fetcher
│   ├── ledger.py           # SQLite accounting engine (weighted-avg basis, splits, realized P/L, app_state)
│   ├── macro_calendar.json # Fallback 2026–2027 FOMC & US CPI macro release dates
│   ├── macro_fetcher.py    # Live Fed FOMC + FRED/BLS US CPI fetcher with secret redaction & rollover merge
│   ├── market_data.py      # Batch yfinance quotes, Gold GC=F, USDTHB=X fallback, metadata, splits & calendars
│   ├── notion_sync.py      # Rate-limited Notion API client (0.35s throttle, 429 backoff, diff-skip, icons)
│   ├── ops.py              # flock locking, rolling 14-day SQLite backups, log trim, summary.json
│   ├── sync_trades.py      # Gmail Confirmation Notes -> SQLite -> Notion + auto price refresh
│   ├── sync_prices.py      # Live US/Gold/Cash FX pricing, KPI cards, NY market-hours guard
│   ├── sync_splits.py      # Automatic corporate split detection & Notion patching
│   ├── sync_monthly.py     # Monthly Statement Mutual Funds, USD-CASH/dividends & share reconciler
│   ├── sync_history.py     # Daily EOD Portfolio History snapshot + VOO Benchmark & Alpha upsert
│   ├── sync_catalysts.py   # Upcoming Earnings (BMO/AMC), Ex-Dividend & Macro catalysts sync
│   └── backfill.py         # Historical Gmail backfill & holdings cross-check table
├── tests/                  # 82 offline mocked pytest unit tests
├── AGENTS.md               # Detailed technical specification, schemas & engineering log
├── .env.example            # Environment variable template
└── requirements.txt        # Python dependencies
```
