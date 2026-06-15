"""
Backtest trading engine.

Mirrors the live engine's behaviour but takes a SimulatedGateway (callback
pattern, synchronous replay) rather than the live Rust MarketDataFeed (polling
pattern), so the same strategy and risk code runs unchanged in the backtest.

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
import time
from datetime import datetime
import json
from pathlib import Path
from typing import Protocol

from backtest.common.interface_book import OrderBook, VenueOrderBook
from backtest.common.interface_order import ExecutionType, OrderEvent, Side
from backtest.common.interface_trade import AggTrade
from monitoring.dashboard_store import DashboardStore
from analytics.latency import LatencyMonitor
from analytics.market_impact import liquidation_cost
from analytics.markout import MarkoutMonitor, coerce_event_seconds
from engine.order_manager import OrderManager
from risk.position_manager import PositionManager
from risk.risk_manager import RiskLimits, RiskManager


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
        risk_limits: RiskLimits | None = None,
        periods_per_year: float | None = None,
        risk_sample_interval: float = 0.0,
        publish_min_interval: float = 0.0,
        max_feed_age_seconds: float = 0.0,
        feed_clock=time.time,
        maker_fee_bps: float = 0.0,
        taker_fee_bps: float = 0.0,
        enable_publish: bool = True,
        equity_history: int | None = None,
    ) -> None:
        # Headless backtests (the runner) disable dashboard publishing: writing the
        # full JSON state on every fill/requote dominates a long replay and is not
        # needed when no one is watching. The demo/interactive runs keep it on.
        self._publish_enabled: bool = enable_publish
        self.gateway: Gateway = gateway
        self.strategy: Strategy = strategy
        self.order_manager: OrderManager = order_manager
        self.position_manager: PositionManager = PositionManager(
            initial_capital=initial_capital
        )
        limits = risk_limits or RiskLimits()
        if circuit_breaker_pct > 0.0 and limits.max_drawdown_pct is None:
            limits.max_drawdown_pct = circuit_breaker_pct
        risk_kwargs = {"limits": limits, "periods_per_year": periods_per_year,
                       "sample_interval_seconds": risk_sample_interval}
        if equity_history is not None:
            risk_kwargs["equity_history"] = equity_history
        self.risk_manager: RiskManager = RiskManager(**risk_kwargs)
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
        # Per-symbol analytics so a multi-symbol quoter shows every instrument,
        # not just whichever updated last (the flat dict above is kept for the
        # generic single-symbol analytics card / backward compatibility).
        self.symbol_analytics: dict[str, dict] = {}
        self.local_order_id: int = 0
        self._callbacks_registered: bool = False
        # Resting market-making quotes per symbol: symbol → [order_id, ...]
        self._resting_quotes: dict[str, list[str]] = {}
        # Tick-to-decision latency + throughput (surfaced on the dashboard).
        self.latency = LatencyMonitor()
        # Fill-quality (markout) monitor + last event time per symbol.
        self.markout = MarkoutMonitor()
        self._last_event_ts: dict[str, float] = {}
        # Feed-health watchdog: if no fresh book arrives within
        # max_feed_age_seconds, the feed is stale and resting quotes are pulled
        # (0 disables — used by the synchronous backtester where it is meaningless).
        self.max_feed_age_seconds = max_feed_age_seconds
        self._feed_clock = feed_clock
        self._last_orderbook_time: float | None = None
        self._feed_stale: bool = False
        # Cached halt flag — recomputed once per update_risk() rather than on every
        # order placement (check_limits ran 3×/requote before this).
        self._halt_active: bool = False
        # Maker/taker fees in bps (0 = fee-free, byte-identical to before).
        self.maker_fee_bps = maker_fee_bps
        self.taker_fee_bps = taker_fee_bps
        # Dashboard write coalescing (0.0 == publish every call, for fast replays).
        self._publish_min_interval = publish_min_interval
        self._last_publish_time: float = 0.0
        self._dashboard_dirty: bool = False
        # Coalesce per-order publishes during a requote (see replace_quotes).
        self._suppress_publish = False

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
        # Flush any state the publish throttle coalesced away on the previous tick
        # (this engine has no background flusher like the live poll loop).
        if self._dashboard_dirty:
            self.publish_dashboard_state()
        self.latency.mark_event()
        # Check the gap since the previous book BEFORE stamping this one: if the
        # feed went quiet long enough, the resting quotes are stale — pull them.
        self._check_feed_staleness()
        self._last_orderbook_time = self._feed_clock()
        book = venue_order_book.get_book()
        symbol = book.contract_name
        self.last_book[symbol] = book

        # Feed the markout monitor the current mid at this event time.
        event_ts = coerce_event_seconds(book.timestamp)
        self._last_event_ts[symbol] = event_ts
        self.markout.on_mid(symbol, 0.5 * (book.get_best_bid() + book.get_best_ask()), event_ts)

        # Time the full tick→decision path (mark-to-market + strategy quoting).
        with self.latency.timer("tick_to_decision"):
            self.mark_to_market_from_orderbook(book)
            self.strategy.on_orderbook(venue_order_book)

    def on_agg_trade(self, trade: AggTrade) -> None:
        self.strategy.on_agg_trade(trade)

    def on_execution(self, order_event: OrderEvent) -> None:
        logging.debug("[TradingEngine] on_execution | %s", order_event)
        self.record_order_event(order_event)
        self._forget_quote(order_event.order_id, order_event.status.name)

        if order_event.execution_type == ExecutionType.TRADE:
            # Resting-order fills are emitted by the gateway at the START of a bar,
            # before on_orderbook stamps _last_event_ts for that bar. Refresh the
            # event time from the gateway's current book so the markout horizon is
            # anchored at the fill bar (not the previous one).
            _cur = getattr(self.gateway, "order_books", {}).get(order_event.contract_name)
            if _cur is not None:
                self._last_event_ts[order_event.contract_name] = coerce_event_seconds(_cur.timestamp)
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
            # Sample the equity curve EXACTLY ONCE per fill (a flattening fill marks
            # to the fill price then samples inside mark_to_market_at_price). Two
            # update_risk() calls would append a duplicate equity point and a spurious
            # 0.0 return, biasing vol/VaR/Sharpe downward on the backtest path.
            if self.position_manager.get_position(order_event.contract_name) == 0:
                self.mark_to_market_at_price(
                    symbol=order_event.contract_name,
                    mtm_price=order_event.last_filled_price,
                )
            else:
                self.update_risk()

        self.strategy.on_execution(order_event)
        self.publish_dashboard_state()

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

    # ── Two-sided quote management (market maker) ─────────────────────────────

    def replace_quotes(self, symbol: str, quotes: list[tuple[Side, float, float]]) -> bool:
        """Atomically refresh the resting quotes for a symbol (cancel + place)."""
        symbol = symbol.upper()
        if self.is_kill_switch_active() or self._is_circuit_breaker_active():
            self.cancel_quotes(symbol)
            return False

        # Time the full requote (cancel + place) — the "quoting speed" metric.
        # Per-order publishes are suppressed so the timer measures routing only.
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
                        order_id = getattr(self.order_manager, "last_order_id", None)
                        if order_id is not None:
                            new_ids.append(str(order_id))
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
        cancel = getattr(self.order_manager, "cancel_order", None)
        if cancel is None:
            return
        try:
            cancel(order_id)
        except Exception:
            logging.exception("[TradingEngine] cancel quote %s failed", order_id)

    def _forget_quote(self, order_id, status_name: str) -> None:
        if status_name not in ("FILLED", "CANCELED", "EXPIRED", "REJECTED",
                               "FAILED", "EXPIRED_IN_MATCH"):
            return
        order_id = str(order_id)
        for ids in self._resting_quotes.values():
            if order_id in ids:
                ids.remove(order_id)

    def _is_circuit_breaker_active(self) -> bool:
        # Use the flag cached by update_risk() (exposure does not change between
        # marks/fills, so this is current as of the tick and avoids re-running
        # check_limits on every order). The drawdown fallback is a cheap read.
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
        symbol = analytics.get("symbol")
        if symbol:
            self.symbol_analytics[symbol] = dict(analytics)
        self.publish_dashboard_state()

    def set_strategy_analytics(self, name: str, value) -> None:
        self.strategy_analytics[name] = value
        self.publish_dashboard_state()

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
        if not self._publish_enabled:
            return   # headless backtest: skip all state-building and disk I/O
        self._dashboard_dirty = True
        if self._suppress_publish and not force:
            return   # deferred during a requote; one publish follows after
        if self._publish_min_interval > 0.0 and not force:
            now = time.time()
            if (now - self._last_publish_time) < self._publish_min_interval:
                return
            self._last_publish_time = now
        self._dashboard_dirty = False

        self.dashboard_store.publish(
            summary={
                "initial_capital": self.position_manager.initial_capital,
                "equity": self.position_manager.get_equity(),
                "total_pnl": self.position_manager.get_total_pnl(),
                "realized_pnl": self.position_manager.total_realized_pnl,
                "unrealized_pnl": self.position_manager.total_unrealized_pnl,
                "current_drawdown": self.risk_manager.get_current_drawdown(),
                "current_drawdown_pct": self.risk_manager.get_current_drawdown_pct(),
                "max_drawdown": self.risk_manager.get_max_drawdown(),
                "max_drawdown_pct": self.risk_manager.get_max_drawdown_pct(),
                "equity_curve": self.risk_manager.get_equity_curve()[-1000:],
                "circuit_breaker_active": self._is_circuit_breaker_active(),
                "circuit_breaker_pct": self.circuit_breaker_pct,
                "feed_age_seconds": self.feed_age_seconds(),
                "feed_stale": self._feed_stale,
                "max_feed_age_seconds": self.max_feed_age_seconds,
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
