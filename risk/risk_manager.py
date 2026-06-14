"""
Live risk engine — the view a trading desk keeps on a second monitor.

The previous version tracked only the equity curve and drawdown. This one is
the real-time risk monitor a quant at a market-making desk actually watches:

  * P&L and drawdown (equity-curve based, unchanged API)
  * Return/vol statistics: realized & EWMA volatility, Sharpe, Sortino
  * Tail risk: historical & parametric Value-at-Risk and Conditional VaR
  * Exposure: gross / net notional, gross / net leverage (beta to equity),
    largest single-name notional, signed inventory per symbol
  * Activity: turnover (notional traded), trade count, hit rate
  * Hard risk limits with breach detection and a halt signal the engine wires
    into its circuit breaker

PositionManager still owns positions and P&L; RiskManager consumes equity
updates, position snapshots and turnover and turns them into the numbers and
limit checks above. All state is bounded (deques) so a long-running session
cannot leak memory.

Backwards compatibility: every method the trading engines previously relied on
(`on_equity_update`, `get_*drawdown*`, `get_equity_curve`, ...) keeps working
exactly as before, so existing callers and tests are unaffected.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import asdict, dataclass

from analytics import metrics

# Seconds in a calendar year — crypto trades 24/7, so we annualize on the wall
# clock rather than on 252 trading days.
SECONDS_PER_YEAR = 365.25 * 24 * 3600


# Severity ranks; a "critical" breach asks the engine to halt new orders.
SEVERITY_OK = "ok"
SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"
_SEVERITY_RANK = {SEVERITY_OK: 0, SEVERITY_WARNING: 1, SEVERITY_CRITICAL: 2}


@dataclass
class RiskLimits:
    """Hard and soft risk limits. ``None`` disables an individual check.

    Notional figures are in account currency; positions in base units.
    """
    max_position: float | None = None              # per-symbol |position| (units)
    max_position_notional: float | None = None     # per-symbol |position|*mark
    max_gross_notional: float | None = None         # portfolio sum |pos|*mark
    max_net_notional: float | None = None           # portfolio |sum pos*mark|
    max_gross_leverage: float | None = None          # gross_notional / equity
    max_drawdown_pct: float | None = None            # peak-to-trough, as fraction
    daily_loss_limit: float | None = None            # loss from session start ($)
    var_limit_pct: float | None = None               # 95% VaR as fraction (soft)

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


class RiskManager:

    def __init__(
        self,
        limits: RiskLimits | None = None,
        periods_per_year: float | None = None,
        var_confidence: float = 0.95,
        sample_interval_seconds: float = 0.0,
        min_obs_for_ratios: int = 20,
        equity_history: int = 50_000,
        returns_history: int = 20_000,
        clock=time.monotonic,
    ) -> None:
        self.limits = limits or RiskLimits()
        self.var_confidence = var_confidence
        # Sharpe/Sortino annualized from a tiny sample are wildly unstable, so we
        # report 0 until enough return observations have accumulated.
        self.min_obs_for_ratios = min_obs_for_ratios
        # The return series feeding Sharpe/vol/VaR is sampled at a fixed cadence
        # so the statistics have a well-defined frequency. With the default 0 we
        # record every equity update (deterministic — for tests / fast replays).
        self.sample_interval_seconds = sample_interval_seconds
        if periods_per_year is not None:
            self.periods_per_year = periods_per_year
        elif sample_interval_seconds > 0:
            self.periods_per_year = SECONDS_PER_YEAR / sample_interval_seconds
        else:
            self.periods_per_year = 252.0
        self._clock = clock

        # ── equity / drawdown (bounded) ──────────────────────────────────────
        self.equity_curve: deque[float] = deque(maxlen=equity_history)
        self.returns: deque[float] = deque(maxlen=returns_history)
        self._sample_equity: float | None = None
        self._last_sample_time: float | None = None
        self.start_equity: float | None = None
        self.peak_equity: float | None = None
        self.current_drawdown: float = 0.0
        self.current_drawdown_pct: float = 0.0
        self.max_drawdown: float = 0.0
        self.max_drawdown_pct: float = 0.0

        # ── exposure (refreshed from position snapshots) ─────────────────────
        self.gross_notional: float = 0.0
        self.net_notional: float = 0.0
        self.largest_position_notional: float = 0.0
        self.open_positions: int = 0
        self.inventory: dict[str, float] = {}
        self.position_notional: dict[str, float] = {}

        # ── activity ─────────────────────────────────────────────────────────
        self.turnover: float = 0.0
        self.n_trades: int = 0
        self.total_fees: float = 0.0

    # ── equity updates (backwards-compatible) ────────────────────────────────

    def on_equity_update(self, equity: float) -> None:
        equity = float(equity)
        if self.start_equity is None:
            self.start_equity = equity
        self.equity_curve.append(equity)

        # Drawdown is tracked on EVERY update for precision; the return series
        # for risk statistics is sampled at sample_interval_seconds.
        self._sample_return(equity)

        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity

        self.current_drawdown = equity - self.peak_equity
        self.current_drawdown_pct = self._drawdown_pct(self.current_drawdown, self.peak_equity)

        # Track the worst ABSOLUTE and worst PERCENTAGE drawdown INDEPENDENTLY: the
        # deepest % drawdown can occur at a different (lower) peak than the deepest
        # $ drawdown, so slaving the % to the $ comparison would understate it and
        # could let the percentage circuit breaker fail to trip.
        if self.current_drawdown < self.max_drawdown:
            self.max_drawdown = self.current_drawdown
        if self.current_drawdown_pct < self.max_drawdown_pct:
            self.max_drawdown_pct = self.current_drawdown_pct

    def _sample_return(self, equity: float) -> None:
        if self.sample_interval_seconds <= 0:
            # Record every update (deterministic).
            if self._sample_equity is not None and self._sample_equity > 0.0:
                self.returns.append(equity / self._sample_equity - 1.0)
            self._sample_equity = equity
            return

        now = self._clock()
        if self._last_sample_time is None:
            self._last_sample_time = now
            self._sample_equity = equity
            return
        if now - self._last_sample_time >= self.sample_interval_seconds:
            if self._sample_equity and self._sample_equity > 0.0:
                self.returns.append(equity / self._sample_equity - 1.0)
            self._sample_equity = equity
            self._last_sample_time = now

    def on_positions_update(self, positions_snapshot: list[dict], equity: float | None = None) -> None:
        """Recompute exposure from a PositionManager snapshot (cheap, per-tick)."""
        gross = 0.0
        net = 0.0
        largest = 0.0
        open_positions = 0
        inventory: dict[str, float] = {}
        notional: dict[str, float] = {}

        for row in positions_snapshot:
            position = float(row.get("position", 0.0))
            mark = float(row.get("mark_price", 0.0)) or float(row.get("average_entry_price", 0.0))
            symbol = row.get("symbol", "?")
            signed_notional = position * mark
            abs_notional = abs(signed_notional)

            inventory[symbol] = position
            notional[symbol] = signed_notional
            gross += abs_notional
            net += signed_notional
            if abs_notional > largest:
                largest = abs_notional
            if abs(position) > 1e-12:
                open_positions += 1

        self.gross_notional = gross
        self.net_notional = net
        self.largest_position_notional = largest
        self.open_positions = open_positions
        self.inventory = inventory
        self.position_notional = notional

    def on_turnover_update(self, traded_notional: float, n_trades: int,
                           total_fees: float = 0.0) -> None:
        self.turnover = float(traded_notional)
        self.n_trades = int(n_trades)
        self.total_fees = float(total_fees)

    # ── legacy getters (unchanged behavior) ──────────────────────────────────

    def get_current_drawdown(self) -> float:
        return self.current_drawdown

    def get_current_drawdown_pct(self) -> float:
        return self.current_drawdown_pct

    def get_max_drawdown(self) -> float:
        return self.max_drawdown

    def get_max_drawdown_pct(self) -> float:
        return self.max_drawdown_pct

    def get_peak_equity(self) -> float:
        return self.peak_equity if self.peak_equity is not None else 0.0

    def get_latest_equity(self) -> float:
        return self.equity_curve[-1] if self.equity_curve else 0.0

    def get_equity_curve(self) -> list[float]:
        return list(self.equity_curve)

    # ── derived metrics ───────────────────────────────────────────────────────

    def get_gross_leverage(self, equity: float | None = None) -> float:
        equity = self.get_latest_equity() if equity is None else equity
        return self.gross_notional / equity if equity > 0 else 0.0

    def get_net_leverage(self, equity: float | None = None) -> float:
        equity = self.get_latest_equity() if equity is None else equity
        return self.net_notional / equity if equity > 0 else 0.0

    def get_session_pnl(self) -> float:
        if self.start_equity is None or not self.equity_curve:
            return 0.0
        return self.equity_curve[-1] - self.start_equity

    # ── limit checks ──────────────────────────────────────────────────────────

    def _hard_breaches(self, equity: float) -> list[dict]:
        """Critical (halting) limit breaches only — O(#symbols), never sorts.

        These all reduce to comparisons on already-maintained scalars, so this is
        cheap enough to run on the per-order hot path. The VaR check is a *soft*
        warning and lives in ``check_limits`` (off the hot path) so enabling a VaR
        limit cannot turn order placement into an O(n log n) sort.
        """
        breaches: list[dict] = []
        limits = self.limits

        def add(name, value, limit):
            breaches.append({"name": name, "value": value, "limit": limit,
                             "severity": SEVERITY_CRITICAL})

        if limits.max_position is not None:
            for symbol, position in self.inventory.items():
                if abs(position) > limits.max_position:
                    add(f"position[{symbol}]", abs(position), limits.max_position)

        if limits.max_position_notional is not None:
            for symbol, signed_notional in self.position_notional.items():
                if abs(signed_notional) > limits.max_position_notional:
                    add(f"position_notional[{symbol}]", abs(signed_notional),
                        limits.max_position_notional)

        if limits.max_gross_notional is not None and self.gross_notional > limits.max_gross_notional:
            add("gross_notional", self.gross_notional, limits.max_gross_notional)

        if limits.max_net_notional is not None and abs(self.net_notional) > limits.max_net_notional:
            add("net_notional", abs(self.net_notional), limits.max_net_notional)

        if limits.max_gross_leverage is not None:
            # When equity is wiped out (<= 0) but notional is still open, leverage
            # is effectively infinite. get_gross_leverage()'s 0.0 fallback would
            # silently pass the check, so fire the breach explicitly — this is the
            # exact insolvency state the leverage cap exists to catch.
            if equity <= 0.0 and self.gross_notional > 0.0:
                add("gross_leverage", self.gross_notional / 1e-9, limits.max_gross_leverage)
            else:
                leverage = self.get_gross_leverage(equity)
                if leverage > limits.max_gross_leverage:
                    add("gross_leverage", leverage, limits.max_gross_leverage)

        if limits.max_drawdown_pct is not None and abs(self.max_drawdown_pct) >= limits.max_drawdown_pct:
            add("max_drawdown_pct", abs(self.max_drawdown_pct), limits.max_drawdown_pct)

        if limits.daily_loss_limit is not None:
            loss = -self.get_session_pnl()
            if loss >= limits.daily_loss_limit:
                add("daily_loss", loss, limits.daily_loss_limit)

        return breaches

    def check_limits(self, var_95: float | None = None) -> list[dict]:
        """All active breaches: the critical hard limits plus the soft VaR warning.

        Pass ``var_95`` if you have already computed it (the dashboard snapshot
        does) to avoid a second sort of the returns buffer.
        """
        breaches = self._hard_breaches(self.get_latest_equity())
        limits = self.limits
        if limits.var_limit_pct is not None and len(self.returns) >= 2:
            if var_95 is None:
                var_95 = metrics.historical_var(self.returns, self.var_confidence)
            if var_95 > limits.var_limit_pct:
                breaches.append({"name": "var_95", "value": var_95,
                                 "limit": limits.var_limit_pct, "severity": SEVERITY_WARNING})
        return breaches

    def is_halt_required(self) -> bool:
        """True when a *critical* limit is breached — cheap (no VaR sort), so it is
        safe to call on every order placement."""
        return bool(self._hard_breaches(self.get_latest_equity()))

    def worst_severity(self) -> str:
        worst = SEVERITY_OK
        for breach in self.check_limits():
            if _SEVERITY_RANK[breach["severity"]] > _SEVERITY_RANK[worst]:
                worst = breach["severity"]
        return worst

    # ── dashboard snapshot ─────────────────────────────────────────────────────

    def get_risk_snapshot(self) -> dict:
        """Full risk state for the dashboard. Computed lazily (call at publish time)."""
        equity = self.get_latest_equity()
        returns = self.returns

        var_95 = metrics.historical_var(returns, self.var_confidence)
        cvar_95 = metrics.conditional_var(returns, self.var_confidence)
        param_var_95 = metrics.parametric_var(returns, self.var_confidence)
        ewma_vol = metrics.ewma_volatility(returns)
        # Reuse the VaR we just computed so check_limits does not sort again.
        breaches = self.check_limits(var_95=var_95)

        ratios_ready = len(returns) >= self.min_obs_for_ratios
        sharpe = metrics.sharpe_ratio(returns, self.periods_per_year) if ratios_ready else 0.0
        sortino = metrics.sortino_ratio(returns, self.periods_per_year) if ratios_ready else 0.0

        return {
            # P&L / drawdown
            "equity": equity,
            "peak_equity": self.get_peak_equity(),
            "session_pnl": self.get_session_pnl(),
            "current_drawdown": self.current_drawdown,
            "current_drawdown_pct": self.current_drawdown_pct,
            "max_drawdown": self.max_drawdown,
            "max_drawdown_pct": self.max_drawdown_pct,
            # return / vol stats
            "sharpe": sharpe,
            "sortino": sortino,
            "realized_vol": metrics.realized_volatility(returns, self.periods_per_year),
            "ewma_vol": ewma_vol,
            "ewma_vol_annualized": ewma_vol * (self.periods_per_year ** 0.5),
            "hit_rate": metrics.hit_rate(returns),
            "gain_to_pain": metrics.gain_to_pain(returns),
            # tail risk (fractions and currency)
            "var_95_pct": var_95,
            "var_95": var_95 * equity,
            "cvar_95_pct": cvar_95,
            "cvar_95": cvar_95 * equity,
            "parametric_var_95_pct": param_var_95,
            "var_confidence": self.var_confidence,
            # exposure
            "gross_notional": self.gross_notional,
            "net_notional": self.net_notional,
            "gross_leverage": self.get_gross_leverage(equity),
            "net_leverage": self.get_net_leverage(equity),
            "largest_position_notional": self.largest_position_notional,
            "open_positions": self.open_positions,
            "inventory": dict(self.inventory),
            "position_notional": dict(self.position_notional),
            # activity
            "turnover": self.turnover,
            "n_trades": self.n_trades,
            "total_fees": self.total_fees,
            "n_return_obs": len(returns),
            # limits
            "limits": self.limits.as_dict(),
            "breaches": breaches,
            "worst_severity": self._worst_of(breaches),
            "halt_required": any(b["severity"] == SEVERITY_CRITICAL for b in breaches),
            "limit_utilization": self._limit_utilization(equity),
        }

    def _limit_utilization(self, equity: float) -> dict[str, float]:
        """Fraction of each headline limit currently used (for gauge bars)."""
        util: dict[str, float] = {}
        limits = self.limits
        if limits.max_gross_leverage:
            util["gross_leverage"] = self.get_gross_leverage(equity) / limits.max_gross_leverage
        if limits.max_gross_notional:
            util["gross_notional"] = self.gross_notional / limits.max_gross_notional
        if limits.max_net_notional:
            util["net_notional"] = abs(self.net_notional) / limits.max_net_notional
        if limits.max_drawdown_pct:
            util["max_drawdown_pct"] = abs(self.max_drawdown_pct) / limits.max_drawdown_pct
        if limits.daily_loss_limit:
            util["daily_loss"] = max(0.0, -self.get_session_pnl()) / limits.daily_loss_limit
        return util

    @staticmethod
    def _worst_of(breaches: list[dict]) -> str:
        worst = SEVERITY_OK
        for breach in breaches:
            if _SEVERITY_RANK[breach["severity"]] > _SEVERITY_RANK[worst]:
                worst = breach["severity"]
        return worst

    @staticmethod
    def _drawdown_pct(drawdown: float, peak_equity: float | None) -> float:
        if not peak_equity:
            return 0.0
        return drawdown / peak_equity


if __name__ == "__main__":
    risk_manager = RiskManager(
        limits=RiskLimits(max_gross_leverage=2.0, max_drawdown_pct=0.10),
    )
    test_equity_curve = [100.0, 110.0, 107.0, 112.0, 95.0, 99.0]
    for equity in test_equity_curve:
        risk_manager.on_equity_update(equity)
    risk_manager.on_positions_update(
        [{"symbol": "BTCUSDT", "position": 0.5, "mark_price": 100_000.0}],
        equity=risk_manager.get_latest_equity(),
    )
    snapshot = risk_manager.get_risk_snapshot()
    for key in ("equity", "max_drawdown_pct", "sharpe", "gross_leverage",
                "var_95_pct", "halt_required", "breaches"):
        print(f"{key:>22} = {snapshot[key]}")
