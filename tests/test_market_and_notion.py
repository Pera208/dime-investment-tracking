"""Unit tests for Milestone 3: market_data.py, notion_sync.py, sync_prices.py, sync_history.py, and --sync-notion."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from src.config import Config
from src.ledger import Ledger, TradeRecord
from src.market_data import MarketSnapshot, Quote, fetch_market_data, to_yahoo_ticker
from src.notion_sync import (
    NotionSyncClient,
    diff_notion_properties,
    prop_date,
    prop_number,
    prop_relation,
    prop_rich_text,
    prop_select,
    prop_title,
)
from src.sync_history import run_sync_history
from src.sync_prices import ICT_TZ, run_sync_prices
from src.sync_trades import sync_ledger_to_notion


def _make_config(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "portfolio.db",
        notion_token="ntn_test_token",
        notion_holdings_db_id="db-holdings",
        notion_trades_db_id="db-trades",
        notion_history_db_id="db-history",
        notion_kpi_db_id="db-kpi",
        include_fees_in_cost=True,
    )


def _notion_holding_page(
    *,
    page_id: str,
    ticker: str,
    asset_type: str,
    status: str = "Active",
    shares: float = 10.0,
    avg_price: float = 100.0,
    cost_usd: float = 1000.0,
    current_price: float = 100.0,
    value_usd: float = 1000.0,
    value_thb: float = 34000.0,
    pl_pct: float = 0.0,
    daily_pct: float = 0.0,
    last_synced: str = "2026-11-27T16:45:00+07:00",
) -> dict[str, Any]:
    return {
        "id": page_id,
        "properties": {
            "Ticker": {"type": "title", "title": [{"plain_text": ticker}]},
            "Asset Type": {"type": "select", "select": {"name": asset_type}},
            "Status": {"type": "select", "select": {"name": status}},
            "Current Shares": {"type": "number", "number": shares},
            "Avg Price USD": {"type": "number", "number": avg_price},
            "Cost ($)": {"type": "number", "number": cost_usd},
            "Current Price USD": {"type": "number", "number": current_price},
            "Value ($)": {"type": "number", "number": value_usd},
            "Value (฿)": {"type": "number", "number": value_thb},
            "P/L ($)": {"type": "formula", "formula": {"type": "number", "number": value_usd - cost_usd}},
            "P/L %": {"type": "number", "number": pl_pct},
            "Daily %": {"type": "number", "number": daily_pct},
            "Last Synced": {"type": "date", "date": {"start": last_synced}},
        },
    }


def _notion_kpi_page(order: int, page_id: str, metric: str, value: str, detail: str) -> dict[str, Any]:
    return {
        "id": page_id,
        "properties": {
            "Order": {"type": "number", "number": order},
            "Metric": {"type": "title", "title": [{"plain_text": metric}]},
            "Value": {"type": "rich_text", "rich_text": [{"plain_text": value}]},
            "Detail": {"type": "rich_text", "rich_text": [{"plain_text": detail}]},
        },
    }


# ---------------------------------------------------------------------------
# 1. market_data.py: BRK.B -> BRK-B normalization & batch yfinance parsing
# ---------------------------------------------------------------------------


def test_market_data_normalizes_brk_dot_b_and_computes_daily_pct() -> None:
    assert to_yahoo_ticker("BRK.B") == "BRK-B"
    assert to_yahoo_ticker("schg") == "SCHG"

    captured_tickers: list[str] = []

    def _fake_download(**kwargs: Any) -> pd.DataFrame:
        captured_tickers.extend(kwargs["tickers"])
        columns = pd.MultiIndex.from_tuples(
            [
                ("BRK-B", "Close"),
                ("SCHG", "Close"),
                ("USDTHB=X", "Close"),
            ]
        )
        return pd.DataFrame(
            [
                [450.00, 32.00, 33.50],
                [459.00, 33.60, 33.70],
            ],
            columns=columns,
        )

    snapshot = fetch_market_data(["BRK.B", "SCHG", "MISSING"], downloader=_fake_download)

    assert "BRK-B" in captured_tickers
    assert "BRK.B" not in captured_tickers
    assert "SCHG" in captured_tickers
    assert "USDTHB=X" in captured_tickers

    assert snapshot.usd_thb == pytest.approx(33.70)
    assert set(snapshot.quotes.keys()) == {"BRK.B", "SCHG"}
    assert snapshot.missing_tickers == ("MISSING",)

    brk = snapshot.quotes["BRK.B"]
    assert brk.ticker == "BRK.B"
    assert brk.yahoo_ticker == "BRK-B"
    assert brk.price_usd == pytest.approx(459.00)
    assert brk.prev_close_usd == pytest.approx(450.00)
    assert brk.daily_change_pct == pytest.approx((459.00 - 450.00) / 450.00)

    schg = snapshot.quotes["SCHG"]
    assert schg.price_usd == pytest.approx(33.60)
    assert schg.daily_change_pct == pytest.approx(0.05)


# ---------------------------------------------------------------------------
# 2. notion_sync.py: HTTP 429 exponential backoff, 0.35s throttle, diff-skip
# ---------------------------------------------------------------------------


def test_notion_client_retries_429_with_exponential_backoff_and_throttles_writes() -> None:
    attempts = {"patch": 0}
    sleeps: list[float] = []
    clock = {"now": 100.0}

    def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            attempts["patch"] += 1
            if attempts["patch"] == 1:
                return httpx.Response(429, headers={"Retry-After": "1.2"}, json={"message": "rate limited"})
            if attempts["patch"] == 2:
                return httpx.Response(429, json={"message": "rate limited again"})
            return httpx.Response(200, json={"id": "page-1", "properties": {}})
        return httpx.Response(200, json={"id": "page-2", "properties": {}})

    transport = httpx.MockTransport(_handler)
    http_client = httpx.Client(base_url="https://api.notion.com/v1", transport=transport)

    with NotionSyncClient(
        "ntn_secret",
        client=http_client,
        write_throttle_seconds=0.35,
        base_backoff_seconds=0.5,
        sleep_fn=_fake_sleep,
        monotonic_fn=lambda: clock["now"],
    ) as notion:
        # PATCH hits 429 twice (Retry-After=1.2, then 0.5 * 2^1 = 1.0), succeeds on 3rd try
        resp = notion.update_page("page-1", {"Current Price USD": prop_number(35.0), "P/L ($)": prop_number(999.0)})
        assert resp["id"] == "page-1"
        # Immediate second write triggers the 0.35s throttle
        notion.create_page("db-trades", {"Name": prop_title("BUY SCHG")})

    assert attempts["patch"] == 3
    assert 1.2 in sleeps
    assert 1.0 in sleeps
    assert any(pytest.approx(0.35, abs=1e-6) == s for s in sleeps)


def test_diff_notion_properties_skips_unchanged_and_blocks_readonly_pl() -> None:
    existing = _notion_holding_page(
        page_id="p1",
        ticker="SCHG",
        asset_type="Equity ETF",
        current_price=33.22,
        value_usd=146.81,
        value_thb=4947.50,
        pl_pct=0.051234,
        daily_pct=0.0052,
        last_synced="2026-11-27T16:45:00+07:00",
    )["properties"]

    # Identical rounded values + newer Last Synced + forbidden read-only P/L ($) -> empty diff!
    desired_same = {
        "Current Price USD": prop_number(33.22001, decimals=4),
        "Value ($)": prop_number(146.814, decimals=2),
        "Value (฿)": prop_number(4947.504, decimals=2),
        "P/L ($)": prop_number(12345.0, decimals=2),
        "P/L %": prop_number(0.0512341, decimals=6),
        "Daily %": prop_number(0.0052001, decimals=6),
        "Last Synced": prop_date("2026-11-28T16:45:00+07:00"),
    }
    assert (
        diff_notion_properties(
            existing,
            desired_same,
            volatile_keys=frozenset({"Last Synced"}),
        )
        == {}
    )

    # Change price -> returns changed fields + Last Synced, and NEVER P/L ($)
    desired_changed = dict(desired_same)
    desired_changed["Current Price USD"] = prop_number(34.00, decimals=4)
    patch = diff_notion_properties(
        existing,
        desired_changed,
        volatile_keys=frozenset({"Last Synced"}),
    )
    assert "Current Price USD" in patch
    assert "Last Synced" in patch
    assert "P/L ($)" not in patch


# ---------------------------------------------------------------------------
# 3. sync_prices.py: Asset Type Guard, diff-skip, KPI cards, and --dry-run
# ---------------------------------------------------------------------------


def test_sync_prices_enforces_asset_type_guard_diff_skips_and_updates_kpi_cards(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)

    # Seed local SQLite with SCHG so Stock P/L (฿) + FX P/L (฿) decomposition is verified too
    with Ledger(cfg.db_path, include_fees_in_cost=True) as ledger:
        ledger.record_trade(
            TradeRecord(
                order_id="013156",
                ticker="SCHG",
                trade_date="2026-11-17",
                trade_type="BUY",
                shares=10.0,
                price_usd=30.0,
                gross_usd=300.0,
                fee_usd=0.0,
                total_usd=300.0,
                gross_thb=10050.0,
                total_thb=10050.0,
                fee_thb=0.0,
                fx_rate_at_buy=33.50,
            )
        )

    holdings_pages = [
        # Eligible & changed -> MUST PATCH
        _notion_holding_page(
            page_id="pg-schg",
            ticker="SCHG",
            asset_type="Equity ETF",
            status="Active",
            shares=10.0,
            cost_usd=300.0,
            current_price=30.0,
            value_usd=300.0,
            value_thb=10050.0,
            pl_pct=0.0,
            daily_pct=0.0,
        ),
        # Eligible & ALREADY MATCHING live quote -> MUST DIFF-SKIP!
        _notion_holding_page(
            page_id="pg-brkb",
            ticker="BRK.B",
            asset_type="Individual Stock",
            status="Active",
            shares=2.0,
            cost_usd=800.0,
            current_price=450.0,
            value_usd=900.0,
            value_thb=30330.0,  # 900 * 33.70
            pl_pct=0.125,  # (900 - 800) / 800
            daily_pct=0.02,
        ),
        # Eligible Bond / Cash ETF & changed -> MUST PATCH
        _notion_holding_page(
            page_id="pg-sgov",
            ticker="SGOV",
            asset_type="Bond / Cash ETF",
            status="Active",
            shares=5.0,
            cost_usd=500.0,
            current_price=100.0,
            value_usd=500.0,
            value_thb=16800.0,
            pl_pct=0.0,
            daily_pct=0.0,
        ),
        # Non-US & Closed rows -> MUST NEVER BE FETCHED OR PATCHED!
        _notion_holding_page(page_id="pg-mf", ticker="KKP NDQ100-UH-E", asset_type="Mutual Fund", status="Active"),
        _notion_holding_page(page_id="pg-dr", ticker="AAPL80", asset_type="DR", status="Active"),
        _notion_holding_page(page_id="pg-gold", ticker="GOLD", asset_type="Gold", status="Active"),
        _notion_holding_page(page_id="pg-crypto", ticker="BTC", asset_type="Crypto", status="Active"),
        _notion_holding_page(page_id="pg-cash", ticker="USD-CASH", asset_type="Cash", status="Active"),
        _notion_holding_page(page_id="pg-closed", ticker="NVDA", asset_type="Individual Stock", status="Closed"),
    ]

    kpi_pages = [
        _notion_kpi_page(1, "kpi-1", "Total Value (USD)", "$0.00", "Cost $0.00"),
        _notion_kpi_page(2, "kpi-2", "Total Value (THB)", "฿0", "FX 0.00 THB/USD"),
        _notion_kpi_page(3, "kpi-3", "Unrealized P/L", "+$0.00 (+0.00%)", "0 active holdings"),
        _notion_kpi_page(4, "kpi-4", "Sync Status", "Offline", "Today +$0.00 (+0.00%)"),
    ]

    recorded_writes: list[tuple[str, str, dict[str, Any]]] = []
    fetched_tickers: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.method == "POST" and request.url.path == "/v1/databases/db-kpi/query":
            return httpx.Response(200, json={"results": kpi_pages, "has_more": False})
        if request.method in {"POST", "PATCH"}:
            body = json.loads(request.content.decode("utf-8"))
            recorded_writes.append((request.method, request.url.path, body))
            return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    def _fake_market_fetcher(tickers: Any) -> MarketSnapshot:
        fetched_tickers.clear()
        fetched_tickers.extend(list(tickers))
        return MarketSnapshot(
            usd_thb=33.70,
            quotes={
                "SCHG": Quote("SCHG", "SCHG", price_usd=35.0, prev_close_usd=34.0, daily_change_pct=(35.0 - 34.0) / 34.0),
                "BRK.B": Quote("BRK.B", "BRK-B", price_usd=450.0, prev_close_usd=450.0 / 1.02, daily_change_pct=0.02),
                "SGOV": Quote("SGOV", "SGOV", price_usd=100.5, prev_close_usd=100.4, daily_change_pct=(100.5 - 100.4) / 100.4),
            },
        )

    fixed_now = datetime(2026, 11, 28, 16, 45, 0, tzinfo=ICT_TZ)

    # First verify --dry-run makes ZERO Notion write calls
    dry_http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=dry_http, sleep_fn=lambda _: None) as notion:
        dry_res = run_sync_prices(
            cfg,
            dry_run=True,
            notion_client=notion,
            market_fetcher=_fake_market_fetcher,
            now_ict=fixed_now,
        )

    assert recorded_writes == []
    assert set(fetched_tickers) == {"SCHG", "BRK.B", "SGOV"}
    assert dry_res.updated_count == 2  # SCHG and SGOV would update
    assert dry_res.unchanged_count == 1  # BRK.B diff-skipped
    assert len(dry_res.skipped_ineligible_tickers) == 6
    assert dry_res.kpi_updated_count == 4

    # Now verify LIVE run patches ONLY SCHG, SGOV, and the 4 KPI cards (never BRK.B or non-US/Closed)
    live_http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=live_http, sleep_fn=lambda _: None) as notion:
        live_res = run_sync_prices(
            cfg,
            dry_run=False,
            notion_client=notion,
            market_fetcher=_fake_market_fetcher,
            now_ict=fixed_now,
        )

    patched_paths = [path for method, path, _ in recorded_writes if method == "PATCH"]
    assert "/v1/pages/pg-schg" in patched_paths
    assert "/v1/pages/pg-sgov" in patched_paths
    assert "/v1/pages/pg-brkb" not in patched_paths  # diff-skipped!
    for forbidden in ("pg-mf", "pg-dr", "pg-gold", "pg-crypto", "pg-cash", "pg-closed"):
        assert f"/v1/pages/{forbidden}" not in patched_paths

    # Verify read-only formula "P/L ($)" was NEVER written in any PATCH payload
    for _, _, body in recorded_writes:
        assert "P/L ($)" not in body.get("properties", {})

    # Verify SCHG Stock P/L (฿) + FX P/L (฿) == Total P/L (฿)
    schg_pos = next(p for p in live_res.positions if p.ticker == "SCHG")
    assert schg_pos.fx_pl_thb is not None
    assert schg_pos.total_pl_thb is not None
    assert schg_pos.stock_pl_thb + schg_pos.fx_pl_thb == pytest.approx(schg_pos.value_thb - 10050.0)

    # Verify all 4 KPI cards updated with expected formatted values
    kpi_patches = {path: body["properties"] for _, path, body in recorded_writes if "/v1/pages/kpi-" in path}
    assert set(kpi_patches.keys()) == {
        "/v1/pages/kpi-1",
        "/v1/pages/kpi-2",
        "/v1/pages/kpi-3",
        "/v1/pages/kpi-4",
    }
    assert kpi_patches["/v1/pages/kpi-1"]["Value"]["rich_text"][0]["text"]["content"] == "$1,752.50"
    assert kpi_patches["/v1/pages/kpi-2"]["Detail"]["rich_text"][0]["text"]["content"] == "FX 33.70 THB/USD"
    assert kpi_patches["/v1/pages/kpi-3"]["Detail"]["rich_text"][0]["text"]["content"] == "3 active holdings"
    assert kpi_patches["/v1/pages/kpi-4"]["Value"]["rich_text"][0]["text"]["content"] == "Live · 16:45 ICT"


# ---------------------------------------------------------------------------
# 4. sync_trades.py --sync-notion: auto-create holdings, link trade logs, --dry-run
# ---------------------------------------------------------------------------


def test_sync_ledger_to_notion_creates_missing_holdings_and_trades_and_respects_dry_run(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)

    with Ledger(cfg.db_path, include_fees_in_cost=True) as ledger:
        ledger.record_trade(
            TradeRecord(
                order_id="013156",
                ticker="SCHG",
                trade_date="2026-11-17",
                trade_type="BUY",
                shares=4.4193257,
                price_usd=33.22,
                gross_usd=146.81,
                fee_usd=0.24,
                total_usd=147.05,
                gross_thb=4952.24,
                total_thb=4960.33,
                fee_thb=8.10,
                fx_rate_at_buy=4960.33 / 147.05,
            )
        )
        ledger.record_trade(
            TradeRecord(
                order_id="013157",
                ticker="VOO",
                trade_date="2026-11-18",
                trade_type="BUY",
                shares=1.0,
                price_usd=500.0,
                gross_usd=500.0,
                fee_usd=0.80,
                total_usd=500.80,
                gross_thb=17000.0,
                total_thb=17027.20,
                fee_thb=27.20,
                fx_rate_at_buy=34.0,
            )
        )

        # SCHG already exists in Notion (outdated shares); VOO does NOT exist yet
        existing_holdings = [
            _notion_holding_page(
                page_id="pg-schg",
                ticker="SCHG",
                asset_type="Equity ETF",
                status="Active",
                shares=1.0,
                avg_price=30.0,
                cost_usd=30.0,
            )
        ]
        existing_trades: list[dict[str, Any]] = []
        writes: list[tuple[str, str, dict[str, Any]]] = []
        created_seq = {"n": 0}

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/v1/databases/db-holdings/query":
                return httpx.Response(200, json={"results": existing_holdings, "has_more": False})
            if request.method == "POST" and request.url.path == "/v1/databases/db-trades/query":
                return httpx.Response(200, json={"results": existing_trades, "has_more": False})
            if request.method in {"POST", "PATCH"}:
                body = json.loads(request.content.decode("utf-8"))
                writes.append((request.method, request.url.path, body))
                created_seq["n"] += 1
                return httpx.Response(200, json={"id": f"new-page-{created_seq['n']}"})
            raise AssertionError(f"Unexpected request: {request.method} {request.url}")

        # Dry-run: ZERO Notion writes
        dry_http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
        with NotionSyncClient("ntn_secret", client=dry_http, sleep_fn=lambda _: None) as notion:
            dry_stats = sync_ledger_to_notion(ledger, cfg, notion, dry_run=True)

        assert writes == []
        assert dry_stats.holdings_created == 1  # VOO
        assert dry_stats.holdings_updated == 1  # SCHG
        assert dry_stats.trades_created == 2

        # Live run: updates SCHG, auto-creates VOO, creates 2 linked Trade Logs
        live_http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
        with NotionSyncClient("ntn_secret", client=live_http, sleep_fn=lambda _: None) as notion:
            live_stats = sync_ledger_to_notion(ledger, cfg, notion, dry_run=False)

        assert live_stats.holdings_created == 1
        assert live_stats.holdings_updated == 1
        assert live_stats.trades_created == 2

        # Verify Trade Log payloads link Investment relation and follow exact property names
        trade_posts = [
            body["properties"]
            for method, path, body in writes
            if method == "POST" and path == "/v1/pages" and body["parent"]["database_id"] == "db-trades"
        ]
        assert len(trade_posts) == 2
        assert trade_posts[0]["Name"]["title"][0]["text"]["content"] == "BUY SCHG · 2026-11-17"
        assert trade_posts[0]["Investment"]["relation"] == [{"id": "pg-schg"}]
        assert trade_posts[1]["Name"]["title"][0]["text"]["content"] == "BUY VOO · 2026-11-18"
        assert trade_posts[1]["Investment"]["relation"] == [{"id": "new-page-2"}]


# ---------------------------------------------------------------------------
# 5. sync_history.py: daily snapshot create, update, diff-skip, and --dry-run
# ---------------------------------------------------------------------------


def test_sync_history_creates_updates_and_respects_dry_run(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)

    holdings_pages = [
        _notion_holding_page(
            page_id="pg-schg",
            ticker="SCHG",
            asset_type="Equity ETF",
            status="Active",
            shares=10.0,
            cost_usd=300.0,
        ),
        # Non-US Mutual Fund excluded from US live-price history calculation
        _notion_holding_page(
            page_id="pg-mf",
            ticker="KKP NDQ100-UH-E",
            asset_type="Mutual Fund",
            status="Active",
            shares=50.0,
            cost_usd=500.0,
        ),
    ]

    history_pages: list[dict[str, Any]] = []
    writes: list[tuple[str, str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.method == "POST" and request.url.path == "/v1/databases/db-history/query":
            return httpx.Response(200, json={"results": history_pages, "has_more": False})
        if request.method in {"POST", "PATCH"}:
            body = json.loads(request.content.decode("utf-8"))
            writes.append((request.method, request.url.path, body))
            return httpx.Response(200, json={"id": "hist-2026-11-28"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    def _fake_fetcher(_tickers: Any) -> MarketSnapshot:
        return MarketSnapshot(
            usd_thb=34.0,
            quotes={"SCHG": Quote("SCHG", "SCHG", price_usd=35.0, prev_close_usd=34.0, daily_change_pct=0.0294)},
        )

    # 1. Dry-run when snapshot does not exist -> WOULD_CREATE, 0 writes
    http1 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http1, sleep_fn=lambda _: None) as notion:
        r_dry = run_sync_history(
            cfg,
            dry_run=True,
            snapshot_date="2026-11-28",
            notion_client=notion,
            market_fetcher=_fake_fetcher,
        )
    assert r_dry.action == "WOULD_CREATE"
    assert r_dry.value_usd == pytest.approx(350.0)
    assert r_dry.value_thb == pytest.approx(350.0 * 34.0)
    assert r_dry.pl_usd == pytest.approx(50.0)
    assert writes == []

    # 2. Live run -> CREATED
    http2 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http2, sleep_fn=lambda _: None) as notion:
        r_create = run_sync_history(
            cfg,
            dry_run=False,
            snapshot_date="2026-11-28",
            notion_client=notion,
            market_fetcher=_fake_fetcher,
        )
    assert r_create.action == "CREATED"
    assert len(writes) == 1
    created_props = writes[0][2]["properties"]
    assert created_props["Snapshot"]["title"][0]["text"]["content"] == "2026-11-28"
    assert created_props["Date"]["date"]["start"] == "2026-11-28"
    assert created_props["Value USD"]["number"] == pytest.approx(350.0)
    assert created_props["USD/THB"]["number"] == pytest.approx(34.0)

    # 3. Re-run with same existing snapshot -> UNCHANGED (diff-skipped, 0 new writes)
    history_pages.append(
        {
            "id": "hist-2026-11-28",
            "properties": {
                "Snapshot": {"type": "title", "title": [{"plain_text": "2026-11-28"}]},
                "Date": {"type": "date", "date": {"start": "2026-11-28"}},
                "Value USD": {"type": "number", "number": 350.0},
                "Value THB": {"type": "number", "number": 11900.0},
                "Cost USD": {"type": "number", "number": 300.0},
                "P/L USD": {"type": "number", "number": 50.0},
                "P/L %": {"type": "number", "number": round(50.0 / 300.0, 6)},
                "USD/THB": {"type": "number", "number": 34.0},
            },
        }
    )
    writes.clear()
    http3 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http3, sleep_fn=lambda _: None) as notion:
        r_same = run_sync_history(
            cfg,
            dry_run=False,
            snapshot_date="2026-11-28",
            notion_client=notion,
            market_fetcher=_fake_fetcher,
        )
    assert r_same.action == "UNCHANGED"
    assert writes == []
