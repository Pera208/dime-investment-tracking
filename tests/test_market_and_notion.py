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
from src.market_data import (
    MarketSnapshot,
    Quote,
    TickerMetadata,
    fetch_market_data,
    fetch_ticker_metadata,
    to_yahoo_ticker,
)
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
from src.sync_prices import ICT_TZ, NY_TZ, is_ny_market_hours, run_sync_prices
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


def test_market_data_maps_gold_override_to_gcf_in_single_batch() -> None:
    batch_calls: list[list[str]] = []

    def _fake_download(**kwargs: Any) -> pd.DataFrame:
        batch_calls.append(list(kwargs["tickers"]))
        columns = pd.MultiIndex.from_tuples(
            [
                ("SCHG", "Close"),
                ("GC=F", "Close"),
                ("USDTHB=X", "Close"),
            ]
        )
        return pd.DataFrame(
            [
                [34.00, 2650.00, 33.50],
                [35.00, 2700.00, 33.70],
            ],
            columns=columns,
        )

    snapshot = fetch_market_data(
        ["SCHG", "MTS-GOLD"],
        symbol_overrides={"MTS-GOLD": "GC=F"},
        downloader=_fake_download,
    )

    # Single yf.download batch containing SCHG, GC=F, and USDTHB=X
    assert len(batch_calls) == 1
    assert set(batch_calls[0]) == {"SCHG", "GC=F", "USDTHB=X"}
    assert "MTS-GOLD" in snapshot.quotes
    gold = snapshot.quotes["MTS-GOLD"]
    assert gold.ticker == "MTS-GOLD"
    assert gold.yahoo_ticker == "GC=F"
    assert gold.price_usd == pytest.approx(2700.00)
    assert gold.daily_change_pct == pytest.approx((2700.00 - 2650.00) / 2650.00)


