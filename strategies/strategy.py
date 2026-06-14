"""
Configurable market microstructure strategies.

The engines call the same three callbacks for live trading and backtesting:
    set_trading_engine(engine)
    on_orderbook(venue_order_book)
    on_agg_trade(trade)
    on_execution(order_event)

This module keeps that interface stable while making the strategy layer easier
to swap, tune, and backtest. The design uses a clean separation of concerns:
separate market-state/feature construction from forecast generation, then keep
execution/risk handling in one shared shell.
"""

from __future__ import annotations

import logging
import math
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, fields
from typing import Any

from backtest.common.interface_book import OrderBook, VenueOrderBook
from backtest.common.interface_order import OrderEvent, Side
from backtest.common.interface_trade import AggTrade
from strategies.quoting import AvellanedaStoikovQuoter, QuoteConfig


TERMINAL_ORDER_STATUSES = {
    "FILLED",
    "CANCELED",
    "FAILED",
    "EXPIRED",
    "EXPIRED_IN_MATCH",
    "REJECTED",
}


def _safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    if abs(denominator) < 1e-12:
        return default
    return numerator / denominator


def _clip(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _coerce_timestamp_seconds(timestamp: float) -> float:
    # Live books arrive in ms; the simple backtest uses small bar indices.
    if timestamp > 1_000_000_000_000:
        return timestamp / 1000.0
    return float(timestamp)


def _mean(values) -> float:
    values = list(values)
    if not values:
        return 0.0
    return sum(values) / len(values)


def _std(values) -> float:
    values = list(values)
    if len(values) < 2:
        return 0.0
    avg = _mean(values)
    variance = sum((value - avg) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(max(variance, 0.0))


def _filter_dataclass_kwargs(dataclass_type, kwargs: dict[str, Any]) -> dict[str, Any]:
    allowed = {field.name for field in fields(dataclass_type)}
    return {key: value for key, value in kwargs.items() if key in allowed}


@dataclass(frozen=True)
class MarketSnapshot:
    symbol: str
    timestamp: float
    bid: float
    ask: float
    bid_size: float
    ask_size: float
    mid_price: float
    spread: float
    spread_bps: float
    top_imbalance: float
    depth_bid_size: float
    depth_ask_size: float
    depth_imbalance: float
    microprice: float
    microprice_bps: float
    vamp: float
    vamp_bps: float

    @staticmethod
    def _side_depth_vwap(levels, notional: float, max_levels: int) -> tuple[float, float]:
        """Volume-weighted price and filled size walking one side of the book.

        Walks out to ``notional`` (currency), partial-filling the level that
        crosses it; if ``notional <= 0`` it simply uses the first ``max_levels``
        levels. Returns ``(vwap, filled_size)`` — (0, 0) if the side is empty.
        """
        cum_size = 0.0
        cum_cost = 0.0
        remaining = notional
        for level in levels[:max_levels]:
            price = float(level.price)
            size = float(level.size)
            if price <= 0.0 or size <= 0.0:
                continue
            level_notional = price * size
            if notional > 0.0 and remaining < level_notional:
                take_size = remaining / price
            else:
                take_size = size
            cum_size += take_size
            cum_cost += price * take_size
            remaining -= price * take_size
            if notional > 0.0 and remaining <= 0.0:
                break
        if cum_size <= 0.0:
            return 0.0, 0.0
        return cum_cost / cum_size, cum_size

    @classmethod
    def from_order_book(cls, book: OrderBook, depth_levels: int,
                        vamp_notional: float = 0.0) -> "MarketSnapshot":
        bid = float(book.get_best_bid())
        ask = float(book.get_best_ask())
        bid_size = float(book.bids[0].size)
        ask_size = float(book.asks[0].size)
        mid_price = (bid + ask) / 2.0
        spread = ask - bid
        spread_bps = _safe_div(spread, mid_price) * 10_000.0

        bid_depth = sum(float(level.size) for level in book.bids[:depth_levels])
        ask_depth = sum(float(level.size) for level in book.asks[:depth_levels])
        top_imbalance = _safe_div(bid_size - ask_size, bid_size + ask_size)
        depth_imbalance = _safe_div(bid_depth - ask_depth, bid_depth + ask_depth)

        microprice = _safe_div(
            ask * bid_size + bid * ask_size,
            bid_size + ask_size,
            default=mid_price,
        )
        microprice_bps = _safe_div(microprice - mid_price, mid_price) * 10_000.0

        # VAMP (volume-adjusted mid price): the microprice
        # generalized to depth. Take each side's depth-VWAP (out to vamp_notional,
        # or depth_levels levels when 0) and size-weight by the OPPOSITE side, so a
        # heavier bid pulls fair value up toward the ask. With one level it reduces
        # exactly to the microprice; deeper, it integrates book pressure.
        vwap_bid, qb = cls._side_depth_vwap(book.bids, vamp_notional, depth_levels)
        vwap_ask, qa = cls._side_depth_vwap(book.asks, vamp_notional, depth_levels)
        if qb + qa > 0.0 and vwap_bid > 0.0 and vwap_ask > 0.0:
            vamp = (vwap_ask * qb + vwap_bid * qa) / (qb + qa)
        else:
            vamp = mid_price
        vamp_bps = _safe_div(vamp - mid_price, mid_price) * 10_000.0

        return cls(
            symbol=book.contract_name,
            timestamp=_coerce_timestamp_seconds(float(book.timestamp)),
            bid=bid,
            ask=ask,
            bid_size=bid_size,
            ask_size=ask_size,
            mid_price=mid_price,
            spread=spread,
            spread_bps=spread_bps,
            top_imbalance=top_imbalance,
            depth_bid_size=bid_depth,
            depth_ask_size=ask_depth,
            depth_imbalance=depth_imbalance,
            microprice=microprice,
            microprice_bps=microprice_bps,
            vamp=vamp,
            vamp_bps=vamp_bps,
        )


@dataclass
class BaseStrategyConfig:
    name: str = "BaseMicrostructureStrategy"
    trade_quantity: float = 0.001
    max_position: float | None = None
    depth_levels: int = 5
    max_spread_bps: float = 5.0
    maker_offset_bps: float = 0.0
    min_trade_interval_seconds: float = 2.0
    trade_on_first_signal: bool = True
    flatten_on_neutral: bool = True
    neutral_exit_uses_market: bool = False
    stop_loss_bps: float = 15.0
    take_profit_bps: float = 0.0
    history_size: int = 300
    trade_flow_window: int = 50
    signal_history_limit: int = 20_000
    log_interval_seconds: float = 1.0


class BaseMicrostructureStrategy:
    config_type = BaseStrategyConfig

    def __init__(self, config: BaseStrategyConfig | None = None, **kwargs) -> None:
        if config is None:
            config = self.config_type(**_filter_dataclass_kwargs(self.config_type, kwargs))

        if config.trade_quantity <= 0:
            raise ValueError("trade_quantity must be positive")
        if config.max_position is not None and config.max_position <= 0:
            raise ValueError("max_position must be positive when provided")
        if config.depth_levels <= 0:
            raise ValueError("depth_levels must be positive")

        self.config = config
        self.name = config.name
        self.trading_engine = None

        self.mid_prices: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=max(2, self.config.history_size))
        )
        self.trade_flow: dict[str, deque[tuple[float, float]]] = defaultdict(
            lambda: deque(maxlen=max(1, self.config.trade_flow_window))
        )
        self.last_snapshot: dict[str, MarketSnapshot] = {}
        self.last_signal: dict[str, int] = {}
        self.last_trade_time: dict[str, float] = {}
        self.last_log_time: dict[str, float] = {}
        self.has_pending_order: dict[str, bool] = defaultdict(bool)
        # Bounded ring buffer: O(1) append, auto-drops the oldest. (A plain list
        # trimmed with del list[:k] each tick is O(n) per tick -> O(n^2) over a
        # long backtest; the deque keeps a month of 1-min ticks cheap.)
        self.signal_history: deque[dict[str, Any]] = deque(
            maxlen=max(1, config.signal_history_limit)
        )

    def set_trading_engine(self, trading_engine) -> None:
        self.trading_engine = trading_engine

    def on_orderbook(self, venue_order_book: VenueOrderBook) -> None:
        if self.trading_engine is None:
            return

        book = venue_order_book.get_book()
        snapshot = MarketSnapshot.from_order_book(book, self.config.depth_levels)
        symbol = snapshot.symbol

        prices = self.mid_prices[symbol]
        previous_mid = prices[-1] if prices else snapshot.mid_price
        prices.append(snapshot.mid_price)
        self.last_snapshot[symbol] = snapshot

        if self._maybe_risk_exit(symbol, snapshot):
            return

        signal, features = self.compute_signal(symbol, snapshot)
        features = dict(features)
        features["mid_return_bps"] = _safe_div(
            snapshot.mid_price - previous_mid,
            previous_mid,
        ) * 10_000.0

        self._record_signal(snapshot, signal, features)
        self._publish_analytics(snapshot, signal, features)

        if not features.get("ready", True):
            self._log_waiting(symbol, features.get("reason", "warming_up"))
            return

        self._trade_to_signal(symbol, signal, snapshot, features)

    def on_agg_trade(self, trade: AggTrade) -> None:
        direction = 1.0 if trade.is_buy() else -1.0
        self.trade_flow[trade.contract_name].append(
            (time.time(), direction * float(trade.size))
        )

    def on_execution(self, order_event: OrderEvent) -> None:
        if order_event.status.name in TERMINAL_ORDER_STATUSES:
            self.has_pending_order[order_event.contract_name] = False

    def compute_signal(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
    ) -> tuple[int, dict[str, Any]]:
        raise NotImplementedError

    def get_signal_history(self) -> list[dict[str, Any]]:
        return list(self.signal_history)

    def _trade_to_signal(
        self,
        symbol: str,
        signal: int,
        snapshot: MarketSnapshot,
        features: dict[str, Any],
    ) -> None:
        if signal == 0 and not self.config.flatten_on_neutral:
            self.last_signal[symbol] = signal
            return

        previous_signal = self.last_signal.get(symbol)
        if previous_signal is None:
            self.last_signal[symbol] = signal
            if not self.config.trade_on_first_signal:
                return
        elif signal != previous_signal:
            self.last_signal[symbol] = signal

        if signal != 0 and snapshot.spread_bps > self.config.max_spread_bps:
            return

        if self.has_pending_order[symbol]:
            logging.info("[%s] signal ignored while order is pending | %s", self.name, symbol)
            return

        now = snapshot.timestamp
        if now - self.last_trade_time.get(symbol, -math.inf) < self.config.min_trade_interval_seconds:
            return

        target_position = self._target_position(signal)
        current_position = self.trading_engine.get_position(symbol)
        if current_position * target_position < 0:
            target_position = 0.0
        order_quantity = target_position - current_position
        if abs(order_quantity) < 1e-9:
            return

        if signal == 0 and self.config.neutral_exit_uses_market:
            self._place_market_to_target(symbol, target_position)
            self.last_trade_time[symbol] = now
            return

        side = Side.BUY if order_quantity > 0 else Side.SELL
        quantity = abs(order_quantity)
        limit_price = self._maker_price(snapshot, side)

        logging.info(
            "[%s] signal=%s | %s mid=%.2f spread=%.3fbps qty=%.6f price=%.2f features=%s",
            self.name,
            self._format_signal(signal),
            symbol,
            snapshot.mid_price,
            snapshot.spread_bps,
            quantity,
            limit_price,
            {key: features[key] for key in sorted(features) if key != "ready"},
        )

        order_sent = self.trading_engine.place_limit_order(
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=limit_price,
            post_only=True,
        )
        if order_sent:
            self.has_pending_order[symbol] = True
            self.last_trade_time[symbol] = now

    def _maybe_risk_exit(self, symbol: str, snapshot: MarketSnapshot) -> bool:
        position = self.trading_engine.get_position(symbol)
        if abs(position) < 1e-9:
            return False

        average_entry = self.trading_engine.get_average_entry_price(symbol)
        if average_entry <= 0:
            return False

        exit_price = snapshot.bid if position > 0 else snapshot.ask
        if position > 0:
            pnl_bps = (exit_price / average_entry - 1.0) * 10_000.0
        else:
            pnl_bps = (average_entry / exit_price - 1.0) * 10_000.0

        if self.config.stop_loss_bps > 0 and pnl_bps <= -self.config.stop_loss_bps:
            logging.warning(
                "[%s] stop loss | %s position=%.6f pnl=%.2fbps",
                self.name,
                symbol,
                position,
                pnl_bps,
            )
            self._place_market_to_target(symbol, 0.0)
            return True

        if self.config.take_profit_bps > 0 and pnl_bps >= self.config.take_profit_bps:
            logging.info(
                "[%s] take profit | %s position=%.6f pnl=%.2fbps",
                self.name,
                symbol,
                position,
                pnl_bps,
            )
            self._place_market_to_target(symbol, 0.0)
            return True

        return False

    def _place_market_to_target(self, symbol: str, target_position: float) -> bool:
        current_position = self.trading_engine.get_position(symbol)
        order_quantity = target_position - current_position
        if abs(order_quantity) < 1e-9:
            return False

        side = Side.BUY if order_quantity > 0 else Side.SELL
        quantity = abs(order_quantity)
        self.has_pending_order[symbol] = True
        order_sent = self.trading_engine.place_market_order(
            symbol=symbol,
            side=side,
            quantity=quantity,
        )
        if not order_sent:
            self.has_pending_order[symbol] = False
        return order_sent

    def _maker_price(self, snapshot: MarketSnapshot, side: Side) -> float:
        offset = self.config.maker_offset_bps / 10_000.0
        if side == Side.BUY:
            return snapshot.bid * (1.0 - offset)
        return snapshot.ask * (1.0 + offset)

    def _target_position(self, signal: int) -> float:
        target = signal * self.config.trade_quantity
        max_position = self.config.max_position
        if max_position is None:
            max_position = self.config.trade_quantity
        return _clip(target, -max_position, max_position)

    def _trade_flow_imbalance(self, symbol: str) -> float:
        flows = self.trade_flow[symbol]
        gross = sum(abs(quantity) for _, quantity in flows)
        return _safe_div(sum(quantity for _, quantity in flows), gross)

    def _record_signal(
        self,
        snapshot: MarketSnapshot,
        signal: int,
        features: dict[str, Any],
    ) -> None:
        row = {
            "timestamp": snapshot.timestamp,
            "strategy": self.name,
            "symbol": snapshot.symbol,
            "mid_price": snapshot.mid_price,
            "signal": signal,
            "spread_bps": snapshot.spread_bps,
            "top_imbalance": snapshot.top_imbalance,
            "depth_imbalance": snapshot.depth_imbalance,
            "microprice_bps": snapshot.microprice_bps,
        }
        for key, value in features.items():
            if isinstance(value, (int, float, str, bool)) or value is None:
                row[key] = value
        self.signal_history.append(row)   # deque(maxlen) drops the oldest in O(1)

    def _publish_analytics(
        self,
        snapshot: MarketSnapshot,
        signal: int,
        features: dict[str, Any],
    ) -> None:
        analytics = {
            "strategy": self.name,
            "symbol": snapshot.symbol,
            "mid_price": snapshot.mid_price,
            "best_bid": snapshot.bid,
            "best_ask": snapshot.ask,
            "spread_bps": snapshot.spread_bps,
            "top_imbalance": snapshot.top_imbalance,
            "depth_imbalance": snapshot.depth_imbalance,
            "microprice_bps": snapshot.microprice_bps,
            "signal": self._format_signal(signal),
            "signal_value": signal,
            "current_position": self.trading_engine.get_position(snapshot.symbol),
            "target_position": self._target_position(signal),
            "pending_order": self.has_pending_order[snapshot.symbol],
        }
        analytics.update(features)
        self.trading_engine.update_strategy_analytics(analytics)

    def _log_waiting(self, symbol: str, reason: str) -> None:
        now = time.time()
        if now - self.last_log_time.get(symbol, 0.0) < self.config.log_interval_seconds:
            return
        self.last_log_time[symbol] = now
        logging.info("[%s] waiting | %s %s", self.name, symbol, reason)

    def _format_signal(self, signal: int) -> str:
        if signal > 0:
            return "LONG"
        if signal < 0:
            return "SHORT"
        return "FLAT"

    def config_dict(self) -> dict[str, Any]:
        return asdict(self.config)


