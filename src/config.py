"""Typed configuration loader for Dime! Investment Tracking."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_DB_PATH = Path("data/portfolio.db")
DEFAULT_GMAIL_IMAP_HOST = "imap.gmail.com"
DEFAULT_GMAIL_IMAP_PORT = 993
DEFAULT_GMAIL_MAILBOX = "INBOX"
DEFAULT_DIME_SENDER = "no-reply@dime.co.th"
DEFAULT_BENCHMARK_TICKER = "VOO"
DEFAULT_YAHOO_GOLD_TICKER = "GC=F"
DEFAULT_YAHOO_USD_THB_TICKER = "USDTHB=X"
DEFAULT_USD_CASH_TICKER = "USD-CASH"
DEFAULT_SHARE_RECONCILE_TOLERANCE = 1e-4
DEFAULT_CATALYST_DAYS_AHEAD = 60
DEFAULT_CATALYST_REQUEST_DELAY_SECONDS = 0.5
DEFAULT_BACKUP_KEEP_DAYS = 14
DEFAULT_CRON_LOG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_PRICE_POST_CLOSE_MINUTES = 30


def _env_text(name: str, default: str) -> str:
    return os.getenv(name, "").strip() or default


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    value = int(_env_text(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}.")
    return value


def _env_nonnegative_float(name: str, default: float) -> float:
    value = float(_env_text(name, str(default)))
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative.")
    return value


def _parse_bool(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"Invalid boolean value for INCLUDE_FEES_IN_COST: {raw!r}")


def _parse_ticker_set(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(item.strip().upper() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class Config:
    """Application settings loaded from environment variables / .env."""

    db_path: Path = DEFAULT_DB_PATH
    notion_token: str = ""
    notion_holdings_db_id: str = ""
    notion_trades_db_id: str = ""
    notion_history_db_id: str = ""
    notion_kpi_db_id: str = ""
    notion_catalysts_db_id: str = ""
    gmail_address: str = ""
    gmail_app_password: str = ""
    dime_pdf_password: str = ""
    include_fees_in_cost: bool = True
    ignored_tickers: frozenset[str] = frozenset()
    fred_api_key: str = ""
    gmail_imap_host: str = DEFAULT_GMAIL_IMAP_HOST
    gmail_imap_port: int = DEFAULT_GMAIL_IMAP_PORT
    gmail_mailbox: str = DEFAULT_GMAIL_MAILBOX
    dime_sender: str = DEFAULT_DIME_SENDER
    benchmark_ticker: str = DEFAULT_BENCHMARK_TICKER
    yahoo_gold_ticker: str = DEFAULT_YAHOO_GOLD_TICKER
    yahoo_usd_thb_ticker: str = DEFAULT_YAHOO_USD_THB_TICKER
    usd_cash_ticker: str = DEFAULT_USD_CASH_TICKER
    share_reconcile_tolerance: float = DEFAULT_SHARE_RECONCILE_TOLERANCE
    catalyst_days_ahead: int = DEFAULT_CATALYST_DAYS_AHEAD
    catalyst_request_delay_seconds: float = DEFAULT_CATALYST_REQUEST_DELAY_SECONDS
    backup_keep_days: int = DEFAULT_BACKUP_KEEP_DAYS
    cron_log_max_bytes: int = DEFAULT_CRON_LOG_MAX_BYTES
    price_post_close_minutes: int = DEFAULT_PRICE_POST_CLOSE_MINUTES

    def has_notion_credentials(self) -> bool:
        return bool(
            self.notion_token
            and self.notion_holdings_db_id
            and self.notion_trades_db_id
            and self.notion_history_db_id
            and self.notion_kpi_db_id
        )

    def has_gmail_credentials(self) -> bool:
        return bool(self.gmail_address and self.gmail_app_password)


def load_config(
    env_file: str | Path | None = None,
    *,
    load_dotenv_file: bool = True,
    override: bool = False,
) -> Config:
    """Load configuration cleanly from .env and process environment.

    Never raises when Notion or Gmail secrets are absent so local tests
    and offline commands can run without live credentials.
    """
    if load_dotenv_file:
        if env_file is not None:
            load_dotenv(dotenv_path=Path(env_file), override=override)
        else:
            load_dotenv(override=override)

    return Config(
        db_path=Path(_env_text("PORTFOLIO_DB_PATH", str(DEFAULT_DB_PATH))),
        notion_token=os.getenv("NOTION_TOKEN", "").strip(),
        notion_holdings_db_id=os.getenv("NOTION_HOLDINGS_DB_ID", "").strip(),
        notion_trades_db_id=os.getenv("NOTION_TRADES_DB_ID", "").strip(),
        notion_history_db_id=os.getenv("NOTION_HISTORY_DB_ID", "").strip(),
        notion_kpi_db_id=os.getenv("NOTION_KPI_DB_ID", "").strip(),
        notion_catalysts_db_id=os.getenv("NOTION_CATALYSTS_DB_ID", "").strip(),
        gmail_address=os.getenv("GMAIL_ADDRESS", "").strip(),
        gmail_app_password=os.getenv("GMAIL_APP_PASSWORD", "").strip(),
        dime_pdf_password=os.getenv("DIME_PDF_PASSWORD", "").strip(),
        include_fees_in_cost=_parse_bool(os.getenv("INCLUDE_FEES_IN_COST"), default=True),
        ignored_tickers=_parse_ticker_set(os.getenv("IGNORED_TICKERS")),
        fred_api_key=os.getenv("FRED_API_KEY", "").strip(),
        gmail_imap_host=_env_text("GMAIL_IMAP_HOST", DEFAULT_GMAIL_IMAP_HOST),
        gmail_imap_port=_env_int("GMAIL_IMAP_PORT", DEFAULT_GMAIL_IMAP_PORT, minimum=1),
        gmail_mailbox=_env_text("GMAIL_MAILBOX", DEFAULT_GMAIL_MAILBOX),
        dime_sender=_env_text("DIME_SENDER", DEFAULT_DIME_SENDER),
        benchmark_ticker=_env_text("BENCHMARK_TICKER", DEFAULT_BENCHMARK_TICKER).upper(),
        yahoo_gold_ticker=_env_text("YAHOO_GOLD_TICKER", DEFAULT_YAHOO_GOLD_TICKER).upper(),
        yahoo_usd_thb_ticker=_env_text("YAHOO_USD_THB_TICKER", DEFAULT_YAHOO_USD_THB_TICKER).upper(),
        usd_cash_ticker=_env_text("USD_CASH_TICKER", DEFAULT_USD_CASH_TICKER).upper(),
        share_reconcile_tolerance=_env_nonnegative_float(
            "SHARE_RECONCILE_TOLERANCE", DEFAULT_SHARE_RECONCILE_TOLERANCE,
        ),
        catalyst_days_ahead=_env_int("CATALYST_DAYS_AHEAD", DEFAULT_CATALYST_DAYS_AHEAD),
        catalyst_request_delay_seconds=_env_nonnegative_float(
            "CATALYST_REQUEST_DELAY_SECONDS", DEFAULT_CATALYST_REQUEST_DELAY_SECONDS,
        ),
        backup_keep_days=_env_int("BACKUP_KEEP_DAYS", DEFAULT_BACKUP_KEEP_DAYS, minimum=1),
        cron_log_max_bytes=_env_int("CRON_LOG_MAX_BYTES", DEFAULT_CRON_LOG_MAX_BYTES, minimum=1),
        price_post_close_minutes=_env_int("PRICE_POST_CLOSE_MINUTES", DEFAULT_PRICE_POST_CLOSE_MINUTES),
    )
