"""Backtesting package with reusable runners and reporting helpers."""

from backtester.config import BacktestConfig
from backtester.runner import run_single_backtest, run_strategy_suite

__all__ = ["BacktestConfig", "run_single_backtest", "run_strategy_suite"]
