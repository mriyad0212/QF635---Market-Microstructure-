"""
Hostile / adversarial stress tests.

These play the role of a malicious market and a chaos monkey: malformed books,
NaN/Inf inputs, flash crashes, equity wipeouts, fat-finger sizes and frozen
feeds. The system must never crash, never emit a non-finite or self-crossing
quote, and must halt trading when risk limits are breached.
"""

import math

import pytest

from analytics import metrics
from backtest.common.interface_book import OrderBook, PriceLevel, VenueOrderBook
from backtest.common.interface_order import Side
from risk.position_manager import PositionManager
from strategies.quoting import AvellanedaStoikovQuoter, QuoteConfig
from risk.risk_manager import RiskLimits, RiskManager
from strategies.strategy import MarketSnapshot, create_strategy


def _finite(*values):
    return all(math.isfinite(v) for v in values)


# ── quoter under adversarial numerics ─────────────────────────────────────────

@pytest.mark.parametrize("variance", [float("nan"), float("inf"), -1.0, 1e18])
def test_quoter_never_emits_nonfinite_quote(variance):
    q = AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.01, max_inventory=0.05))
    quote = q.make_quotes(100_000.0, variance, inventory=0.01)
    assert _finite(quote.bid_price, quote.ask_price, quote.bid_size, quote.ask_size,
                   quote.reservation_price, quote.half_spread_bps, quote.skew_bps)
    assert quote.ask_price > quote.bid_price          # never crossed


@pytest.mark.parametrize("fair", [0.0, -100.0, float("nan"), float("inf")])
def test_quoter_handles_degenerate_fair_value(fair):
    q = AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.01, max_inventory=0.05))
    quote = q.make_quotes(fair, variance=1e-8, inventory=0.0)
    # On a nonsensical fair value the quoter must not quote a live, crossed,
    # or non-finite market.
    assert _finite(quote.bid_price, quote.ask_price)
    if not (math.isfinite(fair) and fair > 0):
        assert quote.bid_size == 0.0 and quote.ask_size == 0.0


def test_quoter_inventory_far_beyond_cap_is_clamped():
    q = AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.01, max_inventory=0.05))
    quote = q.make_quotes(100_000.0, 1e-8, inventory=1e9)
    assert quote.inventory_ratio == pytest.approx(1.0)
    assert quote.bid_size == 0.0                      # cannot grow further long


# ── metrics under adversarial numerics ────────────────────────────────────────

def test_metrics_ignore_nonfinite_returns():
    returns = [0.01, float("nan"), -0.02, float("inf"), 0.005, -0.01]
    for fn in (metrics.sharpe_ratio, metrics.sortino_ratio,
               metrics.realized_volatility, metrics.ewma_volatility,
               metrics.historical_var, metrics.conditional_var,
               metrics.parametric_var, metrics.hit_rate, metrics.gain_to_pain):
        value = fn(returns)
        assert math.isfinite(value), f"{fn.__name__} returned non-finite"


def test_max_drawdown_with_zero_and_negative_equity():
    result = metrics.max_drawdown([100.0, 0.0, -50.0, 20.0])
    assert math.isfinite(result["max_drawdown_pct"])


# ── MarketSnapshot / market maker against malformed books ─────────────────────

def _book(symbol, bids, asks, ts=1_700_000_000_000):
    return OrderBook(timestamp=ts, contract_name=symbol,
                     bids=[PriceLevel(p, s) for p, s in bids],
                     asks=[PriceLevel(p, s) for p, s in asks])


def test_snapshot_on_crossed_book_is_finite():
    # bid 101 > ask 100 (crossed/locked) — must not produce NaN.
    snap = MarketSnapshot.from_order_book(
        _book("BTCUSDT", [(101.0, 1.0)], [(100.0, 1.0)]), depth_levels=1)
    assert _finite(snap.mid_price, snap.microprice, snap.spread_bps, snap.microprice_bps)


class _FakeQuoteEngine:
    def __init__(self, position=0.0):
        self._position = position
        self.analytics = {}
        self.replaced = []
        self._resting = {}

    def get_position(self, s): return self._position
    def get_average_entry_price(self, s): return 0.0
    def update_strategy_analytics(self, a): self.analytics.update(a)
    def replace_quotes(self, s, q): self.replaced.append((s, q)); self._resting[s] = q; return bool(q)
    def cancel_quotes(self, s): self._resting.pop(s, None)
    def resting_quote_count(self, s): return len(self._resting.get(s, []))
    def has_resting_quotes(self, s): return bool(self._resting.get(s))


def test_market_maker_does_not_post_crossing_quotes_on_crossed_book():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02, max_position=0.1)
    engine = _FakeQuoteEngine()
    strat.set_trading_engine(engine)
    # Crossed book: best bid 100010 above best ask 99990.
    strat.on_orderbook(VenueOrderBook("SIM", _book(
        "BTCUSDT", [(100_010.0, 5.0)], [(99_990.0, 5.0)])))
    for _, quotes in engine.replaced:
        for side, price, size in quotes:
            if side == Side.BUY:
                assert price < 99_990.0      # bid must not cross the ask
            else:
                assert price > 100_010.0     # ask must not cross the bid


def test_market_maker_survives_flash_crash_sequence():
    strat = create_strategy("inventory_market_maker", trade_quantity=0.02, max_position=0.1)
    engine = _FakeQuoteEngine(position=0.02)
    strat.set_trading_engine(engine)
    mids = [100_000.0, 100_010.0, 50_000.0, 150_000.0, 100_000.0]  # -50% then +200%
    for i, mid in enumerate(mids):
        half = mid * 1e-4
        strat.on_orderbook(VenueOrderBook("SIM", _book(
            "BTCUSDT", [(mid - half, 5.0)], [(mid + half, 5.0)], ts=1_700_000_000_000 + i)))
    a = engine.analytics
    assert _finite(a["reservation_price"], a["quote_bid"], a["quote_ask"], a["half_spread_bps"])


# ── risk manager halts under wipeout / extreme exposure ───────────────────────

def test_risk_manager_halts_on_equity_wipeout():
    rm = RiskManager(limits=RiskLimits(max_drawdown_pct=0.20))
    for equity in [100_000.0, 90_000.0, 50_000.0, 1_000.0]:
        rm.on_equity_update(equity)
    assert rm.is_halt_required() is True
    snap = rm.get_risk_snapshot()
    assert math.isfinite(snap["max_drawdown_pct"])
    assert math.isfinite(snap["var_95"])


def test_risk_manager_finite_with_zero_equity():
    rm = RiskManager(limits=RiskLimits(max_gross_leverage=2.0))
    rm.on_equity_update(0.0)
    rm.on_positions_update([{"symbol": "BTCUSDT", "position": 1.0, "mark_price": 100.0}], 0.0)
    snap = rm.get_risk_snapshot()
    assert math.isfinite(snap["gross_leverage"])     # no divide-by-zero blowup


# ── order notional guard (fat finger) ─────────────────────────────────────────

def test_position_manager_handles_zero_price_fill():
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, price=0.0, quantity=1.0)
    assert math.isfinite(pm.get_gross_notional())
    assert math.isfinite(pm.mark_to_market("BTCUSDT", 0.0))
