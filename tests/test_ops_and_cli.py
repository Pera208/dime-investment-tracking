"""Unit tests for v2.0 OCI operational helpers (src/ops.py) and unified CLI (src/cli.py)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from src import cli
from src.config import Config
from src.ledger import Ledger, TradeRecord
from src.notion_sync import NotionSyncClient
from src.ops import (
    SyncLockError,
    create_rolling_backup,
    find_latest_backup,
    read_summary_json,
    scan_recent_log_errors,
    sync_lock,
    trim_log_file,
    write_summary_json,
)


def _make_full_config(db_path: Path) -> Config:
    return Config(
        db_path=db_path,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        notion_trades_db_id="db-trades",
        notion_history_db_id="db-history",
        notion_kpi_db_id="db-kpi",
        gmail_address="user@gmail.com",
        gmail_app_password="app-password",
        include_fees_in_cost=True,
    )


def _seed_db(db_path: Path) -> None:
    with Ledger(db_path, include_fees_in_cost=True) as ledger:
        ledger.record_trade(
            TradeRecord(
                order_id="100",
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
        ledger.record_trade(
            TradeRecord(
                order_id="101",
                ticker="OLDT",
                trade_date="2026-09-01",
                trade_type="BUY",
                shares=4.0,
                price_usd=50.0,
                gross_usd=200.0,
                fee_usd=0.0,
                total_usd=200.0,
                gross_thb=6800.0,
                total_thb=6800.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            ),
            asset_type="Individual Stock",
        )
        ledger.record_trade(
            TradeRecord(
                order_id="102",
                ticker="OLDT",
                trade_date="2026-09-20",
                trade_type="SELL",
                shares=4.0,
                price_usd=65.0,
                gross_usd=260.0,
                fee_usd=0.0,
                total_usd=260.0,
                gross_thb=8840.0,
                total_thb=8840.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )
        ledger.set_cached_usd_thb(33.75)
        ledger.set_state("last_price_sync_at", "2026-11-28T16:45:00+07:00")
        ledger.upsert_monthly_snapshot(
            "2026-11",
            cash_usd=306.14,
            cumulative_dividends_usd=140.48,
            usd_thb=33.75,
            recorded_at="2026-11-28T09:00:00+07:00",
        )


# ---------------------------------------------------------------------------
# 1. src/ops.py tests: flock, rolling 14-day SQLite backups, 2 MB log trimming
# ---------------------------------------------------------------------------


def test_sync_lock_blocks_overlapping_non_blocking_acquisition(tmp_path: Path) -> None:
    lock_file = tmp_path / ".sync.lock"
    with sync_lock(lock_file, blocking=False):
        assert lock_file.exists()
        with pytest.raises(SyncLockError):
            with sync_lock(lock_file, blocking=False):
                pass

    # Lock is cleanly released after exiting the context manager
    with sync_lock(lock_file, blocking=False):
        assert lock_file.exists()


def test_rolling_14_day_backup_creates_valid_sqlite_copy_and_prunes_old_files(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_db(db_file)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    # Pre-seed an expired backup (15 days old) and a within-window backup (13 days old)
    old_file = backup_dir / "portfolio-2026-11-10.db"
    kept_file = backup_dir / "portfolio-2026-11-15.db"
    old_file.write_bytes(b"stale")
    kept_file.write_bytes(b"kept")

    created = create_rolling_backup(
        db_file,
        keep_days=14,
        today=date(2026, 11, 28),
    )
    assert created is not None
    assert created.name == "portfolio-2026-11-28.db"
    assert created.exists()
    assert not old_file.exists()  # 2026-11-10 < cutoff 2026-11-15 -> pruned!
    assert kept_file.exists()     # 2026-11-15 >= cutoff -> kept!

    # Verify backup is a genuine readable SQLite copy
    conn = sqlite3.connect(str(created))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 3
    finally:
        conn.close()

    latest = find_latest_backup(db_file)
    assert latest == created


def test_trim_log_file_keeps_log_under_limit_and_preserves_newest_lines(tmp_path: Path) -> None:
    log_file = tmp_path / "cron.log"
    lines = [f"INFO 2026-11-28 line-{i:04d} {'x' * 80}\n" for i in range(400)]
    log_file.write_text("".join(lines), encoding="utf-8")
    original_size = log_file.stat().st_size
    assert original_size > 10_000

    # Under limit -> no trim
    assert trim_log_file(log_file, max_bytes=original_size + 100) is False

    # Over limit -> trims to <= max_bytes while preserving the newest tail lines cleanly
    assert trim_log_file(log_file, max_bytes=4096) is True
    trimmed_text = log_file.read_text(encoding="utf-8")
    assert log_file.stat().st_size <= 4096
    assert "line-0399" in trimmed_text
    assert "line-0000" not in trimmed_text
    # First retained line must be complete (not sliced mid-line)
    assert trimmed_text.splitlines()[0].startswith("INFO 2026-11-28 line-")


def test_summary_json_and_recent_log_error_scanner(tmp_path: Path) -> None:
    summary_path = tmp_path / "summary.json"
    write_summary_json(summary_path, {"total_value_usd": 1234.56, "usd_thb": 33.75})
    loaded = read_summary_json(summary_path)
    assert loaded == {"total_value_usd": 1234.56, "usd_thb": 33.75}

    log_file = tmp_path / "cron.log"
    log_file.write_text(
        "INFO sync ok\nWARNING minor fallback\nERROR failed to connect to Notion\n",
        encoding="utf-8",
    )
    errs = scan_recent_log_errors(log_file)
    assert errs == ["ERROR failed to connect to Notion"]


# ---------------------------------------------------------------------------
# 2. src/cli.py tests: health, status, add-split, rename-ticker, wrappers
# ---------------------------------------------------------------------------


class _FakeGmailContext:
    def __init__(self, *, should_fail: bool = False) -> None:
        self.should_fail = should_fail

    def __enter__(self) -> _FakeGmailContext:
        if self.should_fail:
            raise RuntimeError("IMAP auth failed")
        return self

    def __exit__(self, *_: object) -> None:
        return None


def test_cli_health_passes_when_all_healthy_and_flags_cron_log_errors(tmp_path: Path) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_db(db_file)
    log_file = tmp_path / "cron.log"
    log_file.write_text("INFO 2026-11-28 sync completed cleanly\n", encoding="utf-8")

    cfg = _make_full_config(db_file)

    def _notion_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/users/me":
            return httpx.Response(200, json={"id": "bot-1", "name": "Dime Bot"})
        raise AssertionError(f"Unexpected Notion health request: {request.method} {request.url}")

    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_notion_handler))
    with NotionSyncClient("ntn_test", client=http, sleep_fn=lambda _: None) as notion:
        ok_report = cli.run_health_check(
            cfg,
            db_path=db_file,
            log_path=log_file,
            notion_client=notion,
            gmail_client=_FakeGmailContext(),  # type: ignore[arg-type]
            fx_fetcher=lambda: 33.75,
        )

    assert ok_report.ok is True
    assert {c.name for c in ok_report.checks} == {
        "env",
        "sqlite",
        "notion",
        "gmail",
        "yfinance",
        "cron_log",
    }
    text = cli.format_health_report(ok_report)
    assert "HEALTHY" in text
    assert "Dime Bot" in text
    assert "33.7500" in text

    # Now append an ERROR line into cron.log and fail Gmail -> report becomes unhealthy
    log_file.write_text("INFO ok\nERROR timeout fetching Yahoo Finance\n", encoding="utf-8")
    http2 = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_notion_handler))
    with NotionSyncClient("ntn_test", client=http2, sleep_fn=lambda _: None) as notion:
        bad_report = cli.run_health_check(
            cfg,
            db_path=db_file,
            log_path=log_file,
            notion_client=notion,
            gmail_client=_FakeGmailContext(should_fail=True),  # type: ignore[arg-type]
            fx_fetcher=lambda: 33.75,
        )

    assert bad_report.ok is False
    by_name = {c.name: c for c in bad_report.checks}
    assert by_name["gmail"].ok is False
    assert by_name["cron_log"].ok is False
    assert "timeout fetching Yahoo Finance" in by_name["cron_log"].detail


def test_cli_status_summarizes_counts_realized_pl_backup_and_sync(tmp_path: Path) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_db(db_file)
    create_rolling_backup(db_file, today=date(2026, 11, 28))
    write_summary_json(
        tmp_path / "summary.json",
        {
            "synced_at_ict": "2026-11-28T16:45:00+07:00",
            "total_value_usd": 9388.56,
            "total_value_thb": 316395.0,
        },
    )

    cfg = _make_full_config(db_file)
    status = cli.run_status(cfg, db_path=db_file)
    assert status.db_exists is True
    assert status.active_count == 1  # SNDK
    assert status.closed_count == 1  # OLDT
    assert status.total_cost_usd == pytest.approx(10.0)
    assert status.total_realized_pl_usd == pytest.approx(60.0)  # 260 - 200
    assert status.cached_usd_thb == pytest.approx(33.75)
    assert status.last_backup == "portfolio-2026-11-28.db"
    assert status.last_sync == "2026-11-28T16:45:00+07:00"
    assert status.latest_snapshot_month == "2026-11"
    assert status.latest_cash_usd == pytest.approx(306.14)
    assert status.latest_dividends_usd == pytest.approx(140.48)

    rendered = cli.format_status_report(status)
    assert "1 active | 1 closed" in rendered
    assert "+60.00" in rendered
    assert "portfolio-2026-11-28.db" in rendered
    assert "306.14" in rendered


def test_cli_add_split_manual_escape_hatch_with_dry_run_and_sync_notion(tmp_path: Path) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_db(db_file)
    cfg = _make_full_config(db_file)

    holdings_pages = [
        {
            "id": "pg-sndk",
            "properties": {
                "Ticker": {"type": "title", "title": [{"plain_text": "SNDK"}]},
                "Asset Type": {"type": "select", "select": {"name": "Individual Stock"}},
                "Status": {"type": "select", "select": {"name": "Active"}},
                "Current Shares": {"type": "number", "number": 0.0406154},
                "Avg Price USD": {"type": "number", "number": 246.212},
                "Cost ($)": {"type": "number", "number": 10.0},
            },
        }
    ]
    writes: list[tuple[str, str, dict[str, Any]]] = []
    refreshes: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        body = json.loads(request.content.decode("utf-8"))
        writes.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"id": "pg-sndk"})

    # 1. Dry-run: computes split in memory without writing SQLite or Notion
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion:
        dry_res = cli.run_add_split(
            cfg,
            "SNDK",
            "2026-11-20",
            8.0,
            sync_notion=True,
            dry_run=True,
            db_path=db_file,
            notion_client=notion,
            price_refresher=lambda _c, **kw: refreshes.append(kw),
        )
    assert dry_res.inserted is True
    assert dry_res.new_shares == pytest.approx(0.3249232)
    assert writes == []
    assert refreshes == []
    with Ledger(db_file) as ledger:
        assert ledger.get_splits("SNDK") == []

    # 2. Live run with --sync-notion: persists split, patches Notion, triggers price refresh
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_live, sleep_fn=lambda _: None) as notion:
        live_res = cli.run_add_split(
            cfg,
            "SNDK",
            "2026-11-20",
            8.0,
            sync_notion=True,
            dry_run=False,
            db_path=db_file,
            notion_client=notion,
            price_refresher=lambda _c, **kw: refreshes.append(kw),
        )
    assert live_res.inserted is True
    assert live_res.notion_updated is True
    assert live_res.price_refresh_triggered is True
    assert len(writes) == 1
    assert writes[0][1] == "/v1/pages/pg-sndk"
    assert writes[0][2]["properties"]["Current Shares"]["number"] == pytest.approx(0.3249232)
    assert len(refreshes) == 1
    assert refreshes[0]["force"] is True

    with Ledger(db_file) as ledger:
        assert len(ledger.get_splits("SNDK")) == 1
        assert ledger.get_holding("SNDK").current_shares == pytest.approx(0.3249232)  # type: ignore[union-attr]


def test_cli_rename_ticker_migrates_sqlite_and_notion_and_respects_dry_run(tmp_path: Path) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_db(db_file)
    cfg = _make_full_config(db_file)

    holdings_pages = [
        {
            "id": "pg-oldt",
            "properties": {
                "Ticker": {"type": "title", "title": [{"plain_text": "OLDT"}]},
                "Asset Type": {"type": "select", "select": {"name": "Individual Stock"}},
                "Status": {"type": "select", "select": {"name": "Closed"}},
            },
        }
    ]
    writes: list[tuple[str, str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        body = json.loads(request.content.decode("utf-8"))
        writes.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"id": "pg-oldt"})

    # 1. Dry-run: zero SQLite & Notion writes
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion:
        dry_res = cli.run_rename_ticker(
            cfg,
            "OLDT",
            "NEWT",
            dry_run=True,
            db_path=db_file,
            notion_client=notion,
        )
    assert dry_res.trades_updated == 2
    assert dry_res.holding_migrated is True
    assert dry_res.notion_page_id == "pg-oldt"
    assert writes == []
    with Ledger(db_file) as ledger:
        assert ledger.get_holding("OLDT") is not None
        assert ledger.get_holding("NEWT") is None

    # 2. Live run: atomically renames SQLite & Notion Ticker title
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http_live, sleep_fn=lambda _: None) as notion:
        live_res = cli.run_rename_ticker(
            cfg,
            "OLDT",
            "NEWT",
            dry_run=False,
            db_path=db_file,
            notion_client=notion,
        )
    assert live_res.trades_updated == 2
    assert live_res.notion_renamed is True
    assert len(writes) == 1
    assert writes[0][0] == "PATCH"
    assert writes[0][1] == "/v1/pages/pg-oldt"
    assert writes[0][2]["properties"]["Ticker"]["title"][0]["text"]["content"] == "NEWT"

    with Ledger(db_file) as ledger:
        assert ledger.get_holding("OLDT") is None
        new_h = ledger.get_holding("NEWT")
        assert new_h is not None
        assert new_h.realized_pl_usd == pytest.approx(60.0)
        assert len(ledger.get_trades("NEWT")) == 2


def test_cli_wrapper_subcommands_dispatch_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatched: list[tuple[str, list[str]]] = []

    for cmd_name in (
        "sync-trades",
        "sync-prices",
        "sync-splits",
        "sync-history",
        "sync-monthly",
        "sync-catalysts",
        "backfill",
    ):
        monkeypatch.setitem(
            cli.WRAPPER_COMMANDS,
            cmd_name,
            ("test", lambda args, name=cmd_name: (dispatched.append((name, list(args))) or 0)),
        )
        rc = cli.main([cmd_name, "--dry-run"])
        assert rc == 0

    assert dispatched == [
        ("sync-trades", ["--dry-run"]),
        ("sync-prices", ["--dry-run"]),
        ("sync-splits", ["--dry-run"]),
        ("sync-history", ["--dry-run"]),
        ("sync-monthly", ["--dry-run"]),
        ("sync-catalysts", ["--dry-run"]),
        ("backfill", ["--dry-run"]),
    ]
