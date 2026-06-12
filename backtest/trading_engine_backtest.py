"""
Backtest trading engine.

Adapts the course week_08/pair_backtest/trading_engine.py to this project's
import paths. Takes a SimulatedGateway (callback pattern) rather than the live
Rust MarketDataFeed (polling pattern).

Usage:
    engine = TradingEngine(gateway=gateway, strategy=strategy,
                           order_manager=order_mgr, initial_capital=10_000.0)
    engine.register_callbacks()
    gateway.run_backtest()   # blocks; replays all bars synchronously

Do NOT call engine.start() — that calls gateway.connect() which would re-run
the backtest and also spawns a background exit-monitor thread not needed here.
"""

from __future__ import annotations

import logging
from datetime import datetime
import json
from pathlib import Path
from typing import Protocol

from backtest.common.interface_book import OrderBook, VenueOrderBook
from backtest.common.interface_order import ExecutionType, OrderEvent, Side
from backtest.common.interface_trade import AggTrade
from dashboard_store import DashboardStore
from order_manager import OrderManager
from position_manager import PositionManager
from risk_manager import RiskManager


STATE_DIR = Path(__file__).resolve().parent / "state"
DASHBOARD_STATE_FILE = STATE_DIR / "backtest_dashboard_state.json"
KILL_SWITCH_STATE_FILE = STATE_DIR / "backtest_kill_switch_state.json"
EXIT_PROGRAM_STATE_FILE = STATE_DIR / "backtest_exit_program_state.json"


class Strategy(Protocol):

    def set_trading_engine(self, trading_engine: TradingEngine) -> None:
        ...

    def on_orderbook(self, venue_order_book: VenueOrderBook) -> None:
        ...

    def on_agg_trade(self, trade: AggTrade) -> None:
        ...

    def on_execution(self, order_event: OrderEvent) -> None:
        ...


class Gateway(Protocol):

    def register_orderbook_callback(self, callback) -> None:
        ...

    def register_agg_trade_callback(self, callback) -> None:
        ...

    def register_execution_callback(self, callback) -> None:
        ...

    def connect(self) -> None:
        ...

    def get_order_book(self, symbol: str) -> OrderBook:
        ...


