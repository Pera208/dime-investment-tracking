"""Sync live US stock/ETF, Gold & Cash FX valuations, FX P/L, KPI cards, and summary.json.

Strict Asset Type Guard (AGENTS.md Section 6):
- Fetches Yahoo Finance quotes ONLY for rows where ``Status == "Active"`` AND
  ``Asset Type`` is in ``{"Individual Stock", "Equity ETF", "Bond / Cash ETF", "Gold"}``
  (mapping ``Gold`` rows such as ``MTS-GOLD`` to ``GC=F`` in the single ``yf.download`` batch).
- For active ``Asset Type == "Cash"`` rows (e.g., ``USD-CASH``), keeps
  ``Value ($) = Current Shares``, ``Current Price USD = 1.0``, ``P/L % = 0``, and live-updates
  ``Value (฿) = Value ($) * usd_thb`` as FX moves (without querying Yahoo Finance for them).
- Never patches ``Mutual Fund``, ``DR``, ``Crypto``, or ``Closed`` rows
  (though active non-priced rows are included in KPI totals).
- Never writes the read-only formula property ``P/L ($)``.
"""

from __future__ import annotations

import argparse
import inspect
import logging
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Sequence
from zoneinfo import ZoneInfo

from src.config import (
    DEFAULT_PRICE_POST_CLOSE_MINUTES, DEFAULT_YAHOO_GOLD_TICKER,
    DEFAULT_YAHOO_USD_THB_TICKER, Config, load_config,
)
from src.ledger import HoldingRecord, Ledger
from src.market_data import NY_TZ, MarketSnapshot, StockSplitEvent, fetch_market_data, nyse_session
from src.notion_sync import (
    CASH_ASSET_TYPES,
    LIVE_PRICED_ASSET_TYPES,
    NotionHoldingPage,
    NotionSyncClient,
    build_cash_price_properties,
    build_holding_price_properties,
    build_kpi_card_properties,
    diff_notion_properties,
)
from src.ops import (
    default_lock_path,
    sync_lock,
    trim_log_file,
    write_summary_json,
)
from src.sync_splits import SplitSyncResult, run_sync_splits

logger = logging.getLogger(__name__)

ICT_TZ = ZoneInfo("Asia/Bangkok")
KPI_WARNING_SUFFIX = " · ⚠️ Check cron.log"


def is_ny_market_hours(
    now_dt: datetime, *, post_close_minutes: int = DEFAULT_PRICE_POST_CLOSE_MINUTES
) -> bool:
    """Allow pricing during a NYSE session and its post-close refresh window."""
    session = nyse_session(now_dt.astimezone(NY_TZ).date())
    if session is None:
        return False
    opens_at, closes_at = session
    return opens_at <= now_dt <= closes_at + timedelta(minutes=post_close_minutes)


@dataclass(frozen=True)
class PricedPosition:
    """Computed zero-drift valuation and Stock/FX P/L breakdown for one holding."""

    ticker: str
    asset_type: str
    shares: float
    live_price_usd: float
    prev_close_usd: float | None
    daily_pct: float
    cost_usd: float
    cost_thb: float | None
    avg_buy_fx: float | None
    value_usd: float
    value_thb: float
    pl_usd: float
    pl_pct: float
    today_change_usd: float
    stock_pl_thb: float
    fx_pl_thb: float | None
    total_pl_thb: float | None
    action: str  # "UPDATED" | "WOULD_UPDATE" | "UNCHANGED"


@dataclass
class PriceSyncResult:
    """Summary of a live price & KPI card sync run."""

    dry_run: bool
    usd_thb: float
    synced_at_ict: str
    skipped_market_hours: bool = False
    skip_reason: str = ""
    used_fallback_fx: bool = False
    positions: list[PricedPosition] = field(default_factory=list)
    updated_count: int = 0
    unchanged_count: int = 0
    active_holdings_count: int = 0
    non_us_active_count: int = 0
    skipped_ineligible_tickers: list[str] = field(default_factory=list)
    missing_quote_tickers: list[str] = field(default_factory=list)
    kpi_updated_count: int = 0
    kpi_unchanged_count: int = 0
    total_value_usd: float = 0.0
    total_value_thb: float = 0.0
    total_cost_usd: float = 0.0
    total_pl_usd: float = 0.0
    total_pl_pct: float = 0.0
    today_change_usd: float = 0.0
    today_change_pct: float = 0.0
    split_sync: SplitSyncResult | None = None
    summary_json_path: str | None = None
    errors: list[str] = field(default_factory=list)


