"""
Trading engine — bridges the Rust polling feed to the callback strategy pattern.

Architecture:
    MarketDataFeed (Rust, polling)  ──bridge thread──►  on_orderbook callback
    ExecutionGateway (Rust, REST)   ◄── place_market_order / place_limit_order
    Strategy (Python)               ◄── on_orderbook / on_execution callbacks
                                    ──► trading_engine.place_market_order()

Design notes:
    - Uses MarketDataFeed + ExecutionGateway (the Rust modules) for data and orders
    - A background thread polls the Rust feed and fires on_orderbook callbacks
    - Fills are obtained via REST query_order after placement, then a synthetic
      OrderEvent is fired so strategy.on_execution() receives the fill
    - A file-backed kill switch and an exit-program monitor provide manual halts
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
from monitoring.dashboard_store import DashboardStore
from analytics.latency import LatencyMonitor
from analytics.market_impact import liquidation_cost
from analytics.markout import MarkoutMonitor, coerce_event_seconds
from engine.order_manager import OrderManager
from risk.position_manager import PositionManager
from risk.risk_manager import RiskLimits, RiskManager

if TYPE_CHECKING:
    from market_data import MarketDataFeed
    from execution import ExecutionGateway

_STATE_DIR = Path(__file__).resolve().parents[1] / "state"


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
        risk_limits: RiskLimits | None = None,
        periods_per_year: float | None = None,
        risk_sample_interval: float = 0.0,
        publish_min_interval: float = 0.25,
        max_feed_age_seconds: float = 0.0,
        feed_clock=time.time,
        maker_fee_bps: float = 0.0,
        taker_fee_bps: float = 0.0,
    ) -> None:
        self.feed = feed
        self.gw = gw
        self.strategy = strategy
        self.order_manager = order_manager
        self.symbol = symbol.upper()
        self.poll_interval_ms = poll_interval_ms

        self.position_manager = PositionManager(initial_capital=initial_capital)
        # Fold the legacy drawdown circuit breaker into the unified risk limits.
        limits = risk_limits or RiskLimits()
        if circuit_breaker_pct > 0.0 and limits.max_drawdown_pct is None:
            limits.max_drawdown_pct = circuit_breaker_pct
        self.risk_manager = RiskManager(
            limits=limits, periods_per_year=periods_per_year,
            sample_interval_seconds=risk_sample_interval,
        )
        self.dashboard_store = DashboardStore(
            dashboard_file or _STATE_DIR / "dashboard_state.json"
        )
        self.kill_switch_file = Path(kill_switch_file or _STATE_DIR / "kill_switch_state.json")
        self.exit_program_file = Path(exit_program_file or _STATE_DIR / "exit_program_state.json")
        self.circuit_breaker_pct = circuit_breaker_pct

        self.order_history: list[dict] = []
        self.order_history_by_id: dict[str, dict] = {}
        self.strategy_analytics: dict = {}
        # Per-symbol analytics so a multi-symbol quoter shows every instrument
        # (the flat dict above is kept for the generic single-symbol card).
        self.symbol_analytics: dict[str, dict] = {}
        self._local_order_id: int = 0

        # Pending limit orders: order_id_str → {symbol, side, price, quantity}
        self._pending_limit_orders: dict[str, dict] = {}
        self._last_limit_check_time: float = 0.0
        # Resting market-making quotes per symbol: symbol → [order_id_str, ...]
        self._resting_quotes: dict[str, list[str]] = {}
        # Tick-to-decision latency + throughput (surfaced on the dashboard).
        self.latency = LatencyMonitor()
        # Fill-quality (markout) monitor + last event time per symbol.
        self.markout = MarkoutMonitor()
        self._last_event_ts: dict[str, float] = {}
        # Latest book per symbol — used to price liquidation/market impact.
        self.last_book: dict = {}
        # Feed-health watchdog: a frozen/dead feed pulls resting quotes so we
        # never sit on stale prices and get picked off (0 disables).
        self.max_feed_age_seconds = max_feed_age_seconds
        self._feed_clock = feed_clock
        self._last_orderbook_time: float | None = None
        self._feed_stale: bool = False

        # Coalesce dashboard writes: the hot path marks state dirty; the file is
        # written at most every `publish_min_interval` seconds (or on force).
        self._publish_min_interval = publish_min_interval
        self._last_publish_time: float = 0.0
        self._dashboard_dirty: bool = False

        self._poll_thread_started = False
        self._exit_monitor_started = False
        # Cached halt flag — recomputed once per update_risk() rather than on every
        # order placement (check_limits ran several times per requote before this).
        self._halt_active: bool = False
        # Maker/taker fees in bps (0 = fee-free, byte-identical to before).
        self.maker_fee_bps = maker_fee_bps
        self.taker_fee_bps = taker_fee_bps
        # When set, per-order publishes are coalesced into one (used during a
        # requote so the quote-speed timer measures routing, not dashboard I/O).
        self._suppress_publish = False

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
            # Housekeeping in its own guard so a transient publish/watchdog error
            # can never kill the (sole) poll thread and freeze the dashboard.
            try:
                # Watchdog: if the feed returned no book (disconnect) for too long,
                # this fires even though on_orderbook never ran — and pulls quotes.
                self._check_feed_staleness()
                # Flush state coalesced away by the publish throttle, so the
                # dashboard never gets stuck on stale data when activity is quiet.
                if self._dashboard_dirty:
                    self.publish_dashboard_state()
            except Exception:
                logging.exception("[TradingEngine] Error in poll-loop housekeeping")
            time.sleep(interval)

    # ── Event handlers ────────────────────────────────────────────────────────

    def on_orderbook(self, venue_order_book: VenueOrderBook) -> None:
        self.latency.mark_event()
        self._check_feed_staleness()              # pull quotes if we resumed after a gap
        self._last_orderbook_time = self._feed_clock()
        book = venue_order_book.get_book()
        self.last_book[book.contract_name] = book
        event_ts = coerce_event_seconds(book.timestamp)
        self._last_event_ts[book.contract_name] = event_ts
        self.markout.on_mid(book.contract_name,
                            0.5 * (book.get_best_bid() + book.get_best_ask()), event_ts)
        with self.latency.timer("tick_to_decision"):
            self._mark_to_market_from_book(book)
            self.strategy.on_orderbook(venue_order_book)

    def on_agg_trade(self, trade: AggTrade) -> None:
        self.strategy.on_agg_trade(trade)

    def on_execution(self, order_event: OrderEvent) -> None:
        logging.info("[TradingEngine] on_execution | %s", order_event)
        self._record_order_event(order_event)
        self._forget_quote(order_event.order_id, order_event.status.name)

        if order_event.execution_type == ExecutionType.TRADE:
            self.position_manager.on_fill(
                symbol=order_event.contract_name,
                side=order_event.side,
                price=order_event.last_filled_price,
                quantity=order_event.last_filled_quantity,
                fee=self._fill_fee(order_event),
            )
            self.markout.record_fill(
                order_event.contract_name,
                order_event.side == Side.BUY,
                order_event.last_filled_price,
                self._last_event_ts.get(order_event.contract_name, 0.0),
            )
            # Sample the equity curve EXACTLY ONCE per fill. A flattening fill marks
            # to the fill price first (so the sampled equity is correct), then takes
            # the single risk sample inside _mark_to_market_at_price; otherwise we
            # sample directly. Calling update_risk() twice would append a duplicate
            # equity point and a spurious 0.0 return, biasing vol/VaR/Sharpe.
            if self.position_manager.get_position(order_event.contract_name) == 0:
                self._mark_to_market_at_price(
                    symbol=order_event.contract_name,
                    mtm_price=order_event.last_filled_price,
                )
            else:
                self.update_risk()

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

        # Query the fill. A market order normally fills within ~200ms, but a slow
        # or partial venue response must NOT be collapsed into a phantom CANCELED
        # with zero quantity — that would leave PositionManager out of sync with
        # the real exchange position. So we poll briefly (up to ~1s) and book
        # whatever actually executed (executed_qty), treating any non-zero fill as
        # a real TRADE rather than discarding a partial.
        last_order_id = self.order_manager.last_order_id
        fill_price = 0.0
        fill_qty = 0.0
        status_str = "no_response"
        deadline = time.time() + 1.0
        while time.time() < deadline:
            time.sleep(0.1)
            result = self.gw.query_order(last_order_id)
            if not result.success:
                status_str = f"query_failed: {result.error_msg}"
                continue
            status_str = result.status
            executed = (float(result.executed_qty)
                        if result.executed_qty not in ("", "0") else 0.0)
            avg = (float(result.avg_price)
                   if result.avg_price not in ("", "0") else 0.0)
            if executed > 0.0:
                fill_qty = executed
                fill_price = avg or fill_price
            if result.status == "FILLED":
                fill_qty = executed or quantity
                break
            # PARTIALLY_FILLED / NEW: keep polling for the remainder until the
            # deadline, but we have already captured what filled so far.

        if fill_qty > 0.0 and fill_price <= 0.0:
            # The venue reported a fill quantity but not a usable average price
            # (e.g. avg_price is the '0' sentinel before it aggregates). Fall back
            # to the current book price for the side so the fill is BOOKED rather
            # than silently dropped by PositionManager's price>0 guard (mirrors the
            # resting-limit fill path's meta-price fallback).
            book = self.last_book.get(symbol)
            if book is not None and book.bids and book.asks:
                fill_price = book.get_best_ask() if side == Side.BUY else book.get_best_bid()

        if fill_qty > 0.0:
            # Book exactly what executed. We stop polling at the deadline and
            # treat the order as done (FILLED is terminal so the strategy can
            # re-target the remainder next tick if it still needs to).
            if fill_qty < quantity:
                logging.warning("[TradingEngine] market order %s partial fill | "
                                "%.6f of %.6f filled (status=%s)",
                                last_order_id, fill_qty, quantity, status_str)
            order_event = OrderEvent(
                contract_name=symbol,
                order_id=str(last_order_id),
                execution_type=ExecutionType.TRADE,
                status=OrderStatus.FILLED,
            )
            order_event.side = side
            order_event.last_filled_price = fill_price
            order_event.last_filled_quantity = fill_qty
            order_event.order_type = "MARKET"   # taker fill
        else:
            # Nothing executed (query kept failing or order never filled) — emit a
            # CANCELED so the strategy clears its pending flag and can retry.
            logging.warning("[TradingEngine] market order %s not filled | status=%s",
                            last_order_id, status_str)
            order_event = OrderEvent(
                contract_name=symbol,
                order_id=str(last_order_id),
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

    # ── Two-sided quote management (market maker) ─────────────────────────────

    def replace_quotes(self, symbol: str, quotes: list[tuple[Side, float, float]]) -> bool:
        """Atomically refresh the resting quotes for a symbol (cancel + place).

        ``quotes`` is a list of ``(side, price, size)`` post-only orders. Returns
        True if at least one new quote rested. If trading is halted, all resting
        quotes are pulled and nothing is placed.
        """
        symbol = symbol.upper()
        if self.is_kill_switch_active() or self._is_circuit_breaker_active():
            self.cancel_quotes(symbol)
            return False

        # Time the full requote (cancel + place) — this is the "quoting speed"
        # the desk watches: how long to refresh a two-sided quote. Per-order
        # publishes are suppressed so the timer measures routing, not disk I/O.
        new_ids: list[str] = []
        self._suppress_publish = True
        try:
            with self.latency.timer("quote_submit"):
                self.cancel_quotes(symbol)
                for side, price, size in quotes:
                    if size <= 0:
                        continue
                    if self.place_limit_order(symbol=symbol, side=side, price=price,
                                              quantity=size, post_only=True):
                        new_ids.append(str(self.order_manager.last_order_id))
        finally:
            self._suppress_publish = False

        if new_ids:
            self._resting_quotes[symbol] = new_ids
        self.publish_dashboard_state()   # one publish for the whole requote
        return bool(new_ids)

    def cancel_quotes(self, symbol: str) -> None:
        symbol = symbol.upper()
        for order_id in self._resting_quotes.pop(symbol, []):
            self._cancel_quote(order_id)

    def _fill_fee(self, order_event: OrderEvent) -> float:
        """Fee for a fill: maker rate for a resting LIMIT, taker for a MARKET.
        Negative maker bps model a rebate. Returns exactly 0 when the relevant
        rate is 0 (fee-free path stays byte-identical even on a bad price)."""
        is_maker = getattr(order_event, "order_type", None) == "LIMIT"
        fee_bps = self.maker_fee_bps if is_maker else self.taker_fee_bps
        if fee_bps == 0.0:
            return 0.0
        notional = abs(order_event.last_filled_price * order_event.last_filled_quantity)
        return notional * fee_bps / 10_000.0

    def has_resting_quotes(self, symbol: str) -> bool:
        return bool(self._resting_quotes.get(symbol.upper()))

    def resting_quote_count(self, symbol: str) -> int:
        return len(self._resting_quotes.get(symbol.upper(), []))

    def liquidation_snapshot(self) -> dict:
        """Cost to flatten current inventory at market *right now* by walking the
        book — what it would cost to stop quoting and go to the sidelines."""
        by_symbol: dict[str, dict] = {}
        total_cost = 0.0
        for symbol, book in self.last_book.items():
            position = self.position_manager.get_position(symbol)
            if abs(position) < 1e-12 or not book.bids or not book.asks:
                continue
            mid = 0.5 * (book.get_best_bid() + book.get_best_ask())
            bids = [(lvl.price, lvl.size) for lvl in book.bids]
            asks = [(lvl.price, lvl.size) for lvl in book.asks]
            lc = liquidation_cost(position, mid, bids, asks, self.taker_fee_bps)
            by_symbol[symbol] = lc
            total_cost += lc["total_cost"]
        return {"by_symbol": by_symbol, "total_cost": total_cost}

    # ── Feed health watchdog ──────────────────────────────────────────────────

    def feed_age_seconds(self) -> float:
        if self._last_orderbook_time is None:
            return 0.0
        return max(0.0, self._feed_clock() - self._last_orderbook_time)

    def is_feed_stale(self) -> bool:
        if self.max_feed_age_seconds <= 0.0 or self._last_orderbook_time is None:
            return False
        return self.feed_age_seconds() > self.max_feed_age_seconds

    def _check_feed_staleness(self) -> bool:
        """Pull resting quotes when the feed goes stale; log the transition once."""
        stale = self.is_feed_stale()
        if stale and not self._feed_stale:
            logging.warning(
                "[TradingEngine] FEED STALE | age=%.1fs > %.1fs — pulling quotes",
                self.feed_age_seconds(), self.max_feed_age_seconds)
            for symbol in list(self._resting_quotes):
                self.cancel_quotes(symbol)
            self._feed_stale = True
        elif not stale and self._feed_stale:
            logging.info("[TradingEngine] feed recovered | age=%.1fs", self.feed_age_seconds())
            self._feed_stale = False
        return stale

    def _cancel_quote(self, order_id: str) -> None:
        # Fire-and-forget cancel; the REST fill poll reconciles the terminal
        # status (CANCELED, or FILLED if it filled during the cancel race), so a
        # fill is never lost even though we stop treating it as an active quote.
        try:
            self.order_manager.cancel_order(order_id)
        except Exception:
            logging.exception("[TradingEngine] cancel quote %s failed", order_id)

    def _forget_quote(self, order_id: str, status_name: str) -> None:
        if status_name not in ("FILLED", "CANCELED", "EXPIRED", "REJECTED",
                               "FAILED", "EXPIRED_IN_MATCH"):
            return
        for ids in self._resting_quotes.values():
            if order_id in ids:
                ids.remove(order_id)

    # ── Kill switch + exit monitor ────────────────────────────────────────────

    def _is_circuit_breaker_active(self) -> bool:
        # Any critical risk-limit breach (leverage, exposure, drawdown, daily
        # loss, ...) halts new orders — not just the legacy drawdown threshold.
        # Uses the flag cached by update_risk() (current as of the tick) so we do
        # not re-run check_limits on every order placement.
        if self._halt_active:
            return True
        if self.circuit_breaker_pct <= 0.0:
            return False
        return abs(self.risk_manager.get_max_drawdown_pct()) >= self.circuit_breaker_pct

    def is_trading_halted(self) -> bool:
        """True if new orders are blocked (kill switch or a critical risk breach).
        Strategies check this to stand down instead of churning the requote path."""
        return self.is_kill_switch_active() or self._is_circuit_breaker_active()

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
                order_event.order_type = "LIMIT"   # resting GTX → maker fill
                self.on_execution(order_event)

            elif result.status in ("CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"):
                del self._pending_limit_orders[order_id_str]
                # A resting order can be CANCELED after a PARTIAL fill (a normal
                # requote/cancel race). Book the executed portion first so the
                # PositionManager stays in sync with the real exchange position,
                # then emit the CANCELED for bookkeeping. Discarding it would let
                # our tracked position drift from the exchange.
                executed = (float(result.executed_qty)
                            if result.executed_qty not in ("", "0") else 0.0)
                if executed > 0.0:
                    fill_price = (float(result.avg_price)
                                  if result.avg_price not in ("", "0") else meta["price"])
                    partial = OrderEvent(
                        contract_name=meta["symbol"],
                        order_id=order_id_str,
                        execution_type=ExecutionType.TRADE,
                        status=OrderStatus.FILLED,
                    )
                    partial.side = meta["side"]
                    partial.last_filled_price = fill_price
                    partial.last_filled_quantity = executed
                    partial.order_type = "LIMIT"   # resting GTX -> maker fill
                    self.on_execution(partial)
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
        # Force the final canceled/flat state past the publish throttle.
        self.publish_dashboard_state(force=True)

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
        symbol = analytics.get("symbol")
        if symbol:
            self.symbol_analytics[symbol] = dict(analytics)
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
        self.risk_manager.on_positions_update(
            self.position_manager.get_positions_snapshot(), equity)
        self.risk_manager.on_turnover_update(
            self.position_manager.get_total_traded_volume(),
            self.position_manager.get_trade_count(),
            total_fees=self.position_manager.get_total_fees())
        # Evaluate the (potentially expensive) limit checks once per cycle.
        self._halt_active = self.risk_manager.is_halt_required()
        self.publish_dashboard_state()
        return equity

    def publish_dashboard_state(self, force: bool = False) -> None:
        # During a requote we defer publishing so the quote-speed timer reflects
        # order routing, not dashboard serialization; one publish follows after.
        if self._suppress_publish and not force:
            self._dashboard_dirty = True
            return
        # Coalesce writes: the hot path may call this many times per tick, but we
        # only serialize + write JSON (and recompute the expensive risk snapshot)
        # at most every `publish_min_interval` seconds unless forced.
        self._dashboard_dirty = True
        now = time.time()
        if not force and (now - self._last_publish_time) < self._publish_min_interval:
            return
        self._last_publish_time = now
        self._dashboard_dirty = False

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
                "feed_age_seconds":        self.feed_age_seconds(),
                "feed_stale":              self._feed_stale,
                "max_feed_age_seconds":    self.max_feed_age_seconds,
            },
            positions=self.position_manager.get_positions_snapshot(),
            orders=self.get_order_history(),
            analytics=self.strategy_analytics,
            symbol_analytics=self.symbol_analytics,
            risk=self.risk_manager.get_risk_snapshot(),
            latency=self.latency.snapshot(),
            markout=self.markout.snapshot(),
            liquidation=self.liquidation_snapshot(),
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
