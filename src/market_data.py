"""Market data fetcher using yfinance for US equities/ETFs, Gold (GC=F), and USD/THB FX."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import yfinance as yf
from pandas_market_calendars import get_calendar

from src.config import DEFAULT_YAHOO_USD_THB_TICKER

logger = logging.getLogger(__name__)

NY_TZ = ZoneInfo("America/New_York")
_NYSE = get_calendar("NYSE")
_SAFE_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


class MarketDataError(RuntimeError):
    """Raised when required live market quotes or FX rates cannot be retrieved."""


@dataclass(frozen=True)
class Quote:
    """Latest market quote for a single asset (US stock/ETF or Gold)."""

    ticker: str  # Original Dime! / Notion ticker (e.g., BRK.B, MTS-GOLD)
    yahoo_ticker: str  # Yahoo Finance normalized ticker (e.g., BRK-B, GC=F)
    price_usd: float
    prev_close_usd: float | None
    daily_change_pct: float  # Decimal (e.g., 0.0052 for +0.52%)


@dataclass(frozen=True)
class MarketSnapshot:
    """Batch-fetched quotes (keyed by original Notion ticker) and live USD/THB FX."""

    quotes: dict[str, Quote]
    usd_thb: float
    missing_tickers: tuple[str, ...] = ()
    used_fallback_fx: bool = False


@dataclass(frozen=True)
class TickerMetadata:
    """One-time Yahoo Finance metadata for initializing a brand-new Notion holding."""

    ticker: str
    yahoo_ticker: str
    asset_name: str | None
    asset_type: str  # "Equity ETF" | "Individual Stock"
    favicon_url: str | None


@dataclass(frozen=True)
class StockSplitEvent:
    """A stock split event fetched from Yahoo Finance ``yf.Ticker(yahoo_sym).splits``."""

    ticker: str  # Original Dime! / Notion ticker (e.g., SNDK, BRK.B)
    yahoo_ticker: str  # Normalized Yahoo symbol (e.g., SNDK, BRK-B)
    split_date: str  # ISO YYYY-MM-DD
    ratio: float


@dataclass(frozen=True)
class TickerCalendar:
    """Upcoming earnings and ex-dividend dates extracted from ``yf.Ticker(yahoo_sym).calendar``."""

    ticker: str
    yahoo_ticker: str
    earnings_dates: tuple[date, ...] = ()
    ex_dividend_date: date | None = None
    dividend_date: date | None = None
    eps_estimate: float | None = None
    revenue_estimate: float | None = None
    earnings_timing: str | None = None  # "BMO" | "AMC" | None (only when confirmed non-midnight ET)


def to_yahoo_ticker(ticker: str) -> str:
    """Normalize Dime!/Notion ticker to Yahoo Finance format (e.g. BRK.B -> BRK-B)."""
    return ticker.strip().upper().replace(".", "-")


def extract_domain(website: str | None) -> str | None:
    """Safely extract a normalized hostname (without leading www.) from a website URL."""
    if not website or not isinstance(website, str):
        return None
    raw = website.strip()
    if not raw:
        return None
    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host or not _SAFE_DOMAIN_RE.match(host):
        return None
    return host


def fetch_ticker_metadata(
    ticker: str,
    *,
    ticker_factory: Callable[[str], Any] | None = None,
) -> TickerMetadata:
    """Do a one-time ``yf.Ticker(yahoo_sym).info`` lookup for a newly discovered ticker.

    Extracts:
    - ``asset_name`` from ``shortName`` / ``longName``
    - ``asset_type`` (``Equity ETF`` if ``quoteType == "ETF"``, else ``Individual Stock``)
    - ``favicon_url`` via Google S2 favicons from ``website`` (``None`` if unavailable)
    """
    clean = ticker.strip().upper()
    yahoo_sym = to_yahoo_ticker(clean)
    factory = ticker_factory or yf.Ticker

    try:
        info = factory(yahoo_sym).info or {}
    except Exception as exc:
        logger.warning("Failed to fetch yfinance metadata for %s (%s): %s", clean, yahoo_sym, exc)
        info = {}

    if not isinstance(info, Mapping):
        info = {}

    short_name = str(info.get("shortName") or "").strip()
    long_name = str(info.get("longName") or "").strip()
    asset_name = short_name or long_name or None

    quote_type = str(info.get("quoteType") or "").strip().upper()
    asset_type = "Equity ETF" if quote_type == "ETF" else "Individual Stock"

    domain = extract_domain(info.get("website"))
    favicon_url = (
        f"https://www.google.com/s2/favicons?domain={domain}&sz=128" if domain else None
    )

    return TickerMetadata(
        ticker=clean,
        yahoo_ticker=yahoo_sym,
        asset_name=asset_name,
        asset_type=asset_type,
        favicon_url=favicon_url,
    )


def _format_split_date(raw_key: Any) -> str | None:
    if hasattr(raw_key, "strftime"):
        return str(raw_key.strftime("%Y-%m-%d"))
    text = str(raw_key).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return None


def fetch_stock_splits(
    ticker: str,
    *,
    since_date: str | None = None,
    ticker_factory: Callable[[str], Any] | None = None,
) -> list[StockSplitEvent]:
    """Fetch stock split events for ``ticker`` via ``yf.Ticker(yahoo_sym).splits``.

    When ``since_date`` (ISO ``YYYY-MM-DD``) is provided, only returns splits with
    ``split_date > since_date`` (i.e., after the ticker's earliest trade date).
    """
    clean = ticker.strip().upper()
    yahoo_sym = to_yahoo_ticker(clean)
    factory = ticker_factory or yf.Ticker

    try:
        splits_obj = factory(yahoo_sym).splits
    except Exception as exc:
        logger.warning("Failed to fetch yfinance splits for %s (%s): %s", clean, yahoo_sym, exc)
        return []

    if splits_obj is None:
        return []

    items_iterable: Iterable[tuple[Any, Any]]
    if isinstance(splits_obj, Mapping):
        items_iterable = splits_obj.items()
    elif hasattr(splits_obj, "items"):
        items_iterable = splits_obj.items()
    else:
        return []

    cutoff = since_date.strip() if since_date else None
    events: list[StockSplitEvent] = []
    for raw_date, raw_ratio in items_iterable:
        split_date = _format_split_date(raw_date)
        if not split_date:
            continue
        if cutoff is not None and split_date <= cutoff:
            continue
        try:
            ratio = float(raw_ratio)
        except (TypeError, ValueError):
            continue
        if ratio != ratio or ratio <= 0 or abs(ratio - 1.0) <= 1e-9:
            continue
        events.append(
            StockSplitEvent(
                ticker=clean,
                yahoo_ticker=yahoo_sym,
                split_date=split_date,
                ratio=ratio,
            )
        )

    events.sort(key=lambda e: e.split_date)
    return events


def _coerce_calendar_date(raw: Any) -> date | None:
    """Normalize a yfinance calendar date value (date, datetime, Timestamp, str, or epoch) to ``date``."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if hasattr(raw, "to_pydatetime"):
        try:
            dt = raw.to_pydatetime()
            if isinstance(dt, datetime):
                return dt.date()
        except Exception:
            return None
    if isinstance(raw, (int, float)):
        if raw != raw or raw <= 0:  # exclude NaN and non-positive epochs
            return None
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(raw).strip()
    if not text or text.lower() in {"nat", "nan", "none"}:
        return None
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _coerce_calendar_dates(raw: Any) -> tuple[date, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes, date, datetime, int, float)):
        parsed = _coerce_calendar_date(raw)
        return (parsed,) if parsed is not None else ()
    if hasattr(raw, "to_pydatetime"):
        parsed = _coerce_calendar_date(raw)
        return (parsed,) if parsed is not None else ()
    if isinstance(raw, Iterable):
        found: list[date] = []
        for item in raw:
            parsed = _coerce_calendar_date(item)
            if parsed is not None and parsed not in found:
                found.append(parsed)
        found.sort()
        return tuple(found)
    return ()


