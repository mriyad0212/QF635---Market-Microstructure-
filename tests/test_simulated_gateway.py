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


def test_flatten_fill_samples_equity_curve_once():
    # Regression: a flattening fill must append exactly ONE equity-curve point.
    # The old code called update_risk() twice (directly + via mark-to-market),
    # injecting a duplicate equity point and a spurious 0.0 return that biased
    # the volatility / VaR / Sharpe statistics downward.
    from backtest.common.interface_order import ExecutionType, OrderEvent, OrderStatus
    from backtest.simulator_order_manager import SimulatorOrderManager
    from backtest.trading_engine_backtest import TradingEngine
    from strategies.strategy import create_strategy

    data = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=1, freq="s"),
                         "BTCUSDT": [100.0]})
    gw = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0)
    gw.step_for_test("BTCUSDT", 100.0)
    strat = create_strategy("inventory_market_maker", trade_quantity=1.0, max_position=1.0)
    eng = TradingEngine(gateway=gw, strategy=strat,
                        order_manager=SimulatorOrderManager(gateway=gw),
                        initial_capital=10_000.0, enable_publish=False)
    eng.register_callbacks()

    def trade(side, price, qty):
        e = OrderEvent(contract_name="BTCUSDT", order_id="x",
                       execution_type=ExecutionType.TRADE, status=OrderStatus.FILLED)
        e.side = side
        e.last_filled_price = price
        e.last_filled_quantity = qty
        e.order_type = "LIMIT"
        return e

    eng.on_execution(trade(Side.BUY, 100.0, 1.0))     # open long
    n = len(eng.risk_manager.equity_curve)
    eng.on_execution(trade(Side.SELL, 101.0, 1.0))    # flatten
    assert len(eng.risk_manager.equity_curve) - n == 1


def test_agg_trade_direction_follows_price_move():
    # Synthetic trades must be signed by the bar's price move, not pinned to BUY:
    # up-tick -> aggressive buy, down-tick -> aggressive sell.
    data = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=3, freq="s"),
                         "BTCUSDT": [100.0, 99.0, 101.0]})
    gateway = SimulatedGateway(data, symbols=["BTCUSDT"], spread_bps=2.0)
    trades = []
    gateway.register_agg_trade_callback(trades.append)
    gateway.run_backtest()
    assert [t.is_buy() for t in trades] == [True, False, True]
