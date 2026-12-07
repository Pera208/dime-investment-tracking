"""Unit tests for config loader, SQLite ledger, cost basis, and FX P/L math."""

from __future__ import annotations

from pathlib import Path
import pytest

from src.config import load_config
from src.dime_parser import parse_confirmation_text
from src.ledger import Ledger, TradeRecord, compute_position_valuation


def _make_trade(
    *,
    order_id: str,
    ticker: str = "SCHG",
    trade_date: str = "2026-11-17",
    trade_type: str = "BUY",
    shares: float = 10.0,
    price_usd: float = 100.0,
    gross_usd: float = 1000.0,
    fee_usd: float = 2.0,
    total_usd: float = 1002.0,
    gross_thb: float = 34000.0,
    fee_thb: float = 68.0,
    total_thb: float = 34068.0,
    withholding_tax_usd: float = 0.0,
) -> TradeRecord:
    fx_rate = total_thb / total_usd if total_usd > 0 else 0.0
    return TradeRecord(
        order_id=order_id,
        ticker=ticker,
        trade_date=trade_date,
        trade_type=trade_type,
        shares=shares,
        price_usd=price_usd,
        gross_usd=gross_usd,
        fee_usd=fee_usd,
        total_usd=total_usd,
        gross_thb=gross_thb,
        total_thb=total_thb,
        fee_thb=fee_thb,
        fx_rate_at_buy=fx_rate,
        withholding_tax_usd=withholding_tax_usd,
    )


