# QF635 — Market Microstructure & Algorithmic Trading

Algorithmic trading system for Binance Futures (BTCUSDT testnet). Built in Rust + Python:
Rust handles latency-critical market data and order execution; Python handles strategy logic,
risk management, backtesting, and the monitoring dashboard.

See [SETUP.md](SETUP.md) to get the environment running.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        Live Trading                             │
│                                                                 │
│  Binance WS ──► market_data (Rust) ──► TradingEngine (Python)  │
│                         │                      │                │
│               aggregator (Rust)          Strategy (Python)      │
│           microprice / OBI / spread            │                │
│                                         place_limit_order       │
│                                         place_market_order      │
│                                                │                │
│                                    execution (Rust) ──► Binance │
│                                     REST: GTX / GTC / market    │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│                        Backtesting                              │
│                                                                 │
│  btcusdt_1s_30m.csv ──► SimulatedGateway ──► BacktestEngine    │
│                         resting GTX limits      │               │
│                         per-bar fill check   Strategy           │
│                                                 │               │
│                                          Performance Report      │
│                               Sharpe / max drawdown / IC / hits │
└─────────────────────────────────────────────────────────────────┘
```

---

## Project Structure

```
├── market_data/          Rust — Binance WebSocket depth feed + LocalOrderBook
├── aggregator/           Rust — microprice, OBI, spread per tick
├── execution/            Rust — order REST API (market, GTX limit, query, cancel)
│
├── trading_engine.py     Live engine: feed→callback bridge, limit fill polling,
│                         cancel-on-shutdown, kill switch, circuit breaker
├── strategy.py           Strategy (currently MA crossover placeholder — replace this)
├── order_manager.py      LiveOrderManager + SimulatorOrderManager interface
├── position_manager.py   Signed position tracking, realized/unrealized PnL, MTM
├── risk_manager.py       Equity curve, current drawdown, max drawdown, peak ratchet
├── dashboard_store.py    JSON pub/sub for dashboard state
├── dashboard.py          Dash web dashboard (equity, PnL, positions, orders, risk)
├── main.py               Live entry point: wires all components, graceful Ctrl+C
│
├── backtest/
│   ├── simulated_gateway.py      Replay engine: market fills + GTX resting limit sim
│   ├── simulator_order_manager.py Backtest OrderManager (routes to SimulatedGateway)
│   ├── trading_engine_backtest.py Backtest TradingEngine (callback pattern, no threads)
│   ├── download_data.py           Fetches BTCUSDT 1s agg trades from Binance public API
│   ├── main_ma_backtest.py        Backtest entry point + performance report
│   └── data/btcusdt_1s_30m.csv   30 min × 1s sample data (1801 bars)
│
└── analytics/
    ├── calc_maxdrawdown.py               Max drawdown + percentage
    ├── calc_signal_information_content.py Pearson IC, rank IC, t-stat, hit rate
    ├── calc_portfolio_var.py             Portfolio VaR (exists, not yet wired)
    └── calc_whites_reality_check.py      White's Reality Check (exists, not yet wired)