def test_fetch_ticker_metadata_etf_stock_favicon_and_graceful_fallback() -> None:
    class _FakeTicker:
        def __init__(self, info: dict[str, Any] | None = None, *, raise_err: bool = False) -> None:
            self._info = info
            self._raise_err = raise_err

        @property
        def info(self) -> dict[str, Any]:
            if self._raise_err:
                raise RuntimeError("network error")
            return self._info or {}

    etf_meta = fetch_ticker_metadata(
        "SCHG",
        ticker_factory=lambda sym: _FakeTicker(
            {
                "shortName": "Schwab U.S. Large-Cap Growth ETF",
                "quoteType": "ETF",
                "website": "https://www.schwabassetmanagement.com/products/schg",
            }
        ),
    )
    assert etf_meta.asset_name == "Schwab U.S. Large-Cap Growth ETF"
    assert etf_meta.asset_type == "Equity ETF"
    assert etf_meta.favicon_url == "https://www.google.com/s2/favicons?domain=schwabassetmanagement.com&sz=128"

    # Stock with longName fallback, BRK.B -> BRK-B normalization, and missing website
    seen_sym: list[str] = []

    def _stock_factory(sym: str) -> _FakeTicker:
        seen_sym.append(sym)
        return _FakeTicker({"longName": "Berkshire Hathaway Inc.", "quoteType": "EQUITY"})

    stock_meta = fetch_ticker_metadata("BRK.B", ticker_factory=_stock_factory)
    assert seen_sym == ["BRK-B"]
    assert stock_meta.asset_name == "Berkshire Hathaway Inc."
    assert stock_meta.asset_type == "Individual Stock"
    assert stock_meta.favicon_url is None

    # Lookup exception gracefully falls back without raising
    err_meta = fetch_ticker_metadata("FAIL", ticker_factory=lambda _sym: _FakeTicker(raise_err=True))
    assert err_meta.asset_name is None
    assert err_meta.asset_type == "Individual Stock"
    assert err_meta.favicon_url is None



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
        # Active Gold row -> MUST BE LIVE-PRICED via GC=F in the single batch!
        _notion_holding_page(
            page_id="pg-gold",
            ticker="MTS-GOLD",
            asset_type="Gold",
            status="Active",
            shares=0.1,
            cost_usd=240.0,
            current_price=2500.0,
            value_usd=250.0,
            value_thb=8425.0,
            pl_pct=0.041667,
            daily_pct=0.0,
        ),
        # Non-priced Active rows -> MUST NEVER BE FETCHED OR PATCHED,
        # but their existing Value ($), Value (฿), and Cost ($) MUST be included in KPI totals!
        _notion_holding_page(
            page_id="pg-mf",
            ticker="KKP NDQ100-UH-E",
            asset_type="Mutual Fund",
            status="Active",
            cost_usd=450.0,
            value_usd=500.0,
            value_thb=17000.0,
        ),
        _notion_holding_page(
            page_id="pg-dr",
            ticker="AAPL80",
            asset_type="DR",
            status="Active",
            cost_usd=0.0,
            value_usd=0.0,
            value_thb=0.0,
        ),
        _notion_holding_page(
            page_id="pg-crypto",
            ticker="BTC",
            asset_type="Crypto",
            status="Active",
            cost_usd=0.0,
            value_usd=0.0,
            value_thb=0.0,
        ),
        _notion_holding_page(
            page_id="pg-cash",
            ticker="USD-CASH",
            asset_type="Cash",
            status="Active",
            shares=100.0,
            current_price=1.0,
            cost_usd=100.0,
            value_usd=100.0,
            value_thb=3370.0,
            pl_pct=0.0,
        ),
        # Closed row -> MUST NEVER BE FETCHED, PATCHED, OR INCLUDED IN TOTALS!
        _notion_holding_page(
            page_id="pg-closed",
            ticker="NVDA",
            asset_type="Individual Stock",
            status="Closed",
            cost_usd=999.0,
            value_usd=999.0,
            value_thb=33000.0,
        ),
    ]

    kpi_pages = [
        _notion_kpi_page(1, "kpi-1", "Total Value (USD)", "$0.00", "Cost $0.00"),
        _notion_kpi_page(2, "kpi-2", "Total Value (THB)", "฿0", "FX 0.00 THB/USD"),
        _notion_kpi_page(3, "kpi-3", "Unrealized P/L", "+$0.00 (+0.00%)", "+฿0 · 0 active holdings"),
        _notion_kpi_page(4, "kpi-4", "Sync Status", "Offline", "Today +$0.00 (+0.00%)"),
    ]

    recorded_writes: list[tuple[str, str, dict[str, Any]]] = []
    fetched_tickers: list[str] = []
    captured_overrides: dict[str, str] = {}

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

    def _fake_market_fetcher(
        tickers: Any,
        *,
        symbol_overrides: dict[str, str] | None = None,
    ) -> MarketSnapshot:
        fetched_tickers.clear()
        fetched_tickers.extend(list(tickers))
        captured_overrides.clear()
        captured_overrides.update(symbol_overrides or {})
        return MarketSnapshot(
            usd_thb=33.70,
            quotes={
                "SCHG": Quote("SCHG", "SCHG", price_usd=35.0, prev_close_usd=34.0, daily_change_pct=(35.0 - 34.0) / 34.0),
                "BRK.B": Quote("BRK.B", "BRK-B", price_usd=450.0, prev_close_usd=450.0 / 1.02, daily_change_pct=0.02),
                "SGOV": Quote("SGOV", "SGOV", price_usd=100.5, prev_close_usd=100.4, daily_change_pct=(100.5 - 100.4) / 100.4),
                "MTS-GOLD": Quote("MTS-GOLD", "GC=F", price_usd=2700.0, prev_close_usd=2650.0, daily_change_pct=(2700.0 - 2650.0) / 2650.0),
            },
        )

    # Friday 2026-11-27 22:45 ICT == Friday 10:45 EST (inside NY market hours)
    fixed_now = datetime(2026, 11, 27, 22, 45, 0, tzinfo=ICT_TZ)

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
    assert set(fetched_tickers) == {"SCHG", "BRK.B", "SGOV", "MTS-GOLD"}
    assert captured_overrides == {"MTS-GOLD": "GC=F"}
    assert dry_res.updated_count == 3  # SCHG, SGOV, and MTS-GOLD would update
    assert dry_res.unchanged_count == 2  # BRK.B + USD-CASH diff-skipped (matching FX 33.70)
    assert dry_res.non_us_active_count == 3  # MF, DR, Crypto
    assert dry_res.active_holdings_count == 8  # 4 live-priced + 1 Cash + 3 non-priced active (Closed NVDA excluded)
    assert len(dry_res.skipped_ineligible_tickers) == 4  # MF, DR, Crypto, Closed NVDA
    assert dry_res.kpi_updated_count == 4

    # Now verify LIVE run patches SCHG, SGOV, MTS-GOLD, and the 4 KPI cards (never BRK.B or non-priced/Closed)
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
    assert "/v1/pages/pg-gold" in patched_paths
    assert "/v1/pages/pg-brkb" not in patched_paths  # diff-skipped!
    for forbidden in ("pg-mf", "pg-dr", "pg-crypto", "pg-cash", "pg-closed"):
        assert f"/v1/pages/{forbidden}" not in patched_paths

    # Verify Gold live valuation: 0.1 oz * $2,700 = $270.00; $270 * 33.70 = ฿9,099.00
    gold_patch = next(body["properties"] for _, path, body in recorded_writes if path == "/v1/pages/pg-gold")
    assert gold_patch["Current Price USD"]["number"] == pytest.approx(2700.0)
    assert gold_patch["Value ($)"]["number"] == pytest.approx(270.0)
    assert gold_patch["Value (฿)"]["number"] == pytest.approx(9099.0)

    # Verify read-only formula "P/L ($)" was NEVER written in any PATCH payload
    for _, _, body in recorded_writes:
        assert "P/L ($)" not in body.get("properties", {})

    # Verify SCHG Stock P/L (฿) + FX P/L (฿) == Total P/L (฿)
    schg_pos = next(p for p in live_res.positions if p.ticker == "SCHG")
    assert schg_pos.fx_pl_thb is not None
    assert schg_pos.total_pl_thb is not None
    assert schg_pos.stock_pl_thb + schg_pos.fx_pl_thb == pytest.approx(schg_pos.value_thb - 10050.0)

    # Full-portfolio KPI totals:
    # Live Value USD = 350 + 900 + 502.50 + 270 = 2,022.50; Non-priced Active = 500 + 100 = 600 -> Total $2,622.50
    # Live Cost USD  = 300 + 800 + 500.00 + 240 = 1,840.00; Non-priced Active = 450 + 100 = 550 -> Cost  $2,390.00
    # Total P/L USD  = +$232.50 (+9.73%), Total P/L THB = 232.50 * 33.70 = +฿7,835
    # Total Value THB = 2,022.50 * 33.70 (68,158.25) + 17,000 + 3,370 = 88,528.25 -> ฿88,528
    kpi_patches = {path: body["properties"] for _, path, body in recorded_writes if "/v1/pages/kpi-" in path}
    assert set(kpi_patches.keys()) == {
        "/v1/pages/kpi-1",
        "/v1/pages/kpi-2",
        "/v1/pages/kpi-3",
        "/v1/pages/kpi-4",
    }
    assert kpi_patches["/v1/pages/kpi-1"]["Value"]["rich_text"][0]["text"]["content"] == "$2,622.50"
    assert kpi_patches["/v1/pages/kpi-1"]["Detail"]["rich_text"][0]["text"]["content"] == "Cost $2,390.00"
    assert kpi_patches["/v1/pages/kpi-2"]["Value"]["rich_text"][0]["text"]["content"] == "฿88,528"
    assert kpi_patches["/v1/pages/kpi-2"]["Detail"]["rich_text"][0]["text"]["content"] == "FX 33.70 THB/USD"
    assert kpi_patches["/v1/pages/kpi-3"]["Value"]["rich_text"][0]["text"]["content"] == "+$232.50 (+9.73%)"
    assert kpi_patches["/v1/pages/kpi-3"]["Detail"]["rich_text"][0]["text"]["content"] == "+฿7,835 · 8 active holdings"
    assert kpi_patches["/v1/pages/kpi-4"]["Value"]["rich_text"][0]["text"]["content"] == "Live · 22:45 ICT"