@dataclass
class MicropriceImbalanceConfig(BaseStrategyConfig):
    name: str = "MicropriceImbalance"
    entry_threshold: float = 0.25
    exit_threshold: float = 0.08
    microprice_threshold_bps: float = 0.05
    ewma_alpha: float = 0.25


class MicropriceImbalanceStrategy(BaseMicrostructureStrategy):
    """Trade with queue imbalance when microprice confirms adverse selection."""

    config_type = MicropriceImbalanceConfig

    def __init__(self, config: MicropriceImbalanceConfig | None = None, **kwargs) -> None:
        super().__init__(config=config, **kwargs)
        self.pressure_ewma: dict[str, float] = defaultdict(float)

    def compute_signal(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
    ) -> tuple[int, dict[str, Any]]:
        config: MicropriceImbalanceConfig = self.config
        half_spread_bps = max(snapshot.spread_bps / 2.0, 0.01)
        microprice_skew = _clip(snapshot.microprice_bps / half_spread_bps, -1.0, 1.0)
        raw_pressure = 0.60 * snapshot.depth_imbalance + 0.40 * microprice_skew

        previous = self.pressure_ewma[symbol]
        pressure = config.ewma_alpha * raw_pressure + (1.0 - config.ewma_alpha) * previous
        self.pressure_ewma[symbol] = pressure

        signal = self.last_signal.get(symbol, 0)
        if pressure > config.entry_threshold and snapshot.microprice_bps > config.microprice_threshold_bps:
            signal = 1
        elif pressure < -config.entry_threshold and snapshot.microprice_bps < -config.microprice_threshold_bps:
            signal = -1
        elif abs(pressure) < config.exit_threshold:
            signal = 0

        return signal, {
            "ready": True,
            "pressure": pressure,
            "raw_pressure": raw_pressure,
            "microprice_skew": microprice_skew,
        }


