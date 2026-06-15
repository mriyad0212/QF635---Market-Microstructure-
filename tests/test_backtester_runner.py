import pandas as pd

from backtester.config import BacktestConfig
from backtester.runner import run_single_backtest


def _ramp(n: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=n, freq="s"),
            "BTCUSDT": [100.0 + i * 0.01 for i in range(n)],
        }
    )


def test_backtester_runner_returns_normalized_result():
    config = BacktestConfig(quantity=0.001, max_notional=1_000.0)

    result = run_single_backtest("microprice_imbalance", _ramp(80), config)

    assert result.strategy_name == "microprice_imbalance"
    assert isinstance(result.final_equity, float)
    assert result.n_fills >= 0
    assert "strategy" in result.as_row()


def test_equity_history_override_retains_full_curve():
    # A bounded deque truncates a long replay to its tail window, so the curve starts
    # mid-run with P&L already accrued; the report backtests set a generous
    # equity_history so the curve starts at the initial capital and Sharpe/drawdown/VaR
    # are computed over the whole replay. The engine samples equity per tick AND per
    # fill, so the sample count exceeds the row count: equity_history must be set well
    # above the row count, not merely equal to it.
    n = 600
    initial = 10_000.0
    data = _ramp(n)
    # A cap below the true sample count: the earliest points are dropped, so the
    # retained curve no longer starts at the initial capital.
    truncated = run_single_backtest(
        "inventory_market_maker", data,
        BacktestConfig(quantity=0.001, max_notional=1_000.0,
                       initial_capital=initial, equity_history=50),
    )
    full = run_single_backtest(
        "inventory_market_maker", data,
        BacktestConfig(quantity=0.001, max_notional=1_000.0,
                       initial_capital=initial, equity_history=n * 8 + 1_000),
    )

    trunc_curve = truncated.engine.risk_manager.get_equity_curve()
    full_curve = full.engine.risk_manager.get_equity_curve()

    # Generous retention keeps the whole replay: it starts at the initial capital and
    # is strictly longer than the truncated tail.
    assert len(trunc_curve) <= 50
    assert len(full_curve) > len(trunc_curve)
    assert full_curve[0] == initial
    # Same deterministic replay, so both end at the same final equity.
    assert full_curve[-1] == trunc_curve[-1]
