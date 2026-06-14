"""White's Reality Check tests — deterministic (seeded) significance behavior."""

from analytics.reality_check import reality_check


def test_clear_winner_is_flagged_significant():
    # One steadily compounding strategy among flat ones — its edge should survive
    # the data-snooping correction (small p-value).
    good = [100.0 * (1.003 ** i) for i in range(250)]
    flat_a = [100.0] * 250
    flat_b = [100.0] * 250
    result = reality_check({"good": good, "flat_a": flat_a, "flat_b": flat_b},
                           n_bootstrap=500)
    assert result["best_strategy"] == "good"
    assert result["p_value"] < 0.2
    assert result["significant"] is (result["p_value"] < 0.05)


def test_all_flat_is_not_significant():
    result = reality_check({"a": [100.0] * 100, "b": [100.0] * 100}, n_bootstrap=300)
    assert result["p_value"] == 1.0          # nothing beats not-trading
    assert result["significant"] is False


def test_empty_input_is_safe():
    result = reality_check({}, n_bootstrap=100)
    assert result["best_strategy"] is None
    assert result["p_value"] == 1.0
    assert result["n_strategies"] == 0


def test_handles_short_and_nonfinite_curves():
    # A one-point curve and NaN/Inf entries must not crash; they degrade to flat.
    result = reality_check(
        {"short": [100.0], "nan": [100.0, float("nan"), float("inf"), 101.0]},
        n_bootstrap=100,
    )
    assert result["p_value"] >= 0.0
    assert result["n_strategies"] == 2
