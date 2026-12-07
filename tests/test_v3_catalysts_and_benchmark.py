"""Unit tests for v3.0: Catalysts Calendar + VOO Benchmark & Alpha (100% local & mocked)."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from src.config import Config, load_config
from src.ledger import Ledger
from src.macro_fetcher import (
    BEA_SCHEDULE_URL,
    DEFAULT_MACRO_CALENDAR_PATH,
    OMB_SCHEDULE_URL,
    BLS_CPI_URL,
    BLS_NFP_URL,
    BOT_MPC_URL,
    FED_FOMC_URL,
    FRED_RELEASE_DATES_URL,
    FRED_CPI_RELEASE_ID,
    FRED_NFP_RELEASE_ID,
    FRED_PCE_RELEASE_ID,
    compute_quadruple_witching,
    parse_bot_mpc_html,
    fetch_macro_events,
    format_macro_event_datetime,
    parse_bls_cpi_html,
    parse_fed_fomc_html,
    parse_fred_cpi_json,
)
from src.market_data import MarketSnapshot, Quote, TickerCalendar, fetch_ticker_calendar
from src.notion_sync import (
    NotionSyncClient,
    diff_notion_properties,
    normalize_notion_icon,
    parse_holding_page,
    prop_date,
)
from src.sync_catalysts import (
    format_catalysts_summary,
    load_macro_catalysts,
    run_sync_catalysts,
)
from src.sync_history import format_history_summary, run_sync_history


def _notion_holding_page(
    *,
    page_id: str,
    ticker: str,
    asset_type: str,
    status: str = "Active",
    shares: float = 10.0,
    cost_usd: float = 1000.0,
    value_usd: float = 1050.0,
    value_thb: float = 35700.0,
    icon: dict[str, Any] | None = None,
) -> dict[str, Any]:
    page: dict[str, Any] = {
        "id": page_id,
        "properties": {
            "Ticker": {"type": "title", "title": [{"plain_text": ticker}]},
            "Asset Type": {"type": "select", "select": {"name": asset_type}},
            "Status": {"type": "select", "select": {"name": status}},
            "Current Shares": {"type": "number", "number": shares},
            "Avg Price USD": {"type": "number", "number": cost_usd / shares if shares else 0.0},
            "Cost ($)": {"type": "number", "number": cost_usd},
            "Current Price USD": {"type": "number", "number": value_usd / shares if shares else 0.0},
            "Value ($)": {"type": "number", "number": value_usd},
            "Value (฿)": {"type": "number", "number": value_thb},
        },
    }
    if icon is not None:
        page["icon"] = icon
    return page


# ---------------------------------------------------------------------------
# 1. Config: optional NOTION_CATALYSTS_DB_ID
# ---------------------------------------------------------------------------


def test_config_loads_optional_notion_catalysts_db_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NOTION_CATALYSTS_DB_ID", raising=False)
    cfg_default = load_config(load_dotenv_file=False)
    assert cfg_default.notion_catalysts_db_id == ""

    monkeypatch.setenv("NOTION_CATALYSTS_DB_ID", "42706c84a47e8138b188df261bd7273b")
    cfg_set = load_config(load_dotenv_file=False)
    assert cfg_set.notion_catalysts_db_id == "42706c84a47e8138b188df261bd7273b"


# ---------------------------------------------------------------------------
# 2. VOO Benchmark & Alpha indexing in sync_history.py
# ---------------------------------------------------------------------------


def test_sync_history_voo_benchmark_and_alpha_indexing_persists_baseline_across_days(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "portfolio.db"
    cfg = Config(
        db_path=db_file,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_history_db_id="db-history",
    )

    # Holdings do NOT include VOO — sync_history must still fetch VOO automatically!
    holdings_pages = [
        _notion_holding_page(
            page_id="pg-schg",
            ticker="SCHG",
            asset_type="Equity ETF",
            status="Active",
            shares=10.0,
            cost_usd=1000.0,
        )
    ]

    history_pages: list[dict[str, Any]] = []
    writes: list[tuple[str, str, dict[str, Any]]] = []
    fetched_tickers_log: list[list[str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.method == "POST" and request.url.path == "/v1/databases/db-history/query":
            body = json.loads(request.content.decode("utf-8"))
            filt = body.get("filter")
            if filt and filt.get("property") == "Snapshot":
                target_snap = filt["title"]["equals"]
                matched = [
                    p
                    for p in history_pages
                    if p["properties"]["Snapshot"]["title"][0]["plain_text"] == target_snap
                ]
                return httpx.Response(200, json={"results": matched, "has_more": False})
            return httpx.Response(200, json={"results": history_pages, "has_more": False})
        if request.method in {"POST", "PATCH"}:
            body = json.loads(request.content.decode("utf-8"))
            writes.append((request.method, request.url.path, body))
            return httpx.Response(200, json={"id": f"hist-{len(writes)}"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    # Day 1 (2026-11-28): SCHG = $105 (value $1,050 on $1,000 cost -> P/L % = +5.0%), VOO = $669.79
    def _day1_fetcher(tickers: Any, **_kw: Any) -> MarketSnapshot:
        fetched_tickers_log.append(list(tickers))
        return MarketSnapshot(
            usd_thb=34.0,
            quotes={
                "SCHG": Quote("SCHG", "SCHG", price_usd=105.0, prev_close_usd=104.0, daily_change_pct=0.0096),
                "VOO": Quote("VOO", "VOO", price_usd=669.79, prev_close_usd=668.0, daily_change_pct=0.0027),
            },
        )

    # 1a. Dry-run on Day 1: computes 0.00% baseline curves, zero Notion writes, zero SQLite writes
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion:
        r_dry = run_sync_history(
            cfg,
            dry_run=True,
            snapshot_date="2026-11-28",
            notion_client=notion,
            market_fetcher=_day1_fetcher,
        )
    assert fetched_tickers_log[-1] == ["SCHG", "VOO"]
    assert r_dry.action == "WOULD_CREATE"
    assert r_dry.pl_pct == pytest.approx(0.05)
    assert r_dry.portfolio_base_pl_pct == pytest.approx(0.05)
    assert r_dry.portfolio_return_pct == pytest.approx(0.0)
    assert r_dry.voo_price == pytest.approx(669.79)
    assert r_dry.voo_base_price == pytest.approx(669.79)
    assert r_dry.voo_return_pct == pytest.approx(0.0)
    assert r_dry.alpha_vs_voo_pct == pytest.approx(0.0)
    assert writes == []
    assert not db_file.exists()

    # 1b. Live run on Day 1: persists voo_base_price=669.79 & portfolio_base_pl_pct=0.05 in SQLite app_state
    http_day1 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_day1, sleep_fn=lambda _: None) as notion:
        r_day1 = run_sync_history(
            cfg,
            dry_run=False,
            snapshot_date="2026-11-28",
            notion_client=notion,
            market_fetcher=_day1_fetcher,
        )
    assert r_day1.action == "CREATED"
    assert len(writes) == 1
    p1 = writes[0][2]["properties"]
    assert p1["Portfolio Return %"]["number"] == pytest.approx(0.0)
    assert p1["VOO Price"]["number"] == pytest.approx(669.79)
    assert p1["VOO Return %"]["number"] == pytest.approx(0.0)
    assert p1["Alpha vs VOO %"]["number"] == pytest.approx(0.0)

    with Ledger(db_file) as ledger:
        assert ledger.get_voo_base_price() == pytest.approx(669.79)
        assert ledger.get_portfolio_base_pl_pct() == pytest.approx(0.05)

    # Day 2 (2026-11-29):
    # SCHG = $110.25 -> value $1,102.50 on $1,000 cost -> current_pl_pct = +10.25% (0.1025)
    # portfolio_return_pct = (1 + 0.1025) / (1 + 0.05) - 1 = 0.05 (+5.00%)
    # VOO = 669.79 * 1.025 = 686.53475 -> voo_return_pct = +0.025 (+2.50%)
    # alpha_vs_voo_pct = 0.05 - 0.025 = +0.025 (+2.50%)
    def _day2_fetcher(tickers: Any, **_kw: Any) -> MarketSnapshot:
        fetched_tickers_log.append(list(tickers))
        return MarketSnapshot(
            usd_thb=34.1,
            quotes={
                "SCHG": Quote("SCHG", "SCHG", price_usd=110.25, prev_close_usd=105.0, daily_change_pct=0.05),
                "VOO": Quote("VOO", "VOO", price_usd=686.53475, prev_close_usd=669.79, daily_change_pct=0.025),
            },
        )

    writes.clear()
    http_day2 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_day2, sleep_fn=lambda _: None) as notion:
        r_day2 = run_sync_history(
            cfg,
            dry_run=False,
            snapshot_date="2026-11-29",
            notion_client=notion,
            market_fetcher=_day2_fetcher,
        )
    assert r_day2.action == "CREATED"
    assert r_day2.portfolio_return_pct == pytest.approx(0.05)
    assert r_day2.voo_return_pct == pytest.approx(0.025)
    assert r_day2.alpha_vs_voo_pct == pytest.approx(0.025)
    assert len(writes) == 1
    p2 = writes[0][2]["properties"]
    assert p2["Portfolio Return %"]["number"] == pytest.approx(0.05)
    assert p2["VOO Price"]["number"] == pytest.approx(686.53)  # rounded to 2 decimals
    assert p2["VOO Return %"]["number"] == pytest.approx(0.025)
    assert p2["Alpha vs VOO %"]["number"] == pytest.approx(0.025)

    summary_text = format_history_summary(r_day2)
    assert "VOO:" in summary_text
    assert "Alpha vs VOO: +2.50%" in summary_text


def test_sync_history_adopts_earliest_notion_snapshot_baseline_when_sqlite_unset(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "fresh.db"
    cfg = Config(
        db_path=db_file,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_history_db_id="db-history",
    )

    holdings_pages = [
        _notion_holding_page(
            page_id="pg-voo",
            ticker="VOO",
            asset_type="Equity ETF",
            status="Active",
            shares=2.0,
            cost_usd=1000.0,
        )
    ]
    # Earlier Notion row already has VOO Price = 600.00 and P/L % = 0.20 (+20%)
    existing_history = [
        {
            "id": "hist-2026-11-01",
            "properties": {
                "Snapshot": {"type": "title", "title": [{"plain_text": "2026-11-01"}]},
                "Date": {"type": "date", "date": {"start": "2026-11-01"}},
                "P/L %": {"type": "number", "number": 0.20},
                "VOO Price": {"type": "number", "number": 600.0},
            },
        }
    ]
    writes: list[dict[str, Any]] = []
    seen_tickers: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.url.path == "/v1/databases/db-history/query":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("filter"):
                return httpx.Response(200, json={"results": [], "has_more": False})
            return httpx.Response(200, json={"results": existing_history, "has_more": False})
        if request.method == "POST" and request.url.path == "/v1/pages":
            writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "hist-new"})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    # Today VOO = $660 (+10% vs $600 base). Holding value = 2 * 660 = $1,320 on $1,000 cost -> P/L % = 0.32
    # Portfolio Return % = (1 + 0.32) / (1 + 0.20) - 1 = 1.32 / 1.20 - 1 = 0.10 (+10%)
    # Alpha = 0.10 - 0.10 = 0.0
    def _fetcher(tickers: Any, **_kw: Any) -> MarketSnapshot:
        seen_tickers.extend(list(tickers))
        return MarketSnapshot(
            usd_thb=34.0,
            quotes={"VOO": Quote("VOO", "VOO", price_usd=660.0, prev_close_usd=650.0, daily_change_pct=0.015)},
        )

    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http, sleep_fn=lambda _: None) as notion:
        res = run_sync_history(
            cfg,
            dry_run=False,
            snapshot_date="2026-11-28",
            notion_client=notion,
            market_fetcher=_fetcher,
        )

    # VOO already in holdings -> deduplicated, not fetched twice!
    assert seen_tickers == ["VOO"]
    assert res.voo_base_price == pytest.approx(600.0)
    assert res.portfolio_base_pl_pct == pytest.approx(0.20)
    assert res.voo_return_pct == pytest.approx(0.10)
    assert res.portfolio_return_pct == pytest.approx(0.10)
    assert res.alpha_vs_voo_pct == pytest.approx(0.0)

    with Ledger(db_file) as ledger:
        assert ledger.get_voo_base_price() == pytest.approx(600.0)
        assert ledger.get_portfolio_base_pl_pct() == pytest.approx(0.20)


# ---------------------------------------------------------------------------
# 3. yfinance .calendar extraction (dict, DataFrame, graceful failure)
# ---------------------------------------------------------------------------


def test_fetch_ticker_calendar_handles_dict_dataframe_and_graceful_failure() -> None:
    seen_symbols: list[str] = []

    class _DictTicker:
        def __init__(self, sym: str) -> None:
            seen_symbols.append(sym)
            self.calendar = {
                "Earnings Date": [date(2027, 2, 26), date(2027, 3, 2)],
                "Ex-Dividend Date": datetime(2026, 12, 1, 0, 0),
                "Dividend Date": date(2026, 12, 15),
                "Earnings Average": 0.85,
                "Revenue Average": 38_200_000_000,
            }

    cal = fetch_ticker_calendar("BRK.B", ticker_factory=_DictTicker)
    assert seen_symbols == ["BRK-B"]
    assert cal is not None
    assert cal.ticker == "BRK.B"
    assert cal.yahoo_ticker == "BRK-B"
    assert cal.earnings_dates == (date(2027, 2, 26), date(2027, 3, 2))
    assert cal.ex_dividend_date == date(2026, 12, 1)
    assert cal.dividend_date == date(2026, 12, 15)
    assert cal.eps_estimate == pytest.approx(0.85)
    assert cal.revenue_estimate == pytest.approx(38_200_000_000)

    # Older DataFrame format
    class _DfTicker:
        def __init__(self, sym: str) -> None:
            self.calendar = pd.DataFrame(
                {0: [pd.Timestamp("2026-12-05"), pd.Timestamp("2026-12-01")]},
                index=["Earnings Date", "Ex-Dividend Date"],
            )

    cal_df = fetch_ticker_calendar("NVDA", ticker_factory=_DfTicker)
    assert cal_df is not None
    assert cal_df.earnings_dates == (date(2026, 12, 5),)
    assert cal_df.ex_dividend_date == date(2026, 12, 1)

    # Missing / empty calendar -> None
    class _EmptyTicker:
        def __init__(self, sym: str) -> None:
            self.calendar = {}

    assert fetch_ticker_calendar("SGOV", ticker_factory=_EmptyTicker) is None

    # Exception raised by yfinance -> graceful None (never raises)
    class _BoomTicker:
        def __init__(self, sym: str) -> None:
            pass

        @property
        def calendar(self) -> Any:
            raise RuntimeError("Yahoo 404")

    assert fetch_ticker_calendar("BAD", ticker_factory=_BoomTicker) is None


# ---------------------------------------------------------------------------
# 4. Macro Calendar JSON & Window Filtering
# ---------------------------------------------------------------------------


def test_macro_calendar_json_structure_and_window_filtering() -> None:
    raw = json.loads(DEFAULT_MACRO_CALENDAR_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, list) and len(raw) >= 20

    keys = {entry["event_key"] for entry in raw}
    assert "MACRO:FOMC:2026-12-09" in keys
    assert any(k.startswith("MACRO:CPI:2026-") for k in keys)
    assert any(k.startswith("MACRO:FOMC:2027-") for k in keys)
    assert any(k.startswith("MACRO:CPI:2027-") for k in keys)

    for entry in raw:
        assert set(entry.keys()) == {"date", "event", "details", "event_key"}
        date.fromisoformat(entry["date"])  # valid ISO date

    # Window [2026-12-01, 2026-12-31] should include Dec 2026 FOMC (Dec 9) and CPI (Dec 10) from JSON, plus computed Quadruple Witching
    dec_items = load_macro_catalysts(start_date=date(2026, 12, 1), end_date=date(2026, 12, 31), use_live=False)
    assert [i.event_key for i in dec_items] == [
        "MACRO:FOMC:2026-12-09",
        "MACRO:CPI:2026-12-10",
        "MACRO:QUAD_WITCH:2026-12-18",
    ]
    assert all(i.event_type == "Macro" and i.holding_page_id is None for i in dec_items)


# ---------------------------------------------------------------------------
# 5. sync_catalysts.py: filtering, polite delay, graceful errors, idempotent upserts
# ---------------------------------------------------------------------------


def test_sync_catalysts_end_to_end_filtering_error_isolation_and_idempotent_upserts(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = Config(
        db_path=tmp_path / "portfolio.db",
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_catalysts_db_id="db-catalysts",
    )

    holdings_pages = [
        # Active Individual Stock -> Earnings + Ex-Div
        _notion_holding_page(page_id="pg-nvda", ticker="NVDA", asset_type="Individual Stock", status="Active"),
        # ETF categories are excluded from calendar queries
        _notion_holding_page(page_id="pg-jaaa", ticker="JAAA", asset_type="Bond / Cash ETF", status="Active"),
        _notion_holding_page(page_id="pg-etf", ticker="VOO", asset_type="Equity ETF", status="Active"),
        # A failed individual stock query must not abort the sync.
        _notion_holding_page(page_id="pg-boom", ticker="BOOM", asset_type="Individual Stock", status="Active"),
        # Ineligible rows -> MUST NOT be queried!
        _notion_holding_page(page_id="pg-closed", ticker="AAPL", asset_type="Individual Stock", status="Closed"),
        _notion_holding_page(page_id="pg-mf", ticker="KKP NDQ100-UH-E", asset_type="Mutual Fund", status="Active"),
        _notion_holding_page(page_id="pg-gold", ticker="MTS-GOLD", asset_type="Gold", status="Active"),
        _notion_holding_page(page_id="pg-cash", ticker="USD-CASH", asset_type="Cash", status="Active"),
    ]

    # Window: today=2026-11-28, days_ahead=30 -> [2026-11-28, 2026-12-28]
    # Macro events in window: MACRO:FOMC:2026-12-09, MACRO:CPI:2026-12-10
    calendars_by_ticker: dict[str, TickerCalendar] = {
        "NVDA": TickerCalendar(
            ticker="NVDA",
            yahoo_ticker="NVDA",
            earnings_dates=(date(2026, 12, 18),),
            ex_dividend_date=date(2026, 12, 4),
            dividend_date=date(2026, 12, 20),
            eps_estimate=0.85,
            revenue_estimate=38_200_000_000,
        ),
        "JAAA": TickerCalendar(
            ticker="JAAA",
            yahoo_ticker="JAAA",
            earnings_dates=(date(2026, 12, 15),),  # MUST be ignored because JAAA is an ETF
            ex_dividend_date=date(2026, 12, 1),
        ),
    }

    queried_tickers: list[str] = []
    sleep_delays: list[float] = []

    def _fake_cal_fetcher(ticker: str) -> TickerCalendar | None:
        queried_tickers.append(ticker)
        if ticker == "BOOM":
            raise RuntimeError("transient yahoo error")
        return calendars_by_ticker.get(ticker)

    existing_catalyst_pages: list[dict[str, Any]] = []
    writes: list[tuple[str, str, dict[str, Any]]] = []
    seq = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.method == "POST" and request.url.path == "/v1/databases/db-catalysts/query":
            return httpx.Response(200, json={"results": existing_catalyst_pages, "has_more": False})
        if request.method in {"POST", "PATCH"}:
            body = json.loads(request.content.decode("utf-8"))
            writes.append((request.method, request.url.path, body))
            seq["n"] += 1
            return httpx.Response(200, json={"id": f"cat-{seq['n']}"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    # 1. Dry-run: ZERO Notion writes, polite 0.5s delay between tickers, BOOM error logged & isolated
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion,
        caplog.at_level(logging.WARNING, logger="src.sync_catalysts"),
    ):
        dry_res = run_sync_catalysts(
            cfg,
            dry_run=True,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=_fake_cal_fetcher,
            sleep_fn=sleep_delays.append,
        )

    assert writes == []
    assert queried_tickers == ["BOOM", "NVDA"]  # sorted active individual stocks only
    assert sleep_delays == [0.5]
    assert dry_res.tickers_checked == 2
    assert dry_res.tickers_failed == 1
    assert any("BOOM" in rec.message for rec in caplog.records)
    assert dry_res.earnings_found == 1  # NVDA only (JAAA ETF earnings ignored)
    assert dry_res.exdiv_found == 1  # NVDA only
    assert dry_res.macro_found == 3  # FOMC, CPI, and Quadruple Witching
    assert dry_res.created_count == 5

    # 2. Live run: creates all 5 catalyst rows with exact Notion properties, relations & icons
    queried_tickers.clear()
    sleep_delays.clear()
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_live, sleep_fn=lambda _: None) as notion:
        live_res = run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=_fake_cal_fetcher,
            sleep_fn=sleep_delays.append,
        )

    assert live_res.created_count == 5
    assert live_res.updated_count == 0
    assert len(writes) == 5

    by_key = {
        body["properties"]["Event Key"]["rich_text"][0]["text"]["content"]: body["properties"]
        for method, path, body in writes
        if method == "POST" and path == "/v1/pages"
    }
    assert set(by_key.keys()) == {
        "MACRO:QUAD_WITCH:2026-12-18",
        "EXDIV:NVDA:2026-12-04",
        "MACRO:FOMC:2026-12-09",
        "MACRO:CPI:2026-12-10",
        "EARNINGS:NVDA:2026-12-18",
    }

    nvda_earn = by_key["EARNINGS:NVDA:2026-12-18"]
    assert nvda_earn["Event"]["title"][0]["text"]["content"] == "NVDA Earnings"
    assert nvda_earn["Date"]["date"]["start"] == "2026-12-18"
    assert nvda_earn["Type"]["select"]["name"] == "Earnings"
    assert nvda_earn["Ticker"]["relation"] == [{"id": "pg-nvda"}]
    assert "EPS Est: $0.85" in nvda_earn["Details"]["rich_text"][0]["text"]["content"]
    assert "Rev Est: $38.20B" in nvda_earn["Details"]["rich_text"][0]["text"]["content"]

    fomc = by_key["MACRO:FOMC:2026-12-09"]
    assert fomc["Event"]["title"][0]["text"]["content"] == "FOMC Rate Decision"
    assert fomc["Date"]["date"]["start"] == "2026-12-09T14:00:00-05:00"
    assert fomc["Type"]["select"]["name"] == "Macro"
    assert "Ticker" not in fomc  # Macro events have no holding relation

    cpi = by_key["MACRO:CPI:2026-12-10"]
    assert cpi["Date"]["date"]["start"] == "2026-12-10T08:30:00-05:00"

    # 3. Second live run with identical existing pages (including icons) -> 100% idempotent (0 writes)
    for idx, (_method, _path, body) in enumerate(writes, start=1):
        props = body["properties"]
        existing_catalyst_pages.append(
            {
                "id": f"cat-{idx}",
                "icon": body.get("icon"),
                "properties": {
                    "Event": {"type": "title", "title": [{"plain_text": props["Event"]["title"][0]["text"]["content"]}]},
                    "Date": {"type": "date", "date": {"start": props["Date"]["date"]["start"]}},
                    "Type": {"type": "select", "select": {"name": props["Type"]["select"]["name"]}},
                    "Details": {"type": "rich_text", "rich_text": [{"plain_text": props["Details"]["rich_text"][0]["text"]["content"]}]},
                    "Event Key": {"type": "rich_text", "rich_text": [{"plain_text": props["Event Key"]["rich_text"][0]["text"]["content"]}]},
                    **(
                        {"Ticker": {"type": "relation", "relation": props["Ticker"]["relation"]}}
                        if "Ticker" in props
                        else {}
                    ),
                },
            }
        )

    writes.clear()
    http_idem = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_idem, sleep_fn=lambda _: None) as notion:
        idem_res = run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=_fake_cal_fetcher,
            sleep_fn=lambda _: None,
        )

    assert idem_res.created_count == 0
    assert idem_res.updated_count == 0
    assert idem_res.unchanged_count == 5
    assert writes == []

    # 4. When EPS estimate changes for NVDA Earnings -> PATCHes ONLY that single page!
    calendars_by_ticker["NVDA"] = TickerCalendar(
        ticker="NVDA",
        yahoo_ticker="NVDA",
        earnings_dates=(date(2026, 12, 18),),
        ex_dividend_date=date(2026, 12, 4),
        dividend_date=date(2026, 12, 20),
        eps_estimate=0.92,
        revenue_estimate=39_500_000_000,
    )
    http_upd = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_upd, sleep_fn=lambda _: None) as notion:
        upd_res = run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=_fake_cal_fetcher,
            sleep_fn=lambda _: None,
        )

    assert upd_res.created_count == 0
    assert upd_res.updated_count == 1
    assert upd_res.unchanged_count == 4
    assert len(writes) == 1
    assert writes[0][0] == "PATCH"
    assert "EPS Est: $0.92" in writes[0][2]["properties"]["Details"]["rich_text"][0]["text"]["content"]
    assert "icon" not in writes[0][2]  # icon already matches, not re-sent

    summary = format_catalysts_summary(upd_res)
    assert "EARNINGS:NVDA:2026-12-18" in summary
    assert "MACRO:FOMC:2026-12-09" in summary


# ---------------------------------------------------------------------------
# 6. v3.1 Auto-Icons on Dime Catalysts & Icon Backfill on Existing Pages
# ---------------------------------------------------------------------------


def test_normalize_notion_icon_and_parse_holding_page_icons() -> None:
    ext = {"type": "external", "external": {"url": "https://example.com/favicon.png"}}
    assert normalize_notion_icon(ext) == ext
    assert normalize_notion_icon({"type": "external", "external": {"url": "  "}}) is None

    emo = {"type": "emoji", "emoji": "🚀"}
    assert normalize_notion_icon(emo) == emo
    assert normalize_notion_icon({"type": "emoji", "emoji": ""}) is None

    # Notion-hosted S3 file icons expire and MUST be ignored
    s3_file = {
        "type": "file",
        "file": {"url": "https://prod-files-secure.s3.us-west-2.amazonaws.com/expiring.png"},
    }
    assert normalize_notion_icon(s3_file) is None
    assert normalize_notion_icon(None) is None

    h_ext = parse_holding_page(
        _notion_holding_page(page_id="p1", ticker="NVDA", asset_type="Individual Stock", icon=ext)
    )
    assert h_ext.icon == ext

    h_file = parse_holding_page(
        _notion_holding_page(page_id="p2", ticker="AMD", asset_type="Individual Stock", icon=s3_file)
    )
    assert h_file.icon is None


def test_sync_catalysts_auto_icons_and_backfills_missing_or_changed_icons(
    tmp_path: Path,
) -> None:
    cfg = Config(
        db_path=tmp_path / "portfolio.db",
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_catalysts_db_id="db-catalysts",
    )

    nvda_icon = {
        "type": "external",
        "external": {"url": "https://www.google.com/s2/favicons?domain=nvidia.com&sz=128"},
    }
    jaaa_emoji_icon = {"type": "emoji", "emoji": "🏦"}
    expiring_file_icon = {
        "type": "file",
        "file": {"url": "https://s3.amazonaws.com/notion-temp/abc.png"},
    }

    holdings_pages = [
        _notion_holding_page(
            page_id="pg-nvda",
            ticker="NVDA",
            asset_type="Individual Stock",
            status="Active",
            icon=nvda_icon,
        ),
        _notion_holding_page(
            page_id="pg-amd",
            ticker="AMD",
            asset_type="Individual Stock",
            status="Active",
            icon=expiring_file_icon,  # ignored -> falls back to 📈 / 💵
        ),
        _notion_holding_page(
            page_id="pg-jaaa",
            ticker="JAAA",
            asset_type="Bond / Cash ETF",
            status="Active",
            icon=jaaa_emoji_icon,
        ),
        _notion_holding_page(
            page_id="pg-voo",
            ticker="VOO",
            asset_type="Equity ETF",
            status="Active",
            icon=None,  # no icon -> falls back to 💵
        ),
    ]

    calendars = {
        "NVDA": TickerCalendar(
            ticker="NVDA",
            yahoo_ticker="NVDA",
            earnings_dates=(date(2026, 12, 18),),
            ex_dividend_date=date(2026, 12, 4),
        ),
        "AMD": TickerCalendar(
            ticker="AMD",
            yahoo_ticker="AMD",
            earnings_dates=(date(2026, 12, 19),),
        ),
        "JAAA": TickerCalendar(
            ticker="JAAA",
            yahoo_ticker="JAAA",
            ex_dividend_date=date(2026, 12, 1),
        ),
        "VOO": TickerCalendar(
            ticker="VOO",
            yahoo_ticker="VOO",
            ex_dividend_date=date(2026, 12, 2),
        ),
    }

    existing_catalyst_pages: list[dict[str, Any]] = []
    writes: list[tuple[str, str, dict[str, Any]]] = []
    seq = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.url.path == "/v1/databases/db-catalysts/query":
            return httpx.Response(200, json={"results": existing_catalyst_pages, "has_more": False})
        if request.method in {"POST", "PATCH"}:
            body = json.loads(request.content.decode("utf-8"))
            writes.append((request.method, request.url.path, body))
            seq["n"] += 1
            return httpx.Response(200, json={"id": f"cat-{seq['n']}"})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    # 1. Fresh create -> attaches expected icons on all six rows (three stock and three macro)
    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http, sleep_fn=lambda _: None) as notion:
        res = run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=lambda t: calendars.get(t),
            sleep_fn=lambda _: None,
        )

    assert res.created_count == 6
    created_icons = {
        body["properties"]["Event Key"]["rich_text"][0]["text"]["content"]: body.get("icon")
        for _m, _p, body in writes
    }
    assert created_icons["EARNINGS:NVDA:2026-12-18"] == nvda_icon
    assert created_icons["EXDIV:NVDA:2026-12-04"] == nvda_icon
    assert created_icons["EARNINGS:AMD:2026-12-19"] == {"type": "emoji", "emoji": "📈"}
    assert "EXDIV:JAAA:2026-12-01" not in created_icons
    assert "EXDIV:VOO:2026-12-02" not in created_icons
    assert created_icons["MACRO:QUAD_WITCH:2026-12-18"] == {"type": "emoji", "emoji": "📊"}
    assert created_icons["MACRO:FOMC:2026-12-09"] == {"type": "emoji", "emoji": "🏛️"}
    assert created_icons["MACRO:CPI:2026-12-10"] == {"type": "emoji", "emoji": "📊"}

    # 2. Existing pages with identical properties, EXCEPT NVDA Earnings has NO icon and FOMC has stale icon
    for idx, (_m, _p, body) in enumerate(writes, start=1):
        props = body["properties"]
        key = props["Event Key"]["rich_text"][0]["text"]["content"]
        stored_icon = body.get("icon")
        if key == "EARNINGS:NVDA:2026-12-18":
            stored_icon = None  # missing icon -> must backfill!
        elif key == "MACRO:FOMC:2026-12-09":
            stored_icon = {"type": "emoji", "emoji": "❓"}  # different icon -> must update!
        existing_catalyst_pages.append(
            {
                "id": f"cat-{idx}",
                "icon": stored_icon,
                "properties": {
                    "Event": {"type": "title", "title": [{"plain_text": props["Event"]["title"][0]["text"]["content"]}]},
                    "Date": {"type": "date", "date": {"start": props["Date"]["date"]["start"]}},
                    "Type": {"type": "select", "select": {"name": props["Type"]["select"]["name"]}},
                    "Details": {"type": "rich_text", "rich_text": [{"plain_text": props["Details"]["rich_text"][0]["text"]["content"]}]},
                    "Event Key": {"type": "rich_text", "rich_text": [{"plain_text": key}]},
                    **(
                        {"Ticker": {"type": "relation", "relation": props["Ticker"]["relation"]}}
                        if "Ticker" in props
                        else {}
                    ),
                },
            }
        )

    # Dry-run first -> WOULD_UPDATE 2, 0 writes
    writes.clear()
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion:
        dry_bf = run_sync_catalysts(
            cfg,
            dry_run=True,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=lambda t: calendars.get(t),
            sleep_fn=lambda _: None,
        )
    assert dry_bf.updated_count == 2
    assert dry_bf.unchanged_count == 4
    assert writes == []

    # Live backfill -> PATCHes ONLY those 2 pages with icon-only payload (no empty properties dict)
    http_bf = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_bf, sleep_fn=lambda _: None) as notion:
        bf_res = run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=lambda t: calendars.get(t),
            sleep_fn=lambda _: None,
        )
    assert bf_res.updated_count == 2
    assert bf_res.unchanged_count == 4
    assert len(writes) == 2
    patched_icons = [body["icon"] for method, _path, body in writes if method == "PATCH"]
    assert all("properties" not in body for _m, _p, body in writes)
    assert nvda_icon in patched_icons
    assert {"type": "emoji", "emoji": "🏛️"} in patched_icons


# ---------------------------------------------------------------------------
# 7. v3.1 Dynamic Macro Calendar (Fed FOMC + BLS CPI HTML + Per-Source Fallback)
# ---------------------------------------------------------------------------

SAMPLE_FED_FOMC_HTML = """
<div class="panel panel-default">
  <div class="panel-heading"><h4><a id="2026">2026 FOMC Meetings</a><br></h4></div>
  <div class="row fomc-meeting">
    <div class="fomc-meeting__month"><strong>April/May</strong></div>
    <div class="fomc-meeting__date">28-29</div>
  </div>
  <div class="row fomc-meeting">
    <div class="fomc-meeting__month"><strong>June</strong></div>
    <div class="fomc-meeting__date">16-17*</div>
  </div>
  <div class="row fomc-meeting">
    <div class="fomc-meeting__month"><strong>December</strong></div>
    <div class="fomc-meeting__date">8-9*</div>
  </div>
  <div class="row fomc-meeting">
    <div class="fomc-meeting__month"><strong>December</strong></div>
    <div class="fomc-meeting__date">15 (unscheduled)</div>
  </div>
