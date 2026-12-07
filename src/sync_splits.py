"""Detect and apply corporate stock splits for active US holdings via yfinance.

Checks ``yf.Ticker(yahoo_sym).splits`` for active US holdings after their earliest
recorded trade date, stores any newly discovered splits in SQLite ``stock_splits``,
recomputes split-adjusted ``Current Shares`` and ``Avg Price USD`` (leaving
``cost_usd`` and ``cost_thb`` unchanged), patches updated rows to Notion, and
automatically triggers a live price + KPI refresh when ``>= 1`` split is synced.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from src.config import Config, load_config
from src.ledger import HoldingRecord, Ledger
from src.market_data import StockSplitEvent, fetch_stock_splits
from src.notion_sync import (
    US_SYNCABLE_ASSET_TYPES,
    NotionSyncClient,
    diff_notion_properties,
    prop_number,
)
from src.ops import create_rolling_backup, default_lock_path, sync_lock, trim_log_file

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppliedSplit:
    """Record of a newly discovered and applied stock split."""

    ticker: str
    split_date: str
    ratio: float
    old_shares: float
    new_shares: float
    old_avg_price_usd: float
    new_avg_price_usd: float


@dataclass
class SplitSyncResult:
    """Summary of a stock split discovery & Notion patch run."""

    dry_run: bool
    tickers_checked: int = 0
    new_splits: list[AppliedSplit] = field(default_factory=list)
    updated_holdings: list[HoldingRecord] = field(default_factory=list)
    notion_updated_count: int = 0
    notion_skipped_count: int = 0
    price_refresh_triggered: bool = False


def sync_splits_in_ledger(
    ledger: Ledger,
    *,
    splits_fetcher: Callable[..., list[StockSplitEvent]] | None = None,
) -> tuple[int, list[AppliedSplit], list[HoldingRecord]]:
    """Query Yahoo Finance for splits on active US holdings and update SQLite.

    Returns ``(tickers_checked, applied_splits, updated_holdings)``.
    """
    fetcher = splits_fetcher or fetch_stock_splits
    active_holdings = ledger.get_all_holdings(status="Active")

    tickers_checked = 0
    applied: list[AppliedSplit] = []
    updated_tickers: list[str] = []
    updated_seen: set[str] = set()

    for holding in active_holdings:
        if holding.asset_type is not None and holding.asset_type not in US_SYNCABLE_ASSET_TYPES:
            continue

        earliest_trade_date = ledger.get_earliest_trade_date(holding.ticker)
        if earliest_trade_date is None:
            continue

        tickers_checked += 1
        events = fetcher(holding.ticker, since_date=earliest_trade_date)
        if not events:
            continue

        for event in events:
            if event.split_date <= earliest_trade_date:
                continue

            before = ledger.get_holding(holding.ticker) or holding
            inserted = ledger.record_split(
                holding.ticker,
                event.split_date,
                event.ratio,
                recompute=True,
            )
            if not inserted:
                continue

            after = ledger.get_holding(holding.ticker) or before
            applied.append(
                AppliedSplit(
                    ticker=holding.ticker,
                    split_date=event.split_date,
                    ratio=event.ratio,
                    old_shares=before.current_shares,
                    new_shares=after.current_shares,
                    old_avg_price_usd=before.avg_price_usd,
                    new_avg_price_usd=after.avg_price_usd,
                )
            )
            logger.info(
                "Applied stock split %s on %s (ratio %.6g:1): shares %.7f -> %.7f, avg_price $%.4f -> $%.4f",
                holding.ticker,
                event.split_date,
                event.ratio,
                before.current_shares,
                after.current_shares,
                before.avg_price_usd,
                after.avg_price_usd,
            )
            if holding.ticker not in updated_seen:
                updated_seen.add(holding.ticker)
                updated_tickers.append(holding.ticker)

    updated_holdings = [
        h
        for ticker in updated_tickers
        if (h := ledger.get_holding(ticker)) is not None
    ]
    return tickers_checked, applied, updated_holdings


def patch_split_holdings_to_notion(
    updated_holdings: Sequence[HoldingRecord],
    config: Config,
    notion: NotionSyncClient,
    *,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Patch split-adjusted ``Current Shares`` and ``Avg Price USD`` to Notion."""
    holdings_pages = notion.fetch_holdings(config.notion_holdings_db_id)
    pages_by_ticker = {h.ticker.upper(): h for h in holdings_pages if h.ticker}

    updated_count = 0
    skipped_count = 0

    for holding in updated_holdings:
        page = pages_by_ticker.get(holding.ticker.upper())
        if page is None:
            logger.warning(
                "Split-adjusted ticker %s not found in Notion Dime Investment; skipping patch.",
                holding.ticker,
            )
            skipped_count += 1
            continue

        desired_props = {
            "Current Shares": prop_number(holding.current_shares, decimals=7),
            "Avg Price USD": prop_number(holding.avg_price_usd, decimals=4),
        }
        patch_props = diff_notion_properties(page.properties, desired_props)
        if patch_props:
            updated_count += 1
            if not dry_run:
                notion.update_page(page.page_id, patch_props)
        else:
            skipped_count += 1

    return updated_count, skipped_count


