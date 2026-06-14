"""
Institutional performance and risk metrics.

Pure-Python (math/statistics only) so it is fast to import, trivial to unit
test, and safe to call from the live risk hot-path without dragging numpy into
every process. These are the same measures a desk risk monitor would surface:
return/vol, Sharpe/Sortino, drawdown/Calmar, historical & parametric VaR, CVaR
(expected shortfall), hit rate and gain-to-pain.

Conventions
-----------
- ``returns`` are per-period simple returns (equity_t / equity_{t-1} - 1).
- VaR / CVaR are returned as POSITIVE loss fractions (0.02 == a 2% loss at the
  confidence level). Multiply by current equity for a currency figure.
- Functions degrade gracefully: too-short or degenerate inputs return 0.0
  rather than raising, so a live dashboard never crashes on a cold start.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

# RiskMetrics(TM) decay for daily EWMA volatility; widely used desk default.
DEFAULT_EWMA_LAMBDA = 0.94
# Standard trading days per year for annualization.
TRADING_DAYS = 252.0


def _clean(values: Sequence[float]) -> list[float]:
    """Drop anything that is not a finite number.

    A live equity/return series can briefly contain NaN/Inf (a glitched mark, a
    zero-price fill). Silently filtering them keeps every statistic finite
    instead of poisoning the whole series with one bad tick.
    """
    out: list[float] = []
    for value in values:
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            out.append(value)
    return out


def simple_returns(equity: Sequence[float]) -> list[float]:
    """Per-period simple returns from an equity curve.

    Skips non-positive prior values so a curve that starts at 0 (no capital
    deployed yet) does not produce infinities.
    """
    equity = _clean(equity)
    out: list[float] = []
    previous = None
    for value in equity:
        value = float(value)
        if previous is not None and previous > 0.0:
            out.append(value / previous - 1.0)
        previous = value
    return out


def log_returns(equity: Sequence[float]) -> list[float]:
    equity = _clean(equity)
    out: list[float] = []
    previous = None
    for value in equity:
        value = float(value)
        if previous is not None and previous > 0.0 and value > 0.0:
            out.append(math.log(value / previous))
        previous = value
    return out


def mean(values: Sequence[float]) -> float:
    values = _clean(values)
    if not values:
        return 0.0
    return math.fsum(values) / len(values)


def stdev(values: Sequence[float], sample: bool = True) -> float:
    values = _clean(values)
    n = len(values)
    if n < 2:
        return 0.0
    avg = mean(values)
    ss = math.fsum((value - avg) ** 2 for value in values)
    denom = (n - 1) if sample else n
    return math.sqrt(max(ss / denom, 0.0))


def downside_deviation(returns: Sequence[float], target: float = 0.0) -> float:
    """Root-mean-square of returns below ``target`` (Sortino denominator)."""
    returns = _clean(returns)
    if not returns:
        return 0.0
    shortfalls = [min(r - target, 0.0) ** 2 for r in returns]
    return math.sqrt(math.fsum(shortfalls) / len(shortfalls))


def sharpe_ratio(
    returns: Sequence[float],
    periods_per_year: float = TRADING_DAYS,
    risk_free: float = 0.0,
) -> float:
    """Annualized Sharpe ratio of a per-period return series."""
    returns = list(returns)
    if len(returns) < 2:
        return 0.0
    excess = [r - risk_free / periods_per_year for r in returns]
    sd = stdev(excess)
    if sd <= 0.0:
        return 0.0
    return mean(excess) / sd * math.sqrt(periods_per_year)


def sortino_ratio(
    returns: Sequence[float],
    periods_per_year: float = TRADING_DAYS,
    risk_free: float = 0.0,
    target: float = 0.0,
) -> float:
    """Annualized Sortino ratio (downside-risk-adjusted return)."""
    returns = list(returns)
    if len(returns) < 2:
        return 0.0
    excess = [r - risk_free / periods_per_year for r in returns]
    dd = downside_deviation(excess, target=target)
    if dd <= 0.0:
        return 0.0
    return mean(excess) / dd * math.sqrt(periods_per_year)


def max_drawdown(equity: Sequence[float]) -> dict[str, float]:
    """Peak-to-trough drawdown of an equity curve.

    Returns absolute and fractional drawdown (both <= 0) plus peak/trough.
    """
    equity = _clean(equity)
    if not equity:
        return {"max_drawdown": 0.0, "max_drawdown_pct": 0.0,
                "peak": 0.0, "trough": 0.0}

    peak = equity[0]
    worst_abs = 0.0
    worst_pct = 0.0
    peak_at_worst = equity[0]
    trough_at_worst = equity[0]
    for value in equity:
        if value > peak:
            peak = value
        drawdown = value - peak
        drawdown_pct = (drawdown / peak) if peak > 0.0 else 0.0
        # Worst absolute and worst percentage drawdown are tracked independently:
        # the deepest % leg can sit at a different (lower) peak than the deepest $
        # leg, so the two must not be slaved to one comparison.
        if drawdown < worst_abs:
            worst_abs = drawdown
            peak_at_worst = peak
            trough_at_worst = value
        if drawdown_pct < worst_pct:
            worst_pct = drawdown_pct
    return {
        "max_drawdown": worst_abs,
        "max_drawdown_pct": worst_pct,
        "peak": peak_at_worst,
        "trough": trough_at_worst,
    }


def calmar_ratio(
    equity: Sequence[float],
    periods_per_year: float = TRADING_DAYS,
) -> float:
    """Calmar ratio: annualized return divided by the maximum drawdown.

    A drawdown-aware risk-adjusted return (a standard desk performance metric). Returns 0.0 for degenerate, flat or drawdown-free
    curves so a live dashboard never divides by zero.
    """
    equity = _clean(equity)
    n = len(equity)
    if n < 2 or equity[0] <= 0.0 or equity[-1] <= 0.0:
        return 0.0
    years = n / periods_per_year
    if years <= 0.0:
        return 0.0
    cagr = (equity[-1] / equity[0]) ** (1.0 / years) - 1.0
    mdd = abs(max_drawdown(equity)["max_drawdown_pct"])
    if mdd <= 0.0:
        return 0.0
    return cagr / mdd


def realized_volatility(
    returns: Sequence[float],
    periods_per_year: float = TRADING_DAYS,
) -> float:
    """Annualized realized volatility (sample stdev scaled by sqrt(periods))."""
    sd = stdev(returns)
    if sd <= 0.0:
        return 0.0
    return sd * math.sqrt(periods_per_year)


def ewma_volatility(
    returns: Sequence[float],
    lam: float = DEFAULT_EWMA_LAMBDA,
) -> float:
    """Per-period exponentially weighted volatility (RiskMetrics recursion).

    sigma^2_t = lam * sigma^2_{t-1} + (1 - lam) * r_t^2

    Recent observations dominate, which is what a live risk monitor wants when
    the regime shifts. Returns the per-period standard deviation (not annualized).
    """
    returns = _clean(returns)
    if not returns:
        return 0.0
    lam = min(max(lam, 0.0), 0.999999)
    # Seed with the first squared return so the series is well-defined from t=0.
    var = returns[0] ** 2
    for r in returns[1:]:
        var = lam * var + (1.0 - lam) * (r ** 2)
    return math.sqrt(max(var, 0.0))


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Linear-interpolated percentile of an already-sorted list. pct in [0, 1]."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = pct * (len(sorted_values) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def historical_var(returns: Sequence[float], confidence: float = 0.95) -> float:
    """Historical Value-at-Risk as a positive loss fraction.

    The (1 - confidence) lower-tail quantile of the empirical return
    distribution; positive means an expected loss of that fraction.
    """
    returns = _clean(returns)
    if len(returns) < 2:
        return 0.0
    sorted_returns = sorted(returns)
    quantile = _percentile(sorted_returns, 1.0 - confidence)
    return max(-quantile, 0.0)


def conditional_var(returns: Sequence[float], confidence: float = 0.95) -> float:
    """Conditional VaR / Expected Shortfall: mean loss in the worst tail.

    Uses a count-based tail of the worst ``ceil((1-confidence) * n)`` returns
    (standard empirical ES). This averages over a stable tail rather than
    collapsing to a single boundary observation. Returned as a positive loss
    fraction; always >= historical_var.
    """
    returns = _clean(returns)
    n = len(returns)
    if n < 2:
        return 0.0
    sorted_returns = sorted(returns)
    tail_count = max(1, math.ceil((1.0 - confidence) * n))
    tail = sorted_returns[:tail_count]
    return max(-(math.fsum(tail) / len(tail)), 0.0)


def parametric_var(returns: Sequence[float], confidence: float = 0.95) -> float:
    """Gaussian (variance-covariance) VaR as a positive loss fraction."""
    returns = _clean(returns)
    if len(returns) < 2:
        return 0.0
    z = _normal_quantile(1.0 - confidence)  # negative for tail < 0.5
    var = -(mean(returns) + z * stdev(returns))
    return max(var, 0.0)


def hit_rate(returns: Sequence[float]) -> float:
    """Fraction of non-zero periods that were positive."""
    returns = [r for r in _clean(returns) if r != 0.0]
    if not returns:
        return 0.0
    wins = sum(1 for r in returns if r > 0.0)
    return wins / len(returns)


def gain_to_pain(returns: Sequence[float]) -> float:
    """Sum of returns divided by the absolute sum of losing returns."""
    returns = _clean(returns)
    losses = math.fsum(-r for r in returns if r < 0.0)
    if losses <= 0.0:
        return 0.0
    return math.fsum(returns) / losses


def _normal_quantile(p: float) -> float:
    """Inverse standard-normal CDF (Acklam's rational approximation).

    Accurate to ~1e-9, good enough for parametric VaR without scipy.
    """
    if p <= 0.0:
        return -math.inf
    if p >= 1.0:
        return math.inf

    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00)

    p_low = 0.02425
    p_high = 1.0 - p_low

    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
               (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
