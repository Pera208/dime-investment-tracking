"""Sync upcoming Earnings, Ex-Dividend, and Macro catalysts into Notion Dime Catalysts.

Queries ``yf.Ticker(yahoo_sym).calendar`` (plus optional confirmed BMO/AMC timestamps) with a
polite 0.5s delay between Active US holdings (``Individual Stock``, ``Equity ETF``,
``Bond / Cash ETF``), combines them with live-fetched Fed FOMC & BLS US CPI dates (falling back
per-source to ``src/macro_calendar.json``) formatted with timezone-aware ET timestamps, and
idempotently upserts rows (including auto-icons & icon backfills) into Notion ``Dime Catalysts``
keyed by ``Event Key``.
"""

from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from src.config import Config, load_config
from src.macro_fetcher import (
    DEFAULT_MACRO_CALENDAR_PATH,
    fetch_macro_events,
    format_macro_event_datetime,
)
from src.market_data import TickerCalendar, fetch_ticker_calendar
from src.notion_sync import (
    US_SYNCABLE_ASSET_TYPES,
    NotionHoldingPage,
    NotionSyncClient,
    build_catalyst_properties,
    build_emoji_icon,
    diff_notion_properties,
    normalize_notion_icon,
)
from src.ops import default_lock_path, sync_lock, trim_log_file
from src.sync_prices import ICT_TZ

logger = logging.getLogger(__name__)

DEFAULT_DAYS_AHEAD = 60
POLITE_YFINANCE_DELAY_SECONDS = 0.5

EARNINGS_FALLBACK_ICON = build_emoji_icon("📈")
EXDIV_FALLBACK_ICON = build_emoji_icon("💵")
FOMC_MACRO_ICON = build_emoji_icon("🏛️")
CPI_MACRO_ICON = build_emoji_icon("📊")


@dataclass(frozen=True)
class CatalystItem:
    """A single normalized upcoming catalyst event ready for Notion upsert."""

    event: str
    event_date: str  # ISO YYYY-MM-DD (Earnings/Ex-Div) or YYYY-MM-DDTHH:MM:SS-05:00/-04:00 (Macro)
    event_type: str  # "Earnings" | "Ex-Dividend" | "Macro"
    details: str
    event_key: str
    ticker: str | None = None
    holding_page_id: str | None = None
    icon: dict[str, Any] | None = None


@dataclass(frozen=True)
class CatalystSyncAction:
    """Per-item outcome recorded during a catalysts sync."""

    item: CatalystItem
    action: str  # "CREATED" | "UPDATED" | "UNCHANGED" | "WOULD_CREATE" | "WOULD_UPDATE"


@dataclass
class CatalystSyncResult:
    """Summary of an upcoming catalysts sync run."""

    dry_run: bool
    start_date: str
    end_date: str
    days_ahead: int
    tickers_checked: int = 0
    tickers_failed: int = 0
    earnings_found: int = 0
    exdiv_found: int = 0
    macro_found: int = 0
    created_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    actions: list[CatalystSyncAction] = field(default_factory=list)


def is_eligible_for_catalyst_sync(page: NotionHoldingPage) -> bool:
    """Return True iff the Notion holding is an Active US Stock or ETF."""
    return (
        bool(page.ticker)
        and page.status == "Active"
        and page.asset_type in US_SYNCABLE_ASSET_TYPES
    )


def _resolve_holding_catalyst_icon(
    holding: NotionHoldingPage,
    *,
    fallback_icon: dict[str, Any],
) -> dict[str, Any]:
    normalized = normalize_notion_icon(holding.icon)
    return normalized if normalized is not None else dict(fallback_icon)


def _resolve_macro_icon(event_key: str) -> dict[str, Any] | None:
    upper_key = event_key.strip().upper()
    if upper_key.startswith("MACRO:FOMC:"):
        return dict(FOMC_MACRO_ICON)
    if upper_key.startswith("MACRO:CPI:"):
        return dict(CPI_MACRO_ICON)
    return None


