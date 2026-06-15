"""Backtest configuration objects.

Explicit configuration objects keep settings at the service boundaries.
Using dataclasses here gives the same property: backtests are reproducible,
serializable, and easy to vary without editing the engine.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Real Binance USD-M 1-minute history (BTC/ETH/SOL), downloaded by
# tools/fetch_market_data.py. Prefer the largest available span; fall back to the
# small bundled sample so the backtest always runs out of the box.
_DATA = PROJECT_ROOT / "backtest" / "data"
SAMPLE_DATA_FILE = _DATA / "btcusdt_1s_30m.csv"
_CANDIDATES = [
    _DATA / "crypto_1m_92d.csv",   # ~3 months of 1-minute (preferred)
    _DATA / "crypto_1m_30d.csv",   # ~1 month of 1-minute
    SAMPLE_DATA_FILE,              # 30 minutes of 1-second (bundled fallback)
]
DEFAULT_DATA_FILE = next((p for p in _CANDIDATES if p.exists()), SAMPLE_DATA_FILE)


@dataclass(frozen=True)
class BacktestConfig:
    data_file: Path = DEFAULT_DATA_FILE
    symbol: str = "BTCUSDT"
    initial_capital: float = 10_000.0
    max_notional: float = 10_000.0
    spread_bps: float = 2.0
    quantity: float = 0.001
    max_position: float | None = None
    max_spread_bps: float | None = None
    maker_offset_bps: float = 0.0
    stop_loss_bps: float = 15.0
    neutral_market_exit: bool = False
    depth_levels: int = 5
    synthetic_imbalance: bool = True
    imbalance_alpha: float = 0.30
    imbalance_scale_bps: float = 1.5
    circuit_breaker_pct: float = 0.0
    # Maker/taker fees in bps (0 = fee-free). Maker may be negative for a rebate.
    maker_fee_bps: float = 0.0
    taker_fee_bps: float = 0.0
    # Resting-limit fill model:
    #   "cross" (default, conservative) -- a maker order fills only when the book
    #     trades a FULL spread through it (best ask <= bid quote / best bid >= ask
    #     quote); pessimistic, so it understates a maker's realised edge.
    #   "touch" (realistic) -- fills when the mid reaches the quoted price level
    #     (front-of-queue), the standard way a resting maker is hit; lets the maker
    #     actually capture the spread it quotes.
    fill_model: str = "cross"
    # Equity-curve retention (samples). None keeps the RiskManager default bounded
    # deque (fine for long live sessions). Report backtests set this to the full run
    # length so the equity curve, Sharpe, drawdown and VaR are all computed over the
    # whole replay and agree with the full-run P&L, instead of only the tail window.
    equity_history: int | None = None
