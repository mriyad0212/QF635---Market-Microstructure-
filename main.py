"""
QF635 entrypoint. Run the SAME strategy/risk/engine stack against either a local
random demo simulator or the live Binance USD-M exchange:

    python main.py                 # demo mode (default) -- random local prices, no API keys
    python main.py --mode demo     # explicit demo
    python main.py --mode live     # LIVE exchange data + execution (needs API keys)

Switching the data source is a single flag. Demo mode drives the dashboard from a
random simulated order-book feed (safe for localhost / presentation); live mode
connects the real market-data feed and execution gateway via live_trading.runner.
Any extra flags after --mode are passed through to the demo simulator, e.g.:

    python main.py --mode demo --symbols BTCUSDT,ETHUSDT --seed 7 --interval-seconds 0.5

Live configuration (symbol, leverage, fees, risk limits, credentials) is read from
live_trading/config.py + the vault credentials file; see README.md (Getting Started).
"""

from __future__ import annotations

import argparse
import sys


def main() -> None:
    parser = argparse.ArgumentParser(
        description="QF635 market-making stack (demo or live).",
    )
    parser.add_argument(
        "--mode", choices=["demo", "live"], default="demo",
        help="demo = local random simulator (default); live = real Binance USD-M data + execution.",
    )
    # Parse only --mode here; forward everything else to the chosen runner so the
    # demo keeps its full CLI surface (symbols, seed, fees, risk limits, ...).
    args, passthrough = parser.parse_known_args()

    if args.mode == "live":
        if passthrough:
            print(f"[main] note: live mode ignores extra args {passthrough}; "
                  f"configure live runs in live_trading/config.py + the vault.")
        from live_trading.runner import run_live_trading
        run_live_trading()
    else:
        from demo.live_price_simulator import run_demo
        run_demo(passthrough)


if __name__ == "__main__":
    main()
