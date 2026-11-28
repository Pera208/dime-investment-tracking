"""Sync Mutual Fund holdings and reconcile Offshore US share counts from Monthly Statements.

Parses ``[Dime!] สรุปข้อมูลการลงทุน ... | Monthly Statement`` PDFs from
``no-reply@dime.co.th`` (or a local ``--pdf`` file) using ``pdfplumber``:
1. Extracts Mutual Fund rows (Page 2), skips any ticker in ``IGNORED_TICKERS``,
   and updates matching ``Dime Investment`` rows in Notion (``Current Shares``,
   ``Value (฿)``, ``Value ($)``, ``P/L %``, ``Status = Active``, ``Last Synced``).
2. Extracts Offshore US Stock/ETF share counts (Pages 5–6) and logs a clear
   ``WARNING`` if any ticker's SQLite ``current_shares`` differs from the statement
   by ``> 1e-4`` (e.g., to catch stock splits like ``SNDK`` automatically).
"""

from __future__ import annotations

import argparse
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from src import dime_parser
from src.config import Config, load_config
from src.dime_parser import (
    DimeParseError,
    MutualFundHolding,
    OffshoreHoldingSnapshot,
    ParsedMonthlyStatement,
)
from src.gmail_client import GmailClient
from src.ledger import HoldingRecord, Ledger
from src.market_data import MarketDataError, fetch_market_data
from src.notion_sync import (
    NotionHoldingPage,
    NotionSyncClient,
    build_mutual_fund_properties,
    diff_notion_properties,
)
from src.sync_prices import ICT_TZ

logger = logging.getLogger(__name__)

SHARE_RECONCILE_TOLERANCE = 1e-4


def normalize_ticker_key(name: str) -> str:
    """Normalize ticker/fund names by stripping all whitespace and uppercasing."""
    return re.sub(r"\s+", "", name).upper()


@dataclass(frozen=True)
class MutualFundSyncItem:
    """Result for a single Mutual Fund row from a Monthly Statement."""

    fund_name: str
    units: float
    value_thb: float
    value_usd: float
    pl_pct: float
    action: str  # "UPDATED" | "WOULD_UPDATE" | "UNCHANGED" | "IGNORED" | "NOT_IN_NOTION"


@dataclass(frozen=True)
class ShareDiscrepancy:
    """Mismatch (> 1e-4 shares) between Monthly Statement Offshore shares and SQLite ledger."""

    ticker: str
    statement_shares: float
    sqlite_shares: float
    diff_shares: float


@dataclass
class MonthlySyncResult:
    """Summary of a Monthly Statement Mutual Fund sync and Offshore share reconciliation."""

    dry_run: bool
    usd_thb: float | None = None
    synced_at_ict: str = ""
    emails_matched: int = 0
    emails_skipped: int = 0
    emails_processed: int = 0
    pdfs_parsed: int = 0
    mutual_funds: list[MutualFundSyncItem] = field(default_factory=list)
    funds_updated: int = 0
    funds_unchanged: int = 0
    funds_ignored: int = 0
    funds_unmatched: int = 0
    offshore_checked: int = 0
    discrepancies: list[ShareDiscrepancy] = field(default_factory=list)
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


def _resolve_usd_thb(
    statement: ParsedMonthlyStatement,
    *,
    fx_fetcher: Callable[[], float] | None = None,
) -> float:
    """Resolve USD/THB FX rate via live market data, falling back to statement FX."""
    if fx_fetcher is not None:
        try:
            rate = float(fx_fetcher())
            if rate > 0:
                return rate
        except Exception as exc:
            logger.warning("Custom fx_fetcher failed (%s); falling back to statement FX.", exc)
    else:
        try:
            snapshot = fetch_market_data([])
            if snapshot.usd_thb > 0:
                return snapshot.usd_thb
        except (MarketDataError, Exception) as exc:
            logger.warning("Live USD/THB fetch failed (%s); falling back to statement FX.", exc)

    if statement.statement_usd_thb and statement.statement_usd_thb > 0:
        return statement.statement_usd_thb

    raise MarketDataError("Unable to determine USD/THB FX rate from live market data or statement.")