def _format_revenue(revenue: float) -> str:
    abs_val = abs(revenue)
    if abs_val >= 1e12:
        return f"${revenue / 1e12:.2f}T"
    if abs_val >= 1e9:
        return f"${revenue / 1e9:.2f}B"
    if abs_val >= 1e6:
        return f"${revenue / 1e6:.2f}M"
    return f"${revenue:,.0f}"


def _build_earnings_details(cal: TickerCalendar) -> str:
    parts: list[str] = []
    if len(cal.earnings_dates) >= 2 and cal.earnings_dates[-1] != cal.earnings_dates[0]:
        parts.append(
            f"Window: {cal.earnings_dates[0].isoformat()} to {cal.earnings_dates[-1].isoformat()}"
        )
    if cal.eps_estimate is not None:
        parts.append(f"EPS Est: ${cal.eps_estimate:.2f}")
    if cal.revenue_estimate is not None:
        parts.append(f"Rev Est: {_format_revenue(cal.revenue_estimate)}")
    base = " · ".join(parts) if parts else "Upcoming quarterly earnings release"
    if cal.earnings_timing in {"BMO", "AMC"}:
        return f"{cal.earnings_timing} · {base}"
    return base


def _build_exdiv_details(cal: TickerCalendar) -> str:
    if cal.dividend_date is not None:
        return f"Pay date: {cal.dividend_date.isoformat()}"
    return "Upcoming ex-dividend date"


def extract_holding_catalysts(
    holding: NotionHoldingPage,
    cal: TickerCalendar | None,
    *,
    start_date: date,
    end_date: date,
) -> list[CatalystItem]:
    """Extract in-window Earnings (Individual Stock only) and Ex-Dividend (all US holdings) items."""
    if cal is None:
        return []

    items: list[CatalystItem] = []

    if holding.asset_type == "Individual Stock" and cal.earnings_dates:
        earnings_date = cal.earnings_dates[0]
        if start_date <= earnings_date <= end_date:
            iso_dt = earnings_date.isoformat()
            items.append(
                CatalystItem(
                    event=f"{holding.ticker} Earnings",
                    event_date=iso_dt,
                    event_type="Earnings",
                    details=_build_earnings_details(cal),
                    event_key=f"EARNINGS:{holding.ticker}:{iso_dt}",
                    ticker=holding.ticker,
                    holding_page_id=holding.page_id,
                    icon=_resolve_holding_catalyst_icon(
                        holding, fallback_icon=EARNINGS_FALLBACK_ICON
                    ),
                )
            )

    if cal.ex_dividend_date is not None and start_date <= cal.ex_dividend_date <= end_date:
        iso_dt = cal.ex_dividend_date.isoformat()
        items.append(
            CatalystItem(
                event=f"{holding.ticker} Ex-Dividend",
                event_date=iso_dt,
                event_type="Ex-Dividend",
                details=_build_exdiv_details(cal),
                event_key=f"EXDIV:{holding.ticker}:{iso_dt}",
                ticker=holding.ticker,
                holding_page_id=holding.page_id,
                icon=_resolve_holding_catalyst_icon(
                    holding, fallback_icon=EXDIV_FALLBACK_ICON
                ),
            )
        )

    return items


