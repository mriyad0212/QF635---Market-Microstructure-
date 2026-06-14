"""Markout (fill-quality) monitor tests — sign convention + hostile numerics."""

import pytest

from analytics.markout import MarkoutMonitor, coerce_event_seconds


def test_buy_markout_positive_when_mid_rises():
    m = MarkoutMonitor(horizons=(1, 5))
    m.record_fill("BTC", is_buy=True, price=100.0, ts=0.0)
    m.on_mid("BTC", 100.0, 0.0)   # t+0, no horizon scored yet
    m.on_mid("BTC", 101.0, 1.0)   # scores the 1s horizon: +100 bps
    m.on_mid("BTC", 102.0, 5.0)   # scores the 5s horizon: +200 bps
    snap = m.snapshot()
    assert snap["by_horizon"]["1s"]["mean_bps"] == pytest.approx(100.0, abs=1e-6)
    assert snap["by_horizon"]["5s"]["mean_bps"] == pytest.approx(200.0, abs=1e-1)


def test_sell_markout_negative_when_mid_rises():
    # A maker that sold and then watched the mid climb was adversely selected.
    m = MarkoutMonitor(horizons=(1,))
    m.record_fill("BTC", is_buy=False, price=100.0, ts=0.0)
    m.on_mid("BTC", 101.0, 1.0)
    assert m.snapshot()["by_horizon"]["1s"]["mean_bps"] < 0


def test_markout_ignores_nonfinite_inputs():
    m = MarkoutMonitor(horizons=(1,))
    m.record_fill("BTC", True, float("nan"), 0.0)   # bad price → ignored
    m.record_fill("BTC", True, 100.0, 0.0)
    m.on_mid("BTC", float("inf"), 1.0)              # bad mid → ignored
    m.on_mid("BTC", 110.0, 1.0)
    snap = m.snapshot()
    assert snap["fills_recorded"] == 1
    assert snap["by_horizon"]["1s"]["mean_bps"] == pytest.approx(1000.0)


def test_markout_empty_snapshot_is_safe():
    snap = MarkoutMonitor().snapshot()
    assert snap["fills_recorded"] == 0
    for cell in snap["by_horizon"].values():
        assert cell["mean_bps"] == 0.0 and cell["count"] == 0


def test_coerce_event_seconds_handles_ms_and_bars():
    assert coerce_event_seconds(5.0) == 5.0                       # bar index
    assert coerce_event_seconds(1_700_000_000_000) == 1_700_000_000.0  # epoch ms
