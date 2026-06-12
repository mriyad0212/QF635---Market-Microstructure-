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
        logging.info("Stopped.")