@dataclass
class LiquidityMeanReversionConfig(BaseStrategyConfig):
    name: str = "LiquidityMeanReversion"
    lookback: int = 60
    entry_z: float = 1.75
    exit_z: float = 0.35
    imbalance_confirmation: float = 0.10
    flatten_on_neutral: bool = True


class LiquidityMeanReversionStrategy(BaseMicrostructureStrategy):
    """Fade stretched short-horizon prices when the queue stops confirming them."""

    config_type = LiquidityMeanReversionConfig

    def compute_signal(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
    ) -> tuple[int, dict[str, Any]]:
        config: LiquidityMeanReversionConfig = self.config
        prices = self.mid_prices[symbol]
        if len(prices) < config.lookback:
            return 0, {
                "ready": False,
                "reason": f"warming_up {len(prices)}/{config.lookback}",
            }

        sample = list(prices)[-config.lookback:]
        rolling_mean = _mean(sample)
        rolling_std = _std(sample)
        z_score = _safe_div(snapshot.mid_price - rolling_mean, rolling_std)

        signal = self.last_signal.get(symbol, 0)
        if z_score > config.entry_z and snapshot.depth_imbalance <= config.imbalance_confirmation:
            signal = -1
        elif z_score < -config.entry_z and snapshot.depth_imbalance >= -config.imbalance_confirmation:
            signal = 1
        elif abs(z_score) <= config.exit_z:
            signal = 0

        return signal, {
            "ready": True,
            "z_score": z_score,
            "rolling_mean": rolling_mean,
            "rolling_std": rolling_std,
        }