def _coerce_optional_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
        for item in raw:
            val = _coerce_optional_float(item)
            if val is not None:
                return val
        return None
    try:
        val = float(raw)
        return val if val == val else None
    except (TypeError, ValueError):
        return None


def _normalize_calendar_mapping(cal_obj: Any) -> dict[str, Any]:
    """Normalize yfinance ``.calendar`` (dict or DataFrame) to a plain dict."""
    if cal_obj is None:
        return {}
    if isinstance(cal_obj, Mapping):
        return dict(cal_obj)
    # Older yfinance versions return a pandas DataFrame indexed by metric name
    if hasattr(cal_obj, "empty") and getattr(cal_obj, "empty"):
        return {}
    if hasattr(cal_obj, "iterrows"):
        out: dict[str, Any] = {}
        try:
            for key, row in cal_obj.iterrows():
                vals = list(row.dropna().tolist()) if hasattr(row, "dropna") else list(row)
                if vals:
                    out[str(key)] = vals if len(vals) > 1 else vals[0]
            return out
        except Exception:
            return {}
    return {}


def _coerce_calendar_datetime_et(raw: Any) -> datetime | None:
    """Convert a timestamp-bearing value (datetime, pd.Timestamp, ISO datetime, epoch) to ET."""
    if raw is None or isinstance(raw, bool):
        return None
    dt_val: datetime | None = None
    if isinstance(raw, datetime):
        dt_val = raw
    elif isinstance(raw, date):
        # Plain date without a time component is unconfirmed
        return None
    elif hasattr(raw, "to_pydatetime"):
        try:
            py_val = raw.to_pydatetime()
            if isinstance(py_val, datetime):
                dt_val = py_val
        except Exception:
            return None
    elif isinstance(raw, (int, float)):
        if raw != raw or raw <= 0:
            return None
        try:
            dt_val = datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(raw).strip()
        if not text or "T" not in text and " " not in text:
            return None
        try:
            iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt_val = datetime.fromisoformat(iso_candidate)
        except ValueError:
            return None

    if dt_val is None:
        return None
    if dt_val.tzinfo is None:
        return dt_val.replace(tzinfo=NY_TZ)
    return dt_val.astimezone(NY_TZ)


