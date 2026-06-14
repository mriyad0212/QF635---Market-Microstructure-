"""Command-line interface for strategy backtests."""

from __future__ import annotations

import argparse

import pandas as pd

from analytics.calc_signal_information_content import (
    add_forward_returns,
    calculate_information_content,
)
from analytics.reality_check import reality_check
from backtester.config import BacktestConfig
from backtester.runner import BacktestResult, IC_HORIZONS, run_strategy_suite
from engine.logging_config import setup_logging
from strategies.strategy import available_strategies


def parse_args() -> argparse.Namespace:
    strategy_choices = ["all"] + available_strategies()
    parser = argparse.ArgumentParser(description="Backtest microstructure strategies.")
    parser.add_argument("--strategy", choices=strategy_choices, default="all")
    parser.add_argument("--quantity", type=float, default=0.001)
    parser.add_argument("--max-position", type=float, default=None)
    parser.add_argument("--spread-bps", type=float, default=2.0)
    parser.add_argument("--max-spread-bps", type=float, default=None)
    parser.add_argument("--maker-offset-bps", type=float, default=0.0)
    parser.add_argument("--stop-loss-bps", type=float, default=15.0)
    parser.add_argument("--neutral-market-exit", action="store_true")
    parser.add_argument("--depth-levels", type=int, default=5)
    parser.add_argument("--disable-synthetic-imbalance", action="store_true")
    parser.add_argument("--imbalance-alpha", type=float, default=0.30)
    parser.add_argument("--imbalance-scale-bps", type=float, default=1.5)
    parser.add_argument("--show-fills", action="store_true")
    return parser.parse_args()


def build_config(args: argparse.Namespace) -> BacktestConfig:
    return BacktestConfig(
        quantity=args.quantity,
        max_position=args.max_position,
        spread_bps=args.spread_bps,
        max_spread_bps=args.max_spread_bps,
        maker_offset_bps=args.maker_offset_bps,
        stop_loss_bps=args.stop_loss_bps,
        neutral_market_exit=args.neutral_market_exit,
        depth_levels=args.depth_levels,
        synthetic_imbalance=not args.disable_synthetic_imbalance,
        imbalance_alpha=args.imbalance_alpha,
        imbalance_scale_bps=args.imbalance_scale_bps,
    )


def print_strategy_report(result: BacktestResult, show_fills: bool) -> None:
    sep = "=" * 72
    print()
    print(sep)
    print(f"  Backtest - {result.strategy_name} - BTCUSDT 1-minute")
    print(sep)
    print(f"  final_equity        = {result.final_equity:.2f}")
    print(f"  total_pnl           = {result.total_pnl:.4f}")
    print(f"  realized_pnl        = {result.realized_pnl:.4f}")
    print(f"  unrealized_pnl      = {result.unrealized_pnl:.4f}")
    print(f"  n_fills             = {result.n_fills}")
    print(f"  sharpe              = {result.sharpe:.4f}")
    print(f"  max_drawdown        = {result.max_drawdown_pct * 100:.4f}%")

    print()
    print("  Strategy Config")
    print("-" * 72)
    for key, value in sorted(result.strategy.config_dict().items()):
        print(f"  {key:<28} {value}")

    print_signal_information_content(result)
    if show_fills:
        print_recent_fills(result)


def print_signal_information_content(result: BacktestResult) -> None:
    signal_history = pd.DataFrame(result.strategy.get_signal_history())
    if signal_history.empty:
        return

    ic_df = signal_history[["mid_price", "signal"]].rename(
        columns={"mid_price": "close"}
    )
    ic_df = add_forward_returns(ic_df, horizons=IC_HORIZONS)
    ic_table = calculate_information_content(ic_df, "signal", horizons=IC_HORIZONS)
    ic_table["horizon"] = [f"{horizon}m" for horizon in IC_HORIZONS]

    print()
    print("  Signal Information Content")
    print("-" * 72)
    pd.set_option("display.float_format", "{:+.4f}".format)
    print(
        ic_table[
            ["horizon", "n", "pearson_ic", "rank_ic", "t_stat", "hit_rate"]
        ].to_string(index=False)
    )
    pd.reset_option("display.float_format")


def print_recent_fills(result: BacktestResult) -> None:
    fills = pd.DataFrame(
        [
            order
            for order in result.engine.get_order_history()
            if order.get("execution_type") == "TRADE"
        ]
    )
    if fills.empty:
        return

    print()
    print("  Last 10 fills")
    print("-" * 72)
    columns = ["symbol", "side", "average_filled_price", "filled_quantity"]
    available = [column for column in columns if column in fills.columns]
    print(fills[available].tail(10).to_string(index=False))


def print_summary(results: list[BacktestResult]) -> None:
    summary = pd.DataFrame([result.as_row() for result in results])
    print()
    print("=" * 72)
    print("  Strategy Comparison")
    print("=" * 72)
    pd.set_option("display.float_format", "{:+.4f}".format)
    print(summary.to_string(index=False))
    pd.reset_option("display.float_format")

    # White's Reality Check: is the best strategy genuinely good, or the luckiest?
    equity_by_strategy = {r.strategy_name: r.engine.risk_manager.get_equity_curve()
                          for r in results}
    rc = reality_check(equity_by_strategy)
    verdict = "SIGNIFICANT" if rc["significant"] else "not significant (may be luck)"
    print()
    print("  White's Reality Check (data-snooping adjusted)")
    print("-" * 72)
    print(f"  best strategy = {rc['best_strategy']}  |  p-value = {rc['p_value']:.4f}"
          f"  |  {verdict}")


def main() -> None:
    args = parse_args()
    setup_logging("WARNING")
    config = build_config(args)
    strategy_names = available_strategies() if args.strategy == "all" else [args.strategy]
    print(f"Loaded data from {config.data_file}.")

    results = run_strategy_suite(strategy_names=strategy_names, config=config)
    for result in results:
        print_strategy_report(result, show_fills=args.show_fills)

    if len(results) > 1:
        print_summary(results)


if __name__ == "__main__":
    main()
