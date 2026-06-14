"""
Realtime presentation simulator for the dashboard.

This is intentionally exchange-agnostic. It exposes the same callback and order
methods as the backtest gateway, then feeds synthetic BTC/ETH/SOL order books
into the shared TradingEngine/Strategy stack. The goal is a safe localhost demo:
observable PnL, orders, risk state, and structured logs without API keys.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from backtest.common.interface_book import OrderBook, PriceLevel, VenueOrderBook
from backtest.common.interface_order import ExecutionType, OrderEvent, OrderStatus, Side
from backtest.common.interface_trade import AggTrade
from backtest.simulator_order_manager import SimulatorOrderManager
from backtest.trading_engine_backtest import TradingEngine
from engine.logging_config import setup_logging
from risk.risk_manager import RiskLimits
from strategies.strategy import available_strategies, create_strategy


STATE_DIR = PROJECT_ROOT / "state"
SYMBOL_STARTS = {
    "BTCUSDT": 100_000.0,
    "ETHUSDT": 3_500.0,
    "SOLUSDT": 160.0,
}
SYMBOL_VOL_BPS = {
    "BTCUSDT": 1.4,
    "ETHUSDT": 2.0,
    "SOLUSDT": 3.2,
}


class LivePriceSimulatorGateway:
    def __init__(
        self,
        symbols: list[str],
        interval_seconds: float = 1.0,
        spread_bps: float = 2.0,
        depth_levels: int = 8,
        base_depth: float = 100.0,
        seed: int | None = None,
    ) -> None:
        self.symbols = [symbol.upper() for symbol in symbols]
        self.interval_seconds = interval_seconds
        self.spread_bps = spread_bps
        self.depth_levels = depth_levels
        self.base_depth = base_depth
        # The demo price path IS random: a correlated geometric random walk
        # (shared "leader" shock + per-symbol idiosyncratic shock + a mild
        # seasonal term). With seed=None we draw fresh OS entropy so every demo
        # run differs; we record the resolved seed so a run can be reproduced by
        # passing --seed <value>.
        if seed is None:
            seed = int(np.random.SeedSequence().entropy % (2 ** 32))
        self.seed = seed
        self.rng = np.random.default_rng(seed)

        self.orderbook_callbacks = []
        self.agg_trade_callbacks = []
        self.execution_callbacks = []
        self.order_books: dict[str, OrderBook] = {}
        self.resting_orders: list[dict] = []
        self.next_order_id = 1
        self.last_order_id: str | None = None
        self.step_index = 0
        self.running = True

        self.mid_prices = {
            symbol: SYMBOL_STARTS.get(symbol, 1_000.0)
            for symbol in self.symbols
        }
        self.imbalance_state = {symbol: 0.0 for symbol in self.symbols}

    def register_orderbook_callback(self, callback) -> None:
        self.orderbook_callbacks.append(callback)

    def register_agg_trade_callback(self, callback) -> None:
        self.agg_trade_callbacks.append(callback)

    def register_execution_callback(self, callback) -> None:
        self.execution_callbacks.append(callback)

    def connect(self) -> None:
        self.run_forever()

    def run_forever(self, max_steps: int | None = None) -> None:
        logging.info(
            "demo simulator started | symbols=%s interval=%.2fs",
            ",".join(self.symbols),
            self.interval_seconds,
        )
        while self.running and (max_steps is None or self.step_index < max_steps):
            started = time.time()
            self.step()
            elapsed = time.time() - started
            time.sleep(max(0.0, self.interval_seconds - elapsed))

        logging.info("demo simulator stopped | steps=%s", self.step_index)

    def stop(self, *_args) -> None:
        self.running = False

    def step(self) -> None:
        self.step_index += 1
        leader_shock = self.rng.normal(0.0, 1.0)

        for symbol in self.symbols:
            previous_mid = self.mid_prices[symbol]
            symbol_vol = SYMBOL_VOL_BPS.get(symbol, 2.0)
            idiosyncratic_shock = self.rng.normal(0.0, 1.0)
            seasonal = 0.35 * math.sin(self.step_index / 18.0)
            return_bps = symbol_vol * (0.45 * leader_shock + 0.55 * idiosyncratic_shock + seasonal)

            next_mid = previous_mid * math.exp(return_bps / 10_000.0)
            self.mid_prices[symbol] = next_mid
            imbalance = self._update_imbalance(symbol, return_bps)
            book = self._build_order_book(symbol, next_mid, imbalance)
            self.order_books[symbol] = book

            self._check_resting_orders(symbol)
            venue_book = VenueOrderBook("SIM-DEMO", book)
            for callback in self.orderbook_callbacks:
                callback(venue_book)

            trade = AggTrade(
                contract_name=symbol,
                price=next_mid,
                size=float(abs(self.rng.normal(1.0, 0.30))),
                is_buyer_maker=return_bps < 0,
            )
            for callback in self.agg_trade_callbacks:
                callback(trade)

        if self.step_index % 10 == 0:
            logging.info("demo heartbeat | step=%s prices=%s", self.step_index, self._price_summary())

    def get_order_book(self, symbol: str) -> OrderBook:
        symbol = symbol.upper()
        if symbol not in self.order_books:
            raise KeyError(f"No order book available for {symbol}")
        return self.order_books[symbol]

    def place_market_order(self, symbol: str, side: Side, quantity: float) -> bool:
        symbol = symbol.upper()
        book = self.get_order_book(symbol)
        fill_price = book.get_best_ask() if side == Side.BUY else book.get_best_bid()
        order_id = self._next_order_id()
        self.last_order_id = order_id
        self._emit_order_event(symbol, order_id, side, 0.0, 0.0, ExecutionType.NEW, OrderStatus.NEW, "MARKET")
        self._emit_order_event(
            symbol,
            order_id,
            side,
            fill_price,
            quantity,
            ExecutionType.TRADE,
            OrderStatus.FILLED,
            "MARKET",
        )
        logging.info("demo market fill | %s %s %.6f @ %.2f", symbol, side.name, quantity, fill_price)
        return True

    def place_limit_order(
        self,
        symbol: str,
        side: Side,
        price: float,
        quantity: float,
        post_only: bool = True,
    ) -> bool:
        symbol = symbol.upper()
        book = self.get_order_book(symbol)
        is_marketable = (
            (side == Side.BUY and book.get_best_ask() <= price)
            or (side == Side.SELL and book.get_best_bid() >= price)
        )
        if post_only and is_marketable:
            logging.warning("demo post-only reject | %s %s %.6f @ %.2f", symbol, side.name, quantity, price)
            return False
        if is_marketable:
            return self.place_market_order(symbol, side, quantity)

        order_id = self._next_order_id()
        self.last_order_id = order_id
        self._emit_order_event(symbol, order_id, side, 0.0, 0.0, ExecutionType.NEW, OrderStatus.NEW, "LIMIT")
        self.resting_orders.append(
            {
                "order_id": order_id,
                "symbol": symbol,
                "side": side,
                "price": price,
                "quantity": quantity,
            }
        )
        logging.info("demo limit queued | %s %s %.6f @ %.2f", symbol, side.name, quantity, price)
        return True

    def cancel_limit_order(self, order_id: str) -> bool:
        for order in list(self.resting_orders):
            if order["order_id"] == order_id:
                self.resting_orders.remove(order)
                self._emit_order_event(
                    order["symbol"],
                    order_id,
                    order["side"],
                    0.0,
                    0.0,
                    ExecutionType.CANCELED,
                    OrderStatus.CANCELED,
                    "LIMIT",
                )
                return True
        return False

    def _check_resting_orders(self, symbol: str) -> None:
        book = self.order_books[symbol]
        best_ask = book.get_best_ask()
        best_bid = book.get_best_bid()
        filled = [
            order
            for order in self.resting_orders
            if order["symbol"] == symbol
            and (
                (order["side"] == Side.BUY and best_ask <= order["price"])
                or (order["side"] == Side.SELL and best_bid >= order["price"])
            )
        ]
        for order in filled:
            self.resting_orders.remove(order)
            self._emit_order_event(
                order["symbol"],
                order["order_id"],
                order["side"],
                order["price"],
                order["quantity"],
                ExecutionType.TRADE,
                OrderStatus.FILLED,
                "LIMIT",
            )
            logging.info(
                "demo limit fill | %s %s %.6f @ %.2f",
                order["symbol"],
                order["side"].name,
                order["quantity"],
                order["price"],
            )

    def _update_imbalance(self, symbol: str, return_bps: float) -> float:
        raw = math.tanh(return_bps / 2.0)
        smoothed = 0.35 * raw + 0.65 * self.imbalance_state[symbol]
        smoothed = max(-0.80, min(0.80, smoothed))
        self.imbalance_state[symbol] = smoothed
        return smoothed

    def _build_order_book(self, symbol: str, mid_price: float, imbalance: float) -> OrderBook:
        half_spread = mid_price * self.spread_bps / 10_000.0 / 2.0
        level_gap = max(half_spread, mid_price * 0.5 / 10_000.0)
        bids = []
        asks = []
        for level in range(self.depth_levels):
            decay = 1.0 / (1.0 + level)
            bids.append(
                PriceLevel(
                    price=mid_price - half_spread - level * level_gap,
                    size=max(self.base_depth * (1.0 + imbalance) * decay, 1e-9),
                )
            )
            asks.append(
                PriceLevel(
                    price=mid_price + half_spread + level * level_gap,
                    size=max(self.base_depth * (1.0 - imbalance) * decay, 1e-9),
                )
            )
        return OrderBook(
            timestamp=int(time.time() * 1000),
            contract_name=symbol,
            bids=bids,
            asks=asks,
        )

    def _emit_order_event(self, symbol, order_id, side, price, quantity, execution_type, status, order_type) -> None:
        event = OrderEvent(
            contract_name=symbol,
            order_id=order_id,
            execution_type=execution_type,
            status=status,
            client_id=order_id,
        )
        event.side = side
        event.last_filled_time = datetime.now()
        event.last_filled_price = price
        event.last_filled_quantity = quantity
        event.order_type = order_type
        for callback in self.execution_callbacks:
            callback(event)

    def _next_order_id(self) -> str:
        order_id = f"demo_{self.next_order_id:06d}"
        self.next_order_id += 1
        return order_id

    def _price_summary(self) -> dict[str, float]:
        return {symbol: round(price, 2) for symbol, price in self.mid_prices.items()}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the QF635 live dashboard simulator.")
    parser.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    # Random by default: omit --seed for a fresh price path each run; pass an
    # integer to reproduce a specific run (the resolved seed is logged at start).
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--strategy", choices=available_strategies(), default="inventory_market_maker")
    parser.add_argument("--quantity", type=float, default=0.01)
    parser.add_argument("--max-position", type=float, default=0.05)
    parser.add_argument("--initial-capital", type=float, default=100_000.0)
    parser.add_argument("--max-notional", type=float, default=50_000.0)
    parser.add_argument("--interval-seconds", type=float, default=1.0)
    parser.add_argument("--max-steps", type=int, default=0)
    parser.add_argument("--spread-bps", type=float, default=2.0)
    # Portfolio risk limits surfaced on the dashboard (0 disables a limit).
    parser.add_argument("--max-gross-leverage", type=float, default=3.0)
    parser.add_argument("--max-gross-notional", type=float, default=250_000.0)
    parser.add_argument("--max-drawdown-pct", type=float, default=0.10)
    parser.add_argument("--max-feed-age", type=float, default=5.0)
    parser.add_argument("--maker-fee-bps", type=float, default=2.0)
    parser.add_argument("--taker-fee-bps", type=float, default=5.0)
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args(argv)


def run_demo(argv: list[str] | None = None) -> None:
    """Build and run the simulated demo stack. Importable so main.py can dispatch."""
    args = parse_args(argv)
    setup_logging(args.log_level)

    symbols = [symbol.strip().upper() for symbol in args.symbols.split(",") if symbol.strip()]
    dashboard_file = STATE_DIR / "dashboard_state.json"
    kill_switch_file = STATE_DIR / "kill_switch_state.json"
    exit_program_file = STATE_DIR / "exit_program_state.json"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    kill_switch_file.write_text(
        json.dumps(
            {
                "active": False,
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    exit_program_file.write_text(
        json.dumps(
            {
                "active": False,
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    gateway = LivePriceSimulatorGateway(
        symbols=symbols,
        interval_seconds=args.interval_seconds,
        spread_bps=args.spread_bps,
        seed=args.seed,
    )
    logging.warning("demo price path is RANDOM | seed=%s (pass --seed %s to reproduce this run)",
                    gateway.seed, gateway.seed)
    order_manager = SimulatorOrderManager(gateway=gateway, max_order_notional=args.max_notional)

    if args.strategy == "inventory_market_maker":
        strategy = create_strategy(
            strategy_kind=args.strategy,
            trade_quantity=args.quantity,
            max_position=args.max_position,
            max_spread_bps=max(args.spread_bps * 3.0, 6.0),
            requote_interval_seconds=max(args.interval_seconds, 0.5),
            # Fee-aware quote floor: never post inside the maker fee.
            maker_fee_bps=args.maker_fee_bps,
        )
    else:
        strategy = create_strategy(
            strategy_kind=args.strategy,
            trade_quantity=args.quantity,
            max_position=args.quantity,
            max_spread_bps=max(args.spread_bps * 3.0, 6.0),
            stop_loss_bps=25.0,
            min_trade_interval_seconds=max(args.interval_seconds, 1.0),
        )

    # Portfolio-level risk limits (separate from the strategy's own inventory cap).
    risk_limits = RiskLimits(
        max_gross_leverage=args.max_gross_leverage or None,
        max_gross_notional=args.max_gross_notional or None,
        max_drawdown_pct=args.max_drawdown_pct or None,
    )

    engine = TradingEngine(
        gateway=gateway,
        strategy=strategy,
        order_manager=order_manager,
        initial_capital=args.initial_capital,
        dashboard_file=dashboard_file,
        kill_switch_file=kill_switch_file,
        exit_program_file=exit_program_file,
        risk_limits=risk_limits,
        risk_sample_interval=max(args.interval_seconds, 1.0),
        publish_min_interval=0.5,
        max_feed_age_seconds=args.max_feed_age,
        maker_fee_bps=args.maker_fee_bps,
        taker_fee_bps=args.taker_fee_bps,
    )
    engine.register_callbacks()

    signal.signal(signal.SIGTERM, gateway.stop)
    signal.signal(signal.SIGINT, gateway.stop)
    gateway.run_forever(max_steps=args.max_steps or None)
    # Flush the final coalesced frame so the dashboard reflects the last state.
    engine.publish_dashboard_state(force=True)


def main() -> None:
    run_demo()


if __name__ == "__main__":
    main()
