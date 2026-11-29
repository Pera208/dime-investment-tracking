"""Unit tests for v3.0: Catalysts Calendar + VOO Benchmark & Alpha (100% local & mocked)."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from src.config import Config, load_config
from src.ledger import Ledger
from src.market_data import MarketSnapshot, Quote, TickerCalendar, fetch_ticker_calendar
from src.notion_sync import NotionSyncClient
from src.sync_catalysts import (
    DEFAULT_MACRO_CALENDAR_PATH,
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
) -> dict[str, Any]:
    return {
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

    # Window [2026-12-01, 2026-12-31] should include Dec 2026 FOMC (Dec 9) and CPI (Dec 10) only
    dec_items = load_macro_catalysts(start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
    assert [i.event_key for i in dec_items] == [
        "MACRO:FOMC:2026-12-09",
        "MACRO:CPI:2026-12-10",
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
        # Active Bond / Cash ETF -> Ex-Div ONLY (Earnings ignored even if returned)
        _notion_holding_page(page_id="pg-jaaa", ticker="JAAA", asset_type="Bond / Cash ETF", status="Active"),
        # Active Equity ETF that raises an exception -> must NOT abort run!
        _notion_holding_page(page_id="pg-boom", ticker="BOOM", asset_type="Equity ETF", status="Active"),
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
            notion_client=notion,
            calendar_fetcher=_fake_cal_fetcher,
            sleep_fn=sleep_delays.append,
        )

    assert writes == []
    assert queried_tickers == ["BOOM", "JAAA", "NVDA"]  # sorted active US holdings only
    assert sleep_delays == [0.5, 0.5]  # polite 0.5s delay between 3 tickers
    assert dry_res.tickers_checked == 3
    assert dry_res.tickers_failed == 1
    assert any("BOOM" in rec.message for rec in caplog.records)
    assert dry_res.earnings_found == 1  # NVDA only (JAAA ETF earnings ignored)
    assert dry_res.exdiv_found == 2  # JAAA + NVDA
    assert dry_res.macro_found == 2  # FOMC Dec 9 + CPI Dec 10
    assert dry_res.created_count == 5

    # 2. Live run: creates all 5 catalyst rows with exact Notion properties & relations
    queried_tickers.clear()
    sleep_delays.clear()
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_live, sleep_fn=lambda _: None) as notion:
        live_res = run_sync_catalysts(
            cfg,
            dry_run=False,
            days_ahead=30,
            today=date(2026, 11, 28),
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
        "EXDIV:JAAA:2026-12-01",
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

    jaaa_exdiv = by_key["EXDIV:JAAA:2026-12-01"]
    assert jaaa_exdiv["Event"]["title"][0]["text"]["content"] == "JAAA Ex-Dividend"
    assert jaaa_exdiv["Type"]["select"]["name"] == "Ex-Dividend"
    assert jaaa_exdiv["Ticker"]["relation"] == [{"id": "pg-jaaa"}]

    fomc = by_key["MACRO:FOMC:2026-12-09"]
    assert fomc["Event"]["title"][0]["text"]["content"] == "FOMC Rate Decision"
    assert fomc["Type"]["select"]["name"] == "Macro"
    assert "Ticker" not in fomc  # Macro events have no holding relation

    # 3. Second live run with identical existing pages -> 100% idempotent (0 Notion writes)
    for idx, (_method, _path, body) in enumerate(writes, start=1):
        props = body["properties"]
        existing_catalyst_pages.append(
            {
                "id": f"cat-{idx}",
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

    summary = format_catalysts_summary(upd_res)
    assert "EARNINGS:NVDA:2026-12-18" in summary
    assert "MACRO:FOMC:2026-12-09" in summary
