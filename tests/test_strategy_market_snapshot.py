from backtest.common.interface_book import OrderBook, PriceLevel
from strategies.strategy import MarketSnapshot, _safe_div


def make_book():
    return OrderBook(
        timestamp=1_700_000_000_000,
        contract_name="BTCUSDT",
        bids=[PriceLevel(100.0, 3.0), PriceLevel(99.5, 2.0)],
        asks=[PriceLevel(101.0, 1.0), PriceLevel(101.5, 4.0)],
    )


def test_market_snapshot_computes_microstructure_features():
    snapshot = MarketSnapshot.from_order_book(make_book(), depth_levels=2)

    assert snapshot.symbol == "BTCUSDT"
    assert snapshot.mid_price == 100.5
    assert round(snapshot.spread_bps, 6) == round((1.0 / 100.5) * 10_000, 6)
    assert snapshot.top_imbalance == 0.5
    assert snapshot.depth_imbalance == 0.0
    assert snapshot.microprice == 100.75
    assert snapshot.timestamp == 1_700_000_000.0


def test_safe_div_returns_default_for_zero_denominator():
    assert _safe_div(1.0, 0.0, default=-1.0) == -1.0
    assert _safe_div(4.0, 2.0) == 2.0


def test_vamp_reduces_to_microprice_at_one_level():
    # With a single level per side, the depth-VAMP collapses to the microprice.
    snapshot = MarketSnapshot.from_order_book(make_book(), depth_levels=1)
    assert snapshot.vamp == snapshot.microprice == 100.75


def test_vamp_integrates_book_depth():
    # depth 2: bid VWAP=99.8 (size 5), ask VWAP=101.4 (size 5);
    # size-weighted across sides → (101.4*5 + 99.8*5)/10 = 100.6.
    snapshot = MarketSnapshot.from_order_book(make_book(), depth_levels=2)
    assert round(snapshot.vamp, 6) == 100.6
    assert snapshot.vamp_bps > 0.0          # leans above the 100.5 mid


def test_vamp_notional_walk_stays_inside_touch():
    # A tiny target notional only partially fills the top level on each side,
    # so the VAMP must stay strictly inside the best bid/ask.
    snapshot = MarketSnapshot.from_order_book(make_book(), depth_levels=5,
                                              vamp_notional=50.0)
    assert 100.0 < snapshot.vamp < 101.0