</div>
<div class="panel panel-default">
  <div class="panel-heading"><h4><a id="2027">2027 FOMC Meetings</a></h4></div>
  <div class="row fomc-meeting">
    <div class="fomc-meeting__month"><strong>Apr/May</strong></div>
    <div class="fomc-meeting__date">30-1</div>
  </div>
  <div class="row fomc-meeting">
    <div class="fomc-meeting__month"><strong>Dec/Jan</strong></div>
    <div class="fomc-meeting__date">31-1*</div>
  </div>
</div>
"""

SAMPLE_BLS_CPI_HTML = """
<table class="release-list">
  <thead><tr><th>Reference Month</th><th>Release Date</th><th>Release Time</th></tr></thead>
  <tbody>
    <tr><th scope="row">May 2026</th><td>June 10, 2026</td><td>08:30 AM</td></tr>
    <tr><td>August 2026</td><td>Sept. 11, 2026</td><td>08:30 AM</td></tr>
    <tr><td>November 2026</td><td>Dec. 10, 2026</td><td>08:30 AM</td></tr>
  </tbody>
</table>
"""


def test_parse_fed_fomc_and_bls_cpi_html() -> None:
    fomc = parse_fed_fomc_html(SAMPLE_FED_FOMC_HTML)
    by_key = {e.event_key: e for e in fomc}
    assert set(by_key.keys()) == {
        "MACRO:FOMC:2026-04-29",
        "MACRO:FOMC:2026-06-17",
        "MACRO:FOMC:2026-12-09",
        "MACRO:FOMC:2027-05-01",
        "MACRO:FOMC:2028-01-01",
    }
    assert "SEP/Dot Plot" in by_key["MACRO:FOMC:2026-12-09"].details
    assert "SEP/Dot Plot" not in by_key["MACRO:FOMC:2026-04-29"].details

    cpi = parse_bls_cpi_html(SAMPLE_BLS_CPI_HTML)
    cpi_by_key = {e.event_key: e for e in cpi}
    assert set(cpi_by_key.keys()) == {
        "MACRO:CPI:2026-06-10",
        "MACRO:CPI:2026-09-11",
        "MACRO:CPI:2026-12-10",
    }
    assert cpi_by_key["MACRO:CPI:2026-12-10"].event == "US CPI Release (Nov 2026)"
    assert "November 2026" in cpi_by_key["MACRO:CPI:2026-12-10"].details


def _empty_new_macro_source(request: httpx.Request) -> httpx.Response:
    base = str(request.url.copy_with(query=None))
    if base == FRED_RELEASE_DATES_URL:
        return httpx.Response(200, json={"release_dates": []})
    if base.startswith(OMB_SCHEDULE_URL.split("{year}")[0]):
        return httpx.Response(404)
    if base in {BOT_MPC_URL, BLS_NFP_URL, BEA_SCHEDULE_URL, f"{BEA_SCHEDULE_URL}/next-year"}:
        return httpx.Response(200, text="<html></html>")
    raise AssertionError(f"Unexpected macro request: {base}")


def test_fetch_macro_events_live_and_independent_per_source_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Both live sources succeed -> uses live Fed + live BLS dates
    def _both_ok(request: httpx.Request) -> httpx.Response:
        if str(request.url) == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        if str(request.url) == BLS_CPI_URL:
            return httpx.Response(200, text=SAMPLE_BLS_CPI_HTML)
        return _empty_new_macro_source(request)

    with httpx.Client(transport=httpx.MockTransport(_both_ok)) as http_ok:
        events = fetch_macro_events(use_live=True, client=http_ok)

    keys = {e.event_key for e in events}
    assert "MACRO:FOMC:2028-01-01" in keys  # only in live HTML, not static JSON
    assert "MACRO:CPI:2026-09-11" in keys  # from live BLS HTML
    assert "MACRO:CPI:2027-01-13" not in keys  # static CPI not mixed in when live BLS succeeded

    # 2. BLS fails (403) while Fed succeeds -> keeps live Fed, falls back ONLY for CPI + logs WARNING
    def _bls_403(request: httpx.Request) -> httpx.Response:
        if str(request.url) == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        if str(request.url) == BLS_CPI_URL:
            return httpx.Response(403, text="Forbidden")
        return _empty_new_macro_source(request)

    caplog.clear()
    with (
        httpx.Client(transport=httpx.MockTransport(_bls_403)) as http_partial,
        caplog.at_level(logging.WARNING, logger="src.macro_fetcher"),
    ):
        partial_events = fetch_macro_events(use_live=True, client=http_partial)

    partial_keys = {e.event_key for e in partial_events}
    assert "MACRO:FOMC:2028-01-01" in partial_keys  # live Fed preserved
    assert "MACRO:CPI:2026-12-10" in partial_keys  # static fallback CPI
    assert "MACRO:CPI:2027-01-13" in partial_keys  # static fallback CPI
    assert any("BLS CPI" in rec.message for rec in caplog.records)

    # 3. Fed returns empty HTML while BLS succeeds -> keeps live BLS, falls back ONLY for FOMC
    def _fed_empty(request: httpx.Request) -> httpx.Response:
        if str(request.url) == FED_FOMC_URL:
            return httpx.Response(200, text="<html><body>No meetings</body></html>")
        if str(request.url) == BLS_CPI_URL:
            return httpx.Response(200, text=SAMPLE_BLS_CPI_HTML)
        return _empty_new_macro_source(request)

    caplog.clear()
    with (
        httpx.Client(transport=httpx.MockTransport(_fed_empty)) as http_fed_empty,
        caplog.at_level(logging.WARNING, logger="src.macro_fetcher"),
    ):
        fed_fb_events = fetch_macro_events(use_live=True, client=http_fed_empty)

    fed_fb_keys = {e.event_key for e in fed_fb_events}
    assert "MACRO:FOMC:2027-03-17" in fed_fb_keys  # static fallback FOMC
    assert "MACRO:CPI:2026-09-11" in fed_fb_keys  # live BLS preserved
    assert any("Federal Reserve FOMC calendar returned no recognizable dates" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 8. v3.1 Timezone-Aware ET Macro Timestamps, Date Diffing & BMO/AMC Earnings
# ---------------------------------------------------------------------------


def test_macro_et_timestamps_dst_and_notion_date_diff_normalization() -> None:
    # EST (-05:00) in December
    assert format_macro_event_datetime(date(2026, 12, 9), "MACRO:FOMC:2026-12-09") == "2026-12-09T14:00:00-05:00"
    assert format_macro_event_datetime(date(2026, 12, 10), "MACRO:CPI:2026-12-10") == "2026-12-10T08:30:00-05:00"

    # EDT (-04:00) in June / July
    assert format_macro_event_datetime(date(2026, 6, 17), "MACRO:FOMC:2026-06-17") == "2026-06-17T14:00:00-04:00"
    assert format_macro_event_datetime(date(2026, 7, 14), "MACRO:CPI:2026-07-14") == "2026-07-14T08:30:00-04:00"

    # Upgrading an existing date-only Notion row ("2026-12-09") -> triggers PATCH!
    upgrade_diff = diff_notion_properties(
        {"Date": {"type": "date", "date": {"start": "2026-12-09"}}},
        {"Date": prop_date("2026-12-09T14:00:00-05:00")},
    )
    assert "Date" in upgrade_diff

    # Subsequent runs comparing against Notion's millisecond offset or UTC Z format -> diff-skips cleanly!
    same_offset_diff = diff_notion_properties(
        {"Date": {"type": "date", "date": {"start": "2026-12-09T14:00:00.000-05:00"}}},
        {"Date": prop_date("2026-12-09T14:00:00-05:00")},
    )
    assert same_offset_diff == {}

    same_utc_diff = diff_notion_properties(
        {"Date": {"type": "date", "date": {"start": "2026-12-09T19:00:00.000Z"}}},
        {"Date": prop_date("2026-12-09T14:00:00-05:00")},
    )
    assert same_utc_diff == {}


def test_earnings_bmo_amc_timing_detection_and_details_formatting(tmp_path: Path) -> None:
    # 1. Confirmed BMO timestamp in .calendar (07:30 ET)
    class _BmoTicker:
        def __init__(self, _sym: str) -> None:
            self.calendar = {
                "Earnings Date": [datetime(2026, 12, 18, 7, 30, tzinfo=timezone.utc).astimezone()],
                "Earnings Average": 1.25,
            }
            # Explicit 07:30 EST -> 12:30 UTC
            self.calendar["Earnings Date"] = ["2026-12-18T07:30:00-05:00"]

    bmo_cal = fetch_ticker_calendar("JPM", ticker_factory=_BmoTicker)
    assert bmo_cal is not None
    assert bmo_cal.earnings_timing == "BMO"

    # 2. Confirmed AMC timestamp via .earnings_dates index when .calendar has plain date
    class _AmcViaIndexTicker:
        def __init__(self, _sym: str) -> None:
            self.calendar = {
                "Earnings Date": [date(2026, 12, 18)],
                "Earnings Average": 0.85,
            }
            self.earnings_dates = pd.DataFrame(
                {"EPS Estimate": [0.85]},
                index=pd.DatetimeIndex([pd.Timestamp("2026-12-18 16:30:00", tz="America/New_York")]),
            )

    amc_cal = fetch_ticker_calendar("NVDA", ticker_factory=_AmcViaIndexTicker)
    assert amc_cal is not None
    assert amc_cal.earnings_timing == "AMC"

    # 3. Midnight ET (00:00) or plain date -> unconfirmed (None)
    class _MidnightTicker:
        def __init__(self, _sym: str) -> None:
            self.calendar = {"Earnings Date": ["2026-12-18T00:00:00-05:00"]}
            self.earnings_dates = None

    mid_cal = fetch_ticker_calendar("MSFT", ticker_factory=_MidnightTicker)
    assert mid_cal is not None
    assert mid_cal.earnings_timing is None

    # 4. Verify Details formatting in run_sync_catalysts prefixes BMO/AMC only when confirmed
    cfg = Config(
        db_path=tmp_path / "portfolio.db",
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_catalysts_db_id="db-catalysts",
    )
    holdings = [
        _notion_holding_page(page_id="pg-jpm", ticker="JPM", asset_type="Individual Stock"),
        _notion_holding_page(page_id="pg-nvda", ticker="NVDA", asset_type="Individual Stock"),
        _notion_holding_page(page_id="pg-msft", ticker="MSFT", asset_type="Individual Stock"),
    ]
    cals = {"JPM": bmo_cal, "NVDA": amc_cal, "MSFT": mid_cal}
    writes: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings, "has_more": False})
        if request.url.path == "/v1/databases/db-catalysts/query":
            return httpx.Response(200, json={"results": [], "has_more": False})
        body = json.loads(request.content.decode("utf-8"))
        writes.append(body)
        return httpx.Response(200, json={"id": f"cat-{len(writes)}"})

    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http, sleep_fn=lambda _: None) as notion:
        run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=False,
            notion_client=notion,
            calendar_fetcher=lambda t: cals.get(t),
            sleep_fn=lambda _: None,
        )

    details_by_key = {
        b["properties"]["Event Key"]["rich_text"][0]["text"]["content"]: b["properties"]["Details"]["rich_text"][0]["text"]["content"]
        for b in writes
    }
    assert details_by_key["EARNINGS:JPM:2026-12-18"].startswith("BMO · EPS Est: $1.25")
    assert details_by_key["EARNINGS:NVDA:2026-12-18"].startswith("AMC · EPS Est: $0.85")
    assert not details_by_key["EARNINGS:MSFT:2026-12-18"].startswith(("BMO", "AMC"))


# ---------------------------------------------------------------------------
# 9. FRED API Support for Live US CPI Release Dates
# ---------------------------------------------------------------------------


def test_config_loads_optional_fred_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    assert load_config(load_dotenv_file=False).fred_api_key == ""

    monkeypatch.setenv("FRED_API_KEY", "  fred_secret_key_12345  ")
    assert load_config(load_dotenv_file=False).fred_api_key == "fred_secret_key_12345"


def test_parse_fred_cpi_json_derives_prior_month_including_jan_to_dec_rollover() -> None:
    payload = {
        "release_dates": [
            {"release_id": 10, "date": "2027-01-13"},
            {"release_id": 10, "date": "2026-12-10"},
            {"release_id": 10, "date": "2026-12-10"},  # duplicate ignored
            {"release_id": 10, "date": "not-a-date"},  # malformed ignored
            {"release_id": 10, "date": ""},
        ]
    }
    events = parse_fred_cpi_json(payload)
    assert len(events) == 2

    dec_ev, jan_ev = events
    assert dec_ev.event_date == date(2026, 12, 10)
    assert dec_ev.event == "US CPI Release (Nov 2026)"
    assert dec_ev.details == "BLS Consumer Price Index for November 2026 (08:30 ET)"
    assert dec_ev.event_key == "MACRO:CPI:2026-12-10"

    # January release reports December of the prior year!
    assert jan_ev.event_date == date(2027, 1, 13)
    assert jan_ev.event == "US CPI Release (Dec 2026)"
    assert jan_ev.details == "BLS Consumer Price Index for December 2026 (08:30 ET)"
    assert jan_ev.event_key == "MACRO:CPI:2027-01-13"


def test_fetch_macro_events_fred_first_fallback_and_never_leaks_api_key(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_key = "SUPER_SECRET_FRED_KEY_987654321"
    requested_urls: list[str] = []
    seen_fred_params: dict[str, str] = {}
    seen_fred_headers: dict[str, str] = {}

    # Custom static calendar with an overlapping 2026-12-10 entry and a next-year 2027-01-13 entry
    static_cal_path = tmp_path / "macro_calendar.json"
    static_cal_path.write_text(
        json.dumps(
            [
                {
                    "date": "2026-12-10",
                    "event": "Static Overridden CPI",
                    "details": "Static placeholder details",
                    "event_key": "MACRO:CPI:2026-12-10",
                },
                {
                    "date": "2027-01-13",
                    "event": "US CPI Release (Dec 2026)",
                    "details": "BLS Consumer Price Index for December 2026 (08:30 ET)",
                    "event_key": "MACRO:CPI:2027-01-13",
                },
            ]
        ),
        encoding="utf-8",
    )

    # A valid FRED calendar takes precedence over emergency dates.
    def _fred_ok(request: httpx.Request) -> httpx.Response:
        base = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        if base == FRED_RELEASE_DATES_URL and request.url.params["release_id"] != str(FRED_CPI_RELEASE_ID):
            return _empty_new_macro_source(request)
        if base in {BOT_MPC_URL, BLS_NFP_URL} or base.startswith((BEA_SCHEDULE_URL, OMB_SCHEDULE_URL.split("{year}")[0])):
            return _empty_new_macro_source(request)
        requested_urls.append(base)
        if base == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        if base == FRED_RELEASE_DATES_URL:
            seen_fred_params.update(dict(request.url.params))
            seen_fred_headers.update({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(
                200,
                json={
                    "release_dates": [
                        {"release_id": 10, "date": "2026-12-10"},
                        {"release_id": 10, "date": "2026-12-11"},
                    ]
                },
            )
        raise AssertionError(f"Should not have requested {request.url}")

    with httpx.Client(transport=httpx.MockTransport(_fred_ok)) as http_ok:
        events = fetch_macro_events(
            macro_calendar_path=static_cal_path,
            use_live=True,
            fred_api_key=secret_key,
            client=http_ok,
        )

    assert requested_urls == [FED_FOMC_URL, FRED_RELEASE_DATES_URL]
    assert seen_fred_params == {
        "release_id": str(FRED_CPI_RELEASE_ID),
        "include_release_dates_with_no_data": "true",
        "sort_order": "desc",
        "file_type": "json",
        "api_key": secret_key,
    }
    assert seen_fred_headers["user-agent"].startswith("python-httpx/")
    assert "text/html" not in seen_fred_headers.get("accept", "")

    by_event_key = {e.event_key: e for e in events}
    # Overlapping key: live FRED entry takes precedence over static placeholder
    assert by_event_key["MACRO:CPI:2026-12-10"].event == "US CPI Release (Nov 2026)"
    assert "November 2026" in by_event_key["MACRO:CPI:2026-12-10"].details
    # New live FRED date included
    assert "MACRO:CPI:2026-12-11" in by_event_key
    assert "MACRO:CPI:2027-01-13" not in by_event_key

    # 2. FRED fails (HTTP 400 with api_key in URL) -> falls back to BLS HTML & NEVER leaks api_key in logs
    requested_urls.clear()
    caplog.clear()

    def _fred_fails_bls_ok(request: httpx.Request) -> httpx.Response:
        base = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        if base == FRED_RELEASE_DATES_URL and request.url.params["release_id"] != str(FRED_CPI_RELEASE_ID):
            return _empty_new_macro_source(request)
        if base in {BOT_MPC_URL, BLS_NFP_URL} or base.startswith((BEA_SCHEDULE_URL, OMB_SCHEDULE_URL.split("{year}")[0])):
            return _empty_new_macro_source(request)
        requested_urls.append(base)
        if base == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        if base == FRED_RELEASE_DATES_URL:
            return httpx.Response(400, json={"error_message": f"Bad key {secret_key}"})
        if base == BLS_CPI_URL:
            return httpx.Response(200, text=SAMPLE_BLS_CPI_HTML)
        raise AssertionError(f"Unexpected URL: {request.url}")

    with (
        httpx.Client(transport=httpx.MockTransport(_fred_fails_bls_ok)) as http_fb_bls,
        caplog.at_level(logging.WARNING, logger="src.macro_fetcher"),
    ):
        bls_events = fetch_macro_events(use_live=True, fred_api_key=secret_key, client=http_fb_bls)

    assert requested_urls == [FED_FOMC_URL, FRED_RELEASE_DATES_URL, BLS_CPI_URL]
    assert "MACRO:CPI:2026-09-11" in {e.event_key for e in bls_events}  # from BLS HTML
    assert len(caplog.records) >= 1
    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_key not in combined_logs
    assert "api_key=REDACTED" in combined_logs

    # 3. Both FRED and BLS fail -> falls back to static macro_calendar.json & NEVER leaks api_key
    requested_urls.clear()
    caplog.clear()

    def _fred_and_bls_fail(request: httpx.Request) -> httpx.Response:
        base = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        if base == FRED_RELEASE_DATES_URL and request.url.params["release_id"] != str(FRED_CPI_RELEASE_ID):
            return _empty_new_macro_source(request)
        if base in {BOT_MPC_URL, BLS_NFP_URL} or base.startswith((BEA_SCHEDULE_URL, OMB_SCHEDULE_URL.split("{year}")[0])):
            return _empty_new_macro_source(request)
        requested_urls.append(base)
        if base == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        if base == FRED_RELEASE_DATES_URL:
            return httpx.Response(500, text="Internal Server Error")
        if base == BLS_CPI_URL:
            return httpx.Response(403, text="Forbidden")
        raise AssertionError(f"Unexpected URL: {request.url}")

    with (
        httpx.Client(transport=httpx.MockTransport(_fred_and_bls_fail)) as http_fb_json,
        caplog.at_level(logging.WARNING, logger="src.macro_fetcher"),
    ):
        json_events = fetch_macro_events(use_live=True, fred_api_key=secret_key, client=http_fb_json)

    assert requested_urls == [FED_FOMC_URL, FRED_RELEASE_DATES_URL, BLS_CPI_URL]
    json_keys = {e.event_key for e in json_events}
    assert "MACRO:CPI:2026-12-10" in json_keys  # from static macro_calendar.json
    assert "MACRO:CPI:2027-01-13" in json_keys  # from static macro_calendar.json
    combined_logs_2 = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_key not in combined_logs_2

    # 4. End-to-end run_sync_catalysts wires config.fred_api_key into live macro fetch
    cfg = Config(
        db_path=tmp_path / "portfolio.db",
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_catalysts_db_id="db-catalysts",
        fred_api_key=secret_key,
    )
    notion_writes: list[dict[str, Any]] = []

    def _notion_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": [], "has_more": False})
        if request.url.path == "/v1/databases/db-catalysts/query":
            return httpx.Response(200, json={"results": [], "has_more": False})
        body = json.loads(request.content.decode("utf-8"))
        notion_writes.append(body)
        return httpx.Response(200, json={"id": f"cat-{len(notion_writes)}"})

    with (
        httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_notion_handler)) as http_n,
        httpx.Client(transport=httpx.MockTransport(_fred_ok)) as http_macro,
        NotionSyncClient("ntn_test", client=http_n, sleep_fn=lambda _: None) as notion,
    ):
        run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
            use_live_macro=True,
            macro_http_client=http_macro,
            notion_client=notion,
            sleep_fn=lambda _: None,
        )

    by_key = {
        b["properties"]["Event Key"]["rich_text"][0]["text"]["content"]: b
        for b in notion_writes
    }
    assert "MACRO:CPI:2026-12-11" in by_key
    assert by_key["MACRO:CPI:2026-12-11"]["properties"]["Date"]["date"]["start"] == "2026-12-11T08:30:00-05:00"
    assert by_key["MACRO:CPI:2026-12-11"]["icon"] == {"type": "emoji", "emoji": "📊"}



SAMPLE_BOT_MPC_HTML = """
<table><tr><td>Layout</td><td>
  <table>
    <tr><th>MPC Minutes</th><th>MPC Meeting Number</th><th><span>MPC Decision Date</span></th></tr>
    <tr><td>Wed. 6 Jan. 2027</td><td>6</td><td>Wed. 23&nbsp;Dec. 2026</td></tr>
    <tr><td>Wed. 6 Jan. 2027</td><td>6</td><td>Wed. 23&nbsp;Dec. 2026</td></tr>
    <tr><td>Wed. 17 Mar. 2027</td><td>1</td><td>Wed. 3&nbsp;Mar. 2027</td></tr>
    <tr><td>Wed. 12 May 2027</td><td>2</td><td>Wed. 31 Apr. 2027</td></tr>
  </table>