```

---

## Implementation Status

### Rust Infrastructure
| Module | Status | Notes |
|---|---|---|
| `market_data` | Done | WS depth feed, snapshot sync, auto-reconnect on gap |
| `aggregator` | Done | Microprice, OBI, spread, mid |
| `execution` | Done | market_order, limit_order (GTX/GTC), query_order, cancel_order, set_leverage |

### Live Trading Engine
| Component | Status | Notes |
|---|---|---|
| `trading_engine.py` | Done | Feed→callback bridge; limit fill polling every 500ms; `cancel_all_pending_limit_orders()` |
| `order_manager.py` | Done | Notional limit guard; GTX/GTC TIF selection; `last_order_id` for fill queries |
| `position_manager.py` | Done | Long/short position, avg entry, realized PnL, MTM |
| `risk_manager.py` | Done | Equity curve, current/max drawdown, peak ratchet |
| `dashboard.py` | Done | Real-time equity, PnL, drawdown, positions, orders; kill switch + exit program buttons |
| Circuit breaker | Done | `circuit_breaker_pct` param on both engines; blocks orders; shown on dashboard |
| Kill switch | Done | Dashboard button → JSON → engine poll; blocks new orders |
| Graceful shutdown | Done | Ctrl+C → cancel pending limits → flatten open position at market |

### Strategy
| Component | Status | Notes |
|---|---|---|
| Callback interface | Done | `on_orderbook`, `on_agg_trade`, `on_execution`; `set_trading_engine()` |
| Order type split | Done | Signals → GTX limit at bid/ask; risk exits → market order |
| Signal logic | **Placeholder** | Currently MA crossover (10/30 SMA). **Replace with real OBI + microprice signal** |
| Stop-loss | **Missing** | No per-position SL. Circuit breaker is session-level only |

### Backtesting
| Component | Status | Notes |
|---|---|---|
| `SimulatedGateway` | Done | Market fills + GTX resting limit queue; per-bar price-cross fill check; `cancel_limit_order()` |
| `BacktestTradingEngine` | Done | Same callback interface as live engine; circuit breaker included |
| Performance report | Done | Sharpe, max drawdown, IC + hit rate (5 horizons), fill table |
| Data download | Done | `download_data.py` fetches from Binance public API, saves CSV |
| White's Reality Check | **Not wired** | `calc_whites_reality_check.py` exists but not called from backtest |
| Portfolio VaR | **Not wired** | `calc_portfolio_var.py` exists but not called from risk manager or backtest |
| Fee accounting | **Partial** | Spread simulated (2bps default); explicit maker/taker fee deduction not modelled |
| Data coverage | **Short** | Only 30 min × 1s. Extend `download_data.py` for days/weeks of data |

---

## Order Execution Design

All **signal-driven entries** use **GTX (post-only maker) limit orders** posted at the best
bid (BUY) or best ask (SELL). This earns the maker rebate and avoids crossing the spread.

All **risk management exits** (circuit breaker flatten, stop-loss, emergency shutdown) use
**market orders** — guaranteed fill, accepts taker cost.

GTX fill condition in backtest: buy limit at P fills when `ask ≤ P`; sell when `bid ≥ P`.
For a maker order posted at the bid, price must move back at least one spread width. This is
conservative and correct — it reflects that maker fills only happen when price comes to you.

---

## Risk Controls

| Control | Trigger | Effect |
|---|---|---|
| Circuit breaker | `abs(max_drawdown_pct) ≥ threshold` | Blocks all new orders for the session |
| Kill switch | Dashboard button | Blocks new orders (reversible via dashboard) |
| Exit program | Dashboard button | Terminates the process (`os._exit(0)`) |
| Graceful shutdown | Ctrl+C | Cancels pending limits → flattens position at market |

Circuit breaker is disabled by default (`circuit_breaker_pct=0.0`). Pass e.g.
`circuit_breaker_pct=0.10` to halt at 10% drawdown.

---

## Running the System

```bash
# Live trading (testnet)
python main.py

# Dashboard (separate terminal)
python dashboard.py       # opens at http://localhost:8052

# Backtest
python backtest/main_ma_backtest.py
```

---

## Where to Continue

The infrastructure is complete. The remaining work is all in **strategy logic**:

1. **Replace `strategy.py`** — implement the real OBI + microprice signal. The callback
   interface (`on_orderbook`, `on_execution`) and order type split (limit entries, market
   exits) are already wired. Only `_trade_to_signal` needs to change.

2. **Wire `aggregator` into the live engine** — the `aggregator` Rust module already
   computes `book_imbalance` and `microprice`, but these values are not currently available
   inside `on_orderbook`. The live engine's bridge thread (`_poll_orderbook_forever` in
   `trading_engine.py`) builds an `OrderBook` from raw bid/ask levels but does not call
   `aggregator.compute()`. Two options:
   - **Option A (simpler):** compute OBI and microprice directly from the `OrderBook` object
     inside `strategy.on_orderbook` — the raw bid/ask levels are available via
     `book.get_best_bid()`, `book.get_best_ask()`, and the full `bids`/`asks` lists.
   - **Option B (reuse Rust):** instantiate `Aggregator` in `trading_engine.py`, call
     `agg.compute(bids, asks, timestamp)` in the poll loop, and pass the resulting
     `MarketState` to the strategy alongside the `VenueOrderBook`.
   Option A requires no changes to `trading_engine.py` and is sufficient for OBI from
   top-of-book. Option B is cleaner if the strategy needs deeper-level aggregation.

3. **Add a stop-loss** — inside `on_orderbook`: if `trading_engine.get_position(symbol) != 0`
   and unrealized PnL crosses `-SL_DOLLARS`, call `trading_engine.place_market_order(...)`
   to flatten. Market order bypasses GTX and guarantees exit.

4. **Extend backtest data** — edit `download_data.py` to pull more days and re-run
   `main_ma_backtest.py`. The backtest pipeline is data-agnostic.

5. **Wire analytics** — call `calc_whites_reality_check` and `calc_portfolio_var` from
   `main_ma_backtest.py` to complete the §9 report section.

6. **Compile `execution/`** — already fixed in SETUP.md; confirm teammates recompile after
   pulling.
