"""
Tick-to-decision latency / throughput benchmark.

Runs the inventory market maker over a stream of synthetic book updates with
dashboard publishing throttled out, so the measured `tick_to_decision` window is
pure compute: mark-to-market + signal/quote construction + order routing. Prints
p50/p99/max latency and throughput, and writes the result to
`state/latency_benchmark.json` for the report charts.

    python tools/latency_benchmark.py --ticks 20000 --symbols BTCUSDT,ETHUSDT,SOLUSDT
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from backtest.simulated_gateway import SimulatedGateway
from backtest.simulator_order_manager import SimulatorOrderManager
from backtest.trading_engine_backtest import TradingEngine
from risk.risk_manager import RiskLimits
from strategies.strategy import create_strategy

STATE_DIR = PROJECT_ROOT / "state"
START_PRICES = {"BTCUSDT": 100_000.0, "ETHUSDT": 3_500.0, "SOLUSDT": 160.0}


def synthetic_prices(symbols: list[str], ticks: int, seed: int = 7) -> pd.DataFrame:
    """A mild multi-asset random walk — enough to exercise the quoting loop."""
    rng = np.random.default_rng(seed)
    data = {"timestamp": pd.RangeIndex(ticks)}
    for symbol in symbols:
        start = START_PRICES.get(symbol, 1_000.0)
        rets = rng.normal(0.0, 0.00015, ticks)
        data[symbol] = start * np.exp(np.cumsum(rets))
    return pd.DataFrame(data)


def run_benchmark(symbols: list[str], ticks: int, strategy_kind: str) -> TradingEngine:
    """Replay synthetic ticks through the engine and return it (latency populated)."""
    market_data = synthetic_prices(symbols, ticks)
    gateway = SimulatedGateway(market_data, symbols=symbols, spread_bps=2.0)
    order_manager = SimulatorOrderManager(gateway=gateway, max_order_notional=1e9)
    strategy = create_strategy(strategy_kind, trade_quantity=0.01, max_position=0.05)
    engine = TradingEngine(
        gateway=gateway,
        strategy=strategy,
        order_manager=order_manager,
        initial_capital=100_000.0,
        risk_limits=RiskLimits(max_gross_leverage=5.0, max_drawdown_pct=0.5),
        # Keep the dashboard write out of the timed path so we measure pure
        # decision latency, not disk I/O.
        publish_min_interval=3_600.0,
        enable_publish=False,
    )
    engine.register_callbacks()
    gateway.run_backtest()
    return engine


def main() -> None:
    parser = argparse.ArgumentParser(description="Tick-to-decision latency benchmark.")
    parser.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    parser.add_argument("--ticks", type=int, default=20_000)
    parser.add_argument("--strategy", default="inventory_market_maker")
    parser.add_argument("--log-level", default="WARNING")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL if args.log_level == "WARNING" else logging.NOTSET)

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    engine = run_benchmark(symbols, args.ticks, args.strategy)
    snapshot = engine.latency.snapshot()
    decision = snapshot["stages"].get("tick_to_decision", {})

    print("=" * 60)
    print(f"  Latency benchmark — {args.strategy} on {len(symbols)} symbol(s)")
    print("=" * 60)
    print(f"  ticks processed     : {snapshot['events']:,}")
    print(f"  throughput          : {snapshot['throughput_per_s']:,.0f} ticks/s")
    print(f"  tick->decision p50  : {decision.get('p50_us', 0.0):,.2f} µs")
    print(f"  tick->decision p99  : {decision.get('p99_us', 0.0):,.2f} µs")
    print(f"  tick->decision max  : {decision.get('max_us', 0.0):,.2f} µs")
    print(f"  tick->decision mean : {decision.get('mean_us', 0.0):,.2f} µs")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    out = {
        "strategy": args.strategy,
        "symbols": symbols,
        "ticks": args.ticks,
        "throughput_per_s": snapshot["throughput_per_s"],
        "tick_to_decision_us": decision,
    }
    (STATE_DIR / "latency_benchmark.json").write_text(json.dumps(out, indent=2))
    print(f"\n  wrote {STATE_DIR / 'latency_benchmark.json'}")


if __name__ == "__main__":
    main()