</td></tr></table>
<table><tr><td>Other publication</td><td>Wed. 13 Jan. 2027</td></tr></table>
"""


def test_bot_parser_reads_decision_column_across_years() -> None:
    assert [event.event_key for event in parse_bot_mpc_html(SAMPLE_BOT_MPC_HTML)] == [
        "MACRO:BOT:2026-12-23", "MACRO:BOT:2027-03-03",
    ]


def test_quadruple_witching_uses_third_fridays_and_inclusive_windows() -> None:
    across_years = compute_quadruple_witching(date(2027, 12, 17), date(2028, 6, 16))
    assert [event.event_key for event in across_years] == [
        "MACRO:QUAD_WITCH:2027-12-17", "MACRO:QUAD_WITCH:2028-03-17", "MACRO:QUAD_WITCH:2028-06-16",
    ]
    assert not compute_quadruple_witching(date(2028, 3, 18), date(2028, 6, 15))
    future = compute_quadruple_witching(date(2100, 1, 1), date(2100, 12, 31))
    assert [item.event_date.month for item in future] == [3, 6, 9, 12]
    assert all(item.event_date.weekday() == 4 and 15 <= item.event_date.day <= 21 for item in future)


@pytest.mark.parametrize("bot_status", [200, 503])
def test_fred_nfp_and_pce_use_live_ids_and_dst_even_if_bot_fails(
    bot_status: int,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src import macro_fetcher

    fallback_paths = []

    def check_fallback(path):
        fallback_paths.append(path)
        # BOT alone is unavailable. A missing/empty emergency file leaves other sources intact.
        return []

    monkeypatch.setattr(macro_fetcher, "load_static_macro_events", check_fallback)
    requests = []
    events_by_release = {
        FRED_CPI_RELEASE_ID: ["2027-03-10"],
        FRED_NFP_RELEASE_ID: ["2027-03-05", "2027-03-05", "2027-03-15", "2027-02-30"],
        FRED_PCE_RELEASE_ID: ["2027-03-31"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        base = str(request.url.copy_with(query=None))
        if base == BOT_MPC_URL:
            return httpx.Response(bot_status, text="<table><tr><td>New layout</td></tr></table>")
        if base == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        assert base == FRED_RELEASE_DATES_URL
        release_id = int(request.url.params["release_id"])
        assert request.url.params["include_release_dates_with_no_data"] == "true"
        assert request.url.params["api_key"] == "fake-fred-key"
        requests.append(release_id)
        return httpx.Response(200, json={"release_dates": [
            {"release_id": release_id, "date": day} for day in events_by_release[release_id]
        ] + [{"release_id": 999, "date": "2027-03-20"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        items = load_macro_catalysts(
            start_date=date(2027, 3, 1), end_date=date(2027, 3, 31),
            http_client=http, fred_api_key="fake-fred-key",
        )

    assert requests == [FRED_CPI_RELEASE_ID, FRED_NFP_RELEASE_ID, FRED_PCE_RELEASE_ID]
    assert len(fallback_paths) == 1
    by_key = {item.event_key: item for item in items}
    assert by_key["MACRO:NFP:2027-03-05"].event_date == "2027-03-05T08:30:00-05:00"
    assert by_key["MACRO:NFP:2027-03-15"].event_date == "2027-03-15T08:30:00-04:00"
    assert by_key["MACRO:PCE:2027-03-31"].event_date == "2027-03-31T08:30:00-04:00"
    assert by_key["MACRO:PCE:2027-03-31"].icon == {"type": "emoji", "emoji": "📊"}
    assert by_key["MACRO:QUAD_WITCH:2027-03-19"].event_date == "2027-03-19"
    assert not any(key.startswith("MACRO:BOT:") or key.endswith("2027-03-20") for key in by_key)
    assert any("Bank of Thailand MPC calendar" in record.message for record in caplog.records)


def test_live_agencies_cover_fred_year_end_gap_without_static_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from src import macro_fetcher

    def unexpected_static(*_args):
        pytest.fail("Complete live coverage must not read the emergency JSON")

    monkeypatch.setattr(macro_fetcher, "load_static_macro_events", unexpected_static)

    def handler(request: httpx.Request) -> httpx.Response:
        base = str(request.url.copy_with(query=None))
        if base == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        if base == BOT_MPC_URL:
            return httpx.Response(200, text=SAMPLE_BOT_MPC_HTML)
        if base == FRED_RELEASE_DATES_URL:
            release = int(request.url.params["release_id"])
            dec_day = {10: "10", 50: "04", 54: "23"}[release]
            return httpx.Response(200, json={"release_dates": [{"date": f"2026-12-{dec_day}", "release_id": release}]})
        if base == BLS_CPI_URL:
            return httpx.Response(200, text="""<table>
                <tr><td>November 2026</td><td>Dec. 11, 2026</td></tr>
                <tr><td>December 2026</td><td>Jan. 14, 2027</td></tr>
                <tr><td>January 2027</td><td>Feb. 11, 2027</td></tr></table>""")
        if base == BLS_NFP_URL:
            return httpx.Response(200, text="""<table>
                <tr><td>December 2026</td><td>Jan. 08, 2027</td></tr>
                <tr><td>January 2027</td><td>Feb. 05, 2027</td></tr></table>""")
        if base == BEA_SCHEDULE_URL:
            return httpx.Response(200, text="""<table><tr><th>Year 2026</th></tr>
                <tr><td>December 23 8:30 AM</td><td>Personal Income and Outlays, November 2026</td></tr></table>""")
        if base == f"{BEA_SCHEDULE_URL}/next-year":
            return httpx.Response(200, text="""<table><tr><th>Year 2027</th></tr>
                <tr><td>January 28 8:30 AM</td><td>Personal Income and Outlays, December 2026</td></tr>
                <tr><td>February 25 8:30 AM</td><td>Personal Income and Outlays, January 2027</td></tr></table>""")
        raise AssertionError(base)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        items = load_macro_catalysts(
            start_date=date(2026, 12, 7), end_date=date(2027, 2, 5),
            http_client=http, fred_api_key="fake-fred-key",
        )
    by_key = {item.event_key: item for item in items}
    assert "MACRO:CPI:2026-12-10" in by_key
    assert "MACRO:CPI:2026-12-11" not in by_key  # FRED already supplied December.
    assert "MACRO:CPI:2027-01-13" not in by_key  # The bundled date differs from live BLS.
    assert by_key["MACRO:CPI:2027-01-14"].event_date == "2027-01-14T08:30:00-05:00"
    assert by_key["MACRO:NFP:2027-02-05"].event_date == "2027-02-05T08:30:00-05:00"
    assert by_key["MACRO:PCE:2027-01-28"].event_date == "2027-01-28T08:30:00-05:00"
    assert by_key["MACRO:BOT:2026-12-23"].event_date == "2026-12-23"
    assert by_key["MACRO:BOT:2026-12-23"].icon == {"type": "emoji", "emoji": "🏛️"}


def test_omb_live_pdf_fallback_reads_missing_labor_months(monkeypatch: pytest.MonkeyPatch) -> None:
    from src import macro_fetcher

    class FakePDF:
        def __enter__(self):
            self.pages = [self]
            return self

        def __exit__(self, *_args):
            return None

        def extract_tables(self):
            return [[
                ["DEPT", "AGENCY/INDICATORS", "JAN", "FEB", "MAR", "APR", "MAY",
                 "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"],
                [None, "The Employment Situation\n(Data are for previous month)",
                 "I 8 l", "5", "", "", "", "", "", "", "", "", "", ""],
                [None, "Consumer Price Index\n(Data are for previous month)",
                 "13 j", "11", "", "", "", "", "", "", "", "", "", ""],
            ]]

    def open_pdf(stream):
        assert stream.read() == b"PDF from OMB"
        return FakePDF()

    monkeypatch.setattr(macro_fetcher.pdfplumber, "open", open_pdf)
    requested_omb = []

    def handler(request: httpx.Request) -> httpx.Response:
        base = str(request.url.copy_with(query=None))
        if base == FED_FOMC_URL:
            return httpx.Response(200, text=SAMPLE_FED_FOMC_HTML)
        if base == BOT_MPC_URL:
            return httpx.Response(200, text=SAMPLE_BOT_MPC_HTML)
        if base == FRED_RELEASE_DATES_URL:
            release_id = int(request.url.params["release_id"])
            day = "2027-02-25" if release_id == FRED_PCE_RELEASE_ID else "2026-12-10"
            return httpx.Response(200, json={"release_dates": [{"release_id": release_id, "date": day}]})
        if base in {BLS_CPI_URL, BLS_NFP_URL}:
            return httpx.Response(403)
        assert base == OMB_SCHEDULE_URL.format(year=2027)
        requested_omb.append(base)
        return httpx.Response(200, content=b"PDF from OMB")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        items = load_macro_catalysts(
            start_date=date(2027, 1, 1), end_date=date(2027, 2, 5),
            http_client=http, fred_api_key="fake-fred-key",
        )
    assert requested_omb == [OMB_SCHEDULE_URL.format(year=2027)]
    keys = {item.event_key for item in items}
    assert {"MACRO:NFP:2027-01-08", "MACRO:NFP:2027-02-05", "MACRO:CPI:2027-01-13"} <= keys
    assert "MACRO:CPI:2027-02-11" not in keys