def is_eligible_for_price_sync(page: NotionHoldingPage) -> bool:
    """Return True iff the Notion holding passes the live-priced Asset Type & Status guard."""
    return (
        bool(page.ticker)
        and page.status == "Active"
        and page.asset_type in LIVE_PRICED_ASSET_TYPES
    )


def is_active_cash_holding(page: NotionHoldingPage) -> bool:
    """Return True iff the Notion holding is an active Cash row (e.g., USD-CASH)."""
    return (
        bool(page.ticker)
        and page.status == "Active"
        and page.asset_type in CASH_ASSET_TYPES
    )


def build_symbol_overrides(
    pages: Iterable[NotionHoldingPage], *, gold_ticker: str = DEFAULT_YAHOO_GOLD_TICKER,
) -> dict[str, str]:
    """Map Notion tickers requiring non-standard Yahoo symbols (e.g., Gold -> GC=F)."""
    return {
        page.ticker: gold_ticker
        for page in pages
        if page.ticker and page.asset_type == "Gold"
    }


def fetch_snapshot_for_pages(
    fetch_fn: Callable[..., MarketSnapshot],
    pages: Sequence[NotionHoldingPage],
    *,
    extra_tickers: Iterable[str] = (),
    fallback_usd_thb: float | None = None,
    gold_ticker: str = DEFAULT_YAHOO_GOLD_TICKER,
    fx_ticker: str = DEFAULT_YAHOO_USD_THB_TICKER,
) -> MarketSnapshot:
    """Invoke ``fetch_fn`` with tickers, ``symbol_overrides``, and ``fallback_usd_thb`` when supported."""
    tickers: list[str] = []
    seen: set[str] = set()
    for raw in [*(p.ticker for p in pages), *extra_tickers]:
        clean = raw.strip().upper()
        if clean and clean not in seen:
            seen.add(clean)
            tickers.append(clean)
    overrides = build_symbol_overrides(pages, gold_ticker=gold_ticker)
    try:
        sig = inspect.signature(fetch_fn)
    except (TypeError, ValueError):
        sig = None

    has_var_kw = sig is not None and any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )
    kwargs: dict[str, object] = {}
    if overrides and (sig is None or "symbol_overrides" in sig.parameters or has_var_kw):
        kwargs["symbol_overrides"] = overrides
    if fallback_usd_thb is not None and (
        sig is None or "fallback_usd_thb" in sig.parameters or has_var_kw
    ):
        kwargs["fallback_usd_thb"] = fallback_usd_thb
    if fx_ticker != DEFAULT_YAHOO_USD_THB_TICKER and (
        sig is None or "fx_ticker" in sig.parameters or has_var_kw
    ):
        kwargs["fx_ticker"] = fx_ticker

    return fetch_fn(tickers, **kwargs)


def _format_signed_usd(amount: float) -> str:
    rounded = round(amount, 2)
    sign = "+" if rounded >= 0 else "-"
    return f"{sign}${abs(rounded):,.2f}"


def _format_signed_thb(amount: float) -> str:
    rounded = round(amount)
    sign = "+" if rounded >= 0 else "-"
    return f"{sign}฿{abs(rounded):,.0f}"


def _format_signed_pct(decimal_pct: float) -> str:
    rounded = round(decimal_pct * 100, 2)
    sign = "+" if rounded >= 0 else "-"
    return f"{sign}{abs(rounded):.2f}%"


