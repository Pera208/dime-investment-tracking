"""Append/upsert one daily EOD portfolio snapshot into Notion Dime Portfolio History."""

from __future__ import annotations

import argparse
import logging
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from typing import Sequence

from src.config import DEFAULT_BENCHMARK_TICKER, Config, load_config
from src.ledger import Ledger
from src.market_data import MarketSnapshot, fetch_market_data
from src.notion_sync import (
    DEFAULT_ROUNDING_DECIMALS,
    NotionSyncClient,
    build_history_snapshot_properties,
    diff_notion_properties,
)
from src.ops import default_lock_path, sync_lock, trim_log_file
from src.sync_prices import (
    ICT_TZ,
    fetch_snapshot_for_pages,
    is_active_cash_holding,
    is_eligible_for_price_sync,
)

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class HistorySyncResult:
    """Summary of a daily Portfolio History snapshot upsert."""

    dry_run: bool
    snapshot_date: str
    value_usd: float
    value_thb: float
    cost_usd: float
    pl_usd: float
    pl_pct: float
    usd_thb: float
    active_holdings: int
    action: str  # "CREATED" | "UPDATED" | "UNCHANGED" | "WOULD_CREATE" | "WOULD_UPDATE"
    page_id: str | None = None
    voo_price: float | None = None
    voo_base_price: float | None = None
    voo_return_pct: float | None = None
    portfolio_base_pl_pct: float | None = None
    portfolio_return_pct: float | None = None
    alpha_vs_voo_pct: float | None = None
    benchmark_ticker: str = DEFAULT_BENCHMARK_TICKER


def _resolve_snapshot_date(raw_date: str | date | None) -> str:
    if raw_date is None:
        return datetime.now(ICT_TZ).date().isoformat()
    if isinstance(raw_date, date):
        return raw_date.isoformat()
    return date.fromisoformat(raw_date).isoformat()