@lru_cache
def nyse_session(session_date: date) -> tuple[datetime, datetime] | None:
    """Return the NYSE regular session, including holiday and early-close rules."""
    schedule = _NYSE.schedule(start_date=session_date, end_date=session_date)
    if schedule.empty:
        return None
    session = schedule.iloc[0]
    return session["market_open"].to_pydatetime(), session["market_close"].to_pydatetime()


def _classify_et_earnings_timing(et_dt: datetime) -> str | None:
    """Classify a confirmed non-midnight ET timestamp against its NYSE session."""
    if et_dt.time() == time.min:
        return None
    session = nyse_session(et_dt.date())
    if session is None:
        return None
    opens_at, closes_at = session
    if et_dt < opens_at:
        return "BMO"
    if et_dt >= closes_at:
        return "AMC"
    return None


def _iter_raw_timestamps(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, (str, bytes, date, datetime, int, float)):
        return [raw]
    if hasattr(raw, "to_pydatetime"):
        return [raw]
    if isinstance(raw, Iterable):
        return list(raw)
    return []


def _detect_earnings_timing(
    ticker_obj: Any,
    cal: Mapping[str, Any],
    target_date: date,
) -> str | None:
    """Detect confirmed BMO/AMC timing matching ``target_date`` from calendar or ``.earnings_dates``."""
    candidates: list[Any] = []
    candidates.extend(_iter_raw_timestamps(cal.get("Earnings Date")))

    for raw_ts in candidates:
        et_dt = _coerce_calendar_datetime_et(raw_ts)
        if et_dt is not None and et_dt.date() == target_date:
            timing = _classify_et_earnings_timing(et_dt)
            if timing is not None:
                return timing

    # Check yf.Ticker(sym).earnings_dates DataFrame index when available
    try:
        ed_obj = getattr(ticker_obj, "earnings_dates", None)
    except Exception:
        ed_obj = None

    if ed_obj is not None:
        ed_index = getattr(ed_obj, "index", None)
        ts_iterable = ed_index if ed_index is not None else (
            ed_obj if isinstance(ed_obj, Iterable) and not isinstance(ed_obj, (str, bytes, Mapping)) else ()
        )
        for raw_ts in ts_iterable:
            et_dt = _coerce_calendar_datetime_et(raw_ts)
            if et_dt is not None and et_dt.date() == target_date:
                timing = _classify_et_earnings_timing(et_dt)
                if timing is not None:
                    return timing

    return None


