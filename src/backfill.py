"""Historical backfill CLI for scanning all Dime! Confirmation Note emails.

Milestone 2 scope: Gmail IMAP -> SQLite only (no live Notion writes).
Prints a full holdings table at completion for cross-checking against Dimemonth.pdf.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Sequence

from src.config import Config, load_config
from src.gmail_client import GmailClient
from src.sync_trades import (
    SyncResult,
    format_holdings_table,
    run_sync_trades,
)


def format_backfill_report(result: SyncResult) -> str:
    """Format backfill summary plus the complete holdings cross-check table."""
    mode = "DRY-RUN (no database writes)" if result.dry_run else "LIVE (committed to SQLite)"
    lines = [
        f"=== Dime! Historical Backfill [{mode}] ===",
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
        "",
        "Computed Holdings (cross-check against Dimemonth.pdf):",
        format_holdings_table(result.all_holdings),
    ]

    if result.errors:
        lines.append("")
        lines.append("Errors:")
        for err in result.errors:
            lines.append(f"  - {err}")

    return "\n".join(lines)


def run_backfill(
    config: Config,
    *,
    dry_run: bool = False,
    since: str | None = None,
    limit: int | None = None,
    db_path: str | Path | None = None,
    mailbox: str = "INBOX",
    gmail_client: GmailClient | None = None,
) -> SyncResult:
    """Scan all historical Dime! Confirmation Note emails into SQLite (or dry-run)."""
    return run_sync_trades(
        config,
        dry_run=dry_run,
        limit=limit,
        since=since,
        db_path=db_path,
        mailbox=mailbox,
        gmail_client=gmail_client,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Backfill all historical Dime! Confirmation Note emails from Gmail into SQLite."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate full historical backfill in memory without writing to SQLite.",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Optional lower-bound ISO date (YYYY-MM-DD) for IMAP search.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional maximum number of unprocessed confirmation emails to scan.",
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
    result = run_backfill(
        config,
        dry_run=args.dry_run,
        since=args.since,
        limit=args.limit,
        db_path=args.db,
        mailbox=args.mailbox,
    )
    print(format_backfill_report(result))
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
