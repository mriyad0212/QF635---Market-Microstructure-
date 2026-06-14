r"""
Inventory-aware quoting engine (Avellaneda-Stoikov).

This is the pricing brain a market-making desk uses to answer two questions on
every tick: *where* do I quote, and *how big*? It is pure math — no I/O, no
exchange, no engine — so it is fast and unit-testable, and the same object
serves the live strategy, the backtest, and the demo.

Why return/relative space
-------------------------
The classic Avellaneda-Stoikov formulas are written in absolute price units,
where the risk-aversion ``gamma`` implicitly depends on the asset's price scale.
That breaks the moment you quote BTC (~$100k), ETH (~$3.5k) and SOL (~$160) with
one config. So this implementation works in *relative* (fractional-return)
space: ``variance`` is the per-period variance of returns (dimensionless), and
every spread/skew output is a fraction of fair value. One ``QuoteConfig`` then
behaves identically across instruments — exactly what a multi-asset desk needs.

Model
-----
Given fair value ``s`` (mid, microprice, or depth-VAMP, the caller chooses),
per-period return variance ``sigma^2``, signed inventory ``q`` (base units,
+ long / - short), and a short-horizon signal ``zeta`` in [-1, 1]:

    half_spread_rel = 0.5 * ( gamma * sigma^2 * (T - t)  +  (2 / gamma) * ln(1 + gamma / kappa) )
                            \_____ vol / adverse-selection _____/   \__ liquidity floor __/

    inventory_ratio = clip((q - q*) / max_inventory, -1, 1)        # normalized
    reservation     = s * (1 - inventory_ratio * skew_factor * half_spread_rel
                              + zeta * signal_skew_factor * half_spread_rel)

    bid = reservation - half_spread_rel * s
    ask = reservation + half_spread_rel * s

Reading it like a trader:
- ``kappa`` (order-arrival intensity / book liquidity) sets the *base* spread:
  deeper liquidity → tighter quotes. ``gamma`` * variance *widens* the spread
  when the market is volatile (adverse-selection protection).
- Inventory skews the *reservation price*. Long inventory pushes it below mid,
  so the ask drops toward (or through) mid — easy to hit, we want to sell — and
  the bid becomes passive. ``skew_factor = 1`` means a full position shifts the
  reservation by one half-spread.
- Size skew and a hard inventory cap stop the book running away: smaller (or
  zero) size on the side that would grow an already-large position.

Every spread is clamped to ``[min_half_spread_bps, max_half_spread_bps]`` so a
misconfigured gamma/kappa can never produce a crossed or absurd market. The
lower rail is itself raised to the maker fee when one is configured
(``maker_fee_bps``), so the quoter never posts inside the fee — a fee-aware
"inertia" floor inspired by pre-trade EV gating.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


def _clip(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


@dataclass
class QuoteConfig:
    # --- inventory / sizing --------------------------------------------------
    quote_size: float = 0.01           # base order size per side (base units)
    target_inventory: float = 0.0      # desired steady-state inventory (units)
    max_inventory: float = 0.05        # hard cap; sides that breach it are pulled
    # --- Avellaneda-Stoikov risk parameters (return space) -------------------
    gamma: float = 12_000.0            # inventory/vol risk aversion
    kappa: float = 8_000.0             # order-arrival intensity (book liquidity)
    time_horizon: float = 1.0          # (T - t); normalized trading horizon
    skew_factor: float = 1.0           # reservation shift, in half-spreads, at full inventory
    # Lean the reservation toward a short-horizon signal in [-1, 1] (e.g. book
    # imbalance / microprice pressure) to cut adverse selection: when the signal
    # says "up" we lift both quotes (buy ahead of the move, do not sell cheap);
    # when it says "down" we drop them (avoid catching a falling knife). 0 = off.
    signal_skew_factor: float = 0.0
    # --- spread guard rails (bps of fair value) -----------------------------
    min_half_spread_bps: float = 0.8
    max_half_spread_bps: float = 20.0
    # Maker fee (bps, per fill). Used as a fee-aware "inertia" floor on the
    # half-spread (fee-aware EV gating): we never post a half-spread tighter
    # than the maker fee, since each side of a round trip pays it — quoting
    # inside the fee is negative-EV before adverse selection. 0.0 = fee-free
    # (floor reverts to ``min_half_spread_bps``, byte-identical to before).
    maker_fee_bps: float = 0.0
    # --- size skew -----------------------------------------------------------
    size_skew_intensity: float = 0.6   # 0 = symmetric size, 1 = strong skew
    min_size_ratio: float = 0.1        # never quote smaller than this * quote_size


@dataclass(frozen=True)
class Quote:
    fair_value: float
    reservation_price: float
    bid_price: float
    ask_price: float
    bid_size: float
    ask_size: float
    half_spread_bps: float
    inventory: float
    inventory_ratio: float       # (q - target) / max_inventory, clipped [-1, 1]
    skew_bps: float              # signed reservation-price shift vs fair, in bps


class AvellanedaStoikovQuoter:
    """Stateless inventory-aware quoter. One instance can serve many symbols."""

    def __init__(self, config: QuoteConfig | None = None, **kwargs) -> None:
        if config is None:
            config = QuoteConfig(**kwargs)
        if config.quote_size <= 0:
            raise ValueError("quote_size must be positive")
        if config.max_inventory <= 0:
            raise ValueError("max_inventory must be positive")
        if config.kappa <= 0:
            raise ValueError("kappa must be positive")
        if config.gamma <= 0:
            raise ValueError("gamma must be positive")
        # Fee-aware inertia floor: the effective minimum half-spread is the wider
        # of the configured floor and the maker fee, so a round trip is never
        # negative-EV on fees alone. Fee-free callers keep the old floor.
        effective_min_bps = max(config.min_half_spread_bps, max(config.maker_fee_bps, 0.0))
        if config.max_half_spread_bps < effective_min_bps:
            raise ValueError("max_half_spread_bps must be >= the fee-aware min half-spread")
        self.config = config
        # Precompute the config-only pieces so the hot path does no logs/divisions
        # it doesn't have to. `_liquidity_floor` is the A-S (2/gamma)ln(1+gamma/kappa)
        # term; the spread rails are stored as plain fractions of fair value.
        self._liquidity_floor = (2.0 / config.gamma) * math.log1p(config.gamma / config.kappa)
        self._min_half = effective_min_bps / 10_000.0
        self._max_half = config.max_half_spread_bps / 10_000.0

    # ── core formulas ───────────────────────────────────────────────────────

    def inventory_ratio(self, inventory: float) -> float:
        """Normalized excess inventory in [-1, 1] relative to the hard cap."""
        excess = inventory - self.config.target_inventory
        return _clip(excess / self.config.max_inventory, -1.0, 1.0)

    def relative_half_spread(self, variance: float) -> float:
        """Avellaneda-Stoikov half-spread as a FRACTION of fair value.

        Clamped to the configured bps guard rails.
        """
        cfg = self.config
        half = 0.5 * (cfg.gamma * max(variance, 0.0) * cfg.time_horizon + self._liquidity_floor)
        return _clip(half, self._min_half, self._max_half)

    def reservation_price(self, fair_value: float, inventory: float, variance: float,
                          signal: float = 0.0) -> float:
        """Mid shifted against inventory and toward a short-horizon signal.

        Inventory pushes the reservation the de-risking way (up to ``skew_factor``
        half-spreads); the signal leans it the predicted way (up to
        ``signal_skew_factor`` half-spreads) to reduce adverse selection.
        """
        ratio = self.inventory_ratio(inventory)
        half_rel = self.relative_half_spread(variance)
        signal = _clip(signal, -1.0, 1.0)
        shift = (-ratio * self.config.skew_factor
                 + signal * self.config.signal_skew_factor) * half_rel
        return fair_value * (1.0 + shift)

    # ── quote construction ────────────────────────────────────────────────────

    def make_quotes(
        self,
        fair_value: float,
        variance: float,
        inventory: float,
        signal: float = 0.0,
        tick_size: float | None = None,
    ) -> Quote:
        """Build a two-sided quote for the given fair value, vol, inventory and
        short-horizon ``signal`` in [-1, 1] (book imbalance / microprice pressure)."""
        cfg = self.config
        fair_value = float(fair_value)
        variance = float(variance)
        inventory = inventory if math.isfinite(float(inventory)) else 0.0
        signal = _clip(signal if math.isfinite(float(signal)) else 0.0, -1.0, 1.0)

        # Defend against a glitched feed: a non-finite/negative variance is
        # treated as zero, and a non-finite/non-positive fair value means we
        # refuse to quote (zero size) rather than emit a NaN/crossed market.
        if not math.isfinite(variance) or variance < 0.0:
            variance = 0.0
        if not math.isfinite(fair_value) or fair_value <= 0.0:
            safe = fair_value if math.isfinite(fair_value) else 0.0
            return Quote(
                fair_value=safe, reservation_price=safe,
                bid_price=safe, ask_price=safe, bid_size=0.0, ask_size=0.0,
                half_spread_bps=0.0, inventory=inventory,
                inventory_ratio=self.inventory_ratio(inventory), skew_bps=0.0,
            )

        ratio = self.inventory_ratio(inventory)
        half_rel = self.relative_half_spread(variance)
        half_price = half_rel * fair_value
        shift = (-ratio * cfg.skew_factor + signal * cfg.signal_skew_factor) * half_rel
        reservation = fair_value * (1.0 + shift)

        bid_price = reservation - half_price
        ask_price = reservation + half_price

        # Never let the skew invert or cross the book.
        if ask_price <= bid_price:
            ask_price = reservation + max(half_price, 1e-9)
            bid_price = reservation - max(half_price, 1e-9)

        bid_size, ask_size = self._skew_sizes(ratio, inventory)

        if tick_size and tick_size > 0:
            bid_price = math.floor(bid_price / tick_size) * tick_size
            ask_price = math.ceil(ask_price / tick_size) * tick_size

        skew_bps = ((reservation - fair_value) / fair_value * 10_000.0
                    if fair_value > 0 else 0.0)

        return Quote(
            fair_value=fair_value,
            reservation_price=reservation,
            bid_price=bid_price,
            ask_price=ask_price,
            bid_size=bid_size,
            ask_size=ask_size,
            half_spread_bps=half_rel * 10_000.0,
            inventory=inventory,
            inventory_ratio=ratio,
            skew_bps=skew_bps,
        )

    def _skew_sizes(self, ratio: float, inventory: float) -> tuple[float, float]:
        """Scale per-side size by inventory and pull a side that breaches the cap.

        When long (ratio > 0) we shrink the bid (stop buying) and grow the ask
        (sell more). At/over the hard cap the inventory-increasing side is set
        to zero so the position cannot run further.
        """
        cfg = self.config
        intensity = _clip(cfg.size_skew_intensity, 0.0, 1.0)

        bid_scale = _clip(1.0 - intensity * ratio, cfg.min_size_ratio, 1.0 + intensity)
        ask_scale = _clip(1.0 + intensity * ratio, cfg.min_size_ratio, 1.0 + intensity)

        bid_size = cfg.quote_size * bid_scale
        ask_size = cfg.quote_size * ask_scale

        excess = inventory - cfg.target_inventory
        if excess >= cfg.max_inventory:      # too long → stop bidding
            bid_size = 0.0
        elif excess <= -cfg.max_inventory:   # too short → stop offering
            ask_size = 0.0

        return bid_size, ask_size
