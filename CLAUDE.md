# QF635 Project Context

## Project layout

```
Desktop/Projects/QF635.../          ← this project (Rust + Python trading system)
  market_data/                      Rust/PyO3 — WebSocket order book feed
  aggregator/                       Rust/PyO3 — mid, spread, microprice, OBI
  execution/                        Rust/PyO3 — Binance REST order gateway
  personal/                         gitignored — personal strategy + main loop
  main.py                           team entry point

OneDrive/.../smu/QF635-2026a/       ← course reference repo (read-only)
  classes/week_01 … week_08         course exercise scripts (see table below)
```

Credentials: `C:\Users\zelin.kee.2024\vault\binance_testnet.txt` (outside project, never committed)

---

## Course scripts — `smu/QF635-2026a/classes/`

`_ans.py` files are completed answer versions of the matching exercise file.

### Week 1 — Debugging, Functions, Data Structures & JSON

| Script(s) | Description |
|-----------|-------------|
| `1_debugger.py` / `1_debugger2.py` | Breakpoint debugging — stepping through code to inspect variable state |
| `2_debug_method.py` + `_ans` | Use the debugger to reverse-engineer a mystery function (monotonic list check) |
| `3_debugger_callstack.py` | Call stack behavior illustrated with a nested dinner-cooking analogy |
| `4_function.py` + `_ans` | Implement a mid-price function between bid and ask |
| `5_list.py` + `_ans` | Find best bid/ask from lists and compute mid-price |
| `6_dictionary.py` + `_ans` | Map prices to sizes using dicts; compute size-weighted mid (VWAP) |
| `7_parse_json.py` + `_ans` | Parse JSON order book data and calculate mid-price |
| `8_simulate_prices.py` + `_ans` | Simulate stock prices with Geometric Brownian Motion and plot via matplotlib |

### Week 2 — Time, Logging, REST APIs & Polling

| Script(s) | Description |
|-----------|-------------|
| `1_timestamp.py` + `_ans` | Convert epoch milliseconds to human-readable timestamps |
| `2_sleep.py` + `_ans` | Periodic counter loop with `time.sleep()` and keyboard interrupt handling |
| `3_logging.py` + `_ans` | Replace `print()` with structured `logging` |
| `4_program.py` + `_ans` | `if __name__ == "__main__"` pattern and encapsulating logic in functions |
| `5_api_json.py` + `_ans` | Parse JSON market data; compute standard mid vs VWAP mid |
| `6_api_public.py` + `_ans` | Fetch exchange instrument metadata via HTTP GET |
| `7_api_public_depth.py` + `_ans` | Query order book depth with parameters; extract best bid/ask |
| `8_api_depth_polling.py` + `_ans` | Live polling loop for real-time market data with error handling and rate limiting |

### Week 3 — OOP, Order Book Modelling & Authentication

| Script(s) | Description |
|-----------|-------------|
| `1_class.py` + `_ans` | Class basics — `Account` class managing balance and transactions |
| `2a_class_tier.py` + `_ans` | `Tier` class representing a single order book price level |
| `2b_class_orderbook.py` + `_ans` | `OrderBook` class with standard mid and VWAP mid across multiple levels |
| `3_api_orderbook.py` + `_ans` | Fetch live Binance order book and convert to `OrderBook` objects via factory pattern |
| `4_api_signature_hmac.py` + `_ans` | HMAC-SHA256 signing for authenticating private API requests |
| `5_api_account_balance.py` + `_ans` | Retrieve multi-asset account balances via authenticated API |
| `6_api_new_order.py` + `_ans` | Place market orders on Binance testnet and query order status |

### Week 4 — Order Execution, Credentials & Strategy Loops

| Script(s) | Description |
|-----------|-------------|
| `1_api_market_order.py` + `_ans` | Execute market buy/sell orders and retrieve average fill price |
| `2_api_limit_order.py` + `_ans` | Place passive limit orders that rest in the book until price is reached |
| `3_api_query_order.py` + `_ans` | Query order status by `orderId` and track lifecycle states |
| `4_api_cancel_order.py` + `_ans` | Cancel open orders via DELETE with error handling for already-filled orders |
| `5_secret_file.py` + `_ans` | Load API credentials securely from a vault file using `dotenv` |
| `6_strategy_loop.py` + `_ans` | Simple alternating buy/sell strategy loop with rate limiting |
| `7_strategy_range.py` + `_ans` | Range-trading mean reversion: buy low, sell high within defined price bounds |

### Week 5 — Concurrency, Async & WebSocket Basics

| Script(s) | Description |
|-----------|-------------|
| `1_synchronous_call.py` + `_ans` | Sequential blocking execution as the baseline before concurrency |
| `2_multithreading.py` + `_ans` | `threading.Thread` for concurrent I/O-bound tasks within the GIL |
| `3_async_coroutine.py` + `_ans` | `async`/`await` syntax and non-blocking sleep with asyncio event loop |
| `4_async_await.py` + `_ans` | Sequential execution of multiple async coroutines using `await` |
| `5_async_tasks.py` + `_ans` | Concurrent coroutines using `asyncio.create_task()` |
| `6_async_gather.py` + `_ans` | `asyncio.gather()` to launch and collect results from multiple coroutines |
| `7_async_factorial.py` + `_ans` | Concurrent asyncio pattern applied to factorial calculation |
| `8_async_loop.py` + `_ans` | Run asyncio event loop in a background thread alongside synchronous code |
| `9_async_websocket.py` + `_ans` | Subscribe to Binance Futures aggTrade stream via `asyncio` + `websockets` |
| `10_async_client.py` | OOP WebSocket client with state tracking for Binance aggTrade stream |

