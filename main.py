import os
import sys
import time
import logging
from pathlib import Path
from dotenv import load_dotenv

from market_data import MarketDataFeed
from aggregator  import Aggregator
from execution   import ExecutionGateway

logging.basicConfig(
    format="%(asctime)s [%(levelname)-5.5s] %(message)s",
    level=logging.INFO
)

# ---------------------------------------------------------------------------
# Credentials — stored in vault/ inside the project (gitignored)
# Each team member creates their own vault/secret_file.txt
# See SETUP.md for instructions
# ---------------------------------------------------------------------------
VAULT_PATH = Path(__file__).parent / "vault" / "secret_file.txt"
load_dotenv(dotenv_path=VAULT_PATH)
API_KEY    = os.getenv("API_KEY")
API_SECRET = os.getenv("API_SECRET")

if not API_KEY or not API_SECRET:
    logging.error(f"No credentials found at {VAULT_PATH} -- see SETUP.md")
    sys.exit(1)

logging.info("API credentials loaded.")

# ---------------------------------------------------------------------------
# Tuning — adjust before running
# ---------------------------------------------------------------------------
LEVERAGE = 1       # 1–125; set to 1 for no leverage (safe default)

# ---------------------------------------------------------------------------
# Main application loop
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    feed = MarketDataFeed("BTCUSDT")
    feed.connect()   # spawns background Rust/tokio thread; returns immediately

    agg = Aggregator(depth_levels=5)

    gw = ExecutionGateway(
        api_key    = API_KEY,
        api_secret = API_SECRET,
        symbol     = "BTCUSDT",
        testnet    = True,       # change to False for live trading
    )

    err = gw.set_leverage(LEVERAGE)
    if err:
        logging.error(f"Failed to set leverage: {err}")
        sys.exit(1)
    logging.info(f"Leverage set to {LEVERAGE}x.")

    logging.info("Waiting for order book sync...")
    while not feed.is_synced():
        time.sleep(0.1)

    logging.info("Order book synced. Entering market state loop.")
    logging.info(f"Book depth: {feed.level_count()} (bid levels, ask levels)")

    try:
        while True:
            bids = feed.get_bids(10)
            asks = feed.get_asks(10)

            if bids and asks:
                state = agg.compute(bids, asks, int(time.time() * 1000))
                logging.info(
                    f"mid={state.mid:,.2f}  "
                    f"spread={state.spread:.4f}  "
                    f"micro={state.microprice:,.4f}  "
                    f"imb={state.book_imbalance:.4f}"
                )

            time.sleep(0.1)

    except KeyboardInterrupt:
        logging.info("Stopped by user.")