def load_macro_catalysts(
    *,
    start_date: date,
    end_date: date,
    macro_calendar_path: str | Path | None = None,
    use_live: bool = False,
    fred_api_key: str = "",
    http_client: httpx.Client | None = None,
) -> list[CatalystItem]:
    """Load upcoming Macro events (FOMC, US CPI) within ``[start_date, end_date]`` with ET timestamps.

    When ``use_live`` is ``True``, fetches official Federal Reserve & FRED/BLS schedules first and
    falls back per-source to ``src/macro_calendar.json``. Defaults to static JSON when called
    directly so offline callers and unit tests stay deterministic.
    """
    raw_events = fetch_macro_events(
        macro_calendar_path=macro_calendar_path,
        use_live=use_live,
        fred_api_key=fred_api_key,
        client=http_client,
    )
    items: list[CatalystItem] = []
    for ev in raw_events:
        if start_date <= ev.event_date <= end_date:
            items.append(
                CatalystItem(
                    event=ev.event,
                    event_date=format_macro_event_datetime(ev.event_date, ev.event_key),
                    event_type="Macro",
                    details=ev.details,
                    event_key=ev.event_key,
                    ticker=None,
                    holding_page_id=None,
                    icon=_resolve_macro_icon(ev.event_key),
                )
            )
    return items


def _resolve_today(raw_today: str | date | None) -> date:
    if raw_today is None:
        return datetime.now(ICT_TZ).date()
    if isinstance(raw_today, date):
        return raw_today
    return date.fromisoformat(raw_today)


