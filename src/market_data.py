"""Market data fetcher using yfinance for US equities/ETFs, Gold (GC=F), and USD/THB FX."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import yfinance as yf

logger = logging.getLogger(__name__)

FX_TICKER = "USDTHB=X"
GOLD_TICKER = "GC=F"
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
    yahoo_symbols = list(dict.fromkeys([*notion_to_yahoo.values(), FX_TICKER]))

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

    fx_closes = _extract_valid_closes(df, FX_TICKER, single_symbol=single_symbol)
    used_fallback_fx = False
    if fx_closes:
        usd_thb = fx_closes[-1]
    elif fallback_usd_thb is not None and fallback_usd_thb > 0:
        logger.warning(
            "Yahoo Finance failed to return live FX rate for %s; falling back to cached USD/THB %.4f.",
            FX_TICKER,
            fallback_usd_thb,
        )
        usd_thb = float(fallback_usd_thb)
        used_fallback_fx = True
    else:
        raise MarketDataError(f"Failed to retrieve live FX rate for {FX_TICKER}.")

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
