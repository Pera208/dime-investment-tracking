"""Local SQLite ledger and weighted-average cost basis engine."""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from src.config import DEFAULT_BENCHMARK_TICKER, DEFAULT_DB_PATH
from src.dime_parser import ParsedTrade

logger = logging.getLogger(__name__)

FULL_EXIT_EPSILON = 1e-6

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS processed_emails (
  message_id TEXT PRIMARY KEY,
  subject TEXT,
  processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
  order_id TEXT NOT NULL,
  ticker TEXT NOT NULL,
  trade_date TEXT NOT NULL,
  trade_type TEXT NOT NULL,
  shares REAL NOT NULL,
  price_usd REAL NOT NULL,
  gross_usd REAL NOT NULL,
  fee_usd REAL NOT NULL,
  total_usd REAL NOT NULL,
  gross_thb REAL NOT NULL,
  total_thb REAL NOT NULL,
  fee_thb REAL NOT NULL,
  fx_rate_at_buy REAL NOT NULL,
  withholding_tax_usd REAL DEFAULT 0,
  notion_page_id TEXT,
  PRIMARY KEY (order_id, ticker)
);

CREATE TABLE IF NOT EXISTS holdings (
  ticker TEXT PRIMARY KEY,
  asset_type TEXT,
  status TEXT NOT NULL DEFAULT 'Active',
  current_shares REAL NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  cost_thb REAL NOT NULL DEFAULT 0,
  avg_price_usd REAL NOT NULL DEFAULT 0,
  avg_buy_fx REAL NOT NULL DEFAULT 0,
  realized_pl_usd REAL NOT NULL DEFAULT 0,
  notion_page_id TEXT
);

CREATE TABLE IF NOT EXISTS stock_splits (
  ticker TEXT NOT NULL,
  split_date TEXT NOT NULL,
  ratio REAL NOT NULL,
  PRIMARY KEY (ticker, split_date)
);