def reconcile_offshore_shares(
    statement_holdings: Sequence[OffshoreHoldingSnapshot],
    sqlite_holdings: Mapping[str, HoldingRecord],
    *,
    ignored_tickers: frozenset[str] = frozenset(),
    tolerance: float = SHARE_RECONCILE_TOLERANCE,
) -> tuple[int, list[ShareDiscrepancy]]:
    """Compare Offshore US share counts against SQLite ``current_shares``.

    Emits a clear ``WARNING`` whenever ``abs(statement_shares - sqlite_shares) > tolerance``
    so corporate actions like stock splits (e.g., ``SNDK``) or missed trades are flagged.
    """
    checked = 0
    discrepancies: list[ShareDiscrepancy] = []
    seen_tickers: set[str] = set()
    ignored_keys = frozenset(normalize_ticker_key(t) for t in ignored_tickers)

    for snap in statement_holdings:
        ticker = snap.ticker.strip().upper()
        if not ticker or normalize_ticker_key(ticker) in ignored_keys:
            continue
        seen_tickers.add(ticker)
        checked += 1

        local = sqlite_holdings.get(ticker)
        sqlite_shares = local.current_shares if local is not None else 0.0
        diff = snap.shares - sqlite_shares

        if abs(diff) > tolerance:
            discrepancy = ShareDiscrepancy(
                ticker=ticker,
                statement_shares=snap.shares,
                sqlite_shares=sqlite_shares,
                diff_shares=diff,
            )
            discrepancies.append(discrepancy)
            logger.warning(
                "Share count mismatch for %s: Monthly Statement has %.7f shares vs SQLite %.7f "
                "(diff %+.7f > %.0e) — possible stock split or missed trade.",
                ticker,
                snap.shares,
                sqlite_shares,
                diff,
                tolerance,
            )

    # Also check active SQLite holdings (> tolerance) missing from a non-empty Offshore table
    if statement_holdings:
        for ticker, local in sorted(sqlite_holdings.items()):
            clean = ticker.strip().upper()
            if clean in seen_tickers or normalize_ticker_key(clean) in ignored_keys:
                continue
            if local.status == "Active" and local.current_shares > tolerance:
                checked += 1
                diff = -local.current_shares
                discrepancy = ShareDiscrepancy(
                    ticker=clean,
                    statement_shares=0.0,
                    sqlite_shares=local.current_shares,
                    diff_shares=diff,
                )
                discrepancies.append(discrepancy)
                logger.warning(
                    "Share count mismatch for %s: missing from Monthly Statement Offshore table "
                    "(0.0000000 shares) vs SQLite %.7f (diff %+.7f > %.0e) — possible ticker change or missed sell.",
                    clean,
                    local.current_shares,
                    diff,
                    tolerance,
                )

    return checked, discrepancies


