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
bar: buy fills when ask ≤ limit_price; sell fills when bid ≥ limit_price.

Fill condition for a GTX maker order posted at best bid/ask:
    buy at P = mid_t - half_spread  →  fills when  ask_t+N ≤ P
                                     →  i.e.        mid_t+N ≤ mid_t - spread
This requires price to reverse by ≥ 1 spread width — correctly conservative for
maker fills in a trend-following context.
"""

from __future__ import annotations

import logging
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
    ) -> None:
        self.market_data: pd.DataFrame = market_data
        self.symbols: list[str] = [symbol.upper() for symbol in symbols]
        self.exchange_name: str = exchange_name
        self.spread_bps: float = spread_bps

        self.orderbook_callbacks = []
        self.agg_trade_callbacks = []
        self.execution_callbacks = []

        self.order_books: dict[str, OrderBook] = {}
        self.resting_orders: list[dict] = []   # pending limit orders awaiting fill
        self.current_bar_index: int = -1
        self.current_time = None
        self.next_order_id: int = 1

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
                book = self._build_order_book(
                    symbol=symbol,
                    mid_price=mid_price,
                    timestamp=float(self.current_bar_index),
                )
                self.order_books[symbol] = book
                venue_order_book = VenueOrderBook(self.exchange_name, book)

                # Check resting orders with this bar's prices BEFORE firing callbacks.
                # Orders placed in a previous bar's callback are eligible to fill here.
                self._check_resting_orders(symbol)

                for callback in self.orderbook_callbacks:
                    callback(venue_order_book)

                trade = AggTrade(
                    contract_name=symbol,
                    price=mid_price,
                    size=1.0,
                    is_buyer_maker=False,
                )
                for callback in self.agg_trade_callbacks:
                    callback(trade)

        logging.info("[SimulatedGateway] replay finished")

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

        filled = [
            o for o in self.resting_orders
            if o["symbol"] == symbol and (
                (o["side"] == Side.BUY  and best_ask <= o["price"]) or
                (o["side"] == Side.SELL and best_bid >= o["price"])
            )
        ]
        for order in filled:
            self.resting_orders.remove(order)
            self._emit_order_event(
                symbol=order["symbol"], order_id=order["order_id"], side=order["side"],
                price=order["price"], quantity=order["quantity"],
                execution_type=ExecutionType.TRADE, status=OrderStatus.FILLED,
                order_type="LIMIT",
            )

    def _build_order_book(self, symbol: str, mid_price: float, timestamp: float) -> OrderBook:
        half_spread = mid_price * self.spread_bps / 10000.0 / 2.0
        bid = mid_price - half_spread
        ask = mid_price + half_spread

        return OrderBook(
            timestamp=timestamp,
            contract_name=symbol,
            bids=[PriceLevel(price=bid, size=100.0)],
            asks=[PriceLevel(price=ask, size=100.0)],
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
