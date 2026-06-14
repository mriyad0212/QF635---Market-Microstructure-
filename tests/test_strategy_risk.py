from backtest.common.interface_book import OrderBook, PriceLevel, VenueOrderBook
from backtest.common.interface_order import Side
from strategies.strategy import create_strategy


class FakeEngine:
    def __init__(self):
        self.position = {"BTCUSDT": 1.0}
        self.average_entry = {"BTCUSDT": 100.0}
        self.market_orders = []
        self.analytics = {}

    def get_position(self, symbol):
        return self.position.get(symbol, 0.0)

    def get_average_entry_price(self, symbol):
        return self.average_entry.get(symbol, 0.0)

    def place_market_order(self, symbol, side, quantity):
        self.market_orders.append((symbol, side, quantity))
        return True

    def place_limit_order(self, **_kwargs):
        return True

    def update_strategy_analytics(self, analytics):
        self.analytics.update(analytics)


def test_strategy_stop_loss_uses_market_order_to_flatten():
    strategy = create_strategy(
        "microprice_imbalance",
        trade_quantity=1.0,
        stop_loss_bps=10.0,
    )
    engine = FakeEngine()
    strategy.set_trading_engine(engine)

    book = OrderBook(
        timestamp=1_700_000_000_000,
        contract_name="BTCUSDT",
        bids=[PriceLevel(99.0, 10.0)],
        asks=[PriceLevel(99.1, 10.0)],
    )
    strategy.on_orderbook(VenueOrderBook("SIM", book))

    assert engine.market_orders == [("BTCUSDT", Side.SELL, 1.0)]