def _sync_statement_mutual_funds(
    mutual_funds: Sequence[MutualFundHolding],
    *,
    notion: NotionSyncClient | None,
    holdings_by_ticker: Mapping[str, NotionHoldingPage],
    ignored_tickers: frozenset[str],
    usd_thb: float,
    sync_iso: str,
    dry_run: bool,
    result: MonthlySyncResult,
) -> None:
    ignored_keys = frozenset(normalize_ticker_key(t) for t in ignored_tickers)
    holdings_by_key = {
        normalize_ticker_key(k): page for k, page in holdings_by_ticker.items() if k
    }

    for fund in mutual_funds:
        key = normalize_ticker_key(fund.fund_name)
        value_usd = fund.current_value_thb / usd_thb if usd_thb > 0 else 0.0

        if key in ignored_keys:
            result.funds_ignored += 1
            result.mutual_funds.append(
                MutualFundSyncItem(
                    fund_name=fund.fund_name,
                    units=fund.units,
                    value_thb=fund.current_value_thb,
                    value_usd=value_usd,
                    pl_pct=fund.total_return_pct,
                    action="IGNORED",
                )
            )
            logger.info("Skipping ignored Mutual Fund ticker %r (in IGNORED_TICKERS).", fund.fund_name)
            continue

        page = holdings_by_key.get(key)
        if page is None:
            result.funds_unmatched += 1
            result.mutual_funds.append(
                MutualFundSyncItem(
                    fund_name=fund.fund_name,
                    units=fund.units,
                    value_thb=fund.current_value_thb,
                    value_usd=value_usd,
                    pl_pct=fund.total_return_pct,
                    action="NOT_IN_NOTION",
                )
            )
            logger.warning(
                "Mutual Fund %r from Monthly Statement not found in Notion Dime Investment; skipping.",
                fund.fund_name,
            )
            continue

        desired_props = build_mutual_fund_properties(
            current_shares=fund.units,
            value_thb=fund.current_value_thb,
            value_usd=value_usd,
            pl_pct=fund.total_return_pct,
            last_synced_iso=sync_iso,
            status="Active",
        )
        patch_props = diff_notion_properties(
            page.properties,
            desired_props,
            volatile_keys=frozenset({"Last Synced"}),
        )

        if patch_props:
            result.funds_updated += 1
            if dry_run or notion is None:
                action = "WOULD_UPDATE"
            else:
                notion.update_page(page.page_id, patch_props)
                action = "UPDATED"
        else:
            result.funds_unchanged += 1
            action = "UNCHANGED"

        result.mutual_funds.append(
            MutualFundSyncItem(
                fund_name=fund.fund_name,
                units=fund.units,
                value_thb=fund.current_value_thb,
                value_usd=value_usd,
                pl_pct=fund.total_return_pct,
                action=action,
            )
        )