@dataclass
class FlowMomentumConfig(BaseStrategyConfig):
    name: str = "FlowMomentum"
    momentum_window: int = 20
    entry_score: float = 0.45
    exit_score: float = 0.12
    return_scale_bps: float = 1.5
    max_spread_bps: float = 4.0


class FlowMomentumStrategy(BaseMicrostructureStrategy):
    """Follow short-horizon momentum only when flow and book pressure do not fight it."""

    config_type = FlowMomentumConfig

    def compute_signal(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
    ) -> tuple[int, dict[str, Any]]:
        config: FlowMomentumConfig = self.config
        prices = self.mid_prices[symbol]
        if len(prices) < config.momentum_window:
            return 0, {
                "ready": False,
                "reason": f"warming_up {len(prices)}/{config.momentum_window}",
            }

        start_price = list(prices)[-config.momentum_window]
        return_bps = (snapshot.mid_price / start_price - 1.0) * 10_000.0
        momentum_score = math.tanh(return_bps / max(config.return_scale_bps, 0.01))
        flow_imbalance = self._trade_flow_imbalance(symbol)
        score = (
            0.60 * momentum_score
            + 0.20 * flow_imbalance
            + 0.20 * snapshot.depth_imbalance
        )

        signal = self.last_signal.get(symbol, 0)
        if score > config.entry_score and snapshot.depth_imbalance > -0.25:
            signal = 1
        elif score < -config.entry_score and snapshot.depth_imbalance < 0.25:
            signal = -1
        elif abs(score) < config.exit_score:
            signal = 0

        return signal, {
            "ready": True,
            "momentum_return_bps": return_bps,
            "momentum_score": momentum_score,
            "trade_flow_imbalance": flow_imbalance,
            "flow_momentum_score": score,
        }


