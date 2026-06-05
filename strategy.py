"""
Team strategy — Module 3.

Implement compute_signals() to return a list of action dicts.
The interface must match personal/strategy.py exactly so main.py
works identically for both team and personal runs.

Action dict types returned by compute_signals():
  {'action': 'ENTER_LIMIT',  'position_id': int, 'price': float}
  {'action': 'CANCEL_ENTRY', 'position_id': int, 'order_id': int|None, 'reason': str}
  {'action': 'EXIT_TP',      'position_id': int, 'entry_price': float}
  {'action': 'EXIT_SL',      'position_id': int, 'entry_price': float}
  {'action': 'EXIT_TREND',   'position_id': int, 'entry_price': float}
"""


class Strategy:
    # ── Fee constants (read by main.py for PnL calculation) ──────────────────
    MAKER_FEE  = 0.0002   # 0.02% — limit entry
    TAKER_FEE  = 0.0004   # 0.04% — market exit

    def __init__(self):
        self.positions     = []    # list of position dicts
        self._next_id      = 0

        # Expose for logging in main.py (set to None if strategy has no EMAs)
        self.last_fast_ema = None
        self.last_slow_ema = None

    # ── Callbacks called by main.py ───────────────────────────────────────────

    def on_order_placed(self, position_id: int, order_id: int):
        """Store exchange order id on the pending position."""
        pos = self._find(position_id)
        if pos:
            pos['order_id'] = order_id

    def on_filled(self, position_id: int, fill_price: float):
        """Mark position as LONG with confirmed fill price."""
        pos = self._find(position_id)
        if pos:
            pos['status']      = 'LONG'
            pos['entry_price'] = fill_price

    def on_removed(self, position_id: int):
        """Remove a position."""
        self.positions = [p for p in self.positions if p['id'] != position_id]

    # ── Signal generation ─────────────────────────────────────────────────────

    def compute_signals(self, state, bids, asks) -> list:
        """
        Called every 100ms with current market state.

        state.mid           — current mid price
        state.spread        — bid-ask spread
        state.microprice    — size-weighted mid
        state.book_imbalance — OBI [-1, +1]
        state.is_valid      — False if book is empty

        Return a list of action dicts (see module docstring).
        Return [] to do nothing this bar.
        """
        # TODO: implement team strategy here
        return []

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _find(self, position_id: int):
        for p in self.positions:
            if p['id'] == position_id:
                return p
        return None

    def _new_position(self) -> dict:
        pos = {
            'id':           self._next_id,
            'status':       'PENDING',
            'order_id':     None,
            'entry_price':  0.0,
            'pending_bars': 0,
        }
        self._next_id += 1
        self.positions.append(pos)
        return pos
