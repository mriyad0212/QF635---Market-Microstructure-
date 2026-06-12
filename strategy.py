"""
Team strategy — Moving Average Crossover.

Faithful port of the course week_07/strategy_ma.py adapted to this project's
import paths. Uses the TradingEngine callback interface:

    strategy.set_trading_engine(engine)   called once at startup
    strategy.on_orderbook(venue_book)     called on every order book update
    strategy.on_agg_trade(trade)          no-op for this strategy
    strategy.on_execution(order_event)    clears the pending-order flag on fill

Signal logic (from course):
    - collect mid-price history per symbol in a rolling window
    - compute short SMA and long SMA each bar
    - short MA > long MA  → target LONG  (enter at +trade_quantity)
    - short MA < long MA  → target SHORT (enter at -trade_quantity)
    - edge-triggered: act only when the signal changes, not every bar

Multi-symbol native: on_orderbook carries the symbol in the OrderBook; each
symbol keeps its own MA window and signal state.

Tuning: SHORT_WINDOW, LONG_WINDOW, TRADE_QUANTITY as constructor kwargs.
"""

from __future__ import annotations

import logging
import time
from collections import deque

from backtest.common.interface_book import VenueOrderBook
from backtest.common.interface_order import OrderEvent, Side
from backtest.common.interface_trade import AggTrade


class Strategy:

    def __init__(
        self,
        name: str = "MovingAverageCrossover",
        short_window: int = 10,
        long_window: int = 30,
        trade_quantity: float = 0.001,
        trade_on_first_signal: bool = True,
        log_interval_seconds: float = 1.0,
    ) -> None:
        if short_window <= 0:
            raise ValueError("short_window must be positive")
        if long_window <= short_window:
            raise ValueError("long_window must be larger than short_window")
        if trade_quantity <= 0:
            raise ValueError("trade_quantity must be positive")

        self.name = name
        self.short_window = short_window
        self.long_window = long_window
        self.trade_quantity = trade_quantity
        self.trade_on_first_signal = trade_on_first_signal
        self.log_interval_seconds = log_interval_seconds

        self.trading_engine = None

        # Per-symbol state
        self.mid_prices: dict[str, deque[float]] = {}
        self.last_signal: dict[str, int] = {}
        self.has_pending_order: dict[str, bool] = {}
        self.last_log_time: dict[str, float] = {}
        self.last_best_bid: dict[str, float] = {}
        self.last_best_ask: dict[str, float] = {}

    def set_trading_engine(self, trading_engine) -> None:
        self.trading_engine = trading_engine

    # ── Callbacks ─────────────────────────────────────────────────────────────

    def on_orderbook(self, venue_order_book: VenueOrderBook) -> None:
        if self.trading_engine is None:
            return

        book = venue_order_book.get_book()
        symbol = book.contract_name
        mid_price = (book.get_best_bid() + book.get_best_ask()) / 2.0
        self.last_best_bid[symbol] = book.get_best_bid()
        self.last_best_ask[symbol] = book.get_best_ask()

        if symbol not in self.mid_prices:
            self.mid_prices[symbol] = deque(maxlen=self.long_window)

        prices = self.mid_prices[symbol]
        prices.append(mid_price)

        if len(prices) < self.long_window:
            self.trading_engine.update_strategy_analytics({
                "symbol":    symbol,
                "window":    f"{len(prices)}/{self.long_window}",
                "mid_price": mid_price,
                "signal":    "WARMING_UP",
            })
            self._log_waiting_for_window(symbol, len(prices))
            return

        short_ma = self._calculate_average(list(prices)[-self.short_window:])
        long_ma  = self._calculate_average(prices)
        signal   = self._get_signal(short_ma, long_ma)

        previous_signal  = self.last_signal.get(symbol)
        current_position = self.trading_engine.get_position(symbol)
        target_position  = signal * self.trade_quantity

        self.trading_engine.update_strategy_analytics({
            "symbol":           symbol,
            "mid_price":        mid_price,
            "short_ma":         short_ma,
            "long_ma":          long_ma,
            "signal":           self._format_signal(signal),
            "current_position": current_position,
            "target_position":  target_position,
        })

        if previous_signal is None:
            self.last_signal[symbol] = signal
            if not self.trade_on_first_signal:
                return
            # fall through to trade to the initial signal

        elif signal == 0 or signal == previous_signal:
            return   # no change — hold

        self.last_signal[symbol] = signal
        self._trade_to_signal(symbol, signal, short_ma, long_ma, mid_price)

    def on_agg_trade(self, trade: AggTrade) -> None:
        pass

    def on_execution(self, order_event: OrderEvent) -> None:
        terminal_statuses = {"FILLED", "CANCELED", "FAILED", "EXPIRED", "EXPIRED_IN_MATCH"}
        if order_event.status.name in terminal_statuses:
            self.has_pending_order[order_event.contract_name] = False

    # ── Signal execution ──────────────────────────────────────────────────────

    def _trade_to_signal(
        self,
        symbol: str,
        signal: int,
        short_ma: float,
        long_ma: float,
        mid_price: float,
    ) -> None:
        if self.trading_engine is None:
            return

        if self.has_pending_order.get(symbol, False):
            logging.info("[%s] signal ignored while order is pending | %s", self.name, symbol)
            return

        target_position  = signal * self.trade_quantity
        current_position = self.trading_engine.get_position(symbol)
        order_quantity   = target_position - current_position

        if abs(order_quantity) < 1e-9:
            return

        side     = Side.BUY if order_quantity > 0 else Side.SELL
        quantity = abs(order_quantity)

        logging.info(
            "[%s] SIGNAL %s | %s mid=%.2f short_ma=%.2f long_ma=%.2f "
            "current_position=%.6f target_position=%.6f",
            self.name,
            "LONG" if signal > 0 else "SHORT",
            symbol, mid_price, short_ma, long_ma,
            current_position, target_position,
        )

        # Post GTX (post-only maker) limit at best bid for BUY or best ask for SELL.
        # Risk management exits (MDD halt, SL, emergency flatten) use market orders
        # at the engine level — this path covers only signal-driven entries.
        limit_price = (
            self.last_best_bid.get(symbol, mid_price)
            if side == Side.BUY
            else self.last_best_ask.get(symbol, mid_price)
        )

        self.has_pending_order[symbol] = True
        order_sent = self.trading_engine.place_limit_order(
            symbol=symbol, side=side, quantity=quantity,
            price=limit_price, post_only=True,
        )
        if not order_sent:
            self.has_pending_order[symbol] = False

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _get_signal(self, short_ma: float, long_ma: float) -> int:
        if short_ma > long_ma:
            return 1
        if short_ma < long_ma:
            return -1
        return 0

    def _calculate_average(self, values) -> float:
        return sum(values) / len(values)

    def _format_signal(self, signal: int) -> str:
        if signal > 0:
            return "LONG"
        if signal < 0:
            return "SHORT"
        return "FLAT"

    def _log_waiting_for_window(self, symbol: str, current_size: int) -> None:
        now = time.time()
        if now - self.last_log_time.get(symbol, 0.0) < self.log_interval_seconds:
            return
        self.last_log_time[symbol] = now
        logging.info(
            "[%s] Waiting for MA window | %s %s/%s",
            self.name, symbol, current_size, self.long_window,
        )
