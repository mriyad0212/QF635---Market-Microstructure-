"""
Feed-staleness watchdog tests (hostile scenario: the market data feed freezes).

A frozen/dead feed is one of the nastier ways a market maker bleeds: it keeps
resting quotes on prices that no longer reflect the market and gets picked off.
The engine must detect the gap and pull its quotes. We drive a controllable
clock so the test is deterministic.
"""

import pandas as pd

from backtest.common.interface_order import Side
from backtest.simulated_gateway import SimulatedGateway
from backtest.simulator_order_manager import SimulatorOrderManager
from backtest.trading_engine_backtest import TradingEngine
from strategies.strategy import create_strategy


def _make_engine(tmp_path, clock, max_feed_age=2.0):
    data = pd.DataFrame({"timestamp": [0], "BTCUSDT": [100.0]})
    gateway = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0)
    order_manager = SimulatorOrderManager(gateway=gateway, max_order_notional=1e9)
    strategy = create_strategy("inventory_market_maker", trade_quantity=0.01, max_position=0.05)
    engine = TradingEngine(
        gateway=gateway,
        strategy=strategy,
        order_manager=order_manager,
        initial_capital=100_000.0,
        dashboard_file=tmp_path / "dash.json",
        kill_switch_file=tmp_path / "kill.json",
        exit_program_file=tmp_path / "exit.json",
        max_feed_age_seconds=max_feed_age,
        feed_clock=lambda: clock[0],
    )
    engine.register_callbacks()
    return gateway, engine


def test_watchdog_pulls_resting_quotes_when_feed_freezes(tmp_path):
    clock = [1_000.0]
    gateway, engine = _make_engine(tmp_path, clock, max_feed_age=2.0)
    gateway.step_for_test("BTCUSDT", 100.0)
    engine._last_orderbook_time = clock[0]

    placed = engine.replace_quotes("BTCUSDT", [(Side.BUY, 99.90, 0.01), (Side.SELL, 100.10, 0.01)])
    assert placed and engine.resting_quote_count("BTCUSDT") >= 1
    assert engine.is_feed_stale() is False

    clock[0] = 1_010.0   # 10s with no fresh book → stale
    assert engine.is_feed_stale() is True
    assert engine._check_feed_staleness() is True
    assert engine.resting_quote_count("BTCUSDT") == 0   # quotes pulled
    assert engine._feed_stale is True


def test_watchdog_recovers_when_feed_resumes(tmp_path):
    clock = [1_000.0]
    _, engine = _make_engine(tmp_path, clock, max_feed_age=2.0)
    engine._last_orderbook_time = clock[0]
    engine._feed_stale = True               # pretend we were stale

    clock[0] = 1_000.5                       # a fresh book just landed
    assert engine.is_feed_stale() is False
    engine._check_feed_staleness()
    assert engine._feed_stale is False


def test_watchdog_disabled_by_default(tmp_path):
    clock = [1_000.0]
    _, engine = _make_engine(tmp_path, clock, max_feed_age=0.0)   # 0 = disabled
    engine._last_orderbook_time = clock[0]
    clock[0] = 1e9                           # ages forever
    assert engine.is_feed_stale() is False
    assert engine.feed_age_seconds() > 0.0   # still reported for monitoring
