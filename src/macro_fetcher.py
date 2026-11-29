"""Live Federal Reserve (FOMC) and BLS (US CPI) macro calendar fetcher with JSON fallback.

Fetches official schedules via ``httpx`` with a short timeout and browser-like User-Agent:
- Federal Reserve FOMC Calendar: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
- BLS US CPI Schedule: https://www.bls.gov/schedule/news_release/cpi.htm

If either source fails (network error, HTTP error, or zero parsed dates), logs a warning and
falls back independently to ``src/macro_calendar.json`` for that source.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

NY_TZ = ZoneInfo("America/New_York")

FED_FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_CPI_URL = "https://www.bls.gov/schedule/news_release/cpi.htm"
FRED_CPI_RELEASE_DATES_URL = "https://api.stlouisfed.org/fred/release/dates"
FRED_CPI_RELEASE_ID = 10
DEFAULT_MACRO_CALENDAR_PATH = Path(__file__).resolve().parent / "macro_calendar.json"
DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HTML_HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
FRED_API_HEADERS: dict[str, str] = {
    "User-Agent": "dime-investment-tracking/1.0",
    "Accept": "application/json",
}

_API_KEY_PARAM_RE = re.compile(r"(api_key=)[^&\s'\"]+", re.IGNORECASE)

_HTML_VOID_TAGS = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }
)

_MONTH_NUM_MAP: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_MONTH_SHORT_NAMES: dict[int, str] = {
    1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
    7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec",
}

_MONTH_FULL_NAMES: dict[int, str] = {
    1: "January", 2: "February", 3: "March", 4: "April", 5: "May", 6: "June",
    7: "July", 8: "August", 9: "September", 10: "October", 11: "November", 12: "December",
}

_FOMC_YEAR_HEADING_RE = re.compile(r"\b(20\d{2})\s+FOMC\s+Meetings?\b", re.IGNORECASE)
_DAY_RANGE_RE = re.compile(r"(\d{1,2})\s*[-–—]\s*(\d{1,2})")
_SINGLE_DAY_RE = re.compile(r"\b(\d{1,2})\b")
_REF_MONTH_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(20\d{2})\b")
_BLS_RELEASE_DATE_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")


@dataclass(frozen=True)
class RawMacroEvent:
    """Normalized macro calendar entry prior to window filtering."""

    event_date: date
    event: str
    details: str
    event_key: str  # MACRO:FOMC:YYYY-MM-DD or MACRO:CPI:YYYY-MM-DD


def format_macro_event_datetime(event_date: date, event_key: str) -> str:
    """Format a Macro event date as timezone-aware ISO-8601 in America/New_York (EST/EDT).

    - FOMC Rate Decision -> ``14:00:00`` ET (e.g., ``2026-12-09T14:00:00-05:00``)
    - US CPI Release     -> ``08:30:00`` ET (e.g., ``2026-12-10T08:30:00-05:00``)
    """
    upper_key = event_key.strip().upper()
    if upper_key.startswith("MACRO:FOMC:"):
        return datetime(
            event_date.year, event_date.month, event_date.day, 14, 0, 0, tzinfo=NY_TZ
        ).isoformat()
    if upper_key.startswith("MACRO:CPI:"):
        return datetime(
            event_date.year, event_date.month, event_date.day, 8, 30, 0, tzinfo=NY_TZ
        ).isoformat()
    return event_date.isoformat()


def _parse_month_token(token: str) -> int | None:
    cleaned = token.strip().rstrip(".").lower()
    return _MONTH_NUM_MAP.get(cleaned)


class _FomcCalendarHTMLParser(HTMLParser):
    """Lightweight HTML parser for Federal Reserve ``fomccalendars.htm``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[int, str, str]] = []
        self._current_year: int | None = None
        self._pending_month: str | None = None

        self._heading_depth = 0
        self._heading_buf: list[str] = []

        self._month_depth = 0
        self._month_buf: list[str] = []

        self._date_depth = 0
        self._date_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HTML_VOID_TAGS:
            return
        attr_map = dict(attrs)
        classes = set((attr_map.get("class") or "").split())

        if self._heading_depth > 0:
            self._heading_depth += 1
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"} or "panel-heading" in classes:
            self._heading_depth = 1
            self._heading_buf = []

        if self._month_depth > 0:
            self._month_depth += 1
        elif "fomc-meeting__month" in classes:
            self._month_depth = 1
            self._month_buf = []

        if self._date_depth > 0:
            self._date_depth += 1
        elif "fomc-meeting__date" in classes:
            self._date_depth = 1
            self._date_buf = []

    def handle_endtag(self, tag: str) -> None:
        if self._heading_depth > 0:
            self._heading_depth -= 1
            if self._heading_depth == 0:
                text = " ".join("".join(self._heading_buf).split())
                match = _FOMC_YEAR_HEADING_RE.search(text)
                if match:
                    self._current_year = int(match.group(1))
                    self._pending_month = None

        if self._month_depth > 0:
            self._month_depth -= 1
            if self._month_depth == 0:
                self._pending_month = " ".join("".join(self._month_buf).split())

        if self._date_depth > 0:
            self._date_depth -= 1
            if self._date_depth == 0:
                date_text = " ".join("".join(self._date_buf).split())
                if self._current_year is not None and self._pending_month:
                    self.rows.append((self._current_year, self._pending_month, date_text))
                self._pending_month = None

    def handle_data(self, data: str) -> None:
        if self._heading_depth > 0:
            self._heading_buf.append(data)
        if self._month_depth > 0:
            self._month_buf.append(data)
        if self._date_depth > 0:
            self._date_buf.append(data)


