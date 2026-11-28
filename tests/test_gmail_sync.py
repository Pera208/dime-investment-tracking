"""Unit tests for Gmail IMAP ingestion, sync_trades.py, and backfill.py (mocked IMAP)."""

from __future__ import annotations

import imaplib
from email.header import Header
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from src import backfill, sync_trades
from src.config import Config
from src.gmail_client import (
    GmailClient,
    decode_mime_header,
    format_imap_since,
    is_confirmation_subject,
)
from src.ledger import Ledger


PDF_TEXT_BY_TAG: dict[bytes, str] = {
    b"PDF_SCHG_BUY": (
        "Order History\n"
        "013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05\n"
        "[ARCX] 4,952.24 8.10 0.00 4,960.33\n"
    ),
    b"PDF_THAI_MULTI": (
        "Order History\n"
        "013200 18/11/2026 BUY VOO 1.0000000 500.00 USD 500.00 0.80 0.00 500.80\n"
        "[ARCX] 17,000.00 27.20 0.00 17,027.20\n"
        "013201 18/11/2026 SEL SCHG 1.4193257 35.00 USD 49.68 0.08 0.00 49.60\n"
        "[ARCX] 1,689.12 2.72 0.00 1,686.40\n"
    ),
    b"PDF_SCHG_REW": (
        "Order History\n"
        "013250 19/11/2026 REW SCHG 0.5000000 35.00 USD 17.50 0.00 0.00 17.50\n"
        "[ARCX] 595.00 0.00 0.00 595.00\n"
    ),
}


def _build_raw_email(
    *,
    message_id: str,
    subject: str,
    sender: str = "no-reply@dime.co.th",
    encode_subject_utf8: bool = False,
    attachments: list[tuple[str, bytes, str]] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "investor@gmail.com"
    msg["Message-ID"] = message_id
    msg["Date"] = "Tue, 17 Nov 2026 10:00:00 +0700"
    msg["Subject"] = subject
    msg.set_content("Please see attached Dime! document.")

    for filename, payload, maintype_subtype in attachments or []:
        maintype, subtype = maintype_subtype.split("/", 1)
        msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=filename)

    return msg.as_bytes()


