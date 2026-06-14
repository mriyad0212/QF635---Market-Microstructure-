"""
White's Reality Check — is the best strategy genuinely good, or just the luckiest?

When you compare several strategies and keep the best, its performance is biased
upward by the search itself (data snooping). White's Reality Check (White, 2000)
corrects for this: under the null that *no* strategy beats the benchmark, it
bootstraps the distribution of the best strategy's mean performance and reports a
p-value for the observed best. Here the benchmark is "do not trade" (zero return),
so a small p-value would mean the best strategy's edge survives the multiplicity
correction; a large p-value means it is plausibly luck.

This operates on the engines' event-driven equity curves, which differ in length
per strategy, by resampling each onto a common normalized-time grid before taking
returns — so the strategies are compared over the same span. Pure NumPy, seeded.
"""

from __future__ import annotations

import numpy as np


def _resample_returns(equity, grid: int) -> np.ndarray:
    """Resample one equity curve onto `grid` evenly-spaced points, then take
    simple returns. Non-finite points are dropped first."""
    values = np.asarray([e for e in equity if np.isfinite(e)], dtype=float)
    if values.size < 2:
        return np.zeros(max(grid - 1, 1))
    x_old = np.linspace(0.0, 1.0, values.size)
    x_new = np.linspace(0.0, 1.0, grid)
    resampled = np.interp(x_new, x_old, values)
    prev = resampled[:-1]
    return np.where(prev != 0.0, resampled[1:] / prev - 1.0, 0.0)


def _moving_block_indices(n: int, block: int, rng: np.random.Generator) -> np.ndarray:
    """Moving-block bootstrap resample of indices [0, n) (preserves short-range
    dependence, which matters for serially-correlated return series)."""
    out: list[int] = []
    while len(out) < n:
        start = int(rng.integers(0, max(1, n - block + 1)))
        out.extend(range(start, min(start + block, n)))
    return np.array(out[:n])


def reality_check(
    equity_by_strategy: dict[str, list[float]],
    n_bootstrap: int = 2000,
    block_size: int = 20,
    grid: int = 250,
    seed: int = 7,
) -> dict:
    """Run White's Reality Check over a set of strategy equity curves.

    Returns the best strategy (by mean resampled return), the test statistic
    ``sqrt(n) * max_k mean(f_k)``, and the data-snooping-adjusted p-value.
    """
    names = list(equity_by_strategy)
    if not names:
        return {"best_strategy": None, "best_mean": 0.0, "test_stat": 0.0,
                "p_value": 1.0, "n_strategies": 0, "n_obs": 0, "significant": False}

    matrix = np.column_stack([_resample_returns(equity_by_strategy[k], grid) for k in names])
    n_obs = matrix.shape[0]
    strategy_mean = matrix.mean(axis=0)
    best_index = int(strategy_mean.argmax())
    test_stat = float(np.sqrt(n_obs) * strategy_mean.max())

    # Recenter each strategy under H0 (no outperformance) and bootstrap the max.
    centered = matrix - strategy_mean
    rng = np.random.default_rng(seed)
    block = max(1, min(block_size, n_obs))
    boot = np.empty(n_bootstrap)
    for b in range(n_bootstrap):
        idx = _moving_block_indices(n_obs, block, rng)
        boot[b] = np.sqrt(n_obs) * centered[idx, :].mean(axis=0).max()

    p_value = float(np.mean(boot >= test_stat))
    return {
        "best_strategy": names[best_index],
        "best_mean": float(strategy_mean[best_index]),
        "test_stat": test_stat,
        "p_value": p_value,
        "n_strategies": len(names),
        "n_obs": int(n_obs),
        "significant": p_value < 0.05,
    }