def parse_fed_fomc_html(html_text: str) -> list[RawMacroEvent]:
    """Parse scheduled FOMC meeting statement dates from Federal Reserve HTML."""
    parser = _FomcCalendarHTMLParser()
    parser.feed(html_text)
    parser.close()

    events_by_key: dict[str, RawMacroEvent] = {}
    for year, month_str, date_str in parser.rows:
        lowered_date = date_str.lower()
        if "unscheduled" in lowered_date or "cancel" in lowered_date:
            continue

        month_parts = [p for p in re.split(r"[/\-]", month_str) if p.strip()]
        months = [m for m in (_parse_month_token(p) for p in month_parts) if m is not None]
        if not months:
            continue

        has_sep = "*" in date_str
        range_match = _DAY_RANGE_RE.search(date_str)
        if range_match:
            day1 = int(range_match.group(1))
            day = int(range_match.group(2))
            if len(months) >= 2 and day < day1:
                month = months[-1]
                target_year = year + 1 if (months[0] == 12 and month == 1) else year
            else:
                month = months[0]
                target_year = year
        else:
            single_match = _SINGLE_DAY_RE.search(date_str)
            if not single_match:
                continue
            day = int(single_match.group(1))
            month = months[-1] if len(months) >= 2 else months[0]
            target_year = year

        try:
            meeting_date = date(target_year, month, day)
        except ValueError:
            continue

        event_key = f"MACRO:FOMC:{meeting_date.isoformat()}"
        details = (
            "Federal Reserve FOMC policy statement, SEP/Dot Plot & press conference (14:00 ET)"
            if has_sep
            else "Federal Reserve FOMC policy statement & press conference (14:00 ET)"
        )
        events_by_key[event_key] = RawMacroEvent(
            event_date=meeting_date,
            event="FOMC Rate Decision",
            details=details,
            event_key=event_key,
        )

    return sorted(events_by_key.values(), key=lambda e: (e.event_date, e.event_key))


