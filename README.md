# QF635 — Market Microstructure & Algorithmic Trading

Algorithmic trading system for Binance USD-M perpetual futures (BTCUSDT / ETHUSDT / SOLUSDT).
Built in Rust + Python: Rust handles latency-critical market data and order execution; Python
handles strategy logic, risk management, backtesting, and the monitoring dashboard.

> **Working on the code (human teammate or AI agent)?** Read **[AGENTS.md](AGENTS.md)** for the
> project goal, architecture, design rationale, and the hard constraints — e.g. never run
> `python main.py --mode live` casually (it places testnet orders with `vault/` keys), and the
> report headline is *rebate-driven*, not spread capture.

---

## Getting Started

### Prerequisites

| Tool | Version |
|---|---|
| Python | 3.9+ (code targets 3.9; the Docker image uses 3.11) |
| Rust | latest stable (1.70+), via https://rustup.rs |

### Install

```bash
# 1. Virtual environment
python3 -m venv .venv && source .venv/bin/activate     # Windows: .\.venv\Scripts\activate

# 2. Python dependencies
pip install -r requirements.txt

# 3. Compile the Rust modules (not committed — each person compiles locally)
for m in market_data aggregator execution; do (cd $m && python -m maturin develop); done
```

Recompile a crate (`python -m maturin develop`) only after editing its `.rs` files; Python
files run directly with no build step.

### API credentials (live/testnet only)

Create `vault/secret_file.txt` in the project root (it is gitignored — never commit it):

```
API_KEY=your_testnet_api_key_here
API_SECRET=your_testnet_api_secret_here
```

Get testnet keys from https://testnet.binancefuture.com. The demo and backtest need no keys.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        Live Trading                             │
│                                                                 │
│  Binance WS ──► market_data (Rust) ──► TradingEngine (Python)  │
│                         │                      │                │
│               aggregator (Rust)      Strategy registry (Python) │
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
│  crypto_1m_92d.csv ───► SimulatedGateway ──► BacktestEngine    │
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
├── main.py               Unified entry point: --mode demo (random sim) | live (exchange)
│
├── market_data/          Rust: Binance WebSocket depth feed + LocalOrderBook
├── aggregator/           Rust: microprice, OBI, spread per tick
├── execution/            Rust: order REST API (market, GTX limit, query, cancel)
│
├── engine/
│   ├── trading_engine.py   Live engine: feed/callback bridge, fill polling, kill switch, breaker
│   ├── order_manager.py    LiveOrderManager + base OrderManager (place/cancel/last_order_id)
│   └── logging_config.py   Structured console + JSONL logging
├── strategies/
│   ├── strategy.py         Strategy registry: 3 directional + Avellaneda-Stoikov market maker
│   └── quoting.py          Inventory-aware quoter (reservation, optimal spread, inventory + signal skew, fee floor)
├── risk/
│   ├── risk_manager.py     Live risk engine: exposure, leverage, VaR/CVaR, Sharpe, limits, halt
│   └── position_manager.py Signed position, realized/unrealized PnL, MTM, exposure, turnover, fees
├── monitoring/
│   ├── dashboard.py        Dash web dashboard at localhost:8052
│   └── dashboard_store.py  Atomic JSON pub/sub for dashboard state
├── analytics/
│   ├── metrics.py          Sharpe/Sortino, EWMA & realized vol, VaR/CVaR, drawdown, Calmar, hit rate
│   ├── reality_check.py    White's Reality Check (moving-block bootstrap)
│   ├── markout.py          Fill-quality markout monitor (+1/+5/+10s)
│   ├── market_impact.py    Walk-the-book liquidation cost / impact curve
│   └── latency.py          Tick-to-decision latency monitor (p50/p99, throughput)
│
├── backtest/
│   ├── simulated_gateway.py      Replay engine: market fills + GTX resting limits (cross/touch fill models)
│   ├── simulator_order_manager.py Backtest OrderManager (routes to SimulatedGateway)
│   ├── trading_engine_backtest.py Backtest TradingEngine (callback pattern, no threads)
│   └── data/                     btcusdt_1s_30m.csv (sample) + crypto_1m_92d.csv (3-month 1m) + crypto_1s_3d.csv (1s slice)
├── backtester/           Backtest config, runner, result objects, CLI
├── live_trading/         Live trading config + runner
├── demo/
│   └── live_price_simulator.py    BTC/ETH/SOL random local simulator (main.py --mode demo)
├── tools/
│   ├── report_charts.py           Generates all report/deck figures + results table
│   ├── latency_benchmark.py       Tick-to-decision latency benchmark (p50/p99/throughput)
│   └── fetch_market_data.py       Downloads ~3 months (default 92d) Binance 1m OHLCV+volume + optional 1s slice (--hf-days)
└── tests/                Unit + property tests (116)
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
| `engine/trading_engine.py` | Done | Feed→callback bridge; limit fill polling every 500ms; `cancel_all_pending_limit_orders()` |
| `engine/order_manager.py` | Done | Notional limit guard; GTX/GTC TIF selection; `last_order_id` for fill queries |
| `risk/position_manager.py` | Done | Long/short position, avg entry, realized PnL, MTM, gross/net notional, turnover |
| `risk/risk_manager.py` | Done | Live risk engine: exposure, leverage, VaR/CVaR, Sharpe/Sortino, vol, limits + halt |
| `monitoring/dashboard.py` | Done | Real-time PnL, equity, **Risk & Exposure panel**, limit gauges, breach banner, **Quoting & Inventory panel**, orders, logs; kill switch + exit buttons |
| Dashboard publishing | Done | Coalesced/throttled writes (`publish_min_interval` + dirty flag) keep the hot path fast |
| Circuit breaker | Done | Drawdown threshold **plus** any critical risk-limit breach (leverage/exposure/daily loss) halts orders |
| Risk limits | Done | `RiskLimits`: position, gross/net notional, gross leverage, drawdown, daily loss, VaR; breach detection + halt signal |
| Kill switch | Done | Dashboard button → JSON → engine poll; blocks new orders |
| Graceful shutdown | Done | Ctrl+C → cancel pending limits → flatten open position at market |