### Week 6 — Event-Driven Market Data & Strategy Integration

| Script(s) | Description |
|-----------|-------------|
| `1_ws_depth_update.py` + `_ans` | Process incremental order book delta updates; detect ADD/MODIFY/DELETE |
| `2_ws_depth_cache.py` + `_ans` | Maintain a synced local order book via snapshot + delta management |
| `3_depth_gateway.py` + `_ans` | OOP gateway for real-time order book monitoring with best bid/ask tracking |
| `4_execution_stream.py` + `_ans` | Listen to Binance Futures user data stream for fills, cancels, and account updates |
| `5_callback.py` + `_ans` | Callback-based event-driven design for loose coupling between data and handlers |
| `6_strategy_gateway_ans.py` | Complete event-driven gateway wiring order book, execution, and trade callbacks |
| `7_pair_trading_ans.py` | Multi-symbol gateway with BTC/ETH pair trading strategy using log-spread z-scores |

### Week 7 — Live Trading Engine & Dashboard

| Script | Description |
|--------|-------------|
| `trading_engine.py` | Core engine wiring gateway, order manager, strategy, and position/risk/dashboard |
| `gateway.py` | Reusable multi-symbol Binance Futures gateway with order book, execution, and trade callbacks |
| `order_manager.py` | Abstract order manager and `LiveOrderManager` with pre-trade risk checks |
| `position_manager.py` | Tracks positions, average entry prices, and realized/unrealized PnL per symbol |
| `risk_manager.py` | Equity-curve drawdown and risk metrics for live monitoring |
| `strategy_simple.py` | Minimal strategy template demonstrating the callback interface |
| `strategy_ma.py` | Moving average crossover strategy with configurable windows and position targeting |
| `strategy_pair.py` | Live BTC/ETH pair trading using rolling log-spread z-score for entry/exit |
| `main_simple.py` | Entry point for minimal strategy |
| `main_ma.py` | Entry point for moving average crossover strategy |
| `main_pair.py` | Entry point for BTC/ETH pair trading strategy with kill-switch |
| `dashboard.py` | Dash web app — live equity, PnL, positions, orders, risk metrics, kill-switch |
| `dashboard_store.py` | JSON file persistence loosely coupling trading engine to dashboard |
| `calc_maxdrawdown.py` | Maximum drawdown and drawdown duration from an equity curve |
| `calc_portfolio_var.py` | 1-day 95% Value-at-Risk from portfolio weights and covariance matrix |

### Week 8 — Backtesting, Analytics & Sentiment

**Standalone scripts**

| Script | Description |
|--------|-------------|
| `demo_vectorized_vs_event_driven_backtest.py` | Side-by-side comparison of vectorized (pandas) vs event-driven backtesting |
| `calc_optimal_hedges.py` | Hedge ratios and variance reduction for portfolio risk mitigation |
| `calc_signal_information_content.py` | Information Coefficient (IC), rank IC, and hit rate for signal evaluation |
| `calc_whites_reality_check.py` | Data-snooping-adjusted p-value via moving block bootstrap across strategies |
| `calc_sentiment_time_decay.py` | Exponential decay of news sentiment scores with configurable half-life |
| `query_alphavantage_news_sentiment.py` | Fetch ticker news and sentiment scores from Alpha Vantage API |
| `query_gemini_news_sentiment.py` | Use Google Gemini AI to extract structured sentiment and topics from news text |

**`pair_backtest/` — event-driven backtest engine**

| Script | Description |
|--------|-------------|
| `draw_event_driven_backtest_design.py` | Generate a matplotlib architecture diagram of the backtest system, saved as PNG |
| `download_binance_1s_data.py` | Download 1-second OHLCV data from Binance and save to CSV |
| `main_pair_backtest.py` | Entry point — runs full event-driven BTC/ETH pair backtest and prints performance report |
| `vectorized_pair_backtest.py` | Fast pandas-based pair backtest using column operations (no event loop) |
| `trading_engine.py` | Backtest engine routing simulated fills and tracking performance metrics |
| `simulated_gateway.py` | Mock exchange gateway replaying historical CSV data and firing order book callbacks |
| `simulator_order_manager.py` | Simulated order execution with configurable latency, slippage, and partial fills |
| `strategy_pair.py` | Pair trading strategy adapted for backtesting via the same callback interface as live trading |
| `order_manager.py` | Abstract order manager base class for the backtest engine |
| `position_manager.py` | Backtest position tracker — fills → positions, average entry, realized/unrealized PnL |
| `risk_manager.py` | Equity curve drawdown and risk metrics for end-of-run performance report |
| `dashboard_store.py` | JSON state persistence reused from Week 7; couples backtest engine to dashboard |

**`pair_backtest/common/` — shared interfaces**

| Script | Description |
|--------|-------------|
| `interface_book.py` | `PriceLevel`, `OrderBook`, `VenueOrderBook` data classes |
| `interface_order.py` | Order lifecycle enums (`Side`, `OrderType`, `OrderStatus`) and `NewOrderSingle` / `OrderEvent` |
| `interface_trade.py` | `AggTrade` data class for aggregated trade events |
| `__init__.py` | Package marker making `common/` importable as a module |
