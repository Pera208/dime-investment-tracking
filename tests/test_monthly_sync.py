"""Unit tests for Milestone 4: src/sync_monthly.py (Monthly Statement Mutual Funds + US Share Reconciler)."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.config import Config
from src.gmail_client import GmailClient
from src.ledger import Ledger, TradeRecord
from src.notion_sync import NotionSyncClient
from src.sync_monthly import format_monthly_summary, run_sync_monthly
from src.sync_prices import ICT_TZ


SAMPLE_STATEMENT_PAGES = [
    # Page 1: Summary + statement FX
    "KKP Dime! Monthly Statement\nPeriod: Nov 2026\nUSD/THB: 33.75\n",
    # Page 2: Mutual Funds (KKP NDQ100-UH-E synced, KKP US500-UH-E ignored via IGNORED_TICKERS)
    (
        "Mutual Fund Portfolio (กองทุนรวม)\n"
        "Fund Name Units Average Cost NAV/Unit Total Return (%) Current Value (THB)\n"
        "KKP NDQ100-UH-E 1,000.0000 15.0000 17.7000 +18.00% 17,700.00\n"
        "KKP US500-UH-E 250.0000 12.0000 13.2000 +10.00% 3,300.00\n"
        "Total Mutual Fund 21,000.00\n"
    ),
    # Page 3: Gold
    "Gold Portfolio\nMTS-GOLD 0.1000\n",
    # Page 4: Thai Stocks
    "Thai Equities\n",
    # Page 5: Offshore US Stock/ETF share counts (SCHG matches SQLite; SNDK split mismatch!)
    (
        "Offshore Securities Portfolio (หลักทรัพย์ต่างประเทศ)\n"
        "Ticker Units Avg Cost Market Price Market Value\n"
        "SCHG [ARCX] Schwab US Large-Cap Growth ETF 4.4193257 33.27 35.00 154.68\n"
        "SNDK [NASDAQ] Sandisk Corp 10.0000000 50.00 55.00 550.00\n"
    ),
    # Page 6: End of Offshore section
    "Total Offshore Portfolio 704.68\n",
]


def _build_raw_email(
    *,
    message_id: str,
    subject: str,
    attachments: list[tuple[str, bytes, str]],
) -> bytes:
    msg = EmailMessage()
    msg["From"] = "no-reply@dime.co.th"
    msg["To"] = "investor@gmail.com"
    msg["Message-ID"] = message_id
    msg["Date"] = "Sat, 28 Nov 2026 08:00:00 +0700"
    msg["Subject"] = subject
    msg.set_content("Attached is your Dime! Monthly Statement.")
    for filename, payload, mime in attachments:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()


class FakeIMAP4SSL:
    def __init__(self, messages: list[bytes]) -> None:
        self._messages = {str(idx + 1).encode("ascii"): raw for idx, raw in enumerate(messages)}
        self.fetch_calls: list[tuple[bytes, str]] = []

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        return ("OK", [b"Logged in"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        return ("OK", [str(len(self._messages)).encode("ascii")])

    def search(self, charset: str | None, *criteria: str) -> tuple[str, list[bytes]]:
        return ("OK", [b" ".join(self._messages.keys())])

    def fetch(self, msg_num: bytes, message_parts: str) -> tuple[str, list[Any]]:
        self.fetch_calls.append((msg_num, message_parts))
        raw = self._messages[msg_num]
        if "HEADER.FIELDS" in message_parts:
            header_block = raw.split(b"\r\n\r\n", 1)[0]
            if header_block == raw:
                header_block = raw.split(b"\n\n", 1)[0]
            return ("OK", [(b"%s (BODY[HEADER.FIELDS] {%d})" % (msg_num, len(header_block)), header_block), b")"])
        return ("OK", [(b"%s (RFC822 {%d})" % (msg_num, len(raw)), raw), b")"])

    def logout(self) -> tuple[str, list[bytes]]:
        return ("BYE", [b"Bye"])


def _notion_mf_page(
    *,
    page_id: str,
    ticker: str,
    shares: float,
    value_thb: float,
    value_usd: float,
    pl_pct: float,
    status: str = "Active",
    last_synced: str = "2026-10-31T08:00:00+07:00",
) -> dict[str, Any]:
    return {
        "id": page_id,
        "properties": {
            "Ticker": {"type": "title", "title": [{"plain_text": ticker}]},
            "Asset Type": {"type": "select", "select": {"name": "Mutual Fund"}},
            "Status": {"type": "select", "select": {"name": status}},
            "Current Shares": {"type": "number", "number": shares},
            "Value (฿)": {"type": "number", "number": value_thb},
            "Value ($)": {"type": "number", "number": value_usd},
            "P/L %": {"type": "number", "number": pl_pct},
            "Last Synced": {"type": "date", "date": {"start": last_synced}},
        },
    }


def _seed_sqlite(db_path: Path) -> None:
    with Ledger(db_path, include_fees_in_cost=True) as ledger:
        # SCHG matches statement exactly (4.4193257)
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
        # SNDK has 5.0 shares in SQLite vs 10.0 on Statement (2-for-1 split!)
        ledger.record_trade(
            TradeRecord(
                order_id="013200",
                ticker="SNDK",
                trade_date="2026-10-01",
                trade_type="BUY",
                shares=5.0,
                price_usd=100.0,
                gross_usd=500.0,
                fee_usd=0.0,
                total_usd=500.0,
                gross_thb=17000.0,
                total_thb=17000.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )


def test_sync_monthly_updates_mutual_fund_skips_ignored_reconciles_shares_and_respects_dry_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_sqlite(db_file)

    cfg = Config(
        db_path=db_file,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
        include_fees_in_cost=True,
        ignored_tickers=frozenset({"KKP US500-UH-E"}),
    )

    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_pages",
        lambda pdf_source, password=None: list(SAMPLE_STATEMENT_PAGES),
    )

    raw_emails = [
        _build_raw_email(
            message_id="<msg-confirm-ignored@dime.co.th>",
            subject="KKP Dime! Confirmation Note - 20/11/2026",
            attachments=[("confirm.pdf", b"CONFIRM", "application/pdf")],
        ),
        _build_raw_email(
            message_id="<msg-monthly-nov@dime.co.th>",
            subject="[Dime!] สรุปข้อมูลการลงทุนประจำเดือน พ.ย. 2026 | Monthly Statement",
            attachments=[("Dimemonth.pdf", b"MONTHLY_PDF", "application/pdf")],
        ),
    ]

    holdings_pages = [
        _notion_mf_page(
            page_id="pg-ndq100",
            ticker="KKP NDQ100-UH-E",
            shares=900.0,
            value_thb=15000.0,
            value_usd=440.0,
            pl_pct=0.10,
        ),
        _notion_mf_page(
            page_id="pg-us500",
            ticker="KKP US500-UH-E",
            shares=250.0,
            value_thb=3000.0,
            value_usd=88.0,
            pl_pct=0.05,
        ),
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

    fixed_now = datetime(2026, 11, 28, 9, 0, 0, tzinfo=ICT_TZ)

    # 1. Dry-run: ZERO Notion writes and ZERO SQLite processed_emails writes, but warnings still logged
    fake_imap_dry = FakeIMAP4SSL(raw_emails)
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_dry) as gmail,
        NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion,
        caplog.at_level(logging.WARNING, logger="src.sync_monthly"),
    ):
        dry_res = run_sync_monthly(
            cfg,
            dry_run=True,
            gmail_client=gmail,
            notion_client=notion,
            fx_fetcher=lambda: 34.0,
            now_ict=fixed_now,
        )

    assert recorded_writes == []
    assert dry_res.funds_updated == 1
    assert dry_res.funds_ignored == 1
    assert dry_res.offshore_checked == 2
    assert len(dry_res.discrepancies) == 1
    assert dry_res.discrepancies[0].ticker == "SNDK"
    assert dry_res.discrepancies[0].statement_shares == pytest.approx(10.0)
    assert dry_res.discrepancies[0].sqlite_shares == pytest.approx(5.0)
    assert any("SNDK" in rec.message and "10.0000000" in rec.message for rec in caplog.records)
    assert not any("SCHG" in rec.message for rec in caplog.records)

    with Ledger(db_file) as ledger:
        assert ledger.is_email_processed("<msg-monthly-nov@dime.co.th>") is False

    # 2. Live run: patches ONLY KKP NDQ100-UH-E (never ignored KKP US500-UH-E) and marks email processed
    fake_imap_live = FakeIMAP4SSL(raw_emails)
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_live) as gmail,
        NotionSyncClient("ntn_test", client=http_live, sleep_fn=lambda _: None) as notion,
    ):
        live_res = run_sync_monthly(
            cfg,
            dry_run=False,
            gmail_client=gmail,
            notion_client=notion,
            fx_fetcher=lambda: 34.0,
            now_ict=fixed_now,
        )

    assert len(recorded_writes) == 1
    method, path, body = recorded_writes[0]
    assert method == "PATCH"
    assert path == "/v1/pages/pg-ndq100"
    props = body["properties"]
    assert props["Current Shares"]["number"] == pytest.approx(1000.0)
    assert props["Value (฿)"]["number"] == pytest.approx(17700.0)
    assert props["Value ($)"]["number"] == pytest.approx(round(17700.0 / 34.0, 2))
    assert props["P/L %"]["number"] == pytest.approx(0.18)
    assert props["Last Synced"]["date"]["start"] == "2026-11-28T09:00:00+07:00"
    assert "P/L ($)" not in props
    assert live_res.funds_updated == 1
    assert live_res.funds_ignored == 1

    with Ledger(db_file) as ledger:
        assert ledger.is_email_processed("<msg-monthly-nov@dime.co.th>") is True

    # 3. Second live run skips the already-processed Monthly Statement at header phase (0 RFC822 fetches)
    recorded_writes.clear()
    fake_imap_again = FakeIMAP4SSL(raw_emails)
    http_again = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_again) as gmail,
        NotionSyncClient("ntn_test", client=http_again, sleep_fn=lambda _: None) as notion,
    ):
        res_again = run_sync_monthly(
            cfg,
            dry_run=False,
            gmail_client=gmail,
            notion_client=notion,
            fx_fetcher=lambda: 34.0,
            now_ict=fixed_now,
        )

    assert res_again.emails_skipped == 1
    assert res_again.emails_processed == 0
    assert recorded_writes == []
    assert all(parts != "(RFC822)" for _, parts in fake_imap_again.fetch_calls)

    summary_text = format_monthly_summary(live_res)
    assert "KKP NDQ100-UH-E" in summary_text
    assert "SNDK" in summary_text


def test_sync_monthly_local_pdf_diff_skips_unchanged_and_falls_back_to_statement_fx(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_sqlite(db_file)
    dummy_pdf = tmp_path / "Dimemonth.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4 dummy")

    cfg = Config(
        db_path=db_file,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        ignored_tickers=frozenset({"KKP US500-UH-E"}),
    )

    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_pages",
        lambda pdf_source, password=None: list(SAMPLE_STATEMENT_PAGES),
    )

    # Already matches statement FX 33.75 -> 17700 / 33.75 = 524.4444 -> 524.44 -> MUST DIFF-SKIP
    holdings_pages = [
        _notion_mf_page(
            page_id="pg-ndq100",
            ticker="KKP NDQ100-UH-E",
            shares=1000.0,
            value_thb=17700.0,
            value_usd=round(17700.0 / 33.75, 2),
            pl_pct=0.18,
            status="Active",
        )
    ]
    writes: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        writes.append(request.url.path)
        return httpx.Response(200, json={"id": "pg-ndq100"})

    def _failing_fx() -> float:
        raise RuntimeError("offline")

    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http, sleep_fn=lambda _: None) as notion:
        res = run_sync_monthly(
            cfg,
            dry_run=False,
            pdf_path=dummy_pdf,
            notion_client=notion,
            fx_fetcher=_failing_fx,
        )

    assert res.usd_thb == pytest.approx(33.75)
    assert res.funds_updated == 0
    assert res.funds_unchanged == 1
    assert writes == []


def test_faux_bold_real_monthly_statement_lines_and_whitespace_normalized_matching(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.dime_parser import _dedupe_faux_bold_line, parse_monthly_statement_text

    raw_mf_line = (
        "KKKKPPNNDDQQ110000--UUHH--EE 0.90% 408.0352 17.1554 18.0900 "
        "++55..4455%% ++338811..3355 77,,338811..3366"
    )
    raw_ignored_mf_line = (
        "KKKKPPUUSS550000--UUHH--EE 0.50% 200.0000 12.0000 13.0000 "
        "++88..3333%% ++220000..0000 22,,660000..0000"
    )
    raw_offshore_line = (
        "SSCCHHGG 10.62% 28.0564373 30.79 34.32 ++1111..4455%% ++9988..9911 996622..9900"
    )

    assert _dedupe_faux_bold_line(raw_mf_line) == (
        "KKPNDQ100-UH-E 0.90% 408.0352 17.1554 18.0900 +5.45% +381.35 7,381.36"
    )
    assert _dedupe_faux_bold_line(raw_offshore_line) == (
        "SCHG 10.62% 28.0564373 30.79 34.32 +11.45% +98.91 962.90"
    )

    joined_statement_text = (
        "Mutual Fund Portfolio (กองทุนรวม)\n"
        f"{raw_mf_line}\n"
        f"{raw_ignored_mf_line}\n"
        "Offshore Securities Portfolio (หลักทรัพย์ต่างประเทศ)\n"
        f"{raw_offshore_line}\n"
    )
    parsed = parse_monthly_statement_text(joined_statement_text)
    assert len(parsed.mutual_funds) == 2
    mf = parsed.mutual_funds[0]
    assert mf.fund_name == "KKPNDQ100-UH-E"
    assert mf.units == pytest.approx(408.0352)
    assert mf.avg_cost_thb == pytest.approx(17.1554)
    assert mf.nav_per_unit == pytest.approx(18.09)
    assert mf.total_return_pct == pytest.approx(0.0545)
    assert mf.current_value_thb == pytest.approx(7381.36)

    assert len(parsed.offshore_holdings) == 1
    assert parsed.offshore_holdings[0].ticker == "SCHG"
    assert parsed.offshore_holdings[0].shares == pytest.approx(28.0564373)

    # End-to-end sync: KKPNDQ100-UH-E matches Notion's "KKP NDQ100-UH-E",
    # and KKPUS500-UH-E matches IGNORED_TICKERS="KKP US500-UH-E"
    db_file = tmp_path / "portfolio.db"
    with Ledger(db_file, include_fees_in_cost=True) as ledger:
        ledger.record_trade(
            TradeRecord(
                order_id="019999",
                ticker="SCHG",
                trade_date="2026-11-17",
                trade_type="BUY",
                shares=28.0564373,
                price_usd=30.79,
                gross_usd=863.86,
                fee_usd=0.0,
                total_usd=863.86,
                gross_thb=29371.24,
                total_thb=29371.24,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )

    dummy_pdf = tmp_path / "real_monthly.pdf"
    dummy_pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_pages",
        lambda pdf_source, password=None: [
            "KKP Dime! Monthly Statement\nUSD/THB: 34.00\n",
            f"Mutual Fund Portfolio\n{raw_mf_line}\n{raw_ignored_mf_line}\n",
            "Gold\n",
            "Thai\n",
            f"Offshore Securities Portfolio\n{raw_offshore_line}\n",
        ],
    )

    cfg = Config(
        db_path=db_file,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        ignored_tickers=frozenset({"KKP US500-UH-E"}),
    )

    holdings_pages = [
        _notion_mf_page(
            page_id="pg-ndq-spaced",
            ticker="KKP NDQ100-UH-E",
            shares=350.0,
            value_thb=6000.0,
            value_usd=176.47,
            pl_pct=0.02,
        ),
        _notion_mf_page(
            page_id="pg-us500-spaced",
            ticker="KKP US500-UH-E",
            shares=200.0,
            value_thb=2500.0,
            value_usd=73.53,
            pl_pct=0.05,
        ),
    ]
    recorded_patches: list[tuple[str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.method == "PATCH":
            recorded_patches.append((request.url.path, json.loads(request.content.decode("utf-8"))))
            return httpx.Response(200, json={"id": request.url.path.split("/")[-1]})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    http = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with NotionSyncClient("ntn_test", client=http, sleep_fn=lambda _: None) as notion:
        res = run_sync_monthly(
            cfg,
            dry_run=False,
            pdf_path=dummy_pdf,
            notion_client=notion,
            fx_fetcher=lambda: 34.0,
            now_ict=datetime(2026, 11, 28, 9, 30, 0, tzinfo=ICT_TZ),
        )

    assert res.funds_updated == 1
    assert res.funds_ignored == 1
    assert res.funds_unmatched == 0
    assert res.offshore_checked == 1
    assert res.discrepancies == []

    assert len(recorded_patches) == 1
    path, body = recorded_patches[0]
    assert path == "/v1/pages/pg-ndq-spaced"
    props = body["properties"]
    assert props["Current Shares"]["number"] == pytest.approx(408.0352)
    assert props["Value (฿)"]["number"] == pytest.approx(7381.36)
    assert props["Value ($)"]["number"] == pytest.approx(round(7381.36 / 34.0, 2))
    assert props["P/L %"]["number"] == pytest.approx(0.0545)


def test_sync_monthly_defaults_to_latest_email_only_and_logs_subject_and_pdf_filename(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_file = tmp_path / "portfolio.db"
    with Ledger(db_file, include_fees_in_cost=True) as ledger:
        # Current SQLite reflects Nov shares (10.0), whereas Sept (2.0) and Oct (5.0) are older
        ledger.record_trade(
            TradeRecord(
                order_id="SCHG-NOV",
                ticker="SCHG",
                trade_date="2026-11-15",
                trade_type="BUY",
                shares=10.0,
                price_usd=34.0,
                gross_usd=340.0,
                fee_usd=0.0,
                total_usd=340.0,
                gross_thb=11560.0,
                total_thb=11560.0,
                fee_thb=0.0,
                fx_rate_at_buy=34.0,
            )
        )

    cfg = Config(
        db_path=db_file,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
    )

    pages_by_payload: dict[bytes, list[str]] = {
        b"SEPT_PDF": [
            "KKP Dime! Monthly Statement\nUSD/THB: 34.00\n",
            "Offshore Securities Portfolio\nSSCCHHGG 10.00% 2.0000000 30.00 31.00 +3.33% +2.00 62.00\n",
        ],
        b"OCT_PDF": [
            "KKP Dime! Monthly Statement\nUSD/THB: 34.00\n",
            "Offshore Securities Portfolio\nSSCCHHGG 10.00% 5.0000000 31.00 32.00 +3.23% +5.00 160.00\n",
        ],
        b"NOV_PDF": [
            "KKP Dime! Monthly Statement\nUSD/THB: 34.00\n",
            "Offshore Securities Portfolio\nSSCCHHGG 10.00% 10.0000000 34.00 35.00 +2.94% +10.00 350.00\n",
        ],
    }

    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_pages",
        lambda pdf_source, password=None: list(pages_by_payload[pdf_source]),
    )

    # IMAP order: oldest -> newest (1=Sept, 2=Oct, 3=Nov)
    raw_emails = [
        _build_raw_email(
            message_id="<msg-monthly-sep@dime.co.th>",
            subject="[Dime!] สรุปข้อมูลการลงทุนประจำเดือน ก.ย. 2026 | Monthly Statement",
            attachments=[("Dime_2026_09.pdf", b"SEPT_PDF", "application/pdf")],
        ),
        _build_raw_email(
            message_id="<msg-monthly-oct@dime.co.th>",
            subject="[Dime!] สรุปข้อมูลการลงทุนประจำเดือน ต.ค. 2026 | Monthly Statement",
            attachments=[("Dime_2026_10.pdf", b"OCT_PDF", "application/pdf")],
        ),
        _build_raw_email(
            message_id="<msg-monthly-nov@dime.co.th>",
            subject="[Dime!] สรุปข้อมูลการลงทุนประจำเดือน พ.ย. 2026 | Monthly Statement",
            attachments=[("Dime_2026_11.pdf", b"NOV_PDF", "application/pdf")],
        ),
    ]

    # 1. Default run (scan_all=False): selects ONLY Nov (msg 3), never downloads Sept/Oct RFC822,
    #    has 0 false discrepancies, and logs matched subject + PDF filename at INFO level.
    imap_latest = FakeIMAP4SSL(raw_emails)
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: imap_latest) as gmail,
        caplog.at_level(logging.INFO, logger="src.sync_monthly"),
    ):
        res_latest = run_sync_monthly(
            cfg,
            dry_run=False,
            gmail_client=gmail,
            now_ict=datetime(2026, 11, 28, 9, 0, 0, tzinfo=ICT_TZ),
        )

    assert res_latest.emails_matched == 1
    assert res_latest.emails_processed == 1
    assert res_latest.pdfs_parsed == 1
    assert res_latest.offshore_checked == 1
    assert res_latest.discrepancies == []

    # Verify ONLY msg 3 (Nov) had its RFC822 body downloaded
    rfc822_nums = [num for num, parts in imap_latest.fetch_calls if parts == "(RFC822)"]
    assert rfc822_nums == [b"3"]

    # Verify INFO log contains both the matched subject and the PDF filename
    info_messages = [rec.message for rec in caplog.records if rec.levelno == logging.INFO]
    assert any(
        "พ.ย. 2026" in msg and "Dime_2026_11.pdf" in msg
        for msg in info_messages
    )

    # 2. Second default run: Nov is already processed -> skips cleanly WITHOUT falling back to Oct/Sept!
    caplog.clear()
    imap_second = FakeIMAP4SSL(raw_emails)
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: imap_second) as gmail,
        caplog.at_level(logging.INFO, logger="src.sync_monthly"),
    ):
        res_second = run_sync_monthly(
            cfg,
            dry_run=False,
            gmail_client=gmail,
            now_ict=datetime(2026, 11, 28, 9, 5, 0, tzinfo=ICT_TZ),
        )

    assert res_second.emails_skipped == 1
    assert res_second.emails_processed == 0
    assert res_second.discrepancies == []
    assert all(parts != "(RFC822)" for _, parts in imap_second.fetch_calls)

    # 3. With scan_all=True (--all): scans the remaining older unprocessed statements (Sept & Oct)
    imap_all = FakeIMAP4SSL(raw_emails)
    with GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: imap_all) as gmail:
        res_all = run_sync_monthly(
            cfg,
            dry_run=True,
            scan_all=True,
            gmail_client=gmail,
            now_ict=datetime(2026, 11, 28, 9, 10, 0, tzinfo=ICT_TZ),
        )

    assert res_all.emails_skipped == 1  # Nov skipped
    assert res_all.emails_processed == 2  # Sept & Oct processed
    assert len(res_all.discrepancies) == 2


def test_monthly_statement_continues_past_common_stock_subtotal_into_page_6_etfs() -> None:
    from src.dime_parser import parse_monthly_statement_pages

    pages = [
        "KKP Dime! Monthly Statement\nUSD/THB: 33.70\n",
        "Mutual Fund Portfolio\n",
        "Gold\n",
        "Thai\n",
        # Page 5: Common Stocks + "รวม Common Stock" subtotal (MUST NOT stop parsing!)
        (
            "Offshore Securities Portfolio (หลักทรัพย์ต่างประเทศ)\n"
            "Common Stock\n"
            "SSNNDDKK 0.52% 0.3249232 30.77 35.00 ++1133..7755%% ++11..3377 1111..3377\n"
            "NNVVDDAA 5.10% 3.5000000 120.00 140.00 ++1166..6677%% ++7700..0000 449900..0000\n"
            "รวม Common Stock 5.62% 501.37\n"
        ),
        # Page 6: กองทุน ETF section with all 6 ETFs + Transaction History footer (SHOULD stop there)
        (
            "กองทุน ETF\n"
            "AAVVDDVV 4.10% 6.1234567 65.00 70.00 ++77..6699%% ++3300..6622 442288..6644\n"
            "AAVVUUVV 4.20% 4.5000000 90.00 95.00 ++55..5566%% ++2222..5500 442277..5500\n"
            "JJAAAAAA 8.00% 15.0000000 50.50 50.70 ++00..4400%% ++33..0000 776600..5500\n"
            "SSCCHHGG 10.62% 28.0564373 30.79 34.32 ++1111..4455%% ++9988..9911 996622..9900\n"
            "SSGGOOVV 9.50% 9.2500000 100.30 100.50 ++00..2200%% ++11..8855 992299..6633\n"
            "VVOOOO 25.00% 4.1234567 510.00 550.00 ++77..8844%% ++116644..9944 22,,226677..9900\n"
            "รวม กองทุน ETF 61.42% 5,777.07\n"
            "Transaction History (รายการซื้อขาย)\n"
            "AAPL 1.00% 99.0000000 200.00 210.00 +5.00% +990.00 20,790.00\n"
        ),
    ]

    parsed = parse_monthly_statement_pages(pages)
    shares_by_ticker = {h.ticker: h.shares for h in parsed.offshore_holdings}

    # Both Page 5 Common Stocks AND all 6 Page 6 ETFs must be present
    assert set(shares_by_ticker.keys()) == {
        "SNDK",
        "NVDA",
        "AVDV",
        "AVUV",
        "JAAA",
        "SCHG",
        "SGOV",
        "VOO",
    }
    assert shares_by_ticker["SNDK"] == pytest.approx(0.3249232)
    assert shares_by_ticker["NVDA"] == pytest.approx(3.5)
    assert shares_by_ticker["AVDV"] == pytest.approx(6.1234567)
    assert shares_by_ticker["AVUV"] == pytest.approx(4.5)
    assert shares_by_ticker["JAAA"] == pytest.approx(15.0)
    assert shares_by_ticker["SCHG"] == pytest.approx(28.0564373)
    assert shares_by_ticker["SGOV"] == pytest.approx(9.25)
    assert shares_by_ticker["VOO"] == pytest.approx(4.1234567)
    # Row after "Transaction History" must NOT be included
    assert "AAPL" not in shares_by_ticker


def test_sync_monthly_persists_page3_cash_dividends_upserts_usd_cash_and_logs_zero_mf_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_file = tmp_path / "portfolio.db"
    _seed_sqlite(db_file)

    cfg = Config(
        db_path=db_file,
        notion_token="ntn_test",
        notion_holdings_db_id="db-holdings",
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
    )

    # Monthly Statement with 0 Mutual Funds (triggers diagnostic WARNING) + Page 3 Cash & Dividends
    pages_no_mf = [
        "KKP Dime! Monthly Statement\nPeriod: Nov 2026\nUSD/THB: 34.00\n",
        "Mutual Fund Portfolio\nNo mutual funds held\n",
        (
            "Offshore Securities Account Monthly Statement\n"
            "CCaasshh BBaallaannccee 330066..1144 UUSSDD\n"
            "CCuummuullaattiivvee DDiivviiddeennddss 114400..4488 UUSSDD\n"
        ),
        "Thai Equities\n",
        "Offshore Securities Portfolio\nSCHG [ARCX] Schwab 4.4193257 33.27 35.00 154.68\n",
    ]
    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_pages",
        lambda pdf_source, password=None: list(pages_no_mf),
    )

    raw_emails = [
        _build_raw_email(
            message_id="<msg-monthly-cash@dime.co.th>",
            subject="[Dime!] Monthly Statement Nov 2026",
            attachments=[("Dime_Nov2026.pdf", b"CASH_PDF", "application/pdf")],
        )
    ]

    holdings_pages: list[dict[str, Any]] = []
    recorded_writes: list[tuple[str, str, dict[str, Any]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/databases/db-holdings/query":
            return httpx.Response(200, json={"results": holdings_pages, "has_more": False})
        if request.method in {"POST", "PATCH"}:
            body = json.loads(request.content.decode("utf-8"))
            recorded_writes.append((request.method, request.url.path, body))
            return httpx.Response(200, json={"id": "pg-usd-cash"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    fixed_now = datetime(2026, 11, 28, 10, 0, 0, tzinfo=ICT_TZ)

    # 1. Dry-run: WOULD_CREATE USD-CASH, zero writes to Notion or SQLite, logs 0-MF diagnostic WARNING
    imap_dry = FakeIMAP4SSL(raw_emails)
    http_dry = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: imap_dry) as gmail,
        NotionSyncClient("ntn_test", client=http_dry, sleep_fn=lambda _: None) as notion,
        caplog.at_level(logging.WARNING, logger="src.sync_monthly"),
    ):
        dry_res = run_sync_monthly(
            cfg,
            dry_run=True,
            gmail_client=gmail,
            notion_client=notion,
            fx_fetcher=lambda: 34.0,
            now_ict=fixed_now,
        )

    assert recorded_writes == []
    assert dry_res.cash_usd == pytest.approx(306.14)
    assert dry_res.cumulative_dividends_usd == pytest.approx(140.48)
    assert dry_res.statement_month == "2026-11"
    assert dry_res.cash_action == "WOULD_CREATE"
    assert any(
        "0 mutual funds" in rec.message
        and "Monthly Statement Nov 2026" in rec.message
        and "Dime_Nov2026.pdf" in rec.message
        and "pages=5" in rec.message
        for rec in caplog.records
    )

    with Ledger(db_file) as ledger:
        assert ledger.get_monthly_snapshots() == []

    # 2. Live run: stores monthly_snapshots in SQLite and creates USD-CASH row in Notion
    imap_live = FakeIMAP4SSL(raw_emails)
    http_live = httpx.Client(base_url="https://api.notion.com/v1", transport=httpx.MockTransport(_handler))
    with (
        GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: imap_live) as gmail,
        NotionSyncClient("ntn_test", client=http_live, sleep_fn=lambda _: None) as notion,
    ):
        live_res = run_sync_monthly(
            cfg,
            dry_run=False,
            gmail_client=gmail,
            notion_client=notion,
            fx_fetcher=lambda: 34.0,
            now_ict=fixed_now,
        )

    assert live_res.cash_action == "CREATED"
    assert len(recorded_writes) == 1
    method, path, body = recorded_writes[0]
    assert method == "POST"
    assert path == "/v1/pages"
    props = body["properties"]
    assert props["Ticker"]["title"][0]["text"]["content"] == "USD-CASH"
    assert props["Asset Type"]["select"]["name"] == "Cash"
    assert props["Status"]["select"]["name"] == "Active"
    assert props["Current Shares"]["number"] == pytest.approx(306.14)
    assert props["Cost ($)"]["number"] == pytest.approx(306.14)
    assert props["Current Price USD"]["number"] == pytest.approx(1.0)
    assert props["Value ($)"]["number"] == pytest.approx(306.14)
    assert props["Value (฿)"]["number"] == pytest.approx(round(306.14 * 34.0, 2))
    assert props["P/L %"]["number"] == 0.0
    assert props["Notes"]["rich_text"][0]["text"]["content"] == "As of 2026-11 statement"
    assert props["Last Synced"]["date"]["start"] == "2026-11-28T10:00:00+07:00"

    with Ledger(db_file) as ledger:
        snap = ledger.get_latest_monthly_snapshot()
        assert snap is not None
        assert snap.statement_month == "2026-11"
        assert snap.cash_usd == pytest.approx(306.14)
        assert snap.cumulative_dividends_usd == pytest.approx(140.48)

    summary = format_monthly_summary(live_res)
    assert "306.14" in summary
    assert "140.48" in summary


def test_monthly_statement_parses_spaced_signs_from_ubuntu_pdfplumber() -> None:
    from src.dime_parser import _parse_pct_decimal, parse_monthly_statement_text

    statement_text = (
        "Mutual Fund Portfolio (กองทุนรวม)\n"
        "KKP NDQ100-UH-E 0.90% 408.0352 17.1554 18.0900 + 5.45% + 381.35 7,381.36\n"
        "KKP US500-UH-E 99.10% 58,205.6426 13.7444 14.0112 + 1.94% + 15,529.27 815,530.90\n"
        "Offshore Securities Portfolio (หลักทรัพย์ต่างประเทศ)\n"
        "SCHG 10.62% 28.0564373 30.79 34.32 + 11.45% + 98.91 962.90\n"
        "NVDA 5.10% 3.5000000 140.00 135.00 - 3.57% - 17.50 472.50\n"
    )

    parsed = parse_monthly_statement_text(statement_text)
    assert len(parsed.mutual_funds) == 2

    ndq, us500 = parsed.mutual_funds
    assert ndq.fund_name == "KKP NDQ100-UH-E"
    assert ndq.units == pytest.approx(408.0352)
    assert ndq.avg_cost_thb == pytest.approx(17.1554)
    assert ndq.nav_per_unit == pytest.approx(18.09)
    assert ndq.total_return_pct == pytest.approx(0.0545)
    assert ndq.current_value_thb == pytest.approx(7381.36)

    assert us500.fund_name == "KKP US500-UH-E"
    assert us500.units == pytest.approx(58205.6426)
    assert us500.avg_cost_thb == pytest.approx(13.7444)
    assert us500.nav_per_unit == pytest.approx(14.0112)
    assert us500.total_return_pct == pytest.approx(0.0194)
    assert us500.current_value_thb == pytest.approx(815530.90)

    offshore_by_ticker = {h.ticker: h.shares for h in parsed.offshore_holdings}
    assert offshore_by_ticker == {
        "SCHG": pytest.approx(28.0564373),
        "NVDA": pytest.approx(3.5),
    }

    assert _parse_pct_decimal("+ 5.45%") == pytest.approx(0.0545)
    assert _parse_pct_decimal("- 3.57%") == pytest.approx(-0.0357)






def test_statement_accepts_four_digit_years_outside_old_regex_and_wider_fx() -> None:
    from src.dime_parser import parse_monthly_statement_pages

    statement = parse_monthly_statement_pages(["January 2100\n1 USD = 123.45 THB"])
    assert statement.statement_month == "2100-01"
    assert statement.statement_usd_thb == pytest.approx(123.45)