@dataclass
class MarketMakerConfig(BaseStrategyConfig):
    name: str = "AvellanedaStoikovMM"
    # Avellaneda-Stoikov quoting (see quoting.py)
    gamma: float = 12_000.0              # inventory / vol risk aversion
    kappa: float = 8_000.0               # book liquidity (order-arrival intensity)
    time_horizon: float = 1.0
    skew_factor: float = 1.0             # reservation shift in half-spreads at full inventory
    min_half_spread_bps: float = 0.8
    max_half_spread_bps: float = 20.0
    size_skew_intensity: float = 0.6
    # Lean quotes toward a short-horizon signal (book imbalance + microprice
    # pressure) to cut adverse selection; EWMA-smoothed to avoid whipsaw.
    signal_skew_factor: float = 0.5
    signal_ewma_alpha: float = 0.3
    # volatility estimation (per-period return EWMA)
    vol_ewma_lambda: float = 0.94
    variance_floor_bps: float = 0.5      # floor on per-period return vol (bps)
    # requoting discipline: rate limit + a band wide enough that quotes REST
    # long enough to be filled, but tight enough to avoid stale/adverse fills.
    requote_interval_seconds: float = 0.5
    requote_threshold_bps: float = 4.0
    fair_value_source: str = "microprice"  # "microprice", "vamp", or "mid"
    # Target notional for the VAMP depth-walk (0 = use depth_levels of book).
    vamp_notional: float = 0.0
    # Maker fee (bps) → fee-aware inertia floor on the half-spread. 0 =
    # fee-free, so the backtest/test defaults stay byte-identical to before.
    maker_fee_bps: float = 0.0
    # Exchange price increment. Quotes are rounded to this so live (Binance)
    # GTX orders pass the PRICE_FILTER. Leave None for the tick-agnostic
    # simulators; set per-symbol for live trading.
    tick_size: float | None = None
    # market-making overrides of the directional defaults
    max_spread_bps: float = 8.0          # don't quote into a wider/illiquid market
    stop_loss_bps: float = 0.0           # risk handled by inventory cap + RiskManager
    flatten_on_neutral: bool = False