def run_sync_catalysts(
    config: Config,
    *,
    dry_run: bool = False,
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    today: str | date | None = None,
    macro_calendar_path: str | Path | None = None,
    use_live_macro: bool = True,
    macro_http_client: httpx.Client | None = None,
    notion_client: NotionSyncClient | None = None,
    calendar_fetcher: Callable[[str], TickerCalendar | None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    polite_delay_seconds: float = POLITE_YFINANCE_DELAY_SECONDS,
    _acquire_lock: bool = True,
) -> CatalystSyncResult:
    """Fetch upcoming Earnings, Ex-Dividend, and Macro events and upsert into Notion Dime Catalysts."""
    if days_ahead < 0:
        raise ValueError(f"days_ahead must be non-negative, got {days_ahead}")
    if not config.notion_holdings_db_id or not config.notion_catalysts_db_id:
        raise ValueError(
            "Missing NOTION_HOLDINGS_DB_ID or NOTION_CATALYSTS_DB_ID in environment / .env."
        )

    start_date = _resolve_today(today)
    end_date = start_date + timedelta(days=days_ahead)
    result = CatalystSyncResult(
        dry_run=dry_run,
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
        days_ahead=days_ahead,
    )

    lock_ctx = (
        sync_lock(default_lock_path(config.db_path))
        if (_acquire_lock and not dry_run)
        else nullcontext()
    )
    fetch_cal = calendar_fetcher or fetch_ticker_calendar

    with lock_ctx:
        notion_ctx = (
            nullcontext(notion_client)
            if notion_client is not None
            else NotionSyncClient(config.notion_token)
        )

        with notion_ctx as notion:
            all_holdings = notion.fetch_holdings(config.notion_holdings_db_id)
            eligible_holdings = sorted(
                (p for p in all_holdings if is_eligible_for_catalyst_sync(p)),
                key=lambda p: p.ticker,
            )

            collected_by_key: dict[str, CatalystItem] = {}

            for idx, holding in enumerate(eligible_holdings):
                if idx > 0 and polite_delay_seconds > 0:
                    sleep_fn(polite_delay_seconds)

                result.tickers_checked += 1
                try:
                    cal = fetch_cal(holding.ticker)
                except Exception as exc:
                    result.tickers_failed += 1
                    logger.warning(
                        "Failed fetching calendar for %s; continuing without aborting: %s",
                        holding.ticker,
                        exc,
                    )
                    continue

                extracted = extract_holding_catalysts(
                    holding,
                    cal,
                    start_date=start_date,
                    end_date=end_date,
                )
                for item in extracted:
                    if item.event_key not in collected_by_key:
                        collected_by_key[item.event_key] = item
                        if item.event_type == "Earnings":
                            result.earnings_found += 1
                        elif item.event_type == "Ex-Dividend":
                            result.exdiv_found += 1

            macro_items = load_macro_catalysts(
                start_date=start_date,
                end_date=end_date,
                macro_calendar_path=macro_calendar_path,
                use_live=use_live_macro,
                fred_api_key=config.fred_api_key,
                http_client=macro_http_client,
            )
            for item in macro_items:
                if item.event_key not in collected_by_key:
                    collected_by_key[item.event_key] = item
                    result.macro_found += 1

            ordered_items = sorted(
                collected_by_key.values(),
                key=lambda i: (i.event_date[:10], i.event_key),
            )

            existing_by_key = notion.fetch_catalyst_pages(config.notion_catalysts_db_id)

            for item in ordered_items:
                desired_props = build_catalyst_properties(
                    event=item.event,
                    event_date=item.event_date,
                    event_type=item.event_type,
                    details=item.details,
                    event_key=item.event_key,
                    holding_page_id=item.holding_page_id,
                )
                desired_icon = normalize_notion_icon(item.icon)
                existing_page = existing_by_key.get(item.event_key)

                if existing_page is None:
                    if dry_run:
                        result.created_count += 1
                        result.actions.append(CatalystSyncAction(item=item, action="WOULD_CREATE"))
                    else:
                        notion.create_page(
                            config.notion_catalysts_db_id,
                            desired_props,
                            icon=desired_icon,
                        )
                        result.created_count += 1
                        result.actions.append(CatalystSyncAction(item=item, action="CREATED"))
                else:
                    patch_props = diff_notion_properties(
                        existing_page.get("properties") or {},
                        desired_props,
                    )
                    existing_icon = normalize_notion_icon(existing_page.get("icon"))
                    icon_changed = desired_icon is not None and existing_icon != desired_icon

                    if not patch_props and not icon_changed:
                        result.unchanged_count += 1
                        result.actions.append(CatalystSyncAction(item=item, action="UNCHANGED"))
                    elif dry_run:
                        result.updated_count += 1
                        result.actions.append(CatalystSyncAction(item=item, action="WOULD_UPDATE"))
                    else:
                        notion.update_page(
                            str(existing_page["id"]),
                            patch_props,
                            icon=(desired_icon if icon_changed else None),
                        )
                        result.updated_count += 1
                        result.actions.append(CatalystSyncAction(item=item, action="UPDATED"))

        if not dry_run and str(config.db_path) != ":memory:":
            trim_log_file(config.db_path.parent / "cron.log")

    return result


def format_catalysts_summary(result: CatalystSyncResult) -> str:
    mode = "DRY-RUN (no Notion writes)" if result.dry_run else "LIVE"
    lines = [
        f"=== Dime! Upcoming Catalysts Sync [{mode}] ===",
        f"Window: {result.start_date} -> {result.end_date} ({result.days_ahead} days)",
        (
            f"US Tickers Checked: {result.tickers_checked} (failed={result.tickers_failed}) | "
            f"Found: {result.earnings_found} earnings, {result.exdiv_found} ex-div, {result.macro_found} macro"
        ),
        (
            f"Notion Upserts: created={result.created_count}, "
            f"updated={result.updated_count}, unchanged={result.unchanged_count}"
        ),
    ]
    for act in result.actions:
        lines.append(
            f"  [{act.action:<12}] {act.item.event_date} | {act.item.event_type:<11} | "
            f"{act.item.event} ({act.item.event_key})"
        )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync upcoming Earnings, Ex-Dividend, and Macro catalysts to Notion Dime Catalysts."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview catalyst upserts without writing to Notion.",
    )
    parser.add_argument(
        "--days-ahead",
        type=int,
        default=DEFAULT_DAYS_AHEAD,
        help=f"Number of days ahead to include (default: {DEFAULT_DAYS_AHEAD}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    args = build_arg_parser().parse_args(argv)
    config = load_config()
    result = run_sync_catalysts(
        config,
        dry_run=args.dry_run,
        days_ahead=args.days_ahead,
    )
    print(format_catalysts_summary(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
