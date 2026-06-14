"""Maker/taker fee accounting tests."""

import math
from types import SimpleNamespace

import pandas as pd

from backtest.common.interface_order import Side
from backtest.simulated_gateway import SimulatedGateway
from backtest.simulator_order_manager import SimulatorOrderManager
from backtest.trading_engine_backtest import TradingEngine
from backtester.config import BacktestConfig
from backtester.runner import run_single_backtest
from risk.position_manager import PositionManager
from strategies.strategy import create_strategy


def _engine(tmp_path, maker_bps=0.0, taker_bps=0.0):
    data = pd.DataFrame({"timestamp": [0], "BTCUSDT": [100.0]})
    gateway = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0)
    order_manager = SimulatorOrderManager(gateway=gateway, max_order_notional=1e9)
    strategy = create_strategy("inventory_market_maker", trade_quantity=0.01, max_position=0.05)
    return TradingEngine(
        gateway=gateway, strategy=strategy, order_manager=order_manager,
        initial_capital=100_000.0,
        dashboard_file=tmp_path / "d.json",
        kill_switch_file=tmp_path / "k.json",
        exit_program_file=tmp_path / "e.json",
        maker_fee_bps=maker_bps, taker_fee_bps=taker_bps,
    )


def test_fee_is_deducted_from_realized_pnl():
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, 100.0, 1.0, fee=0.02)        # open, pay $0.02
    assert pm.get_total_fees() == 0.02
    assert pm.total_realized_pnl == -0.02

    pm.on_fill("BTCUSDT", Side.SELL, 101.0, 1.0, fee=0.0202)     # close +1.00, pay $0.0202
    assert round(pm.total_realized_pnl, 6) == round(1.0 - 0.02 - 0.0202, 6)
    assert round(pm.get_total_fees(), 6) == round(0.02 + 0.0202, 6)


def test_negative_fee_is_a_maker_rebate():
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, 100.0, 1.0, fee=-0.01)       # rebate
    assert pm.total_realized_pnl == 0.01
    assert pm.get_total_fees() == -0.01


def test_zero_fee_is_byte_identical():
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, 100.0, 1.0)                  # no fee arg
    assert pm.get_total_fees() == 0.0
    assert pm.total_realized_pnl == 0.0


def test_nonfinite_fee_does_not_poison_pnl():
    # A glitched (NaN/Inf) fee must be ignored, not subtracted (NaN is truthy).
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, 100.0, 1.0, fee=float("nan"))
    pm.on_fill("BTCUSDT", Side.SELL, 101.0, 1.0, fee=float("inf"))
    assert math.isfinite(pm.total_realized_pnl)
    assert math.isfinite(pm.get_total_fees())
    assert pm.get_total_fees() == 0.0


def test_fill_fee_safe_on_bad_price_when_disabled(tmp_path):
    engine = _engine(tmp_path)                         # fees off
    bad = SimpleNamespace(order_type="MARKET",
                          last_filled_price=float("nan"), last_filled_quantity=1.0)
    assert engine._fill_fee(bad) == 0.0                # short-circuit, never NaN


def test_fill_fee_maker_vs_taker(tmp_path):
    engine = _engine(tmp_path, maker_bps=2.0, taker_bps=5.0)
    maker = SimpleNamespace(order_type="LIMIT", last_filled_price=100.0, last_filled_quantity=1.0)
    taker = SimpleNamespace(order_type="MARKET", last_filled_price=100.0, last_filled_quantity=1.0)
    assert engine._fill_fee(maker) == 100.0 * 2.0 / 10_000.0
    assert engine._fill_fee(taker) == 100.0 * 5.0 / 10_000.0


def _oscillating(n=400):
    return pd.DataFrame({
        "timestamp": pd.date_range("2026-01-01", periods=n, freq="s"),
        "BTCUSDT": [100_000.0 + 60.0 * math.sin(i / 9.0) for i in range(n)],
    })


def test_fees_reduce_pnl_and_are_bounded_by_turnover():
    market = _oscillating()
    base = run_single_backtest("inventory_market_maker", market, BacktestConfig())
    charged = run_single_backtest(
        "inventory_market_maker", market,
        BacktestConfig(maker_fee_bps=2.0, taker_fee_bps=5.0),
    )
    assert base.total_fees == 0.0
    assert charged.total_fees > 0.0
    assert charged.total_pnl < base.total_pnl                   # fees hurt PnL
    # Fees can never exceed the taker rate applied to the whole turnover.
    turnover = charged.engine.position_manager.get_total_traded_volume()
    assert charged.total_fees <= turnover * 5.0 / 10_000.0 + 1e-6
