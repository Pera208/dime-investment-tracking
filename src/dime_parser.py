"""PDF decryption, Confirmation Note parser, and Monthly Statement parser for KKP Dime!.

Critical extraction rule (see AGENTS.md):
- Always use ``pdfplumber`` for text extraction (never ``pypdf`` for text).
- Only use ``pypdf`` to check encryption and decrypt password-protected PDFs
  in-memory into a ``BytesIO`` stream before opening with ``pdfplumber``.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

import pdfplumber
from pypdf import PdfReader, PdfWriter

logging.getLogger("pdfminer").setLevel(logging.ERROR)


class DimeParseError(ValueError):
    """Raised when a Dime! PDF cannot be decrypted or parsed cleanly."""


TX_TYPE_MAP: dict[str, str] = {
    "BUY": "BUY",
    "SEL": "SELL",
    "SELL": "SELL",
    "REW": "REW",
    "EXC": "EXC",
    "EXP": "EXP",
}

NON_US_CONFIRMATION_MARKERS: tuple[str, ...] = (
    "กองทุนรวม",
    "mutual fund",
    "หน่วยลงทุน",
    "หุ้นไทย",
    "หลักทรัพย์ไทย",
    "thai stock",
)

_NUM = r"[0-9][0-9,]*(?:\.[0-9]+)?"
_SIGNED_NUM = r"[+-]?[0-9][0-9,]*(?:\.[0-9]+)?"
_SIGNED_PCT = r"(?:\([0-9][0-9,]*(?:\.[0-9]+)?%?\)|[+-]?[0-9][0-9,]*(?:\.[0-9]+)?%)"

_ORDER_HISTORY_HEADER_RE = re.compile(r"\border\s+history\b", re.IGNORECASE)
_SUMMARY_STOP_RE = re.compile(
    r"^(?:total\s+(?:buy|sell)\b|order\s+summary\b|summary\s+of\b|net\s+settlement\b)",
    re.IGNORECASE,
)

# Line 1: Order ID, DD/MM/YYYY, Type, Ticker, Unit, Unit Price, Currency,
#         Gross USD, Fee incl. VAT USD, Withholding Tax USD, Total USD
_LINE1_RE = re.compile(
    rf"^(?P<order_id>[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*)\s+"
    rf"(?P<date>\d{{2}}/\d{{2}}/\d{{4}})\s+"
    rf"(?P<tx_type>BUY|SEL|SELL|REW|EXC|EXP)\s+"
    rf"(?P<ticker>[A-Z0-9][A-Z0-9.\-]*)\s+"
    rf"(?P<shares>{_NUM})\s+"
    rf"(?P<price_usd>{_NUM})\s+"
    rf"(?P<currency>[A-Z]{{3}})\s+"
    rf"(?P<gross_usd>{_NUM})\s+"
    rf"(?P<fee_usd>{_NUM})\s+"
    rf"(?P<wht_usd>{_NUM})\s+"
    rf"(?P<total_usd>{_NUM})$",
    re.IGNORECASE,
)

# Line 2: [Exchange], Gross THB, Fee incl. VAT THB, Withholding Tax THB, Total THB
_LINE2_RE = re.compile(
    rf"^\[(?P<exchange>[^\]]+)\]\s+"
    rf"(?P<gross_thb>{_NUM})\s+"
    rf"(?P<fee_thb>{_NUM})\s+"
    rf"(?P<wht_thb>{_NUM})\s+"
    rf"(?P<total_thb>{_NUM})$"
)

# Monthly Statement patterns
_MF_SECTION_HEADER_RE = re.compile(r"(?:mutual\s+fund|กองทุนรวม)", re.IGNORECASE)
_MF_SECTION_STOP_RE = re.compile(
    r"^(?:total\b|subtotal\b|grand\s+total\b|รวม)",
    re.IGNORECASE,
)
_MF_OTHER_SECTION_RE = re.compile(
    r"^(?:offshore\b|us\s+stock|หลักทรัพย์ต่างประเทศ|gold\b|ทองคำ|thai\b|หุ้นไทย|"
    r"common\s+stock\b|กองทุน\s*etf|transaction\s+history\b|order\s+history\b|รายการซื้อขาย)",
    re.IGNORECASE,
)
_MF_IGNORED_PREFIXES = (
    "total",
    "subtotal",
    "grand total",
    "รวม",
    "fund name",
    "mutual fund",
    "summary",
    "portfolio",
)

# Primary Page 2 Mutual Fund row:
# Fund Name | [Weight %] | Units | Average Cost | NAV/Unit | Total Return (%) | [Return THB] | Current Value (THB)
_MF_ROW_PRIMARY_RE = re.compile(
    rf"^(?P<fund_name>[A-Z0-9][A-Za-z0-9\s\-&()./]+?)\s+"
    rf"(?:{_NUM}%\s+)?"
    rf"(?P<units>{_NUM})\s+"
    rf"(?P<avg_cost>{_NUM})\s+"
    rf"(?P<nav>{_NUM})\s+"
    rf"(?P<ret_pct>{_SIGNED_PCT})\s+"
    rf"(?:(?:\({_NUM}\)|{_SIGNED_NUM})\s+)?"
    rf"(?P<value_thb>{_NUM})(?:\s*THB)?$",
    re.IGNORECASE,
)

# Alternate Page 2 Mutual Fund row where Current Value precedes Return THB + Return (%)
_MF_ROW_ALT_RE = re.compile(
    rf"^(?P<fund_name>[A-Z0-9][A-Za-z0-9\s\-&()./]+?)\s+"
    rf"(?:{_NUM}%\s+)?"
    rf"(?P<units>{_NUM})\s+"
    rf"(?P<avg_cost>{_NUM})\s+"
    rf"(?P<nav>{_NUM})\s+"
    rf"(?P<value_thb>{_NUM})\s+"
    rf"(?:(?:\({_NUM}\)|{_SIGNED_NUM})\s+)?"
    rf"(?P<ret_pct>{_SIGNED_PCT})$",
    re.IGNORECASE,
)

_OFFSHORE_SECTION_HEADER_RE = re.compile(
    r"(?:offshore\s+(?:securities|stock|equity|portfolio)|us\s+stock|หลักทรัพย์ต่างประเทศ|กองทุน\s*etf)",
    re.IGNORECASE,
)
_OFFSHORE_SECTION_STOP_RE = re.compile(
    r"^(?:transaction\s+history\b|order\s+history\b|รายการซื้อขาย|ประวัติการซื้อขาย|cash\s+movement\b|dividend\s+history\b|เงินปันผล)",
    re.IGNORECASE,
)
_OFFSHORE_SUBTOTAL_SKIP_RE = re.compile(
    r"^(?:total\b|subtotal\b|grand\s+total\b|รวม)",
    re.IGNORECASE,
)
_OFFSHORE_ROW_RE = re.compile(
    rf"^(?P<ticker>[A-Z][A-Z0-9.\-]{{0,9}})"
    rf"(?:\s+\[[^\]]+\])?"
    rf"(?:\s+(?![0-9])[A-Za-z0-9&.,'()/\-\s]+?)?"
    rf"(?:\s+{_NUM}%)?"
    rf"\s+(?P<shares>{_NUM})"
    rf"\s+(?:USD\s+)?{_NUM}"
    rf"\s+(?:USD\s+)?{_NUM}",
)
_NON_TICKER_WORDS = frozenset(
    {
        "TOTAL",
        "SUBTOTAL",
        "GRAND",
        "USD",
        "THB",
        "PAGE",
        "DATE",
        "CASH",
        "UNIT",
        "UNITS",
        "TICKER",
        "SYMBOL",
        "NAME",
        "EQUITY",
        "ETF",
        "STOCK",
        "NO",
        "FX",
        "NET",
        "SUMMARY",
        "OFFSHORE",
        "PORTFOLIO",
        "SECURITY",
        "SECURITIES",
        "MUTUAL",
        "FUND",
        "GOLD",
        "ACCOUNT",
        "STATEMENT",
        "PERIOD",
        "MARKET",
        "AVG",
        "COST",
        "PRICE",
        "VALUE",
    }
)

_STATEMENT_FX_RE = re.compile(
    r"(?:USD\s*/\s*THB\s*[:=]?\s*|1\s*USD\s*=\s*|Exchange\s+Rate[^0-9]{0,20})([0-9]{2}\.[0-9]+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedTrade:
    """A single trade extracted from a Dime! Confirmation Note Order History."""

    order_id: str
    ticker: str
    trade_date: str  # ISO YYYY-MM-DD
    trade_type: str  # BUY, SELL, REW, EXC, EXP
    shares: float
    price_usd: float
    gross_usd: float
    fee_usd: float
    withholding_tax_usd: float
    total_usd: float
    gross_thb: float
    fee_thb: float
    withholding_tax_thb: float
    total_thb: float
    fx_rate_at_buy: float


@dataclass(frozen=True)
class MutualFundHolding:
    """A single Mutual Fund holding row extracted from Monthly Statement Page 2."""

    fund_name: str
    units: float
    avg_cost_thb: float
    nav_per_unit: float
    total_return_pct: float  # Decimal (e.g., 0.18 for +18.00%)
    current_value_thb: float


@dataclass(frozen=True)
class OffshoreHoldingSnapshot:
    """An Offshore US Stock/ETF holding share count extracted from Monthly Statement Pages 5–6."""

    ticker: str
    shares: float


@dataclass(frozen=True)
class ParsedMonthlyStatement:
    """Parsed contents of a KKP Dime! Monthly Statement PDF."""

    mutual_funds: tuple[MutualFundHolding, ...]
    offshore_holdings: tuple[OffshoreHoldingSnapshot, ...]
    statement_usd_thb: float | None = None


def _parse_number(raw: str) -> float:
    return float(raw.replace(",", "").strip())


def _parse_pct_decimal(raw: str) -> float:
    cleaned = raw.strip()
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    cleaned = cleaned.rstrip("%").replace(",", "").strip()
    value = float(cleaned) / 100.0
    return -abs(value) if negative else value


def _parse_dime_date(raw: str) -> str:
    try:
        return datetime.strptime(raw.strip(), "%d/%m/%Y").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise DimeParseError(f"Invalid settlement date {raw!r}; expected DD/MM/YYYY") from exc


def is_non_us_confirmation_text(text: str) -> bool:
    """Return True if extracted Confirmation Note text matches Thai Mutual Fund / non-US markers."""
    lowered = text.lower()
    return any(marker in lowered for marker in NON_US_CONFIRMATION_MARKERS)


def _read_pdf_bytes(pdf_source: bytes | bytearray | BinaryIO | str | Path) -> bytes:
    if isinstance(pdf_source, (bytes, bytearray)):
        return bytes(pdf_source)
    if isinstance(pdf_source, (str, Path)):
        return Path(pdf_source).read_bytes()
    if hasattr(pdf_source, "read"):
        data = pdf_source.read()
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        raise DimeParseError("PDF stream must return bytes.")
    raise TypeError(f"Unsupported pdf_source type: {type(pdf_source)!r}")


def decrypt_pdf_bytes(pdf_bytes: bytes, password: str | None = None) -> io.BytesIO:
    """Return an in-memory BytesIO stream ready for pdfplumber.

    If the PDF is encrypted, decrypts it in-memory using ``pypdf`` and writes
    an unencrypted copy into a ``BytesIO`` buffer. Never extracts text via pypdf.
    """
    raw_stream = io.BytesIO(pdf_bytes)
    reader = PdfReader(raw_stream)

    if not reader.is_encrypted:
        raw_stream.seek(0)
        return raw_stream

    if not password:
        raise DimeParseError("PDF is password-protected but no DIME_PDF_PASSWORD was provided.")

    decrypt_result = reader.decrypt(password)
    if not decrypt_result:
        raise DimeParseError("Failed to decrypt PDF with the provided password.")

    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)

    decrypted_stream = io.BytesIO()
    writer.write(decrypted_stream)
    decrypted_stream.seek(0)
    return decrypted_stream


def extract_pdf_pages(
    pdf_source: bytes | bytearray | BinaryIO | str | Path,
    password: str | None = None,
) -> list[str]:
    """Decrypt (if needed) and extract per-page text from a PDF using pdfplumber."""
    raw_bytes = _read_pdf_bytes(pdf_source)
    pdf_stream = decrypt_pdf_bytes(raw_bytes, password=password)

    pages: list[str] = []
    with pdfplumber.open(pdf_stream) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text() or "")
    return pages


def extract_pdf_text(
    pdf_source: bytes | bytearray | BinaryIO | str | Path,
    password: str | None = None,
) -> str:
    """Decrypt (if needed) and extract full text from a PDF using pdfplumber."""
    pages = extract_pdf_pages(pdf_source, password=password)
    return "\n".join(p for p in pages if p)


def parse_confirmation_text(text: str) -> list[ParsedTrade]:
    """Parse all 2-line Order History entries from extracted confirmation text.

    - Maps ``SEL`` -> ``SELL`` and normalizes ``BUY`` -> ``BUY``.
    - Strips/ignores the ``[Exchange]`` prefix on line 2.
    - Converts ``DD/MM/YYYY`` dates to ISO ``YYYY-MM-DD``.
    - Parses comma-formatted numbers (e.g., ``4,952.24``).
    - Ignores the Page 2 summary box (``Total Buy`` / ``Total Sell``).
    """
    lines = [line.strip() for line in text.splitlines()]

    has_order_history_header = any(_ORDER_HISTORY_HEADER_RE.search(line) for line in lines)
    in_order_history = not has_order_history_header

    trades: list[ParsedTrade] = []
    idx = 0
    total_lines = len(lines)

    while idx < total_lines:
        line = lines[idx]
        if not line:
            idx += 1
            continue

        if not in_order_history:
            if _ORDER_HISTORY_HEADER_RE.search(line):
                in_order_history = True
            idx += 1
            continue

        if _SUMMARY_STOP_RE.match(line):
            break

        m1 = _LINE1_RE.match(line)
        if not m1:
            idx += 1
            continue

        # Find the next non-empty line for the paired Line 2 ([Exchange] + THB amounts)
        next_idx = idx + 1
        while next_idx < total_lines and not lines[next_idx]:
            next_idx += 1

        if next_idx >= total_lines:
            raise DimeParseError(
                f"Expected paired THB line after order {m1.group('order_id')}, reached end of text."
            )

        m2 = _LINE2_RE.match(lines[next_idx])
        if not m2:
            raise DimeParseError(
                f"Malformed line 2 for order {m1.group('order_id')}: {lines[next_idx]!r}"
            )

        raw_tx_type = m1.group("tx_type").upper()
        trade_type = TX_TYPE_MAP[raw_tx_type]
        gross_usd = _parse_number(m1.group("gross_usd"))
        fee_usd = _parse_number(m1.group("fee_usd"))
        wht_usd = _parse_number(m1.group("wht_usd"))
        total_usd = _parse_number(m1.group("total_usd"))

        gross_thb = _parse_number(m2.group("gross_thb"))
        fee_thb = _parse_number(m2.group("fee_thb"))
        wht_thb = _parse_number(m2.group("wht_thb"))
        total_thb = _parse_number(m2.group("total_thb"))

        if total_usd > 0:
            fx_rate = total_thb / total_usd
        elif gross_usd > 0:
            fx_rate = gross_thb / gross_usd
        else:
            fx_rate = 0.0

        trades.append(
            ParsedTrade(
                order_id=m1.group("order_id").strip(),
                ticker=m1.group("ticker").strip().upper(),
                trade_date=_parse_dime_date(m1.group("date")),
                trade_type=trade_type,
                shares=_parse_number(m1.group("shares")),
                price_usd=_parse_number(m1.group("price_usd")),
                gross_usd=gross_usd,
                fee_usd=fee_usd,
                withholding_tax_usd=wht_usd,
                total_usd=total_usd,
                gross_thb=gross_thb,
                fee_thb=fee_thb,
                withholding_tax_thb=wht_thb,
                total_thb=total_thb,
                fx_rate_at_buy=fx_rate,
            )
        )
        idx = next_idx + 1

    return trades


def parse_confirmation_pdf(
    pdf_source: bytes | bytearray | BinaryIO | str | Path,
    password: str | None = None,
) -> list[ParsedTrade]:
    """Extract text with pdfplumber and parse all Confirmation Note trades."""
    text = extract_pdf_text(pdf_source, password=password)
    return parse_confirmation_text(text)


# ---------------------------------------------------------------------------
# Monthly Statement parsing (Page 2 Mutual Funds + Pages 5–6 Offshore Stocks)
# ---------------------------------------------------------------------------


def _dedupe_faux_bold_line(line: str) -> str:
    """Collapse Dime! Monthly Statement faux-bold tokens where every character is doubled.

    Replaces any whitespace-delimited token ``t`` where ``len(t) >= 2``,
    ``len(t) % 2 == 0``, and ``t[0::2] == t[1::2]`` with ``t[::2]``.
    """
    tokens = [
        t[::2] if (len(t) >= 2 and len(t) % 2 == 0 and t[0::2] == t[1::2]) else t
        for t in line.split()
    ]
    return " ".join(tokens)


def _dedupe_faux_bold_text(text: str) -> str:
    return "\n".join(_dedupe_faux_bold_line(line) for line in text.splitlines())


def _parse_mutual_funds_from_text(
    text: str,
    *,
    require_header: bool = False,
) -> list[MutualFundHolding]:
    lines = [line.strip() for line in text.splitlines()]
    has_header = any(_MF_SECTION_HEADER_RE.search(line) for line in lines)
    if require_header and not has_header:
        return []
    in_section = not has_header

    results: list[MutualFundHolding] = []
    seen_names: set[str] = set()

    for line in lines:
        if not line:
            continue

        if not in_section:
            if _MF_SECTION_HEADER_RE.search(line):
                in_section = True
            continue

        if _MF_OTHER_SECTION_RE.match(line):
            break

        if _MF_SECTION_STOP_RE.match(line):
            if results:
                break
            continue

        match = _MF_ROW_PRIMARY_RE.match(line) or _MF_ROW_ALT_RE.match(line)
        if not match:
            continue

        fund_name = " ".join(match.group("fund_name").split()).strip()
        lowered = fund_name.lower()
        if any(lowered.startswith(prefix) for prefix in _MF_IGNORED_PREFIXES):
            continue

        key = fund_name.upper()
        if key in seen_names:
            continue
        seen_names.add(key)

        results.append(
            MutualFundHolding(
                fund_name=fund_name,
                units=_parse_number(match.group("units")),
                avg_cost_thb=_parse_number(match.group("avg_cost")),
                nav_per_unit=_parse_number(match.group("nav")),
                total_return_pct=_parse_pct_decimal(match.group("ret_pct")),
                current_value_thb=_parse_number(match.group("value_thb")),
            )
        )

    return results


def _parse_offshore_holdings_from_text(
    text: str,
    *,
    exclude_names: frozenset[str] = frozenset(),
) -> list[OffshoreHoldingSnapshot]:
    lines = [line.strip() for line in text.splitlines()]
    has_header = any(_OFFSHORE_SECTION_HEADER_RE.search(line) for line in lines)
    in_section = not has_header

    results: list[OffshoreHoldingSnapshot] = []
    seen_tickers: set[str] = set()

    for line in lines:
        if not line:
            continue

        if not in_section:
            if _OFFSHORE_SECTION_HEADER_RE.search(line):
                in_section = True
            continue

        if _OFFSHORE_SECTION_STOP_RE.match(line):
            if results:
                break
            continue

        # Skip Common Stock / ETF subtotals (e.g., "รวม Common Stock ...") without stopping,
        # so parsing continues into the Page 6 กองทุน ETF / ETF section.
        if _OFFSHORE_SUBTOTAL_SKIP_RE.match(line):
            continue

        # Skip lines that look like 2-line Confirmation Note order rows (DD/MM/YYYY)
        if re.search(r"\b\d{2}/\d{2}/\d{4}\b", line):
            continue

        match = _OFFSHORE_ROW_RE.match(line)
        if not match:
            continue

        ticker = match.group("ticker").strip().upper()
        if ticker in _NON_TICKER_WORDS or ticker in exclude_names or ticker in seen_tickers:
            continue

        shares = _parse_number(match.group("shares"))
        seen_tickers.add(ticker)
        results.append(OffshoreHoldingSnapshot(ticker=ticker, shares=shares))

    return results


def parse_monthly_statement_pages(pages: Sequence[str]) -> ParsedMonthlyStatement:
    """Parse Mutual Fund holdings (Page 2) and Offshore US share counts (Pages 5–6)."""
    cleaned_pages = [_dedupe_faux_bold_text(page) for page in pages]
    full_text = "\n".join(cleaned_pages)

    fx_match = _STATEMENT_FX_RE.search(full_text)
    statement_usd_thb = float(fx_match.group(1)) if fx_match else None

    # Mutual Funds: prefer Page 2 (index 1) when multi-page, with header-gated fallback
    if len(cleaned_pages) >= 2:
        page2 = cleaned_pages[1]
        page2_is_offshore_only = (
            bool(_OFFSHORE_SECTION_HEADER_RE.search(page2))
            and not bool(_MF_SECTION_HEADER_RE.search(page2))
        )
        mutual_funds = (
            []
            if page2_is_offshore_only
            else _parse_mutual_funds_from_text(page2, require_header=False)
        )
        if not mutual_funds:
            mutual_funds = _parse_mutual_funds_from_text(full_text, require_header=True)
    else:
        mutual_funds = _parse_mutual_funds_from_text(full_text, require_header=False)

    mf_names = frozenset(mf.fund_name.upper() for mf in mutual_funds)

    # Offshore US Stock/ETF holdings: prefer Pages 5–6 (indices 4..5+) when present
    if len(cleaned_pages) >= 5:
        offshore_text = "\n".join(cleaned_pages[4:])
        offshore_holdings = _parse_offshore_holdings_from_text(
            offshore_text,
            exclude_names=mf_names,
        )
    else:
        # Single-text or short snippet: require an Offshore section header so MF rows aren't misread
        if _OFFSHORE_SECTION_HEADER_RE.search(full_text):
            offshore_holdings = _parse_offshore_holdings_from_text(
                full_text,
                exclude_names=mf_names,
            )
        else:
            offshore_holdings = []

    return ParsedMonthlyStatement(
        mutual_funds=tuple(mutual_funds),
        offshore_holdings=tuple(offshore_holdings),
        statement_usd_thb=statement_usd_thb,
    )


def parse_monthly_statement_text(text: str) -> ParsedMonthlyStatement:
    """Parse a Monthly Statement from joined text (supports form-feed page breaks)."""
    pages = text.split("\f") if "\f" in text else [text]
    return parse_monthly_statement_pages(pages)


def parse_monthly_statement_pdf(
    pdf_source: bytes | bytearray | BinaryIO | str | Path,
    password: str | None = None,
) -> ParsedMonthlyStatement:
    """Decrypt (if needed), extract pages with pdfplumber, and parse a Monthly Statement PDF."""
    pages = extract_pdf_pages(pdf_source, password=password)
    return parse_monthly_statement_pages(pages)