class _BlsCpiHTMLParser(HTMLParser):
    """Lightweight HTML table parser for BLS ``schedule/news_release/cpi.htm``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_rows: list[list[str]] = []
        self._in_tr = False
        self._current_row: list[str] = []
        self._in_td = False
        self._cell_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._in_tr = True
            self._current_row = []
        elif tag in {"td", "th"} and self._in_tr:
            self._in_td = True
            self._cell_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._in_td:
            self._in_td = False
            self._current_row.append(" ".join("".join(self._cell_buf).split()))
        elif tag == "tr" and self._in_tr:
            self._in_tr = False
            if self._current_row:
                self.table_rows.append(self._current_row)
            self._current_row = []

    def handle_data(self, data: str) -> None:
        if self._in_td:
            self._cell_buf.append(data)


def _parse_bls_release_date(text: str) -> date | None:
    iso_match = _ISO_DATE_RE.search(text)
    if iso_match:
        try:
            return date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        except ValueError:
            return None

    m = _BLS_RELEASE_DATE_RE.search(text)
    if not m:
        return None
    month = _parse_month_token(m.group(1))
    if month is None:
        return None
    try:
        return date(int(m.group(3)), month, int(m.group(2)))
    except ValueError:
        return None


def parse_bls_cpi_html(html_text: str) -> list[RawMacroEvent]:
    """Parse BLS US CPI release dates (Reference Month + Release Date) from official HTML."""
    parser = _BlsCpiHTMLParser()
    parser.feed(html_text)
    parser.close()

    events_by_key: dict[str, RawMacroEvent] = {}
    for row in parser.table_rows:
        if len(row) < 2:
            continue
        ref_cell, rel_cell = row[0], row[1]
        ref_match = _REF_MONTH_RE.search(ref_cell)
        if not ref_match:
            continue
        ref_month_num = _parse_month_token(ref_match.group(1))
        if ref_month_num is None:
            continue
        ref_year = int(ref_match.group(2))

        release_date = _parse_bls_release_date(rel_cell)
        if release_date is None:
            continue

        short_ref = f"{_MONTH_SHORT_NAMES[ref_month_num]} {ref_year}"
        full_ref = f"{_MONTH_FULL_NAMES[ref_month_num]} {ref_year}"
        event_key = f"MACRO:CPI:{release_date.isoformat()}"
        events_by_key[event_key] = RawMacroEvent(
            event_date=release_date,
            event=f"US CPI Release ({short_ref})",
            details=f"BLS Consumer Price Index for {full_ref} (08:30 ET)",
            event_key=event_key,
        )

    return sorted(events_by_key.values(), key=lambda e: (e.event_date, e.event_key))


def _redact_api_key(text: str, secret: str = "") -> str:
    """Redact any ``api_key=...`` parameter or raw secret value from error/log messages."""
    redacted = _API_KEY_PARAM_RE.sub(r"\1REDACTED", text)
    if secret:
        redacted = redacted.replace(secret, "REDACTED")
    return redacted


def parse_fred_cpi_json(payload: Mapping[str, Any]) -> list[RawMacroEvent]:
    """Parse FRED ``release/dates`` JSON payload for US CPI (release_id=10).

    Derives the reference month as the calendar month prior to each release date
    (e.g., ``2026-12-10`` -> ``Nov 2026`` / ``November 2026``; ``2027-01-13`` ->
    ``Dec 2026`` / ``December 2026``).
    """
    if not isinstance(payload, Mapping):
        return []
    raw_dates = payload.get("release_dates")
    if not isinstance(raw_dates, list):
        return []

    events_by_key: dict[str, RawMacroEvent] = {}
    for entry in raw_dates:
        if not isinstance(entry, Mapping):
            continue
        raw_date = str(entry.get("date") or "").strip()
        if not raw_date:
            continue
        try:
            release_date = date.fromisoformat(raw_date[:10])
        except ValueError:
            continue

        if release_date.month == 1:
            ref_year = release_date.year - 1
            ref_month_num = 12
        else:
            ref_year = release_date.year
            ref_month_num = release_date.month - 1

        short_ref = f"{_MONTH_SHORT_NAMES[ref_month_num]} {ref_year}"
        full_ref = f"{_MONTH_FULL_NAMES[ref_month_num]} {ref_year}"
        event_key = f"MACRO:CPI:{release_date.isoformat()}"
        events_by_key[event_key] = RawMacroEvent(
            event_date=release_date,
            event=f"US CPI Release ({short_ref})",
            details=f"BLS Consumer Price Index for {full_ref} (08:30 ET)",
            event_key=event_key,
        )

    return sorted(events_by_key.values(), key=lambda e: (e.event_date, e.event_key))


def load_static_macro_events(
    macro_calendar_path: str | Path | None = None,
) -> list[RawMacroEvent]:
    """Load fallback macro events from ``src/macro_calendar.json``."""
    path = Path(macro_calendar_path) if macro_calendar_path is not None else DEFAULT_MACRO_CALENDAR_PATH
    if not path.exists():
        logger.warning("Macro calendar fallback file not found at %s; returning empty list.", path)
        return []

    raw_data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw_data, list):
        raise ValueError(f"Expected a JSON list in {path}")

    events: list[RawMacroEvent] = []
    for entry in raw_data:
        if not isinstance(entry, dict):
            continue
        raw_date = str(entry.get("date") or "").strip()
        event_title = str(entry.get("event") or "").strip()
        details = str(entry.get("details") or "").strip()
        event_key = str(entry.get("event_key") or "").strip()
        if not raw_date or not event_title or not event_key:
            continue
        try:
            parsed_date = date.fromisoformat(raw_date[:10])
        except ValueError:
            logger.warning("Skipping macro entry with invalid date %r: %s", raw_date, event_key)
            continue
        events.append(
            RawMacroEvent(
                event_date=parsed_date,
                event=event_title,
                details=details,
                event_key=event_key,
            )
        )
    return events


def fetch_macro_events(
    *,
    macro_calendar_path: str | Path | None = None,
    use_live: bool = True,
    fred_api_key: str = "",
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> list[RawMacroEvent]:
    """Fetch official FOMC + US CPI schedules live, falling back per-source to static JSON.

    If ``use_live`` is ``False``, loads directly from ``src/macro_calendar.json``.
    Otherwise:
    - FOMC: fetches Federal Reserve ``fomccalendars.htm``, falling back to static JSON.
    - US CPI: tries FRED API (``release_id=10``) first when ``fred_api_key`` is configured,
      then BLS ``cpi.htm``, and finally ``src/macro_calendar.json``.
    """
    static_events = load_static_macro_events(macro_calendar_path)
    if not use_live:
        return static_events

    static_fomc = [e for e in static_events if e.event_key.upper().startswith("MACRO:FOMC:")]
    static_cpi = [e for e in static_events if e.event_key.upper().startswith("MACRO:CPI:")]
    static_other = [
        e
        for e in static_events
        if not e.event_key.upper().startswith(("MACRO:FOMC:", "MACRO:CPI:"))
    ]

    owns_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        follow_redirects=True,
    )

    fomc_events: list[RawMacroEvent] = []
    cpi_events: list[RawMacroEvent] = []
    clean_fred_key = fred_api_key.strip()
    try:
        # 1. Federal Reserve FOMC Calendar
        try:
            resp_fed = http.get(FED_FOMC_URL, headers=BROWSER_HTML_HEADERS)
            resp_fed.raise_for_status()
            parsed_fomc = parse_fed_fomc_html(resp_fed.text)
            if parsed_fomc:
                fomc_events = parsed_fomc
            else:
                logger.warning(
                    "Parsed 0 FOMC dates from %s; falling back to static macro_calendar.json.",
                    FED_FOMC_URL,
                )
                fomc_events = static_fomc
        except Exception as exc:
            logger.warning(
                "Live FOMC calendar fetch failed (%s); falling back to static macro_calendar.json.",
                exc,
            )
            fomc_events = static_fomc

        # 2. US CPI Schedule: FRED API (if key provided) -> BLS HTML -> static JSON
        if clean_fred_key:
            try:
                resp_fred = http.get(
                    FRED_CPI_RELEASE_DATES_URL,
                    params={
                        "release_id": FRED_CPI_RELEASE_ID,
                        "include_release_dates_with_no_data": "true",
                        "sort_order": "desc",
                        "limit": 50,
                        "file_type": "json",
                        "api_key": clean_fred_key,
                    },
                    headers=FRED_API_HEADERS,
                )
                resp_fred.raise_for_status()
                parsed_fred_cpi = parse_fred_cpi_json(resp_fred.json())
                if parsed_fred_cpi:
                    merged_cpi = {e.event_key: e for e in static_cpi}
                    for ev in parsed_fred_cpi:
                        merged_cpi[ev.event_key] = ev
                    cpi_events = list(merged_cpi.values())
                else:
                    logger.warning(
                        "Parsed 0 CPI dates from FRED release/dates (release_id=%d); falling back to BLS.",
                        FRED_CPI_RELEASE_ID,
                    )
            except Exception as exc:
                safe_err = _redact_api_key(str(exc), clean_fred_key)
                logger.warning(
                    "Live FRED CPI schedule fetch failed (%s); falling back to BLS.",
                    safe_err,
                )

        if not cpi_events:
            try:
                resp_bls = http.get(BLS_CPI_URL, headers=BROWSER_HTML_HEADERS)
                resp_bls.raise_for_status()
                parsed_cpi = parse_bls_cpi_html(resp_bls.text)
                if parsed_cpi:
                    cpi_events = parsed_cpi
                else:
                    logger.warning(
                        "Parsed 0 CPI dates from %s; falling back to static macro_calendar.json.",
                        BLS_CPI_URL,
                    )
                    cpi_events = static_cpi
            except Exception as exc:
                logger.warning(
                    "Live BLS CPI schedule fetch failed (%s); falling back to static macro_calendar.json.",
                    exc,
                )
                cpi_events = static_cpi
    finally:
        if owns_client:
            http.close()

    combined_by_key: dict[str, RawMacroEvent] = {}
    for ev in [*fomc_events, *cpi_events, *static_other]:
        combined_by_key[ev.event_key] = ev

    return sorted(combined_by_key.values(), key=lambda e: (e.event_date, e.event_key))