### Strategy
| Component | Status | Notes |
|---|---|---|
| Callback interface | Done | `on_orderbook`, `on_agg_trade`, `on_execution`; `set_trading_engine()` |
| Order type split | Done | Signals → GTX limit at bid/ask; risk exits → market order |
| Strategy registry | Done | `microprice_imbalance`, `liquidity_mean_reversion`, `flow_momentum`, `inventory_market_maker` |
| Market making | Done | `inventory_market_maker`: Avellaneda-Stoikov two-sided quoting, inventory skew, size skew, hard cap |
| Quote management | Done | `replace_quotes`/`cancel_quotes` on both engines; requote discipline (rate limit + band + re-quote a filled side) |
| Shared execution shell | Done | Config dataclasses, signal history, maker-entry routing, optional neutral flatten |
| Stop-loss | Done | Per-position bps stop uses market order to flatten |

### Backtesting
| Component | Status | Notes |
|---|---|---|
| `SimulatedGateway` | Done | Market fills + GTX resting limit queue; per-bar price-cross fill check; `cancel_limit_order()` |
| `BacktestTradingEngine` | Done | Same callback interface as live engine; circuit breaker included |
| Performance report | Done | Sharpe, max drawdown, IC + hit rate (5 horizons), fill table |
| Data download | Done | `tools/fetch_market_data.py` fetches ~3 months of 1m OHLCV (+ optional 1s slice) from Binance public API, saves CSV |
| White's Reality Check | Done | `analytics/reality_check.py` wired into the backtest CLI and the report (data-snooping-adjusted p-value) |
| Live VaR / CVaR | Done | `analytics/metrics.py` historical + parametric VaR and CVaR wired into the live risk monitor |
| Fee accounting | Done | Explicit maker/taker fee deduction (results-table Fees column), net of 2/5 bps |
| Data coverage | Done | ~3 months of real 1-minute BTC/ETH/SOL (`crypto_1m_92d.csv`) plus a 3-day 1-second slice (`crypto_1s_3d.csv`) |
| Synthetic LOB depth | Done | Backtest can infer configurable depth imbalance from short-term price pressure |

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
| Risk-limit halt | Any critical `RiskLimits` breach (leverage, gross/net notional, position, daily loss) | Blocks all new orders + flashing dashboard banner |
| Inventory cap | Market maker position hits `max_inventory` | Pulls the inventory-increasing quote side |
| Kill switch | Dashboard button | Blocks new orders (reversible via dashboard) |
| Exit program | Dashboard button | Terminates the process (`os._exit(0)`) |
| Graceful shutdown | Ctrl+C | Cancels pending limits → flattens position at market |