def test_ny_market_hours_guard_skips_off_hours_and_weekend_unless_forced(tmp_path: Path) -> None:
    # Direct boundary checks in America/New_York
    assert is_ny_market_hours(datetime(2026, 11, 23, 9, 30, tzinfo=NY_TZ)) is True   # Mon open
    assert is_ny_market_hours(datetime(2026, 11, 26, 10, 30, tzinfo=NY_TZ)) is False  # Thanksgiving
    assert is_ny_market_hours(datetime(2026, 11, 27, 13, 30, tzinfo=NY_TZ)) is True  # Early close + 30 min
    assert is_ny_market_hours(datetime(2026, 11, 27, 9, 29, tzinfo=NY_TZ)) is False  # Fri pre-open
    assert is_ny_market_hours(datetime(2026, 11, 27, 13, 31, tzinfo=NY_TZ)) is False # Outside early close window
    assert is_ny_market_hours(datetime(2026, 11, 28, 12, 0, tzinfo=NY_TZ)) is False  # Saturday
    assert is_ny_market_hours(datetime(2026, 11, 29, 12, 0, tzinfo=NY_TZ)) is False  # Sunday

    cfg = _make_config(tmp_path)
    saturday_ict = datetime(2026, 11, 28, 16, 45, 0, tzinfo=ICT_TZ)  # Saturday 04:45 EST
    weekday_offhours_ny = datetime(2026, 11, 27, 18, 0, 0, tzinfo=NY_TZ)  # Friday 18:00 EST

    # Neither Notion nor yfinance should be called when outside market hours without --force
    def _fail_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Notion should not be called outside market hours: {request}")

    def _fail_fetcher(_tickers: Any) -> MarketSnapshot:
        raise AssertionError("yfinance should not be called outside market hours")

    for off_dt in (saturday_ict, weekday_offhours_ny):
        http_client = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_fail_handler))
        with NotionSyncClient("ntn_secret", client=http_client, sleep_fn=lambda _: None) as notion:
            res = run_sync_prices(
                cfg,
                dry_run=False,
                force=False,
                notion_client=notion,
                market_fetcher=_fail_fetcher,
                now_ict=off_dt,
            )
        assert res.skipped_market_hours is True
        assert "--force" in res.skip_reason

    # With force=True on Saturday, sync runs normally
    holdings_pages = [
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
        )
    ]
    kpi_pages = [
        _notion_kpi_page(1, "kpi-1", "Total Value (USD)", "$0.00", "Cost $0.00"),
        _notion_kpi_page(2, "kpi-2", "Total Value (THB)", "฿0", "FX 0.00 THB/USD"),
        _notion_kpi_page(3, "kpi-3", "Unrealized P/L", "+$0.00 (+0.00%)", "0 active holdings"),
        _notion_kpi_page(4, "kpi-4", "Sync Status", "Offline", "Today +$0.00 (+0.00%)"),
    ]
    writes: list[str] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.url.path == "/v1/databases/db-kpi/query":
            return httpx.Response(200, json={"results": kpi_pages, "has_more": False})
        writes.append(request.url.path)
        return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})

    force_http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_ok_handler))
    with NotionSyncClient("ntn_secret", client=force_http, sleep_fn=lambda _: None) as notion:
        forced_res = run_sync_prices(
            cfg,
            dry_run=False,
            force=True,
            notion_client=notion,
            market_fetcher=lambda _t: MarketSnapshot(
                usd_thb=33.70,
                quotes={"SCHG": Quote("SCHG", "SCHG", price_usd=35.0, prev_close_usd=34.0, daily_change_pct=0.0294)},
            ),
            now_ict=saturday_ict,
        )

    assert forced_res.skipped_market_hours is False
    assert forced_res.updated_count == 1
    assert "/v1/pages/pg-schg" in writes
    assert "/v1/pages/kpi-4" in writes


