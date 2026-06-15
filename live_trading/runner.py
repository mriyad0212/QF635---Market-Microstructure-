"""Live trading runner.

This module keeps live exchange concerns out of research code: initialize clients,
wire feed/gateway/order-manager/strategy, run the engine, and guarantee explicit
graceful-shutdown behavior on Ctrl+C and SIGTERM.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time

from dotenv import load_dotenv

from backtest.common.interface_order import Side
from live_trading.config import LiveTradingConfig
from engine.logging_config import setup_logging
from engine.order_manager import LiveOrderManager
from risk.risk_manager import RiskLimits
from strategies.strategy import create_strategy
from engine.trading_engine import TradingEngine


def run_live_trading(config: LiveTradingConfig | None = None) -> None:
    config = config or LiveTradingConfig()
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))

    feed, gateway = initialize_live_clients(config)
    order_manager = LiveOrderManager(
        gateway=gateway,
        max_order_notional=config.max_order_notional,
    )
    strategy = create_strategy(
        strategy_kind=config.strategy_kind,
        trade_quantity=config.trade_quantity,
        max_position=config.trade_quantity,
        max_spread_bps=config.max_spread_bps,
        stop_loss_bps=config.stop_loss_bps,
        maker_offset_bps=config.maker_offset_bps,
        # Fee-aware quote floor for the market maker; ignored by the
        # directional strategies via the dataclass-field filter.
        maker_fee_bps=config.maker_fee_bps,
    )
    risk_limits = RiskLimits(
        max_gross_leverage=config.max_gross_leverage,
        max_gross_notional=config.max_gross_notional,
        max_net_notional=config.max_net_notional,
        daily_loss_limit=config.daily_loss_limit,
    )
    engine = TradingEngine(
        feed=feed,
        gw=gateway,
        strategy=strategy,
        order_manager=order_manager,
        symbol=config.symbol,
        initial_capital=config.initial_capital,
        circuit_breaker_pct=config.circuit_breaker_pct,
        risk_limits=risk_limits,
        risk_sample_interval=config.risk_sample_interval,
        max_feed_age_seconds=config.max_feed_age_seconds,
        maker_fee_bps=config.maker_fee_bps,
        taker_fee_bps=config.taker_fee_bps,
    )
    engine.start()

    # Route SIGTERM (e.g. `docker stop` / Kubernetes termination) through the same
    # graceful-shutdown path as Ctrl+C by raising KeyboardInterrupt from the handler,
    # so a container stop cancels resting orders and flattens the position.
    def _request_shutdown(signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _request_shutdown)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logging.info("[live] shutdown signal received (Ctrl+C / SIGTERM); flattening")
        flatten_and_shutdown(config.symbol, engine, gateway, order_manager)


def initialize_live_clients(config: LiveTradingConfig):
    load_dotenv(dotenv_path=config.credentials_file)
    api_key = os.getenv("API_KEY")
    api_secret = os.getenv("API_SECRET")
    if not api_key or not api_secret:
        logging.error("No credentials found at %s; see README.md (Getting Started)", config.credentials_file)
        sys.exit(1)

    from execution import ExecutionGateway
    from market_data import MarketDataFeed

    feed = MarketDataFeed(config.symbol)
    feed.connect()
    gateway = ExecutionGateway(
        api_key=api_key,
        api_secret=api_secret,
        symbol=config.symbol,
        testnet=config.testnet,
    )
    err = gateway.set_leverage(config.leverage)
    if err:
        logging.error("Failed to set leverage: %s", err)
        sys.exit(1)

    logging.info("live clients initialized | symbol=%s leverage=%sx", config.symbol, config.leverage)
    return feed, gateway


def flatten_and_shutdown(symbol: str, engine, gateway, order_manager: LiveOrderManager) -> None:
    engine.cancel_all_pending_limit_orders()
    position = engine.get_position(symbol)
    if abs(position) < 1e-9:
        logging.info("[live] No open position")
        return

    flatten_side = Side.SELL if position > 0 else Side.BUY
    quantity = abs(position)
    logging.info("[live] Flattening %.6f %s at market", quantity, symbol)
    if not order_manager.place_market_order(symbol, flatten_side, quantity):
        logging.error("[live] FAILED to flatten; manual action required on exchange")
        return

    time.sleep(0.3)
    result = gateway.query_order(order_manager.last_order_id)
    fill_price = (
        float(result.avg_price)
        if result.success and result.avg_price not in ("", "0")
        else 0.0
    )
    if fill_price:
        logging.info("[live] Flattened @ %.2f", fill_price)
    else:
        logging.warning("[live] Flatten order sent but fill not confirmed")
