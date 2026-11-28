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


def test_non_us_confirmation_markers_detection() -> None:
    from src.dime_parser import is_non_us_confirmation_text

    assert is_non_us_confirmation_text("ใบยืนยันการซื้อขายกองทุนรวม KKP NDQ100-UH-E") is True
    assert is_non_us_confirmation_text("Mutual Fund Confirmation Note\nKKP US500-UH-E") is True
    assert is_non_us_confirmation_text("Order History\n013156 17/11/2026 BUY SCHG") is False


def test_parse_monthly_statement_pages_extracts_mutual_funds_and_offshore_holdings() -> None:
    from src.dime_parser import parse_monthly_statement_pages

    pages = [
        # Page 1: Cover summary + FX
        "KKP Dime! Monthly Statement\nPeriod: Nov 2026\nExchange Rate USD/THB: 33.85\n",
        # Page 2: Mutual Funds
        (
            "Mutual Fund Portfolio (กองทุนรวม)\n"
            "Fund Name Units Average Cost NAV/Unit Total Return (%) Current Value (THB)\n"
            "KKP NDQ100-UH-E 1,250.5000 12.0000 14.4000 +20.00% 18,007.20\n"
            "KKP US500-UH-E 500.0000 15.0000 14.6250 -2.50% 7,312.50\n"
            "Total Mutual Fund 25,319.70\n"
        ),
        # Page 3: Cash / Gold
        "Gold Portfolio\nMTS-GOLD 0.2500 oz\n",
        # Page 4: Thai stocks
        "Thai Equities\nNo holdings\n",
        # Page 5: Offshore US Stock/ETF holdings (part 1)
        (
            "Offshore Securities Portfolio (หลักทรัพย์ต่างประเทศ)\n"
            "Ticker Units Avg Cost Market Price Market Value\n"
            "SCHG [ARCX] Schwab US Large-Cap Growth ETF 4.4193257 33.27 35.00 154.68\n"
            "BRK.B [NYSE] Berkshire Hathaway Inc 2.5000000 450.00 460.00 1,150.00\n"
        ),
        # Page 6: Offshore US Stock/ETF holdings (part 2) + Transaction History stop
        (
            "SNDK [NASDAQ] Sandisk Corp 10.0000000 50.00 55.00 550.00\n"
            "Total Offshore Portfolio 1,854.68\n"
            "Transaction History\n"
            "FAKE 99.0000 10.00 10.00 990.00\n"
        ),
    ]

    parsed = parse_monthly_statement_pages(pages)
    assert parsed.statement_usd_thb == pytest.approx(33.85)

    assert len(parsed.mutual_funds) == 2
    mf1, mf2 = parsed.mutual_funds
    assert mf1.fund_name == "KKP NDQ100-UH-E"
    assert mf1.units == pytest.approx(1250.5)
    assert mf1.avg_cost_thb == pytest.approx(12.0)
    assert mf1.nav_per_unit == pytest.approx(14.4)
    assert mf1.total_return_pct == pytest.approx(0.20)
    assert mf1.current_value_thb == pytest.approx(18007.20)

    assert mf2.fund_name == "KKP US500-UH-E"
    assert mf2.total_return_pct == pytest.approx(-0.025)
    assert mf2.current_value_thb == pytest.approx(7312.50)

    by_ticker = {h.ticker: h.shares for h in parsed.offshore_holdings}
    assert by_ticker == {
        "SCHG": pytest.approx(4.4193257),
        "BRK.B": pytest.approx(2.5),
        "SNDK": pytest.approx(10.0),
    }
    assert "FAKE" not in by_ticker


def test_parse_confirmation_extracts_effective_date_and_falls_back_to_settlement() -> None:
    with_effective = (
        "KKP Dime! Securities Co., Ltd.\n"
        "Confirmation Note\n"
        "Effective Date: 16/11/2026\n"
        "Settlement Date: 17/11/2026\n"
        "Order History\n"
        "013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05\n"
        "[ARCX] 4,952.24 8.10 0.00 4,960.33\n"
    )
    trades_eff = parse_confirmation_text(with_effective)
    assert len(trades_eff) == 1
    # Uses Effective Date (2026-11-16) instead of T+1 Settlement Date (2026-11-17)
    assert trades_eff[0].trade_date == "2026-11-16"

    # Without Effective Date -> falls back to row Settlement Date (2026-11-17)
    trades_fallback = parse_confirmation_text(SAMPLE_DIMEBUY_SCHG)
    assert len(trades_fallback) == 1
    assert trades_fallback[0].trade_date == "2026-11-17"