def run_sync_monthly(
    config: Config,
    *,
    dry_run: bool = False,
    pdf_path: str | Path | None = None,
    since: str | date | None = None,
    scan_all: bool = False,
    db_path: str | Path | None = None,
    mailbox: str = "INBOX",
    gmail_client: GmailClient | None = None,
    notion_client: NotionSyncClient | None = None,
    fx_fetcher: Callable[[], float] | None = None,
    now_ict: datetime | None = None,
) -> MonthlySyncResult:
    """Parse Dime! Monthly Statement PDF(s), sync Mutual Funds to Notion, and reconcile US shares.

    By default (``scan_all=False``), only the most recent Monthly Statement email is
    inspected so older historical statements do not trigger false share discrepancies
    against current SQLite holdings. Pass ``scan_all=True`` (``--all``) to scan older ones.
    """
    since_date = _validate_since(since)
    sync_time = (now_ict or datetime.now(ICT_TZ)).astimezone(ICT_TZ)
    sync_iso = sync_time.isoformat(timespec="seconds")

    target_db = Path(db_path) if db_path is not None else config.db_path
    result = MonthlySyncResult(dry_run=dry_run, synced_at_ict=sync_iso)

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

    parsed_statements: list[tuple[ParsedMonthlyStatement, tuple[str, str] | None]] = []

    with ledger_ctx as ledger:
        if pdf_path is not None:
            path = Path(pdf_path)
            logger.info("Using local Monthly Statement PDF: %s", path.name)
            try:
                stmt = dime_parser.parse_monthly_statement_pdf(
                    path,
                    password=config.dime_pdf_password or None,
                )
                result.pdfs_parsed += 1
                parsed_statements.append((stmt, None))
            except (DimeParseError, OSError) as exc:
                err = f"Failed to parse Monthly Statement PDF {str(path)!r}: {exc}"
                logger.error(err)
                result.errors.append(err)
        else:
            client_ctx = (
                nullcontext(gmail_client)
                if gmail_client is not None
                else GmailClient(config.gmail_address, config.gmail_app_password)
            )

            def _handle_skipped(message_id: str, subject: str) -> None:
                result.emails_matched += 1
                result.emails_skipped += 1
                if not scan_all:
                    logger.info(
                        "Latest Monthly Statement email already processed: %r (%s); "
                        "skipping older statements (pass --all to scan older ones).",
                        subject,
                        message_id,
                    )

            with client_ctx as client:
                for email_msg in client.iter_monthly_statement_emails(
                    since=since_date,
                    mailbox=mailbox,
                    skip_message_ids=ledger.is_email_processed,
                    on_skipped=_handle_skipped,
                    latest_only=not scan_all,
                ):
                    result.emails_matched += 1
                    pdf_names = ", ".join(a.filename for a in email_msg.attachments) or "(none)"
                    logger.info(
                        "Selected Monthly Statement email %r | PDF(s): %s",
                        email_msg.subject,
                        pdf_names,
                    )

                    if ledger.is_email_processed(email_msg.message_id):
                        result.emails_skipped += 1
                        continue

                    if not email_msg.attachments:
                        logger.warning(
                            "Monthly Statement email %s (%r) has 0 PDF attachments; "
                            "not marking in processed_emails.",
                            email_msg.message_id,
                            email_msg.subject,
                        )
                        result.emails_processed += 1
                        continue

                    email_had_error = False
                    extracted_any = False

                    for attachment in email_msg.attachments:
                        try:
                            stmt = dime_parser.parse_monthly_statement_pdf(
                                attachment.data,
                                password=config.dime_pdf_password or None,
                            )
                        except DimeParseError as exc:
                            err = (
                                f"Failed to parse Monthly Statement {attachment.filename!r} from "
                                f"{email_msg.message_id} ({email_msg.subject!r}): {exc}"
                            )
                            logger.error(err)
                            result.errors.append(err)
                            email_had_error = True
                            continue

                        result.pdfs_parsed += 1
                        if stmt.mutual_funds or stmt.offshore_holdings:
                            extracted_any = True
                            parsed_statements.append(
                                (stmt, (email_msg.message_id, email_msg.subject))
                            )

                    if not extracted_any and not email_had_error:
                        logger.warning(
                            "Monthly Statement email %s (%r) parsed 0 mutual funds and 0 offshore "
                            "holdings; not marking in processed_emails.",
                            email_msg.message_id,
                            email_msg.subject,
                        )

                    result.emails_processed += 1

        if not parsed_statements:
            return result

        sqlite_holdings = {h.ticker.upper(): h for h in ledger.get_all_holdings()}

        # Fetch Notion holdings once if any statement has Mutual Fund rows to sync
        has_mutual_funds = any(stmt.mutual_funds for stmt, _ in parsed_statements)
        notion_ctx = None
        if has_mutual_funds:
            if notion_client is not None:
                notion_ctx = nullcontext(notion_client)
            elif config.notion_holdings_db_id and config.notion_token:
                notion_ctx = NotionSyncClient(config.notion_token)
            else:
                raise ValueError(
                    "Missing NOTION_TOKEN or NOTION_HOLDINGS_DB_ID for Mutual Fund sync."
                )

        if notion_ctx is not None:
            with notion_ctx as notion:
                holdings_pages = notion.fetch_holdings(config.notion_holdings_db_id)
                holdings_by_ticker = {
                    normalize_ticker_key(h.ticker): h for h in holdings_pages if h.ticker
                }

                for stmt, email_meta in parsed_statements:
                    if stmt.mutual_funds:
                        usd_thb = _resolve_usd_thb(stmt, fx_fetcher=fx_fetcher)
                        result.usd_thb = usd_thb
                        _sync_statement_mutual_funds(
                            stmt.mutual_funds,
                            notion=notion,
                            holdings_by_ticker=holdings_by_ticker,
                            ignored_tickers=config.ignored_tickers,
                            usd_thb=usd_thb,
                            sync_iso=sync_iso,
                            dry_run=dry_run,
                            result=result,
                        )

                    if stmt.offshore_holdings:
                        checked, discrepancies = reconcile_offshore_shares(
                            stmt.offshore_holdings,
                            sqlite_holdings,
                            ignored_tickers=config.ignored_tickers,
                        )
                        result.offshore_checked += checked
                        result.discrepancies.extend(discrepancies)

                    if email_meta is not None:
                        ledger.mark_email_processed(email_meta[0], subject=email_meta[1])
        else:
            for stmt, email_meta in parsed_statements:
                if stmt.offshore_holdings:
                    checked, discrepancies = reconcile_offshore_shares(
                        stmt.offshore_holdings,
                        sqlite_holdings,
                        ignored_tickers=config.ignored_tickers,
                    )
                    result.offshore_checked += checked
                    result.discrepancies.extend(discrepancies)

                if email_meta is not None:
                    ledger.mark_email_processed(email_meta[0], subject=email_meta[1])

    return result


