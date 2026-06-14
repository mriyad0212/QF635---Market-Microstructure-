"""
Fill-quality (markout) monitor — the adverse-selection measurement.

After each fill we watch where the mid goes. A maker that *bought* wants the mid
to rise afterwards; a maker that *sold* wants it to fall. The signed mid drift at
+1 / +5 / +10 (seconds live, bars in backtest) is the **markout**:

    buy fill : markout(\tau) = (mid_{t+\tau} / p_fill - 1)
    sell fill: markout(\tau) = (p_fill / mid_{t+\tau} - 1)

Positive ⇒ we were filled at a good price; negative ⇒ we got picked off
(adverse selection). Averaged across fills it is the single most important
fill-quality metric on a market-making desk; this is a compact pure-Python
implementation of the standard signed-mid-drift markout.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque


def coerce_event_seconds(timestamp: float) -> float:
    """Normalize a book timestamp to seconds (live books arrive in ms; the
    backtest uses small bar indices, which already act as 1-second steps)."""
    timestamp = float(timestamp)
    if timestamp > 1_000_000_000_000:   # epoch milliseconds
        return timestamp / 1000.0
    return timestamp


class MarkoutMonitor:
    """Tracks recent fills and scores their markout as future mids arrive."""

    def __init__(self, horizons=(1.0, 5.0, 10.0), window: int = 2000) -> None:
        self.horizons = tuple(sorted(float(h) for h in horizons))
        self._markouts: dict[float, deque[float]] = {
            h: deque(maxlen=window) for h in self.horizons
        }
        self._pending: dict[str, list[dict]] = defaultdict(list)
        self._window = window
        self._fills_recorded = 0

    def record_fill(self, symbol: str, is_buy: bool, price: float, ts: float) -> None:
        price = float(price)
        if not math.isfinite(price) or price <= 0.0:
            return
        self._pending[symbol].append(
            {"ts": float(ts), "price": price, "buy": bool(is_buy), "done": set()}
        )
        # Bound memory: keep only the most recent fills awaiting evaluation.
        if len(self._pending[symbol]) > self._window:
            self._pending[symbol] = self._pending[symbol][-self._window:]
        self._fills_recorded += 1

    def on_mid(self, symbol: str, mid: float, ts: float) -> None:
        mid = float(mid)
        if not math.isfinite(mid) or mid <= 0.0:
            return
        pending = self._pending.get(symbol)
        if not pending:
            return
        ts = float(ts)
        still_open: list[dict] = []
        for fill in pending:
            elapsed = ts - fill["ts"]
            for h in self.horizons:
                if h in fill["done"] or elapsed < h:
                    continue
                if fill["buy"]:
                    markout = (mid / fill["price"] - 1.0) * 10_000.0
                else:
                    markout = (fill["price"] / mid - 1.0) * 10_000.0
                self._markouts[h].append(markout)
                fill["done"].add(h)
            # Once every horizon is scored the fill is finished with.
            if len(fill["done"]) < len(self.horizons):
                still_open.append(fill)
        self._pending[symbol] = still_open

    def snapshot(self) -> dict:
        by_horizon = {}
        for h in self.horizons:
            samples = self._markouts[h]
            mean = (math.fsum(samples) / len(samples)) if samples else 0.0
            by_horizon[_label(h)] = {"mean_bps": mean, "count": len(samples)}
        return {
            "horizons": [_label(h) for h in self.horizons],
            "by_horizon": by_horizon,
            "fills_recorded": self._fills_recorded,
        }


def _label(horizon: float) -> str:
    """A compact horizon label, e.g. 1.0 -> '1s', 2.5 -> '2.5s'."""
    if horizon == int(horizon):
        return f"{int(horizon)}s"
    return f"{horizon:g}s"
