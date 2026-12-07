"""Sync Dime! Confirmation Note PDFs from Gmail IMAP into SQLite and optionally Notion."""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Sequence

from src import dime_parser
from src.config import Config, load_config
from src.dime_parser import DimeParseError, ParsedTrade
from src.gmail_client import GmailClient
from src.ledger import HoldingRecord, Ledger
from src.market_data import StockSplitEvent, TickerMetadata, fetch_ticker_metadata
from src.notion_sync import (
    NotionHoldingPage,
    NotionSyncClient,
    build_external_icon,
    build_holding_basis_properties,
    build_trade_log_properties,
    diff_notion_properties,
)
from src.ops import create_rolling_backup, default_lock_path, sync_lock, trim_log_file
from src.sync_splits import AppliedSplit, sync_splits_in_ledger

logger = logging.getLogger(__name__)


@dataclass
class NotionTradeSyncStats:
    """Counts of Notion Investment & Trade Log operations performed (or previewed)."""

    enabled: bool = False
    holdings_created: int = 0
    holdings_updated: int = 0
    holdings_skipped: int = 0
    trades_created: int = 0
    trades_skipped: int = 0


@dataclass
class SyncResult:
    """Summary of a Gmail -> SQLite (and optional Notion) trade sync run."""

    dry_run: bool
    emails_matched: int = 0
    emails_skipped: int = 0
    emails_processed: int = 0
    non_us_emails_skipped: int = 0
    pdfs_parsed: int = 0
    new_trades: list[ParsedTrade] = field(default_factory=list)
    duplicate_trades: int = 0
    updated_tickers: list[str] = field(default_factory=list)
    updated_holdings: list[HoldingRecord] = field(default_factory=list)
    all_holdings: list[HoldingRecord] = field(default_factory=list)
    applied_splits: list[AppliedSplit] = field(default_factory=list)
    notion: NotionTradeSyncStats = field(default_factory=NotionTradeSyncStats)
    price_refresh_triggered: bool = False
    errors: list[str] = field(default_factory=list)


def _validate_since(raw_since: str | date | None) -> date | None:
    if raw_since is None:
        return None
    if isinstance(raw_since, date):
        return raw_since
    try:
        return date.fromisoformat(raw_since)
    except ValueError as exc:
        raise ValueError(f"Invalid --since date {raw_since!r}; expected YYYY-MM-DD.") from exc


