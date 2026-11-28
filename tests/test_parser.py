"""Unit tests for Dime! Confirmation Note PDF decryption and text parser."""

from __future__ import annotations

import io
import pytest
from pypdf import PdfReader, PdfWriter

from src.dime_parser import (
    DimeParseError,
    decrypt_pdf_bytes,
    extract_pdf_text,
    parse_confirmation_text,
)


SAMPLE_DIMEBUY_SCHG = """
KKP Dime! Securities Co., Ltd.
Confirmation Note
Order History
Order ID Settlement Date Type Ticker Unit Unit Price Currency Gross Fee WHT Total
013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05
[ARCX] 4,952.24 8.10 0.00 4,960.33
"""

SAMPLE_MULTI_ORDER_WITH_PAGE2_SUMMARY = """
KKP Dime! Securities
Confirmation Note

Order History
013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05
[ARCX] 4,952.24 8.10 0.00 4,960.33
013157 17/11/2026 BUY BRK.B 2.5000000 450.00 USD 1,125.00 1.80 0.00 1,126.80
[NYSE] 37,912.50 60.66 0.00 37,973.16
013158 18/11/2026 SEL NVDA 1.2500000 140.00 USD 175.00 0.30 0.05 174.65
[NASDAQ] 5,950.00 10.20 1.70 5,938.10

Total Buy USD 1,271.81 2.04 0.00 1,273.85
Total Sell USD 175.00 0.30 0.05 174.65
099999 18/11/2026 BUY FAKE 1.0000000 10.00 USD 10.00 0.00 0.00 10.00
[NYSE] 340.00 0.00 0.00 340.00
"""


def test_parse_real_dimebuy_schg_two_line_format() -> None:
    trades = parse_confirmation_text(SAMPLE_DIMEBUY_SCHG)
    assert len(trades) == 1

    trade = trades[0]
    assert trade.order_id == "013156"
    assert trade.trade_date == "2026-11-17"
    assert trade.trade_type == "BUY"
    assert trade.ticker == "SCHG"
    assert trade.shares == pytest.approx(4.4193257)
    assert trade.price_usd == pytest.approx(33.22)
    assert trade.gross_usd == pytest.approx(146.81)
    assert trade.fee_usd == pytest.approx(0.24)
    assert trade.withholding_tax_usd == pytest.approx(0.0)
    assert trade.total_usd == pytest.approx(147.05)
    assert trade.gross_thb == pytest.approx(4952.24)
    assert trade.fee_thb == pytest.approx(8.10)
    assert trade.withholding_tax_thb == pytest.approx(0.0)
    assert trade.total_thb == pytest.approx(4960.33)
    assert trade.fx_rate_at_buy == pytest.approx(4960.33 / 147.05)


def test_parse_multi_order_sel_mapping_comma_numbers_and_ignore_page2_summary() -> None:
    trades = parse_confirmation_text(SAMPLE_MULTI_ORDER_WITH_PAGE2_SUMMARY)
    assert len(trades) == 3

    # Row 1: SCHG BUY
    assert trades[0].order_id == "013156"
    assert trades[0].ticker == "SCHG"
    assert trades[0].trade_type == "BUY"

    # Row 2: BRK.B BUY with comma-formatted USD and THB values and [NYSE] stripped
    assert trades[1].order_id == "013157"
    assert trades[1].ticker == "BRK.B"
    assert trades[1].trade_type == "BUY"
    assert trades[1].gross_usd == pytest.approx(1125.00)
    assert trades[1].total_usd == pytest.approx(1126.80)
    assert trades[1].gross_thb == pytest.approx(37912.50)
    assert trades[1].total_thb == pytest.approx(37973.16)

    # Row 3: SEL mapped to SELL, [NASDAQ] stripped, ISO date converted
    assert trades[2].order_id == "013158"
    assert trades[2].trade_date == "2026-11-18"
    assert trades[2].trade_type == "SELL"
    assert trades[2].ticker == "NVDA"
    assert trades[2].shares == pytest.approx(1.25)
    assert trades[2].withholding_tax_usd == pytest.approx(0.05)
    assert trades[2].total_thb == pytest.approx(5938.10)

    # Confirm nothing after Page 2 summary box ("Total Buy" / "Total Sell") was parsed
    assert all(t.ticker != "FAKE" for t in trades)


def test_parse_snippet_without_order_history_header() -> None:
    snippet = (
        "020001 05/01/2026 SEL VOO 0.5000000 520.00 USD 260.00 0.42 0.00 259.58\n"
        "[ARCX] 8,840.00 14.28 0.00 8,825.72\n"
    )
    trades = parse_confirmation_text(snippet)
    assert len(trades) == 1
    assert trades[0].trade_type == "SELL"
    assert trades[0].trade_date == "2026-01-05"
    assert trades[0].ticker == "VOO"
    assert trades[0].gross_thb == pytest.approx(8840.00)


def test_malformed_second_line_raises_parse_error() -> None:
    bad_text = (
        "Order History\n"
        "013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05\n"
        "NOT_AN_EXCHANGE_LINE\n"
    )
    with pytest.raises(DimeParseError):
        parse_confirmation_text(bad_text)


def _make_blank_pdf(password: str | None = None) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if password:
        writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_decrypt_pdf_bytes_handles_encrypted_and_unencrypted_pdfs() -> None:
    plain_pdf = _make_blank_pdf(password=None)
    stream = decrypt_pdf_bytes(plain_pdf)
    assert not PdfReader(stream).is_encrypted

    encrypted_pdf = _make_blank_pdf(password="secret123")
    with pytest.raises(DimeParseError, match="no DIME_PDF_PASSWORD"):
        decrypt_pdf_bytes(encrypted_pdf, password=None)

    with pytest.raises(DimeParseError, match="Failed to decrypt"):
        decrypt_pdf_bytes(encrypted_pdf, password="wrong")

    decrypted = decrypt_pdf_bytes(encrypted_pdf, password="secret123")
    assert not PdfReader(decrypted).is_encrypted

    # extract_pdf_text should succeed via pdfplumber on decrypted blank PDF
    assert extract_pdf_text(encrypted_pdf, password="secret123") == ""


def test_pdfminer_logger_silenced_to_error() -> None:
    import logging

    assert logging.getLogger("pdfminer").level == logging.ERROR