def test_kpi_card_4_only_updates_when_holding_changed_or_forced(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    market_open_dt = datetime(2026, 11, 27, 22, 45, 0, tzinfo=ICT_TZ)  # Fri 10:45 EST

    # Holding ALREADY matches live quote -> updated_count == 0
    holdings_pages = [
        _notion_holding_page(
            page_id="pg-brkb",
            ticker="BRK.B",
            asset_type="Individual Stock",
            status="Active",
            shares=2.0,
            cost_usd=800.0,
            current_price=450.0,
            value_usd=900.0,
            value_thb=30330.0,
            pl_pct=0.125,
            daily_pct=0.02,
        )
    ]
    kpi_pages = [
        _notion_kpi_page(1, "kpi-1", "Total Value (USD)", "$900.00", "Cost $800.00"),
        _notion_kpi_page(2, "kpi-2", "Total Value (THB)", "฿30,330", "FX 33.70 THB/USD"),
        _notion_kpi_page(3, "kpi-3", "Unrealized P/L", "+$100.00 (+12.50%)", "+฿3,370 · 1 active holdings"),
        # Card #4 has an OLD timestamp ("Live · 21:00 ICT") so it WOULD differ if not guarded!
        _notion_kpi_page(4, "kpi-4", "Sync Status", "Live · 21:00 ICT", "Today +$17.65 (+2.00%)"),
    ]
    writes: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.url.path == "/v1/databases/db-kpi/query":
            return httpx.Response(200, json={"results": kpi_pages, "has_more": False})
        writes.append(request.url.path)
        return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})

    def _same_quote(_t: Any) -> MarketSnapshot:
        return MarketSnapshot(
            usd_thb=33.70,
            quotes={"BRK.B": Quote("BRK.B", "BRK-B", price_usd=450.0, prev_close_usd=450.0 / 1.02, daily_change_pct=0.02)},
        )

    # Without --force and 0 holdings changed -> KPI Card #4 MUST NOT be patched
    http1 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http1, sleep_fn=lambda _: None) as notion:
        r_no_force = run_sync_prices(
            cfg,
            dry_run=False,
            force=False,
            notion_client=notion,
            market_fetcher=_same_quote,
            now_ict=market_open_dt,
        )
    assert r_no_force.updated_count == 0
    assert writes == []

    # With --force and 0 holdings changed -> KPI Card #4 IS patched
    http2 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http2, sleep_fn=lambda _: None) as notion:
        r_force = run_sync_prices(
            cfg,
            dry_run=False,
            force=True,
            notion_client=notion,
            market_fetcher=_same_quote,
            now_ict=market_open_dt,
        )
    assert r_force.updated_count == 0
    assert writes == ["/v1/pages/kpi-4"]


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

        # Also add a brand-new stock without website to verify graceful icon omission
        ledger.record_trade(
            TradeRecord(
                order_id="013158",
                ticker="NOICON",
                trade_date="2026-11-19",
                trade_type="BUY",
                shares=2.0,
                price_usd=50.0,
                gross_usd=100.0,
                fee_usd=0.0,
                total_usd=100.0,
                gross_thb=3400.0,
                total_thb=3400.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )

        # SCHG already exists in Notion (outdated shares); VOO and NOICON do NOT exist yet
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
        meta_calls: list[str] = []

        def _fake_meta_fetcher(ticker: str) -> TickerMetadata:
            meta_calls.append(ticker)
            if ticker == "VOO":
                return TickerMetadata(
                    ticker="VOO",
                    yahoo_ticker="VOO",
                    asset_name="Vanguard S&P 500 ETF",
                    asset_type="Equity ETF",
                    favicon_url="https://www.google.com/s2/favicons?domain=investor.vanguard.com&sz=128",
                )
            return TickerMetadata(
                ticker=ticker,
                yahoo_ticker=ticker,
                asset_name="No Icon Corp",
                asset_type="Individual Stock",
                favicon_url=None,
            )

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

        # Dry-run: ZERO Notion writes and ZERO metadata lookups
        dry_http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
        with NotionSyncClient("ntn_secret", client=dry_http, sleep_fn=lambda _: None) as notion:
            dry_stats = sync_ledger_to_notion(
                ledger,
                cfg,
                notion,
                dry_run=True,
                metadata_fetcher=_fake_meta_fetcher,
            )

        assert writes == []
        assert meta_calls == []
        assert dry_stats.holdings_created == 2  # VOO, NOICON
        assert dry_stats.holdings_updated == 1  # SCHG
        assert dry_stats.trades_created == 3

        # Live run: updates SCHG, auto-creates VOO & NOICON with metadata + icon, creates 3 linked Trade Logs
        live_http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
        with NotionSyncClient("ntn_secret", client=live_http, sleep_fn=lambda _: None) as notion:
            live_stats = sync_ledger_to_notion(
                ledger,
                cfg,
                notion,
                dry_run=False,
                metadata_fetcher=_fake_meta_fetcher,
            )

        assert live_stats.holdings_created == 2
        assert live_stats.holdings_updated == 1
        assert live_stats.trades_created == 3
        assert set(meta_calls) == {"VOO", "NOICON"}

        holding_creates = {
            body["properties"]["Ticker"]["title"][0]["text"]["content"]: body
            for method, path, body in writes
            if method == "POST" and path == "/v1/pages" and body["parent"]["database_id"] == "db-holdings"
        }
        assert holding_creates["VOO"]["icon"] == {
            "type": "external",
            "external": {"url": "https://www.google.com/s2/favicons?domain=investor.vanguard.com&sz=128"},
        }
        assert holding_creates["VOO"]["properties"]["Asset Name"]["rich_text"][0]["text"]["content"] == "Vanguard S&P 500 ETF"
        assert holding_creates["VOO"]["properties"]["Asset Type"]["select"]["name"] == "Equity ETF"

        assert "icon" not in holding_creates["NOICON"]
        assert holding_creates["NOICON"]["properties"]["Asset Name"]["rich_text"][0]["text"]["content"] == "No Icon Corp"
        assert holding_creates["NOICON"]["properties"]["Asset Type"]["select"]["name"] == "Individual Stock"

        # Verify Trade Log payloads link Investment relation and follow exact property names
        trade_posts = [
            body["properties"]
            for method, path, body in writes
            if method == "POST" and path == "/v1/pages" and body["parent"]["database_id"] == "db-trades"
        ]
        assert len(trade_posts) == 3
        assert trade_posts[0]["Name"]["title"][0]["text"]["content"] == "BUY SCHG · 2026-11-17"
        assert trade_posts[0]["Investment"]["relation"] == [{"id": "pg-schg"}]
        assert trade_posts[1]["Name"]["title"][0]["text"]["content"] == "BUY VOO · 2026-11-18"
        assert trade_posts[1]["Investment"]["relation"][0]["id"].startswith("new-page-")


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
        # Non-priced Mutual Fund Active row: NOT fetched from yfinance,
        # but its existing Value ($), Value (฿), and Cost ($) ARE included in daily snapshot totals!
        _notion_holding_page(
            page_id="pg-mf",
            ticker="KKP NDQ100-UH-E",
            asset_type="Mutual Fund",
            status="Active",
            shares=50.0,
            cost_usd=500.0,
            value_usd=550.0,
            value_thb=18500.0,
        ),
        # Active Gold row: live-priced via GC=F in the single batch!
        _notion_holding_page(
            page_id="pg-gold",
            ticker="MTS-GOLD",
            asset_type="Gold",
            status="Active",
            shares=0.1,
            cost_usd=200.0,
            value_usd=240.0,
            value_thb=8000.0,
        ),
        # Closed row MUST be excluded from totals
        _notion_holding_page(
            page_id="pg-closed",
            ticker="NVDA",
            asset_type="Individual Stock",
            status="Closed",
            cost_usd=999.0,
            value_usd=999.0,
            value_thb=33000.0,
        ),
    ]

    history_pages: list[dict[str, Any]] = []
    writes: list[tuple[str, str, dict[str, Any]]] = []
    fetched_tickers: list[str] = []
    captured_overrides: dict[str, str] = {}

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

    def _fake_fetcher(
        tickers: Any,
        *,
        symbol_overrides: dict[str, str] | None = None,
    ) -> MarketSnapshot:
        fetched_tickers.clear()
        fetched_tickers.extend(list(tickers))
        captured_overrides.clear()
        captured_overrides.update(symbol_overrides or {})
        return MarketSnapshot(
            usd_thb=34.0,
            quotes={
                "SCHG": Quote("SCHG", "SCHG", price_usd=35.0, prev_close_usd=34.0, daily_change_pct=0.0294),
                "MTS-GOLD": Quote("MTS-GOLD", "GC=F", price_usd=2500.0, prev_close_usd=2480.0, daily_change_pct=0.0081),
                "VOO": Quote("VOO", "VOO", price_usd=669.79, prev_close_usd=665.00, daily_change_pct=0.0072),
            },
        )

    # Expected full-portfolio totals:
    # Value USD = 350 (SCHG) + 250 (MTS-GOLD = 0.1 * 2500) + 550 (MF) = 1,150.0
    # Value THB = 11,900 (SCHG) + 8,500 (MTS-GOLD = 250 * 34) + 18,500 (MF) = 38,900.0
    # Cost USD  = 300 (SCHG) + 200 (MTS-GOLD) + 500 (MF) = 1,000.0
    # P/L USD   = +150.0, P/L % = 0.15, active_holdings = 3
    # Baseline day: Portfolio Return % = 0.0, VOO Price = 669.79, VOO Return % = 0.0, Alpha vs VOO % = 0.0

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
    assert fetched_tickers == ["SCHG", "MTS-GOLD", "VOO"]
    assert captured_overrides == {"MTS-GOLD": "GC=F"}
    assert r_dry.action == "WOULD_CREATE"
    assert r_dry.active_holdings == 3
    assert r_dry.value_usd == pytest.approx(1150.0)
    assert r_dry.value_thb == pytest.approx(38900.0)
    assert r_dry.cost_usd == pytest.approx(1000.0)
    assert r_dry.pl_usd == pytest.approx(150.0)
    assert r_dry.pl_pct == pytest.approx(0.15)
    assert r_dry.voo_price == pytest.approx(669.79)
    assert r_dry.voo_return_pct == pytest.approx(0.0)
    assert r_dry.portfolio_return_pct == pytest.approx(0.0)
    assert r_dry.alpha_vs_voo_pct == pytest.approx(0.0)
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
    assert created_props["Value USD"]["number"] == pytest.approx(1150.0)
    assert created_props["Value THB"]["number"] == pytest.approx(38900.0)
    assert created_props["Cost USD"]["number"] == pytest.approx(1000.0)
    assert created_props["P/L USD"]["number"] == pytest.approx(150.0)
    assert created_props["P/L %"]["number"] == pytest.approx(0.15)
    assert created_props["USD/THB"]["number"] == pytest.approx(34.0)
    assert created_props["Portfolio Return %"]["number"] == pytest.approx(0.0)
    assert created_props["VOO Price"]["number"] == pytest.approx(669.79)
    assert created_props["VOO Return %"]["number"] == pytest.approx(0.0)
    assert created_props["Alpha vs VOO %"]["number"] == pytest.approx(0.0)

    # 3. Re-run with same existing snapshot -> UNCHANGED (diff-skipped, 0 new writes)
    history_pages.append(
        {
            "id": "hist-2026-11-28",
            "properties": {
                "Snapshot": {"type": "title", "title": [{"plain_text": "2026-11-28"}]},
                "Date": {"type": "date", "date": {"start": "2026-11-28"}},
                "Value USD": {"type": "number", "number": 1150.0},
                "Value THB": {"type": "number", "number": 38900.0},
                "Cost USD": {"type": "number", "number": 1000.0},
                "P/L USD": {"type": "number", "number": 150.0},
                "P/L %": {"type": "number", "number": 0.15},
                "USD/THB": {"type": "number", "number": 34.0},
                "Portfolio Return %": {"type": "number", "number": 0.0},
                "VOO Price": {"type": "number", "number": 669.79},
                "VOO Return %": {"type": "number", "number": 0.0},
                "Alpha vs VOO %": {"type": "number", "number": 0.0},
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


def test_fetch_stock_splits_filters_since_date_and_maps_brk_b() -> None:
    from src.market_data import fetch_stock_splits

    seen_symbols: list[str] = []

    class _FakeTicker:
        def __init__(self, sym: str) -> None:
            seen_symbols.append(sym)
            self.splits = pd.Series(
                [10.0, 1.0, 8.0],
                index=pd.to_datetime(["2024-06-10", "2026-11-01", "2026-11-20"]),
            )

    events = fetch_stock_splits("BRK.B", since_date="2026-10-15", ticker_factory=_FakeTicker)
    assert seen_symbols == ["BRK-B"]
    assert len(events) == 1
    assert events[0].ticker == "BRK.B"
    assert events[0].yahoo_ticker == "BRK-B"
    assert events[0].split_date == "2026-11-20"
    assert events[0].ratio == pytest.approx(8.0)


def test_sync_splits_applies_sndk_8_to_1_and_patches_notion_and_respects_dry_run(
    tmp_path: Path,
) -> None:
    from src.market_data import StockSplitEvent
    from src.sync_splits import format_split_sync_summary, run_sync_splits

    cfg = _make_config(tmp_path)
    with Ledger(cfg.db_path, include_fees_in_cost=True) as ledger:
        ledger.record_trade(
            TradeRecord(
                order_id="SNDK-001",
                ticker="SNDK",
                trade_date="2026-10-15",
                trade_type="BUY",
                shares=0.0406154,
                price_usd=245.72,
                gross_usd=9.98,
                fee_usd=0.02,
                total_usd=10.00,
                gross_thb=339.32,
                total_thb=340.00,
                fee_thb=0.68,
                fx_rate_at_buy=34.0,
            ),
            asset_type="Individual Stock",
        )

    pre_avg_price = 10.00 / 0.0406154
    post_shares = 0.0406154 * 8.0
    post_avg_price = pre_avg_price / 8.0

    holdings_pages = [
        _notion_holding_page(
            page_id="pg-sndk",
            ticker="SNDK",
            asset_type="Individual Stock",
            status="Active",
            shares=0.0406154,
            avg_price=round(pre_avg_price, 4),
            cost_usd=10.00,
            current_price=35.0,
            value_usd=1.42,
            value_thb=48.0,
        )
    ]

    recorded_writes: list[tuple[str, str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.method == "PATCH":
            body = json.loads(request.content.decode("utf-8"))
            recorded_writes.append((request.method, request.url.path, body))
            return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    def _fake_splits_fetcher(ticker: str, *, since_date: str | None = None) -> list[StockSplitEvent]:
        if ticker == "SNDK" and since_date == "2026-10-15":
            return [StockSplitEvent(ticker="SNDK", yahoo_ticker="SNDK", split_date="2026-11-20", ratio=8.0)]
        return []

    refresh_calls: list[dict[str, Any]] = []

    def _fake_refresher(_cfg: Any, **kwargs: Any) -> None:
        refresh_calls.append(kwargs)

    # 1. Dry-run: computes 0.3249232 shares & new avg price, but makes ZERO SQLite/Notion writes or price refresh
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http_dry, sleep_fn=lambda _: None) as notion:
        dry_res = run_sync_splits(
            cfg,
            dry_run=True,
            notion_client=notion,
            splits_fetcher=_fake_splits_fetcher,
            price_refresher=_fake_refresher,
        )

    assert recorded_writes == []
    assert refresh_calls == []
    assert dry_res.price_refresh_triggered is False
    assert dry_res.tickers_checked == 1
    assert len(dry_res.new_splits) == 1
    assert dry_res.new_splits[0].new_shares == pytest.approx(post_shares)
    assert dry_res.new_splits[0].new_avg_price_usd == pytest.approx(post_avg_price)
    assert dry_res.notion_updated_count == 1

    # Verify SQLite was NOT modified during --dry-run
    with Ledger(cfg.db_path) as ledger:
        assert ledger.get_splits("SNDK") == []
        h_before = ledger.get_holding("SNDK")
        assert h_before is not None
        assert h_before.current_shares == pytest.approx(0.0406154)

    # 2. Live run: saves stock_splits, updates SQLite holding, PATCHes Current Shares + Avg Price USD,
    #    and auto-triggers live price + KPI refresh with force=True!
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http_live, sleep_fn=lambda _: None) as notion:
        live_res = run_sync_splits(
            cfg,
            dry_run=False,
            notion_client=notion,
            splits_fetcher=_fake_splits_fetcher,
            price_refresher=_fake_refresher,
        )

    assert len(live_res.new_splits) == 1
    assert live_res.notion_updated_count == 1
    assert live_res.price_refresh_triggered is True
    assert len(refresh_calls) == 1
    assert refresh_calls[0]["force"] is True
    assert refresh_calls[0]["dry_run"] is False

    assert len(recorded_writes) == 1
    method, path, body = recorded_writes[0]
    assert method == "PATCH"
    assert path == "/v1/pages/pg-sndk"
    props = body["properties"]
    assert set(props.keys()) == {"Current Shares", "Avg Price USD"}
    assert props["Current Shares"]["number"] == pytest.approx(0.3249232)
    assert props["Avg Price USD"]["number"] == pytest.approx(round(post_avg_price, 4))
    assert "P/L ($)" not in props

    with Ledger(cfg.db_path) as ledger:
        assert len(ledger.get_splits("SNDK")) == 1
        h_after = ledger.get_holding("SNDK")
        assert h_after is not None
        assert h_after.current_shares == pytest.approx(0.3249232)
        assert h_after.cost_usd == pytest.approx(10.00)
        assert h_after.cost_thb == pytest.approx(340.00)

    # 3. Re-running live split sync is a clean no-op (already recorded in stock_splits) -> no refresh
    recorded_writes.clear()
    refresh_calls.clear()
    http_again = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http_again, sleep_fn=lambda _: None) as notion:
        again_res = run_sync_splits(
            cfg,
            dry_run=False,
            notion_client=notion,
            splits_fetcher=_fake_splits_fetcher,
            price_refresher=_fake_refresher,
        )
    assert again_res.new_splits == []
    assert again_res.notion_updated_count == 0
    assert again_res.price_refresh_triggered is False
    assert refresh_calls == []
    assert recorded_writes == []

    summary = format_split_sync_summary(live_res)
    assert "SNDK" in summary
    assert "0.3249232" in summary


# ---------------------------------------------------------------------------
# 6. v2.0 Tests: Cash FX live update, Closed->Active re-buy, FX fallback + KPI #4 warning,
#    summary.json output, and auto price refresh after sync_trades
# ---------------------------------------------------------------------------


def test_sync_prices_live_updates_active_cash_fx_without_querying_yfinance(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    holdings_pages = [
        _notion_holding_page(
            page_id="pg-cash",
            ticker="USD-CASH",
            asset_type="Cash",
            status="Active",
            shares=306.14,
            current_price=1.0,
            cost_usd=306.14,
            value_usd=306.14,
            value_thb=10000.0,  # Stale FX -> must update to 306.14 * 34.50 = 10561.83
            pl_pct=0.0,
        )
    ]
    kpi_pages = [
        _notion_kpi_page(1, "kpi-1", "Total Value (USD)", "$0.00", "Cost $0.00"),
        _notion_kpi_page(2, "kpi-2", "Total Value (THB)", "฿0", "FX 0.00 THB/USD"),
        _notion_kpi_page(3, "kpi-3", "Unrealized P/L", "+$0.00 (+0.00%)", "+฿0 · 0 active holdings"),
        _notion_kpi_page(4, "kpi-4", "Sync Status", "Offline", "Today +$0.00 (+0.00%)"),
    ]

    fetched_tickers: list[str] = []
    recorded_writes: list[tuple[str, str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.url.path == "/v1/databases/db-kpi/query":
            return httpx.Response(200, json={"results": kpi_pages, "has_more": False})
        body = json.loads(request.content.decode("utf-8"))
        recorded_writes.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})

    def _fake_fetcher(tickers: Any) -> MarketSnapshot:
        fetched_tickers.extend(list(tickers))
        return MarketSnapshot(usd_thb=34.50, quotes={})

    fixed_now = datetime(2026, 11, 27, 22, 45, 0, tzinfo=ICT_TZ)
    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http, sleep_fn=lambda _: None) as notion:
        res = run_sync_prices(
            cfg,
            dry_run=False,
            force=True,
            notion_client=notion,
            market_fetcher=_fake_fetcher,
            now_ict=fixed_now,
        )

    # USD-CASH must NOT be sent to yfinance
    assert fetched_tickers == []
    assert res.updated_count == 1
    cash_patch = next(body["properties"] for _, path, body in recorded_writes if path == "/v1/pages/pg-cash")
    assert cash_patch["Value (฿)"]["number"] == pytest.approx(round(306.14 * 34.50, 2))
    assert "P/L ($)" not in cash_patch

    # Also verify summary.json was written on live run
    summary_file = tmp_path / "summary.json"
    assert summary_file.exists()
    summary_data = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary_data["usd_thb"] == pytest.approx(34.50)
    assert summary_data["total_value_usd"] == pytest.approx(306.14)
    assert summary_data["synced_at_ict"] == "2026-11-27T22:45:00+07:00"
    assert summary_data["active_holdings"][0]["ticker"] == "USD-CASH"


def test_fx_cache_fallback_warning_and_kpi_card_4_warning_indicator(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    # 1. Direct market_data fallback test: USDTHB=X missing -> uses fallback_usd_thb + WARNING
    def _download_missing_fx(**_kwargs: Any) -> pd.DataFrame:
        columns = pd.MultiIndex.from_tuples([("SCHG", "Close")])
        return pd.DataFrame([[34.0], [35.0]], columns=columns)

    with caplog.at_level(logging.WARNING, logger="src.market_data"):
        snap = fetch_market_data(
            ["SCHG"],
            downloader=_download_missing_fx,
            fallback_usd_thb=33.85,
        )
    assert snap.usd_thb == pytest.approx(33.85)
    assert snap.used_fallback_fx is True
    assert any("cached USD/THB" in rec.message for rec in caplog.records)

    # 2. End-to-end sync_prices: first caches live FX in SQLite, then falls back & flags KPI Card #4
    cfg = _make_config(tmp_path)
    with Ledger(cfg.db_path, include_fees_in_cost=True) as ledger:
        ledger.set_cached_usd_thb(33.85)

    holdings_pages = [
        _notion_holding_page(
            page_id="pg-schg",
            ticker="SCHG",
            asset_type="Equity ETF",
            status="Active",
            shares=10.0,
            cost_usd=300.0,
            current_price=35.0,
            value_usd=350.0,
            value_thb=round(350.0 * 33.85, 2),
            pl_pct=round(50.0 / 300.0, 6),
            daily_pct=0.0,
        )
    ]
    kpi_pages = [
        _notion_kpi_page(1, "kpi-1", "Total Value (USD)", "$350.00", "Cost $300.00"),
        _notion_kpi_page(2, "kpi-2", "Total Value (THB)", "฿11,848", "FX 33.85 THB/USD"),
        _notion_kpi_page(3, "kpi-3", "Unrealized P/L", "+$50.00 (+16.67%)", "+฿1,692 · 1 active holdings"),
        _notion_kpi_page(4, "kpi-4", "Sync Status", "Live · 21:00 ICT", "Today +$0.00 (+0.00%)"),
    ]
    recorded_writes: list[tuple[str, str, dict[str, Any]]] = []
    seen_fallback: list[float | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.url.path == "/v1/databases/db-kpi/query":
            return httpx.Response(200, json={"results": kpi_pages, "has_more": False})
        body = json.loads(request.content.decode("utf-8"))
        recorded_writes.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})

    def _fallback_market_fetcher(
        tickers: Any,
        *,
        fallback_usd_thb: float | None = None,
    ) -> MarketSnapshot:
        seen_fallback.append(fallback_usd_thb)
        assert fallback_usd_thb is not None
        return MarketSnapshot(
            usd_thb=fallback_usd_thb,
            quotes={"SCHG": Quote("SCHG", "SCHG", price_usd=35.0, prev_close_usd=35.0, daily_change_pct=0.0)},
            used_fallback_fx=True,
        )

    fixed_now = datetime(2026, 11, 27, 22, 45, 0, tzinfo=ICT_TZ)
    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http, sleep_fn=lambda _: None) as notion:
        res = run_sync_prices(
            cfg,
            dry_run=False,
            force=False,  # Even without --force and 0 holdings changed, fallback warning MUST update KPI #4
            notion_client=notion,
            market_fetcher=_fallback_market_fetcher,
            now_ict=fixed_now,
        )

    assert seen_fallback == [pytest.approx(33.85)]
    assert res.used_fallback_fx is True
    kpi4_patch = next(body["properties"] for _, path, body in recorded_writes if path == "/v1/pages/kpi-4")
    detail_text = kpi4_patch["Detail"]["rich_text"][0]["text"]["content"]
    assert "⚠️ Check cron.log" in detail_text


def test_rebuy_previously_closed_ticker_reactivates_existing_notion_row_without_duplicate(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    with Ledger(cfg.db_path, include_fees_in_cost=True) as ledger:
        # 1. BUY 5 NVDA -> 2. 100% SELL 5 NVDA (Closed) -> 3. BUY 2 NVDA again (Active!)
        ledger.record_trade(
            TradeRecord(
                order_id="1001",
                ticker="NVDA",
                trade_date="2026-01-10",
                trade_type="BUY",
                shares=5.0,
                price_usd=120.0,
                gross_usd=600.0,
                fee_usd=0.0,
                total_usd=600.0,
                gross_thb=20400.0,
                total_thb=20400.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )
        ledger.record_trade(
            TradeRecord(
                order_id="1002",
                ticker="NVDA",
                trade_date="2026-02-10",
                trade_type="SELL",
                shares=5.0,
                price_usd=140.0,
                gross_usd=700.0,
                fee_usd=0.0,
                total_usd=700.0,
                gross_thb=23800.0,
                total_thb=23800.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )
        assert ledger.get_holding("NVDA").status == "Closed"  # type: ignore[union-attr]

        ledger.record_trade(
            TradeRecord(
                order_id="1003",
                ticker="NVDA",
                trade_date="2026-03-10",
                trade_type="BUY",
                shares=2.0,
                price_usd=130.0,
                gross_usd=260.0,
                fee_usd=0.0,
                total_usd=260.0,
                gross_thb=8840.0,
                total_thb=8840.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )
        nvda_holding = ledger.get_holding("NVDA")
        assert nvda_holding is not None
        assert nvda_holding.status == "Active"
        assert nvda_holding.current_shares == pytest.approx(2.0)
        assert nvda_holding.realized_pl_usd == pytest.approx(100.0)

        # Existing Notion row is currently Closed with 0 shares (from the earlier exit)
        existing_holdings = [
            _notion_holding_page(
                page_id="pg-nvda-existing",
                ticker="NVDA",
                asset_type="Individual Stock",
                status="Closed",
                shares=0.0,
                avg_price=0.0,
                cost_usd=0.0,
            )
        ]
        writes: list[tuple[str, str, dict[str, Any]]] = []
        trade_seq = {"n": 0}

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/databases/db-holdings/query":
                return httpx.Response(200, json={"results": existing_holdings, "has_more": False})
            if request.url.path == "/v1/databases/db-trades/query":
                return httpx.Response(200, json={"results": [], "has_more": False})
            body = json.loads(request.content.decode("utf-8"))
            writes.append((request.method, request.url.path, body))
            trade_seq["n"] += 1
            return httpx.Response(200, json={"id": f"tr-{trade_seq['n']}"})

        http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
        with NotionSyncClient("ntn_secret", client=http, sleep_fn=lambda _: None) as notion:
            stats = sync_ledger_to_notion(ledger, cfg, notion, dry_run=False)

        # Must PATCH existing pg-nvda-existing back to Active, with ZERO new holdings created!
        assert stats.holdings_created == 0
        assert stats.holdings_updated == 1
        holding_posts = [
            b for m, p, b in writes if m == "POST" and p == "/v1/pages" and b["parent"]["database_id"] == "db-holdings"
        ]
        assert holding_posts == []

        nvda_patch = next(b["properties"] for m, p, b in writes if m == "PATCH" and p == "/v1/pages/pg-nvda-existing")
        assert nvda_patch["Status"]["select"]["name"] == "Active"
        assert nvda_patch["Current Shares"]["number"] == pytest.approx(2.0)
        assert nvda_patch["Avg Price USD"]["number"] == pytest.approx(130.0)
        assert nvda_patch["Cost ($)"]["number"] == pytest.approx(260.0)
        # Internal SQLite-only accounting fields must NEVER leak into Notion payload
        assert "realized_pl_usd" not in nvda_patch
        assert "Cost (฿)" not in nvda_patch


def test_sync_trades_auto_refreshes_prices_on_live_notion_sync_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from email.message import EmailMessage

    from src.gmail_client import GmailClient
    from src.sync_trades import run_sync_trades

    cfg = _make_config(tmp_path)
    cfg = Config(
        db_path=cfg.db_path,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_trades_db_id="db-trades",
        notion_history_db_id="db-history",
        notion_kpi_db_id="db-kpi",
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
    )

    msg = EmailMessage()
    msg["From"] = "no-reply@dime.co.th"
    msg["To"] = "investor@gmail.com"
    msg["Message-ID"] = "<msg-auto-refresh@dime.co.th>"
    msg["Date"] = "Tue, 17 Nov 2026 10:00:00 +0700"
    msg["Subject"] = "KKP Dime! Confirmation Note - 17/11/2026"
    msg.set_content("Trade confirmation")
    msg.add_attachment(b"PDF_ONE", maintype="application", subtype="pdf", filename="trade.pdf")
    raw_bytes = msg.as_bytes()

    class _MiniIMAP:
        def login(self, u: str, p: str) -> tuple[str, list[bytes]]:
            return ("OK", [b"ok"])

        def select(self, m: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
            return ("OK", [b"1"])

        def search(self, _c: str | None, *_k: str) -> tuple[str, list[bytes]]:
            return ("OK", [b"1"])

        def fetch(self, _n: bytes, parts: str) -> tuple[str, list[Any]]:
            if "HEADER.FIELDS" in parts:
                hdr = raw_bytes.split(b"\r\n\r\n", 1)[0]
                return ("OK", [(b"1 (BODY[HEADER.FIELDS])", hdr), b")"])
            return ("OK", [(b"1 (RFC822)", raw_bytes), b")"])

        def logout(self) -> tuple[str, list[bytes]]:
            return ("BYE", [b"bye"])

    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_text",
        lambda _data, password=None: (
            "Order History\n"
            "013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05\n"
            "[ARCX] 4,952.24 8.10 0.00 4,960.33\n"
        ),
    )

    existing_holdings = [
        _notion_holding_page(
            page_id="pg-schg",
            ticker="SCHG",
            asset_type="Equity ETF",
            status="Active",
            shares=0.0,
            avg_price=0.0,
            cost_usd=0.0,
        )
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": existing_holdings, "has_more": False})
        if request.url.path == "/v1/databases/db-trades/query":
            return httpx.Response(200, json={"results": [], "has_more": False})
        return httpx.Response(200, json={"id": "pg-created-1"})

    refresh_calls: list[dict[str, Any]] = []

    def _fake_refresher(_cfg: Any, **kwargs: Any) -> None:
        refresh_calls.append(kwargs)

    # 1. Dry-run -> MUST NOT trigger price refresh
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: _MiniIMAP()) as gmail,
        NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion,
    ):
        r_dry = run_sync_trades(
            cfg,
            dry_run=True,
            sync_notion=True,
            gmail_client=gmail,
            notion_client=notion,
            price_refresher=_fake_refresher,
        )
    assert r_dry.price_refresh_triggered is False
    assert refresh_calls == []

    # 2. Live run with >= 1 synced trade -> MUST auto-trigger price refresh with force=True
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: _MiniIMAP()) as gmail,
        NotionSyncClient("ntn_test", client=http_live, sleep_fn=lambda _: None) as notion,
    ):
        r_live = run_sync_trades(
            cfg,
            dry_run=False,
            sync_notion=True,
            gmail_client=gmail,
            notion_client=notion,
            price_refresher=_fake_refresher,
        )
    assert r_live.price_refresh_triggered is True
    assert len(refresh_calls) == 1
    assert refresh_calls[0]["force"] is True
    assert refresh_calls[0]["dry_run"] is False


def test_kpi_card_4_appends_warning_on_live_sync_error(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    holdings_pages = [
        _notion_holding_page(
            page_id="pg-schg",
            ticker="SCHG",
            asset_type="Equity ETF",
            status="Active",
            shares=10.0,
            cost_usd=300.0,
            current_price=30.0,
            value_usd=300.0,
            value_thb=10000.0,
        )
    ]
    kpi_pages = [
        _notion_kpi_page(1, "kpi-1", "Total Value (USD)", "$300.00", "Cost $300.00"),
        _notion_kpi_page(2, "kpi-2", "Total Value (THB)", "฿10,000", "FX 33.70 THB/USD"),
        _notion_kpi_page(3, "kpi-3", "Unrealized P/L", "+$0.00 (+0.00%)", "+฿0 · 1 active holdings"),
        _notion_kpi_page(4, "kpi-4", "Sync Status", "Live · 21:00 ICT", "Today +$0.00 (+0.00%)"),
    ]
    kpi4_patches: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.url.path == "/v1/databases/db-kpi/query":
            return httpx.Response(200, json={"results": kpi_pages, "has_more": False})
        if request.url.path == "/v1/pages/pg-schg":
            return httpx.Response(500, json={"message": "Internal Notion error"})
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/v1/pages/kpi-4":
            kpi4_patches.append(body["properties"])
        return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})

    fixed_now = datetime(2026, 11, 27, 22, 45, 0, tzinfo=ICT_TZ)
    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_secret", client=http, sleep_fn=lambda _: None) as notion:
        res = run_sync_prices(
            cfg,
            dry_run=False,
            force=True,
            notion_client=notion,
            market_fetcher=lambda _t: MarketSnapshot(
                usd_thb=33.70,
                quotes={"SCHG": Quote("SCHG", "SCHG", price_usd=35.0, prev_close_usd=34.0, daily_change_pct=0.0294)},
            ),
            now_ict=fixed_now,
        )

    assert len(res.errors) == 1
    assert len(kpi4_patches) == 1
    detail_text = kpi4_patches[0]["Detail"]["rich_text"][0]["text"]["content"]
    assert "⚠️ Check cron.log" in detail_text