def test_config_loads_defaults_without_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in (
        "NOTION_TOKEN",
        "NOTION_HOLDINGS_DB_ID",
        "NOTION_TRADES_DB_ID",
        "NOTION_HISTORY_DB_ID",
        "NOTION_KPI_DB_ID",
        "GMAIL_ADDRESS",
        "GMAIL_APP_PASSWORD",
        "DIME_PDF_PASSWORD",
        "INCLUDE_FEES_IN_COST",
        "PORTFOLIO_DB_PATH",
        "IGNORED_TICKERS",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = load_config(load_dotenv_file=False)
    assert cfg.db_path == Path("data/portfolio.db")
    assert cfg.include_fees_in_cost is True
    assert cfg.ignored_tickers == frozenset()
    assert cfg.notion_token == ""
    assert cfg.gmail_address == ""
    assert cfg.has_notion_credentials() is False
    assert cfg.has_gmail_credentials() is False

    env_file = tmp_path / ".env"
    env_file.write_text(
        "INCLUDE_FEES_IN_COST=false\n"
        "PORTFOLIO_DB_PATH=data/custom.db\n"
        "IGNORED_TICKERS=KKP US500-UH-E,  test-fund \n",
        encoding="utf-8",
    )
    cfg_from_file = load_config(env_file=env_file, override=True)
    assert cfg_from_file.include_fees_in_cost is False
    assert cfg_from_file.db_path == Path("data/custom.db")
    assert cfg_from_file.ignored_tickers == frozenset({"KKP US500-UH-E", "TEST-FUND"})


def test_buy_partial_sell_and_full_sell_clamps_to_closed() -> None:
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        # First BUY: 10 shares @ $100 gross + $2 fee = $1,002 USD, 34,068 THB (FX = 34.0)
        assert ledger.record_trade(
            _make_trade(
                order_id="001",
                trade_date="2026-01-10",
                trade_type="BUY",
                shares=10.0,
                price_usd=100.0,
                gross_usd=1000.0,
                fee_usd=2.0,
                total_usd=1002.0,
                gross_thb=34000.0,
                fee_thb=68.0,
                total_thb=34068.0,
            ),
            asset_type="Equity ETF",
        )

        # Second BUY: 10 shares @ $120 gross + $2 fee = $1,202 USD, 43,272 THB (FX = 36.0)
        assert ledger.record_trade(
            _make_trade(
                order_id="002",
                trade_date="2026-02-10",
                trade_type="BUY",
                shares=10.0,
                price_usd=120.0,
                gross_usd=1200.0,
                fee_usd=2.0,
                total_usd=1202.0,
                gross_thb=43200.0,
                fee_thb=72.0,
                total_thb=43272.0,
            )
        )

        holding = ledger.get_holding("SCHG")
        assert holding is not None
        assert holding.status == "Active"
        assert holding.asset_type == "Equity ETF"
        assert holding.current_shares == pytest.approx(20.0)
        assert holding.cost_usd == pytest.approx(2204.0)
        assert holding.cost_thb == pytest.approx(77340.0)
        expected_avg_price = 2204.0 / 20.0
        expected_avg_fx = 77340.0 / 2204.0
        assert holding.avg_price_usd == pytest.approx(expected_avg_price)
        assert holding.avg_buy_fx == pytest.approx(expected_avg_fx)

        # Partial SELL: 5 shares — avg_price_usd and avg_buy_fx MUST remain unchanged
        assert ledger.record_trade(
            _make_trade(
                order_id="003",
                trade_date="2026-03-10",
                trade_type="SELL",
                shares=5.0,
                price_usd=130.0,
                gross_usd=650.0,
                fee_usd=1.0,
                total_usd=649.0,
                gross_thb=22750.0,
                fee_thb=35.0,
                total_thb=22715.0,
            )
        )

        after_partial = ledger.get_holding("SCHG")
        assert after_partial is not None
        assert after_partial.status == "Active"
        assert after_partial.current_shares == pytest.approx(15.0)
        assert after_partial.avg_price_usd == pytest.approx(expected_avg_price)
        assert after_partial.avg_buy_fx == pytest.approx(expected_avg_fx)
        assert after_partial.cost_usd == pytest.approx(15.0 * expected_avg_price)
        assert after_partial.cost_thb == pytest.approx(15.0 * expected_avg_price * expected_avg_fx)

        # Full SELL with tiny floating-point dust (< 1e-6) clamps cleanly to 0 and Closed
        assert ledger.record_trade(
            _make_trade(
                order_id="004",
                trade_date="2026-04-10",
                trade_type="SELL",
                shares=14.9999995,  # leaves 5e-7 < 1e-6
                price_usd=135.0,
                gross_usd=2025.0,
                fee_usd=3.0,
                total_usd=2022.0,
                gross_thb=70875.0,
                fee_thb=105.0,
                total_thb=70770.0,
            )
        )

        after_full = ledger.get_holding("SCHG")
        assert after_full is not None  # Row is preserved, never deleted
        assert after_full.status == "Closed"
        assert after_full.current_shares == 0.0
        assert after_full.cost_usd == 0.0
        assert after_full.cost_thb == 0.0
        assert after_full.avg_price_usd == 0.0
        assert after_full.avg_buy_fx == 0.0


def test_duplicate_order_id_idempotency() -> None:
    parsed = parse_confirmation_text(
        "013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05\n"
        "[ARCX] 4,952.24 8.10 0.00 4,960.33\n"
    )[0]

    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        assert ledger.record_trade(parsed) is True
        assert ledger.record_trade(parsed) is False

        assert len(ledger.get_trades("SCHG")) == 1
        holding = ledger.get_holding("SCHG")
        assert holding is not None
        assert holding.current_shares == pytest.approx(4.4193257)
        assert holding.cost_usd == pytest.approx(147.05)
        assert holding.cost_thb == pytest.approx(4960.33)


def test_out_of_order_trade_insertion_is_order_independent() -> None:
    t1 = _make_trade(
        order_id="100",
        ticker="VOO",
        trade_date="2026-01-05",
        trade_type="BUY",
        shares=4.0,
        price_usd=500.0,
        gross_usd=2000.0,
        fee_usd=3.0,
        total_usd=2003.0,
        gross_thb=68000.0,
        fee_thb=102.0,
        total_thb=68102.0,
    )
    t2 = _make_trade(
        order_id="101",
        ticker="VOO",
        trade_date="2026-02-05",
        trade_type="BUY",
        shares=2.0,
        price_usd=550.0,
        gross_usd=1100.0,
        fee_usd=2.0,
        total_usd=1102.0,
        gross_thb=38500.0,
        fee_thb=70.0,
        total_thb=38570.0,
    )
    t3 = _make_trade(
        order_id="102",
        ticker="VOO",
        trade_date="2026-03-05",
        trade_type="SELL",
        shares=3.0,
        price_usd=560.0,
        gross_usd=1680.0,
        fee_usd=2.5,
        total_usd=1677.5,
        gross_thb=58800.0,
        fee_thb=87.5,
        total_thb=58712.5,
    )

    with Ledger(":memory:", include_fees_in_cost=True) as chronological, Ledger(
        ":memory:", include_fees_in_cost=True
    ) as scrambled:
        for trade in (t1, t2, t3):
            chronological.record_trade(trade)

        # Insert completely out of order: SELL first, then second BUY, then first BUY
        for trade in (t3, t2, t1):
            scrambled.record_trade(trade)

        h_chrono = chronological.get_holding("VOO")
        h_scrambled = scrambled.get_holding("VOO")
        assert h_chrono is not None
        assert h_scrambled is not None

        assert h_scrambled.status == h_chrono.status == "Active"
        assert h_scrambled.current_shares == pytest.approx(h_chrono.current_shares)
        assert h_scrambled.cost_usd == pytest.approx(h_chrono.cost_usd)
        assert h_scrambled.cost_thb == pytest.approx(h_chrono.cost_thb)
        assert h_scrambled.avg_price_usd == pytest.approx(h_chrono.avg_price_usd)
        assert h_scrambled.avg_buy_fx == pytest.approx(h_chrono.avg_buy_fx)


def test_include_fees_in_cost_true_vs_false() -> None:
    parsed = parse_confirmation_text(
        "013156 17/11/2026 BUY SCHG 4.4193257 33.22 USD 146.81 0.24 0.00 147.05\n"
        "[ARCX] 4,952.24 8.10 0.00 4,960.33\n"
    )[0]

    with Ledger(":memory:", include_fees_in_cost=True) as with_fees, Ledger(
        ":memory:", include_fees_in_cost=False
    ) as without_fees:
        with_fees.record_trade(parsed)
        without_fees.record_trade(parsed)

        h_with = with_fees.get_holding("SCHG")
        h_without = without_fees.get_holding("SCHG")
        assert h_with is not None
        assert h_without is not None

        # True -> total_usd ($147.05) and total_thb (4,960.33)
        assert h_with.cost_usd == pytest.approx(147.05)
        assert h_with.cost_thb == pytest.approx(4960.33)
        assert h_with.avg_price_usd == pytest.approx(147.05 / 4.4193257)
        assert h_with.avg_buy_fx == pytest.approx(4960.33 / 147.05)

        # False -> gross_usd ($146.81) and gross_thb (4,952.24)
        assert h_without.cost_usd == pytest.approx(146.81)
        assert h_without.cost_thb == pytest.approx(4952.24)
        assert h_without.avg_price_usd == pytest.approx(146.81 / 4.4193257)
        assert h_without.avg_buy_fx == pytest.approx(4952.24 / 146.81)


def test_stock_pl_and_fx_pl_reconcile_to_total_pl_thb() -> None:
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        ledger.record_trade(
            _make_trade(
                order_id="201",
                ticker="SCHG",
                trade_date="2026-01-15",
                trade_type="BUY",
                shares=4.4193257,
                price_usd=33.22,
                gross_usd=146.81,
                fee_usd=0.24,
                total_usd=147.05,
                gross_thb=4952.24,
                fee_thb=8.10,
                total_thb=4960.33,
            )
        )
        ledger.record_trade(
            _make_trade(
                order_id="202",
                ticker="SCHG",
                trade_date="2026-02-15",
                trade_type="BUY",
                shares=5.5806743,
                price_usd=35.00,
                gross_usd=195.32,
                fee_usd=0.31,
                total_usd=195.63,
                gross_thb=6836.20,
                fee_thb=10.85,
                total_thb=6847.05,
            )
        )

        holding = ledger.get_holding("SCHG")
        assert holding is not None

        # Test both FX strengthening (USD/THB down) and stock gain
        val_up = compute_position_valuation(holding, live_price_usd=38.50, live_usd_thb=32.80)
        assert val_up.value_usd == pytest.approx(holding.current_shares * 38.50)
        assert val_up.value_thb == pytest.approx(val_up.value_usd * 32.80)
        assert val_up.stock_pl_thb > 0
        assert val_up.fx_pl_thb < 0
        assert val_up.stock_pl_thb + val_up.fx_pl_thb == pytest.approx(val_up.total_pl_thb)
        assert val_up.total_pl_thb == pytest.approx(val_up.value_thb - holding.cost_thb)

        # Test stock loss + FX weakening (USD/THB up)
        val_down = compute_position_valuation(holding, live_price_usd=30.00, live_usd_thb=36.50)
        assert val_down.stock_pl_thb < 0
        assert val_down.fx_pl_thb > 0
        assert val_down.stock_pl_thb + val_down.fx_pl_thb == pytest.approx(val_down.total_pl_thb)
        assert val_down.total_pl_thb == pytest.approx(val_down.value_thb - holding.cost_thb)


def test_processed_emails_idempotency() -> None:
    with Ledger(":memory:") as ledger:
        assert ledger.is_email_processed("<msg-1@dime.co.th>") is False
        assert ledger.mark_email_processed("<msg-1@dime.co.th>", subject="Confirmation Note") is True
        assert ledger.is_email_processed("<msg-1@dime.co.th>") is True
        assert ledger.mark_email_processed("<msg-1@dime.co.th>", subject="Confirmation Note") is False


def test_rew_trade_adds_shares_at_zero_cost_and_updates_avg_price() -> None:
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        # Standalone REW on a new ticker -> Active with $0 cost
        assert ledger.record_trade(
            _make_trade(
                order_id="R001",
                ticker="AAPL",
                trade_date="2026-01-02",
                trade_type="REW",
                shares=0.25,
                price_usd=200.0,
                gross_usd=50.0,
                fee_usd=0.0,
                total_usd=50.0,
                gross_thb=1700.0,
                fee_thb=0.0,
                total_thb=1700.0,
            )
        )
        h_aapl = ledger.get_holding("AAPL")
        assert h_aapl is not None
        assert h_aapl.status == "Active"
        assert h_aapl.current_shares == pytest.approx(0.25)
        assert h_aapl.cost_usd == 0.0
        assert h_aapl.cost_thb == 0.0
        assert h_aapl.avg_price_usd == 0.0
        assert h_aapl.avg_buy_fx == 0.0

        # Existing BUY + REW -> adds shares at $0 cost, dilutes avg_price_usd, keeps cost & avg_buy_fx
        ledger.record_trade(
            _make_trade(
                order_id="B001",
                ticker="SCHG",
                trade_date="2026-01-10",
                trade_type="BUY",
                shares=10.0,
                price_usd=100.0,
                gross_usd=1000.0,
                fee_usd=0.0,
                total_usd=1000.0,
                gross_thb=34000.0,
                fee_thb=0.0,
                total_thb=34000.0,
            )
        )
        ledger.record_trade(
            _make_trade(
                order_id="R002",
                ticker="SCHG",
                trade_date="2026-01-15",
                trade_type="REW",
                shares=2.5,
                price_usd=105.0,
                gross_usd=262.5,
                fee_usd=0.0,
                total_usd=262.5,
                gross_thb=8925.0,
                fee_thb=0.0,
                total_thb=8925.0,
            )
        )
        h_schg = ledger.get_holding("SCHG")
        assert h_schg is not None
        assert h_schg.status == "Active"
        assert h_schg.current_shares == pytest.approx(12.5)
        assert h_schg.cost_usd == pytest.approx(1000.0)
        assert h_schg.cost_thb == pytest.approx(34000.0)
        assert h_schg.avg_price_usd == pytest.approx(1000.0 / 12.5)
        assert h_schg.avg_buy_fx == pytest.approx(34.0)


def test_oversell_clamps_to_closed_and_emits_warning(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        ledger.record_trade(
            _make_trade(
                order_id="S001",
                ticker="NVDA",
                trade_date="2026-01-10",
                trade_type="BUY",
                shares=2.0,
                price_usd=100.0,
                gross_usd=200.0,
                fee_usd=0.0,
                total_usd=200.0,
                gross_thb=6800.0,
                fee_thb=0.0,
                total_thb=6800.0,
            )
        )
        with caplog.at_level(logging.WARNING, logger="src.ledger"):
            ledger.record_trade(
                _make_trade(
                    order_id="S002",
                    ticker="NVDA",
                    trade_date="2026-01-12",
                    trade_type="SELL",
                    shares=2.5,  # oversells by 0.5 > FULL_EXIT_EPSILON
                    price_usd=110.0,
                    gross_usd=275.0,
                    fee_usd=0.0,
                    total_usd=275.0,
                    gross_thb=9350.0,
                    fee_thb=0.0,
                    total_thb=9350.0,
                )
            )

        holding = ledger.get_holding("NVDA")
        assert holding is not None
        assert holding.status == "Closed"
        assert holding.current_shares == 0.0
        assert holding.cost_usd == 0.0
        assert holding.cost_thb == 0.0
        assert holding.avg_price_usd == 0.0
        assert holding.avg_buy_fx == 0.0
        assert any("Oversell detected for NVDA" in rec.message for rec in caplog.records)


def test_sndk_8_to_1_stock_split_math_and_chronological_replay() -> None:
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        # Pre-split BUY: 0.0406154 shares of SNDK for $10.00 USD / ฿340.00 THB
        ledger.record_trade(
            _make_trade(
                order_id="SNDK-001",
                ticker="SNDK",
                trade_date="2026-10-15",
                trade_type="BUY",
                shares=0.0406154,
                price_usd=245.72,
                gross_usd=9.98,
                fee_usd=0.02,
                total_usd=10.00,
                gross_thb=339.32,
                fee_thb=0.68,
                total_thb=340.00,
            ),
            asset_type="Individual Stock",
        )

        before = ledger.get_holding("SNDK")
        assert before is not None
        assert before.current_shares == pytest.approx(0.0406154)
        assert before.cost_usd == pytest.approx(10.00)
        assert before.cost_thb == pytest.approx(340.00)
        pre_avg_price = 10.00 / 0.0406154
        assert before.avg_price_usd == pytest.approx(pre_avg_price)
        assert before.avg_buy_fx == pytest.approx(34.0)

        # Apply 8:1 forward split on 2026-11-20
        assert ledger.record_split("SNDK", "2026-11-20", 8.0) is True
        # Idempotent: recording the exact same split again returns False
        assert ledger.record_split("SNDK", "2026-11-20", 8.0) is False

        after = ledger.get_holding("SNDK")
        assert after is not None
        assert after.status == "Active"
        assert after.current_shares == pytest.approx(0.3249232)  # 0.0406154 * 8
        assert after.cost_usd == pytest.approx(10.00)            # cost_usd unchanged
        assert after.cost_thb == pytest.approx(340.00)           # cost_thb unchanged
        assert after.avg_price_usd == pytest.approx(pre_avg_price / 8.0)
        assert after.avg_buy_fx == pytest.approx(34.0)
        assert ledger.get_earliest_trade_date("SNDK") == "2026-10-15"
        assert len(ledger.get_splits("SNDK")) == 1

        # Post-split BUY on 2026-11-25 is NOT multiplied by the earlier 2026-11-20 split
        ledger.record_trade(
            _make_trade(
                order_id="SNDK-002",
                ticker="SNDK",
                trade_date="2026-11-25",
                trade_type="BUY",
                shares=0.6750768,
                price_usd=30.00,
                gross_usd=20.25,
                fee_usd=0.05,
                total_usd=20.30,
                gross_thb=688.50,
                fee_thb=1.70,
                total_thb=690.20,
            )
        )
        after_second_buy = ledger.get_holding("SNDK")
        assert after_second_buy is not None
        assert after_second_buy.current_shares == pytest.approx(1.0)
        assert after_second_buy.cost_usd == pytest.approx(30.30)
        assert after_second_buy.cost_thb == pytest.approx(1030.20)
        assert after_second_buy.avg_price_usd == pytest.approx(30.30)


def test_numeric_order_id_sorting_and_buy_before_sell_on_same_date() -> None:
    """Order ID '9' must sort before '10', and BUY/REW before SELL on identical date & order_id."""
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        # Insert SELL with order_id "10" BEFORE BUY with order_id "9" on same day.
        # Lexicographical sort ("10" < "9") would falsely oversell!
        ledger.record_trade(
            _make_trade(
                order_id="10",
                ticker="AAPL",
                trade_date="2026-11-17",
                trade_type="SELL",
                shares=4.0,
                price_usd=220.0,
                gross_usd=880.0,
                fee_usd=0.0,
                total_usd=880.0,
                gross_thb=29920.0,
                fee_thb=0.0,
                total_thb=29920.0,
            )
        )
        ledger.record_trade(
            _make_trade(
                order_id="9",
                ticker="AAPL",
                trade_date="2026-11-17",
                trade_type="BUY",
                shares=10.0,
                price_usd=200.0,
                gross_usd=2000.0,
                fee_usd=0.0,
                total_usd=2000.0,
                gross_thb=68000.0,
                fee_thb=0.0,
                total_thb=68000.0,
            )
        )

        h = ledger.get_holding("AAPL")
        assert h is not None
        assert h.status == "Active"
        assert h.current_shares == pytest.approx(6.0)
        assert h.cost_usd == pytest.approx(1200.0)
        assert h.avg_price_usd == pytest.approx(200.0)
        # Realized P/L from selling 4 shares at $220 vs $200 basis = +$80
        assert h.realized_pl_usd == pytest.approx(80.0)


def test_realized_pl_usd_accumulates_across_partial_full_exit_and_rebuy() -> None:
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        # 1. BUY 10 @ $100 ($1,000 total)
        ledger.record_trade(
            _make_trade(
                order_id="1",
                ticker="MSFT",
                trade_date="2026-01-10",
                trade_type="BUY",
                shares=10.0,
                price_usd=100.0,
                gross_usd=1000.0,
                fee_usd=0.0,
                total_usd=1000.0,
                gross_thb=34000.0,
                fee_thb=0.0,
                total_thb=34000.0,
            )
        )
        # 2. Partial SELL 4 @ $125 ($500 proceeds vs $400 basis -> +$100 realized)
        ledger.record_trade(
            _make_trade(
                order_id="2",
                ticker="MSFT",
                trade_date="2026-02-10",
                trade_type="SELL",
                shares=4.0,
                price_usd=125.0,
                gross_usd=500.0,
                fee_usd=0.0,
                total_usd=500.0,
                gross_thb=17000.0,
                fee_thb=0.0,
                total_thb=17000.0,
            )
        )
        h1 = ledger.get_holding("MSFT")
        assert h1 is not None
        assert h1.realized_pl_usd == pytest.approx(100.0)

        # 3. Full exit SELL 6 @ $90 ($540 proceeds vs $600 basis -> -$60 realized; cumulative +$40)
        ledger.record_trade(
            _make_trade(
                order_id="3",
                ticker="MSFT",
                trade_date="2026-03-10",
                trade_type="SELL",
                shares=6.0,
                price_usd=90.0,
                gross_usd=540.0,
                fee_usd=0.0,
                total_usd=540.0,
                gross_thb=18360.0,
                fee_thb=0.0,
                total_thb=18360.0,
            )
        )
        h_closed = ledger.get_holding("MSFT")
        assert h_closed is not None
        assert h_closed.status == "Closed"
        assert h_closed.current_shares == 0.0
        assert h_closed.cost_usd == 0.0
        # Realized P/L is preserved even when position is Closed!
        assert h_closed.realized_pl_usd == pytest.approx(40.0)

        # 4. Re-buy previously Closed ticker: BUY 5 @ $110 ($550)
        ledger.record_trade(
            _make_trade(
                order_id="4",
                ticker="MSFT",
                trade_date="2026-04-10",
                trade_type="BUY",
                shares=5.0,
                price_usd=110.0,
                gross_usd=550.0,
                fee_usd=0.0,
                total_usd=550.0,
                gross_thb=18700.0,
                fee_thb=0.0,
                total_thb=18700.0,
            )
        )
        h_reopen = ledger.get_holding("MSFT")
        assert h_reopen is not None
        assert h_reopen.status == "Active"
        assert h_reopen.current_shares == pytest.approx(5.0)
        assert h_reopen.avg_price_usd == pytest.approx(110.0)
        assert h_reopen.cost_usd == pytest.approx(550.0)
        assert h_reopen.realized_pl_usd == pytest.approx(40.0)


def test_monthly_snapshots_app_state_integrity_and_atomic_rename_ticker() -> None:
    with Ledger(":memory:", include_fees_in_cost=True) as ledger:
        assert ledger.integrity_check() == "ok"

        # app_state & FX cache
        assert ledger.get_cached_usd_thb() is None
        ledger.set_cached_usd_thb(33.825)
        assert ledger.get_cached_usd_thb() == pytest.approx(33.825)
        ledger.set_state("last_price_sync_at", "2026-11-28T16:45:00+07:00")
        assert ledger.get_state("last_price_sync_at") == "2026-11-28T16:45:00+07:00"

        # monthly_snapshots upsert + latest query
        ledger.upsert_monthly_snapshot(
            "2026-10",
            cash_usd=120.50,
            cumulative_dividends_usd=95.20,
            usd_thb=33.50,
            recorded_at="2026-10-31T08:00:00+07:00",
        )
        ledger.upsert_monthly_snapshot(
            "2026-11",
            cash_usd=306.14,
            cumulative_dividends_usd=140.48,
            usd_thb=33.70,
            recorded_at="2026-11-30T08:00:00+07:00",
        )
        latest = ledger.get_latest_monthly_snapshot()
        assert latest is not None
        assert latest.statement_month == "2026-11"
        assert latest.cash_usd == pytest.approx(306.14)
        assert latest.cumulative_dividends_usd == pytest.approx(140.48)
        assert len(ledger.get_monthly_snapshots()) == 2

        # Atomic rename_ticker across trades, stock_splits, and holdings
        ledger.record_trade(
            _make_trade(
                order_id="100",
                ticker="FB",
                trade_date="2026-01-10",
                trade_type="BUY",
                shares=2.0,
                price_usd=300.0,
                gross_usd=600.0,
                fee_usd=0.0,
                total_usd=600.0,
                gross_thb=20400.0,
                fee_thb=0.0,
                total_thb=20400.0,
            ),
            asset_type="Individual Stock",
        )
        ledger.set_holding_notion_page_id("FB", "pg-fb-123")
        ledger.record_split("FB", "2026-02-01", 2.0)

        counts = ledger.rename_ticker("FB", "META")
        assert counts == {"trades_moved": 1, "splits_moved": 1, "holdings_moved": 1}
        assert ledger.get_holding("FB") is None
        assert ledger.get_trades("FB") == []
        assert ledger.get_splits("FB") == []

        meta = ledger.get_holding("META")
        assert meta is not None
        assert meta.current_shares == pytest.approx(4.0)
        assert meta.cost_usd == pytest.approx(600.0)
        assert meta.notion_page_id == "pg-fb-123"
        assert len(ledger.get_trades("META")) == 1
        assert len(ledger.get_splits("META")) == 1





def test_benchmark_configuration_preserves_existing_voo_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.notion_sync import build_history_snapshot_properties

    monkeypatch.setenv("BENCHMARK_TICKER", " spy ")
    monkeypatch.setenv("YAHOO_GOLD_TICKER", " XAUUSD=X ")
    monkeypatch.setenv("CATALYST_DAYS_AHEAD", "45")
    config = load_config(load_dotenv_file=False)
    assert config.benchmark_ticker == "SPY"
    assert config.yahoo_gold_ticker == "XAUUSD=X"
    assert config.catalyst_days_ahead == 45

    with Ledger(":memory:") as ledger:
        ledger.set_voo_base_price(600)
        ledger.set_portfolio_base_pl_pct(0.1)
        assert ledger.get_voo_base_price(config.benchmark_ticker) is None
        assert ledger.get_portfolio_base_pl_pct(config.benchmark_ticker) is None
        ledger.set_voo_base_price(650, config.benchmark_ticker)
        ledger.set_portfolio_base_pl_pct(0.2, config.benchmark_ticker)
        assert ledger.get_voo_base_price() == 600
        assert ledger.get_portfolio_base_pl_pct() == 0.1
        assert ledger.get_voo_base_price(config.benchmark_ticker) == 650
        assert ledger.get_portfolio_base_pl_pct(config.benchmark_ticker) == 0.2

    properties = build_history_snapshot_properties(
        snapshot_date="2027-01-04", value_usd=100, value_thb=3300, cost_usd=90,
        pl_usd=10, pl_pct=0.11, usd_thb=33, portfolio_return_pct=0.03,
        voo_price=650, voo_return_pct=0.02, alpha_vs_voo_pct=0.01,
        benchmark_ticker=config.benchmark_ticker,
    )
    assert properties["SPY Price"]["number"] == 650
    assert properties["SPY Return %"]["number"] == 0.02
    assert properties["Portfolio Return vs SPY %"]["number"] == 0.03
    assert properties["Alpha vs SPY %"]["number"] == 0.01
    assert "VOO Price" not in properties
