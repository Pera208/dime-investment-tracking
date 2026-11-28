"""Sync Dime! Confirmation Note PDFs from Gmail IMAP into the local SQLite ledger.

Milestone 2 scope: Gmail IMAP -> SQLite only (no live Notion writes).
"""

from __future__ import annotations

import argparse
import logging
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Sequence

from src.config import Config, load_config
from src.dime_parser import DimeParseError, ParsedTrade, parse_confirmation_pdf
from src.gmail_client import GmailClient
from src.ledger import HoldingRecord, Ledger

logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    """Summary of a Gmail -> SQLite trade sync run."""

    dry_run: bool
    emails_matched: int = 0
    emails_skipped: int = 0
    emails_processed: int = 0
    pdfs_parsed: int = 0
    new_trades: list[ParsedTrade] = field(default_factory=list)
    duplicate_trades: int = 0
    updated_tickers: list[str] = field(default_factory=list)
    updated_holdings: list[HoldingRecord] = field(default_factory=list)
    all_holdings: list[HoldingRecord] = field(default_factory=list)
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


def run_sync_trades(
    config: Config,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    since: str | date | None = None,
    db_path: str | Path | None = None,
    mailbox: str = "INBOX",
    gmail_client: GmailClient | None = None,
) -> SyncResult:
    """Fetch unprocessed Dime! confirmation emails, parse PDFs, and update SQLite.

    When ``dry_run=True``, all reads come from a read-only snapshot copied into
    memory so zero writes are made to the SQLite database file on disk.
    """
    if limit is not None and limit < 1:
        raise ValueError("--limit must be a positive integer.")
    since_date = _validate_since(since)

    target_db = db_path if db_path is not None else config.db_path
    result = SyncResult(dry_run=dry_run)
    updated_ticker_set: set[str] = set()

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
        else GmailClient(config.gmail_address, config.gmail_app_password)
    )

    with ledger_ctx as ledger, client_ctx as client:
        for email_msg in client.iter_confirmation_emails(since=since_date, mailbox=mailbox):
            result.emails_matched += 1

            if ledger.is_email_processed(email_msg.message_id):
                result.emails_skipped += 1
                continue

            email_had_error = False
            for attachment in email_msg.attachments:
                try:
                    trades = parse_confirmation_pdf(
                        attachment.data,
                        password=config.dime_pdf_password or None,
                    )
                except DimeParseError as exc:
                    err_msg = (
                        f"Failed to parse {attachment.filename!r} from email "
                        f"{email_msg.message_id} ({email_msg.subject!r}): {exc}"
                    )
                    logger.error(err_msg)
                    result.errors.append(err_msg)
                    email_had_error = True
                    continue

                result.pdfs_parsed += 1
                for trade in trades:
                    inserted = ledger.record_trade(trade)
                    if inserted:
                        result.new_trades.append(trade)
                        updated_ticker_set.add(trade.ticker)
                    else:
                        result.duplicate_trades += 1

            if not email_had_error:
                ledger.mark_email_processed(
                    email_msg.message_id,
                    subject=email_msg.subject,
                )

            result.emails_processed += 1
            if limit is not None and result.emails_processed >= limit:
                break

        result.updated_tickers = sorted(updated_ticker_set)
        result.updated_holdings = [
            h
            for ticker in result.updated_tickers
            if (h := ledger.get_holding(ticker)) is not None
        ]
        result.all_holdings = ledger.get_all_holdings()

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
    """Format a human-readable summary of synced trades and updated holdings."""
    mode = "DRY-RUN (no database writes)" if result.dry_run else "LIVE (committed to SQLite)"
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

    if result.new_trades:
        lines.append("")
        lines.append("New Trades:")
        for t in result.new_trades:
            lines.append(
                f"  {t.trade_date} | {t.order_id} | {t.trade_type:<4} | {t.ticker:<8} | "
                f"{t.shares:>11.7f} @ ${t.price_usd:,.2f} | "
                f"Total ${t.total_usd:,.2f} / ฿{t.total_thb:,.2f}"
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
        description="Sync Dime! Confirmation Note PDFs from Gmail IMAP into local SQLite."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate parsing and cost-basis updates in memory without writing to SQLite.",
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
        default="INBOX",
        help="IMAP mailbox to scan (default: INBOX).",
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
    )
    print(format_sync_summary(result))
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
