"""Official macro release schedules and calendar-derived market events."""

from __future__ import annotations

import json
import logging
import re
from calendar import FRIDAY
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pdfplumber

logger = logging.getLogger(__name__)

NY_TZ = ZoneInfo("America/New_York")

FED_FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_CPI_URL = "https://www.bls.gov/schedule/news_release/cpi.htm"
BLS_NFP_URL = "https://www.bls.gov/schedule/news_release/empsit.htm"
BEA_SCHEDULE_URL = "https://www.bea.gov/news/schedule"
BOT_MPC_URL = "https://www.bot.or.th/en/our-roles/monetary-policy/mpc-meeting.html"
FRED_RELEASE_DATES_URL = "https://api.stlouisfed.org/fred/release/dates"
OMB_SCHEDULE_URL = "https://statspolicy.gov/assets/fcsm/files/docs/OMB_pfei_schedule_release_dates_cy{year}.pdf"
FRED_CPI_RELEASE_ID = 10
FRED_NFP_RELEASE_ID = 50
FRED_PCE_RELEASE_ID = 54
US_RELEASE_TIMES = {
    "FOMC": time(14),
    "CPI": time(8, 30),
    "NFP": time(8, 30),
    "PCE": time(8, 30),
}
DEFAULT_MACRO_CALENDAR_PATH = Path(__file__).resolve().parent / "macro_calendar.json"
DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0
CALENDAR_HTML_HEADERS: dict[str, str] = {
    "User-Agent": "dime-investment-tracking (economic calendar sync)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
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

_FOMC_YEAR_HEADING_RE = re.compile(r"\b(\d{4})\s+FOMC\s+Meetings?\b", re.IGNORECASE)
_DAY_RANGE_RE = re.compile(r"(\d{1,2})\s*[-–—]\s*(\d{1,2})")
_SINGLE_DAY_RE = re.compile(r"\b(\d{1,2})\b")
_REF_MONTH_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_BLS_RELEASE_DATE_RE = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b")
_BOT_DECISION_DATE_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


@dataclass(frozen=True)
class RawMacroEvent:
    """Normalized macro calendar entry prior to window filtering."""

    event_date: date
    event: str
    details: str
    event_key: str  # MACRO:<kind>:YYYY-MM-DD


def macro_event_kind(event_key: str) -> str:
    parts = event_key.strip().upper().split(":")
    return parts[1] if len(parts) == 3 and parts[0] == "MACRO" else ""


def format_macro_event_datetime(event_date: date, event_key: str) -> str:
    """Use New York civil time for US releases and date-only values for other events."""
    release_time = US_RELEASE_TIMES.get(macro_event_kind(event_key))
    if release_time is not None:
        return datetime.combine(event_date, release_time, tzinfo=NY_TZ).isoformat()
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


class _ScheduleTables(HTMLParser):
    """Read cells by table, including schedules nested inside layout tables."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._stack: list[list[list[str]]] = []
        self._cells: list[list[str] | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            rows: list[list[str]] = []
            self.tables.append(rows)
            self._stack.append(rows)
            self._cells.append(None)
        elif self._stack and tag == "tr":
            self._stack[-1].append([])
        elif self._stack and self._stack[-1] and tag in {"td", "th"}:
            self._cells[-1] = []
        elif self._cells and self._cells[-1] is not None and tag == "br":
            self.handle_data(" ")

    def handle_endtag(self, tag: str) -> None:
        if not self._stack:
            return
        if tag in {"td", "th"} and (cell := self._cells[-1]) is not None:
            self._stack[-1][-1].append(" ".join("".join(cell).split()))
            self._cells[-1] = None
        elif tag == "table":
            self._stack.pop()
            self._cells.pop()

    def handle_data(self, data: str) -> None:
        if self._cells and (cell := self._cells[-1]) is not None:
            cell.append(data)


def _parse_schedule_tables(html_text: str) -> list[list[list[str]]]:
    parser = _ScheduleTables()
    parser.feed(html_text)
    parser.close()
    return parser.tables


def parse_bot_mpc_html(html_text: str) -> list[RawMacroEvent]:
    """Read the MPC decision column, ignoring minutes and other publication dates."""
    events: list[RawMacroEvent] = []
    for rows in _parse_schedule_tables(html_text):
        decision_column = None
        for row in rows:
            headings = [cell.casefold() for cell in row]
            if "mpc decision date" in headings:
                decision_column = headings.index("mpc decision date")
                continue
            if decision_column is None or len(row) <= decision_column:
                continue
            cell = row[decision_column]
            decision_date = _parse_release_date(cell)
            if decision_date is None and (match := _BOT_DECISION_DATE_RE.search(cell)):
                day, month, year = match.groups()
                decision_date = _parse_release_date(f"{month} {day} {year}")
            if decision_date is not None:
                events.append(_macro_event(
                    "BOT", decision_date, "Bank of Thailand MPC Rate Decision",
                    "Bank of Thailand Monetary Policy Committee policy rate decision",
                ))
    return _dedupe_events(events)


def compute_quadruple_witching(start_date: date, end_date: date) -> list[RawMacroEvent]:
    """Compute the third Friday of each quarter-end month in the inclusive window."""
    events = []
    for year in range(start_date.year, end_date.year + 1):
        for month in range(3, 13, 3):
            third_week = date(year, month, 15)
            expiration = third_week + timedelta(days=(FRIDAY - third_week.weekday()) % 7)
            if start_date <= expiration <= end_date:
                events.append(_macro_event(
                    "QUAD_WITCH", expiration, "Quadruple Witching",
                    "Quarterly US derivatives expiration on the third Friday",
                ))
    return events


def _macro_event(kind: str, event_date: date, title: str, details: str) -> RawMacroEvent:
    return RawMacroEvent(event_date, title, details, f"MACRO:{kind}:{event_date.isoformat()}")


def _dedupe_events(events: list[RawMacroEvent]) -> list[RawMacroEvent]:
    return sorted(
        {event.event_key: event for event in events}.values(),
        key=lambda event: (event.event_date, event.event_key),
    )


def _parse_release_date(text: str) -> date | None:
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


def _parse_bls_schedule(html_text: str, kind: str) -> list[RawMacroEvent]:
    events: list[RawMacroEvent] = []
    for row in (row for table in _parse_schedule_tables(html_text) for row in table):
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

        release_date = _parse_release_date(rel_cell)
        if release_date is None:
            continue

        if kind == "CPI":
            events.append(_cpi_event(release_date, ref_year, ref_month_num))
        else:
            events.append(_macro_event(kind, release_date, "US Non-Farm Payrolls",
                                       f"BLS Employment Situation for {ref_cell} (08:30 ET)"))
    return _dedupe_events(events)


def parse_bls_cpi_html(html_text: str) -> list[RawMacroEvent]:
    return _parse_bls_schedule(html_text, "CPI")


def parse_bls_nfp_html(html_text: str) -> list[RawMacroEvent]:
    return _parse_bls_schedule(html_text, "NFP")


def parse_bea_pce_html(html_text: str) -> list[RawMacroEvent]:
    """Read Personal Income and Outlays rows using the schedule's displayed year."""
    events: list[RawMacroEvent] = []
    for rows in _parse_schedule_tables(html_text):
        year = None
        for row in rows:
            if not row:
                continue
            if match := re.fullmatch(r"Year\s+(\d{4})", row[0], re.IGNORECASE):
                year = match.group(1)
                continue
            title = next((cell for cell in row if cell.startswith("Personal Income and Outlays,")), "")
            month_day = re.match(r"[A-Za-z]+\.?\s+\d{1,2}\b", row[0])
            if year and title and month_day:
                release_date = _parse_release_date(f"{month_day.group()} {year}")
                if release_date is not None:
                    events.append(_macro_event("PCE", release_date, "US PCE Price Index",
                                               f"BEA {title} (08:30 ET)"))
    return _dedupe_events(events)


def _redact_api_key(text: str, secret: str = "") -> str:
    """Redact any ``api_key=...`` parameter or raw secret value from error/log messages."""
    redacted = _API_KEY_PARAM_RE.sub(r"\1REDACTED", text)
    if secret:
        redacted = redacted.replace(secret, "REDACTED")
    return redacted


def _cpi_event(release_date: date, ref_year: int, ref_month: int) -> RawMacroEvent:
    return _macro_event(
        "CPI", release_date, f"US CPI Release ({_MONTH_SHORT_NAMES[ref_month]} {ref_year})",
        f"BLS Consumer Price Index for {_MONTH_FULL_NAMES[ref_month]} {ref_year} (08:30 ET)",
    )


def _cpi_event_for_prior_month(release_date: date) -> RawMacroEvent:
    reference = release_date.replace(day=1) - timedelta(days=1)
    return _cpi_event(release_date, reference.year, reference.month)


def _parse_omb_table(rows: list[list[str | None]], year: int) -> list[RawMacroEvent]:
    """Read the CPI and Employment Situation rows under the OMB month headers."""
    months = range(1, 13)
    month_columns: list[int] = []
    events: list[RawMacroEvent] = []
    for row in rows:
        cells = [cell or "" for cell in row]
        headings = [_parse_month_token(cell[:3]) for cell in cells]
        if [month for month in headings if month is not None] == list(months):
            month_columns = [index for index, month in enumerate(headings) if month is not None]
            continue
        if not month_columns or len(cells) <= month_columns[-1]:
            continue
        name = cells[month_columns[0] - 1].split("\n", 1)[0]
        is_cpi = "Consumer Price Index" in name
        if not is_cpi and "Employment Situation" not in name:
            continue
        for month, column in zip(months, month_columns):
            days = re.findall(r"\b\d{1,2}\b", cells[column])
            if len(days) != 1:
                continue
            try:
                release_date = date(year, month, int(days[0]))
            except ValueError:
                continue
            if is_cpi:
                events.append(_cpi_event_for_prior_month(release_date))
            else:
                events.append(_macro_event("NFP", release_date, "US Non-Farm Payrolls",
                                           "BLS Employment Situation report (08:30 ET)"))
    return events


def _fetch_omb_labor_schedule(http: httpx.Client, year: int) -> list[RawMacroEvent]:
    """Fetch the official annual federal indicator PDF if the BLS calendar is incomplete."""
    try:
        response = http.get(OMB_SCHEDULE_URL.format(year=year))
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("OMB federal indicator calendar for %d could not be fetched: %s", year, exc)
        return []
    try:
        with pdfplumber.open(BytesIO(response.content)) as pdf:
            events = [
                event for page in pdf.pages for table in page.extract_tables()
                for event in _parse_omb_table(table, year)
            ]
    except Exception as exc:
        logger.warning("OMB federal indicator calendar for %d could not be parsed: %s", year, exc)
        return []
    if not events:
        logger.warning("OMB federal indicator calendar for %d returned no recognizable labor dates.", year)
    return _dedupe_events(events)


def parse_fred_release_dates(payload: Any, *, kind: str, release_id: int) -> list[RawMacroEvent]:
    """Parse the common FRED release/dates payload for CPI, NFP, or PCE."""
    if not isinstance(payload, Mapping):
        return []
    raw_dates = payload.get("release_dates")
    if not isinstance(raw_dates, list):
        return []

    events: list[RawMacroEvent] = []
    for entry in raw_dates:
        if not isinstance(entry, Mapping) or str(entry.get("release_id", release_id)) != str(release_id):
            continue
        raw_date = str(entry.get("date") or "").strip()
        if not raw_date:
            continue
        try:
            release_date = date.fromisoformat(raw_date)
        except ValueError:
            continue

        if kind == "CPI":
            events.append(_cpi_event_for_prior_month(release_date))
        elif kind == "NFP":
            events.append(_macro_event(kind, release_date, "US Non-Farm Payrolls",
                                       "BLS Employment Situation report (08:30 ET)"))
        else:
            events.append(_macro_event(kind, release_date, "US PCE Price Index",
                                       "BEA Personal Income and Outlays report (08:30 ET)"))
    return _dedupe_events(events)


def parse_fred_cpi_json(payload: Mapping[str, Any]) -> list[RawMacroEvent]:
    return parse_fred_release_dates(payload, kind="CPI", release_id=FRED_CPI_RELEASE_ID)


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


def _fetch_html_schedule(
    http: httpx.Client,
    source: str,
    url: str,
    parser: Callable[[str], list[RawMacroEvent]],
) -> list[RawMacroEvent]:
    try:
        response = http.get(url, headers=CALENDAR_HTML_HEADERS)
        response.raise_for_status()
        events = parser(response.text)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("%s calendar fetch failed: %s", source, exc)
        return []
    if not events:
        logger.warning("%s calendar returned no recognizable dates (%s).", source, url)
    return events


def _fetch_fred_schedule(
    http: httpx.Client,
    kind: str,
    release_id: int,
    api_key: str,
) -> list[RawMacroEvent]:
    if not api_key:
        return []
    try:
        response = http.get(
            FRED_RELEASE_DATES_URL,
            follow_redirects=False,
            params={
                "release_id": release_id,
                "include_release_dates_with_no_data": "true",
                "sort_order": "desc",
                "file_type": "json",
                "api_key": api_key,
            },
        )
        response.raise_for_status()
        events = parse_fred_release_dates(response.json(), kind=kind, release_id=release_id)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("FRED %s calendar fetch failed: %s", kind, _redact_api_key(str(exc), api_key))
        return []
    if not events:
        logger.warning("FRED %s calendar returned no recognizable release dates.", kind)
    return events


def _release_month(day: date) -> date:
    return day.replace(day=1)


def _latest_release_month(events: list[RawMacroEvent]) -> date:
    return max((_release_month(event.event_date) for event in events), default=date.min)


def _needs_more_dates(events: list[RawMacroEvent], end_date: date | None) -> bool:
    return not events or (end_date is not None and _latest_release_month(events) < _release_month(end_date))


def _extend_unpublished_months(
    primary: list[RawMacroEvent], additional: list[RawMacroEvent]
) -> list[RawMacroEvent]:
    last_primary_month = _latest_release_month(primary)
    return primary + [
        event for event in additional if _release_month(event.event_date) > last_primary_month
    ]


def fetch_macro_events(
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    macro_calendar_path: str | Path | None = None,
    use_live: bool = True,
    fred_api_key: str = "",
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> list[RawMacroEvent]:
    """Fetch official schedules. Use bundled dates only when a live schedule is unavailable.

    A supplied window also enables calendar-derived Quadruple Witching dates. For monthly
    releases, the publishing agency can fill months FRED has not listed yet.
    """
    static_events: list[RawMacroEvent] | None = None

    def fallback(kind: str) -> list[RawMacroEvent]:
        nonlocal static_events
        if static_events is None:
            try:
                static_events = load_static_macro_events(macro_calendar_path)
            except (OSError, ValueError) as exc:
                logger.warning("Could not read the emergency macro calendar: %s", exc)
                static_events = []
        return [event for event in static_events if macro_event_kind(event.event_key) == kind]

    computed = (
        compute_quadruple_witching(start_date, end_date)
        if start_date is not None and end_date is not None else []
    )
    kinds = ("FOMC", "CPI", "NFP", "PCE", "BOT")
    if not use_live:
        return _dedupe_events(computed + [event for kind in kinds for event in fallback(kind)])

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=True)
    api_key = fred_api_key.strip()
    if not api_key:
        logger.info("FRED_API_KEY is unset. Using publishing-agency calendars for US releases.")
    try:
        fomc = _fetch_html_schedule(http, "Federal Reserve FOMC", FED_FOMC_URL, parse_fed_fomc_html)
        if not fomc or (start_date is not None and fomc[-1].event_date < start_date):
            logger.warning("No current FOMC calendar available. Trying the emergency calendar.")
            fomc = fallback("FOMC")

        bot = _fetch_html_schedule(http, "Bank of Thailand MPC", BOT_MPC_URL, parse_bot_mpc_html)
        if not bot or (start_date is not None and bot[-1].event_date < start_date):
            bot = fallback("BOT")

        cpi = _fetch_fred_schedule(http, "CPI", FRED_CPI_RELEASE_ID, api_key)
        if _needs_more_dates(cpi, end_date):
            bls = _fetch_html_schedule(http, "BLS CPI", BLS_CPI_URL, parse_bls_cpi_html)
            cpi = _extend_unpublished_months(cpi, bls)

        nfp = _fetch_fred_schedule(http, "NFP", FRED_NFP_RELEASE_ID, api_key)
        if _needs_more_dates(nfp, end_date):
            bls = _fetch_html_schedule(http, "BLS Employment Situation", BLS_NFP_URL, parse_bls_nfp_html)
            nfp = _extend_unpublished_months(nfp, bls)
        if start_date is not None and end_date is not None:
            for year in range(start_date.year, end_date.year + 1):
                last_month_in_year = min(_release_month(end_date), date(year, 12, 1))
                if _needs_more_dates(cpi, last_month_in_year) or _needs_more_dates(nfp, last_month_in_year):
                    labor = _fetch_omb_labor_schedule(http, year)
                    cpi = _extend_unpublished_months(cpi, [e for e in labor if macro_event_kind(e.event_key) == "CPI"])
                    nfp = _extend_unpublished_months(nfp, [e for e in labor if macro_event_kind(e.event_key) == "NFP"])
        if _needs_more_dates(cpi, end_date):
            cpi_with_fallback = _extend_unpublished_months(cpi, fallback("CPI"))
            if cpi_with_fallback != cpi:
                logger.warning("Live CPI schedules have limited coverage. Using emergency dates for unpublished months.")
                cpi = cpi_with_fallback
        if _needs_more_dates(nfp, end_date):
            nfp = _extend_unpublished_months(nfp, fallback("NFP"))

        pce = _fetch_fred_schedule(http, "PCE", FRED_PCE_RELEASE_ID, api_key)
        if _needs_more_dates(pce, end_date):
            this_bea = _fetch_html_schedule(http, "BEA current year", BEA_SCHEDULE_URL, parse_bea_pce_html)
            pce = _extend_unpublished_months(pce, this_bea)
        if _needs_more_dates(pce, end_date):
            next_bea = _fetch_html_schedule(
                http, "BEA next year", f"{BEA_SCHEDULE_URL}/next-year", parse_bea_pce_html,
            )
            pce = _extend_unpublished_months(pce, next_bea)
        if _needs_more_dates(pce, end_date):
            pce = _extend_unpublished_months(pce, fallback("PCE"))
    finally:
        if owns_client:
            http.close()

    return _dedupe_events(computed + fomc + bot + cpi + nfp + pce)