class AvellanedaStoikovMarketMaker(BaseMicrostructureStrategy):
    """Two-sided inventory-skewed market maker.

    Instead of taking a directional view it continuously quotes a bid and an ask
    around a fair value (microprice by default; optionally the depth-integrated
    VAMP or the plain mid), skewing both quotes against inventory and
    widening with volatility. Quotes are post-only (maker), requoted on a fixed
    cadence, and the inventory cap pulls the side that would grow the position.
    This is the canonical desk market-making loop, and it makes the dashboard's
    quoting/inventory panel come alive.
    """

    config_type = MarketMakerConfig

    def __init__(self, config: MarketMakerConfig | None = None, **kwargs) -> None:
        super().__init__(config=config, **kwargs)
        cfg: MarketMakerConfig = self.config
        max_inventory = cfg.max_position if cfg.max_position is not None else cfg.trade_quantity * 10.0
        self.max_inventory = max_inventory
        self.quoter = AvellanedaStoikovQuoter(QuoteConfig(
            quote_size=cfg.trade_quantity,
            target_inventory=0.0,
            max_inventory=max_inventory,
            gamma=cfg.gamma,
            kappa=cfg.kappa,
            time_horizon=cfg.time_horizon,
            skew_factor=cfg.skew_factor,
            min_half_spread_bps=cfg.min_half_spread_bps,
            max_half_spread_bps=cfg.max_half_spread_bps,
            size_skew_intensity=cfg.size_skew_intensity,
            maker_fee_bps=cfg.maker_fee_bps,
            signal_skew_factor=cfg.signal_skew_factor,
        ))
        self.return_var: dict[str, float] = defaultdict(float)
        self._signal_ewma: dict[str, float] = defaultdict(float)
        self._last_requote_time: dict[str, float] = {}
        self._last_quote: dict[str, tuple[float, float]] = {}
        # Quote-uptime: how often we had a live TWO-sided quote (liquidity quality).
        self._uptime_two: dict[str, int] = defaultdict(int)
        self._uptime_total: dict[str, int] = defaultdict(int)

    def compute_signal(self, symbol: str, snapshot: MarketSnapshot) -> tuple[int, dict[str, Any]]:
        # The market maker is non-directional; this keeps the base interface valid.
        return 0, {"ready": True}

    def on_orderbook(self, venue_order_book: VenueOrderBook) -> None:
        if self.trading_engine is None:
            return

        book = venue_order_book.get_book()
        snapshot = MarketSnapshot.from_order_book(book, self.config.depth_levels,
                                                  vamp_notional=self.config.vamp_notional)
        symbol = snapshot.symbol

        prices = self.mid_prices[symbol]
        previous_mid = prices[-1] if prices else snapshot.mid_price
        prices.append(snapshot.mid_price)
        self.last_snapshot[symbol] = snapshot

        # Sample whether we were two-sided as this tick arrived (uptime metric).
        self._sample_quote_uptime(symbol)

        variance = self._update_variance(symbol, snapshot.mid_price, previous_mid)
        inventory = self.trading_engine.get_position(symbol)
        # Fair value: microprice (default, top-of-book size-weighted), VAMP
        # (depth-integrated) or the plain mid.
        source = self.config.fair_value_source
        if source == "vamp":
            fair_value = snapshot.vamp
        elif source == "mid":
            fair_value = snapshot.mid_price
        else:
            fair_value = snapshot.microprice

        signal = self._quote_signal(symbol, snapshot)
        quote = self.quoter.make_quotes(fair_value, variance, inventory,
                                        signal=signal,
                                        tick_size=self.config.tick_size)
        self._publish_quote_analytics(snapshot, quote, variance)
        self._record_quote_signal(snapshot, quote, variance)

        # If trading is halted (kill switch / risk-limit breach), pull our quotes
        # once and stand down — don't churn the requote path every tick. cancel is
        # idempotent, so once the book is empty this is a no-op.
        if getattr(self.trading_engine, "is_trading_halted", lambda: False)():
            self._cancel_quotes(symbol)
            return

        # Stand aside when the market is too wide / illiquid to quote into.
        if snapshot.spread_bps > self.config.max_spread_bps:
            self._cancel_quotes(symbol)
            return

        now = snapshot.timestamp
        if not self._should_requote(symbol, quote, snapshot, now, fair_value):
            return
        self._submit_quotes(symbol, quote, snapshot, now)

    def _quote_signal(self, symbol: str, snapshot: MarketSnapshot) -> float:
        """EWMA-smoothed short-horizon pressure in [-1, 1] used to lean the quotes
        and reduce adverse selection: a blend of depth imbalance (book pressure)
        and microprice deviation (where size-weighted fair value sits vs the mid).
        """
        half_market = max(snapshot.spread_bps / 2.0, 0.1)
        micro_skew = _clip(snapshot.microprice_bps / half_market, -1.0, 1.0)
        raw = _clip(0.6 * snapshot.depth_imbalance + 0.4 * micro_skew, -1.0, 1.0)
        alpha = _clip(self.config.signal_ewma_alpha, 0.0, 1.0)
        prev = self._signal_ewma.get(symbol, 0.0)
        smoothed = alpha * raw + (1.0 - alpha) * prev
        self._signal_ewma[symbol] = smoothed
        return _clip(smoothed, -1.0, 1.0)

    def _sample_quote_uptime(self, symbol: str) -> None:
        """Count this tick, and whether we had a live two-sided quote on it."""
        engine = self.trading_engine
        resting = (engine.resting_quote_count(symbol)
                   if hasattr(engine, "resting_quote_count") else 0)
        self._uptime_total[symbol] += 1
        if resting >= 2:
            self._uptime_two[symbol] += 1

    def quote_uptime_pct(self, symbol: str) -> float:
        """Fraction of ticks this symbol had a two-sided quote resting."""
        total = self._uptime_total.get(symbol, 0)
        return (self._uptime_two.get(symbol, 0) / total) if total else 0.0

    def _update_variance(self, symbol: str, mid: float, previous_mid: float) -> float:
        floor = (self.config.variance_floor_bps / 10_000.0) ** 2
        ret = (mid / previous_mid - 1.0) if previous_mid and previous_mid > 0 else 0.0
        lam = _clip(self.config.vol_ewma_lambda, 0.0, 0.999999)
        previous = self.return_var.get(symbol, floor)
        variance = lam * previous + (1.0 - lam) * ret * ret
        variance = max(variance, floor)
        self.return_var[symbol] = variance
        return variance

    def _should_requote(self, symbol: str, quote, snapshot: MarketSnapshot,
                        now: float, fair_value: float) -> bool:
        # Rate limit so a noisy feed cannot trigger an order storm.
        last_time = self._last_requote_time.get(symbol)
        if last_time is not None and now - last_time < self.config.requote_interval_seconds:
            return False

        # Re-establish quotes after a fill: if fewer sides are resting than we
        # intend to show, refresh immediately (otherwise the book runs one-sided).
        intended = self._intended_sides(quote, snapshot)
        resting = (self.trading_engine.resting_quote_count(symbol)
                   if hasattr(self.trading_engine, "resting_quote_count") else 0)
        if resting < intended:
            return True

        # Otherwise let quotes REST until fair value drifts beyond the band —
        # this is what lets a maker actually get filled, and avoids churn.
        last = self._last_quote.get(symbol)
        if last is None:
            return True
        last_bid, last_ask = last
        if fair_value <= 0:
            return True
        moved_bps = max(abs(quote.bid_price - last_bid),
                        abs(quote.ask_price - last_ask)) / fair_value * 10_000.0
        return moved_bps >= self.config.requote_threshold_bps

    def _intended_sides(self, quote, snapshot: MarketSnapshot) -> int:
        sides = 0
        if quote.bid_size > 0 and quote.bid_price < snapshot.ask:
            sides += 1
        if quote.ask_size > 0 and quote.ask_price > snapshot.bid:
            sides += 1
        return sides

    def _submit_quotes(self, symbol: str, quote, snapshot: MarketSnapshot, now: float) -> None:
        quotes: list[tuple[Side, float, float]] = []
        # Post-only safety: never cross the resting book.
        if quote.bid_size > 0 and quote.bid_price < snapshot.ask:
            quotes.append((Side.BUY, quote.bid_price, quote.bid_size))
        if quote.ask_size > 0 and quote.ask_price > snapshot.bid:
            quotes.append((Side.SELL, quote.ask_price, quote.ask_size))

        if not quotes:
            self._cancel_quotes(symbol)
            return

        placed = self.trading_engine.replace_quotes(symbol, quotes)
        if placed:
            self._last_requote_time[symbol] = now
            self._last_quote[symbol] = (quote.bid_price, quote.ask_price)

    def _cancel_quotes(self, symbol: str) -> None:
        if hasattr(self.trading_engine, "cancel_quotes"):
            self.trading_engine.cancel_quotes(symbol)
        self._last_quote.pop(symbol, None)

    def _publish_quote_analytics(self, snapshot: MarketSnapshot, quote, variance: float) -> None:
        vol_bps = math.sqrt(max(variance, 0.0)) * 10_000.0
        self.trading_engine.update_strategy_analytics({
            "strategy": self.name,
            "symbol": snapshot.symbol,
            "mid_price": snapshot.mid_price,
            "microprice": snapshot.microprice,
            "vamp": snapshot.vamp,
            "fair_value": quote.fair_value,
            "fair_value_source": self.config.fair_value_source,
            "reservation_price": quote.reservation_price,
            "quote_bid": quote.bid_price,
            "quote_ask": quote.ask_price,
            "quote_bid_size": quote.bid_size,
            "quote_ask_size": quote.ask_size,
            "half_spread_bps": quote.half_spread_bps,
            "skew_bps": quote.skew_bps,
            "inventory": quote.inventory,
            "inventory_ratio": quote.inventory_ratio,
            "target_inventory": 0.0,
            "max_inventory": self.max_inventory,
            "return_vol_bps": vol_bps,
            "market_spread_bps": snapshot.spread_bps,
            "quote_uptime_pct": self.quote_uptime_pct(snapshot.symbol),
        })

    def _record_quote_signal(self, snapshot: MarketSnapshot, quote, variance: float) -> None:
        self._record_signal(snapshot, 0, {
            "ready": True,
            "reservation_price": quote.reservation_price,
            "half_spread_bps": quote.half_spread_bps,
            "skew_bps": quote.skew_bps,
            "inventory": quote.inventory,
            "inventory_ratio": quote.inventory_ratio,
            "return_vol_bps": math.sqrt(max(variance, 0.0)) * 10_000.0,
        })


STRATEGY_REGISTRY = {
    "microprice_imbalance": MicropriceImbalanceStrategy,
    "liquidity_mean_reversion": LiquidityMeanReversionStrategy,
    "flow_momentum": FlowMomentumStrategy,
    "inventory_market_maker": AvellanedaStoikovMarketMaker,
}


def available_strategies() -> list[str]:
    return sorted(STRATEGY_REGISTRY)


def create_strategy(strategy_kind: str = "microprice_imbalance", **kwargs) -> BaseMicrostructureStrategy:
    normalized = strategy_kind.lower().replace("-", "_")
    if normalized not in STRATEGY_REGISTRY:
        choices = ", ".join(available_strategies())
        raise ValueError(f"Unknown strategy_kind={strategy_kind!r}. Choices: {choices}")
    return STRATEGY_REGISTRY[normalized](**kwargs)


def Strategy(strategy_kind: str = "microprice_imbalance", **kwargs) -> BaseMicrostructureStrategy:
    """Backward-compatible factory for existing `Strategy(...)` imports."""
    return create_strategy(strategy_kind=strategy_kind, **kwargs)
