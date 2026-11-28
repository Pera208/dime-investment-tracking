"""Market data fetcher using yfinance for US equities/ETFs and USD/THB FX."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import yfinance as yf

FX_TICKER = "USDTHB=X"


class MarketDataError(RuntimeError):
    """Raised when required live market quotes or FX rates cannot be retrieved."""


@dataclass(frozen=True)
class Quote:
    """Latest market quote for a single US stock/ETF."""

    ticker: str  # Original Dime! / Notion ticker (e.g., BRK.B)
    yahoo_ticker: str  # Yahoo Finance normalized ticker (e.g., BRK-B)
    price_usd: float
    prev_close_usd: float | None
    daily_change_pct: float  # Decimal (e.g., 0.0052 for +0.52%)


@dataclass(frozen=True)
class MarketSnapshot:
    """Batch-fetched quotes (keyed by original Notion ticker) and live USD/THB FX."""

    quotes: dict[str, Quote]
    usd_thb: float
    missing_tickers: tuple[str, ...] = ()


def to_yahoo_ticker(ticker: str) -> str:
    """Normalize Dime!/Notion ticker to Yahoo Finance format (e.g. BRK.B -> BRK-B)."""
    return ticker.strip().upper().replace(".", "-")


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
    period: str = "5d",
    downloader: Callable[..., Any] | None = None,
) -> MarketSnapshot:
    """Batch-fetch latest prices, previous close (for Daily %), and USDTHB=X via yfinance.

    Preserves original Notion tickers (e.g., ``BRK.B``) as keys in ``MarketSnapshot.quotes``
    while querying Yahoo Finance with normalized symbols (``BRK-B``).
    """
    unique_notion_tickers: list[str] = []
    seen: set[str] = set()
    for raw in tickers:
        clean = raw.strip().upper()
        if clean and clean not in seen:
            seen.add(clean)
            unique_notion_tickers.append(clean)

    notion_to_yahoo = {t: to_yahoo_ticker(t) for t in unique_notion_tickers}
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
    if not fx_closes:
        raise MarketDataError(f"Failed to retrieve live FX rate for {FX_TICKER}.")
    usd_thb = fx_closes[-1]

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
    )
