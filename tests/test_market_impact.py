"""Market-impact / liquidation-cost tests."""

import math

import pytest

from analytics.market_impact import impact_curve, liquidation_cost


BIDS = [(99.9, 0.5), (99.8, 0.5), (99.7, 1.0)]   # best-first (descending)
ASKS = [(100.1, 0.5), (100.2, 0.5), (100.3, 1.0)]  # best-first (ascending)


def test_long_liquidation_walks_the_bids():
    lc = liquidation_cost(position=1.0, mid=100.0, bids=BIDS, asks=ASKS, taker_fee_bps=5.0)
    assert lc["vwap"] == pytest.approx(99.85)               # 0.5@99.9 + 0.5@99.8
    assert lc["impact_bps"] == pytest.approx(15.0, abs=1e-6)
    assert lc["slippage_cost"] == pytest.approx(0.15, abs=1e-9)
    assert lc["fee_cost"] == pytest.approx(99.85 * 5.0 / 10_000.0)
    assert lc["total_cost"] > lc["slippage_cost"]           # includes the taker fee
    assert lc["fully_fillable"] is True


def test_short_liquidation_walks_the_asks():
    lc = liquidation_cost(position=-1.0, mid=100.0, bids=BIDS, asks=ASKS)
    assert lc["vwap"] == pytest.approx(100.15)
    assert lc["impact_bps"] == pytest.approx(15.0, abs=1e-6)
    assert lc["slippage_cost"] == pytest.approx(0.15, abs=1e-9)


def test_flat_position_costs_nothing():
    lc = liquidation_cost(position=0.0, mid=100.0, bids=BIDS, asks=ASKS)
    assert lc["total_cost"] == 0.0 and lc["impact_bps"] == 0.0


def test_thin_book_flags_not_fully_fillable():
    lc = liquidation_cost(position=10.0, mid=100.0, bids=[(99.9, 1.0)], asks=ASKS)
    assert lc["fully_fillable"] is False
    assert lc["filled_qty"] == pytest.approx(1.0)           # only the visible 1.0


def test_impact_curve_is_increasing_in_size():
    curve = impact_curve(ASKS, mid=100.0, sizes=[0.4, 0.9, 1.6])
    impacts = [bps for _, bps in curve]
    assert impacts[0] <= impacts[1] <= impacts[2]           # convex/monotone impact


def test_nonfinite_and_empty_are_safe():
    assert liquidation_cost(1.0, float("nan"), BIDS, ASKS)["total_cost"] == 0.0
    assert liquidation_cost(1.0, 100.0, [], [])["total_cost"] == 0.0
    assert all(math.isfinite(b) for _, b in impact_curve([], 100.0, [1.0]))
