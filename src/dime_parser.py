"""PDF decryption and Confirmation Note parser for KKP Dime! Securities.

Critical extraction rule (see AGENTS.md):
- Always use ``pdfplumber`` for text extraction (never ``pypdf`` for text).
- Only use ``pypdf`` to check encryption and decrypt password-protected PDFs
  in-memory into a ``BytesIO`` stream before opening with ``pdfplumber``.
"""

from __future__ import annotations

import io
import logging
import re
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

_NUM = r"[0-9][0-9,]*(?:\.[0-9]+)?"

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


def _parse_number(raw: str) -> float:
    return float(raw.replace(",", "").strip())


def _parse_dime_date(raw: str) -> str:
    try:
        return datetime.strptime(raw.strip(), "%d/%m/%Y").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise DimeParseError(f"Invalid settlement date {raw!r}; expected DD/MM/YYYY") from exc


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


def extract_pdf_text(
    pdf_source: bytes | bytearray | BinaryIO | str | Path,
    password: str | None = None,
) -> str:
    """Decrypt (if needed) and extract full text from a PDF using pdfplumber."""
    raw_bytes = _read_pdf_bytes(pdf_source)
    pdf_stream = decrypt_pdf_bytes(raw_bytes, password=password)

    page_texts: list[str] = []
    with pdfplumber.open(pdf_stream) as pdf:
        for page in pdf.pages:
            extracted = page.extract_text()
            if extracted:
                page_texts.append(extracted)

    return "\n".join(page_texts)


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