def run_sync_splits(
    config: Config,
    *,
    dry_run: bool = False,
    db_path: str | Path | None = None,
    sync_notion: bool = True,
    auto_refresh_prices: bool = True,
    notion_client: NotionSyncClient | None = None,
    splits_fetcher: Callable[..., list[StockSplitEvent]] | None = None,
    price_refresher: Callable[..., object] | None = None,
    _acquire_lock: bool = True,
) -> SplitSyncResult:
    """Check active US holdings for new stock splits, update SQLite, and patch Notion."""
    target_db = Path(db_path) if db_path is not None else config.db_path
    result = SplitSyncResult(dry_run=dry_run)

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
            tickers_checked, new_splits, updated_holdings = sync_splits_in_ledger(
                ledger,
                splits_fetcher=splits_fetcher,
            )
            result.tickers_checked = tickers_checked
            result.new_splits = new_splits
            result.updated_holdings = updated_holdings

            if sync_notion and updated_holdings:
                if notion_client is not None:
                    notion_ctx = nullcontext(notion_client)
                elif config.notion_token and config.notion_holdings_db_id:
                    notion_ctx = NotionSyncClient(config.notion_token)
                else:
                    logger.warning(
                        "Skipping Notion split patch: NOTION_TOKEN or NOTION_HOLDINGS_DB_ID not configured."
                    )
                    return result

                with notion_ctx as notion:
                    u_cnt, s_cnt = patch_split_holdings_to_notion(
                        updated_holdings,
                        config,
                        notion,
                        dry_run=dry_run,
                    )
                    result.notion_updated_count = u_cnt
                    result.notion_skipped_count = s_cnt

        if (
            not dry_run
            and sync_notion
            and auto_refresh_prices
            and result.notion_updated_count > 0
        ):
            try:
                if price_refresher is not None:
                    price_refresher(config, force=True, dry_run=False, db_path=target_db)
                else:
                    from src.sync_prices import run_sync_prices

                    run_sync_prices(
                        config,
                        dry_run=False,
                        force=True,
                        db_path=target_db,
                        notion_client=notion_client,
                        _acquire_lock=False,
                    )
                result.price_refresh_triggered = True
            except Exception as exc:
                logger.warning("Post-split live price + KPI refresh failed: %s", exc)

        if not dry_run and str(target_db) != ":memory:":
            trim_log_file(target_db.parent / "cron.log", max_bytes=config.cron_log_max_bytes)

    return result


def format_split_sync_summary(result: SplitSyncResult) -> str:
    mode = "DRY-RUN (no DB/Notion writes)" if result.dry_run else "LIVE (committed)"
    lines = [
        f"=== Dime! Stock Split Sync [{mode}] ===",
        (
            f"Active US tickers checked: {result.tickers_checked} | "
            f"New splits detected: {len(result.new_splits)} | "
            f"Notion updated: {result.notion_updated_count} | "
            f"Notion skipped: {result.notion_skipped_count}"
        ),
    ]
    if result.new_splits:
        lines.append("")
        lines.append("Applied Splits:")
        for sp in result.new_splits:
            lines.append(
                f"  {sp.split_date} | {sp.ticker:<7} | {sp.ratio:g}:1 | "
                f"Shares {sp.old_shares:.7f} -> {sp.new_shares:.7f} | "
                f"Avg Price ${sp.old_avg_price_usd:,.4f} -> ${sp.new_avg_price_usd:,.4f}"
            )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Check yfinance for stock splits on active US holdings, update SQLite stock_splits, "
            "recompute holdings, and patch Current Shares + Avg Price USD to Notion."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate split detection and Notion patches without writing to SQLite or Notion.",
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Only update SQLite stock_splits and holdings; skip patching Notion.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Override SQLite database path (defaults to PORTFOLIO_DB_PATH or data/portfolio.db).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    config = load_config()
    result = run_sync_splits(
        config,
        dry_run=args.dry_run,
        db_path=args.db,
        sync_notion=not args.local_only,
    )
    print(format_split_sync_summary(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
