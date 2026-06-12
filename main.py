import os
import sys
import time
import logging
from pathlib import Path
from dotenv import load_dotenv

from market_data import MarketDataFeed
from execution   import ExecutionGateway
from strategy          import Strategy
from trading_engine    import TradingEngine
from order_manager     import LiveOrderManager
from backtest.common.interface_order import Side

logging.basicConfig(
    format="%(asctime)s [%(levelname)-5.5s] %(message)s",
    level=logging.INFO
)

# ---------------------------------------------------------------------------
# Credentials — vault/secret_file.txt inside the project (gitignored).
# Each team member creates their own. See SETUP.md for instructions.
# Format:  API_KEY=xxx  /  API_SECRET=xxx
# ---------------------------------------------------------------------------
VAULT_PATH = Path(__file__).parent / "vault" / "secret_file.txt"
load_dotenv(dotenv_path=VAULT_PATH)
API_KEY    = os.getenv("API_KEY")
API_SECRET = os.getenv("API_SECRET")

if not API_KEY or not API_SECRET:
    logging.error(f"No credentials found at {VAULT_PATH} — see SETUP.md")
    sys.exit(1)

logging.info("API credentials loaded.")

# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------
SYMBOL          = "BTCUSDT"
TRADE_QTY       = 0.1         # BTC per position (0.1 BTC ≈ $10k notional at $100k)
INITIAL_CAPITAL = 10_000.0    # USDT — set to your actual account balance
LEVERAGE        = 1           # 1 = no leverage (safe default); team to decide
SHORT_WINDOW    = 10          # bars — short SMA (1s at 100ms poll)
LONG_WINDOW     = 30          # bars — long SMA  (3s at 100ms poll)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    feed = MarketDataFeed(SYMBOL)
    feed.connect()   # spawns background Rust/tokio thread; returns immediately

    gw = ExecutionGateway(
        api_key    = API_KEY,
        api_secret = API_SECRET,
        symbol     = SYMBOL,
        testnet    = True,   # change to False for live account
    )

    err = gw.set_leverage(LEVERAGE)
    if err:
        logging.error(f"Failed to set leverage: {err}")
        sys.exit(1)
    logging.info(f"Leverage set to {LEVERAGE}x.")

    order_mgr = LiveOrderManager(gateway=gw, max_order_notional=10_000.0)

    strategy = Strategy(
        short_window   = SHORT_WINDOW,
        long_window    = LONG_WINDOW,
        trade_quantity = TRADE_QTY,
    )

    engine = TradingEngine(
        feed            = feed,
        gw              = gw,
        strategy        = strategy,
        order_manager   = order_mgr,
        symbol          = SYMBOL,
        initial_capital = INITIAL_CAPITAL,
    )

    engine.start()   # blocks until order book synced, then starts poll thread

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logging.info("[main] Ctrl+C — graceful shutdown...")

        # Step 1: Cancel any pending entry limit orders (not yet filled)
        engine.cancel_all_pending_limit_orders()

        # Step 2: Flatten any open position at market (risk management action —
        # use order_mgr directly to bypass the circuit breaker check)
        position = engine.get_position(SYMBOL)
        if abs(position) > 1e-9:
            flatten_side = Side.SELL if position > 0 else Side.BUY
            qty = abs(position)
            logging.info("[main] Flattening %.6f %s at market...", qty, SYMBOL)
            if order_mgr.place_market_order(SYMBOL, flatten_side, qty):
                time.sleep(0.3)
                result = gw.query_order(order_mgr.last_order_id)
                fill_price = (float(result.avg_price)
                              if result.success and result.avg_price not in ("", "0") else 0.0)
                if fill_price:
                    logging.info("[main] Flattened @ %.2f", fill_price)
                else:
                    logging.warning("[main] Flatten order placed but fill not confirmed — "
                                    "check Binance!")
            else:
                logging.error("[main] FAILED to flatten — MANUAL ACTION REQUIRED on Binance!")
        else:
            logging.info("[main] No open position.")

        logging.info("[main] Session ended.")