class FakeIMAP4SSL:
    """Minimal in-memory mock of imaplib.IMAP4_SSL supporting header peek and RFC822."""

    def __init__(self, messages: list[bytes]) -> None:
        self._messages = {str(idx + 1).encode("ascii"): raw for idx, raw in enumerate(messages)}
        self.logged_in_as: tuple[str, str] | None = None
        self.selected_mailbox: tuple[str, bool] | None = None
        self.search_calls: list[tuple[Any, ...]] = []
        self.fetch_calls: list[tuple[bytes, str]] = []
        self.logged_out: bool = False

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.logged_in_as = (user, password)
        return ("OK", [b"Logged in"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.selected_mailbox = (mailbox, readonly)
        return ("OK", [str(len(self._messages)).encode("ascii")])

    def search(self, charset: str | None, *criteria: str) -> tuple[str, list[bytes]]:
        self.search_calls.append((charset, *criteria))
        ids = b" ".join(self._messages.keys())
        return ("OK", [ids])

    def fetch(self, msg_num: bytes, message_parts: str) -> tuple[str, list[Any]]:
        self.fetch_calls.append((msg_num, message_parts))
        raw = self._messages[msg_num]
        if "HEADER.FIELDS" in message_parts:
            # Return headers only (everything before the blank body separator)
            header_block = raw.split(b"\r\n\r\n", 1)[0]
            if header_block == raw:
                header_block = raw.split(b"\n\n", 1)[0]
            return ("OK", [(b"%s (BODY[HEADER.FIELDS] {%d})" % (msg_num, len(header_block)), header_block), b")"])
        return ("OK", [(b"%s (RFC822 {%d})" % (msg_num, len(raw)), raw), b")"])

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return ("BYE", [b"Logging out"])


@pytest.fixture
def patch_pdf_extractor(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_extract(pdf_source: bytes, password: str | None = None) -> str:
        assert isinstance(pdf_source, bytes)
        return PDF_TEXT_BY_TAG[pdf_source]

    monkeypatch.setattr("src.dime_parser.extract_pdf_text", _fake_extract)


def _sample_emails() -> list[bytes]:
    return [
        # 1. English Confirmation Note with PDF + non-PDF attachment (should keep only PDF)
        _build_raw_email(
            message_id="<msg-en-1@dime.co.th>",
            subject="KKP Dime! Confirmation Note - 17/11/2026",
            attachments=[
                ("dimebuy.pdf", b"PDF_SCHG_BUY", "application/pdf"),
                ("logo.png", b"\x89PNG", "image/png"),
            ],
        ),
        # 2. Monthly Statement (must be ignored by Confirmation Note filter!)
        _build_raw_email(
            message_id="<msg-stmt-1@dime.co.th>",
            subject="สรุปข้อมูลการลงทุนประจำเดือน (Monthly Statement)",
            encode_subject_utf8=True,
            attachments=[("Dimemonth.pdf", b"IGNORED", "application/pdf")],
        ),
        # 3. UTF-8 MIME-encoded Thai subject Confirmation Note
        _build_raw_email(
            message_id="<msg-th-2@dime.co.th>",
            subject="ใบยืนยันการซื้อขายหลักทรัพย์ต่างประเทศ 18/11/2026",
            encode_subject_utf8=True,
            attachments=[("confirm_th.PDF", b"PDF_THAI_MULTI", "application/pdf")],
        ),
        # 4. REW reward confirmation
        _build_raw_email(
            message_id="<msg-en-3@dime.co.th>",
            subject="Confirmation Note (Reward)",
            attachments=[("reward.pdf", b"PDF_SCHG_REW", "application/pdf")],
        ),
    ]


def test_gmail_client_filters_utf8_thai_and_english_subjects_and_formats_since() -> None:
    assert format_imap_since("2026-11-17") == "17-Nov-2026"
    assert is_confirmation_subject("ใบยืนยันการซื้อขายหลักทรัพย์") is True
    assert is_confirmation_subject("KKP Dime Confirmation Note") is True
    assert is_confirmation_subject("Monthly Statement") is False
    assert decode_mime_header(Header("ใบยืนยันการซื้อขาย", "utf-8").encode()) == "ใบยืนยันการซื้อขาย"

    fake_imap = FakeIMAP4SSL(_sample_emails())

    def _factory(host: str, port: int) -> FakeIMAP4SSL:
        assert host == "imap.gmail.com"
        assert port == 993
        return fake_imap

    with GmailClient("user@gmail.com", "app-pass", imap_factory=_factory) as client:
        emails = client.fetch_confirmation_emails(since="2026-11-01")

    assert fake_imap.logged_in_as == ("user@gmail.com", "app-pass")
    assert fake_imap.selected_mailbox == ("INBOX", True)
    assert fake_imap.search_calls == [
        (None, "FROM", '"no-reply@dime.co.th"', "SINCE", "01-Nov-2026")
    ]
    assert fake_imap.logged_out is True

    # Monthly Statement was filtered out -> 3 confirmation emails returned
    assert [e.message_id for e in emails] == [
        "<msg-en-1@dime.co.th>",
        "<msg-th-2@dime.co.th>",
        "<msg-en-3@dime.co.th>",
    ]
    assert "ใบยืนยันการซื้อขาย" in emails[1].subject
    # Only the .pdf attachment was extracted (logo.png skipped)
    assert len(emails[0].attachments) == 1
    assert emails[0].attachments[0].filename == "dimebuy.pdf"


def test_sync_trades_dry_run_makes_zero_db_writes(
    patch_pdf_extractor: None,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "portfolio.db"
    cfg = Config(
        db_path=db_file,
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
        include_fees_in_cost=True,
    )

    # Case 1: DB file does not exist yet -> dry-run must not even create it
    fake_imap_1 = FakeIMAP4SSL(_sample_emails())
    client_1 = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_1)
    with client_1:
        res_1 = sync_trades.run_sync_trades(cfg, dry_run=True, gmail_client=client_1)

    assert not db_file.exists()
    assert res_1.dry_run is True
    assert res_1.emails_processed == 3
    assert len(res_1.new_trades) == 4
    assert {h.ticker for h in res_1.all_holdings} == {"SCHG", "VOO"}

    # Case 2: Existing empty DB file -> dry-run must leave 0 rows in every table
    with Ledger(db_file) as init_ledger:
        assert init_ledger.get_trades() == []

    fake_imap_2 = FakeIMAP4SSL(_sample_emails())
    client_2 = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_2)
    with client_2:
        res_2 = sync_trades.run_sync_trades(cfg, dry_run=True, gmail_client=client_2)

    assert len(res_2.new_trades) == 4
    with Ledger(db_file) as verify_ledger:
        assert verify_ledger.get_trades() == []
        assert verify_ledger.get_all_holdings() == []
        assert verify_ledger.is_email_processed("<msg-en-1@dime.co.th>") is False


def test_sync_trades_live_skips_duplicate_message_ids_and_respects_limit(
    patch_pdf_extractor: None,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "portfolio.db"
    cfg = Config(
        db_path=db_file,
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
        include_fees_in_cost=True,
    )

    # First live run with --limit 1 processes only the first email (<msg-en-1@dime.co.th>)
    fake_imap_1 = FakeIMAP4SSL(_sample_emails())
    client_1 = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_1)
    with client_1:
        r1 = sync_trades.run_sync_trades(cfg, dry_run=False, limit=1, gmail_client=client_1)

    assert r1.emails_processed == 1
    assert r1.emails_skipped == 0
    assert len(r1.new_trades) == 1

    # Second live run with no limit skips the already-processed email and processes remaining 2
    fake_imap_2 = FakeIMAP4SSL(_sample_emails())
    client_2 = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_2)
    with client_2:
        r2 = sync_trades.run_sync_trades(cfg, dry_run=False, gmail_client=client_2)

    assert r2.emails_skipped == 1
    assert r2.emails_processed == 2
    assert len(r2.new_trades) == 3

    # Third run skips all 3 emails at header phase -> ZERO RFC822 downloads!
    fake_imap_3 = FakeIMAP4SSL(_sample_emails())
    client_3 = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_3)
    with client_3:
        r3 = sync_trades.run_sync_trades(cfg, dry_run=False, gmail_client=client_3)

    assert r3.emails_skipped == 3
    assert r3.emails_processed == 0
    assert r3.new_trades == []
    assert all(parts != "(RFC822)" for _, parts in fake_imap_3.fetch_calls)
    assert len(fake_imap_3.fetch_calls) == 4  # Header-only peeks for all 4 emails

    # Verify final SQLite holdings include BUY + partial SELL + REW for SCHG, and BUY for VOO
    with Ledger(db_file) as ledger:
        schg = ledger.get_holding("SCHG")
        voo = ledger.get_holding("VOO")
        assert schg is not None
        assert voo is not None
        # 4.4193257 - 1.4193257 + 0.5 = 3.5 shares
        assert schg.current_shares == pytest.approx(3.5)
        assert schg.status == "Active"
        assert voo.current_shares == pytest.approx(1.0)
        assert voo.cost_usd == pytest.approx(500.80)


