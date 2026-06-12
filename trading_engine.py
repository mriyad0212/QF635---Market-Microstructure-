"""
Trading engine — bridges the Rust polling feed to the callback strategy pattern.

Architecture:
    MarketDataFeed (Rust, polling)  ──bridge thread──►  on_orderbook callback
    ExecutionGateway (Rust, REST)   ◄── place_market_order / place_limit_order
    Strategy (Python)               ◄── on_orderbook / on_execution callbacks
                                    ──► trading_engine.place_market_order()

Adapted from the course week_07/trading_engine.py. Key differences:
    - No BinanceFutureGateway; uses MarketDataFeed + ExecutionGateway (Rust modules)
    - A background thread polls the Rust feed and fires on_orderbook callbacks
    - Fills are obtained via REST query_order after placement, then a synthetic
      OrderEvent is fired so strategy.on_execution() receives the fill
    - Kill switch and exit-program monitor copied verbatim from course
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING

from backtest.common.interface_book import OrderBook, PriceLevel, VenueOrderBook
from backtest.common.interface_order import ExecutionType, OrderEvent, OrderStatus, Side
from backtest.common.interface_trade import AggTrade
from dashboard_store import DashboardStore
from order_manager import OrderManager
from position_manager import PositionManager
from risk_manager import RiskManager

if TYPE_CHECKING:
    from market_data import MarketDataFeed
    from execution import ExecutionGateway

_STATE_DIR = Path(__file__).resolve().parent / "state"


class TradingEngine:

    def __init__(
        self,
        feed: MarketDataFeed,
        gw: ExecutionGateway,
        strategy,
        order_manager: OrderManager,
        symbol: str,
        initial_capital: float = 0.0,
        poll_interval_ms: float = 100.0,
        dashboard_file: str | Path | None = None,
        kill_switch_file: str | Path | None = None,
        exit_program_file: str | Path | None = None,
        circuit_breaker_pct: float = 0.0,
    ) -> None:
        self.feed = feed
        self.gw = gw
        self.strategy = strategy
        self.order_manager = order_manager
        self.symbol = symbol.upper()
        self.poll_interval_ms = poll_interval_ms

        self.position_manager = PositionManager(initial_capital=initial_capital)
        self.risk_manager = RiskManager()
        self.dashboard_store = DashboardStore(
            dashboard_file or _STATE_DIR / "dashboard_state.json"
        )
        self.kill_switch_file = Path(kill_switch_file or _STATE_DIR / "kill_switch_state.json")
        self.exit_program_file = Path(exit_program_file or _STATE_DIR / "exit_program_state.json")
        self.circuit_breaker_pct = circuit_breaker_pct

        self.order_history: list[dict] = []
        self.order_history_by_id: dict[str, dict] = {}
        self.strategy_analytics: dict = {}
        self._local_order_id: int = 0

        # Pending limit orders: order_id_str → {symbol, side, price, quantity}
        self._pending_limit_orders: dict[str, dict] = {}
        self._last_limit_check_time: float = 0.0

        self._poll_thread_started = False
        self._exit_monitor_started = False

        self.update_risk()

    # ── Startup ───────────────────────────────────────────────────────────────

    def start(self) -> None:
        logging.info("[TradingEngine] Waiting for order book sync...")
        while not self.feed.is_synced():
            time.sleep(0.1)
        logging.info("[TradingEngine] Order book synced. Starting engine.")

        if hasattr(self.strategy, "set_trading_engine"):
            self.strategy.set_trading_engine(self)

        self._start_poll_thread()
        self._start_exit_monitor()
        logging.info("[TradingEngine] Started.")

    def _start_poll_thread(self) -> None:
        if self._poll_thread_started:
            return
        Thread(
            target=self._poll_orderbook_forever,
            daemon=True,
            name="engine-poll",
        ).start()
        self._poll_thread_started = True

    def _start_exit_monitor(self) -> None:
        if self._exit_monitor_started:
            return
        Thread(
            target=self._monitor_exit_program_forever,
            daemon=True,
            name="engine-exit",
        ).start()
        self._exit_monitor_started = True

    # ── Order book bridge (polls Rust feed, fires callbacks) ──────────────────

    def _poll_orderbook_forever(self) -> None:
        interval = self.poll_interval_ms / 1000.0
        while True:
            try:
                bids = self.feed.get_bids(5)
                asks = self.feed.get_asks(5)
                if bids and asks:
                    book = OrderBook(
                        timestamp=int(time.time() * 1000),
                        contract_name=self.symbol,
                        bids=[PriceLevel(price=float(p), size=float(q)) for p, q in bids],
                        asks=[PriceLevel(price=float(p), size=float(q)) for p, q in asks],
                    )
                    venue_book = VenueOrderBook("Binance", book)
                    self.on_orderbook(venue_book)
                    self._check_pending_limit_fills()
            except Exception:
                logging.exception("[TradingEngine] Error in poll thread")
            time.sleep(interval)

    # ── Event handlers ────────────────────────────────────────────────────────

    def on_orderbook(self, venue_order_book: VenueOrderBook) -> None:
        book = venue_order_book.get_book()
        self._mark_to_market_from_book(book)
        self.strategy.on_orderbook(venue_order_book)

    def on_agg_trade(self, trade: AggTrade) -> None:
        self.strategy.on_agg_trade(trade)

    def on_execution(self, order_event: OrderEvent) -> None:
        logging.info("[TradingEngine] on_execution | %s", order_event)
        self._record_order_event(order_event)

        if order_event.execution_type == ExecutionType.TRADE:
            self.position_manager.on_fill(
                symbol=order_event.contract_name,
                side=order_event.side,
                price=order_event.last_filled_price,
                quantity=order_event.last_filled_quantity,
            )
            self.update_risk()

            if self.position_manager.get_position(order_event.contract_name) == 0:
                self._mark_to_market_at_price(
                    symbol=order_event.contract_name,
                    mtm_price=order_event.last_filled_price,
                )

        self.publish_dashboard_state()
        self.strategy.on_execution(order_event)

    # ── Order placement ───────────────────────────────────────────────────────

    def place_market_order(self, symbol: str, side: Side, quantity: float) -> bool:
        if self.is_kill_switch_active():
            self._record_rejected_order(symbol, side, quantity, 0.0, "MARKET",
                                        rejection_reason="kill_switch_active")
            logging.error("[TradingEngine] MARKET order blocked by kill switch | %s %s %.6f",
                          symbol, side.name, quantity)
            return False

        if self._is_circuit_breaker_active():
            self._record_rejected_order(symbol, side, quantity, 0.0, "MARKET",
                                        rejection_reason="circuit_breaker")
            logging.error(
                "[TradingEngine] MARKET order blocked by circuit breaker | "
                "drawdown=%.4f%% threshold=%.2f%%",
                abs(self.risk_manager.get_max_drawdown_pct()) * 100,
                self.circuit_breaker_pct * 100,
            )
            return False

        logging.info("[TradingEngine] send_market_order | %s %s %.6f", symbol, side.name, quantity)
        order_sent = self.order_manager.place_market_order(symbol, side, quantity)

        if not order_sent:
            self._record_rejected_order(symbol, side, quantity, 0.0, "MARKET")
            return False

        # Query fill — market orders fill immediately; brief wait for Binance processing
        time.sleep(0.2)
        result = self.gw.query_order(self.order_manager.last_order_id)

        if result.success and result.status == "FILLED":
            fill_price = (float(result.avg_price)
                          if result.avg_price not in ("", "0") else 0.0)
            fill_qty = (float(result.executed_qty)
                        if result.executed_qty not in ("", "0") else quantity)
            order_event = OrderEvent(
                contract_name=symbol,
                order_id=str(result.order_id),
                execution_type=ExecutionType.TRADE,
                status=OrderStatus.FILLED,
            )
            order_event.side = side
            order_event.last_filled_price = fill_price
            order_event.last_filled_quantity = fill_qty
        else:
            # Query failed or unexpected status — clear the pending flag in strategy
            status_str = result.status if result.success else f"query_failed: {result.error_msg}"
            logging.warning("[TradingEngine] market order %s status=%s",
                            self.order_manager.last_order_id, status_str)
            order_event = OrderEvent(
                contract_name=symbol,
                order_id=str(self.order_manager.last_order_id),
                execution_type=ExecutionType.CANCELED,
                status=OrderStatus.CANCELED,
            )
            order_event.side = side
            order_event.last_filled_price = 0.0
            order_event.last_filled_quantity = 0.0

        self.on_execution(order_event)
        return True

    def place_limit_order(
        self,
        symbol: str,
        side: Side,
        price: float,
        quantity: float,
        post_only: bool = True,
    ) -> bool:
        if self.is_kill_switch_active():
            self._record_rejected_order(symbol, side, quantity, price, "LIMIT",
                                        rejection_reason="kill_switch_active")
            logging.error("[TradingEngine] LIMIT order blocked by kill switch | %s %s %.6f @ %.2f",
                          symbol, side.name, quantity, price)
            return False

        if self._is_circuit_breaker_active():
            self._record_rejected_order(symbol, side, quantity, price, "LIMIT",
                                        rejection_reason="circuit_breaker")
            logging.error(
                "[TradingEngine] LIMIT order blocked by circuit breaker | "
                "drawdown=%.4f%% threshold=%.2f%%",
                abs(self.risk_manager.get_max_drawdown_pct()) * 100,
                self.circuit_breaker_pct * 100,
            )
            return False

        logging.info("[TradingEngine] send_limit_order | %s %s %.6f @ %.2f post_only=%s",
                     symbol, side.name, quantity, price, post_only)
        order_sent = self.order_manager.place_limit_order(symbol, side, price, quantity, post_only)

        if not order_sent:
            self._record_rejected_order(symbol, side, quantity, price, "LIMIT")
            return False

        # Track for fill polling (no WebSocket execution stream — poll via REST)
        order_id_str = str(self.order_manager.last_order_id)
        self._pending_limit_orders[order_id_str] = dict(
            symbol=symbol, side=side, price=price, quantity=quantity,
        )
        return True

    # ── Kill switch + exit monitor ────────────────────────────────────────────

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
            logging.exception("[TradingEngine] Failed to read kill switch state")
            return True

    def is_exit_program_requested(self) -> bool:
        try:
            if not self.exit_program_file.exists():
                return False
            with open(self.exit_program_file, "r", encoding="utf-8") as f:
                state = json.load(f)
            return bool(state.get("active", False))
        except Exception:
            logging.exception("[TradingEngine] Failed to read exit program state")
            return False

    def _monitor_exit_program_forever(self) -> None:
        while True:
            if self.is_exit_program_requested():
                logging.critical(
                    "[TradingEngine] Exit program requested from dashboard. Terminating.")
                os._exit(0)
            time.sleep(1)

    def _check_pending_limit_fills(self) -> None:
        """Poll Binance for fills on resting limit orders. Rate-limited to 500ms intervals."""
        if not self._pending_limit_orders:
            return
        now = time.time()
        if now - self._last_limit_check_time < 0.5:
            return
        self._last_limit_check_time = now

        for order_id_str in list(self._pending_limit_orders.keys()):
            meta = self._pending_limit_orders[order_id_str]
            try:
                result = self.gw.query_order(int(order_id_str))
            except Exception as e:
                logging.warning("[TradingEngine] query_order(%s) error: %s", order_id_str, e)
                continue

            if not result.success:
                continue

            if result.status == "FILLED":
                fill_price = (float(result.avg_price)
                              if result.avg_price not in ("", "0") else meta["price"])
                fill_qty = (float(result.executed_qty)
                            if result.executed_qty not in ("", "0") else meta["quantity"])
                del self._pending_limit_orders[order_id_str]
                order_event = OrderEvent(
                    contract_name=meta["symbol"],
                    order_id=order_id_str,
                    execution_type=ExecutionType.TRADE,
                    status=OrderStatus.FILLED,
                )
                order_event.side = meta["side"]
                order_event.last_filled_price = fill_price
                order_event.last_filled_quantity = fill_qty
                self.on_execution(order_event)

            elif result.status in ("CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"):
                del self._pending_limit_orders[order_id_str]
                order_event = OrderEvent(
                    contract_name=meta["symbol"],
                    order_id=order_id_str,
                    execution_type=ExecutionType.CANCELED,
                    status=OrderStatus.CANCELED,
                )
                order_event.side = meta["side"]
                order_event.last_filled_price = 0.0
                order_event.last_filled_quantity = 0.0
                self.on_execution(order_event)

    def cancel_all_pending_limit_orders(self) -> None:
        """Cancel all tracked resting limit orders. Used during graceful shutdown."""
        for order_id_str in list(self._pending_limit_orders.keys()):
            meta = self._pending_limit_orders.pop(order_id_str)
            try:
                self.gw.cancel_order(int(order_id_str))
                logging.info("[TradingEngine] Cancelled limit order %s", order_id_str)
            except Exception as e:
                logging.error("[TradingEngine] Failed to cancel %s: %s", order_id_str, e)
            order_event = OrderEvent(
                contract_name=meta["symbol"],
                order_id=order_id_str,
                execution_type=ExecutionType.CANCELED,
                status=OrderStatus.CANCELED,
            )
            order_event.side = meta["side"]
            order_event.last_filled_price = 0.0
            order_event.last_filled_quantity = 0.0
            self.on_execution(order_event)

    # ── Getters (called by strategy) ──────────────────────────────────────────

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

    # ── Strategy analytics (fed back to dashboard) ────────────────────────────

    def update_strategy_analytics(self, analytics: dict) -> None:
        self.strategy_analytics.update(analytics)
        self.publish_dashboard_state()

    def set_strategy_analytics(self, name: str, value) -> None:
        self.strategy_analytics[name] = value
        self.publish_dashboard_state()

    def clear_strategy_analytics(self) -> None:
        self.strategy_analytics = {}
        self.publish_dashboard_state()

    # ── Risk + dashboard ──────────────────────────────────────────────────────

    def update_risk(self) -> float:
        equity = self.position_manager.get_equity()
        self.risk_manager.on_equity_update(equity)
        self.publish_dashboard_state()
        return equity

    def publish_dashboard_state(self) -> None:
        self.dashboard_store.publish(
            summary={
                "initial_capital":      self.position_manager.initial_capital,
                "equity":               self.position_manager.get_equity(),
                "total_pnl":            self.position_manager.get_total_pnl(),
                "realized_pnl":         self.position_manager.total_realized_pnl,
                "unrealized_pnl":       self.position_manager.total_unrealized_pnl,
                "current_drawdown":     self.risk_manager.get_current_drawdown(),
                "current_drawdown_pct": self.risk_manager.get_current_drawdown_pct(),
                "max_drawdown":         self.risk_manager.get_max_drawdown(),
                "max_drawdown_pct":        self.risk_manager.get_max_drawdown_pct(),
                "equity_curve":            self.risk_manager.get_equity_curve()[-1000:],
                "circuit_breaker_active":  self._is_circuit_breaker_active(),
                "circuit_breaker_pct":     self.circuit_breaker_pct,
            },
            positions=self.position_manager.get_positions_snapshot(),
            orders=self.get_order_history(),
            analytics=self.strategy_analytics,
        )

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _mark_to_market_from_book(self, book: OrderBook) -> None:
        symbol = book.contract_name
        position = self.position_manager.get_position(symbol)
        if position == 0:
            return
        mtm_price = book.get_best_bid() if position > 0 else book.get_best_ask()
        self._mark_to_market_at_price(symbol, mtm_price)

    def _mark_to_market_at_price(self, symbol: str, mtm_price: float) -> None:
        unrealized_pnl = self.position_manager.mark_to_market(symbol, mtm_price)
        pnl = self.position_manager.get_total_pnl()
        equity = self.update_risk()
        logging.info(
            "[TradingEngine] mark_to_market | %s position=%.4f avg_entry=%.2f mtm=%.2f "
            "unrealized=%.4f realized=%.4f pnl=%.4f equity=%.4f "
            "max_drawdown=%.4f max_drawdown_pct=%.2f%%",
            symbol,
            self.position_manager.get_position(symbol),
            self.position_manager.get_average_entry_price(symbol),
            mtm_price, unrealized_pnl,
            self.position_manager.get_realized_pnl(symbol),
            pnl, equity,
            self.risk_manager.get_max_drawdown(),
            self.risk_manager.get_max_drawdown_pct() * 100,
        )

    def _record_order_event(self, order_event: OrderEvent) -> None:
        order_id = order_event.order_id
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if order_id not in self.order_history_by_id:
            self.order_history_by_id[order_id] = {
                "created_time":          now,
                "updated_time":          now,
                "symbol":                order_event.contract_name,
                "order_id":              order_id,
                "client_id":             order_event.client_id or "-",
                "side":                  "-",
                "status":                order_event.status.name,
                "order_type":            getattr(order_event, "order_type", "-") or "-",
                "execution_type":        order_event.execution_type.name,
                "average_filled_price":  0.0,
                "filled_quantity":       0.0,
                "last_filled_price":     0.0,
                "last_filled_quantity":  0.0,
                "canceled_reason":       "-",
            }
            self.order_history.append(self.order_history_by_id[order_id])

        row = self.order_history_by_id[order_id]
        row["updated_time"]    = now
        row["symbol"]          = order_event.contract_name
        row["client_id"]       = order_event.client_id or row["client_id"]
        row["side"]            = (order_event.side.name
                                  if order_event.side is not None else row["side"])
        row["status"]          = order_event.status.name
        row["order_type"]      = getattr(order_event, "order_type", None) or row["order_type"]
        row["execution_type"]  = order_event.execution_type.name
        row["canceled_reason"] = order_event.canceled_reason or "-"

        if order_event.execution_type == ExecutionType.TRADE:
            fill_p = order_event.last_filled_price
            fill_q = order_event.last_filled_quantity
            cur_q  = row["filled_quantity"]
            cur_p  = row["average_filled_price"]
            new_q  = cur_q + fill_q
            if new_q > 0:
                row["average_filled_price"] = (cur_p * cur_q + fill_p * fill_q) / new_q
            row["filled_quantity"]      = new_q
            row["last_filled_price"]    = fill_p
            row["last_filled_quantity"] = fill_q

        self._trim_order_history()

    def _trim_order_history(self) -> None:
        if len(self.order_history) <= 100:
            return
        removed = self.order_history[:-100]
        self.order_history = self.order_history[-100:]
        for r in removed:
            self.order_history_by_id.pop(r["order_id"], None)

    def _record_rejected_order(
        self,
        symbol: str,
        side: Side,
        quantity: float,
        requested_price: float,
        order_type: str,
        rejection_reason: str | None = None,
    ) -> None:
        self._local_order_id += 1
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rejection = (self.order_manager.get_last_rejection()
                     if hasattr(self.order_manager, "get_last_rejection") else None)

        price  = requested_price
        reason = rejection_reason or "order_manager_rejected"
        if rejection is not None and rejection_reason is None:
            price  = rejection.get("price", requested_price)
            reason = rejection.get("reason", reason)

        order_id = f"local_reject_{self._local_order_id:06d}"
        row = {
            "created_time":          now,
            "updated_time":          now,
            "symbol":                symbol,
            "order_id":              order_id,
            "client_id":             "-",
            "side":                  side.name,
            "status":                "REJECTED",
            "order_type":            order_type,
            "execution_type":        order_type,
            "average_filled_price":  0.0,
            "filled_quantity":       0.0,
            "last_filled_price":     0.0,
            "last_filled_quantity":  0.0,
            "canceled_reason":       reason,
            "requested_price":       price,
            "requested_quantity":    quantity,
        }
        self.order_history_by_id[order_id] = row
        self.order_history.append(row)
        self._trim_order_history()
        self.publish_dashboard_state()
