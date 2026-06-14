import pytest

from strategies.quoting import AvellanedaStoikovQuoter, QuoteConfig


VAR_LO = (0.00014) ** 2     # ~1.4 bps per-period return vol
VAR_HI = (0.00042) ** 2     # 3x vol


def make_quoter(**kwargs):
    cfg = QuoteConfig(quote_size=0.01, max_inventory=0.05, **kwargs)
    return AvellanedaStoikovQuoter(cfg)


def test_flat_inventory_is_symmetric():
    q = make_quoter().make_quotes(100_000.0, VAR_LO, inventory=0.0)
    assert abs(q.skew_bps) < 1e-9
    assert q.reservation_price == pytest.approx(100_000.0)
    assert q.bid_size == pytest.approx(q.ask_size)
    assert q.ask_price > q.bid_price


def test_long_inventory_skews_reservation_down_and_pulls_bid():
    q = make_quoter().make_quotes(100_000.0, VAR_LO, inventory=0.04)
    assert q.reservation_price < 100_000.0      # de-risk: push price down
    assert q.skew_bps < 0.0
    assert q.bid_size < q.ask_size              # quote smaller on the buy side


def test_short_inventory_is_mirror_of_long():
    long_q = make_quoter().make_quotes(100_000.0, VAR_LO, inventory=0.03)
    short_q = make_quoter().make_quotes(100_000.0, VAR_LO, inventory=-0.03)
    assert long_q.reservation_price < 100_000.0 < short_q.reservation_price
    assert long_q.skew_bps == pytest.approx(-short_q.skew_bps, abs=1e-9)


def test_inventory_cap_pulls_the_growing_side():
    q = make_quoter()
    full_long = q.make_quotes(100_000.0, VAR_LO, inventory=0.05)
    full_short = q.make_quotes(100_000.0, VAR_LO, inventory=-0.05)
    assert full_long.bid_size == 0.0            # stop buying when maxed long
    assert full_short.ask_size == 0.0           # stop selling when maxed short


def test_higher_volatility_widens_spread():
    q = make_quoter()
    lo = q.make_quotes(100_000.0, VAR_LO, 0.0).half_spread_bps
    hi = q.make_quotes(100_000.0, VAR_HI, 0.0).half_spread_bps
    assert hi > lo


def test_spread_clamped_to_bps_rails():
    q = make_quoter(min_half_spread_bps=1.0, max_half_spread_bps=5.0)
    huge = q.make_quotes(100_000.0, variance=1.0, inventory=0.0)   # absurd vol
    tiny = q.make_quotes(100_000.0, variance=0.0, inventory=0.0)
    assert huge.half_spread_bps == pytest.approx(5.0, abs=1e-6)
    assert tiny.half_spread_bps == pytest.approx(1.0, abs=1e-6)


def test_scale_invariant_across_assets():
    q = make_quoter()
    btc = q.make_quotes(100_000.0, VAR_LO, 0.0).half_spread_bps
    eth = q.make_quotes(3_500.0, VAR_LO, 0.0).half_spread_bps
    sol = q.make_quotes(160.0, VAR_LO, 0.0).half_spread_bps
    assert btc == pytest.approx(eth) == pytest.approx(sol)


def test_quotes_never_cross():
    q = make_quoter(skew_factor=5.0)   # aggressive skew should still not invert
    quote = q.make_quotes(100_000.0, VAR_LO, inventory=0.05)
    assert quote.ask_price > quote.bid_price


def test_invalid_config_rejected():
    with pytest.raises(ValueError):
        AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.0))
    with pytest.raises(ValueError):
        AvellanedaStoikovQuoter(QuoteConfig(kappa=0.0))


def test_maker_fee_raises_min_half_spread_floor():
    # A 2 bps maker fee must lift the floor: the quoter never posts inside the
    # fee, even when low vol + the 0.8 configured floor would allow it.
    fee_aware = make_quoter(min_half_spread_bps=0.8, maker_fee_bps=2.0)
    tight = fee_aware.make_quotes(100_000.0, variance=0.0, inventory=0.0)
    assert tight.half_spread_bps == pytest.approx(2.0, abs=1e-6)


def test_fee_free_floor_is_unchanged():
    # maker_fee_bps=0.0 keeps the configured floor (byte-identical to before).
    free = make_quoter(min_half_spread_bps=0.8, maker_fee_bps=0.0)
    tight = free.make_quotes(100_000.0, variance=0.0, inventory=0.0)
    assert tight.half_spread_bps == pytest.approx(0.8, abs=1e-6)


def test_configured_floor_wins_when_wider_than_fee():
    # If the configured floor already exceeds the maker fee, it stays in force.
    q = make_quoter(min_half_spread_bps=3.0, maker_fee_bps=1.0)
    tight = q.make_quotes(100_000.0, variance=0.0, inventory=0.0)
    assert tight.half_spread_bps == pytest.approx(3.0, abs=1e-6)


def test_fee_floor_above_max_rail_rejected():
    with pytest.raises(ValueError):
        AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.01, max_inventory=0.05,
                                            max_half_spread_bps=1.0, maker_fee_bps=2.0))


def test_signal_skew_leans_reservation_with_the_signal():
    # Up-pressure lifts the reservation, down-pressure drops it (cuts adverse
    # selection); flat inventory + zero signal stays centred on fair value.
    q = make_quoter(signal_skew_factor=0.5)
    up = q.make_quotes(100_000.0, VAR_LO, inventory=0.0, signal=1.0)
    flat = q.make_quotes(100_000.0, VAR_LO, inventory=0.0, signal=0.0)
    down = q.make_quotes(100_000.0, VAR_LO, inventory=0.0, signal=-1.0)
    assert up.reservation_price > flat.reservation_price > down.reservation_price
    assert flat.reservation_price == pytest.approx(100_000.0)
    assert up.ask_price > flat.ask_price and up.bid_price > flat.bid_price


def test_signal_skew_off_by_default():
    q = make_quoter()   # signal_skew_factor defaults to 0.0
    s = q.make_quotes(100_000.0, VAR_LO, inventory=0.0, signal=1.0)
    assert s.reservation_price == pytest.approx(100_000.0)


def test_signal_input_is_sanitized():
    q = make_quoter(signal_skew_factor=0.5)
    # Out-of-range and non-finite signals must not blow up the quote.
    big = q.make_quotes(100_000.0, VAR_LO, 0.0, signal=10.0)
    clipped = q.make_quotes(100_000.0, VAR_LO, 0.0, signal=1.0)
    assert big.reservation_price == pytest.approx(clipped.reservation_price)
    nan = q.make_quotes(100_000.0, VAR_LO, 0.0, signal=float("nan"))
    assert nan.reservation_price == pytest.approx(100_000.0)