def test_backfill_cli_dry_run_prints_holdings_table_with_zero_writes(
    patch_pdf_extractor: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "backfill.db"
    fake_imap = FakeIMAP4SSL(_sample_emails())

    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda host, port: fake_imap)
    monkeypatch.setenv("GMAIL_ADDRESS", "user@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "app-pass")
    monkeypatch.setenv("INCLUDE_FEES_IN_COST", "true")

    exit_code = backfill.main(["--dry-run", "--db", str(db_file)])
    captured = capsys.readouterr().out

    assert exit_code == 0
    assert not db_file.exists()
    assert "DRY-RUN" in captured
    for col in (
        "ticker",
        "current_shares",
        "avg_price_usd",
        "cost_usd",
        "cost_thb",
        "avg_buy_fx",
        "status",
    ):
        assert col in captured
    assert "SCHG" in captured
    assert "VOO" in captured
    assert "Active" in captured


def test_header_first_skips_rfc822_for_non_matching_and_processed_emails() -> None:
    fake_imap = FakeIMAP4SSL(_sample_emails())
    processed = {"<msg-en-1@dime.co.th>"}
    skipped_ids: list[str] = []

    with GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap) as client:
        emails = client.fetch_confirmation_emails(
            skip_message_ids=processed,
            on_skipped=lambda mid, _subj: skipped_ids.append(mid),
        )

    assert skipped_ids == ["<msg-en-1@dime.co.th>"]
    assert [e.message_id for e in emails] == ["<msg-th-2@dime.co.th>", "<msg-en-3@dime.co.th>"]

    rfc822_nums = [num for num, parts in fake_imap.fetch_calls if parts == "(RFC822)"]
    # Msg 1 was already processed, Msg 2 was Monthly Statement -> only Msg 3 and 4 fetched RFC822
    assert rfc822_nums == [b"3", b"4"]