def sync_ledger_to_notion(
    ledger: Ledger,
    config: Config,
    notion: NotionSyncClient,
    *,
    dry_run: bool = False,
    metadata_fetcher: Callable[[str], TickerMetadata] | None = None,
) -> NotionTradeSyncStats:
    """Sync holdings cost basis and missing trade logs from SQLite to Notion.

    - Auto-creates missing ticker rows in ``Dime Investment``, doing a one-time
      ``yfinance`` metadata lookup for page icon (Google S2 favicon), ``Asset Name``,
      and ``Asset Type`` (``Equity ETF`` vs ``Individual Stock``).
    - Patches ``Current Shares``, ``Avg Price USD``, ``Cost ($)``, and ``Status``
      only when rounded values differ (skipping unchanged rows).
    - Creates missing ``Dime Trade Logs`` rows linked to ``Dime Investment``.
    - Makes zero Notion write calls when ``dry_run=True``.
    """
    if not config.notion_holdings_db_id or not config.notion_trades_db_id:
        raise ValueError(
            "Missing NOTION_HOLDINGS_DB_ID or NOTION_TRADES_DB_ID in environment / .env."
        )

    stats = NotionTradeSyncStats(enabled=True)
    fetch_meta = metadata_fetcher or fetch_ticker_metadata

    notion_holdings = notion.fetch_holdings(config.notion_holdings_db_id)
    holdings_by_ticker: dict[str, NotionHoldingPage] = {
        h.ticker: h for h in notion_holdings if h.ticker
    }
    existing_trade_keys = notion.fetch_trade_keys(config.notion_trades_db_id)

    ticker_to_page_id: dict[str, str] = {}

    # 1. Upsert Dime Investment holdings
    for holding in ledger.get_all_holdings():
        existing_page = holdings_by_ticker.get(holding.ticker)
        if existing_page is None:
            stats.holdings_created += 1
            if dry_run:
                ticker_to_page_id[holding.ticker] = f"dry-run-holding-{holding.ticker}"
            else:
                meta = fetch_meta(holding.ticker)
                props = build_holding_basis_properties(
                    holding,
                    include_ticker=True,
                    default_asset_type=meta.asset_type,
                    asset_name=meta.asset_name,
                )
                icon = build_external_icon(meta.favicon_url) if meta.favicon_url else None
                created = notion.create_page(config.notion_holdings_db_id, props, icon=icon)
                page_id = str(created["id"])
                ticker_to_page_id[holding.ticker] = page_id
                ledger.set_holding_notion_page_id(holding.ticker, page_id)
        else:
            page_id = existing_page.page_id
            ticker_to_page_id[holding.ticker] = page_id
            if not dry_run and holding.notion_page_id != page_id:
                ledger.set_holding_notion_page_id(holding.ticker, page_id)

            desired_props = build_holding_basis_properties(holding, include_ticker=False)
            patch_props = diff_notion_properties(existing_page.properties, desired_props)
            if patch_props:
                stats.holdings_updated += 1
                if not dry_run:
                    notion.update_page(page_id, patch_props)
            else:
                stats.holdings_skipped += 1

    # 2. Create missing Dime Trade Logs linked to Dime Investment
    for trade in ledger.get_trades():
        investment_page_id = ticker_to_page_id.get(trade.ticker)
        if not investment_page_id:
            logger.warning(
                "Skipping Notion Trade Log for %s (%s): no matching Investment page ID.",
                trade.order_id,
                trade.ticker,
            )
            continue

        existing_trade_page_id = (
            existing_trade_keys.get((trade.order_id, investment_page_id))
            or existing_trade_keys.get((trade.order_id, ""))
        )
        if trade.notion_page_id or existing_trade_page_id:
            stats.trades_skipped += 1
            if not dry_run and not trade.notion_page_id and existing_trade_page_id:
                ledger.set_trade_notion_page_id(
                    trade.order_id, trade.ticker, existing_trade_page_id
                )
            continue

        stats.trades_created += 1
        if not dry_run:
            trade_props = build_trade_log_properties(
                trade,
                investment_page_id=investment_page_id,
            )
            created_trade = notion.create_page(config.notion_trades_db_id, trade_props)
            trade_page_id = str(created_trade["id"])
            ledger.set_trade_notion_page_id(trade.order_id, trade.ticker, trade_page_id)
            existing_trade_keys[(trade.order_id, investment_page_id)] = trade_page_id

    return stats