def build_kpi_card_specs(
    *,
    total_value_usd: float,
    total_value_thb: float,
    total_cost_usd: float,
    total_pl_usd: float,
    total_pl_pct: float,
    usd_thb: float,
    active_count: int,
    today_change_usd: float,
    today_change_pct: float,
    now_ict: datetime,
    has_warning: bool = False,
) -> dict[int, tuple[str, str, str]]:
    """Return the 4 KPI Card (Metric, Value, Detail) definitions keyed by Order (1..4)."""
    total_pl_thb = total_pl_usd * usd_thb
    sync_detail = (
        f"Today {_format_signed_usd(today_change_usd)} ({_format_signed_pct(today_change_pct)})"
    )
    if has_warning:
        sync_detail += KPI_WARNING_SUFFIX

    return {
        1: (
            "Total Value (USD)",
            f"${total_value_usd:,.2f}",
            f"Cost ${total_cost_usd:,.2f}",
        ),
        2: (
            "Total Value (THB)",
            f"฿{total_value_thb:,.0f}",
            f"FX {usd_thb:.2f} THB/USD",
        ),
        3: (
            "Unrealized P/L",
            f"{_format_signed_usd(total_pl_usd)} ({_format_signed_pct(total_pl_pct)})",
            f"{_format_signed_thb(total_pl_thb)} · {active_count} active holdings",
        ),
        4: (
            "Sync Status",
            f"Live · {now_ict.strftime('%H:%M')} ICT",
            sync_detail,
        ),
    }


def _load_local_holdings_and_fx(
    db_path: Path,
    *,
    include_fees_in_cost: bool,
) -> tuple[dict[str, HoldingRecord], float | None]:
    """Read local SQLite holdings and cached USD/THB read-only (if DB exists)."""
    if str(db_path) == ":memory:" or not db_path.exists():
        return {}, None
    with Ledger.open_dry_run_copy(db_path, include_fees_in_cost=include_fees_in_cost) as ledger:
        holdings = {h.ticker: h for h in ledger.get_all_holdings()}
        cached_fx = ledger.get_cached_usd_thb()
    return holdings, cached_fx


def _persist_fx_and_sync_state(
    db_path: Path,
    *,
    include_fees_in_cost: bool,
    usd_thb: float,
    used_fallback_fx: bool,
    sync_iso: str,
) -> None:
    if str(db_path) == ":memory:":
        return
    with Ledger(db_path, include_fees_in_cost=include_fees_in_cost) as ledger:
        if not used_fallback_fx and usd_thb > 0:
            ledger.set_cached_usd_thb(usd_thb)
        ledger.set_state("last_price_sync_at", sync_iso)


