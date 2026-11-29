"""Typed configuration loader for Dime! Investment Tracking."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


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

    db_path: Path = Path("data/portfolio.db")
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

    db_path_raw = os.getenv("PORTFOLIO_DB_PATH", "").strip()
    db_path = Path(db_path_raw) if db_path_raw else Path("data/portfolio.db")

    return Config(
        db_path=db_path,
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
    )
