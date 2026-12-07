"""Unified CLI for dime-investment-tracking (`python -m src.cli <command>`).

Commands:
- ``health``: Read-only check of ``.env`` config, SQLite ``PRAGMA integrity_check``,
  Notion API read, Gmail IMAP login, ``yfinance`` ``USDTHB=X``, and recent errors in ``data/cron.log``.
- ``status``: Concise local SQLite portfolio summary (active/closed counts, realized P/L,
  cached FX, latest monthly snapshot, last backup, last sync).
- ``add-split TICKER YYYY-MM-DD RATIO``: Manual stock split escape hatch + recompute
  + optional ``--sync-notion`` (with ``--dry-run``).
- ``rename-ticker OLD NEW``: Atomic SQLite ticker migration + Notion ``Ticker`` rename
  (with ``--dry-run`` and ``--local-only``).
- Sync wrappers: ``sync-trades``, ``sync-prices``, ``sync-splits``, ``sync-history``,
  ``sync-monthly``, ``sync-catalysts``, and ``backfill``.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from src import (
    backfill,
    sync_catalysts,
    sync_history,
    sync_monthly,
    sync_prices,
    sync_splits,
    sync_trades,
)
from src.config import Config, load_config
from src.gmail_client import GmailClient
from src.ledger import HoldingRecord, Ledger
from src.market_data import fetch_market_data
from src.notion_sync import NotionSyncClient
from src.ops import (
    create_rolling_backup,
    default_lock_path,
    find_latest_backup,
    read_summary_json,
    scan_recent_log_errors,
    sync_lock,
    trim_log_file,
)
from src.sync_splits import patch_split_holdings_to_notion

logger = logging.getLogger(__name__)

WRAPPER_COMMANDS: dict[str, tuple[str, Callable[[Sequence[str] | None], int]]] = {
    "sync-trades": ("Sync Gmail Confirmation Notes into SQLite and optional Notion.", sync_trades.main),
    "sync-prices": ("Sync live US/Gold/Cash prices, FX P/L, and KPI cards to Notion.", sync_prices.main),
    "sync-splits": ("Detect yfinance stock splits for active US holdings and patch Notion.", sync_splits.main),
    "sync-history": ("Upsert daily EOD snapshot into Notion Portfolio History.", sync_history.main),
    "sync-monthly": ("Parse Monthly Statement PDFs for Mutual Funds, USD Cash, and share checks.", sync_monthly.main),
    "sync-catalysts": ("Sync upcoming Earnings, Ex-Dividend, and Macro catalysts to Notion.", sync_catalysts.main),
    "backfill": ("Historical backfill of all Dime! Confirmation Notes from Gmail.", backfill.main),
}


@dataclass(frozen=True)
class HealthCheckItem:
    """Result of a single read-only health check."""

    name: str
    ok: bool
    detail: str


@dataclass
class HealthReport:
    """Aggregated read-only operational health report."""

    checks: list[HealthCheckItem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)


@dataclass
class StatusReport:
    """Concise local SQLite & operational status summary."""

    db_path: str
    db_exists: bool
    active_count: int = 0
    closed_count: int = 0
    total_cost_usd: float = 0.0
    total_cost_thb: float = 0.0
    total_realized_pl_usd: float = 0.0
    cached_usd_thb: float | None = None
    latest_snapshot_month: str | None = None
    latest_cash_usd: float | None = None
    latest_dividends_usd: float | None = None
    last_backup: str | None = None
    last_sync: str | None = None
    summary_value_usd: float | None = None
    summary_value_thb: float | None = None


@dataclass
class AddSplitResult:
    """Result of manual ``add-split`` command."""

    ticker: str
    split_date: str
    ratio: float
    dry_run: bool
    inserted: bool
    old_shares: float = 0.0
    new_shares: float = 0.0
    old_avg_price_usd: float = 0.0
    new_avg_price_usd: float = 0.0
    notion_updated: bool = False
    price_refresh_triggered: bool = False


@dataclass
class RenameTickerResult:
    """Result of ``rename-ticker OLD NEW`` migration."""

    old_ticker: str
    new_ticker: str
    dry_run: bool
    trades_updated: int = 0
    splits_updated: int = 0
    holding_migrated: bool = False
    notion_page_id: str | None = None
    notion_renamed: bool = False


def run_health_check(
    config: Config,
    *,
    db_path: str | Path | None = None,
    log_path: str | Path | None = None,
    notion_client: NotionSyncClient | None = None,
    gmail_client: GmailClient | None = None,
    fx_fetcher: Callable[[], float] | None = None,
) -> HealthReport:
    """Run read-only checks on env config, SQLite, Notion, Gmail, yfinance FX, and cron.log."""
    report = HealthReport()
    target_db = Path(db_path) if db_path is not None else config.db_path
    target_log = (
        Path(log_path)
        if log_path is not None
        else (target_db.parent / "cron.log" if str(target_db) != ":memory:" else Path("data/cron.log"))
    )

    # 1. .env / Config completeness
    missing_vars: list[str] = []
    if not config.notion_token:
        missing_vars.append("NOTION_TOKEN")
    if not config.notion_holdings_db_id:
        missing_vars.append("NOTION_HOLDINGS_DB_ID")
    if not config.notion_trades_db_id:
        missing_vars.append("NOTION_TRADES_DB_ID")
    if not config.notion_history_db_id:
        missing_vars.append("NOTION_HISTORY_DB_ID")
    if not config.notion_kpi_db_id:
        missing_vars.append("NOTION_KPI_DB_ID")
    if not config.gmail_address:
        missing_vars.append("GMAIL_ADDRESS")
    if not config.gmail_app_password:
        missing_vars.append("GMAIL_APP_PASSWORD")

    if missing_vars:
        report.checks.append(
            HealthCheckItem("env", False, f"Missing config: {', '.join(missing_vars)}")
        )
    else:
        report.checks.append(
            HealthCheckItem("env", True, "All required Notion & Gmail env vars are set")
        )

    # 2. SQLite PRAGMA integrity_check (strictly read-only)
    if str(target_db) == ":memory:":
        report.checks.append(HealthCheckItem("sqlite", True, "In-memory SQLite (skipped file check)"))
    elif not target_db.exists():
        report.checks.append(
            HealthCheckItem("sqlite", False, f"Database not found at {target_db}")
        )
    else:
        try:
            with Ledger.open_dry_run_copy(
                target_db,
                include_fees_in_cost=config.include_fees_in_cost,
            ) as ledger:
                msg_db = ledger.integrity_check()
            ok_db = msg_db.strip().lower() == "ok"
            report.checks.append(
                HealthCheckItem("sqlite", ok_db, f"{target_db}: {msg_db}")
            )
        except Exception as exc:
            report.checks.append(HealthCheckItem("sqlite", False, f"SQLite check failed: {exc}"))

    # 3. Notion API read (GET /v1/users/me)
    try:
        if notion_client is not None:
            notion_ctx = nullcontext(notion_client)
        elif config.notion_token:
            notion_ctx = NotionSyncClient(config.notion_token)
        else:
            notion_ctx = None

        if notion_ctx is None:
            report.checks.append(HealthCheckItem("notion", False, "NOTION_TOKEN not configured"))
        else:
            with notion_ctx as notion:
                me = notion.get_me()
            bot_name = me.get("name") or me.get("id") or "authenticated"
            report.checks.append(HealthCheckItem("notion", True, f"Connected as {bot_name}"))
    except Exception as exc:
        report.checks.append(HealthCheckItem("notion", False, f"Notion API failed: {exc}"))

    # 4. Gmail IMAP login (read-only connect + logout)
    try:
        if gmail_client is not None:
            gmail_ctx = gmail_client
        elif config.gmail_address and config.gmail_app_password:
            gmail_ctx = GmailClient.from_config(config)
        else:
            gmail_ctx = None

        if gmail_ctx is None:
            report.checks.append(
                HealthCheckItem("gmail", False, "GMAIL_ADDRESS / GMAIL_APP_PASSWORD not configured")
            )
        else:
            with gmail_ctx:
                pass
            report.checks.append(
                HealthCheckItem("gmail", True, f"IMAP login OK ({config.gmail_address or 'injected'})")
            )
    except Exception as exc:
        report.checks.append(HealthCheckItem("gmail", False, f"Gmail IMAP failed: {exc}"))

    # 5. yfinance USDTHB=X
    try:
        if fx_fetcher is not None:
            rate = float(fx_fetcher())
        else:
            snap = fetch_market_data([], fx_ticker=config.yahoo_usd_thb_ticker)
            rate = snap.usd_thb
        if rate > 0:
            report.checks.append(HealthCheckItem("yfinance", True, f"{config.yahoo_usd_thb_ticker} = {rate:.4f}"))
        else:
            report.checks.append(HealthCheckItem("yfinance", False, f"Invalid {config.yahoo_usd_thb_ticker} rate: {rate}"))
    except Exception as exc:
        report.checks.append(HealthCheckItem("yfinance", False, f"{config.yahoo_usd_thb_ticker} failed: {exc}"))

    # 6. Recent errors in data/cron.log
    recent_errors = scan_recent_log_errors(target_log)
    if recent_errors:
        preview = recent_errors[-1]
        if len(preview) > 120:
            preview = preview[:117] + "..."
        report.checks.append(
            HealthCheckItem(
                "cron_log",
                False,
                f"{len(recent_errors)} recent error(s) in {target_log.name}; latest: {preview}",
            )
        )
    else:
        detail = (
            f"No recent errors in {target_log}"
            if target_log.exists()
            else f"No {target_log.name} yet (0 errors)"
        )
        report.checks.append(HealthCheckItem("cron_log", True, detail))

    return report


def format_health_report(report: HealthReport) -> str:
    overall = "HEALTHY" if report.ok else "UNHEALTHY"
    lines = [f"=== Dime! System Health [{overall}] ==="]
    for item in report.checks:
        tag = "OK  " if item.ok else "FAIL"
        lines.append(f"  [{tag}] {item.name:<10} | {item.detail}")
    return "\n".join(lines)


def run_status(
    config: Config,
    *,
    db_path: str | Path | None = None,
) -> StatusReport:
    """Build a concise read-only portfolio summary from local SQLite + backups + summary.json."""
    target_db = Path(db_path) if db_path is not None else config.db_path
    report = StatusReport(db_path=str(target_db), db_exists=target_db.exists())

    latest_backup = find_latest_backup(target_db)
    if latest_backup is not None:
        report.last_backup = latest_backup.name

    if str(target_db) != ":memory:":
        summary_data = read_summary_json(target_db.parent / "summary.json")
        if summary_data is not None:
            synced = summary_data.get("synced_at_ict")
            if isinstance(synced, str) and synced:
                report.last_sync = synced
            val_usd = summary_data.get("total_value_usd")
            val_thb = summary_data.get("total_value_thb")
            if isinstance(val_usd, (int, float)):
                report.summary_value_usd = float(val_usd)
            if isinstance(val_thb, (int, float)):
                report.summary_value_thb = float(val_thb)

    if not target_db.exists():
        return report

    with Ledger.open_dry_run_copy(
        target_db,
        include_fees_in_cost=config.include_fees_in_cost,
    ) as ledger:
        holdings = ledger.get_all_holdings()
        active = [h for h in holdings if h.status == "Active"]
        closed = [h for h in holdings if h.status == "Closed"]
        report.active_count = len(active)
        report.closed_count = len(closed)
        report.total_cost_usd = sum(h.cost_usd for h in active)
        report.total_cost_thb = sum(h.cost_thb for h in active)
        report.total_realized_pl_usd = sum(h.realized_pl_usd for h in holdings)
        report.cached_usd_thb = ledger.get_cached_usd_thb()

        db_last_sync = ledger.get_state("last_price_sync_at")
        if db_last_sync:
            report.last_sync = db_last_sync

        latest_snap = ledger.get_latest_monthly_snapshot()
        if latest_snap is not None:
            report.latest_snapshot_month = latest_snap.statement_month
            report.latest_cash_usd = latest_snap.cash_usd
            report.latest_dividends_usd = latest_snap.cumulative_dividends_usd

    return report


def format_status_report(report: StatusReport) -> str:
    lines = [
        "=== Dime! Portfolio Status ===",
        f"SQLite DB: {report.db_path} ({'found' if report.db_exists else 'missing'})",
        f"Holdings: {report.active_count} active | {report.closed_count} closed",
        (
            f"Active Cost Basis: ${report.total_cost_usd:,.2f} (฿{report.total_cost_thb:,.2f}) | "
            f"Realized P/L: ${report.total_realized_pl_usd:+,.2f}"
        ),
    ]
    if report.summary_value_usd is not None and report.summary_value_thb is not None:
        lines.append(
            f"Last Snapshot Value: ${report.summary_value_usd:,.2f} (฿{report.summary_value_thb:,.0f})"
        )
    fx_str = f"{report.cached_usd_thb:.4f}" if report.cached_usd_thb else "N/A"
    lines.append(
        f"Cached USD/THB: {fx_str} | Last Sync: {report.last_sync or 'N/A'} | "
        f"Last Backup: {report.last_backup or 'none'}"
    )
    if report.latest_snapshot_month:
        lines.append(
            f"Latest Monthly Statement ({report.latest_snapshot_month}): "
            f"USD Cash ${report.latest_cash_usd or 0.0:,.2f} | "
            f"Cumulative Dividends ${report.latest_dividends_usd or 0.0:,.2f}"
        )
    return "\n".join(lines)


def run_add_split(
    config: Config,
    ticker: str,
    split_date: str,
    ratio: float,
    *,
    sync_notion: bool = False,
    dry_run: bool = False,
    db_path: str | Path | None = None,
    notion_client: NotionSyncClient | None = None,
    price_refresher: Callable[..., object] | None = None,
    _acquire_lock: bool = True,
) -> AddSplitResult:
    """Manually record a stock split in SQLite, recompute holding, and optionally sync Notion."""
    clean_ticker = ticker.strip().upper()
    if not clean_ticker:
        raise ValueError("Ticker cannot be empty.")
    iso_date = date.fromisoformat(split_date.strip()).isoformat()
    if ratio <= 0:
        raise ValueError(f"Split ratio must be positive, got {ratio}.")

    target_db = Path(db_path) if db_path is not None else config.db_path
    lock_ctx = (
        sync_lock(default_lock_path(target_db))
        if (_acquire_lock and not dry_run)
        else nullcontext()
    )

    with lock_ctx:
        if not dry_run:
            create_rolling_backup(target_db, keep_days=config.backup_keep_days)

        if dry_run:
            ledger_ctx = Ledger.open_dry_run_copy(
                target_db,
                include_fees_in_cost=config.include_fees_in_cost,
            )
        else:
            ledger_ctx = Ledger(
                target_db,
                include_fees_in_cost=config.include_fees_in_cost,
            )

        updated_holding: HoldingRecord | None = None
        with ledger_ctx as ledger:
            before = ledger.get_holding(clean_ticker)
            inserted = ledger.record_split(clean_ticker, iso_date, ratio, recompute=True)
            after = ledger.get_holding(clean_ticker)
            updated_holding = after

            res = AddSplitResult(
                ticker=clean_ticker,
                split_date=iso_date,
                ratio=ratio,
                dry_run=dry_run,
                inserted=inserted,
                old_shares=before.current_shares if before else 0.0,
                new_shares=after.current_shares if after else 0.0,
                old_avg_price_usd=before.avg_price_usd if before else 0.0,
                new_avg_price_usd=after.avg_price_usd if after else 0.0,
            )

            if sync_notion and updated_holding is not None:
                if notion_client is not None:
                    notion_ctx = nullcontext(notion_client)
                elif config.notion_token and config.notion_holdings_db_id:
                    notion_ctx = NotionSyncClient(config.notion_token)
                else:
                    raise ValueError(
                        "Missing NOTION_TOKEN or NOTION_HOLDINGS_DB_ID for --sync-notion."
                    )

                with notion_ctx as notion:
                    u_cnt, _s_cnt = patch_split_holdings_to_notion(
                        [updated_holding],
                        config,
                        notion,
                        dry_run=dry_run,
                    )
                    res.notion_updated = u_cnt > 0

        if not dry_run and sync_notion and res.notion_updated:
            try:
                if price_refresher is not None:
                    price_refresher(config, force=True, dry_run=False, db_path=target_db)
                else:
                    sync_prices.run_sync_prices(
                        config,
                        dry_run=False,
                        force=True,
                        db_path=target_db,
                        notion_client=notion_client,
                        _acquire_lock=False,
                    )
                res.price_refresh_triggered = True
            except Exception as exc:
                logger.warning("Post-split live price + KPI refresh failed: %s", exc)

        if not dry_run and str(target_db) != ":memory:":
            trim_log_file(target_db.parent / "cron.log", max_bytes=config.cron_log_max_bytes)

    return res


def format_add_split_result(res: AddSplitResult) -> str:
    mode = "DRY-RUN (no writes)" if res.dry_run else "LIVE"
    status = "recorded" if res.inserted else "already existed"
    notion_note = (
        ("would patch Notion" if res.dry_run else "patched Notion")
        if res.notion_updated
        else "Notion unchanged/skipped"
    )
    return "\n".join(
        [
            f"=== Dime! Manual Split [{mode}] ===",
            f"Split {res.ticker} {res.split_date} ({res.ratio:g}:1): {status} | {notion_note}",
            (
                f"Shares: {res.old_shares:.7f} -> {res.new_shares:.7f} | "
                f"Avg Price USD: ${res.old_avg_price_usd:,.4f} -> ${res.new_avg_price_usd:,.4f}"
            ),
        ]
    )


def run_rename_ticker(
    config: Config,
    old_ticker: str,
    new_ticker: str,
    *,
    dry_run: bool = False,
    sync_notion: bool = True,
    db_path: str | Path | None = None,
    notion_client: NotionSyncClient | None = None,
    _acquire_lock: bool = True,
) -> RenameTickerResult:
    """Atomically migrate ``old_ticker`` -> ``new_ticker`` in SQLite and rename in Notion."""
    old_clean = old_ticker.strip().upper()
    new_clean = new_ticker.strip().upper()
    if not old_clean or not new_clean or old_clean == new_clean:
        raise ValueError(f"Invalid ticker rename: {old_ticker!r} -> {new_ticker!r}")

    target_db = Path(db_path) if db_path is not None else config.db_path
    lock_ctx = (
        sync_lock(default_lock_path(target_db))
        if (_acquire_lock and not dry_run)
        else nullcontext()
    )

    with lock_ctx:
        if not dry_run:
            create_rolling_backup(target_db, keep_days=config.backup_keep_days)

        if dry_run:
            ledger_ctx = Ledger.open_dry_run_copy(
                target_db,
                include_fees_in_cost=config.include_fees_in_cost,
            )
        else:
            ledger_ctx = Ledger(
                target_db,
                include_fees_in_cost=config.include_fees_in_cost,
            )

        with ledger_ctx as ledger:
            counts = ledger.rename_ticker(old_clean, new_clean)

        res = RenameTickerResult(
            old_ticker=old_clean,
            new_ticker=new_clean,
            dry_run=dry_run,
            trades_updated=counts["trades_moved"],
            splits_updated=counts["splits_moved"],
            holding_migrated=counts["holdings_moved"] > 0,
        )

        if sync_notion:
            if notion_client is not None:
                notion_ctx = nullcontext(notion_client)
            elif config.notion_token and config.notion_holdings_db_id:
                notion_ctx = NotionSyncClient(config.notion_token)
            else:
                notion_ctx = None

            if notion_ctx is not None:
                with notion_ctx as notion:
                    pages = notion.fetch_holdings(config.notion_holdings_db_id)
                    match = next(
                        (p for p in pages if p.ticker.upper() == old_clean),
                        None,
                    )
                    if match is not None:
                        res.notion_page_id = match.page_id
                        if not dry_run:
                            notion.rename_holding_ticker(match.page_id, new_clean)
                            res.notion_renamed = True
                        else:
                            res.notion_renamed = True
                    else:
                        logger.warning(
                            "Ticker %s not found in Notion Dime Investment; Notion rename skipped.",
                            old_clean,
                        )

        if not dry_run and str(target_db) != ":memory:":
            trim_log_file(target_db.parent / "cron.log", max_bytes=config.cron_log_max_bytes)

    return res


def format_rename_ticker_result(res: RenameTickerResult) -> str:
    mode = "DRY-RUN (no writes)" if res.dry_run else "LIVE"
    notion_verb = "would rename" if res.dry_run else "renamed"
    notion_str = (
        f"{notion_verb} page {res.notion_page_id}"
        if res.notion_renamed and res.notion_page_id
        else "not found / skipped"
    )
    return "\n".join(
        [
            f"=== Dime! Ticker Rename [{mode}] ===",
            f"Migration: {res.old_ticker} -> {res.new_ticker}",
            (
                f"SQLite: trades={res.trades_updated} | splits={res.splits_updated} | "
                f"holding_migrated={res.holding_migrated}"
            ),
            f"Notion: {notion_str}",
        ]
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.cli",
        description="Unified CLI for dime-investment-tracking operations and sync jobs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # health
    p_health = sub.add_parser(
        "health",
        help="Read-only check of .env, SQLite integrity, Notion, Gmail, yfinance FX, and cron.log.",
    )
    p_health.add_argument("--db", type=Path, default=None, help="Override SQLite DB path.")
    p_health.add_argument("--log", type=Path, default=None, help="Override cron.log path.")

    # status
    p_status = sub.add_parser(
        "status",
        help="Concise local SQLite portfolio summary (counts, realized P/L, last backup, last sync).",
    )
    p_status.add_argument("--db", type=Path, default=None, help="Override SQLite DB path.")

    # add-split
    p_split = sub.add_parser(
        "add-split",
        help="Manually record a stock split (TICKER YYYY-MM-DD RATIO) and recompute holding.",
    )
    p_split.add_argument("ticker", type=str, help="Ticker symbol (e.g., SNDK).")
    p_split.add_argument("split_date", type=str, help="Split effective date (YYYY-MM-DD).")
    p_split.add_argument("ratio", type=float, help="Split multiplier (e.g., 8.0 for 8:1).")
    p_split.add_argument(
        "--sync-notion",
        action="store_true",
        help="Patch updated Current Shares & Avg Price USD to Notion (and refresh prices/KPIs).",
    )
    p_split.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate split without writing to SQLite or Notion.",
    )
    p_split.add_argument("--db", type=Path, default=None, help="Override SQLite DB path.")

    # rename-ticker
    p_rename = sub.add_parser(
        "rename-ticker",
        help="Atomically rename a ticker in SQLite and Notion Dime Investment.",
    )
    p_rename.add_argument("old_ticker", type=str, help="Existing ticker symbol.")
    p_rename.add_argument("new_ticker", type=str, help="New ticker symbol.")
    p_rename.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate rename without writing to SQLite or Notion.",
    )
    p_rename.add_argument(
        "--local-only",
        action="store_true",
        help="Only rename in SQLite; skip Notion update.",
    )
    p_rename.add_argument("--db", type=Path, default=None, help="Override SQLite DB path.")

    # Wrapper subcommands (help entries + forwarding)
    for cmd_name, (help_text, _fn) in WRAPPER_COMMANDS.items():
        p_wrap = sub.add_parser(cmd_name, help=help_text, add_help=False)
        p_wrap.add_argument("args", nargs=argparse.REMAINDER)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:]) if argv is None else list(argv)

    # Fast-path wrapper subcommands so `--help` and all subcommand flags pass straight through
    if effective_argv and effective_argv[0] in WRAPPER_COMMANDS:
        cmd = effective_argv[0]
        return WRAPPER_COMMANDS[cmd][1](effective_argv[1:])

    parser = build_arg_parser()
    args = parser.parse_args(effective_argv)

    if args.command in WRAPPER_COMMANDS:
        return WRAPPER_COMMANDS[args.command][1](list(args.args))

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = load_config()

    if args.command == "health":
        report = run_health_check(config, db_path=args.db, log_path=args.log)
        print(format_health_report(report))
        return 0 if report.ok else 1

    if args.command == "status":
        report = run_status(config, db_path=args.db)
        print(format_status_report(report))
        return 0

    if args.command == "add-split":
        res = run_add_split(
            config,
            args.ticker,
            args.split_date,
            args.ratio,
            sync_notion=args.sync_notion,
            dry_run=args.dry_run,
            db_path=args.db,
        )
        print(format_add_split_result(res))
        return 0

    if args.command == "rename-ticker":
        res = run_rename_ticker(
            config,
            args.old_ticker,
            args.new_ticker,
            dry_run=args.dry_run,
            sync_notion=not args.local_only,
            db_path=args.db,
        )
        print(format_rename_ticker_result(res))
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
