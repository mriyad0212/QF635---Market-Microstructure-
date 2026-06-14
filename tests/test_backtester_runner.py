import pandas as pd

from backtester.config import BacktestConfig
from backtester.runner import run_single_backtest


def test_backtester_runner_returns_normalized_result():
    market_data = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=80, freq="s"),
            "BTCUSDT": [100.0 + i * 0.01 for i in range(80)],
        }
    )
    config = BacktestConfig(quantity=0.001, max_notional=1_000.0)

    result = run_single_backtest("microprice_imbalance", market_data, config)

    assert result.strategy_name == "microprice_imbalance"
    assert isinstance(result.final_equity, float)
    assert result.n_fills >= 0
    assert "strategy" in result.as_row()
