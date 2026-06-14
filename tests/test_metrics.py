import pytest

from analytics import metrics


def test_simple_returns_skips_nonpositive_base():
    result = metrics.simple_returns([0.0, 100.0, 110.0])
    assert len(result) == 1
    assert result[0] == pytest.approx(0.1)


def test_max_drawdown_peak_to_trough():
    result = metrics.max_drawdown([100.0, 110.0, 90.0, 120.0, 60.0])
    assert round(result["max_drawdown"], 6) == -60.0
    assert round(result["max_drawdown_pct"], 6) == -0.5


def test_max_drawdown_monotonic_curve_has_no_drawdown():
    assert metrics.max_drawdown([1.0, 2.0, 3.0])["max_drawdown"] == 0.0


def test_max_drawdown_pct_tracks_worst_percentage_not_worst_dollar():
    # 100->40 is a 60% drawdown; 1000->930 is bigger in dollars (-70) but only 7%.
    # The % field must report the worst PERCENTAGE leg, the $ field the worst dollar leg.
    res = metrics.max_drawdown([100.0, 40.0, 1000.0, 930.0])
    assert round(res["max_drawdown"], 6) == -70.0
    assert round(res["max_drawdown_pct"], 6) == -0.60


def test_calmar_zero_for_drawdown_free_curve():
    # No drawdown → undefined ratio → 0.0 by convention (never divides by zero).
    assert metrics.calmar_ratio([100.0, 101.0, 102.0]) == 0.0


def test_calmar_positive_when_curve_grows_through_a_drawdown():
    curve = [100.0, 120.0, 90.0, 130.0]   # ends up, but dips through a drawdown
    assert metrics.calmar_ratio(curve, periods_per_year=len(curve)) > 0.0


def test_calmar_handles_degenerate_input():
    assert metrics.calmar_ratio([]) == 0.0
    assert metrics.calmar_ratio([100.0]) == 0.0
    assert metrics.calmar_ratio([0.0, 100.0]) == 0.0


def test_sharpe_zero_when_no_variance():
    assert metrics.sharpe_ratio([0.01, 0.01, 0.01]) == 0.0


def test_sharpe_sign_follows_mean():
    up = metrics.sharpe_ratio([0.02, 0.01, 0.015, 0.005], periods_per_year=252)
    down = metrics.sharpe_ratio([-0.02, -0.01, -0.015, -0.005], periods_per_year=252)
    assert up > 0 and down < 0


def test_sortino_only_penalizes_downside():
    returns = [0.02, -0.01, 0.03, -0.02, 0.01]
    assert metrics.sortino_ratio(returns) != 0.0
    # No downside → undefined denominator → 0.0 by convention.
    assert metrics.sortino_ratio([0.01, 0.02, 0.0]) == 0.0


def test_historical_var_and_cvar():
    returns = [-0.10, -0.05, 0.0, 0.05, 0.10]
    var = metrics.historical_var(returns, confidence=0.95)
    cvar = metrics.conditional_var(returns, confidence=0.95)
    assert round(var, 4) == 0.09          # interpolated 5% quantile
    assert round(cvar, 4) == 0.10         # mean of the worst tail
    assert cvar >= var                    # CVaR never below VaR


def test_var_is_positive_loss_fraction():
    var = metrics.historical_var([-0.2, -0.1, 0.0, 0.1, 0.2])
    assert var > 0.0


def test_ewma_volatility_positive_and_recent_weighted():
    calm = metrics.ewma_volatility([0.0, 0.0, 0.0, 0.001])
    shocked = metrics.ewma_volatility([0.0, 0.0, 0.0, 0.05])
    assert shocked > calm > 0.0


def test_hit_rate_ignores_zeros():
    assert metrics.hit_rate([0.01, -0.01, 0.02, 0.0, -0.03]) == 0.5


def test_normal_quantile_matches_known_values():
    assert abs(metrics._normal_quantile(0.975) - 1.959964) < 1e-4
    assert abs(metrics._normal_quantile(0.025) + 1.959964) < 1e-4
    assert abs(metrics._normal_quantile(0.5)) < 1e-9


def test_metrics_handle_empty_inputs():
    assert metrics.sharpe_ratio([]) == 0.0
    assert metrics.historical_var([]) == 0.0
    assert metrics.max_drawdown([])["max_drawdown"] == 0.0
    assert metrics.ewma_volatility([]) == 0.0