class TradingEngine:

    def __init__(
        self,
        gateway: Gateway,
        strategy: Strategy,
        order_manager: OrderManager,
        initial_capital: float = 0.0,
        dashboard_file: str | Path | None = None,
        kill_switch_file: str | Path | None = None,
        exit_program_file: str | Path | None = None,
        circuit_breaker_pct: float = 0.0,
    ) -> None:
        self.gateway: Gateway = gateway
        self.strategy: Strategy = strategy
        self.order_manager: OrderManager = order_manager
        self.position_manager: PositionManager = PositionManager(
            initial_capital=initial_capital
        )
        self.risk_manager: RiskManager = RiskManager()
        self.dashboard_store: DashboardStore = DashboardStore(
            dashboard_file or DASHBOARD_STATE_FILE
        )
        self.kill_switch_file: Path = Path(
            kill_switch_file or KILL_SWITCH_STATE_FILE
        )
        self.exit_program_file: Path = Path(
            exit_program_file or EXIT_PROGRAM_STATE_FILE
        )
        self.circuit_breaker_pct = circuit_breaker_pct
        self.last_book: dict[str, OrderBook] = {}
        self.order_history: list[dict] = []
        self.order_history_by_id: dict[str, dict] = {}
        self.strategy_analytics: dict = {}
        self.local_order_id: int = 0
        self._callbacks_registered: bool = False

        if hasattr(self.strategy, "set_trading_engine"):
            self.strategy.set_trading_engine(self)

        self.update_risk()

    def register_callbacks(self) -> None:
        if self._callbacks_registered:
            return

        self.gateway.register_orderbook_callback(self.on_orderbook)
        self.gateway.register_agg_trade_callback(self.on_agg_trade)
        self.gateway.register_execution_callback(self.on_execution)

        self._callbacks_registered = True

    def on_orderbook(self, venue_order_book: VenueOrderBook) -> None:
        book = venue_order_book.get_book()
        symbol = book.contract_name
        self.last_book[symbol] = book

        self.mark_to_market_from_orderbook(book)
        self.strategy.on_orderbook(venue_order_book)

    def on_agg_trade(self, trade: AggTrade) -> None:
        self.strategy.on_agg_trade(trade)

    def on_execution(self, order_event: OrderEvent) -> None:
        logging.debug("[TradingEngine] on_execution | %s", order_event)
        self.record_order_event(order_event)

        if order_event.execution_type == ExecutionType.TRADE:
            self.position_manager.on_fill(
                symbol=order_event.contract_name,
                side=order_event.side,
                price=order_event.last_filled_price,
                quantity=order_event.last_filled_quantity,
            )
            self.update_risk()

            if self.position_manager.get_position(order_event.contract_name) == 0:
                self.mark_to_market_at_price(
                    symbol=order_event.contract_name,
                    mtm_price=order_event.last_filled_price,
                )

        self.strategy.on_execution(order_event)

    def record_order_event(self, order_event: OrderEvent) -> None:
        order_id = order_event.order_id
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if order_id not in self.order_history_by_id:
            self.order_history_by_id[order_id] = {
                "created_time": now,
                "updated_time": now,
                "symbol": order_event.contract_name,
                "order_id": order_id,
                "client_id": order_event.client_id or "-",
                "side": "-",
                "status": order_event.status.name,
                "order_type": getattr(order_event, "order_type", "-") or "-",
                "execution_type": order_event.execution_type.name,
                "average_filled_price": 0.0,
                "filled_quantity": 0.0,
                "last_filled_price": 0.0,
                "last_filled_quantity": 0.0,
                "canceled_reason": "-",
            }
            self.order_history.append(self.order_history_by_id[order_id])

        order_row = self.order_history_by_id[order_id]
        order_row["updated_time"] = now
        order_row["symbol"] = order_event.contract_name
        order_row["client_id"] = order_event.client_id or order_row["client_id"]
        order_row["side"] = order_event.side.name if order_event.side is not None else order_row["side"]
        order_row["status"] = order_event.status.name
        order_row["order_type"] = getattr(order_event, "order_type", None) or order_row["order_type"]
        order_row["execution_type"] = order_event.execution_type.name
        order_row["canceled_reason"] = order_event.canceled_reason or "-"

        if order_event.execution_type == ExecutionType.TRADE:
            fill_price = order_event.last_filled_price
            fill_quantity = order_event.last_filled_quantity
            current_quantity = order_row["filled_quantity"]
            current_average_price = order_row["average_filled_price"]
            new_quantity = current_quantity + fill_quantity

            if new_quantity > 0:
                order_row["average_filled_price"] = (
                    current_average_price * current_quantity + fill_price * fill_quantity
                ) / new_quantity

            order_row["filled_quantity"] = new_quantity
            order_row["last_filled_price"] = fill_price
            order_row["last_filled_quantity"] = fill_quantity

    def mark_to_market_from_orderbook(self, book: OrderBook) -> None:
        symbol = book.contract_name
        position = self.position_manager.get_position(symbol)

        if position == 0:
            return

        if position > 0:
            mtm_price = book.get_best_bid()
        else:
            mtm_price = book.get_best_ask()

        self.mark_to_market_at_price(symbol, mtm_price)

    def mark_to_market_at_price(self, symbol: str, mtm_price: float) -> None:
        unrealized_pnl = self.position_manager.mark_to_market(symbol, mtm_price)
        pnl = self.position_manager.get_total_pnl()
        self.update_risk()

        logging.debug(
            "[TradingEngine] mark_to_market | %s unrealized=%.4f pnl=%.4f",
            symbol, unrealized_pnl, pnl,
        )

    def place_limit_order(
        self,
        symbol: str,
        side: Side,
        price: float,
        quantity: float,
        post_only: bool = True,
    ) -> bool:
        if self.is_kill_switch_active():
            logging.error(
                "[TradingEngine] LIMIT order rejected by kill switch | %s %s %.6f @ %.2f",
                symbol, side.name, quantity, price,
            )
            return False

        if self._is_circuit_breaker_active():
            logging.warning(
                "[BacktestEngine] LIMIT order blocked by circuit breaker | drawdown=%.4f%%",
                abs(self.risk_manager.get_max_drawdown_pct()) * 100,
            )
            return False

        logging.debug(
            "[TradingEngine] send_limit_order | %s %s %.6f @ %.2f post_only=%s",
            symbol, side.name, quantity, price, post_only,
        )
        return self.order_manager.place_limit_order(
            symbol=symbol, side=side, price=price, quantity=quantity, post_only=post_only,
        )

    def place_market_order(self, symbol: str, side: Side, quantity: float) -> bool:
        if self.is_kill_switch_active():
            logging.error(
                "[TradingEngine] MARKET order rejected by kill switch | %s %s %.6f",
                symbol, side.name, quantity,
            )
            return False

        if self._is_circuit_breaker_active():
            logging.warning(
                "[BacktestEngine] MARKET order blocked by circuit breaker | drawdown=%.4f%%",
                abs(self.risk_manager.get_max_drawdown_pct()) * 100,
            )
            return False

        logging.debug(
            "[TradingEngine] send_market_order | %s %s %.6f",
            symbol, side.name, quantity,
        )
        return self.order_manager.place_market_order(
            symbol=symbol, side=side, quantity=quantity,
        )

    def _is_circuit_breaker_active(self) -> bool:
        if self.circuit_breaker_pct <= 0.0:
            return False
        return abs(self.risk_manager.get_max_drawdown_pct()) >= self.circuit_breaker_pct

    def is_kill_switch_active(self) -> bool:
        try:
            if not self.kill_switch_file.exists():
                return False
            with open(self.kill_switch_file, "r", encoding="utf-8") as f:
                state = json.load(f)
            return bool(state.get("active", False))
        except Exception:
            return False

    def get_position(self, symbol: str) -> float:
        return self.position_manager.get_position(symbol)

    def get_average_entry_price(self, symbol: str) -> float:
        return self.position_manager.get_average_entry_price(symbol)

    def get_mark_price(self, symbol: str) -> float:
        return self.position_manager.get_mark_price(symbol)

    def get_equity(self) -> float:
        return self.position_manager.get_equity()

    def get_risk_manager(self) -> RiskManager:
        return self.risk_manager

    def get_order_history(self) -> list[dict]:
        return self.order_history.copy()

    def update_strategy_analytics(self, analytics: dict) -> None:
        self.strategy_analytics.update(analytics)

    def set_strategy_analytics(self, name: str, value) -> None:
        self.strategy_analytics[name] = value

    def update_risk(self) -> float:
        equity = self.position_manager.get_equity()
        self.risk_manager.on_equity_update(equity)
        return equity