The drawdown circuit breaker is disabled by default (`circuit_breaker_pct=0.0`); pass e.g.
`circuit_breaker_pct=0.10` to halt at 10% drawdown, or configure a full `RiskLimits` object on
the engine. The demo and live runners both expose these limits as CLI/config options.

---

## Running the System

```bash
# Demo: random local simulator (no API keys), in one terminal
python main.py --mode demo

# Dashboard (separate terminal)
python monitoring/dashboard.py   # opens at http://localhost:8052

# Live trading (Binance USD-M testnet, needs API keys)
python main.py --mode live

# Docker presentation demo: dashboard + BTC/ETH/SOL simulator
docker compose up --build  # opens dashboard at http://localhost:8052

# Backtest all implemented strategies
python backtest/main_strategy_backtest.py --strategy all

# Tick-to-decision latency / throughput benchmark (what you watch in Docker)
python tools/latency_benchmark.py --ticks 20000

# Generate all report/deck figures + results table (into deliverables/report/figures/)
python deliverables/presentation/chart_generator.py
```

## Deliverables (report + slide deck)

Everything for the write-up lives under `deliverables/` (regenerated from code, so
it is git-ignored):

- `deliverables/presentation/chart_generator.py` regenerates every figure from the
  real system (backtest suite, latency benchmark, quoter sweeps) into
  `deliverables/report/figures/` plus a data-driven `results_table.tex` /
  `results_macros.tex`, and mirrors them into `deliverables/presentation/figures/`.
- `deliverables/report/qf635_report.tex` is a mathematical report (Avellaneda-Stoikov
  quoting, VaR/CVaR/Sharpe/Sortino, microstructure signals, risk + safety mechanisms,
  architecture, results, profitability, latency). Build with
  `tectonic deliverables/report/qf635_report.tex` or upload `deliverables/report/`.
- `deliverables/presentation/COWORK_PROMPT.md` is the slide-by-slide prompt for
  Claude Cowork; it references the figures sitting next to it in
  `deliverables/presentation/figures/`. Zip `deliverables/presentation/` and hand it
  to Cowork to build the `.pptx`.

---

## Strategy Architecture

`strategies/strategy.py` now separates market-state construction from forecasts and execution:

1. `MarketSnapshot` normalizes top/depth imbalance, spread, mid, and microprice from
   each order book callback.
2. `BaseMicrostructureStrategy` handles shared order throttling, pending-order state,
   stop-loss exits, maker limit placement, dashboard analytics, and signal history.
3. Strategy subclasses implement only `compute_signal(...)`, so tuning and backtesting
   are isolated from OMS/risk plumbing.

Implemented strategies:

| Strategy | Market microstructure idea |
|---|---|
| `microprice_imbalance` | Trade with queue imbalance only when microprice confirms pressure |
| `liquidity_mean_reversion` | Fade short-horizon price stretch when book imbalance stops confirming it |
| `flow_momentum` | Follow short-horizon momentum when signed flow and book pressure align |
| `inventory_market_maker` | Continuously quote both sides; skew price/size against inventory; widen with volatility |

The backtest runner records each strategy's signal path and reuses it for IC/hit-rate
diagnostics, so tweaks do not require a second hand-coded signal implementation.

## Inventory-Aware Market Making

`strategies/quoting.py` implements an Avellaneda-Stoikov quoter, the pricing engine a market-making
desk uses to decide *where* and *how big* to quote on every tick. It runs in **relative
(return) space**, so a single configuration behaves identically across BTC (~$100k),
ETH (~$3.5k) and SOL (~$160):

- **Reservation price** — the mid is shifted *against* inventory. Long inventory pushes the
  reservation below mid, dropping both quotes so the ask gets hit (we sell) and the bid goes
  passive (we stop buying). This is the inventory skew.
- **Optimal half-spread** — `gamma * variance * (T-t) + (2/gamma) * ln(1 + gamma/kappa)`,
  widening with volatility (adverse-selection protection) and tightening with book liquidity
  (`kappa`). Clamped to `[min, max]` bps so it can never cross or blow up.
