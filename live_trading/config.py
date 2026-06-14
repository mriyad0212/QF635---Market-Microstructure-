"""Live trading configuration."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class LiveTradingConfig:
    symbol: str = "BTCUSDT"
    strategy_kind: str = "microprice_imbalance"
    trade_quantity: float = 0.1
    initial_capital: float = 10_000.0
    leverage: int = 1
    max_order_notional: float = 10_000.0
    max_spread_bps: float = 4.0
    stop_loss_bps: float = 15.0
    maker_offset_bps: float = 0.0
    circuit_breaker_pct: float = 0.0
    # Portfolio-level risk limits (None / 0 disables). Surfaced on the dashboard
    # and enforced via the trading engine's circuit breaker.
    max_gross_leverage: float | None = None
    max_gross_notional: float | None = None
    max_net_notional: float | None = None
    daily_loss_limit: float | None = None
    risk_sample_interval: float = 1.0
    # Feed-health watchdog: pull resting quotes if no book for this many seconds.
    max_feed_age_seconds: float = 5.0
    # Binance USDⓈ-M VBP-0 defaults: maker 2 bps, taker 5 bps (override per tier).
    maker_fee_bps: float = 2.0
    taker_fee_bps: float = 5.0
    testnet: bool = True
    credentials_file: Path = PROJECT_ROOT / "vault" / "secret_file.txt"