def fetch_ticker_calendar(
    ticker: str,
    *,
    ticker_factory: Callable[[str], Any] | None = None,
) -> TickerCalendar | None:
    """Fetch upcoming Earnings & Ex-Dividend calendar entries via ``yf.Ticker(yahoo_sym).calendar``.

    Gracefully returns ``None`` on missing/empty calendars or any per-ticker exception so a
    single failing symbol never aborts a catalyst sync run.
    """
    clean = ticker.strip().upper()
    yahoo_sym = to_yahoo_ticker(clean)
    factory = ticker_factory or yf.Ticker

    try:
        ticker_obj = factory(yahoo_sym)
        raw_calendar = ticker_obj.calendar
    except Exception as exc:
        logger.warning(
            "Failed to fetch yfinance calendar for %s (%s): %s",
            clean,
            yahoo_sym,
            exc,
        )
        return None

    cal = _normalize_calendar_mapping(raw_calendar)
    if not cal:
        return None

    earnings_dates = _coerce_calendar_dates(cal.get("Earnings Date"))
    ex_div_dates = _coerce_calendar_dates(cal.get("Ex-Dividend Date"))
    div_dates = _coerce_calendar_dates(cal.get("Dividend Date"))

    ex_dividend_date = ex_div_dates[0] if ex_div_dates else None
    dividend_date = div_dates[0] if div_dates else None
    eps_estimate = _coerce_optional_float(cal.get("Earnings Average"))
    revenue_estimate = _coerce_optional_float(cal.get("Revenue Average"))

    if not earnings_dates and ex_dividend_date is None:
        return None

    earnings_timing: str | None = None
    if earnings_dates:
        earnings_timing = _detect_earnings_timing(ticker_obj, cal, earnings_dates[0])

    return TickerCalendar(
        ticker=clean,
        yahoo_ticker=yahoo_sym,
        earnings_dates=earnings_dates,
        ex_dividend_date=ex_dividend_date,
        dividend_date=dividend_date,
        eps_estimate=eps_estimate,
        revenue_estimate=revenue_estimate,
        earnings_timing=earnings_timing,
    )


def _extract_valid_closes(df: Any, yahoo_symbol: str, *, single_symbol: bool) -> list[float]:
    """Extract chronological non-NaN closing prices for ``yahoo_symbol`` from a yfinance DataFrame."""
    if df is None or getattr(df, "empty", True):
        return []

    columns = getattr(df, "columns", None)
    if columns is None:
        return []

    series = None
    # MultiIndex columns: either (Ticker, Field) when group_by="ticker" or (Field, Ticker)
    if getattr(columns, "nlevels", 1) > 1:
        level0 = columns.get_level_values(0)
        level1 = columns.get_level_values(1)
        if yahoo_symbol in level0:
            sub = df[yahoo_symbol]
            if "Close" in sub:
                series = sub["Close"]
        elif "Close" in level0 and yahoo_symbol in level1:
            series = df["Close"][yahoo_symbol]
    else:
        if single_symbol and "Close" in df:
            series = df["Close"]
        elif yahoo_symbol in df:
            series = df[yahoo_symbol]

    if series is None:
        return []

    # If duplicate columns produced a DataFrame instead of a Series, take the first column
    if hasattr(series, "ndim") and series.ndim > 1:
        series = series.iloc[:, 0]

    closes: list[float] = []
    for val in series.dropna().tolist():
        fval = float(val)
        if fval == fval and fval > 0:  # exclude NaN and non-positive values
            closes.append(fval)
    return closes