- **Size skew + hard cap** — smaller size on the side that would grow the position; at the
  inventory cap that side is pulled entirely.

`AvellanedaStoikovMarketMaker` (in `strategies/strategy.py`) wraps the quoter with maker-only,
post-only quoting, a requote discipline (rate-limit + price band + re-quote a side once it
fills), and an EWMA volatility estimate. The dashboard's **Quoting & Inventory** panel shows
the fair value, reservation price, live bid/ask, half-spread, skew, and inventory in real time.

## Live Risk Monitoring

`risk/risk_manager.py` is the real-time risk view a desk keeps on a second monitor. On every
update it derives, from the equity curve and a position snapshot:

- **P&L / drawdown** — session P&L, current and max drawdown.
- **Return / vol** — realized & EWMA volatility, annualized Sharpe and Sortino (return series
  sampled at a fixed cadence so the statistics have a well-defined frequency).
- **Tail risk** — historical and parametric 95% Value-at-Risk and Conditional VaR (expected
  shortfall), in both fractional and currency terms.
- **Exposure** — gross / net notional, gross / net leverage, largest single-name notional,
  signed inventory per symbol.
- **Activity** — turnover (notional traded), trade count, hit rate.

`RiskLimits` defines position, gross/net notional, gross-leverage, drawdown, daily-loss and
VaR limits. Breaches are surfaced on the dashboard (utilization gauges + a flashing banner);
a **critical** breach raises `is_halt_required()`, which the trading engine wires into its
circuit breaker to stop sending new orders. All risk state is bounded (deques), so a
long-running session cannot leak memory.

## Observability and Demo Mode

The project has a shared structured logging path. `engine/logging_config.py` writes readable console output plus
rotating JSONL logs to `state/logs/qf635.jsonl`. The dashboard tails that file
and displays recent events beside PnL, positions, orders, and strategy analytics.

For presentations, `docker-compose.yml` starts:

| Service | Purpose |
|---|---|
| `simulator` | Streams synthetic BTC/ETH/SOL books and runs the `inventory_market_maker` (default) so the risk and quoting panels are live |
| `dashboard` | Serves the monitoring UI at `http://localhost:8052` |

The simulator defaults to the market maker; pass `--strategy microprice_imbalance`
(or any registry name) and risk-limit flags (`--max-gross-leverage`, `--max-drawdown-pct`,
`--max-position`) to vary the demo.

Both services share `./state`, so dashboard state and logs are visible locally
and persist after container shutdown.

---

## Where to Continue

1. **Wire `aggregator` into the live engine** — the `aggregator` Rust module already
   computes `book_imbalance` and `microprice`, but these values are not currently available
   inside `on_orderbook`. The live engine's bridge thread (`_poll_orderbook_forever` in
   `engine/trading_engine.py`) builds an `OrderBook` from raw bid/ask levels but does not call
   `aggregator.compute()`. Two options:
   - **Option A (simpler):** compute OBI and microprice directly from the `OrderBook` object
     inside `strategy.on_orderbook` — the raw bid/ask levels are available via
     `book.get_best_bid()`, `book.get_best_ask()`, and the full `bids`/`asks` lists.
   - **Option B (reuse Rust):** instantiate `Aggregator` in `engine/trading_engine.py`, call
     `agg.compute(bids, asks, timestamp)` in the poll loop, and pass the resulting
     `MarketState` to the strategy alongside the `VenueOrderBook`.
   Option A requires no changes to `engine/trading_engine.py` and is sufficient for OBI from
   top-of-book. Option B is cleaner if the strategy needs deeper-level aggregation.

2. **Recorded L2 quotes** — `tools/fetch_market_data.py` already pulls ~3 months of real
   1-minute OHLCV+volume (`crypto_1m_92d.csv`) plus a 3-day 1-second slice (`crypto_1s_3d.csv`);
   the next step is recorded best bid/ask
   (book-ticker) data so the fill model can be calibrated rather than modelled.

3. **Calibrated queue fill model** — replace the touch/cross fill bracket with an
   intensity-calibrated (A, kappa) queue model for live sizing.

4. **Recompile the Rust crates after pulling** — run `python -m maturin develop` in
   `market_data/`, `aggregator/`, and `execution/` (see *Getting Started* above); compiled
   binaries are not committed.