def run_sync_history(
    config: Config,
    *,
    dry_run: bool = False,
    snapshot_date: str | date | None = None,
    notion_client: NotionSyncClient | None = None,
    market_fetcher: Callable[..., MarketSnapshot] | None = None,
    _acquire_lock: bool = True,
) -> HistorySyncResult:
    """Compute zero-drift EOD portfolio totals and upsert today's snapshot in Notion."""
    if not config.notion_holdings_db_id or not config.notion_history_db_id:
        raise ValueError(
            "Missing NOTION_HOLDINGS_DB_ID or NOTION_HISTORY_DB_ID in environment / .env."
        )

    snap_date = _resolve_snapshot_date(snapshot_date)
    lock_ctx = (
        sync_lock(default_lock_path(config.db_path))
        if (_acquire_lock and not dry_run)
        else nullcontext()
    )

    cached_fx: float | None = None
    stored_voo_base_price: float | None = None
    stored_portfolio_base_pl_pct: float | None = None
    if str(config.db_path) != ":memory:" and config.db_path.exists():
        with Ledger.open_dry_run_copy(
            config.db_path,
            include_fees_in_cost=config.include_fees_in_cost,
        ) as ro_ledger:
            cached_fx = ro_ledger.get_cached_usd_thb()
            stored_voo_base_price = ro_ledger.get_voo_base_price(config.benchmark_ticker)
            stored_portfolio_base_pl_pct = ro_ledger.get_portfolio_base_pl_pct(config.benchmark_ticker)

    with lock_ctx:
        notion_ctx = (
            nullcontext(notion_client)
            if notion_client is not None
            else NotionSyncClient(config.notion_token)
        )
        fetch_fn = market_fetcher or fetch_market_data

        with notion_ctx as notion:
            all_pages = notion.fetch_holdings(config.notion_holdings_db_id)
            eligible_pages = [p for p in all_pages if is_eligible_for_price_sync(p)]
            cash_active_pages = [p for p in all_pages if is_active_cash_holding(p)]
            non_us_active_pages = [
                p
                for p in all_pages
                if p.status == "Active"
                and not is_eligible_for_price_sync(p)
                and not is_active_cash_holding(p)
            ]
            snapshot = fetch_snapshot_for_pages(
                fetch_fn,
                eligible_pages,
                extra_tickers=(config.benchmark_ticker,),
                fallback_usd_thb=cached_fx,
                gold_ticker=config.yahoo_gold_ticker,
                fx_ticker=config.yahoo_usd_thb_ticker,
            )

            total_value_usd = 0.0
            total_value_thb = 0.0
            total_cost_usd = 0.0
            active_counted = 0

            for page in eligible_pages:
                quote = snapshot.quotes.get(page.ticker)
                if quote is None:
                    logger.warning(
                        "No Yahoo Finance quote returned for %s during history sync; using existing values.",
                        page.ticker,
                    )
                    value_usd = page.value_usd
                    value_thb = page.value_thb
                else:
                    value_usd = page.current_shares * quote.price_usd
                    value_thb = value_usd * snapshot.usd_thb

                total_value_usd += value_usd
                total_value_thb += value_thb
                total_cost_usd += page.cost_usd
                active_counted += 1

            for cash_page in cash_active_pages:
                cash_usd = cash_page.current_shares
                total_value_usd += cash_usd
                total_value_thb += cash_usd * snapshot.usd_thb
                total_cost_usd += cash_page.cost_usd if cash_page.cost_usd > 0 else cash_usd
                active_counted += 1

            # Include existing Value ($), Value (฿), and Cost ($) from all other Active non-US rows
            # (e.g., Mutual Fund, DR, Crypto) so daily snapshots match the full dashboard.
            for non_us in non_us_active_pages:
                total_value_usd += non_us.value_usd
                total_value_thb += non_us.value_thb
                total_cost_usd += non_us.cost_usd
                active_counted += 1

            pl_usd = total_value_usd - total_cost_usd
            pl_pct = (pl_usd / total_cost_usd) if total_cost_usd > 0 else 0.0

            voo_quote = snapshot.quotes.get(config.benchmark_ticker)
            voo_price: float | None = (
                voo_quote.price_usd if (voo_quote is not None and voo_quote.price_usd > 0) else None
            )
            voo_base_price = stored_voo_base_price
            portfolio_base_pl_pct = stored_portfolio_base_pl_pct
            voo_base_needs_persist = False
            portfolio_base_needs_persist = False

            earliest_voo: float | None = None
            earliest_pl_pct: float | None = None
            if (voo_base_price is None and voo_price is not None) or (
                portfolio_base_pl_pct is None
            ):
                earliest_voo, earliest_pl_pct = notion.find_earliest_history_baseline(
                    config.notion_history_db_id, benchmark_ticker=config.benchmark_ticker,
                )

            if voo_base_price is None and voo_price is not None:
                voo_base_price = earliest_voo if earliest_voo is not None else voo_price
                voo_base_needs_persist = True

            if portfolio_base_pl_pct is None:
                portfolio_base_pl_pct = (
                    earliest_pl_pct if earliest_pl_pct is not None else pl_pct
                )
                portfolio_base_needs_persist = True

            voo_return_pct: float | None = (
                (voo_price - voo_base_price) / voo_base_price
                if (voo_price is not None and voo_base_price is not None and voo_base_price > 0)
                else None
            )
            portfolio_return_pct: float | None = (
                ((1.0 + pl_pct) / (1.0 + portfolio_base_pl_pct) - 1.0)
                if (portfolio_base_pl_pct is not None and (1.0 + portfolio_base_pl_pct) > 0)
                else None
            )
            alpha_vs_voo_pct: float | None = (
                (portfolio_return_pct - voo_return_pct)
                if (portfolio_return_pct is not None and voo_return_pct is not None)
                else None
            )

            desired_props = build_history_snapshot_properties(
                snapshot_date=snap_date,
                value_usd=total_value_usd,
                value_thb=total_value_thb,
                cost_usd=total_cost_usd,
                pl_usd=pl_usd,
                pl_pct=pl_pct,
                usd_thb=snapshot.usd_thb,
                portfolio_return_pct=portfolio_return_pct,
                voo_price=voo_price,
                voo_return_pct=voo_return_pct,
                alpha_vs_voo_pct=alpha_vs_voo_pct,
                benchmark_ticker=config.benchmark_ticker,
            )

            existing_page = notion.find_history_snapshot_page(
                config.notion_history_db_id,
                snap_date,
            )

            if existing_page is None:
                if dry_run:
                    action = "WOULD_CREATE"
                    page_id = None
                else:
                    created = notion.create_page(config.notion_history_db_id, desired_props)
                    action = "CREATED"
                    page_id = str(created["id"])
            else:
                page_id = str(existing_page["id"])
                benchmark = config.benchmark_ticker
                patch_props = diff_notion_properties(
                    existing_page.get("properties") or {},
                    desired_props,
                    rounding={
                        **DEFAULT_ROUNDING_DECIMALS,
                        f"{benchmark} Price": 2,
                        f"{benchmark} Return %": 6,
                        f"Alpha vs {benchmark} %": 6,
                        f"Portfolio Return vs {benchmark} %": 6,
                    },
                )
                if not patch_props:
                    action = "UNCHANGED"
                elif dry_run:
                    action = "WOULD_UPDATE"
                else:
                    notion.update_page(page_id, patch_props)
                    action = "UPDATED"

        if not dry_run and str(config.db_path) != ":memory:":
            if (voo_base_needs_persist and voo_base_price is not None) or (
                portfolio_base_needs_persist and portfolio_base_pl_pct is not None
            ):
                with Ledger(
                    config.db_path,
                    include_fees_in_cost=config.include_fees_in_cost,
                ) as rw_ledger:
                    if voo_base_needs_persist and voo_base_price is not None:
                        rw_ledger.set_voo_base_price(voo_base_price, config.benchmark_ticker)
                    if portfolio_base_needs_persist and portfolio_base_pl_pct is not None:
                        rw_ledger.set_portfolio_base_pl_pct(portfolio_base_pl_pct, config.benchmark_ticker)
            trim_log_file(config.db_path.parent / "cron.log", max_bytes=config.cron_log_max_bytes)

    return HistorySyncResult(
        dry_run=dry_run,
        snapshot_date=snap_date,
        value_usd=total_value_usd,
        value_thb=total_value_thb,
        cost_usd=total_cost_usd,
        pl_usd=pl_usd,
        pl_pct=pl_pct,
        usd_thb=snapshot.usd_thb,
        active_holdings=active_counted,
        action=action,
        page_id=page_id,
        voo_price=voo_price,
        voo_base_price=voo_base_price,
        voo_return_pct=voo_return_pct,
        portfolio_base_pl_pct=portfolio_base_pl_pct,
        portfolio_return_pct=portfolio_return_pct,
        alpha_vs_voo_pct=alpha_vs_voo_pct,
        benchmark_ticker=config.benchmark_ticker,
    )