def run_sync_trades(
    config: Config,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    since: str | date | None = None,
    db_path: str | Path | None = None,
    mailbox: str | None = None,
    sync_notion: bool = False,
    sync_splits: bool = False,
    auto_refresh_prices: bool = True,
    gmail_client: GmailClient | None = None,
    notion_client: NotionSyncClient | None = None,
    metadata_fetcher: Callable[[str], TickerMetadata] | None = None,
    splits_fetcher: Callable[..., list[StockSplitEvent]] | None = None,
    price_refresher: Callable[..., object] | None = None,
    _acquire_lock: bool = True,
) -> SyncResult:
    """Fetch unprocessed Dime! confirmation emails, parse PDFs, and update SQLite (+ optional Notion).

    When ``dry_run=True``, all reads come from a read-only snapshot copied into
    memory so zero writes are made to SQLite or Notion.
    When ``not dry_run`` and ``sync_notion=True`` and ``>= 1`` trade or split was synced
    to Notion, automatically triggers a live price + KPI refresh (``force=True``).
    """
    if limit is not None and limit < 1:
        raise ValueError("--limit must be a positive integer.")
    since_date = _validate_since(since)

    target_db = Path(db_path) if db_path is not None else config.db_path
    result = SyncResult(dry_run=dry_run)
    updated_ticker_set: set[str] = set()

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

        client_ctx = (
            nullcontext(gmail_client)
            if gmail_client is not None
            else GmailClient.from_config(config)
        )

        def _handle_skipped(_message_id: str, _subject: str) -> None:
            result.emails_matched += 1
            result.emails_skipped += 1

        with ledger_ctx as ledger, client_ctx as client:
            for email_msg in client.iter_confirmation_emails(
                since=since_date,
                mailbox=mailbox or config.gmail_mailbox,
                sender=config.dime_sender,
                skip_message_ids=ledger.is_email_processed,
                on_skipped=_handle_skipped,
            ):
                result.emails_matched += 1

                # Defensive check in case an already-processed email slipped past header check
                if ledger.is_email_processed(email_msg.message_id):
                    result.emails_skipped += 1
                    continue

                if not email_msg.attachments:
                    logger.warning(
                        "Confirmation Note email %s (%r) has 0 PDF attachments; "
                        "not marking in processed_emails.",
                        email_msg.message_id,
                        email_msg.subject,
                    )
                    result.emails_processed += 1
                    if limit is not None and result.emails_processed >= limit:
                        break
                    continue

                email_had_error = False
                trades_parsed_in_email = 0
                saw_non_us_marker = dime_parser.is_non_us_confirmation_text(email_msg.subject)

                for attachment in email_msg.attachments:
                    try:
                        pdf_text = dime_parser.extract_pdf_text(
                            attachment.data,
                            password=config.dime_pdf_password or None,
                        )
                        trades = dime_parser.parse_confirmation_text(pdf_text)
                    except DimeParseError as exc:
                        err_msg = (
                            f"Failed to parse {attachment.filename!r} from email "
                            f"{email_msg.message_id} ({email_msg.subject!r}): {exc}"
                        )
                        logger.error(err_msg)
                        result.errors.append(err_msg)
                        email_had_error = True
                        continue

                    if dime_parser.is_non_us_confirmation_text(pdf_text):
                        saw_non_us_marker = True

                    result.pdfs_parsed += 1
                    trades_parsed_in_email += len(trades)
                    for trade in trades:
                        inserted = ledger.record_trade(trade)
                        if inserted:
                            result.new_trades.append(trade)
                            updated_ticker_set.add(trade.ticker)
                        else:
                            result.duplicate_trades += 1

                if trades_parsed_in_email == 0 and not email_had_error:
                    if saw_non_us_marker:
                        logger.info(
                            "Skipped non-US confirmation note %s (%r)",
                            email_msg.message_id,
                            email_msg.subject,
                        )
                        ledger.mark_email_processed(
                            email_msg.message_id,
                            subject=email_msg.subject,
                        )
                        result.non_us_emails_skipped += 1
                    else:
                        logger.warning(
                            "Confirmation Note email %s (%r) parsed 0 trades from %d PDF(s); "
                            "not marking in processed_emails.",
                            email_msg.message_id,
                            email_msg.subject,
                            len(email_msg.attachments),
                        )
                elif not email_had_error:
                    ledger.mark_email_processed(
                        email_msg.message_id,
                        subject=email_msg.subject,
                    )

                result.emails_processed += 1
                if limit is not None and result.emails_processed >= limit:
                    break

            if sync_splits:
                _checked, applied_splits, split_holdings = sync_splits_in_ledger(
                    ledger,
                    splits_fetcher=splits_fetcher,
                )
                result.applied_splits = applied_splits
                for split_holding in split_holdings:
                    updated_ticker_set.add(split_holding.ticker)

            result.updated_tickers = sorted(updated_ticker_set)
            result.updated_holdings = [
                h
                for ticker in result.updated_tickers
                if (h := ledger.get_holding(ticker)) is not None
            ]
            result.all_holdings = ledger.get_all_holdings()

            if sync_notion:
                notion_ctx = (
                    nullcontext(notion_client)
                    if notion_client is not None
                    else NotionSyncClient(config.notion_token)
                )
                with notion_ctx as notion:
                    result.notion = sync_ledger_to_notion(
                        ledger,
                        config,
                        notion,
                        dry_run=dry_run,
                        metadata_fetcher=metadata_fetcher,
                    )

        synced_any_to_notion = (
            sync_notion
            and (
                result.notion.trades_created > 0
                or result.notion.holdings_created > 0
                or result.notion.holdings_updated > 0
                or bool(result.applied_splits)
            )
        )
        if not dry_run and auto_refresh_prices and synced_any_to_notion:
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
                logger.warning("Post-trade live price + KPI refresh failed: %s", exc)

        if not dry_run and str(target_db) != ":memory:":
            trim_log_file(target_db.parent / "cron.log", max_bytes=config.cron_log_max_bytes)

    return result


