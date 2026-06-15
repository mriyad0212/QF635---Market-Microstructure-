"""Reusable backtest runner.

This module is the research equivalent of the live trading runner: construct a
gateway, construct an order manager, attach a strategy, replay market data, and
return normalized results. Keeping this separate from the CLI keeps the
gateway/executor concerns clean and makes unit tests straightforward.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from analytics.metrics import max_drawdown
from backtest.simulated_gateway import SimulatedGateway
from backtest.simulator_order_manager import SimulatorOrderManager
from backtest.trading_engine_backtest import TradingEngine
from backtester.config import BacktestConfig
from strategies.strategy import BaseMicrostructureStrategy, available_strategies, create_strategy


IC_HORIZONS = [1, 5, 10, 30, 60]

STRATEGY_PRESETS: dict[str, dict[str, Any]] = {
    "microprice_imbalance": {
        "entry_threshold": 0.20,
        "exit_threshold": 0.06,
        "microprice_threshold_bps": 0.02,
        "ewma_alpha": 0.35,
        "max_spread_bps": 4.0,
        "min_trade_interval_seconds": 1.0,
    },
    "liquidity_mean_reversion": {
        "lookback": 45,
        "entry_z": 1.35,
        "exit_z": 0.30,
        "imbalance_confirmation": 0.20,
        "max_spread_bps": 4.0,
        "min_trade_interval_seconds": 1.0,
    },
    "flow_momentum": {
        "momentum_window": 20,
        "entry_score": 0.35,
        "exit_score": 0.10,
        "return_scale_bps": 1.0,
        "max_spread_bps": 4.0,
        "min_trade_interval_seconds": 1.0,
    },
}


@dataclass
class BacktestResult:
    strategy_name: str
    strategy: BaseMicrostructureStrategy
    engine: TradingEngine
    final_equity: float
    total_pnl: float
    realized_pnl: float
    unrealized_pnl: float
    n_fills: int
    sharpe: float
    max_drawdown_pct: float
    total_fees: float = 0.0

    def as_row(self) -> dict[str, float | int | str]:
        return {
            "strategy": self.strategy_name,
            "final_equity": self.final_equity,
            "total_pnl": self.total_pnl,
            "n_fills": self.n_fills,
            "sharpe": self.sharpe,
            "max_drawdown_pct": self.max_drawdown_pct,
            "total_fees": self.total_fees,
        }


def load_market_data(config: BacktestConfig) -> pd.DataFrame:
    data_file = Path(config.data_file)
    if not data_file.exists():
        raise FileNotFoundError(f"Backtest data file not found: {data_file}")

    df = pd.read_csv(data_file)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df[["timestamp", config.symbol]].dropna().reset_index(drop=True)


def build_strategy_kwargs(strategy_name: str, config: BacktestConfig) -> dict[str, Any]:
    kwargs = dict(STRATEGY_PRESETS.get(strategy_name, {}))
    kwargs.update(
        {
            "trade_quantity": config.quantity,
            "max_position": config.max_position or config.quantity,
            "maker_offset_bps": config.maker_offset_bps,
            "stop_loss_bps": config.stop_loss_bps,
            "neutral_exit_uses_market": config.neutral_market_exit,
            # Only the market maker consumes this (fee-aware quote floor);
            # directional configs drop it via the dataclass-field filter.
            "maker_fee_bps": config.maker_fee_bps,
        }
    )
    if config.max_spread_bps is not None:
        kwargs["max_spread_bps"] = config.max_spread_bps
    return kwargs


def compute_sharpe(equity_curve: list[float]) -> float:
    if len(equity_curve) < 2:
        return 0.0
    equity = np.array(equity_curve)
    returns = np.diff(equity) / equity[:-1]
    returns = returns[np.isfinite(returns)]
    if len(returns) == 0:
        return 0.0
    std = returns.std()
    if std == 0.0:
        return 0.0
    return float(returns.mean() / std * math.sqrt(len(returns)))


def run_single_backtest(
    strategy_name: str,
    market_data: pd.DataFrame,
    config: BacktestConfig,
) -> BacktestResult:
    gateway = SimulatedGateway(
        market_data=market_data,
        symbols=[config.symbol],
        spread_bps=config.spread_bps,
        depth_levels=config.depth_levels,
        synthetic_imbalance=config.synthetic_imbalance,
        imbalance_alpha=config.imbalance_alpha,
        imbalance_scale_bps=config.imbalance_scale_bps,
        fill_model=config.fill_model,
    )
    order_manager = SimulatorOrderManager(
        gateway=gateway,
        max_order_notional=config.max_notional,
    )
    strategy = create_strategy(
        strategy_kind=strategy_name,
        **build_strategy_kwargs(strategy_name, config),
    )
    engine = TradingEngine(
        gateway=gateway,
        strategy=strategy,
        order_manager=order_manager,
        initial_capital=config.initial_capital,
        circuit_breaker_pct=config.circuit_breaker_pct,
        maker_fee_bps=config.maker_fee_bps,
        taker_fee_bps=config.taker_fee_bps,
        enable_publish=False,   # headless: no dashboard disk I/O on the hot path
        equity_history=config.equity_history,
    )
    engine.register_callbacks()
    gateway.run_backtest()
    return summarize_result(strategy_name, strategy, engine)


def run_strategy_suite(
    strategy_names: list[str] | None = None,
    config: BacktestConfig | None = None,
) -> list[BacktestResult]:
    config = config or BacktestConfig()
    market_data = load_market_data(config)
    names = strategy_names or available_strategies()
    return [
        run_single_backtest(strategy_name=name, market_data=market_data, config=config)
        for name in names
    ]


def summarize_result(
    strategy_name: str,
    strategy: BaseMicrostructureStrategy,
    engine: TradingEngine,
) -> BacktestResult:
    position_manager = engine.position_manager
    risk_manager = engine.risk_manager
    equity_curve = risk_manager.get_equity_curve()
    fills = [
        order
        for order in engine.get_order_history()
        if order.get("execution_type") == "TRADE"
    ]
    drawdown = max_drawdown(equity_curve) if equity_curve else {"max_drawdown_pct": 0.0}
    return BacktestResult(
        strategy_name=strategy_name,
        strategy=strategy,
        engine=engine,
        final_equity=position_manager.get_equity(),
        total_pnl=position_manager.get_total_pnl(),
        realized_pnl=position_manager.total_realized_pnl,
        unrealized_pnl=position_manager.total_unrealized_pnl,
        n_fills=len(fills),
        sharpe=compute_sharpe(equity_curve),
        max_drawdown_pct=drawdown["max_drawdown_pct"],
        total_fees=position_manager.get_total_fees(),
    )
