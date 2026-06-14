import pandas as pd

from backtest.common.interface_order import ExecutionType, Side
from backtest.simulated_gateway import SimulatedGateway


def test_post_only_marketable_limit_is_rejected():
    data = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=1), "BTCUSDT": [100.0]})
    gateway = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0)
    gateway.step_for_test("BTCUSDT", 100.0)

    assert not gateway.place_limit_order("BTCUSDT", Side.BUY, price=101.0, quantity=1.0, post_only=True)


def test_resting_limit_fills_when_price_crosses():
    data = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=1), "BTCUSDT": [100.0]})
    gateway = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0)
    events = []
    gateway.register_execution_callback(events.append)

    gateway.step_for_test("BTCUSDT", 100.0)
    assert gateway.place_limit_order("BTCUSDT", Side.BUY, price=99.99, quantity=1.0, post_only=True)

    gateway.step_for_test("BTCUSDT", 99.0)

    trade_events = [event for event in events if event.execution_type == ExecutionType.TRADE]
    assert len(trade_events) == 1
    assert trade_events[0].last_filled_price == 99.99


def test_touch_fill_model_fills_before_a_full_spread_cross():
    data = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=1), "BTCUSDT": [100.0]})

    def run(fill_model):
        gateway = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0, fill_model=fill_model)
        events = []
        gateway.register_execution_callback(events.append)
        gateway.step_for_test("BTCUSDT", 100.0)
        gateway.place_limit_order("BTCUSDT", Side.BUY, price=99.99, quantity=1.0, post_only=True)
        # Mid drops exactly to the quote level: the ask has NOT yet crossed it.
        gateway.step_for_test("BTCUSDT", 99.99)
        return [e for e in events if e.execution_type == ExecutionType.TRADE]

    assert len(run("touch")) == 1   # realistic: filled when the mid reaches the quote
    assert len(run("cross")) == 0   # conservative: needs a full-spread cross