def format_holdings_table(holdings: Sequence[HoldingRecord]) -> str:
    """Render a clean ASCII table of holdings for CLI inspection / PDF cross-check."""
    if not holdings:
        return "(no holdings)"

    headers = (
        "ticker",
        "current_shares",
        "avg_price_usd",
        "cost_usd",
        "cost_thb",
        "avg_buy_fx",
        "status",
    )
    rows = [
        (
            h.ticker,
            f"{h.current_shares:.7f}",
            f"{h.avg_price_usd:,.4f}",
            f"{h.cost_usd:,.2f}",
            f"{h.cost_thb:,.2f}",
            f"{h.avg_buy_fx:,.4f}",
            h.status,
        )
        for h in holdings
    ]

    widths = [
        max(len(headers[col]), max(len(r[col]) for r in rows))
        for col in range(len(headers))
    ]
    align_right = {1, 2, 3, 4, 5}

    def _fmt_row(values: Sequence[str]) -> str:
        cells = [
            val.rjust(widths[i]) if i in align_right else val.ljust(widths[i])
            for i, val in enumerate(values)
        ]
        return " | ".join(cells)

    separator = "-+-".join("-" * w for w in widths)
    lines = [_fmt_row(headers), separator, *(_fmt_row(r) for r in rows)]

    total_cost_usd = sum(h.cost_usd for h in holdings if h.status == "Active")
    total_cost_thb = sum(h.cost_thb for h in holdings if h.status == "Active")
    active_count = sum(1 for h in holdings if h.status == "Active")
    closed_count = sum(1 for h in holdings if h.status != "Active")
    lines.append(separator)
    lines.append(
        f"Active: {active_count} | Closed: {closed_count} | "
        f"Total Cost (USD): ${total_cost_usd:,.2f} | Total Cost (THB): ฿{total_cost_thb:,.2f}"
    )
    return "\n".join(lines)


def format_sync_summary(result: SyncResult) -> str:
    """Format a human-readable summary of synced trades, holdings, and optional Notion sync."""
    mode = "DRY-RUN (no database/Notion writes)" if result.dry_run else "LIVE (committed)"
    lines = [
        f"=== Dime! Trade Sync [{mode}] ===",
        (
            f"Emails matched: {result.emails_matched} | "
            f"Skipped (already processed): {result.emails_skipped} | "
            f"Processed: {result.emails_processed} | "
            f"PDFs parsed: {result.pdfs_parsed}"
        ),
        (
            f"New trades: {len(result.new_trades)} | "
            f"Duplicate trades ignored: {result.duplicate_trades} | "
            f"Errors: {len(result.errors)}"
        ),
    ]

    if result.notion.enabled:
        verb = "Would sync" if result.dry_run else "Synced"
        lines.append(
            f"Notion ({verb}): "
            f"Holdings +{result.notion.holdings_created} created / "
            f"~{result.notion.holdings_updated} updated / "
            f"={result.notion.holdings_skipped} unchanged | "
            f"Trade Logs +{result.notion.trades_created} created / "
            f"={result.notion.trades_skipped} existing"
        )

    if result.new_trades:
        lines.append("")
        lines.append("New Trades:")
        for t in result.new_trades:
            lines.append(
                f"  {t.trade_date} | {t.order_id} | {t.trade_type:<4} | {t.ticker:<8} | "
                f"{t.shares:>11.7f} @ ${t.price_usd:,.2f} | "
                f"Total ${t.total_usd:,.2f} / ฿{t.total_thb:,.2f}"
            )

    if result.applied_splits:
        lines.append("")
        lines.append("Stock Splits Applied:")
        for sp in result.applied_splits:
            lines.append(
                f"  {sp.split_date} | {sp.ticker:<8} | {sp.ratio:g}:1 | "
                f"Shares {sp.old_shares:.7f} -> {sp.new_shares:.7f} | "
                f"Avg Price ${sp.old_avg_price_usd:,.4f} -> ${sp.new_avg_price_usd:,.4f}"
            )

    if result.updated_holdings:
        lines.append("")
        lines.append("Updated Holdings:")
        lines.append(format_holdings_table(result.updated_holdings))

    if result.errors:
        lines.append("")
        lines.append("Errors:")
        for err in result.errors:
            lines.append(f"  - {err}")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync Dime! Confirmation Note PDFs from Gmail IMAP into SQLite and optionally Notion."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate parsing and updates in memory without writing to SQLite or Notion.",
    )
    parser.add_argument(
        "--sync-notion",
        action="store_true",
        help="Also sync missing Dime Trade Logs and updated Dime Investment basis to Notion.",
    )
    parser.add_argument(
        "--sync-splits",
        action="store_true",
        help="Also check yfinance for corporate stock splits on active US holdings.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of unprocessed confirmation emails to process.",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Only search Gmail emails on or after this ISO date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Override SQLite database path (defaults to PORTFOLIO_DB_PATH or data/portfolio.db).",
    )
    parser.add_argument(
        "--mailbox",
        type=str,
        help="IMAP mailbox to scan (defaults to GMAIL_MAILBOX).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    config = load_config()
    result = run_sync_trades(
        config,
        dry_run=args.dry_run,
        limit=args.limit,
        since=args.since,
        db_path=args.db,
        mailbox=args.mailbox,
        sync_notion=args.sync_notion,
        sync_splits=args.sync_splits,
    )
    print(format_sync_summary(result))
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