def format_monthly_summary(result: MonthlySyncResult) -> str:
    mode = "DRY-RUN (no Notion/DB writes)" if result.dry_run else "LIVE"
    fx_str = f"{result.usd_thb:.4f}" if result.usd_thb else "N/A"
    lines = [
        f"=== Dime! Monthly Statement Sync & Reconciler [{mode}] ===",
        f"Synced at: {result.synced_at_ict} | USD/THB: {fx_str}",
        (
            f"Emails matched: {result.emails_matched} | Skipped: {result.emails_skipped} | "
            f"Processed: {result.emails_processed} | PDFs parsed: {result.pdfs_parsed}"
        ),
        (
            f"Mutual Funds: updated={result.funds_updated} | unchanged={result.funds_unchanged} | "
            f"ignored={result.funds_ignored} | unmatched={result.funds_unmatched}"
        ),
        (
            f"Offshore Reconciliation: checked={result.offshore_checked} | "
            f"discrepancies={len(result.discrepancies)}"
        ),
    ]

    if result.mutual_funds:
        lines.append("")
        lines.append("Mutual Funds:")
        for item in result.mutual_funds:
            lines.append(
                f"  [{item.action:<13}] {item.fund_name:<24} | {item.units:>12.4f} u "
                f"| Val ฿{item.value_thb:>11,.2f} (${item.value_usd:>9,.2f}) "
                f"| Return {item.pl_pct * 100:+6.2f}%"
            )

    if result.discrepancies:
        lines.append("")
        lines.append("Share Discrepancies (> 1e-4):")
        for d in result.discrepancies:
            lines.append(
                f"  [WARNING] {d.ticker:<8} | Statement: {d.statement_shares:>12.7f} "
                f"| SQLite: {d.sqlite_shares:>12.7f} | Diff: {d.diff_shares:+.7f}"
            )

    if result.errors:
        lines.append("")
        lines.append("Errors:")
        for err in result.errors:
            lines.append(f"  - {err}")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Parse Dime! Monthly Statement PDFs to sync Mutual Funds to Notion "
            "and reconcile Offshore US share counts against SQLite."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate Mutual Fund updates and reconciliation without writing to Notion or SQLite.",
    )
    parser.add_argument(
        "--pdf",
        type=Path,
        default=None,
        help="Optional local Monthly Statement PDF path (skips Gmail IMAP fetch).",
    )
    parser.add_argument(
        "--all",
        dest="scan_all",
        action="store_true",
        help="Scan all unprocessed Monthly Statement emails instead of only the most recent one.",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Only search Gmail Monthly Statements on or after this ISO date (YYYY-MM-DD).",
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
    result = run_sync_monthly(
        config,
        dry_run=args.dry_run,
        pdf_path=args.pdf,
        since=args.since,
        scan_all=args.scan_all,
        db_path=args.db,
        mailbox=args.mailbox,
    )
    print(format_monthly_summary(result))
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
