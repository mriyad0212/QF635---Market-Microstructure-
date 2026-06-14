"""Per-symbol analytics tracking (so the quoting panel shows every instrument)."""

import pandas as pd

from backtest.simulated_gateway import SimulatedGateway
from backtest.simulator_order_manager import SimulatorOrderManager
from backtest.trading_engine_backtest import TradingEngine
from strategies.strategy import create_strategy


def _engine(tmp_path):
    data = pd.DataFrame({"timestamp": [0], "BTCUSDT": [100.0]})
    gateway = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0)
    order_manager = SimulatorOrderManager(gateway=gateway, max_order_notional=1e9)
    strategy = create_strategy("inventory_market_maker", trade_quantity=0.01, max_position=0.05)
    engine = TradingEngine(
        gateway=gateway, strategy=strategy, order_manager=order_manager,
        initial_capital=100_000.0,
        dashboard_file=tmp_path / "d.json",
        kill_switch_file=tmp_path / "k.json",
        exit_program_file=tmp_path / "e.json",
    )
    engine.register_callbacks()
    return engine


def test_per_symbol_analytics_tracks_each_symbol(tmp_path):
    engine = _engine(tmp_path)
    engine.update_strategy_analytics({"symbol": "BTCUSDT", "reservation_price": 100.0, "fair_value": 100.0})
    engine.update_strategy_analytics({"symbol": "ETHUSDT", "reservation_price": 3_000.0, "fair_value": 3_000.0})

    assert set(engine.symbol_analytics) == {"BTCUSDT", "ETHUSDT"}
    assert engine.symbol_analytics["BTCUSDT"]["fair_value"] == 100.0
    assert engine.symbol_analytics["ETHUSDT"]["fair_value"] == 3_000.0
    # Flat dict still keeps the most recent (backward compatibility).
    assert engine.strategy_analytics["symbol"] == "ETHUSDT"


def test_analytics_without_symbol_is_safe(tmp_path):
    engine = _engine(tmp_path)
    engine.update_strategy_analytics({"foo": 1})          # no symbol key
    engine.update_strategy_analytics({"symbol": None, "foo": 2})   # explicit None
    assert engine.symbol_analytics == {}                  # neither pollutes the per-symbol map