def format_history_summary(result: HistorySyncResult) -> str:
    mode = "DRY-RUN (no Notion writes)" if result.dry_run else "LIVE"
    sign = "+" if result.pl_usd >= 0 else "-"
    lines = [
        f"=== Dime! Portfolio History Snapshot [{mode}] ===",
        f"Snapshot: {result.snapshot_date} | Action: {result.action} | Holdings: {result.active_holdings}",
        (
            f"Value USD: ${result.value_usd:,.2f} | Value THB: ฿{result.value_thb:,.2f} | "
            f"Cost USD: ${result.cost_usd:,.2f}"
        ),
        (
            f"P/L USD: {sign}${abs(result.pl_usd):,.2f} ({result.pl_pct * 100:+.2f}%) | "
            f"USD/THB: {result.usd_thb:.4f}"
        ),
    ]
    if result.voo_price is not None and result.voo_return_pct is not None:
        base_str = f" (base ${result.voo_base_price:,.2f})" if result.voo_base_price else ""
        bench_parts = [
            f"{result.benchmark_ticker}: ${result.voo_price:,.2f}{base_str} ({result.voo_return_pct * 100:+.2f}%)"
        ]
        if result.portfolio_return_pct is not None:
            bench_parts.append(f"Portfolio Return: {result.portfolio_return_pct * 100:+.2f}%")
        if result.alpha_vs_voo_pct is not None:
            bench_parts.append(f"Alpha vs {result.benchmark_ticker}: {result.alpha_vs_voo_pct * 100:+.2f}%")
        lines.append(" | ".join(bench_parts))
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Append/upsert daily EOD portfolio snapshot into Notion Dime Portfolio History."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute daily snapshot without writing to Notion.",
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="Override snapshot date (YYYY-MM-DD, defaults to today in ICT).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    config = load_config()
    result = run_sync_history(
        config,
        dry_run=args.dry_run,
        snapshot_date=args.date,
    )
    print(format_history_summary(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
