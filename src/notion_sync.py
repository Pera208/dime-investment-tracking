"""Rate-limited Notion REST client and schema helpers for Dime! Investment Tracking.

Follows AGENTS.md Sections 6 & 7:
- 0.35s throttle between Notion write requests (POST/PATCH).
- Exponential backoff on HTTP 429 (respecting Retry-After header when present).
- Exact property names for Dime Investment, Dime Trade Logs, Dime Portfolio History,
  and Dime KPI Cards — never writing read-only formula properties like ``P/L ($)``.
- Diffs rounded values before patching so unchanged rows are skipped.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from src.config import DEFAULT_BENCHMARK_TICKER, DEFAULT_USD_CASH_TICKER
from src.ledger import HoldingRecord, TradeRecord

logger = logging.getLogger(__name__)

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2022-06-28"

WRITE_THROTTLE_SECONDS = 0.35
DEFAULT_MAX_RETRIES = 5
DEFAULT_BASE_BACKOFF_SECONDS = 0.5

US_SYNCABLE_ASSET_TYPES = frozenset({"Individual Stock", "Equity ETF", "Bond / Cash ETF"})
LIVE_PRICED_ASSET_TYPES = US_SYNCABLE_ASSET_TYPES | frozenset({"Gold"})
CASH_ASSET_TYPES = frozenset({"Cash"})
READ_ONLY_HOLDING_PROPERTIES = frozenset({"P/L ($)"})

DEFAULT_ROUNDING_DECIMALS: dict[str, int] = {
    "Current Shares": 7,
    "Shares": 7,
    "Avg Price USD": 4,
    "Current Price USD": 4,
    "Price USD": 4,
    "FX Rate": 4,
    "USD/THB": 4,
    "Cost ($)": 2,
    "Value ($)": 2,
    "Value (฿)": 2,
    "Value USD": 2,
    "Value THB": 2,
    "Cost USD": 2,
    "P/L USD": 2,
    "Total USD": 2,
    "Total THB": 2,
    "Fee & VAT (THB)": 2,
    "Withholding Tax USD": 2,
    "P/L %": 6,
    "Daily %": 6,
    "Portfolio Return %": 6,
    "VOO Price": 2,
    "VOO Return %": 6,
    "Alpha vs VOO %": 6,
}


class NotionAPIError(RuntimeError):
    """Raised when a Notion API request fails permanently."""


# ---------------------------------------------------------------------------
# Property builders & extractors
# ---------------------------------------------------------------------------


def prop_title(text: str) -> dict[str, Any]:
    return {"title": [{"type": "text", "text": {"content": text}}]}


def prop_rich_text(text: str) -> dict[str, Any]:
    return {"rich_text": [{"type": "text", "text": {"content": text}}]}


def prop_select(name: str) -> dict[str, Any]:
    return {"select": {"name": name}}


def prop_number(value: float | int, *, decimals: int | None = None) -> dict[str, Any]:
    rounded = round(float(value), decimals) if decimals is not None else float(value)
    return {"number": rounded}


def prop_date(iso_str: str) -> dict[str, Any]:
    return {"date": {"start": iso_str}}


def prop_relation(page_ids: list[str]) -> dict[str, Any]:
    return {"relation": [{"id": pid} for pid in page_ids]}


def build_external_icon(url: str) -> dict[str, Any]:
    return {"type": "external", "external": {"url": url}}


def build_emoji_icon(emoji: str) -> dict[str, Any]:
    return {"type": "emoji", "emoji": emoji}


def normalize_notion_icon(raw_icon: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a Notion page icon payload for safe reuse with the Notion API.

    - Preserves ``external`` icons with a non-empty URL.
    - Preserves ``emoji`` icons with a non-empty emoji string.
    - Ignores Notion-hosted ``file`` icons (their S3 URLs expire and cannot be re-submitted).
    """
    if not isinstance(raw_icon, Mapping):
        return None
    icon_type = raw_icon.get("type")
    if icon_type == "external":
        ext = raw_icon.get("external")
        if isinstance(ext, Mapping):
            url = str(ext.get("url") or "").strip()
            if url:
                return {"type": "external", "external": {"url": url}}
        return None
    if icon_type == "emoji":
        emoji = str(raw_icon.get("emoji") or "").strip()
        if emoji:
            return {"type": "emoji", "emoji": emoji}
        return None
    return None