def run_sync_prices(
    config: Config,
    *,
    dry_run: bool = False,
    force: bool = False,
    sync_splits: bool = False,
    db_path: str | Path | None = None,
    notion_client: NotionSyncClient | None = None,
    market_fetcher: Callable[..., MarketSnapshot] | None = None,
    splits_fetcher: Callable[..., list[StockSplitEvent]] | None = None,
    now_ict: datetime | None = None,
    _acquire_lock: bool = True,
) -> PriceSyncResult:
    """Fetch live US stock/ETF & Gold prices + USD/THB and update eligible Notion holdings + KPI cards.

    Skips cleanly outside the NYSE session and the configured post-close window
    unless ``force=True``. Updates US equity/ETF, Gold (``GC=F``), and active ``Cash`` rows
    (keeping Cash ``Value ($) = Current Shares`` and updating ``Value (฿) = Value ($) * usd_thb``),
    while aggregating existing ``Value ($)``, ``Value (฿)``, and ``Cost ($)`` from all
    other active non-priced holdings (e.g., Mutual Fund, DR, Crypto) into KPI totals.
    """
    sync_time = (now_ict or datetime.now(ICT_TZ)).astimezone(ICT_TZ)
    sync_iso = sync_time.isoformat(timespec="seconds")

    if not force and not is_ny_market_hours(sync_time, post_close_minutes=config.price_post_close_minutes):
        ny_now = sync_time.astimezone(NY_TZ)
        reason = (
            f"Outside NY market hours and the post-close window ("
            f"current NY time: {ny_now.strftime('%a %Y-%m-%d %H:%M %Z')}). "
            f"Pass --force to override."
        )
        logger.info("Skipping price sync: %s", reason)
        return PriceSyncResult(
            dry_run=dry_run,
            usd_thb=0.0,
            synced_at_ict=sync_iso,
            skipped_market_hours=True,
            skip_reason=reason,
        )

    if not config.notion_holdings_db_id:
        raise ValueError("Missing NOTION_HOLDINGS_DB_ID in environment / .env.")

    target_db = Path(db_path) if db_path is not None else config.db_path
    lock_ctx = (
        sync_lock(default_lock_path(target_db))
        if (_acquire_lock and not dry_run)
        else nullcontext()
    )

    with lock_ctx:
        notion_ctx = (
            nullcontext(notion_client)
            if notion_client is not None
            else NotionSyncClient(config.notion_token)
        )
        fetch_fn = market_fetcher or fetch_market_data

        with notion_ctx as notion:
            split_sync_res: SplitSyncResult | None = None
            if sync_splits:
                split_sync_res = run_sync_splits(
                    config,
                    dry_run=dry_run,
                    db_path=target_db,
                    sync_notion=True,
                    notion_client=notion,
                    splits_fetcher=splits_fetcher,
                    auto_refresh_prices=False,
                    _acquire_lock=False,
                )

            local_holdings, cached_usd_thb = _load_local_holdings_and_fx(
                target_db,
                include_fees_in_cost=config.include_fees_in_cost,
            )
            all_pages = notion.fetch_holdings(config.notion_holdings_db_id)

            eligible_pages: list[NotionHoldingPage] = []
            cash_active_pages: list[NotionHoldingPage] = []
            non_us_active_pages: list[NotionHoldingPage] = []
            skipped_ineligible: list[str] = []
            for page in all_pages:
                if is_eligible_for_price_sync(page):
                    eligible_pages.append(page)
                elif is_active_cash_holding(page):
                    cash_active_pages.append(page)
                else:
                    skipped_ineligible.append(page.ticker or page.page_id)
                    if page.status == "Active":
                        non_us_active_pages.append(page)

            snapshot = fetch_snapshot_for_pages(
                fetch_fn,
                eligible_pages,
                fallback_usd_thb=cached_usd_thb,
                gold_ticker=config.yahoo_gold_ticker,
                fx_ticker=config.yahoo_usd_thb_ticker,
            )
            result = PriceSyncResult(
                dry_run=dry_run,
                usd_thb=snapshot.usd_thb,
                synced_at_ict=sync_iso,
                used_fallback_fx=snapshot.used_fallback_fx,
                skipped_ineligible_tickers=skipped_ineligible,
                missing_quote_tickers=list(snapshot.missing_tickers),
                split_sync=split_sync_res,
            )

            prev_portfolio_value_usd = 0.0
            summary_holdings: list[dict[str, object]] = []

            for page in eligible_pages:
                quote = snapshot.quotes.get(page.ticker)
                if quote is None:
                    logger.warning(
                        "No Yahoo Finance quote returned for %s; using existing values in totals.",
                        page.ticker,
                    )
                    result.total_value_usd += page.value_usd
                    result.total_value_thb += page.value_thb
                    result.total_cost_usd += page.cost_usd
                    prev_portfolio_value_usd += page.value_usd
                    result.active_holdings_count += 1
                    summary_holdings.append(
                        {
                            "ticker": page.ticker,
                            "asset_type": page.asset_type,
                            "shares": round(page.current_shares, 7),
                            "price_usd": round(page.current_price_usd, 4),
                            "value_usd": round(page.value_usd, 2),
                            "value_thb": round(page.value_thb, 2),
                            "cost_usd": round(page.cost_usd, 2),
                        }
                    )
                    continue

                local_h = local_holdings.get(page.ticker)
                shares = page.current_shares
                cost_usd = page.cost_usd

                # Zero-drift anchor: always recompute from scratch
                value_usd = shares * quote.price_usd
                value_thb = value_usd * snapshot.usd_thb
                pl_usd = value_usd - cost_usd
                pl_pct = (pl_usd / cost_usd) if cost_usd > 0 else 0.0
                daily_pct = quote.daily_change_pct

                if quote.prev_close_usd is not None and quote.prev_close_usd > 0:
                    today_change_usd = shares * (quote.price_usd - quote.prev_close_usd)
                    prev_portfolio_value_usd += shares * quote.prev_close_usd
                else:
                    today_change_usd = 0.0
                    prev_portfolio_value_usd += value_usd

                stock_pl_thb = (value_usd - cost_usd) * snapshot.usd_thb
                if local_h is not None and local_h.avg_buy_fx > 0:
                    fx_pl_thb = cost_usd * (snapshot.usd_thb - local_h.avg_buy_fx)
                    total_pl_thb = stock_pl_thb + fx_pl_thb
                    cost_thb = local_h.cost_thb
                    avg_buy_fx = local_h.avg_buy_fx
                else:
                    fx_pl_thb = None
                    total_pl_thb = None
                    cost_thb = None
                    avg_buy_fx = None

                desired_props = build_holding_price_properties(
                    current_price_usd=quote.price_usd,
                    value_usd=value_usd,
                    value_thb=value_thb,
                    pl_pct=pl_pct,
                    daily_pct=daily_pct,
                    last_synced_iso=sync_iso,
                )
                patch_props = diff_notion_properties(
                    page.properties,
                    desired_props,
                    volatile_keys=frozenset({"Last Synced"}),
                )

                if patch_props:
                    if dry_run:
                        result.updated_count += 1
                        action = "WOULD_UPDATE"
                    else:
                        try:
                            notion.update_page(page.page_id, patch_props)
                            result.updated_count += 1
                            action = "UPDATED"
                        except Exception as exc:
                            err = f"Failed to patch Notion page for {page.ticker}: {exc}"
                            logger.error(err)
                            result.errors.append(err)
                            action = "ERROR"
                else:
                    result.unchanged_count += 1
                    action = "UNCHANGED"

                result.total_value_usd += value_usd
                result.total_value_thb += value_thb
                result.total_cost_usd += cost_usd
                result.today_change_usd += today_change_usd
                result.active_holdings_count += 1

                result.positions.append(
                    PricedPosition(
                        ticker=page.ticker,
                        asset_type=page.asset_type or "",
                        shares=shares,
                        live_price_usd=quote.price_usd,
                        prev_close_usd=quote.prev_close_usd,
                        daily_pct=daily_pct,
                        cost_usd=cost_usd,
                        cost_thb=cost_thb,
                        avg_buy_fx=avg_buy_fx,
                        value_usd=value_usd,
                        value_thb=value_thb,
                        pl_usd=pl_usd,
                        pl_pct=pl_pct,
                        today_change_usd=today_change_usd,
                        stock_pl_thb=stock_pl_thb,
                        fx_pl_thb=fx_pl_thb,
                        total_pl_thb=total_pl_thb,
                        action=action,
                    )
                )
                summary_holdings.append(
                    {
                        "ticker": page.ticker,
                        "asset_type": page.asset_type,
                        "shares": round(shares, 7),
                        "price_usd": round(quote.price_usd, 4),
                        "value_usd": round(value_usd, 2),
                        "value_thb": round(value_thb, 2),
                        "cost_usd": round(cost_usd, 2),
                        "pl_pct": round(pl_pct, 6),
                        "daily_pct": round(daily_pct, 6),
                    }
                )

            # Active Cash rows (e.g., USD-CASH): keep Value ($) = Current Shares, P/L % = 0,
            # and live-update Value (฿) = Value ($) * usd_thb as FX moves.
            for cash_page in cash_active_pages:
                cash_usd = cash_page.current_shares
                value_usd = cash_usd
                value_thb = value_usd * snapshot.usd_thb
                cost_usd = cash_page.cost_usd if cash_page.cost_usd > 0 else cash_usd

                desired_cash_props = build_cash_price_properties(
                    cash_usd=cash_usd,
                    value_thb=value_thb,
                    last_synced_iso=sync_iso,
                )
                patch_cash_props = diff_notion_properties(
                    cash_page.properties,
                    desired_cash_props,
                    volatile_keys=frozenset({"Last Synced"}),
                )

                if patch_cash_props:
                    if dry_run:
                        result.updated_count += 1
                        action = "WOULD_UPDATE"
                    else:
                        try:
                            notion.update_page(cash_page.page_id, patch_cash_props)
                            result.updated_count += 1
                            action = "UPDATED"
                        except Exception as exc:
                            err = f"Failed to patch Notion Cash page for {cash_page.ticker}: {exc}"
                            logger.error(err)
                            result.errors.append(err)
                            action = "ERROR"
                else:
                    result.unchanged_count += 1
                    action = "UNCHANGED"

                result.total_value_usd += value_usd
                result.total_value_thb += value_thb
                result.total_cost_usd += cost_usd
                prev_portfolio_value_usd += value_usd
                result.active_holdings_count += 1

                result.positions.append(
                    PricedPosition(
                        ticker=cash_page.ticker,
                        asset_type=cash_page.asset_type or "Cash",
                        shares=cash_usd,
                        live_price_usd=1.0,
                        prev_close_usd=1.0,
                        daily_pct=0.0,
                        cost_usd=cost_usd,
                        cost_thb=None,
                        avg_buy_fx=None,
                        value_usd=value_usd,
                        value_thb=value_thb,
                        pl_usd=0.0,
                        pl_pct=0.0,
                        today_change_usd=0.0,
                        stock_pl_thb=0.0,
                        fx_pl_thb=None,
                        total_pl_thb=None,
                        action=action,
                    )
                )
                summary_holdings.append(
                    {
                        "ticker": cash_page.ticker,
                        "asset_type": cash_page.asset_type,
                        "shares": round(cash_usd, 7),
                        "price_usd": 1.0,
                        "value_usd": round(value_usd, 2),
                        "value_thb": round(value_thb, 2),
                        "cost_usd": round(cost_usd, 2),
                        "pl_pct": 0.0,
                        "daily_pct": 0.0,
                    }
                )

            # Include existing Value ($), Value (฿), and Cost ($) from all other Active non-US rows
            # (e.g., Mutual Fund, DR, Crypto) without ever patching those rows.
            for non_us in non_us_active_pages:
                result.total_value_usd += non_us.value_usd
                result.total_value_thb += non_us.value_thb
                result.total_cost_usd += non_us.cost_usd
                prev_portfolio_value_usd += non_us.value_usd
                result.active_holdings_count += 1
                result.non_us_active_count += 1
                summary_holdings.append(
                    {
                        "ticker": non_us.ticker,
                        "asset_type": non_us.asset_type,
                        "shares": round(non_us.current_shares, 7),
                        "price_usd": round(non_us.current_price_usd, 4),
                        "value_usd": round(non_us.value_usd, 2),
                        "value_thb": round(non_us.value_thb, 2),
                        "cost_usd": round(non_us.cost_usd, 2),
                    }
                )

            result.total_pl_usd = result.total_value_usd - result.total_cost_usd
            result.total_pl_pct = (
                (result.total_pl_usd / result.total_cost_usd) if result.total_cost_usd > 0 else 0.0
            )
            result.today_change_pct = (
                (result.today_change_usd / prev_portfolio_value_usd)
                if prev_portfolio_value_usd > 0
                else 0.0
            )

            has_warning = result.used_fallback_fx or bool(result.errors)

            # Update the 4 KPI Cards (Order 1..4) if NOTION_KPI_DB_ID is configured
            if config.notion_kpi_db_id:
                kpi_pages = notion.fetch_kpi_cards(config.notion_kpi_db_id)
                kpi_specs = build_kpi_card_specs(
                    total_value_usd=result.total_value_usd,
                    total_value_thb=result.total_value_thb,
                    total_cost_usd=result.total_cost_usd,
                    total_pl_usd=result.total_pl_usd,
                    total_pl_pct=result.total_pl_pct,
                    usd_thb=result.usd_thb,
                    active_count=result.active_holdings_count,
                    today_change_usd=result.today_change_usd,
                    today_change_pct=result.today_change_pct,
                    now_ict=sync_time,
                    has_warning=has_warning,
                )

                for order in (1, 2, 3, 4):
                    card = kpi_pages.get(order)
                    if card is None:
                        logger.warning("KPI Card row with Order=%d not found in Notion.", order)
                        continue
                    if order == 4 and result.updated_count == 0 and not force and not has_warning:
                        result.kpi_unchanged_count += 1
                        continue
                    metric, val_str, detail_str = kpi_specs[order]
                    desired_kpi = build_kpi_card_properties(
                        card.properties,
                        metric=metric,
                        value=val_str,
                        detail=detail_str,
                    )
                    kpi_patch = diff_notion_properties(card.properties, desired_kpi)
                    if kpi_patch:
                        result.kpi_updated_count += 1
                        if not dry_run:
                            notion.update_page(card.page_id, kpi_patch)
                    else:
                        result.kpi_unchanged_count += 1

        if not dry_run:
            _persist_fx_and_sync_state(
                target_db,
                include_fees_in_cost=config.include_fees_in_cost,
                usd_thb=result.usd_thb,
                used_fallback_fx=result.used_fallback_fx,
                sync_iso=sync_iso,
            )
            if str(target_db) != ":memory:":
                summary_path = target_db.parent / "summary.json"
                write_summary_json(
                    summary_path,
                    {
                        "synced_at_ict": sync_iso,
                        "usd_thb": round(result.usd_thb, 4),
                        "used_fallback_fx": result.used_fallback_fx,
                        "active_holdings_count": result.active_holdings_count,
                        "total_value_usd": round(result.total_value_usd, 2),
                        "total_value_thb": round(result.total_value_thb, 2),
                        "total_cost_usd": round(result.total_cost_usd, 2),
                        "total_pl_usd": round(result.total_pl_usd, 2),
                        "total_pl_pct": round(result.total_pl_pct, 6),
                        "today_change_usd": round(result.today_change_usd, 2),
                        "today_change_pct": round(result.today_change_pct, 6),
                        "active_holdings": summary_holdings,
                    },
                )
                result.summary_json_path = str(summary_path)
                trim_log_file(target_db.parent / "cron.log", max_bytes=config.cron_log_max_bytes)

    return result