def test_zero_pdf_or_zero_trade_confirmation_warns_and_is_not_marked_processed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    raw_emails = [
        _build_raw_email(
            message_id="<msg-no-pdf@dime.co.th>",
            subject="Confirmation Note - No Attachment",
            attachments=[],
        ),
        _build_raw_email(
            message_id="<msg-empty-pdf@dime.co.th>",
            subject="Confirmation Note - Empty Order History",
            attachments=[("empty.pdf", b"PDF_EMPTY", "application/pdf")],
        ),
    ]
    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_text",
        lambda pdf_source, password=None: "Order History\nTotal Buy USD 0.00\n",
    )

    db_file = tmp_path / "portfolio.db"
    cfg = Config(
        db_path=db_file,
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
        include_fees_in_cost=True,
    )

    fake_imap = FakeIMAP4SSL(raw_emails)
    client = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap)
    with caplog.at_level(logging.WARNING, logger="src.sync_trades"), client:
        res = sync_trades.run_sync_trades(cfg, dry_run=False, gmail_client=client)

    assert res.emails_processed == 2
    assert res.new_trades == []
    assert any("0 PDF attachments" in rec.message for rec in caplog.records)
    assert any("parsed 0 trades" in rec.message for rec in caplog.records)

    with Ledger(db_file) as ledger:
        assert ledger.is_email_processed("<msg-no-pdf@dime.co.th>") is False
        assert ledger.is_email_processed("<msg-empty-pdf@dime.co.th>") is False


def test_non_us_mutual_fund_confirmation_logs_info_and_marks_processed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    raw_emails = [
        _build_raw_email(
            message_id="<msg-mf-th@dime.co.th>",
            subject="ใบยืนยันการซื้อขายหลักทรัพย์ 20/11/2026",
            attachments=[("mf_confirm.pdf", b"PDF_THAI_MF", "application/pdf")],
        ),
        _build_raw_email(
            message_id="<msg-mf-en@dime.co.th>",
            subject="KKP Dime! Confirmation Note - 21/11/2026",
            attachments=[("mf_en.pdf", b"PDF_EN_MF", "application/pdf")],
        ),
    ]
    pdf_map = {
        b"PDF_THAI_MF": "ใบยืนยันการซื้อขายกองทุนรวม\nKKP NDQ100-UH-E 100.00 หน่วย 1,500.00 THB\n",
        b"PDF_EN_MF": "Mutual Fund Confirmation Note\nKKP US500-UH-E 50.00 Units 750.00 THB\n",
    }
    monkeypatch.setattr(
        "src.dime_parser.extract_pdf_text",
        lambda pdf_source, password=None: pdf_map[pdf_source],
    )

    db_file = tmp_path / "portfolio.db"
    cfg = Config(
        db_path=db_file,
        gmail_address="user@gmail.com",
        gmail_app_password="app-pass",
        include_fees_in_cost=True,
    )

    fake_imap_1 = FakeIMAP4SSL(raw_emails)
    client_1 = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_1)
    with caplog.at_level(logging.INFO, logger="src.sync_trades"), client_1:
        res_1 = sync_trades.run_sync_trades(cfg, dry_run=False, gmail_client=client_1)

    assert res_1.emails_processed == 2
    assert res_1.non_us_emails_skipped == 2
    assert res_1.new_trades == []

    info_msgs = [rec.message for rec in caplog.records if rec.levelno == logging.INFO]
    warn_msgs = [rec.message for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert sum("Skipped non-US confirmation note" in m for m in info_msgs) == 2
    assert warn_msgs == []

    # Both non-US emails MUST be marked in processed_emails so they aren't re-downloaded
    with Ledger(db_file) as ledger:
        assert ledger.is_email_processed("<msg-mf-th@dime.co.th>") is True
        assert ledger.is_email_processed("<msg-mf-en@dime.co.th>") is True

    # Second run skips both at header phase with zero RFC822 fetches
    fake_imap_2 = FakeIMAP4SSL(raw_emails)
    client_2 = GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap_2)
    with client_2:
        res_2 = sync_trades.run_sync_trades(cfg, dry_run=False, gmail_client=client_2)

    assert res_2.emails_skipped == 2
    assert res_2.emails_processed == 0
    assert all(parts != "(RFC822)" for _, parts in fake_imap_2.fetch_calls)


def test_gmail_client_fetches_monthly_statements_and_skips_confirmations() -> None:
    from src.gmail_client import is_monthly_statement_subject

    assert is_monthly_statement_subject("[Dime!] สรุปข้อมูลการลงทุนประจำเดือน พ.ย. 2026 | Monthly Statement") is True
    assert is_monthly_statement_subject("KKP Dime! Confirmation Note - 17/11/2026") is False

    fake_imap = FakeIMAP4SSL(_sample_emails())
    with GmailClient("user@gmail.com", "app-pass", imap_factory=lambda h, p: fake_imap) as client:
        statements = client.fetch_monthly_statement_emails()

    assert [e.message_id for e in statements] == ["<msg-stmt-1@dime.co.th>"]
    assert len(statements[0].attachments) == 1
    assert statements[0].attachments[0].filename == "Dimemonth.pdf"
    rfc822_nums = [num for num, parts in fake_imap.fetch_calls if parts == "(RFC822)"]
    assert rfc822_nums == [b"2"]


