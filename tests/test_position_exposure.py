from backtest.common.interface_order import Side
from risk.position_manager import PositionManager


def test_gross_net_notional_and_turnover():
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, price=100_000.0, quantity=0.5)
    pm.on_fill("ETHUSDT", Side.SELL, price=3_000.0, quantity=1.0)

    # No mark yet → notional falls back to average entry.
    assert pm.get_gross_notional() == 0.5 * 100_000.0 + 1.0 * 3_000.0   # 53,000
    assert pm.get_net_notional() == 0.5 * 100_000.0 - 1.0 * 3_000.0     # 47,000
    assert pm.get_total_traded_volume() == 53_000.0
    assert pm.get_trade_count() == 2


def test_mark_price_overrides_entry_for_notional():
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, 100_000.0, 0.5)
    pm.mark_to_market("BTCUSDT", 110_000.0)
    assert pm.get_gross_notional() == 0.5 * 110_000.0
    assert pm.get_inventory_snapshot() == {"BTCUSDT": 0.5}


def test_turnover_counts_both_open_and_close():
    pm = PositionManager()
    pm.on_fill("BTCUSDT", Side.BUY, 100.0, 1.0)
    pm.on_fill("BTCUSDT", Side.SELL, 101.0, 1.0)   # closes the position
    assert pm.get_trade_count() == 2
    assert pm.get_total_traded_volume() == 100.0 + 101.0
    assert pm.get_position("BTCUSDT") == 0.0


def test_zero_quantity_fill_on_flat_book_is_noop():
    # A zero-quantity fill on a flat book used to hit a divide-by-zero in the
    # re-averaging path; it must now be a clean no-op (no crash, no turnover).
    pm = PositionManager()
    assert pm.on_fill("BTCUSDT", Side.BUY, 100.0, 0.0) == 0.0
    assert pm.get_position("BTCUSDT") == 0.0
    assert pm.get_trade_count() == 0
    assert pm.get_total_traded_volume() == 0.0


def test_nonfinite_or_negative_fill_is_ignored():
    pm = PositionManager()
    assert pm.on_fill("BTCUSDT", Side.BUY, float("nan"), 1.0) == 0.0
    assert pm.on_fill("BTCUSDT", Side.BUY, 100.0, float("inf")) == 0.0
    assert pm.on_fill("BTCUSDT", Side.SELL, 100.0, -1.0) == 0.0
    assert pm.get_position("BTCUSDT") == 0.0
    assert pm.get_trade_count() == 0