def test_parse_same_pdf_partial_fills_disambiguates_duplicate_order_id_and_persists_all() -> None:
    from src.ledger import Ledger

    partial_fills_text = (
        "Confirmation Note\n"
        "Effective Date: 18/11/2026\n"
        "Order History\n"
        "013900 19/11/2026 BUY NVDA 1.0000000 140.00 USD 140.00 0.20 0.00 140.20\n"
        "[NASDAQ] 4,760.00 6.80 0.00 4,766.80\n"
        "013900 19/11/2026 BUY NVDA 1.5000000 140.50 USD 210.75 0.30 0.00 211.05\n"
        "[NASDAQ] 7,165.50 10.20 0.00 7,175.70\n"
        "013900 19/11/2026 BUY NVDA 0.5000000 141.00 USD 70.50 0.10 0.00 70.60\n"
        "[NASDAQ] 2,397.00 3.40 0.00 2,400.40\n"
    )
    trades = parse_confirmation_text(partial_fills_text)
    assert [t.order_id for t in trades] == ["013900", "013900#2", "013900#3"]
    assert all(t.trade_date == "2026-11-18" for t in trades)

    # All 3 fills MUST persist cleanly in SQLite without INSERT OR IGNORE dropping fills #2/#3
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        for t in trades:
            assert ledger.record_trade(t) is True
        h = ledger.get_holding("NVDA")
        assert h is not None
        assert h.current_shares == pytest.approx(3.0)
        assert h.cost_usd == pytest.approx(140.20 + 211.05 + 70.60)
        assert h.cost_thb == pytest.approx(4766.80 + 7175.70 + 2400.40)


def test_parse_monthly_statement_page3_cash_and_dividends_including_faux_bold() -> None:
    from src.dime_parser import parse_monthly_statement_pages

    pages = [
        "KKP Dime! Monthly Statement\nPeriod: Nov 2026\nUSD/THB: 33.70\n",
        "Mutual Fund Portfolio\n",
        # Page 3: Offshore Securities Account Monthly Statement with faux-bold doubled tokens
        (
            "Offshore Securities Account Monthly Statement\n"
            "CCaasshh BBaallaannccee 330066..1144 UUSSDD\n"
            "CCuummuullaattiivvee DDiivviiddeennddss 114400..4488 UUSSDD\n"
        ),
        "Thai Equities\n",
        "Offshore Securities Portfolio\n",
    ]
    parsed = parse_monthly_statement_pages(pages)
    assert parsed.page_count == 5
    assert parsed.statement_month == "2026-11"
    assert parsed.cash_usd == pytest.approx(306.14)
    assert parsed.cumulative_dividends_usd == pytest.approx(140.48)


def test_parse_real_dime_spaceless_cash_balance_and_thai_cumulative_dividends() -> None:
    from src.dime_parser import parse_monthly_statement_pages

    pages = [
        "KKP Dime! Monthly Statement\nPeriod: Nov 2026\nUSD/THB: 33.70\n",
        "Mutual Fund Portfolio\n",
        # Page 3 exact spaceless Dime! pdfplumber snippets:
        # 1) Faux-bold spaceless CashBalance followed by next-line 306.14USD
        # 2) Thai cumulative dividends parenthetical with no spaces around 140.48USD
        (
            "Offshore Securities Account Monthly Statement\n"
            "...//CCaasshhBBaallaannccee\n"
            "306.14USD\n"
            "(ไม่รวมเงินปันผลตั้งแต่ลงทุน140.48USD≈4,714.13THB)\n"
        ),
        "Thai Equities\n",
        "Offshore Securities Portfolio\n",
    ]
    parsed = parse_monthly_statement_pages(pages)
    assert parsed.cash_usd == pytest.approx(306.14)
    assert parsed.cumulative_dividends_usd == pytest.approx(140.48)

    # Also verify full-line faux-bold token (e.g., ยยออดดเเงงิินนสสดด//CCaasshhBBaallaannccee -> ยอดเงินสด/CashBalance)
    pages_full_bold = [
        "KKP Dime! Monthly Statement\nPeriod: Nov 2026\n",
        "Mutual Fund Portfolio\n",
        "ยยออดดเเงงิินนสสดด//CCaasshhBBaallaannccee\n\n330066..1144UUSSDD\n",
    ]
    parsed_full_bold = parse_monthly_statement_pages(pages_full_bold)
    assert parsed_full_bold.cash_usd == pytest.approx(306.14)


def test_parse_confirmation_effective_date_on_preceding_line_before_spaceless_label() -> None:
    # Exact Dime! Confirmation Note Page 1 layout where dates sit immediately above "EffectiveDate IssueDate"
    sample = (
        "KKP Dime! Securities Co., Ltd.\n"
        "Confirmation Note\n"
        "16/11/2026 17/11/2026\n"
        "EffectiveDate IssueDate\n"
        "Order History\n"
        "013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05\n"
        "[ARCX] 4,952.24 8.10 0.00 4,960.33\n"
    )
    trades = parse_confirmation_text(sample)
    assert len(trades) == 1
    assert trades[0].trade_date == "2026-11-16"
    assert trades[0].order_id == "013156"
    assert trades[0].ticker == "SCHG"




