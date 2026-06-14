from backtest.common.interface_book import OrderBook, PriceLevel, VenueOrderBook
from backtest.common.interface_order import Side
from strategies.strategy import create_strategy


class FakeQuoteEngine:
    """Minimal engine that records the quotes a market maker submits."""

    def __init__(self, position: float = 0.0, halted: bool = False) -> None:
        self._position = position
        self.halted = halted
        self.analytics: dict = {}
        self.replaced: list[tuple[str, list]] = []
        self.cancel_calls = 0
        self._resting: dict[str, list] = {}

    def get_position(self, symbol):
        return self._position

    def get_average_entry_price(self, symbol):
        return 0.0

    def is_trading_halted(self):
        return self.halted

    def update_strategy_analytics(self, analytics):
        self.analytics.update(analytics)

    def replace_quotes(self, symbol, quotes):
        self.replaced.append((symbol, quotes))
        self._resting[symbol] = quotes
        return bool(quotes)

    def cancel_quotes(self, symbol):
        self.cancel_calls += 1
        self._resting.pop(symbol, None)

    def resting_quote_count(self, symbol):
        return len(self._resting.get(symbol, []))

    def has_resting_quotes(self, symbol):
        return bool(self._resting.get(symbol))


def make_book(symbol="BTCUSDT", mid=100_000.0, spread_bps=2.0, size=10.0):
    half = mid * spread_bps / 10_000.0 / 2.0
    return OrderBook(
        timestamp=1_700_000_000_000,
        contract_name=symbol,
        bids=[PriceLevel(mid - half, size), PriceLevel(mid - 3 * half, size)],
        asks=[PriceLevel(mid + half, size), PriceLevel(mid + 3 * half, size)],
    )


def test_market_maker_quotes_two_sided_when_flat():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02, max_position=0.1)
    engine = FakeQuoteEngine(position=0.0)
    strat.set_trading_engine(engine)

    strat.on_orderbook(VenueOrderBook("SIM", make_book()))

    assert engine.replaced, "market maker should place quotes"
    _, quotes = engine.replaced[-1]
    sides = {side for side, _, _ in quotes}
    assert sides == {Side.BUY, Side.SELL}
    assert "reservation_price" in engine.analytics


def test_market_maker_skews_down_when_long():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02, max_position=0.1)
    engine = FakeQuoteEngine(position=0.08)   # long, near cap
    strat.set_trading_engine(engine)

    strat.on_orderbook(VenueOrderBook("SIM", make_book()))

    a = engine.analytics
    assert a["reservation_price"] < a["fair_value"]   # de-risk toward selling
    assert a["skew_bps"] < 0.0
    assert a["inventory_ratio"] > 0.0
    # Buy side quoted smaller than sell side to stop adding length.
    assert a["quote_bid_size"] < a["quote_ask_size"]


def test_market_maker_stands_aside_when_spread_too_wide():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02,
                            max_position=0.1, max_spread_bps=1.0)
    engine = FakeQuoteEngine(position=0.0)
    strat.set_trading_engine(engine)

    # 5 bps market spread > 1 bps cap → should not quote.
    strat.on_orderbook(VenueOrderBook("SIM", make_book(spread_bps=5.0)))
    assert not engine.replaced


def test_market_maker_stands_down_when_halted():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02, max_position=0.1)
    engine = FakeQuoteEngine(halted=True)
    strat.set_trading_engine(engine)

    # Several ticks while halted: must never place a quote, and must pull quotes,
    # but should NOT busy-loop the requote path (one cancel per tick at most).
    for _ in range(5):
        strat.on_orderbook(VenueOrderBook("SIM", make_book()))

    assert engine.replaced == []                    # no quoting while halted
    assert engine.cancel_calls >= 1                  # quotes pulled
    assert "reservation_price" in engine.analytics   # dashboard still updated


def test_market_maker_tracks_two_sided_quote_uptime():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02, max_position=0.1)
    engine = FakeQuoteEngine(position=0.0)
    strat.set_trading_engine(engine)

    for _ in range(10):
        strat.on_orderbook(VenueOrderBook("SIM", make_book()))

    # After the first tick establishes a two-sided quote, uptime should be high.
    assert 0.0 < engine.analytics["quote_uptime_pct"] <= 1.0
    assert engine.analytics["quote_uptime_pct"] > 0.5


def test_market_maker_pulls_buy_side_at_long_cap():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02, max_position=0.05)
    engine = FakeQuoteEngine(position=0.05)   # at the hard cap, long
    strat.set_trading_engine(engine)

    strat.on_orderbook(VenueOrderBook("SIM", make_book()))
    _, quotes = engine.replaced[-1]
    sides = {side for side, _, _ in quotes}
    assert sides == {Side.SELL}               # only offer; no more buying