def fetch_market_data(
    tickers: Iterable[str],
    *,
    symbol_overrides: Mapping[str, str] | None = None,
    period: str = "5d",
    downloader: Callable[..., Any] | None = None,
    fallback_usd_thb: float | None = None,
    fx_ticker: str = DEFAULT_YAHOO_USD_THB_TICKER,
) -> MarketSnapshot:
    """Batch-fetch latest prices, previous close (for Daily %), Gold (GC=F), and USDTHB=X via yfinance.

    Preserves original Notion tickers (e.g., ``BRK.B``, ``MTS-GOLD``) as keys in
    ``MarketSnapshot.quotes`` while querying Yahoo Finance with normalized or overridden
    symbols (e.g., ``BRK-B``, ``GC=F``) in a single ``yf.download`` batch.

    If Yahoo Finance transiently fails to return ``USDTHB=X`` and a positive
    ``fallback_usd_thb`` is provided, logs a ``WARNING`` and falls back to the cached rate
    with ``used_fallback_fx=True``.
    """
    overrides = {k.strip().upper(): v.strip() for k, v in (symbol_overrides or {}).items()}

    unique_notion_tickers: list[str] = []
    seen: set[str] = set()
    for raw in tickers:
        clean = raw.strip().upper()
        if clean and clean not in seen:
            seen.add(clean)
            unique_notion_tickers.append(clean)

    notion_to_yahoo = {
        t: overrides.get(t) or to_yahoo_ticker(t) for t in unique_notion_tickers
    }
    yahoo_symbols = list(dict.fromkeys([*notion_to_yahoo.values(), fx_ticker]))

    download_fn = downloader or yf.download
    df = download_fn(
        tickers=yahoo_symbols,
        period=period,
        interval="1d",
        group_by="ticker",
        auto_adjust=False,
        progress=False,
        threads=True,
    )

    single_symbol = len(yahoo_symbols) == 1

    fx_closes = _extract_valid_closes(df, fx_ticker, single_symbol=single_symbol)
    used_fallback_fx = False
    if fx_closes:
        usd_thb = fx_closes[-1]
    elif fallback_usd_thb is not None and fallback_usd_thb > 0:
        logger.warning(
            "Yahoo Finance failed to return live FX rate for %s; falling back to cached USD/THB %.4f.",
            fx_ticker,
            fallback_usd_thb,
        )
        usd_thb = float(fallback_usd_thb)
        used_fallback_fx = True
    else:
        raise MarketDataError(f"Failed to retrieve live FX rate for {fx_ticker}.")

    quotes: dict[str, Quote] = {}
    missing: list[str] = []

    for notion_ticker in unique_notion_tickers:
        yahoo_sym = notion_to_yahoo[notion_ticker]
        closes = _extract_valid_closes(df, yahoo_sym, single_symbol=single_symbol)
        if not closes:
            missing.append(notion_ticker)
            continue

        latest = closes[-1]
        prev_close = closes[-2] if len(closes) >= 2 else None
        daily_pct = ((latest - prev_close) / prev_close) if (prev_close and prev_close > 0) else 0.0
        quotes[notion_ticker] = Quote(
            ticker=notion_ticker,
            yahoo_ticker=yahoo_sym,
            price_usd=latest,
            prev_close_usd=prev_close,
            daily_change_pct=daily_pct,
        )

    return MarketSnapshot(
        quotes=quotes,
        usd_thb=usd_thb,
        missing_tickers=tuple(missing),
        used_fallback_fx=used_fallback_fx,
    )
