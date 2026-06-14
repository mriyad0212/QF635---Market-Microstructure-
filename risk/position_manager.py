"""
Position manager for fills and mark-to-market PnL.

This class keeps average entry price, current position, realized PnL, and
mark-to-market unrealized PnL per symbol. It is intentionally exchange-agnostic:
callers pass in normalized fill fields and mark prices from market data.
"""

import logging
import math

from backtest.common.interface_order import Side


class PositionManager:

    def __init__(self, initial_capital: float = 0.0):
        self.initial_capital = initial_capital
        self.position = {}
        self.average_entry_price = {}
        self.realized_pnl = {}
        self.mark_price = {}
        self.unrealized_pnl = {}
        self.total_realized_pnl = 0.0
        self.total_unrealized_pnl = 0.0
        # Activity tracking for the risk monitor (turnover = notional traded).
        self.traded_notional = 0.0
        self.trade_count = 0
        # Cumulative trading fees paid (already deducted from realized PnL).
        self.total_fees = 0.0

    def on_fill(self, symbol: str, side: Side, price: float, quantity: float,
                fee: float = 0.0) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)

        # A degenerate fill is a no-op, not a crash. A zero-quantity fill on a
        # flat book would otherwise route to _increase_position and divide by
        # abs(new_position) == 0; a NaN/Inf price or size would poison the
        # average and PnL. Real venues never emit a zero-quantity TRADE, so this
        # is purely defensive (mirrors the isfinite fee guard below).
        price = float(price)
        quantity = float(quantity)
        if (not math.isfinite(price) or price <= 0.0
                or not math.isfinite(quantity) or quantity <= 0.0):
            return 0.0

        self.traded_notional += abs(price * quantity)
        self.trade_count += 1

        # Trading fees are a realized cost on every fill (a negative fee is a
        # maker rebate). Default 0.0 keeps fee-free callers byte-identical. The
        # isfinite guard stops a glitched (NaN/Inf) fee from poisoning PnL — NaN
        # is truthy, so a bare `if fee:` would let it through.
        if fee and math.isfinite(fee):
            self.realized_pnl[symbol] -= fee
            self.total_realized_pnl -= fee
            self.total_fees += fee

        old_position = self.position[symbol]
        old_average_price = self.average_entry_price[symbol]
        signed_quantity = quantity if side == Side.BUY else -quantity

        if old_position == 0 or old_position * signed_quantity > 0:
            self._increase_position(
                symbol=symbol,
                old_position=old_position,
                old_average_price=old_average_price,
                fill_price=price,
                fill_quantity=quantity,
                signed_quantity=signed_quantity,
            )
            self._refresh_unrealized_pnl(symbol)
            self._log_fill(symbol, side, price, quantity, 0.0)
            return 0.0

        closed_quantity = min(abs(old_position), quantity)
        fill_pnl = self._calculate_closed_pnl(
            old_position=old_position,
            average_price=old_average_price,
            fill_price=price,
            closed_quantity=closed_quantity,
        )

        self._apply_closing_fill(
            symbol=symbol,
            old_position=old_position,
            signed_quantity=signed_quantity,
            fill_price=price,
        )

        self.realized_pnl[symbol] += fill_pnl
        self.total_realized_pnl += fill_pnl
        self._refresh_unrealized_pnl(symbol)
        self._log_fill(symbol, side, price, quantity, fill_pnl)

        return fill_pnl

    def get_position(self, symbol: str) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)
        return self.position[symbol]

    def get_average_entry_price(self, symbol: str) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)
        return self.average_entry_price[symbol]

    def get_realized_pnl(self, symbol: str) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)
        return self.realized_pnl[symbol]

    def mark_to_market(self, symbol: str, mark_price: float) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)

        self.mark_price[symbol] = mark_price

        position = self.position[symbol]
        average_price = self.average_entry_price[symbol]

        if position > 0:
            unrealized_pnl = (mark_price - average_price) * position
        elif position < 0:
            unrealized_pnl = (average_price - mark_price) * abs(position)
        else:
            unrealized_pnl = 0.0

        self.unrealized_pnl[symbol] = unrealized_pnl
        self.total_unrealized_pnl = sum(self.unrealized_pnl.values())

        return unrealized_pnl

    def _refresh_unrealized_pnl(self, symbol: str) -> None:
        position = self.position[symbol]
        mark_price = self.mark_price[symbol]
        average_price = self.average_entry_price[symbol]

        if position == 0 or mark_price == 0:
            self.unrealized_pnl[symbol] = 0.0
        elif position > 0:
            self.unrealized_pnl[symbol] = (mark_price - average_price) * position
        else:
            self.unrealized_pnl[symbol] = (average_price - mark_price) * abs(position)

        self.total_unrealized_pnl = sum(self.unrealized_pnl.values())

    def get_unrealized_pnl(self, symbol: str) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)
        return self.unrealized_pnl[symbol]

    def get_mark_price(self, symbol: str) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)
        return self.mark_price[symbol]

    def get_total_pnl(self) -> float:
        return self.total_realized_pnl + self.total_unrealized_pnl

    def get_equity(self) -> float:
        return self.initial_capital + self.get_total_pnl()

    def get_symbol_equity(self, symbol: str) -> float:
        symbol = symbol.upper()
        self._ensure_symbol(symbol)

        position_value = abs(self.position[symbol]) * self.average_entry_price[symbol]
        symbol_pnl = self.realized_pnl[symbol] + self.unrealized_pnl[symbol]

        return position_value + symbol_pnl

    def get_gross_notional(self) -> float:
        """Sum of |position| * mark across symbols — total capital at work."""
        return sum(
            abs(self.position[symbol]) * self._mark_or_entry(symbol)
            for symbol in self.position
        )

    def get_net_notional(self) -> float:
        """Signed sum of position * mark — directional exposure."""
        return sum(
            self.position[symbol] * self._mark_or_entry(symbol)
            for symbol in self.position
        )

    def get_total_traded_volume(self) -> float:
        """Cumulative notional traded (turnover)."""
        return self.traded_notional

    def get_total_fees(self) -> float:
        """Cumulative trading fees paid (already netted out of realized PnL)."""
        return self.total_fees

    def get_trade_count(self) -> int:
        return self.trade_count

    def get_inventory_snapshot(self) -> dict[str, float]:
        return {symbol: self.position[symbol] for symbol in sorted(self.position)}

    def _mark_or_entry(self, symbol: str) -> float:
        """Mark price if we have one, else fall back to average entry."""
        return self.mark_price[symbol] or self.average_entry_price[symbol]

    def get_positions_snapshot(self) -> list[dict]:
        snapshots = []

        for symbol in sorted(self.position.keys()):
            snapshots.append(
                {
                    "symbol": symbol,
                    "position": self.position[symbol],
                    "average_entry_price": self.average_entry_price[symbol],
                    "mark_price": self.mark_price[symbol],
                    "realized_pnl": self.realized_pnl[symbol],
                    "unrealized_pnl": self.unrealized_pnl[symbol],
                    "symbol_pnl": self.realized_pnl[symbol] + self.unrealized_pnl[symbol],
                }
            )

        return snapshots

    def _ensure_symbol(self, symbol: str) -> None:
        if symbol not in self.position:
            self.position[symbol] = 0.0
            self.average_entry_price[symbol] = 0.0
            self.realized_pnl[symbol] = 0.0
            self.mark_price[symbol] = 0.0
            self.unrealized_pnl[symbol] = 0.0

    def _increase_position(self, symbol, old_position, old_average_price,
                            fill_price, fill_quantity, signed_quantity) -> None:
        new_position = old_position + signed_quantity
        new_average_price = (
            (abs(old_position) * old_average_price) + (fill_quantity * fill_price)
        ) / abs(new_position)

        self.position[symbol] = new_position
        self.average_entry_price[symbol] = new_average_price

    def _calculate_closed_pnl(self, old_position, average_price, fill_price, closed_quantity) -> float:
        if old_position > 0:
            return (fill_price - average_price) * closed_quantity
        return (average_price - fill_price) * closed_quantity

    def _apply_closing_fill(self, symbol, old_position, signed_quantity, fill_price) -> None:
        new_position = old_position + signed_quantity

        if abs(new_position) < 0.00000001:
            self.position[symbol] = 0.0
            self.average_entry_price[symbol] = 0.0
        elif old_position * new_position > 0:
            self.position[symbol] = new_position
        else:
            self.position[symbol] = new_position
            self.average_entry_price[symbol] = fill_price

    def _log_fill(self, symbol, side, price, quantity, fill_pnl) -> None:
        logging.info(
            "PositionManager fill | %s %s %.6f @ %.2f | position=%.6f avg_entry=%.2f "
            "fill_pnl=%.4f realized=%.4f unrealized=%.4f total=%.4f",
            symbol,
            side.name,
            quantity,
            price,
            self.get_position(symbol),
            self.get_average_entry_price(symbol),
            fill_pnl,
            self.get_realized_pnl(symbol),
            self.get_unrealized_pnl(symbol),
            self.get_total_pnl(),
        )
