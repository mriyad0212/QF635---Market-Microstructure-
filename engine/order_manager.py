"""
Order manager for live trading.

TradingEngine / main.py uses OrderManager to submit orders. LiveOrderManager
forwards orders to the Rust ExecutionGateway (Binance Futures REST API).
A SimulatorOrderManager (in backtest/) implements the same interface for backtesting.
"""

from __future__ import annotations

import logging

from backtest.common.interface_order import Side


class OrderManager:
    """Abstract base — both live and simulated order managers implement this."""

    def place_limit_order(
        self,
        symbol: str,
        side: Side,
        price: float,
        quantity: float,
        post_only: bool = True,
    ) -> bool:
        raise NotImplementedError

    def place_market_order(self, symbol: str, side: Side, quantity: float) -> bool:
        raise NotImplementedError

    def cancel_order(self, order_id) -> bool:
        """Cancel a resting order by id. Used by the quote-replacement path."""
        raise NotImplementedError


class LiveOrderManager(OrderManager):

    def __init__(self, gateway, max_order_notional: float | None = None) -> None:
        # gateway: execution.ExecutionGateway (Rust/PyO3)
        self.gateway = gateway
        self.max_order_notional: float | None = max_order_notional
        self.last_rejection: dict | None = None
        # last_order_id is set after every successful placement so callers
        # can retrieve it for fill polling (gw.query_order) and cancellations.
        self.last_order_id: int = 0

    def place_limit_order(
        self,
        symbol: str,
        side: Side,
        price: float,
        quantity: float,
        post_only: bool = True,
    ) -> bool:
        self.last_rejection = None

        if not self._is_order_notional_allowed(
            symbol=symbol, side=side, price=price, quantity=quantity, order_type="LIMIT",
        ):
            return False

        # GTX = Post-Only (maker-only); GTC = Good Till Cancelled
        tif = "GTX" if post_only else "GTC"
        result = self.gateway.limit_order(side.name, quantity, price, tif)

        if not result.success:
            logging.error(
                "[LiveOrderManager] LIMIT order failed | %s %s %.6f @ %.2f error=%s",
                symbol, side.name, quantity, price, result.error_msg,
            )
            return False

        self.last_order_id = result.order_id
        logging.info(
            "[LiveOrderManager] LIMIT order placed | %s %s %.6f @ %.2f order_id=%s tif=%s",
            symbol, side.name, quantity, price, result.order_id, tif,
        )
        return True

    def place_market_order(self, symbol: str, side: Side, quantity: float) -> bool:
        self.last_rejection = None
        reference_price = self._get_market_order_reference_price(symbol, side)

        if reference_price is None:
            # Rust ExecutionGateway has no order book — market data lives in the
            # separate market_data/ module. Skip the notional check and proceed.
            logging.warning(
                "[LiveOrderManager] no order book for notional check | %s %s %.6f — proceeding",
                symbol, side.name, quantity,
            )
        elif not self._is_order_notional_allowed(
            symbol=symbol, side=side, price=reference_price,
            quantity=quantity, order_type="MARKET",
        ):
            return False

        result = self.gateway.market_order(side.name, quantity)

        if not result.success:
            logging.error(
                "[LiveOrderManager] MARKET order failed | %s %s %.6f error=%s",
                symbol, side.name, quantity, result.error_msg,
            )
            return False

        self.last_order_id = result.order_id
        logging.info(
            "[LiveOrderManager] MARKET order placed | %s %s %.6f order_id=%s",
            symbol, side.name, quantity, result.order_id,
        )
        return True

    def cancel_order(self, order_id) -> bool:
        try:
            result = self.gateway.cancel_order(int(order_id))
        except Exception as exc:
            logging.warning("[LiveOrderManager] cancel_order(%s) raised: %s", order_id, exc)
            return False
        # gateway.cancel_order may return a result object or a bare bool/None.
        success = getattr(result, "success", result)
        if not success:
            logging.warning("[LiveOrderManager] cancel_order(%s) failed", order_id)
        return bool(success)

    def get_last_rejection(self) -> dict | None:
        return self.last_rejection

    def _get_market_order_reference_price(self, symbol: str, side: Side) -> float | None:
        # The Rust ExecutionGateway is a REST-only order client — it does not
        # maintain a live order book. Market data is handled by market_data/.
        # Return None to signal that the notional check should be skipped.
        try:
            book = self.gateway.get_order_book(symbol)
        except Exception:
            return None

        if side == Side.BUY:
            return book.get_best_ask()
        return book.get_best_bid()

    def _is_order_notional_allowed(
        self, symbol: str, side: Side, price: float, quantity: float, order_type: str,
    ) -> bool:
        order_notional = abs(price * quantity)

        if self.max_order_notional is None or order_notional <= self.max_order_notional:
            logging.info(
                "[LiveOrderManager] %s order check passed | %s %s %.6f @ %.2f notional=%.2f",
                order_type, symbol, side.name, quantity, price, order_notional,
            )
            return True

        self.last_rejection = {
            "symbol": symbol, "side": side.name, "quantity": quantity,
            "price": price, "notional": order_notional,
            "max_order_notional": self.max_order_notional,
            "reason": f"notional {order_notional:.2f} > limit {self.max_order_notional:.2f}",
        }
        logging.error(
            "[LiveOrderManager] %s order rejected | %s %s %.6f @ %.2f notional=%.2f max=%.2f",
            order_type, symbol, side.name, quantity, price, order_notional, self.max_order_notional,
        )
        return False