def extract_property_value(prop: Mapping[str, Any] | None) -> Any:
    """Extract a plain Python value from a Notion page property object."""
    if not prop:
        return None

    ptype = prop.get("type")
    if ptype == "title":
        items = prop.get("title") or []
        return "".join(item.get("plain_text") or item.get("text", {}).get("content", "") for item in items).strip()
    if ptype == "rich_text":
        items = prop.get("rich_text") or []
        return "".join(item.get("plain_text") or item.get("text", {}).get("content", "") for item in items).strip()
    if ptype == "number":
        return prop.get("number")
    if ptype == "select":
        sel = prop.get("select")
        return sel.get("name") if isinstance(sel, Mapping) else None
    if ptype == "date":
        dt = prop.get("date")
        return dt.get("start") if isinstance(dt, Mapping) else None
    if ptype == "relation":
        rels = prop.get("relation") or []
        return [r.get("id") for r in rels if isinstance(r, Mapping) and r.get("id")]
    if ptype == "formula":
        formula = prop.get("formula") or {}
        ftype = formula.get("type")
        return formula.get(ftype) if ftype else None

    # Fallback when comparing against our own write payload dicts (no "type" key)
    if "title" in prop:
        return "".join(i.get("text", {}).get("content", "") for i in prop["title"]).strip()
    if "rich_text" in prop:
        return "".join(i.get("text", {}).get("content", "") for i in prop["rich_text"]).strip()
    if "number" in prop:
        return prop["number"]
    if "select" in prop:
        sel = prop["select"]
        return sel.get("name") if isinstance(sel, Mapping) else None
    if "date" in prop:
        dt = prop["date"]
        return dt.get("start") if isinstance(dt, Mapping) else None
    if "relation" in prop:
        return [r.get("id") for r in prop["relation"] if isinstance(r, Mapping) and r.get("id")]
    return None


def _normalize_iso_date_value(value: str) -> Any:
    """Normalize ISO date vs ISO datetime strings for Notion diff comparisons.

    - Date-only strings (``YYYY-MM-DD``) remain distinct from ISO datetimes so existing
      date-only rows get upgraded when a timestamp is added.
    - Timezone-aware ISO datetimes (e.g., ``2026-12-09T14:00:00.000-05:00`` vs
      ``2026-12-09T19:00:00.000Z`` vs ``2026-12-09T14:00:00-05:00``) normalize to the same
      UTC instant (second precision) so subsequent runs diff-skip cleanly without thrashing.
    """
    text = value.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return ("date", text)
    if "T" in text:
        try:
            iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is not None:
                return ("datetime", dt.astimezone(timezone.utc).replace(microsecond=0).isoformat())
            return ("datetime_naive", dt.replace(microsecond=0).isoformat())
        except ValueError:
            return text
    return text


def _is_date_property(prop: Mapping[str, Any] | None) -> bool:
    if not isinstance(prop, Mapping):
        return False
    return prop.get("type") == "date" or "date" in prop


