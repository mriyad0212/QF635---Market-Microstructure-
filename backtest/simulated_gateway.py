"""
Simulated gateway for event-driven backtesting.

This class exposes the same callback shape that a live trading engine expects:
    - register_orderbook_callback(...)
    - register_agg_trade_callback(...)
    - register_execution_callback(...)
    - get_order_book(symbol)
    - place_market_order(...)
    - place_limit_order(...)    ← resting GTX limits simulated (fill on price cross)
    - cancel_limit_order(...)   ← removes a resting limit and fires CANCELED event

Market data is replayed from a price DataFrame. Market orders are filled
immediately. GTX (post-only) limit orders rest in a queue and are checked each
bar under one of two fill models (BacktestConfig.fill_model):

  "cross" (conservative, default): a resting buy at P fills only when best ask <= P
    (sell when best bid >= P), i.e. the market trades a full spread through the
    quote. This is a worst case that overstates adverse selection.
  "touch" (realistic, used for the headline results): a resting buy fills when the
    mid reaches P (sell when the mid reaches P), i.e. the order at the front of the
    queue is hit. This lets the maker capture the spread it quotes.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime

import pandas as pd

from backtest.common.interface_book import OrderBook, PriceLevel, VenueOrderBook
from backtest.common.interface_order import ExecutionType, OrderEvent, OrderStatus, Side
from backtest.common.interface_trade import AggTrade


class SimulatedGateway:

    def __init__(
        self,
        market_data: pd.DataFrame,
        symbols: list[str],
        exchange_name: str = "SIM",
        spread_bps: float = 2.0,
        depth_levels: int = 5,
        base_depth: float = 100.0,
        synthetic_imbalance: bool = True,
        imbalance_alpha: float = 0.30,
        imbalance_scale_bps: float = 1.5,
        fill_model: str = "cross",
    ) -> None:
        self.market_data: pd.DataFrame = market_data
        self.symbols: list[str] = [symbol.upper() for symbol in symbols]
        self.exchange_name: str = exchange_name
        self.spread_bps: float = spread_bps
        self.depth_levels: int = depth_levels
        self.base_depth: float = base_depth
        self.synthetic_imbalance: bool = synthetic_imbalance
        self.imbalance_alpha: float = imbalance_alpha
        self.imbalance_scale_bps: float = imbalance_scale_bps
        # "cross" = conservative full-spread cross; "touch" = realistic mid-reaches-
        # quote (front-of-queue) maker fill. See BacktestConfig.fill_model.
        self.fill_model: str = fill_model

        self.orderbook_callbacks = []
        self.agg_trade_callbacks = []
        self.execution_callbacks = []

        self.order_books: dict[str, OrderBook] = {}
        self.resting_orders: list[dict] = []   # pending limit orders awaiting fill
        self.current_bar_index: int = -1
        self.current_time = None
        self.next_order_id: int = 1
        # Set after each placement so callers can track/cancel the resting order.
        self.last_order_id: str | None = None
        self.last_mid: dict[str, float] = {}
        self.imbalance_state: dict[str, float] = {}

    def register_orderbook_callback(self, callback) -> None:
        self.orderbook_callbacks.append(callback)

    def register_agg_trade_callback(self, callback) -> None:
        self.agg_trade_callbacks.append(callback)

    def register_execution_callback(self, callback) -> None:
        self.execution_callbacks.append(callback)

    def connect(self) -> None:
        self.run_backtest()

    def run_backtest(self) -> None:
        logging.info("[SimulatedGateway] starting replay | bars=%s", len(self.market_data))

        for bar_index, row in self.market_data.iterrows():
            self.current_bar_index += 1
            self.current_time = row.get("timestamp", bar_index)

            for symbol in self.symbols:
                mid_price = float(row[symbol])
                # Previous mid (before _update_synthetic_imbalance overwrites it) gives
                # the bar's price direction, which we use to sign the synthetic trade.
                prev_mid = self.last_mid.get(symbol)
                synthetic_imbalance = self._update_synthetic_imbalance(symbol, mid_price)
                book = self._build_order_book(
                    symbol=symbol,
                    mid_price=mid_price,
                    timestamp=float(self.current_bar_index),
                    imbalance=synthetic_imbalance,
                )
                self.order_books[symbol] = book
                venue_order_book = VenueOrderBook(self.exchange_name, book)

                # Check resting orders with this bar's prices BEFORE firing callbacks.
                # Orders placed in a previous bar's callback are eligible to fill here.
                self._check_resting_orders(symbol)

                for callback in self.orderbook_callbacks:
                    callback(venue_order_book)

                # Sign the synthetic trade by the bar's price move: an up-tick is an
                # aggressive BUY (is_buyer_maker=False -> is_buy()=True), a down-tick an
                # aggressive SELL. Hardcoding False pinned trade-flow imbalance at +1.0
                # and biased flow-following strategies permanently long.
                trade = AggTrade(
                    contract_name=symbol,
                    price=mid_price,
                    size=1.0,
                    is_buyer_maker=(prev_mid is not None and mid_price < prev_mid),
                )
                for callback in self.agg_trade_callbacks:
                    callback(trade)

        logging.info("[SimulatedGateway] replay finished")

    def step_for_test(self, symbol: str, mid_price: float) -> None:
        """Advance one synthetic book update without running a full replay."""
        symbol = symbol.upper()
        self.current_bar_index += 1
        synthetic_imbalance = self._update_synthetic_imbalance(symbol, mid_price)
        self.order_books[symbol] = self._build_order_book(
            symbol=symbol,
            mid_price=mid_price,
            timestamp=float(self.current_bar_index),
            imbalance=synthetic_imbalance,
        )
        self._check_resting_orders(symbol)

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
        self._emit_order_event(
            symbol=symbol, order_id=order_id, side=side,
            price=0.0, quantity=0.0,
            execution_type=ExecutionType.NEW, status=OrderStatus.NEW,
            order_type="MARKET",
        )
        self._emit_order_event(
            symbol=symbol, order_id=order_id, side=side,
            price=fill_price, quantity=quantity,
            execution_type=ExecutionType.TRADE, status=OrderStatus.FILLED,
            order_type="MARKET",
        )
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
            (side == Side.BUY  and book.get_best_ask() <= price) or
            (side == Side.SELL and book.get_best_bid() >= price)
        )

        if post_only and is_marketable:
            # GTX order would cross the book — Binance rejects it (taker)
            logging.warning(
                "[SimulatedGateway] GTX rejected — would cross book | %s %s @ %.2f",
                symbol, side.name, price,
            )
            return False

        if not post_only and is_marketable:
            # Non-post-only marketable limit: fill immediately as market order
            return self.place_market_order(symbol=symbol, side=side, quantity=quantity)

        # Resting limit: queue for fill on future bars
        order_id = self._next_order_id()
        self.last_order_id = order_id
        self._emit_order_event(
            symbol=symbol, order_id=order_id, side=side,
            price=0.0, quantity=0.0,
            execution_type=ExecutionType.NEW, status=OrderStatus.NEW,
            order_type="LIMIT",
        )
        self.resting_orders.append(dict(
            order_id=order_id, symbol=symbol, side=side,
            price=price, quantity=quantity,
        ))
        logging.info(
            "[SimulatedGateway] LIMIT queued | %s %s @ %.2f qty=%.6f order_id=%s",
            symbol, side.name, price, quantity, order_id,
        )
        return True

    def cancel_limit_order(self, order_id: str) -> bool:
        for order in list(self.resting_orders):
            if order["order_id"] == order_id:
                self.resting_orders.remove(order)
                self._emit_order_event(
                    symbol=order["symbol"], order_id=order_id, side=order["side"],
                    price=0.0, quantity=0.0,
                    execution_type=ExecutionType.CANCELED, status=OrderStatus.CANCELED,
                    order_type="LIMIT",
                )
                return True
        return False

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _check_resting_orders(self, symbol: str) -> None:
        """Fill any resting limit orders whose price has been reached this bar."""
        book = self.order_books.get(symbol)
        if not book:
            return

        best_ask = book.get_best_ask()
        best_bid = book.get_best_bid()
        mid = 0.5 * (best_bid + best_ask)

        if self.fill_model == "touch":
            # Realistic maker fill: the order is hit when the mid reaches its
            # quoted price level (we are at the front of the queue). A resting buy
            # below the mid fills when the mid drops to it; a resting sell above
            # the mid fills when the mid rises to it. This lets the maker capture
            # the spread it quotes, instead of only filling on a full-spread cross.
            def _hit(o) -> bool:
                if o["side"] == Side.BUY:
                    return mid <= o["price"]
                return mid >= o["price"]
        else:
            # Conservative full-spread cross (default): the book must trade a whole
            # spread through the quote before it fills (an adverse, worst-case fill).
            def _hit(o) -> bool:
                if o["side"] == Side.BUY:
                    return best_ask <= o["price"]
                return best_bid >= o["price"]

        filled = [
            o for o in self.resting_orders
            if o["symbol"] == symbol and _hit(o)
        ]
        for order in filled:
            self.resting_orders.remove(order)
            self._emit_order_event(
                symbol=order["symbol"], order_id=order["order_id"], side=order["side"],
                price=order["price"], quantity=order["quantity"],
                execution_type=ExecutionType.TRADE, status=OrderStatus.FILLED,
                order_type="LIMIT",
            )

    def _update_synthetic_imbalance(self, symbol: str, mid_price: float) -> float:
        if not self.synthetic_imbalance:
            self.last_mid[symbol] = mid_price
            self.imbalance_state[symbol] = 0.0
            return 0.0

        previous_mid = self.last_mid.get(symbol)
        self.last_mid[symbol] = mid_price
        if previous_mid is None or previous_mid <= 0:
            self.imbalance_state[symbol] = 0.0
            return 0.0

        return_bps = (mid_price / previous_mid - 1.0) * 10_000.0
        raw_imbalance = math.tanh(return_bps / max(self.imbalance_scale_bps, 0.01))
        previous_imbalance = self.imbalance_state.get(symbol, 0.0)
        imbalance = (
            self.imbalance_alpha * raw_imbalance
            + (1.0 - self.imbalance_alpha) * previous_imbalance
        )
        imbalance = max(-0.80, min(0.80, imbalance))
        self.imbalance_state[symbol] = imbalance
        return imbalance

    def _build_order_book(
        self,
        symbol: str,
        mid_price: float,
        timestamp: float,
        imbalance: float = 0.0,
    ) -> OrderBook:
        half_spread = mid_price * self.spread_bps / 10000.0 / 2.0
        level_gap = max(half_spread, mid_price * 0.5 / 10000.0)
        depth_levels = max(1, self.depth_levels)

        bids = []
        asks = []
        for level in range(depth_levels):
            decay = 1.0 / (1.0 + level)
            bid_size = self.base_depth * (1.0 + imbalance) * decay
            ask_size = self.base_depth * (1.0 - imbalance) * decay
            bids.append(
                PriceLevel(
                    price=mid_price - half_spread - level * level_gap,
                    size=max(bid_size, 1e-9),
                )
            )
            asks.append(
                PriceLevel(
                    price=mid_price + half_spread + level * level_gap,
                    size=max(ask_size, 1e-9),
                )
            )

        return OrderBook(
            timestamp=timestamp,
            contract_name=symbol,
            bids=bids,
            asks=asks,
        )

    def _emit_order_event(self, symbol, order_id, side, price, quantity,
                          execution_type, status, order_type) -> None:
        order_event = OrderEvent(
            contract_name=symbol,
            order_id=order_id,
            execution_type=execution_type,
            status=status,
            client_id=order_id,
        )
        order_event.side = side
        order_event.last_filled_time = datetime.now()
        order_event.last_filled_price = price
        order_event.last_filled_quantity = quantity
        order_event.order_type = order_type

        for callback in self.execution_callbacks:
            callback(order_event)

    def _next_order_id(self) -> str:
        order_id = f"sim_{self.next_order_id:06d}"
        self.next_order_id += 1
        return order_id