CREATE TABLE IF NOT EXISTS monthly_snapshots (
  statement_month TEXT PRIMARY KEY,
  cash_usd REAL NOT NULL DEFAULT 0,
  cumulative_dividends_usd REAL NOT NULL DEFAULT 0,
  usd_thb REAL,
  recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""

_ORDER_ID_INT_RE = re.compile(r"^\s*(\d+)")
_TRADE_TYPE_PRIORITY: dict[str, int] = {
    "BUY": 0,
    "REW": 1,
    "SELL": 2,
    "DIVIDEND": 3,
}


def _order_id_sort_int(order_id: str) -> int:
    match = _ORDER_ID_INT_RE.match(order_id)
    return int(match.group(1)) if match else 0


@dataclass(frozen=True)
class TradeRecord:
    """Canonical trade row stored in SQLite ``trades`` table."""

    order_id: str
    ticker: str
    trade_date: str  # YYYY-MM-DD
    trade_type: str  # BUY, SELL, DIVIDEND
    shares: float
    price_usd: float
    gross_usd: float
    fee_usd: float
    total_usd: float
    gross_thb: float
    total_thb: float
    fee_thb: float
    fx_rate_at_buy: float
    withholding_tax_usd: float = 0.0
    notion_page_id: str | None = None


@dataclass(frozen=True)
class HoldingRecord:
    """Aggregated holding position stored in SQLite ``holdings`` table."""

    ticker: str
    asset_type: str | None
    status: str
    current_shares: float
    cost_usd: float
    cost_thb: float
    avg_price_usd: float
    avg_buy_fx: float
    notion_page_id: str | None = None
    realized_pl_usd: float = 0.0


@dataclass(frozen=True)
class StockSplitRecord:
    """Corporate stock split row stored in SQLite ``stock_splits`` table."""

    ticker: str
    split_date: str  # YYYY-MM-DD
    ratio: float  # e.g., 8.0 for an 8:1 forward split


@dataclass(frozen=True)
class MonthlySnapshotRecord:
    """Monthly Statement USD cash & cumulative dividends snapshot stored in SQLite."""

    statement_month: str  # YYYY-MM
    cash_usd: float
    cumulative_dividends_usd: float
    usd_thb: float | None
    recorded_at: str


@dataclass(frozen=True)
class PositionValuation:
    """Zero-drift live valuation and THB Stock/FX P/L decomposition."""

    ticker: str
    current_shares: float
    live_price_usd: float
    live_usd_thb: float
    value_usd: float
    value_thb: float
    cost_usd: float
    cost_thb: float
    pl_usd: float
    pl_pct: float
    stock_pl_thb: float
    fx_pl_thb: float
    total_pl_thb: float


def compute_position_valuation(
    holding: HoldingRecord,
    live_price_usd: float,
    live_usd_thb: float,
) -> PositionValuation:
    """Compute zero-drift valuation and Stock/FX THB P/L breakdown from scratch."""
    value_usd = holding.current_shares * live_price_usd
    value_thb = value_usd * live_usd_thb
    pl_usd = value_usd - holding.cost_usd
    pl_pct = (pl_usd / holding.cost_usd) if holding.cost_usd > 0 else 0.0
    stock_pl_thb = (value_usd - holding.cost_usd) * live_usd_thb
    fx_pl_thb = holding.cost_usd * (live_usd_thb - holding.avg_buy_fx)
    total_pl_thb = stock_pl_thb + fx_pl_thb

    return PositionValuation(
        ticker=holding.ticker,
        current_shares=holding.current_shares,
        live_price_usd=live_price_usd,
        live_usd_thb=live_usd_thb,
        value_usd=value_usd,
        value_thb=value_thb,
        cost_usd=holding.cost_usd,
        cost_thb=holding.cost_thb,
        pl_usd=pl_usd,
        pl_pct=pl_pct,
        stock_pl_thb=stock_pl_thb,
        fx_pl_thb=fx_pl_thb,
        total_pl_thb=total_pl_thb,
    )


def _normalize_trade(trade: TradeRecord | ParsedTrade | Mapping[str, Any]) -> TradeRecord:
    if isinstance(trade, TradeRecord):
        raw_type = trade.trade_type.strip().upper()
        trade_type = "SELL" if raw_type == "SEL" else raw_type
        return TradeRecord(
            order_id=trade.order_id.strip(),
            ticker=trade.ticker.strip().upper(),
            trade_date=trade.trade_date.strip(),
            trade_type=trade_type,
            shares=float(trade.shares),
            price_usd=float(trade.price_usd),
            gross_usd=float(trade.gross_usd),
            fee_usd=float(trade.fee_usd),
            total_usd=float(trade.total_usd),
            gross_thb=float(trade.gross_thb),
            total_thb=float(trade.total_thb),
            fee_thb=float(trade.fee_thb),
            fx_rate_at_buy=float(trade.fx_rate_at_buy),
            withholding_tax_usd=float(trade.withholding_tax_usd),
            notion_page_id=trade.notion_page_id,
        )

    if isinstance(trade, ParsedTrade):
        raw_type = trade.trade_type.strip().upper()
        trade_type = "SELL" if raw_type == "SEL" else raw_type
        return TradeRecord(
            order_id=trade.order_id.strip(),
            ticker=trade.ticker.strip().upper(),
            trade_date=trade.trade_date.strip(),
            trade_type=trade_type,
            shares=float(trade.shares),
            price_usd=float(trade.price_usd),
            gross_usd=float(trade.gross_usd),
            fee_usd=float(trade.fee_usd),
            total_usd=float(trade.total_usd),
            gross_thb=float(trade.gross_thb),
            total_thb=float(trade.total_thb),
            fee_thb=float(trade.fee_thb),
            fx_rate_at_buy=float(trade.fx_rate_at_buy),
            withholding_tax_usd=float(trade.withholding_tax_usd),
            notion_page_id=None,
        )

    if isinstance(trade, Mapping):
        raw_type = str(trade["trade_type"]).strip().upper()
        trade_type = "SELL" if raw_type == "SEL" else raw_type
        total_usd = float(trade["total_usd"])
        total_thb = float(trade["total_thb"])
        gross_usd = float(trade["gross_usd"])
        gross_thb = float(trade["gross_thb"])
        fx_rate = (
            float(trade["fx_rate_at_buy"])
            if "fx_rate_at_buy" in trade and trade["fx_rate_at_buy"] is not None
            else (total_thb / total_usd if total_usd > 0 else (gross_thb / gross_usd if gross_usd > 0 else 0.0))
        )
        return TradeRecord(
            order_id=str(trade["order_id"]).strip(),
            ticker=str(trade["ticker"]).strip().upper(),
            trade_date=str(trade["trade_date"]).strip(),
            trade_type=trade_type,
            shares=float(trade["shares"]),
            price_usd=float(trade["price_usd"]),
            gross_usd=gross_usd,
            fee_usd=float(trade.get("fee_usd", 0.0)),
            total_usd=total_usd,
            gross_thb=gross_thb,
            total_thb=total_thb,
            fee_thb=float(trade.get("fee_thb", 0.0)),
            fx_rate_at_buy=fx_rate,
            withholding_tax_usd=float(trade.get("withholding_tax_usd", 0.0)),
            notion_page_id=trade.get("notion_page_id"),
        )

    raise TypeError(f"Unsupported trade type: {type(trade)!r}")


class Ledger:
    """SQLite operational source of truth for emails, trades, and holdings."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH, *, include_fees_in_cost: bool = True) -> None:
        self.db_path = str(db_path)
        self.include_fees_in_cost = include_fees_in_cost

        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(SCHEMA_SQL)
            # Ensure gross_thb exists on older local DBs created prior to adding gross_thb
            trade_cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(trades)").fetchall()
            }
            if "gross_thb" not in trade_cols:
                self.conn.execute("ALTER TABLE trades ADD COLUMN gross_thb REAL NOT NULL DEFAULT 0")

            # Ensure realized_pl_usd exists on older local DBs created prior to v2.0
            holding_cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(holdings)").fetchall()
            }
            if "realized_pl_usd" not in holding_cols:
                self.conn.execute(
                    "ALTER TABLE holdings ADD COLUMN realized_pl_usd REAL NOT NULL DEFAULT 0"
                )

    def integrity_check(self) -> str:
        """Run ``PRAGMA integrity_check`` and return the status string (``'ok'`` when healthy)."""
        row = self.conn.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "error"

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @classmethod
    def open_dry_run_copy(
        cls,
        db_path: str | Path = DEFAULT_DB_PATH,
        *,
        include_fees_in_cost: bool = True,
    ) -> Ledger:
        """Return an in-memory copy of an existing SQLite DB without ever writing to disk."""
        mem_ledger = cls(":memory:", include_fees_in_cost=include_fees_in_cost)
        if str(db_path) != ":memory:":
            resolved = Path(db_path).resolve()
            if resolved.exists():
                src_conn = sqlite3.connect(f"file:{resolved.as_posix()}?mode=ro", uri=True)
                try:
                    src_conn.backup(mem_ledger.conn)
                finally:
                    src_conn.close()
                mem_ledger._init_schema()
        return mem_ledger

    # ------------------------------------------------------------------
    # Processed email tracking
    # ------------------------------------------------------------------

    def is_email_processed(self, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM processed_emails WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return row is not None

    def mark_email_processed(
        self,
        message_id: str,
        subject: str | None = None,
        processed_at: str | None = None,
    ) -> bool:
        timestamp = processed_at or datetime.now(timezone.utc).isoformat()
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO processed_emails (message_id, subject, processed_at)
                VALUES (?, ?, ?)
                """,
                (message_id, subject, timestamp),
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Trades & holdings
    # ------------------------------------------------------------------

    def record_trade(
        self,
        trade: TradeRecord | ParsedTrade | Mapping[str, Any],
        *,
        asset_type: str | None = None,
        recompute: bool = True,
    ) -> bool:
        """Idempotently record a trade on (order_id, ticker) and recompute its holding.

        Returns True if the trade was newly inserted, or False if it already existed.
        """
        record = _normalize_trade(trade)
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO trades (
                    order_id,
                    ticker,
                    trade_date,
                    trade_type,
                    shares,
                    price_usd,
                    gross_usd,
                    fee_usd,
                    total_usd,
                    gross_thb,
                    total_thb,
                    fee_thb,
                    fx_rate_at_buy,
                    withholding_tax_usd,
                    notion_page_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.order_id,
                    record.ticker,
                    record.trade_date,
                    record.trade_type,
                    record.shares,
                    record.price_usd,
                    record.gross_usd,
                    record.fee_usd,
                    record.total_usd,
                    record.gross_thb,
                    record.total_thb,
                    record.fee_thb,
                    record.fx_rate_at_buy,
                    record.withholding_tax_usd,
                    record.notion_page_id,
                ),
            )
            inserted = cursor.rowcount > 0

        if inserted and recompute:
            self.recompute_holding(record.ticker, default_asset_type=asset_type)

        return inserted

    # ------------------------------------------------------------------
    # Stock splits
    # ------------------------------------------------------------------

    def record_split(
        self,
        ticker: str,
        split_date: str,
        ratio: float,
        *,
        recompute: bool = True,
    ) -> bool:
        """Idempotently record a stock split on (ticker, split_date) and recompute its holding.

        Returns True if newly inserted, or False if already recorded.
        """
        clean_ticker = ticker.strip().upper()
        clean_date = split_date.strip()
        clean_ratio = float(ratio)
        if not clean_ticker:
            raise ValueError("Stock split ticker must not be empty.")
        if clean_ratio <= 0:
            raise ValueError(f"Stock split ratio must be positive, got {ratio!r}.")

        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO stock_splits (ticker, split_date, ratio)
                VALUES (?, ?, ?)
                """,
                (clean_ticker, clean_date, clean_ratio),
            )
            inserted = cursor.rowcount > 0

        if inserted and recompute:
            self.recompute_holding(clean_ticker)

        return inserted

    def get_splits(self, ticker: str | None = None) -> list[StockSplitRecord]:
        if ticker is not None:
            rows = self.conn.execute(
                """
                SELECT ticker, split_date, ratio
                FROM stock_splits
                WHERE ticker = ?
                ORDER BY split_date ASC
                """,
                (ticker.strip().upper(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT ticker, split_date, ratio
                FROM stock_splits
                ORDER BY split_date ASC, ticker ASC
                """
            ).fetchall()

        return [
            StockSplitRecord(
                ticker=row["ticker"],
                split_date=row["split_date"],
                ratio=float(row["ratio"]),
            )
            for row in rows
        ]

    def get_earliest_trade_date(self, ticker: str) -> str | None:
        row = self.conn.execute(
            "SELECT MIN(trade_date) AS earliest FROM trades WHERE ticker = ?",
            (ticker.strip().upper(),),
        ).fetchone()
        if row is None or not row["earliest"]:
            return None
        return str(row["earliest"])

    def recompute_holding(
        self,
        ticker: str,
        *,
        default_asset_type: str | None = None,
    ) -> HoldingRecord | None:
        """Replay all trades and stock splits for ``ticker`` chronologically (date ASC).

        On the same date, split events are applied before trades (ex-date split happens
        before market open, so same-day trades are already denominated in post-split shares).
        Order-independent recomputation ensures out-of-order backfills and newly discovered
        splits yield exact weighted-average cost basis and share counts.
        """
        clean_ticker = ticker.strip().upper()
        trade_rows = self.conn.execute(
            """
            SELECT *
            FROM trades
            WHERE ticker = ?
            ORDER BY trade_date ASC,
                     CAST(order_id AS INTEGER) ASC,
                     order_id ASC,
                     CASE UPPER(trade_type)
                         WHEN 'BUY' THEN 0
                         WHEN 'REW' THEN 1
                         WHEN 'SELL' THEN 2
                         ELSE 3
                     END ASC
            """,
            (clean_ticker,),
        ).fetchall()

        if not trade_rows:
            return None

        split_rows = self.conn.execute(
            """
            SELECT ticker, split_date, ratio
            FROM stock_splits
            WHERE ticker = ?
            ORDER BY split_date ASC
            """,
            (clean_ticker,),
        ).fetchall()

        # Merge trades and splits chronologically:
        # (event_date, kind_prio, numeric_order_id, tx_type_prio, order_id_str, kind, row)
        # - kind_prio=0 for SPLIT so ex-date splits adjust pre-split shares before same-day trades
        # - For trades on the same date, numeric CAST(order_id AS INTEGER) ASC, with BUY/REW before SELL
        #   on identical date & order_id.
        timeline: list[tuple[str, int, int, int, str, str, sqlite3.Row]] = []
        for srow in split_rows:
            timeline.append((str(srow["split_date"]), 0, 0, 0, "", "SPLIT", srow))
        for trow in trade_rows:
            oid = str(trow["order_id"])
            ttype = str(trow["trade_type"]).upper()
            timeline.append(
                (
                    str(trow["trade_date"]),
                    1,
                    _order_id_sort_int(oid),
                    _TRADE_TYPE_PRIORITY.get(ttype, 3),
                    oid,
                    "TRADE",
                    trow,
                )
            )
        timeline.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))

        existing = self.conn.execute(
            "SELECT asset_type, notion_page_id FROM holdings WHERE ticker = ?",
            (clean_ticker,),
        ).fetchone()
        asset_type = existing["asset_type"] if existing and existing["asset_type"] else default_asset_type
        notion_page_id = existing["notion_page_id"] if existing else None

        current_shares = 0.0
        cost_usd = 0.0
        cost_thb = 0.0
        avg_price_usd = 0.0
        avg_buy_fx = 0.0
        realized_pl_usd = 0.0
        status = "Active"

        for _event_date, _kp, _oid_int, _tp, _oid_str, kind, row in timeline:
            if kind == "SPLIT":
                ratio = float(row["ratio"])
                if ratio > 0 and current_shares > FULL_EXIT_EPSILON:
                    current_shares *= ratio
                    avg_price_usd /= ratio
                    # cost_usd, cost_thb, and avg_buy_fx remain unchanged
                continue

            trade_type = str(row["trade_type"]).upper()
            shares = float(row["shares"])

            if trade_type == "BUY":
                if self.include_fees_in_cost:
                    trade_cost_usd = float(row["total_usd"])
                    trade_cost_thb = float(row["total_thb"])
                else:
                    trade_cost_usd = float(row["gross_usd"])
                    trade_cost_thb = float(row["gross_thb"])

                current_shares += shares
                cost_usd += trade_cost_usd
                cost_thb += trade_cost_thb
                avg_price_usd = cost_usd / current_shares if current_shares > 0 else 0.0
                avg_buy_fx = cost_thb / cost_usd if cost_usd > 0 else 0.0
                status = "Active"

            elif trade_type == "REW":
                current_shares += shares
                avg_price_usd = cost_usd / current_shares if current_shares > 0 else 0.0
                avg_buy_fx = cost_thb / cost_usd if cost_usd > 0 else 0.0
                status = "Active"

            elif trade_type == "SELL":
                sell_proceeds_usd = (
                    float(row["total_usd"])
                    if self.include_fees_in_cost
                    else float(row["gross_usd"])
                )
                basis_sold_usd = min(shares, max(current_shares, 0.0)) * avg_price_usd
                realized_pl_usd += sell_proceeds_usd - basis_sold_usd

                cost_usd -= shares * avg_price_usd
                cost_thb -= shares * avg_price_usd * avg_buy_fx
                current_shares -= shares

                if current_shares < -FULL_EXIT_EPSILON:
                    logger.warning(
                        "Oversell detected for %s (order_id=%s, trade_date=%s): "
                        "remaining shares %.8f < -%g; clamping to 0 and marking Closed.",
                        clean_ticker,
                        row["order_id"],
                        row["trade_date"],
                        current_shares,
                        FULL_EXIT_EPSILON,
                    )

                if current_shares <= FULL_EXIT_EPSILON:
                    current_shares = 0.0
                    cost_usd = 0.0
                    cost_thb = 0.0
                    avg_price_usd = 0.0
                    avg_buy_fx = 0.0
                    status = "Closed"

            # DIVIDEND and other non-share-modifying events leave basis untouched.

        with self.conn:
            self.conn.execute(
                """
                INSERT INTO holdings (
                    ticker,
                    asset_type,
                    status,
                    current_shares,
                    cost_usd,
                    cost_thb,
                    avg_price_usd,
                    avg_buy_fx,
                    realized_pl_usd,
                    notion_page_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ticker) DO UPDATE SET
                    asset_type = COALESCE(holdings.asset_type, excluded.asset_type),
                    status = excluded.status,
                    current_shares = excluded.current_shares,
                    cost_usd = excluded.cost_usd,
                    cost_thb = excluded.cost_thb,
                    avg_price_usd = excluded.avg_price_usd,
                    avg_buy_fx = excluded.avg_buy_fx,
                    realized_pl_usd = excluded.realized_pl_usd
                """,
                (
                    clean_ticker,
                    asset_type,
                    status,
                    current_shares,
                    cost_usd,
                    cost_thb,
                    avg_price_usd,
                    avg_buy_fx,
                    realized_pl_usd,
                    notion_page_id,
                ),
            )

        return self.get_holding(clean_ticker)

    def recompute_all_holdings(self) -> list[HoldingRecord]:
        tickers = [
            row["ticker"]
            for row in self.conn.execute("SELECT DISTINCT ticker FROM trades ORDER BY ticker ASC").fetchall()
        ]
        results: list[HoldingRecord] = []
        for ticker in tickers:
            holding = self.recompute_holding(ticker)
            if holding is not None:
                results.append(holding)
        return results

    def get_holding(self, ticker: str) -> HoldingRecord | None:
        row = self.conn.execute(
            "SELECT * FROM holdings WHERE ticker = ?",
            (ticker.strip().upper(),),
        ).fetchone()
        if row is None:
            return None
        return HoldingRecord(
            ticker=row["ticker"],
            asset_type=row["asset_type"],
            status=row["status"],
            current_shares=float(row["current_shares"]),
            cost_usd=float(row["cost_usd"]),
            cost_thb=float(row["cost_thb"]),
            avg_price_usd=float(row["avg_price_usd"]),
            avg_buy_fx=float(row["avg_buy_fx"]),
            notion_page_id=row["notion_page_id"],
            realized_pl_usd=float(row["realized_pl_usd"] or 0.0),
        )

    def get_all_holdings(self, *, status: str | None = None) -> list[HoldingRecord]:
        if status is not None:
            rows = self.conn.execute(
                "SELECT * FROM holdings WHERE status = ? ORDER BY ticker ASC",
                (status,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM holdings ORDER BY ticker ASC").fetchall()

        return [
            HoldingRecord(
                ticker=row["ticker"],
                asset_type=row["asset_type"],
                status=row["status"],
                current_shares=float(row["current_shares"]),
                cost_usd=float(row["cost_usd"]),
                cost_thb=float(row["cost_thb"]),
                avg_price_usd=float(row["avg_price_usd"]),
                avg_buy_fx=float(row["avg_buy_fx"]),
                notion_page_id=row["notion_page_id"],
                realized_pl_usd=float(row["realized_pl_usd"] or 0.0),
            )
            for row in rows
        ]

    def get_trades(self, ticker: str | None = None) -> list[TradeRecord]:
        if ticker is not None:
            rows = self.conn.execute(
                """
                SELECT * FROM trades
                WHERE ticker = ?
                ORDER BY trade_date ASC, CAST(order_id AS INTEGER) ASC, order_id ASC
                """,
                (ticker.strip().upper(),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM trades ORDER BY trade_date ASC, CAST(order_id AS INTEGER) ASC, order_id ASC, ticker ASC"
            ).fetchall()

        return [
            TradeRecord(
                order_id=row["order_id"],
                ticker=row["ticker"],
                trade_date=row["trade_date"],
                trade_type=row["trade_type"],
                shares=float(row["shares"]),
                price_usd=float(row["price_usd"]),
                gross_usd=float(row["gross_usd"]),
                fee_usd=float(row["fee_usd"]),
                total_usd=float(row["total_usd"]),
                gross_thb=float(row["gross_thb"]),
                total_thb=float(row["total_thb"]),
                fee_thb=float(row["fee_thb"]),
                fx_rate_at_buy=float(row["fx_rate_at_buy"]),
                withholding_tax_usd=float(row["withholding_tax_usd"]),
                notion_page_id=row["notion_page_id"],
            )
            for row in rows
        ]

    def set_holding_notion_page_id(self, ticker: str, page_id: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE holdings SET notion_page_id = ? WHERE ticker = ?",
                (page_id, ticker.strip().upper()),
            )

    def set_trade_notion_page_id(self, order_id: str, ticker: str, page_id: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE trades SET notion_page_id = ? WHERE order_id = ? AND ticker = ?",
                (page_id, order_id.strip(), ticker.strip().upper()),
            )

    def get_unsynced_trades(self) -> list[TradeRecord]:
        rows = self.conn.execute(
            """
            SELECT * FROM trades
            WHERE notion_page_id IS NULL OR notion_page_id = ''
            ORDER BY trade_date ASC, CAST(order_id AS INTEGER) ASC, order_id ASC, ticker ASC
            """
        ).fetchall()
        return [
            TradeRecord(
                order_id=row["order_id"],
                ticker=row["ticker"],
                trade_date=row["trade_date"],
                trade_type=row["trade_type"],
                shares=float(row["shares"]),
                price_usd=float(row["price_usd"]),
                gross_usd=float(row["gross_usd"]),
                fee_usd=float(row["fee_usd"]),
                total_usd=float(row["total_usd"]),
                gross_thb=float(row["gross_thb"]),
                total_thb=float(row["total_thb"]),
                fee_thb=float(row["fee_thb"]),
                fx_rate_at_buy=float(row["fx_rate_at_buy"]),
                withholding_tax_usd=float(row["withholding_tax_usd"]),
                notion_page_id=row["notion_page_id"],
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Monthly snapshots (USD cash & cumulative dividends)
    # ------------------------------------------------------------------

    def upsert_monthly_snapshot(
        self,
        statement_month: str,
        *,
        cash_usd: float,
        cumulative_dividends_usd: float,
        usd_thb: float | None = None,
        recorded_at: str | None = None,
    ) -> MonthlySnapshotRecord:
        clean_month = statement_month.strip()
        ts = recorded_at or datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO monthly_snapshots (
                    statement_month, cash_usd, cumulative_dividends_usd, usd_thb, recorded_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(statement_month) DO UPDATE SET
                    cash_usd = excluded.cash_usd,
                    cumulative_dividends_usd = excluded.cumulative_dividends_usd,
                    usd_thb = COALESCE(excluded.usd_thb, monthly_snapshots.usd_thb),
                    recorded_at = excluded.recorded_at
                """,
                (
                    clean_month,
                    float(cash_usd),
                    float(cumulative_dividends_usd),
                    float(usd_thb) if usd_thb is not None else None,
                    ts,
                ),
            )
        return MonthlySnapshotRecord(
            statement_month=clean_month,
            cash_usd=float(cash_usd),
            cumulative_dividends_usd=float(cumulative_dividends_usd),
            usd_thb=float(usd_thb) if usd_thb is not None else None,
            recorded_at=ts,
        )

    def get_monthly_snapshots(self) -> list[MonthlySnapshotRecord]:
        rows = self.conn.execute(
            """
            SELECT statement_month, cash_usd, cumulative_dividends_usd, usd_thb, recorded_at
            FROM monthly_snapshots
            ORDER BY statement_month ASC
            """
        ).fetchall()
        return [
            MonthlySnapshotRecord(
                statement_month=str(r["statement_month"]),
                cash_usd=float(r["cash_usd"]),
                cumulative_dividends_usd=float(r["cumulative_dividends_usd"]),
                usd_thb=float(r["usd_thb"]) if r["usd_thb"] is not None else None,
                recorded_at=str(r["recorded_at"]),
            )
            for r in rows
        ]

    def get_latest_monthly_snapshot(self) -> MonthlySnapshotRecord | None:
        snapshots = self.get_monthly_snapshots()
        return snapshots[-1] if snapshots else None

    # ------------------------------------------------------------------
    # Key-value app_state (cached FX rate, last sync timestamp, etc.)
    # ------------------------------------------------------------------

    def set_state(self, key: str, value: str, *, updated_at: str | None = None) -> None:
        ts = updated_at or datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO app_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key.strip(), str(value), ts),
            )

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM app_state WHERE key = ?",
            (key.strip(),),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def get_cached_usd_thb(self) -> float | None:
        raw = self.get_state("last_usd_thb")
        if raw is None:
            return None
        try:
            val = float(raw)
            return val if val > 0 else None
        except ValueError:
            return None

    def set_cached_usd_thb(self, rate: float) -> None:
        if rate > 0:
            self.set_state("last_usd_thb", f"{float(rate):.6f}")

    def get_voo_base_price(self, ticker: str = DEFAULT_BENCHMARK_TICKER) -> float | None:
        key = "voo_base_price" if ticker == DEFAULT_BENCHMARK_TICKER else f"benchmark_base_price:{ticker}"
        raw = self.get_state(key)
        if raw is None:
            return None
        try:
            val = float(raw)
            return val if val > 0 else None
        except ValueError:
            return None

    def set_voo_base_price(self, price: float, ticker: str = DEFAULT_BENCHMARK_TICKER) -> None:
        if price > 0:
            key = "voo_base_price" if ticker == DEFAULT_BENCHMARK_TICKER else f"benchmark_base_price:{ticker}"
            self.set_state(key, f"{float(price):.6f}")

    def get_portfolio_base_pl_pct(self, ticker: str = DEFAULT_BENCHMARK_TICKER) -> float | None:
        key = "portfolio_base_pl_pct"
        if ticker != DEFAULT_BENCHMARK_TICKER:
            key = f"{key}:{ticker}"
        raw = self.get_state(key)
        if raw is None:
            return None
        try:
            val = float(raw)
            if val != val or val <= -1.0:
                return None
            return val
        except ValueError:
            return None

    def set_portfolio_base_pl_pct(self, pl_pct: float, ticker: str = DEFAULT_BENCHMARK_TICKER) -> None:
        val = float(pl_pct)
        if val == val and val > -1.0:
            key = "portfolio_base_pl_pct"
            if ticker != DEFAULT_BENCHMARK_TICKER:
                key = f"{key}:{ticker}"
            self.set_state(key, f"{val:.8f}")

    # ------------------------------------------------------------------
    # Atomic ticker rename
    # ------------------------------------------------------------------

    def rename_ticker(self, old_ticker: str, new_ticker: str) -> dict[str, int]:
        """Atomically migrate ``old_ticker`` -> ``new_ticker`` across trades, splits, and holdings."""
        old_clean = old_ticker.strip().upper()
        new_clean = new_ticker.strip().upper()
        if not old_clean or not new_clean:
            raise ValueError("Both old_ticker and new_ticker must be non-empty.")
        if old_clean == new_clean:
            raise ValueError(f"Old and new ticker are identical ({old_clean}).")

        with self.conn:
            old_holding = self.conn.execute(
                "SELECT asset_type, notion_page_id FROM holdings WHERE ticker = ?",
                (old_clean,),
            ).fetchone()
            new_holding = self.conn.execute(
                "SELECT asset_type, notion_page_id FROM holdings WHERE ticker = ?",
                (new_clean,),
            ).fetchone()

            trades_cursor = self.conn.execute(
                "UPDATE OR IGNORE trades SET ticker = ? WHERE ticker = ?",
                (new_clean, old_clean),
            )
            trades_moved = trades_cursor.rowcount
            self.conn.execute("DELETE FROM trades WHERE ticker = ?", (old_clean,))

            splits_cursor = self.conn.execute(
                "UPDATE OR IGNORE stock_splits SET ticker = ? WHERE ticker = ?",
                (new_clean, old_clean),
            )
            splits_moved = splits_cursor.rowcount
            self.conn.execute("DELETE FROM stock_splits WHERE ticker = ?", (old_clean,))

            holdings_moved = 0
            if old_holding is not None:
                holdings_moved = 1
                if new_holding is None:
                    self.conn.execute(
                        "UPDATE holdings SET ticker = ? WHERE ticker = ?",
                        (new_clean, old_clean),
                    )
                else:
                    # Preserve asset_type / notion_page_id on target if missing
                    merged_type = new_holding["asset_type"] or old_holding["asset_type"]
                    merged_page = new_holding["notion_page_id"] or old_holding["notion_page_id"]
                    self.conn.execute(
                        "UPDATE holdings SET asset_type = ?, notion_page_id = ? WHERE ticker = ?",
                        (merged_type, merged_page, new_clean),
                    )
                    self.conn.execute("DELETE FROM holdings WHERE ticker = ?", (old_clean,))

        if trades_moved > 0 or self.get_trades(new_clean):
            self.recompute_holding(new_clean)

        return {
            "trades_moved": trades_moved,
            "splits_moved": splits_moved,
            "holdings_moved": holdings_moved,
        }


