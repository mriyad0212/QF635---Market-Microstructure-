"""
Market-impact / liquidation-cost estimation.

Two desk questions this answers:

1. **What would it cost to go flat right now?** If we wanted to stop quoting and
   sit on the sidelines, we'd have to cross the spread and walk the book to clear
   inventory. We estimate that slippage (vs. mid) plus the taker fee by *walking
   the visible book* — the same calculation a risk manager eyeballs before pulling
   a strategy. A long position is sold into the bids; a short is bought from the asks.

2. **How does impact scale with size?** Walking deeper into the book costs more per
   unit — the classic convex market-impact curve — which is what sizes the maker's
   inventory cap.

Pure Python, no I/O. Book levels are passed as ``(price, size)`` tuples, best level
first (bids descending, asks ascending).
"""

from __future__ import annotations

import math

_EPS = 1e-12


def _walk(levels, qty: float):
    """Consume `qty` from best-first levels; return (vwap, filled, fully_fillable)."""
    remaining = qty
    notional = 0.0
    filled = 0.0
    for price, size in levels:
        price = float(price)
        size = float(size)
        if not (math.isfinite(price) and math.isfinite(size)) or size <= 0:
            continue
        take = min(remaining, size)
        notional += take * price
        filled += take
        remaining -= take
        if remaining <= _EPS:
            break
    vwap = notional / filled if filled > _EPS else 0.0
    return vwap, filled, remaining <= _EPS


def liquidation_cost(position: float, mid: float, bids, asks, taker_fee_bps: float = 0.0) -> dict:
    """Cost to flatten `position` immediately at market by crossing the book.

    Returns slippage vs mid, the taker fee, the total, the achieved VWAP and the
    impact in bps. A long sells into `bids`; a short buys from `asks`.
    """
    zero = {"position": position, "mid": mid, "vwap": 0.0, "impact_bps": 0.0,
            "slippage_cost": 0.0, "fee_cost": 0.0, "total_cost": 0.0,
            "filled_qty": 0.0, "fully_fillable": True}
    position = float(position)
    if abs(position) <= _EPS or not math.isfinite(mid) or mid <= 0:
        return zero

    qty = abs(position)
    if position > 0:                       # long → sell into the bids
        vwap, filled, fillable = _walk(bids, qty)
        slippage = (mid - vwap) * filled
    else:                                  # short → buy from the asks
        vwap, filled, fillable = _walk(asks, qty)
        slippage = (vwap - mid) * filled
    if filled <= _EPS or vwap <= 0:
        return zero

    fee = vwap * filled * taker_fee_bps / 10_000.0
    impact_bps = (slippage / (mid * filled)) * 10_000.0 if filled > 0 else 0.0
    return {
        "position": position,
        "mid": mid,
        "vwap": vwap,
        "impact_bps": impact_bps,           # adverse price vs mid, in bps
        "slippage_cost": slippage,          # currency lost to walking the book
        "fee_cost": fee,                    # taker fee to cross
        "total_cost": slippage + fee,       # all-in cost to go flat now
        "filled_qty": filled,
        "fully_fillable": fillable,         # False if visible depth can't clear it
    }


def impact_curve(levels, mid: float, sizes) -> list[tuple[float, float]]:
    """Market-impact curve: for each notional-agnostic `size`, the bps cost of
    walking `levels` to fill it. Used for the report's impact figure."""
    out: list[tuple[float, float]] = []
    if not math.isfinite(mid) or mid <= 0:
        return [(float(s), 0.0) for s in sizes]
    for s in sizes:
        vwap, filled, _ = _walk(levels, float(s))
        impact = abs(vwap - mid) / mid * 10_000.0 if filled > _EPS and vwap > 0 else 0.0
        out.append((float(s), impact))
    return out
