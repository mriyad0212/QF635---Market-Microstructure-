"""
MA crossover backtest entry point.

Downloads BTCUSDT 1s data if not present, then replays it through the
SimulatedGateway → BacktestTradingEngine → Strategy pipeline and prints
a structured performance report.

Run:
    python backtest/main_ma_backtest.py
"""

from __future__ import annotations

import logging
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

CURRENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CURRENT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT))

from backtest.simulated_gateway import SimulatedGateway
from backtest.simulator_order_manager import SimulatorOrderManager
from backtest.trading_engine_backtest import TradingEngine
from strategy import Strategy
from analytics.calc_maxdrawdown import max_drawdown
from analytics.calc_signal_information_content import (
    add_forward_returns,
    calculate_information_content,
)


DATA_FILE = CURRENT_DIR / "data" / "btcusdt_1s_30m.csv"

SYMBOL          = "BTCUSDT"
INITIAL_CAPITAL = 10_000.0
MAX_NOTIONAL    = 10_000.0
SHORT_WINDOW    = 10
LONG_WINDOW     = 30
TRADE_QUANTITY  = 0.001
SPREAD_BPS      = 2.0

IC_HORIZONS = [1, 5, 10, 30, 60]


logging.basicConfig(
    format="%(asctime)s [%(levelname)-5.5s] %(message)s",
    level=logging.WARNING,
)


def load_market_data() -> pd.DataFrame:
    if not DATA_FILE.exists():
        print(f"Data file not found: {DATA_FILE}")
        print("Running download_data.py to fetch 30 minutes of 1s BTCUSDT data...")
        import runpy
        runpy.run_path(str(CURRENT_DIR / "download_data.py"), run_name="__main__")

    df = pd.read_csv(DATA_FILE)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df[["timestamp", SYMBOL]].dropna().reset_index(drop=True)


def compute_signal_series(prices: np.ndarray) -> np.ndarray:
    signals = np.zeros(len(prices), dtype=float)
    for i in range(LONG_WINDOW, len(prices)):
        short_ma = prices[i - SHORT_WINDOW:i].mean()
        long_ma  = prices[i - LONG_WINDOW:i].mean()
        if short_ma > long_ma:
            signals[i] = 1.0
        elif short_ma < long_ma:
            signals[i] = -1.0
    return signals


def compute_sharpe(equity_curve: list[float]) -> float:
    if len(equity_curve) < 2:
        return 0.0
    eq = np.array(equity_curve)
    returns = np.diff(eq) / eq[:-1]
    std = returns.std()
    if std == 0.0:
        return 0.0
    return float(returns.mean() / std * math.sqrt(len(returns)))


def print_performance_report(engine: TradingEngine, market_data: pd.DataFrame) -> None:
    pm = engine.position_manager
    rm = engine.risk_manager
    equity_curve = rm.get_equity_curve()
    orders = [o for o in engine.get_order_history()
              if o.get("execution_type") == "TRADE"]

    sep = "=" * 58

    print()
    print(sep)
    print(f"  MA Backtest - {SYMBOL} 1s 30min")
    print(f"  short_window={SHORT_WINDOW}  long_window={LONG_WINDOW}  qty={TRADE_QUANTITY}")
    print(sep)
    print(f"  initial_capital     = {pm.initial_capital:.2f}")
    print(f"  final_equity        = {pm.get_equity():.2f}")
    print(f"  total_pnl           = {pm.get_total_pnl():.4f}")
    print(f"  realized_pnl        = {pm.total_realized_pnl:.4f}")
    print(f"  unrealized_pnl      = {pm.total_unrealized_pnl:.4f}")
    print(f"  n_fills             = {len(orders)}")

    if equity_curve:
        sharpe = compute_sharpe(equity_curve)
        dd = max_drawdown(equity_curve)
        print(f"  sharpe              = {sharpe:.4f}")
        print(f"  max_drawdown        = {dd['max_drawdown_pct']:.4f}%")

    print()
    print("  Signal Information Content (IC)")
    print("-" * 58)

    prices = market_data[SYMBOL].values
    signals = compute_signal_series(prices)
    ic_df = pd.DataFrame({"close": prices, "signal": signals})
    ic_df = add_forward_returns(ic_df, horizons=IC_HORIZONS)
    ic_table = calculate_information_content(ic_df, "signal", horizons=IC_HORIZONS)

    ic_table["horizon"] = [f"{h}s" for h in IC_HORIZONS]

    pd.set_option("display.float_format", "{:+.4f}".format)
    pd.set_option("display.width", 80)
    print(ic_table[["horizon", "n", "pearson_ic", "rank_ic", "t_stat", "hit_rate"]].to_string(index=False))
    pd.reset_option("display.float_format")
    print()

    if orders:
        print("  Last 10 fills")
        print("-" * 58)
        fill_df = pd.DataFrame(orders)
        cols = ["symbol", "side", "average_filled_price", "filled_quantity"]
        available = [c for c in cols if c in fill_df.columns]
        print(fill_df[available].tail(10).to_string(index=False))
        print()


if __name__ == "__main__":
    market_data = load_market_data()
    print(f"Loaded {len(market_data)} bars of {SYMBOL} 1s data.")

    gateway   = SimulatedGateway(
        market_data=market_data,
        symbols=[SYMBOL],
        spread_bps=SPREAD_BPS,
    )
    order_mgr = SimulatorOrderManager(
        gateway=gateway,
        max_order_notional=MAX_NOTIONAL,
    )
    strategy  = Strategy(
        short_window=SHORT_WINDOW,
        long_window=LONG_WINDOW,
        trade_quantity=TRADE_QUANTITY,
    )
    engine    = TradingEngine(
        gateway=gateway,
        strategy=strategy,
        order_manager=order_mgr,
        initial_capital=INITIAL_CAPITAL,
    )

    engine.register_callbacks()
    gateway.run_backtest()

    print_performance_report(engine, market_data)