def format_price_sync_summary(result: PriceSyncResult) -> str:
    mode = "DRY-RUN (no Notion writes)" if result.dry_run else "LIVE (patched to Notion)"
    if result.skipped_market_hours:
        return "\n".join(
            [
                f"=== Dime! Live Price Sync [{mode}] ===",
                f"SKIPPED: {result.skip_reason}",
            ]
        )

    fx_label = f"{result.usd_thb:.4f} (FALLBACK)" if result.used_fallback_fx else f"{result.usd_thb:.4f}"
    lines = [
        f"=== Dime! Live Price Sync [{mode}] ===",
        f"Synced at: {result.synced_at_ict} | USD/THB: {fx_label}",
        (
            f"Holdings updated: {result.updated_count} | "
            f"Unchanged (diff-skipped): {result.unchanged_count} | "
            f"Active non-priced included in totals: {result.non_us_active_count} | "
            f"Skipped (non-priced/Closed): {len(result.skipped_ineligible_tickers)} | "
            f"Missing quotes: {len(result.missing_quote_tickers)}"
        ),
        (
            f"KPI Cards updated: {result.kpi_updated_count} | "
            f"Unchanged: {result.kpi_unchanged_count} | "
            f"Total Active Holdings: {result.active_holdings_count}"
        ),
        (
            f"Portfolio: ${result.total_value_usd:,.2f} (฿{result.total_value_thb:,.0f}) | "
            f"Cost ${result.total_cost_usd:,.2f} | "
            f"P/L {_format_signed_usd(result.total_pl_usd)} "
            f"({_format_signed_pct(result.total_pl_pct)}) | "
            f"Today {_format_signed_usd(result.today_change_usd)} "
            f"({_format_signed_pct(result.today_change_pct)})"
        ),
    ]

    if result.positions:
        lines.append("")
        lines.append("Positions:")
        for p in result.positions:
            fx_note = (
                f" | Stock P/L ฿{p.stock_pl_thb:+,.0f} | FX P/L ฿{p.fx_pl_thb:+,.0f}"
                if p.fx_pl_thb is not None
                else ""
            )
            lines.append(
                f"  [{p.action:<12}] {p.ticker:<8} | {p.shares:>10.4f} sh @ ${p.live_price_usd:>8.2f} "
                f"| Val ${p.value_usd:>9,.2f} (฿{p.value_thb:>10,.0f}) "
                f"| P/L {p.pl_pct * 100:+6.2f}% | Day {p.daily_pct * 100:+6.2f}%{fx_note}"
            )

    if result.errors:
        lines.append("")
        lines.append("Errors:")
        for err in result.errors:
            lines.append(f"  - {err}")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync live US stock/ETF, Gold, and Cash FX valuations and KPI cards to Notion."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute prices and KPI updates without writing to Notion.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run outside the NYSE session and post-close window, and refresh KPI Card #4.",
    )
    parser.add_argument(
        "--sync-splits",
        action="store_true",
        help="Check yfinance for stock splits on active US holdings and patch Notion before pricing.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Optional SQLite DB path for Stock/FX P/L decomposition and FX caching.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    config = load_config()
    result = run_sync_prices(
        config,
        dry_run=args.dry_run,
        force=args.force,
        sync_splits=args.sync_splits,
        db_path=args.db,
    )
    print(format_price_sync_summary(result))
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
