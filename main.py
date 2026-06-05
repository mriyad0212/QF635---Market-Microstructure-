import os
import sys
import time
import logging
from pathlib import Path
from dotenv import load_dotenv

from market_data import MarketDataFeed
from aggregator  import Aggregator
from execution   import ExecutionGateway
from strategy          import Strategy
from position_manager  import PositionManager
from risk_manager      import RiskManager
from dashboard_store   import DashboardStore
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
TRADE_QTY       = 0.1        # BTC per position
INITIAL_CAPITAL = 10_000.0   # USDT — set to your actual account balance
SYMBOL          = "BTCUSDT"
LEVERAGE        = 1    # team to decide — 1 = no leverage (safe default)

# ---------------------------------------------------------------------------
# Main application loop
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    feed     = MarketDataFeed(SYMBOL)
    feed.connect()   # spawns background Rust/tokio thread; returns immediately

    agg      = Aggregator(depth_levels=5)
    strategy = Strategy()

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

    # ── Higher-level modules ─────────────────────────────────────────────────
    pos_manager  = PositionManager(initial_capital=INITIAL_CAPITAL)
    risk_manager = RiskManager()
    dash_store   = DashboardStore("state/dashboard_state.json")
    order_mgr    = LiveOrderManager(gateway=gw, max_order_notional=10_000.0)

    logging.info("Waiting for order book sync...")
    while not feed.is_synced():
        time.sleep(0.1)
    logging.info("Order book synced. Running strategy.")

    cumulative_pnl = 0.0
    trade_count    = 0
    win_count      = 0
    _poll_counter  = 0
    _mtm_counter   = 0

    try:
        while True:
            bids = feed.get_bids(10)
            asks = feed.get_asks(10)

            if bids and asks:
                state   = agg.compute(bids, asks, int(time.time() * 1000))
                signals = strategy.compute_signals(state, bids, asks)

                # ── Mark-to-market every 10 bars (1 second) ─────────────────
                _mtm_counter += 1
                if _mtm_counter >= 10:
                    _mtm_counter = 0
                    pos_manager.mark_to_market(SYMBOL, state.mid)
                    risk_manager.on_equity_update(pos_manager.get_equity())

                if strategy.last_fast_ema and strategy.last_slow_ema:
                    ema_spread = strategy.last_fast_ema - strategy.last_slow_ema
                    ema_str = (
                        f"fast={strategy.last_fast_ema:,.2f}  "
                        f"slow={strategy.last_slow_ema:,.2f}  "
                        f"spread={ema_spread:+.2f}"
                    )
                else:
                    ema_str = f"mid={state.mid:,.2f}"
                logging.info(
                    f"{ema_str}  "
                    f"positions={len(strategy.positions)}  "
                    f"actions={len(signals)}  "
                    f"equity={pos_manager.get_equity():.2f}  "
                    f"dd={risk_manager.get_max_drawdown_pct()*100:.2f}%"
                )

                # ── Separate signals by type ──────────────────────────────────
                exits   = [s for s in signals if s['action'] in ('EXIT_TP', 'EXIT_SL', 'EXIT_TREND')]
                enters  = [s for s in signals if s['action'] == 'ENTER_LIMIT']
                cancels = [s for s in signals if s['action'] == 'CANCEL_ENTRY']

                # ── Cancel pending limit orders ───────────────────────────────
                for sig in cancels:
                    if sig['order_id'] is not None:
                        gw.cancel_order(sig['order_id'])
                    strategy.on_removed(sig['position_id'])
                    logging.info(
                        f"  CANCELLED pos={sig['position_id']}  "
                        f"order_id={sig['order_id']}  reason={sig['reason']}"
                    )

                # ── Batch all exits into a single market sell ─────────────────
                if exits:
                    total_qty = round(len(exits) * TRADE_QTY, 8)
                    if order_mgr.place_market_order(SYMBOL, Side.SELL, total_qty):
                        time.sleep(0.2)
                        filled     = gw.query_order(order_mgr.last_order_id)
                        exit_price = (float(filled.avg_price)
                                      if filled.success and filled.avg_price not in ("", "0")
                                      else state.mid)
                        label_map  = {'EXIT_TP': 'TP', 'EXIT_SL': 'SL', 'EXIT_TREND': 'TREND'}
                        label      = label_map.get(exits[0]['action'], 'EXIT')
                        for sig in exits:
                            entry_fee = sig['entry_price'] * TRADE_QTY * Strategy.MAKER_FEE
                            exit_fee  = exit_price         * TRADE_QTY * Strategy.TAKER_FEE
                            pnl = (exit_price - sig['entry_price']) * TRADE_QTY - entry_fee - exit_fee
                            cumulative_pnl += pnl
                            trade_count    += 1
                            if pnl > 0:
                                win_count += 1

                            pos_manager.on_fill(SYMBOL, Side.SELL, exit_price, TRADE_QTY)
                            risk_manager.on_equity_update(pos_manager.get_equity())

                            strategy.on_removed(sig['position_id'])
                            logging.info(
                                f"  {label} EXIT pos={sig['position_id']}  "
                                f"entry={sig['entry_price']:.2f}  avg={exit_price:.2f}  "
                                f"trade PnL≈${pnl:+.4f}  cumulative≈${cumulative_pnl:+.4f}"
                            )
                        logging.info(
                            f"  Batch exited {len(exits)} position(s) "
                            f"@ {exit_price:.2f}  qty={total_qty}"
                        )

                        dash_store.publish(
                            summary={
                                "equity":            pos_manager.get_equity(),
                                "total_pnl":         pos_manager.get_total_pnl(),
                                "realized_pnl":      pos_manager.total_realized_pnl,
                                "unrealized_pnl":    pos_manager.total_unrealized_pnl,
                                "max_drawdown":      risk_manager.get_max_drawdown(),
                                "max_drawdown_pct":  risk_manager.get_max_drawdown_pct(),
                            },
                            positions=pos_manager.get_positions_snapshot(),
                        )
                    else:
                        logging.warning("  Batch exit failed — see order_mgr logs above")

                # ── Limit order entries ───────────────────────────────────────
                for sig in enters:
                    if order_mgr.place_limit_order(SYMBOL, Side.BUY, sig['price'], TRADE_QTY, post_only=False):
                        strategy.on_order_placed(sig['position_id'], order_mgr.last_order_id)
                        logging.info(
                            f"  LIMIT BUY pos={sig['position_id']}  "
                            f"price={sig['price']:.2f}  order_id={order_mgr.last_order_id}"
                        )
                    else:
                        strategy.on_removed(sig['position_id'])
                        logging.warning(
                            f"  Limit order failed pos={sig['position_id']} — see order_mgr logs above"
                        )

                # ── Poll for fills on pending positions (every 5 bars ≈ 500ms) ─
                _poll_counter += 1
                if _poll_counter >= 5:
                    _poll_counter = 0
                    for pos in [p for p in strategy.positions
                                if p['status'] == 'PENDING' and p['order_id'] is not None]:
                        check = gw.query_order(pos['order_id'])
                        if check.success and check.status == 'FILLED':
                            entry = (float(check.avg_price)
                                     if check.avg_price not in ("", "0")
                                     else state.mid)
                            strategy.on_filled(pos['id'], entry)
                            pos_manager.on_fill(SYMBOL, Side.BUY, entry, TRADE_QTY)
                            risk_manager.on_equity_update(pos_manager.get_equity())
                            logging.info(
                                f"  LIMIT FILLED pos={pos['id']}  avg={entry:.2f}  "
                                f"equity={pos_manager.get_equity():.2f}"
                            )

            time.sleep(0.1)

    except KeyboardInterrupt:
        logging.info("Stopped by user — flattening all positions...")

        # Cancel all pending limit orders first
        for pos in [p for p in strategy.positions
                    if p['status'] == 'PENDING' and p['order_id'] is not None]:
            gw.cancel_order(pos['order_id'])
            logging.info(f"  Cancelled pending pos={pos['id']}  order_id={pos['order_id']}")

        # Close all open long positions in a single batch sell
        longs = [p for p in strategy.positions if p['status'] == 'LONG']
        if longs:
            total_qty = round(len(longs) * TRADE_QTY, 8)
            if order_mgr.place_market_order(SYMBOL, Side.SELL, total_qty):
                time.sleep(0.2)
                filled = gw.query_order(order_mgr.last_order_id)
                exit_price = (float(filled.avg_price)
                              if filled.success and filled.avg_price not in ("", "0")
                              else 0.0)
                for pos in longs:
                    if exit_price > 0 and pos['entry_price'] > 0:
                        entry_fee = pos['entry_price'] * TRADE_QTY * Strategy.MAKER_FEE
                        exit_fee  = exit_price         * TRADE_QTY * Strategy.TAKER_FEE
                        pnl = (exit_price - pos['entry_price']) * TRADE_QTY - entry_fee - exit_fee
                        cumulative_pnl += pnl
                        trade_count    += 1
                        if pnl > 0:
                            win_count += 1
                        pos_manager.on_fill(SYMBOL, Side.SELL, exit_price, TRADE_QTY)
                risk_manager.on_equity_update(pos_manager.get_equity())
                logging.info(f"  Closed {len(longs)} long(s) @ {exit_price:.2f}  qty={total_qty}")
            else:
                logging.warning(f"  FAILED to close positions — see order_mgr logs above")
                logging.warning("  MANUAL ACTION REQUIRED — close positions on Binance!")

        # ── Session summary ───────────────────────────────────────────────────
        loss_count = trade_count - win_count
        win_rate   = (win_count / trade_count * 100) if trade_count > 0 else 0.0
        sep = "─" * 56
        logging.info(sep)
        logging.info("  SESSION SUMMARY")
        logging.info(
            f"  Trades:        {trade_count}  |  "
            f"Wins: {win_count}  |  Losses: {loss_count}  |  "
            f"Win rate: {win_rate:.0f}%"
        )
        logging.info(f"  Total PnL:     ${cumulative_pnl:+.4f}")
        logging.info(f"  Final equity:  ${pos_manager.get_equity():.2f}")
        logging.info(f"  Max drawdown:  ${risk_manager.get_max_drawdown():.2f}  "
                     f"({risk_manager.get_max_drawdown_pct()*100:.2f}%)")
        logging.info(sep)

        dash_store.publish(
            summary={
                "equity":           pos_manager.get_equity(),
                "total_pnl":        pos_manager.get_total_pnl(),
                "realized_pnl":     pos_manager.total_realized_pnl,
                "unrealized_pnl":   pos_manager.total_unrealized_pnl,
                "max_drawdown":     risk_manager.get_max_drawdown(),
                "max_drawdown_pct": risk_manager.get_max_drawdown_pct(),
            },
            positions=pos_manager.get_positions_snapshot(),
        )