def _normalize_for_diff(
    prop_name: str,
    value: Any,
    rounding: Mapping[str, int],
    *,
    is_date: bool = False,
) -> Any:
    if is_date and isinstance(value, str):
        return _normalize_iso_date_value(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        decimals = rounding.get(prop_name, 4)
        return round(float(value), decimals)
    if isinstance(value, list):
        return sorted(str(v) for v in value)
    return value


def diff_notion_properties(
    existing_properties: Mapping[str, Any],
    desired_properties: Mapping[str, Any],
    *,
    rounding: Mapping[str, int] = DEFAULT_ROUNDING_DECIMALS,
    volatile_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Return the subset of ``desired_properties`` that differs from ``existing_properties``.

    - Rounds numeric properties before comparison so insignificant float drift is ignored.
    - Never returns any read-only formula property (``P/L ($)``).
    - If ONLY ``volatile_keys`` (e.g., ``Last Synced``) differ, returns ``{}`` so
      unchanged rows are skipped; if any substantive field changed, volatile keys
      are included in the patch payload.
    """
    changed: dict[str, Any] = {}
    substantive_change = False

    for name, desired_prop in desired_properties.items():
        if name in READ_ONLY_HOLDING_PROPERTIES:
            continue

        existing_prop = existing_properties.get(name)
        existing_val = extract_property_value(existing_prop)
        desired_val = extract_property_value(desired_prop)
        is_date_prop = _is_date_property(desired_prop) or _is_date_property(existing_prop)

        norm_existing = _normalize_for_diff(name, existing_val, rounding, is_date=is_date_prop)
        norm_desired = _normalize_for_diff(name, desired_val, rounding, is_date=is_date_prop)

        if norm_existing != norm_desired:
            changed[name] = desired_prop
            if name not in volatile_keys:
                substantive_change = True

    if not substantive_change:
        return {}

    # Ensure volatile keys (e.g. Last Synced) are included whenever a substantive change occurred
    for vkey in volatile_keys:
        if vkey in desired_properties and vkey not in READ_ONLY_HOLDING_PROPERTIES:
            changed[vkey] = desired_properties[vkey]

    return changed


# ---------------------------------------------------------------------------
# Parsed Notion row wrappers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NotionHoldingPage:
    page_id: str
    ticker: str
    asset_type: str | None
    status: str | None
    current_shares: float
    avg_price_usd: float
    cost_usd: float
    current_price_usd: float
    value_usd: float
    value_thb: float
    properties: Mapping[str, Any]
    icon: dict[str, Any] | None = None


@dataclass(frozen=True)
class NotionKpiPage:
    page_id: str
    order: int
    metric: str
    value: str
    detail: str
    properties: Mapping[str, Any]


def parse_holding_page(page: Mapping[str, Any]) -> NotionHoldingPage:
    props = page.get("properties") or {}
    return NotionHoldingPage(
        page_id=str(page["id"]),
        ticker=str(extract_property_value(props.get("Ticker")) or "").strip().upper(),
        asset_type=extract_property_value(props.get("Asset Type")),
        status=extract_property_value(props.get("Status")),
        current_shares=float(extract_property_value(props.get("Current Shares")) or 0.0),
        avg_price_usd=float(extract_property_value(props.get("Avg Price USD")) or 0.0),
        cost_usd=float(extract_property_value(props.get("Cost ($)")) or 0.0),
        current_price_usd=float(extract_property_value(props.get("Current Price USD")) or 0.0),
        value_usd=float(extract_property_value(props.get("Value ($)")) or 0.0),
        value_thb=float(extract_property_value(props.get("Value (฿)")) or 0.0),
        properties=props,
        icon=normalize_notion_icon(page.get("icon")),
    )


def parse_kpi_page(page: Mapping[str, Any]) -> NotionKpiPage | None:
    props = page.get("properties") or {}
    order_raw = extract_property_value(props.get("Order"))
    if order_raw is None:
        return None
    return NotionKpiPage(
        page_id=str(page["id"]),
        order=int(order_raw),
        metric=str(extract_property_value(props.get("Metric")) or ""),
        value=str(extract_property_value(props.get("Value")) or ""),
        detail=str(extract_property_value(props.get("Detail")) or ""),
        properties=props,
    )


# ---------------------------------------------------------------------------
# Payload builders (exact AGENTS.md Section 6 schemas)
# ---------------------------------------------------------------------------


def build_holding_basis_properties(
    holding: HoldingRecord,
    *,
    include_ticker: bool = False,
    default_asset_type: str | None = None,
    asset_name: str | None = None,
) -> dict[str, Any]:
    """Build Dime Investment properties for cost-basis/share updates (never P/L ($))."""
    props: dict[str, Any] = {
        "Status": prop_select(holding.status),
        "Current Shares": prop_number(holding.current_shares, decimals=7),
        "Avg Price USD": prop_number(holding.avg_price_usd, decimals=4),
        "Cost ($)": prop_number(holding.cost_usd, decimals=2),
    }
    if include_ticker:
        props["Ticker"] = prop_title(holding.ticker)
        asset_type = holding.asset_type or default_asset_type
        if asset_type:
            props["Asset Type"] = prop_select(asset_type)
        if asset_name:
            props["Asset Name"] = prop_rich_text(asset_name)
    return props


def build_mutual_fund_properties(
    *,
    current_shares: float,
    value_thb: float,
    value_usd: float,
    pl_pct: float,
    last_synced_iso: str,
    status: str = "Active",
) -> dict[str, Any]:
    """Build Dime Investment properties for Monthly Statement Mutual Fund updates."""
    return {
        "Current Shares": prop_number(current_shares, decimals=7),
        "Value (฿)": prop_number(value_thb, decimals=2),
        "Value ($)": prop_number(value_usd, decimals=2),
        "P/L %": prop_number(pl_pct, decimals=6),
        "Status": prop_select(status),
        "Last Synced": prop_date(last_synced_iso),
    }


def build_holding_price_properties(
    *,
    current_price_usd: float,
    value_usd: float,
    value_thb: float,
    pl_pct: float,
    daily_pct: float,
    last_synced_iso: str,
) -> dict[str, Any]:
    """Build Dime Investment properties for live price updates (never P/L ($))."""
    return {
        "Current Price USD": prop_number(current_price_usd, decimals=4),
        "Value ($)": prop_number(value_usd, decimals=2),
        "Value (฿)": prop_number(value_thb, decimals=2),
        "P/L %": prop_number(pl_pct, decimals=6),
        "Daily %": prop_number(daily_pct, decimals=6),
        "Last Synced": prop_date(last_synced_iso),
    }


def build_cash_holding_properties(
    *,
    cash_usd: float,
    value_thb: float,
    last_synced_iso: str,
    notes: str | None = None,
    ticker: str = DEFAULT_USD_CASH_TICKER,
    include_ticker: bool = False,
) -> dict[str, Any]:
    """Build Dime Investment properties for USD-CASH Monthly Statement upsert."""
    props: dict[str, Any] = {
        "Asset Type": prop_select("Cash"),
        "Status": prop_select("Active"),
        "Current Shares": prop_number(cash_usd, decimals=7),
        "Cost ($)": prop_number(cash_usd, decimals=2),
        "Current Price USD": prop_number(1.0, decimals=4),
        "Value ($)": prop_number(cash_usd, decimals=2),
        "Value (฿)": prop_number(value_thb, decimals=2),
        "P/L %": prop_number(0.0, decimals=6),
        "Last Synced": prop_date(last_synced_iso),
    }
    if notes is not None:
        props["Notes"] = prop_rich_text(notes)
    if include_ticker:
        props["Ticker"] = prop_title(ticker)
    return props


def build_cash_price_properties(
    *,
    cash_usd: float,
    value_thb: float,
    last_synced_iso: str,
) -> dict[str, Any]:
    """Build live FX update properties for active Cash rows (Value ($) = Current Shares, P/L % = 0)."""
    return {
        "Current Price USD": prop_number(1.0, decimals=4),
        "Value ($)": prop_number(cash_usd, decimals=2),
        "Value (฿)": prop_number(value_thb, decimals=2),
        "P/L %": prop_number(0.0, decimals=6),
        "Last Synced": prop_date(last_synced_iso),
    }


def build_trade_log_properties(
    trade: TradeRecord,
    *,
    investment_page_id: str,
) -> dict[str, Any]:
    """Build Dime Trade Logs properties matching AGENTS.md Section 6."""
    return {
        "Name": prop_title(f"{trade.trade_type} {trade.ticker} · {trade.trade_date}"),
        "Order ID": prop_rich_text(trade.order_id),
        "Date": prop_date(trade.trade_date),
        "Type": prop_select(trade.trade_type),
        "Investment": prop_relation([investment_page_id]),
        "Shares": prop_number(trade.shares, decimals=7),
        "Price USD": prop_number(trade.price_usd, decimals=4),
        "Total USD": prop_number(trade.total_usd, decimals=2),
        "Total THB": prop_number(trade.total_thb, decimals=2),
        "FX Rate": prop_number(trade.fx_rate_at_buy, decimals=4),
        "Fee & VAT (THB)": prop_number(trade.fee_thb, decimals=2),
        "Withholding Tax USD": prop_number(trade.withholding_tax_usd, decimals=2),
    }


def build_history_snapshot_properties(
    *,
    snapshot_date: str,
    value_usd: float,
    value_thb: float,
    cost_usd: float,
    pl_usd: float,
    pl_pct: float,
    usd_thb: float,
    portfolio_return_pct: float | None = None,
    voo_price: float | None = None,
    voo_return_pct: float | None = None,
    alpha_vs_voo_pct: float | None = None,
    benchmark_ticker: str = DEFAULT_BENCHMARK_TICKER,
) -> dict[str, Any]:
    """Build Dime Portfolio History properties matching AGENTS.md Section 6."""
    props: dict[str, Any] = {
        "Snapshot": prop_title(snapshot_date),
        "Date": prop_date(snapshot_date),
        "Value USD": prop_number(value_usd, decimals=2),
        "Value THB": prop_number(value_thb, decimals=2),
        "Cost USD": prop_number(cost_usd, decimals=2),
        "P/L USD": prop_number(pl_usd, decimals=2),
        "P/L %": prop_number(pl_pct, decimals=6),
        "USD/THB": prop_number(usd_thb, decimals=4),
    }
    if portfolio_return_pct is not None:
        portfolio_return_key = (
            "Portfolio Return %" if benchmark_ticker == DEFAULT_BENCHMARK_TICKER
            else f"Portfolio Return vs {benchmark_ticker} %"
        )
        props[portfolio_return_key] = prop_number(portfolio_return_pct, decimals=6)
    if voo_price is not None:
        props[f"{benchmark_ticker} Price"] = prop_number(voo_price, decimals=2)
    if voo_return_pct is not None:
        props[f"{benchmark_ticker} Return %"] = prop_number(voo_return_pct, decimals=6)
    if alpha_vs_voo_pct is not None:
        props[f"Alpha vs {benchmark_ticker} %"] = prop_number(alpha_vs_voo_pct, decimals=6)
    return props


def build_catalyst_properties(
    *,
    event: str,
    event_date: str,
    event_type: str,
    details: str,
    event_key: str,
    holding_page_id: str | None = None,
) -> dict[str, Any]:
    """Build Dime Catalysts properties matching AGENTS.md Section 6."""
    props: dict[str, Any] = {
        "Event": prop_title(event),
        "Date": prop_date(event_date),
        "Type": prop_select(event_type),
        "Details": prop_rich_text(details),
        "Event Key": prop_rich_text(event_key),
    }
    if holding_page_id:
        props["Ticker"] = prop_relation([holding_page_id])
    return props


def build_kpi_card_properties(
    existing_props: Mapping[str, Any],
    *,
    metric: str,
    value: str,
    detail: str,
) -> dict[str, Any]:
    """Build Dime KPI Cards properties respecting existing Notion title/rich_text schema."""

    def _text_prop(prop_name: str, text: str, *, default_is_title: bool = False) -> dict[str, Any]:
        existing = existing_props.get(prop_name)
        if isinstance(existing, Mapping) and existing.get("type") == "title":
            return prop_title(text)
        if isinstance(existing, Mapping) and existing.get("type") == "rich_text":
            return prop_rich_text(text)
        return prop_title(text) if default_is_title else prop_rich_text(text)

    return {
        "Metric": _text_prop("Metric", metric, default_is_title=True),
        "Value": _text_prop("Value", value, default_is_title=False),
        "Detail": _text_prop("Detail", detail, default_is_title=False),
    }


# ---------------------------------------------------------------------------
# Rate-limited Notion REST client
# ---------------------------------------------------------------------------


class NotionSyncClient:
    """Rate-limited httpx client for Notion REST API (0.35s write throttle + 429 backoff)."""

    def __init__(
        self,
        token: str,
        *,
        client: httpx.Client | None = None,
        write_throttle_seconds: float = WRITE_THROTTLE_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_backoff_seconds: float = DEFAULT_BASE_BACKOFF_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        timeout: float = 30.0,
    ) -> None:
        if not token.strip():
            raise ValueError("Missing NOTION_TOKEN in environment / .env.")
        self._token = token.strip()
        self._owns_client = client is None
        self._client = client or httpx.Client(base_url=NOTION_API_BASE, timeout=timeout)
        self._write_throttle_seconds = write_throttle_seconds
        self._max_retries = max_retries
        self._base_backoff_seconds = base_backoff_seconds
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._last_write_ts: float | None = None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> NotionSyncClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        }

    def _throttle_write(self) -> None:
        now = self._monotonic()
        if self._last_write_ts is not None:
            elapsed = now - self._last_write_ts
            remaining = self._write_throttle_seconds - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_write_ts = self._monotonic()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        is_write: bool = False,
    ) -> dict[str, Any]:
        for attempt in range(self._max_retries + 1):
            if is_write:
                self._throttle_write()

            response = self._client.request(
                method,
                path,
                headers=self._headers(),
                json=json_body,
            )

            if response.status_code == 429:
                if attempt >= self._max_retries:
                    raise NotionAPIError(
                        f"Notion API rate limited (429) on {method} {path} after {self._max_retries} retries."
                    )
                retry_after_raw = response.headers.get("Retry-After")
                retry_after = 0.0
                if retry_after_raw:
                    try:
                        retry_after = float(retry_after_raw)
                    except ValueError:
                        retry_after = 0.0
                backoff = max(retry_after, self._base_backoff_seconds * (2**attempt))
                logger.warning(
                    "Notion HTTP 429 on %s %s; backing off %.2fs (attempt %d/%d).",
                    method,
                    path,
                    backoff,
                    attempt + 1,
                    self._max_retries,
                )
                self._sleep(backoff)
                continue

            if response.status_code in {502, 503, 504} and attempt < self._max_retries:
                backoff = self._base_backoff_seconds * (2**attempt)
                logger.warning(
                    "Transient Notion HTTP %d on %s %s; retrying in %.2fs.",
                    response.status_code,
                    method,
                    path,
                    backoff,
                )
                self._sleep(backoff)
                continue

            if response.status_code >= 400:
                raise NotionAPIError(
                    f"Notion API error {response.status_code} on {method} {path}: {response.text}"
                )

            return response.json()

        raise NotionAPIError(f"Notion API request failed on {method} {path}.")

    # ------------------------------------------------------------------
    # Generic database/page operations
    # ------------------------------------------------------------------

    def query_database(
        self,
        database_id: str,
        *,
        filter_payload: Mapping[str, Any] | None = None,
        sorts: list[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_cursor: str | None = None

        while True:
            body: dict[str, Any] = {"page_size": 100}
            if filter_payload is not None:
                body["filter"] = dict(filter_payload)
            if sorts is not None:
                body["sorts"] = [dict(s) for s in sorts]
            if next_cursor is not None:
                body["start_cursor"] = next_cursor

            payload = self._request(
                "POST",
                f"/databases/{database_id}/query",
                json_body=body,
                is_write=False,
            )
            results.extend(payload.get("results") or [])
            if not payload.get("has_more"):
                break
            next_cursor = payload.get("next_cursor")
            if not next_cursor:
                break

        return results

    def create_page(
        self,
        database_id: str,
        properties: Mapping[str, Any],
        *,
        icon: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_props = {
            k: v for k, v in properties.items() if k not in READ_ONLY_HOLDING_PROPERTIES
        }
        body: dict[str, Any] = {
            "parent": {"database_id": database_id},
            "properties": clean_props,
        }
        if icon is not None:
            body["icon"] = dict(icon)
        return self._request(
            "POST",
            "/pages",
            json_body=body,
            is_write=True,
        )

    def update_page(
        self,
        page_id: str,
        properties: Mapping[str, Any] | None = None,
        *,
        icon: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if properties:
            clean_props = {
                k: v for k, v in properties.items() if k not in READ_ONLY_HOLDING_PROPERTIES
            }
            if clean_props:
                body["properties"] = clean_props
        if icon is not None:
            body["icon"] = dict(icon)
        return self._request(
            "PATCH",
            f"/pages/{page_id}",
            json_body=body,
            is_write=True,
        )

    # ------------------------------------------------------------------
    # Domain helpers for the 4 Dime! Notion databases
    # ------------------------------------------------------------------

    def fetch_holdings(self, holdings_db_id: str) -> list[NotionHoldingPage]:
        pages = self.query_database(holdings_db_id)
        return [parse_holding_page(p) for p in pages]

    def fetch_trade_keys(self, trades_db_id: str) -> dict[tuple[str, str], str]:
        """Return existing Trade Logs mapped by (order_id, investment_page_id) -> trade_page_id."""
        pages = self.query_database(trades_db_id)
        existing: dict[tuple[str, str], str] = {}
        for page in pages:
            props = page.get("properties") or {}
            order_id = str(extract_property_value(props.get("Order ID")) or "").strip()
            rel_ids = extract_property_value(props.get("Investment")) or []
            page_id = str(page["id"])
            if order_id and rel_ids:
                existing[(order_id, str(rel_ids[0]))] = page_id
            elif order_id:
                existing[(order_id, "")] = page_id
        return existing

    def fetch_kpi_cards(self, kpi_db_id: str) -> dict[int, NotionKpiPage]:
        pages = self.query_database(kpi_db_id)
        cards: dict[int, NotionKpiPage] = {}
        for page in pages:
            parsed = parse_kpi_page(page)
            if parsed is not None:
                cards[parsed.order] = parsed
        return cards

    def get_me(self) -> dict[str, Any]:
        """Verify Notion token validity via a lightweight read-only ``GET /users/me``."""
        return self._request("GET", "/users/me", is_write=False)

    def rename_holding_ticker(self, page_id: str, new_ticker: str) -> dict[str, Any]:
        """Update the ``Ticker`` title property of an existing Dime Investment page."""
        return self.update_page(page_id, {"Ticker": prop_title(new_ticker.strip().upper())})

    def find_history_snapshot_page(
        self,
        history_db_id: str,
        snapshot_date: str,
    ) -> dict[str, Any] | None:
        pages = self.query_database(
            history_db_id,
            filter_payload={
                "property": "Snapshot",
                "title": {"equals": snapshot_date},
            },
        )
        return pages[0] if pages else None

    def find_earliest_history_baseline(
        self,
        history_db_id: str,
        *,
        benchmark_ticker: str = DEFAULT_BENCHMARK_TICKER,
    ) -> tuple[float | None, float | None]:
        """Return the earliest snapshot's benchmark price and portfolio P/L percentage."""
        pages = self.query_database(
            history_db_id,
            sorts=[{"property": "Date", "direction": "ascending"}],
        )
        for page in pages:
            props = page.get("properties") or {}
            raw_price = extract_property_value(props.get(f"{benchmark_ticker} Price"))
            if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool) and raw_price > 0:
                raw_pl_pct = extract_property_value(props.get("P/L %"))
                pl_pct_val: float | None = None
                if (
                    isinstance(raw_pl_pct, (int, float))
                    and not isinstance(raw_pl_pct, bool)
                    and raw_pl_pct > -1.0
                ):
                    pl_pct_val = float(raw_pl_pct)
                return float(raw_price), pl_pct_val
        return None, None

    def find_earliest_history_voo_price(
        self,
        history_db_id: str,
    ) -> float | None:
        """Return ``VOO Price`` from the earliest Portfolio History snapshot that has one."""
        voo_price, _ = self.find_earliest_history_baseline(history_db_id)
        return voo_price

    def fetch_catalyst_pages(self, catalysts_db_id: str) -> dict[str, dict[str, Any]]:
        """Return existing Dime Catalysts pages mapped by ``Event Key`` -> raw Notion page."""
        pages = self.query_database(catalysts_db_id)
        by_key: dict[str, dict[str, Any]] = {}
        for page in pages:
            props = page.get("properties") or {}
            event_key = str(extract_property_value(props.get("Event Key")) or "").strip()
            if event_key:
                by_key[event_key] = page
        return by_key
