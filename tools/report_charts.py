r"""
Generate every figure (and a data-driven results table) for the QF635 report.

Everything here is sourced from the *real* system - a backtest of each strategy,
the live latency benchmark, and direct sweeps of the quoting engine - so the
report shows what the code actually does, not hand-drawn illustrations. Figures
land in ``deliverables/report/figures/`` as PNGs and a LaTeX results table as
``deliverables/report/figures/results_table.tex``; ``deliverables/report/qf635_report.tex`` then
\includegraphics / \input them and compiles in Overleaf with no extra steps.

    python tools/report_charts.py
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # headless: no display needed (Docker / CI friendly)
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from analytics import metrics
from analytics.reality_check import _moving_block_indices, reality_check
from backtester.config import BacktestConfig
from backtester.runner import (
    compute_sharpe,
    load_market_data,
    run_single_backtest,
    run_strategy_suite,
)
from analytics.market_impact import impact_curve
from strategies.quoting import AvellanedaStoikovQuoter, QuoteConfig
from tools.latency_benchmark import run_benchmark

FIGURES_DIR = PROJECT_ROOT / "deliverables" / "report" / "figures"

# A clean, paper-friendly look.
plt.rcParams.update({
    "figure.figsize": (8.0, 4.5),
    "figure.dpi": 130,
    "axes.grid": True,
    "grid.alpha": 0.25,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "font.size": 11,
})

ACCENT = "#2563EB"
GOOD = "#16A34A"
BAD = "#DC2626"
MUTED = "#64748B"


def _pretty(name: str) -> str:
    """Readable strategy name for figure titles (no raw snake_case code identifiers)."""
    return str(name).replace("_", " ")


def _bps(v: float) -> str:
    """Format a basis-point value with enough precision to stay readable across
    regimes: the 1-minute risk figures are O(1) bps, but a market-neutral maker on
    1-second data has sub-bps per-step risk that would round to 0.00 at 2 dp."""
    import math
    a = abs(v)
    if a == 0.0:
        return "0.00"
    if a >= 1.0:
        return f"{v:.2f}"
    decimals = min(max(1 - int(math.floor(math.log10(a))), 2), 6)
    return f"{v:.{decimals}f}"


def _save(fig, name: str) -> None:
    FIGURES_DIR.mkdir(parents=True, exist_ok=True)
    path = FIGURES_DIR / name
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)
    print(f"  wrote {path.relative_to(PROJECT_ROOT)}")


# ── figures driven by the backtest suite ──────────────────────────────────────

def chart_equity_curves(headline, fallback_results=None) -> None:
    """Headline equity curve: the inventory market maker in its real operating
    regime - real 1-second data under a maker-rebate fee tier. The net rises for two
    reasons, exactly as the E[pi] = 2*delta*s - 2*phi - A decomposition predicts: at
    1-second frequency the adverse-selection term A is small (the maker is exposed to
    only tiny price moves between fills), so the residual spread-vs-adverse-selection
    loss is small (about -107 on this slice); the liquidity-provider rebate (-2*phi)
    then more than covers that residual and tips the net positive. We do NOT claim the
    spread alone is profitable here: absent the rebate the maker still loses on this
    slice. The honest 1-minute contrast (where A is far larger and fees are paid, not
    earned) lives in the results table and Figure maker_profitability. If the
    1-second slice is missing we fall back to plotting the 1-minute suite so the
    figure still builds."""
    fig, ax = plt.subplots()
    if headline is not None:
        curve = np.asarray(headline.engine.risk_manager.get_equity_curve(), dtype=float)
        # Anchor the plotted baseline at the true deployed capital so the plotted rise
        # equals the full-run P&L and the figure's stated return matches the results
        # table. With full retention the curve already starts at the initial capital;
        # the prepend is a defensive no-op there and still corrects the baseline if a
        # run is ever truncated.
        cap = headline.engine.position_manager.initial_capital or (curve[0] if curve.size else 0.0)
        if curve.size:
            curve = np.concatenate(([cap], curve))
            x = np.linspace(0, 100, curve.size)
            ax.plot(x, curve, color=GOOD, linewidth=1.8)
            ax.fill_between(x, cap, curve, where=(curve >= cap), color=GOOD, alpha=0.12)
            ax.axhline(cap, color=MUTED, linewidth=0.8, linestyle=":")
            ret_pct = (headline.total_pnl / cap * 100.0) if cap else 0.0
            ax.set_title("Headline equity curve: market maker, real 1-second data + rebate "
                         f"({ret_pct:+.3f}%, Sharpe {headline.sharpe:+.2f})")
        ax.set_xlabel("Session progress (%)")
    else:
        for result in (fallback_results or []):
            curve = result.engine.risk_manager.get_equity_curve()
            if curve:
                ax.plot(curve, label=result.strategy_name, linewidth=1.4)
        ax.set_title("Equity curves by strategy (BTCUSDT 1-minute backtest)")
        ax.set_xlabel("Observation")
        ax.legend(frameon=False, fontsize=9)
    ax.set_ylabel("Equity")
    _save(fig, "equity_curves.png")


def chart_drawdown(result, name: str | None = None) -> None:
    curve = np.array(result.engine.risk_manager.get_equity_curve(), dtype=float)
    fig, ax = plt.subplots()
    if curve.size:
        running_peak = np.maximum.accumulate(curve)
        drawdown_pct = np.where(running_peak > 0, (curve - running_peak) / running_peak, 0.0) * 100
        ax.fill_between(range(len(drawdown_pct)), drawdown_pct, 0.0, color=BAD, alpha=0.35)
        ax.plot(drawdown_pct, color=BAD, linewidth=1.0)
    ax.set_title(f"Drawdown - {name or _pretty(result.strategy_name)}")
    ax.set_xlabel("Observation")
    ax.set_ylabel("Drawdown (%)")
    _save(fig, "drawdown.png")


def chart_return_distribution(result, name: str | None = None) -> None:
    curve = result.engine.risk_manager.get_equity_curve()
    returns = np.array(metrics.simple_returns(curve)) * 1e4  # in bps
    fig, ax = plt.subplots()
    if returns.size:
        ax.hist(returns, bins=60, color=ACCENT, alpha=0.8)
        var = metrics.historical_var(metrics.simple_returns(curve)) * 1e4
        cvar = metrics.conditional_var(metrics.simple_returns(curve)) * 1e4
        ax.axvline(-var, color=BAD, linestyle="--", linewidth=1.5,
                   label=f"95% VaR = {_bps(var)} bps")
        ax.axvline(-cvar, color="#7C2D12", linestyle=":", linewidth=1.5,
                   label=f"95% CVaR = {_bps(cvar)} bps")
        ax.legend(frameon=False, fontsize=9)
    ax.set_title(f"Per-step return distribution - {name or _pretty(result.strategy_name)}")
    ax.set_xlabel("Return (bps)")
    ax.set_ylabel("Frequency")
    _save(fig, "return_distribution.png")


def chart_strategy_comparison(results) -> None:
    names = [_pretty(r.strategy_name) for r in results]
    pnl = [r.total_pnl for r in results]
    fills = [r.n_fills for r in results]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.0, 4.2))
    colors = [GOOD if p >= 0 else BAD for p in pnl]
    ax1.barh(names, pnl, color=colors)
    ax1.set_title("Total PnL by strategy")
    ax1.set_xlabel("PnL")
    ax2.barh(names, fills, color=MUTED)
    ax2.set_title("Fills by strategy")
    ax2.set_xlabel("# fills")
    _save(fig, "strategy_comparison.png")


def chart_ic_by_horizon(result, horizons=(1, 5, 10, 30, 60)) -> None:
    """Information coefficient (signal↔forward-return correlation) + hit rate."""
    history = result.strategy.get_signal_history()
    fig, ax = plt.subplots()
    if history:
        df = pd.DataFrame(history)
        if {"mid_price", "signal"}.issubset(df.columns) and df["signal"].abs().sum() > 0:
            ics, hits = [], []
            for h in horizons:
                fwd = df["mid_price"].shift(-h) / df["mid_price"] - 1.0
                pair = pd.DataFrame({"s": df["signal"], "r": fwd}).dropna()
                pair = pair[pair["s"] != 0]
                if len(pair) > 5 and pair["s"].std() > 0 and pair["r"].std() > 0:
                    ics.append(pair["s"].corr(pair["r"]))
                    hits.append(float((np.sign(pair["s"]) == np.sign(pair["r"])).mean()))
                else:
                    ics.append(0.0)
                    hits.append(0.0)
            x = np.arange(len(horizons))
            ax.bar(x - 0.2, ics, width=0.4, color=ACCENT, label="Information Coefficient")
            ax.bar(x + 0.2, [hr - 0.5 for hr in hits], width=0.4, color=GOOD,
                   label="Hit rate − 0.5")
            ax.set_xticks(x)
            ax.set_xticklabels([f"{h}m" for h in horizons])
            ax.axhline(0.0, color=MUTED, linewidth=0.8)
            ax.legend(frameon=False, fontsize=9)
    ax.set_title(f"Signal IC & hit rate by horizon - {_pretty(result.strategy_name)}")
    ax.set_xlabel("Forward horizon")
    ax.set_ylabel("IC  /  (hit rate − 0.5)")
    _save(fig, "ic_by_horizon.png")


# ── figures driven by the live latency benchmark ──────────────────────────────

def chart_latency(engine) -> None:
    samples = np.array(engine.latency.raw_samples("tick_to_decision"))
    stats = engine.latency.stage_stats("tick_to_decision")
    fig, ax = plt.subplots()
    if samples.size:
        clip = np.percentile(samples, 99.5)  # trim the long tail for readability
        ax.hist(samples[samples <= clip], bins=60, color=ACCENT, alpha=0.8)
        ax.axvline(stats["p50_us"], color=GOOD, linestyle="--", linewidth=1.5,
                   label=f"p50 = {stats['p50_us']:.1f} µs")
        ax.axvline(stats["p99_us"], color=BAD, linestyle="--", linewidth=1.5,
                   label=f"p99 = {stats['p99_us']:.1f} µs")
        ax.legend(frameon=False, fontsize=9)
    ax.set_title("Tick→decision latency (pure Python, 3 symbols)")
    ax.set_xlabel("Latency (µs)")
    ax.set_ylabel("Frequency")
    _save(fig, "latency_hist.png")


def chart_markout(result) -> None:
    """Mean markout by horizon - negative bars mean adverse selection."""
    snap = result.engine.markout.snapshot()
    by_h = snap.get("by_horizon", {})
    labels = snap.get("horizons", sorted(by_h))
    means = [by_h.get(h, {}).get("mean_bps", 0.0) for h in labels]
    counts = [by_h.get(h, {}).get("count", 0) for h in labels]
    fig, ax = plt.subplots()
    if any(counts):
        colors = [GOOD if m >= 0 else BAD for m in means]
        bars = ax.bar(labels, means, color=colors)
        ax.margins(y=0.18)  # headroom so labels/title never collide
        for bar, n in zip(bars, counts):
            h = bar.get_height()
            # Place the sample-size label at the bar tip (offset toward zero), not at the
            # baseline, so it never overlaps the title when all bars are negative.
            ax.annotate(f"n={n}", (bar.get_x() + bar.get_width() / 2, h),
                        xytext=(0, 3 if h < 0 else -3), textcoords="offset points",
                        ha="center", va="bottom" if h < 0 else "top",
                        fontsize=8, color=MUTED)
        ax.axhline(0.0, color=MUTED, linewidth=0.8)
    ax.set_title(f"Markout by horizon - {_pretty(result.strategy_name)}")
    ax.set_xlabel("Horizon after fill")
    ax.set_ylabel("Mean markout (bps)")
    _save(fig, "markout.png")


# ── figures driven by direct quoter sweeps ────────────────────────────────────

def chart_inventory_skew() -> None:
    """How the reservation price skews as inventory moves from -cap to +cap."""
    quoter = AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.01, max_inventory=0.05))
    var = (0.00018) ** 2
    fair = 100_000.0
    inv = np.linspace(-0.05, 0.05, 101)
    skew_bps, bid_off, ask_off = [], [], []
    for q in inv:
        quote = quoter.make_quotes(fair, var, q)
        skew_bps.append(quote.skew_bps)
        bid_off.append((quote.bid_price - fair) / fair * 1e4)
        ask_off.append((quote.ask_price - fair) / fair * 1e4)
    fig, ax = plt.subplots()
    ax.plot(inv, skew_bps, color=ACCENT, linewidth=1.8, label="Reservation skew")
    ax.plot(inv, bid_off, color=GOOD, linewidth=1.2, linestyle="--", label="Bid offset")
    ax.plot(inv, ask_off, color=BAD, linewidth=1.2, linestyle="--", label="Ask offset")
    ax.axhline(0.0, color=MUTED, linewidth=0.8)
    ax.set_title("Inventory skew - quotes shift to mean-revert the book")
    ax.set_xlabel("Inventory (base units)")
    ax.set_ylabel("Offset from mid (bps)")
    ax.legend(frameon=False, fontsize=9)
    _save(fig, "inventory_skew.png")


def chart_latency_optimization() -> dict:
    """Why our design is better (speed): the O(n log n) halt-check cliff we removed.
    'Before' = the VaR sort the old halt path ran each call; 'after' = the current
    O(symbols) hard-breach check. Measured live on a 20k-return buffer. Returns the
    measured before/after/speedup so the report table and caption can quote the SAME
    numbers the chart plots (the measurement is wall-clock and varies run to run)."""
    import math
    import time as _time
    from risk.risk_manager import RiskLimits, RiskManager

    rm = RiskManager(limits=RiskLimits(var_limit_pct=0.05, max_gross_leverage=5.0),
                     returns_history=20_000)
    equity = 100.0
    for i in range(20_000):
        equity *= (1.0 + 0.0005 * math.sin(i / 7.0))
        rm.on_equity_update(equity)
    rm.on_positions_update([{"symbol": "BTCUSDT", "position": 0.01, "mark_price": 100.0}], equity)

    reps = 200
    t0 = _time.perf_counter_ns()
    for _ in range(reps):
        rm.is_halt_required()
    after_us = (_time.perf_counter_ns() - t0) / reps / 1000.0
    t0 = _time.perf_counter_ns()
    for _ in range(reps):
        metrics.historical_var(rm.returns, 0.95)   # the sort the old path did per call
    before_us = (_time.perf_counter_ns() - t0) / reps / 1000.0

    fig, ax = plt.subplots(figsize=(6.6, 4.2))
    bars = ax.bar(["Before\n(O(n log n) VaR sort)", "After\n(O(symbols))"],
                  [before_us, max(after_us, 1e-3)], color=[BAD, GOOD])
    ax.set_yscale("log")
    ax.set_ylabel("Halt-check latency per call (µs, log scale)")
    ax.set_title(f"Removing the halt-check cliff (~{before_us / max(after_us,1e-9):,.0f}×)")
    for bar, val in zip(bars, [before_us, after_us]):
        ax.annotate(f"{val:,.2f} µs", (bar.get_x() + bar.get_width() / 2, bar.get_height()),
                    ha="center", va="bottom", fontsize=9)
    _save(fig, "latency_optimization.png")
    return {"before_us": before_us, "after_us": after_us,
            "speedup": before_us / max(after_us, 1e-9)}


def chart_scale_invariance() -> None:
    """Why our design is better (robustness): one config quotes BTC/ETH/SOL at the
    SAME bps (return-space), whereas a naive price-space gamma diverges by ~price ratio."""
    quoter = AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.01, max_inventory=0.05))
    var = (0.00018) ** 2
    assets = [("BTC", 100_000.0), ("ETH", 3_500.0), ("SOL", 160.0)]
    ours = [quoter.make_quotes(p, var, 0.0).half_spread_bps for _, p in assets]
    # Naive price-space half-spread (bps) under ONE gamma calibrated so BTC matches ours:
    # bps_i = 0.5 * gamma_abs * var * p_i * 1e4  → scales with price.
    gamma_abs = ours[0] / (0.5 * var * assets[0][1] * 1e4)
    naive = [0.5 * gamma_abs * var * p * 1e4 for _, p in assets]

    x = np.arange(len(assets))
    fig, ax = plt.subplots()
    ax.bar(x - 0.2, ours, width=0.4, color=GOOD, label="Return-space (ours) - one config")
    ax.bar(x + 0.2, naive, width=0.4, color=BAD, label="Price-space gamma (naive)")
    ax.set_yscale("log")
    ax.set_xticks(x)
    ax.set_xticklabels([a for a, _ in assets])
    ax.set_ylabel("Half-spread (bps, log scale)")
    ax.set_title("Scale-invariant quoting: one config works across assets")
    ax.legend(frameon=False, fontsize=9)
    _save(fig, "scale_invariance.png")


def chart_market_impact() -> None:
    """Cost of walking a decaying-depth book - the convex market-impact curve that
    sizes the inventory cap and prices a liquidation."""
    mid = 100_000.0
    half = mid * 1e-4              # 1 bps half-spread
    base_depth = 100.0
    asks = [(mid + half + i * half, base_depth / (1.0 + i)) for i in range(10)]
    sizes = np.linspace(1.0, 240.0, 80)
    curve = impact_curve(asks, mid, sizes)
    xs = [s for s, _ in curve]
    ys = [b for _, b in curve]
    fig, ax = plt.subplots()
    ax.plot(xs, ys, color=ACCENT, linewidth=1.8)
    ax.fill_between(xs, ys, 0.0, color=ACCENT, alpha=0.12)
    ax.set_title("Market impact - cost of clearing inventory by walking the book")
    ax.set_xlabel("Order size (contracts)")
    ax.set_ylabel("Impact vs mid (bps)")
    _save(fig, "market_impact.png")


def chart_spread_vs_vol() -> None:
    """Half-spread widening with volatility (adverse-selection protection)."""
    quoter = AvellanedaStoikovQuoter(QuoteConfig(quote_size=0.01, max_inventory=0.05))
    vol_bps = np.linspace(0.2, 12.0, 120)
    half = [quoter.make_quotes(100_000.0, (v / 1e4) ** 2, 0.0).half_spread_bps for v in vol_bps]
    fig, ax = plt.subplots()
    ax.plot(vol_bps, half, color=ACCENT, linewidth=1.8)
    ax.set_title("Optimal half-spread vs volatility (Avellaneda–Stoikov)")
    ax.set_xlabel("Per-period return volatility (bps)")
    ax.set_ylabel("Half-spread (bps)")
    _save(fig, "spread_vs_vol.png")


# ── strategy-optimisation & robustness figures ────────────────────────────────

def _run_mm_backtest(market_data, cfg, **overrides) -> dict:
    """Run one inventory-market-maker backtest with parameter overrides and
    return its risk-adjusted summary. Used by the parameter sweep below."""
    from backtest.simulated_gateway import SimulatedGateway
    from backtest.simulator_order_manager import SimulatorOrderManager
    from backtest.trading_engine_backtest import TradingEngine as BacktestEngine
    from backtester.runner import build_strategy_kwargs
    from strategies.strategy import create_strategy

    gateway = SimulatedGateway(
        market_data=market_data, symbols=[cfg.symbol], spread_bps=cfg.spread_bps,
        depth_levels=cfg.depth_levels, synthetic_imbalance=cfg.synthetic_imbalance,
        imbalance_alpha=cfg.imbalance_alpha, imbalance_scale_bps=cfg.imbalance_scale_bps,
        fill_model=cfg.fill_model,
    )
    order_manager = SimulatorOrderManager(gateway=gateway, max_order_notional=cfg.max_notional)
    # Build the strategy exactly as the headline suite does, then apply any sweep
    # overrides (e.g. gamma) so this stays consistent with run_single_backtest.
    kwargs = build_strategy_kwargs("inventory_market_maker", cfg)
    kwargs.update(overrides)
    strategy = create_strategy("inventory_market_maker", **kwargs)
    engine = BacktestEngine(
        gateway=gateway, strategy=strategy, order_manager=order_manager,
        initial_capital=cfg.initial_capital, circuit_breaker_pct=cfg.circuit_breaker_pct,
        maker_fee_bps=cfg.maker_fee_bps, taker_fee_bps=cfg.taker_fee_bps,
        enable_publish=False,
        # Full equity retention so the swept Sharpe is computed over the whole replay and
        # matches the headline/contrast Sharpe (otherwise the bounded deque truncates and
        # the default-gamma point disagrees with the cited 1-minute maker Sharpe).
        equity_history=cfg.equity_history,
    )
    engine.register_callbacks()
    gateway.run_backtest()
    curve = engine.risk_manager.get_equity_curve()
    return {"sharpe": compute_sharpe(curve),
            "pnl": engine.position_manager.get_total_pnl(),
            "fills": sum(1 for o in engine.get_order_history()
                         if o.get("execution_type") == "TRADE"),
            "curve": curve}


def chart_param_sensitivity(market_data, cfg) -> None:
    """Why our design is robust (rubric §11): sweep the A-S risk-aversion γ and
    show its effect on risk-adjusted return. The optimisation objective is the
    Sharpe ratio (risk-adjusted), not raw PnL - a wider γ widens the spread,
    trades less, and changes the inventory/adverse-selection trade-off."""
    gammas = [4_000.0, 8_000.0, 12_000.0, 20_000.0, 40_000.0, 80_000.0]
    sharpe, pnl = [], []
    for g in gammas:
        out = _run_mm_backtest(market_data, cfg, gamma=g)
        sharpe.append(out["sharpe"])
        pnl.append(out["pnl"])
    fig, ax1 = plt.subplots()
    ax1.plot(gammas, sharpe, color=ACCENT, marker="o", linewidth=1.8, label="Sharpe")
    ax1.set_xscale("log")
    ax1.set_xlabel("Risk aversion γ (log scale)")
    ax1.set_ylabel("Sharpe", color=ACCENT)
    ax1.tick_params(axis="y", labelcolor=ACCENT)
    ax1.axvline(12_000.0, color=MUTED, linestyle=":", linewidth=1.0)
    ax2 = ax1.twinx()
    ax2.plot(gammas, pnl, color=MUTED, marker="s", linewidth=1.2, linestyle="--", label="Net PnL")
    ax2.set_ylabel("Net PnL", color=MUTED)
    ax2.tick_params(axis="y", labelcolor=MUTED)
    ax2.grid(False)
    ax1.set_title("Parameter sensitivity - γ vs risk-adjusted return (maker, 1-minute bars)")
    _save(fig, "param_sensitivity.png")


def chart_mc_bootstrap(result, n_boot: int = 500, block: int = 20, seed: int = 7,
                       max_obs: int = 2_000, name: str | None = None) -> None:
    """Monte-Carlo robustness (rubric §12): moving-block bootstrap of the per-step
    returns, reconstructing many equity paths to show a confidence band around the
    realised curve - the spread of outcomes a single backtest cannot reveal. Long
    equity curves (full-retention replays run to hundreds of thousands of points) are
    uniformly downsampled to max_obs first: an (n_boot x n) path matrix and its
    percentiles are O(n_boot*n), so this keeps the figure fast and memory-bounded
    without changing the shape of the band."""
    curve = np.asarray(result.engine.risk_manager.get_equity_curve(), dtype=float)
    if curve.size > max_obs:
        idx = np.linspace(0, curve.size - 1, max_obs).round().astype(int)
        curve = curve[idx]
    rets = np.asarray(metrics.simple_returns(curve.tolist()), dtype=float)
    fig, ax = plt.subplots()
    if rets.size > 5:
        rng = np.random.default_rng(seed)
        n = rets.size
        start = curve[0] if curve.size and curve[0] > 0 else 100.0
        paths = np.empty((n_boot, n + 1))
        for b in range(n_boot):
            idx = _moving_block_indices(n, min(block, n), rng)
            paths[b] = start * np.cumprod(np.concatenate(([1.0], 1.0 + rets[idx])))
        lo = np.percentile(paths, 5, axis=0)
        mid = np.percentile(paths, 50, axis=0)
        hi = np.percentile(paths, 95, axis=0)
        x = np.arange(n + 1)
        ax.fill_between(x, lo, hi, color=ACCENT, alpha=0.18, label="5–95% bootstrap band")
        ax.plot(mid, color=ACCENT, linewidth=1.6, label="Median path")
        ax.plot(curve, color=BAD, linewidth=1.0, linestyle="--", label="Realised")
        ax.legend(frameon=False, fontsize=9)
    ax.set_title(f"Monte-Carlo bootstrap of equity - {name or _pretty(result.strategy_name)}")
    ax.set_xlabel("Observation")
    ax.set_ylabel("Equity")
    _save(fig, "mc_bootstrap.png")


def _synthetic_series(kind: str, n: int, seed: int) -> pd.DataFrame:
    """A controlled price path for the profitability demonstration."""
    rng = np.random.default_rng(seed)
    mu = 100_000.0
    out = []
    if kind == "mean_reverting":
        p = mu
        for _ in range(n):
            p += 0.25 * (mu - p) + rng.normal(0.0, 8.0)   # Ornstein-Uhlenbeck noise
            out.append(p)
    else:  # momentum random walk (positively autocorrelated increments)
        p, mom = mu, 0.0
        for _ in range(n):
            mom = 0.6 * mom + rng.normal(0.0, 6.0)
            p += mom
            out.append(p)
    return pd.DataFrame({"timestamp": pd.RangeIndex(n), "BTCUSDT": out})


def _load_wide(path, symbol="BTCUSDT"):
    df = pd.read_csv(path)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df[["timestamp", symbol]].dropna().reset_index(drop=True)


# The maker's real operating regime: a recent three-day slice of real 1-second
# data under a designated-liquidity-provider rebate tier. This is the headline
# because at 1-second frequency the bid-ask bounce dominates informed momentum
# and the rebate tips the per-fill expected value positive.
HEADLINE_HF_FILE = PROJECT_ROOT / "backtest" / "data" / "crypto_1s_3d.csv"


def _full_retention(n_rows: int) -> int:
    """Equity-history cap that never truncates a report replay. The engine samples
    equity per tick AND per fill (and per flatten), so the sample count exceeds the
    row count; a generous multiple of the row count clears any real run. A deque's
    maxlen only sets a ceiling, memory is proportional to the samples actually
    stored, so a large bound is effectively free."""
    return n_rows * 8 + 1_000


def run_headline_maker(symbol="BTCUSDT"):
    """Run the inventory market maker in its real operating regime (real 1-second
    data + maker rebate) and return the full BacktestResult, or None if the
    1-second slice has not been downloaded. This is the source of the headline
    equity curve, drawdown, return distribution and Monte-Carlo bootstrap. We
    retain the full equity history (not the bounded live deque) so the curve starts
    at the initial capital and the Sharpe/drawdown/VaR are computed over the whole
    replay, agreeing with the full-run P&L."""
    if not HEADLINE_HF_FILE.exists():
        return None
    hf = _load_wide(HEADLINE_HF_FILE, symbol)
    cfg = BacktestConfig(maker_fee_bps=-1.0, taker_fee_bps=1.0, fill_model="touch",
                         equity_history=_full_retention(len(hf)))
    return run_single_backtest("inventory_market_maker", hf, cfg)


def chart_maker_profitability(market_data, headline=None, contrast=None) -> dict:
    """Can the maker make money? Yes, but its profitability is frequency- AND
    fee-dependent (E[pi] = 2*delta*s - 2*phi - A). On REAL data we show both levers
    honestly: at 1-SECOND frequency the adverse-selection term A is small, so the
    residual spread-vs-adverse-selection result is only mildly negative, and the
    liquidity-provider rebate (-2*phi) covers it, so the NET is positive; at 1-MINUTE
    frequency A is large and fees are paid, so the maker is deeply negative. We do NOT
    claim spread capture alone is positive at 1-second (it is not on this slice); the
    rebate is what flips the small residual. Returns Sharpes for the report macros.
    Reuses the single canonical runs that drive the table (the headline maker for the
    green line and the 1-minute maker for the red contrast) so the Sharpes match
    exactly, and falls back to fresh runs / a controlled path if those are
    unavailable."""
    hf_file = HEADLINE_HF_FILE
    if contrast is not None:
        # Reuse the suite's 1-minute maker so this Sharpe equals the table row.
        real = {"sharpe": contrast.sharpe, "pnl": contrast.total_pnl,
                "curve": contrast.engine.risk_manager.get_equity_curve(),
                "cap": contrast.engine.position_manager.initial_capital}
    else:
        real = _run_mm_backtest(market_data, BacktestConfig(maker_fee_bps=2.0, taker_fee_bps=5.0,
                                                            fill_model="touch"))
    if headline is not None:
        # One source of truth: the same run that drives the headline equity curve.
        prof = {"sharpe": headline.sharpe, "pnl": headline.total_pnl,
                "curve": headline.engine.risk_manager.get_equity_curve(),
                "cap": headline.engine.position_manager.initial_capital}
        prof_label = f"Real 1-second data + maker rebate (Sharpe {prof['sharpe']:+.2f})"
        source = "real-1s"
    elif hf_file.exists():
        hf = _load_wide(hf_file)
        prof = _run_mm_backtest(hf, BacktestConfig(maker_fee_bps=-1.0, taker_fee_bps=1.0,
                                                   fill_model="touch"))
        prof_label = f"Real 1-second data + maker rebate (Sharpe {prof['sharpe']:+.2f})"
        source = "real-1s"
    else:
        mr = _synthetic_series("mean_reverting", 20_000, seed=7)
        prof = _run_mm_backtest(mr, BacktestConfig(maker_fee_bps=-1.0, taker_fee_bps=1.0,
                                                   fill_model="touch"))
        prof_label = f"Mean-reverting regime + rebate (Sharpe {prof['sharpe']:+.2f})"
        source = "synthetic"

    def _norm(curve, base=None):
        # Cumulative return on DEPLOYED CAPITAL (base) when known, so the line's
        # endpoint equals total_pnl/initial_capital and matches the results table;
        # otherwise fall back to the curve's own first point.
        c = np.asarray(curve, dtype=float)
        if not c.size:
            return c
        b = base if (base and base > 0) else (c[0] if c[0] else None)
        return (c / b - 1.0) * 100.0 if b else c

    fig, ax = plt.subplots()
    yp, yr = _norm(prof["curve"], prof.get("cap")), _norm(real["curve"], real.get("cap"))
    ax.plot(np.linspace(0, 100, len(yp)), yp, color=GOOD, linewidth=1.8, label=prof_label)
    ax.plot(np.linspace(0, 100, len(yr)), yr, color=BAD, linewidth=1.4,
            label=f"Real 1-minute data, net 2/5 bps (Sharpe {real['sharpe']:+.2f})")
    ax.axhline(0.0, color=MUTED, linewidth=0.8)
    ax.set_title("Maker P&L is frequency- and fee-dependent: net positive only under the rebate tier")
    ax.set_xlabel("Session progress (%)")
    ax.set_ylabel("Cumulative return (%)")
    ax.legend(frameon=False, fontsize=9, loc="best")
    _save(fig, "maker_profitability.png")
    return {"profitable_sharpe": prof["sharpe"], "profitable_pnl": prof["pnl"],
            "real_sharpe": real["sharpe"], "profit_source": source}


# ── results table for the LaTeX ───────────────────────────────────────────────

def benchmark_rows(market_data, cfg) -> list:
    """Pre-formatted §10 benchmark rows: buy-and-hold the underlying and a
    'do-not-trade' flat book (the same zero benchmark White's Reality Check uses).
    A market maker is market-neutral, so these frame its return honestly."""
    prices = [float(p) for p in market_data[cfg.symbol].tolist() if np.isfinite(p)]
    rows = []
    if len(prices) >= 2:
        rets = metrics.simple_returns(prices)
        total_ret_pct = (prices[-1] / prices[0] - 1.0) * 100.0
        pnl = cfg.initial_capital * (prices[-1] / prices[0] - 1.0)
        rows.append((
            r"Buy \& hold " + cfg.symbol.replace("_", r"\_"),
            f"{pnl:,.2f}",
            f"{total_ret_pct:+.3f}",
            f"{metrics.hit_rate(rets) * 100.0:.1f}",
            "n/a",
            "n/a",
            f"{compute_sharpe(prices):.2f}",
            f"{metrics.max_drawdown(prices)['max_drawdown_pct'] * 100:.3f}",
            f"{metrics.historical_var(rets) * 1e4:.2f}",
        ))
    # 'Do-not-trade' benchmark: stay flat, earn nothing, risk nothing.
    rows.append((
        r"Flat (do-not-trade)", "0.00", "+0.000", "0.0",
        "n/a", "0.000", "0.00", "0.000", "0.00",
    ))
    return rows


def _result_row(r, bold=False):
    """One results-table row from a BacktestResult. Bold marks the headline."""
    curve = r.engine.risk_manager.get_equity_curve()
    rets = metrics.simple_returns(curve)
    init_cap = r.engine.position_manager.initial_capital or 0.0
    total_ret_pct = (r.total_pnl / init_cap * 100.0) if init_cap else 0.0
    var_bps = metrics.historical_var(rets) * 1e4
    cells = (
        _pretty(r.strategy_name),
        f"{r.total_pnl:,.2f}",
        f"{total_ret_pct:+.3f}",
        f"{metrics.hit_rate(rets) * 100.0:.1f}",
        f"{r.n_fills:d}",
        f"{r.total_fees:,.3f}",
        f"{r.sharpe:.2f}",
        f"{r.max_drawdown_pct * 100:.3f}",
        _bps(var_bps),
    )
    if bold:
        cells = tuple(r"\textbf{%s}" % c for c in cells)
    return cells


def write_results_table(results, engine, maker_bps: float, taker_bps: float,
                        reality: dict, benchmark: list | None = None,
                        profitability: dict | None = None, headline=None,
                        latency_opt: dict | None = None) -> None:
    rows = [_result_row(r) for r in results]
    stats = engine.latency.stage_stats("tick_to_decision")
    throughput = engine.latency.throughput_per_s()

    table = [
        r"% Auto-generated by tools/report_charts.py - do not edit by hand.",
        r"\begin{tabular}{lrrrrrrrr}",
        r"\toprule",
        r"Strategy & PnL & Ret\% & Win\% & Fills & Fees & Sharpe & MaxDD (\%) & VaR$_{95}$ (bps) \\",
        r"\midrule",
    ]
    if headline is not None:
        # Headline: the maker in its real operating regime (1-second + rebate).
        hrow = list(_result_row(headline, bold=True))
        hrow[0] = r"\textbf{Maker (1s, rebate)}"
        table.append(" & ".join(hrow) + r" \\")
        table.append(r"\midrule")
    table += [" & ".join(row) + r" \\" for row in rows]
    if benchmark:
        table.append(r"\midrule")
        table += [" & ".join(row) + r" \\" for row in benchmark]
    table += [r"\bottomrule", r"\end{tabular}"]

    # Macros kept in a separate file so the report can \input them in the preamble.
    macros = [
        r"% Auto-generated by tools/report_charts.py - do not edit by hand.",
        r"\newcommand{\LatencyPFifty}{%.1f}" % stats["p50_us"],
        r"\newcommand{\LatencyPNinetyNine}{%.1f}" % stats["p99_us"],
        r"\newcommand{\LatencyThroughput}{%.0f}" % throughput,
        r"\newcommand{\FeeMaker}{%.1f}" % maker_bps,
        r"\newcommand{\FeeTaker}{%.1f}" % taker_bps,
        r"\newcommand{\RealityCheckBest}{%s}" % _pretty(str(reality.get("best_strategy", "n/a"))),
        r"\newcommand{\RealityCheckP}{%.3f}" % reality.get("p_value", 1.0),
        r"\newcommand{\RealityCheckN}{%d}" % reality.get("n_strategies", 0),
        r"\newcommand{\RealityCheckVerdict}{%s}" % (
            "is statistically significant" if reality.get("significant")
            else "is not statistically significant"),
    ]
    if latency_opt:
        # Halt-check optimisation numbers, so Table 4 and the caption quote exactly the
        # values the latency_optimization.png chart plots (wall-clock, varies per run).
        b = latency_opt.get("before_us", 0.0)
        a = latency_opt.get("after_us", 0.0)
        macros += [
            r"\newcommand{\HaltBeforeUs}{%s}" % f"{b:,.0f}",
            r"\newcommand{\HaltBeforeMs}{%.1f}" % (b / 1000.0),
            r"\newcommand{\HaltAfterUs}{%.2f}" % a,
            r"\newcommand{\HaltSpeedup}{%s}" % f"{latency_opt.get('speedup', 0.0):,.0f}",
        ]
    if profitability:
        macros += [
            r"\newcommand{\MakerProfitSharpe}{%+.2f}" % profitability.get("profitable_sharpe", 0.0),
            r"\newcommand{\MakerProfitPnl}{%+.1f}" % profitability.get("profitable_pnl", 0.0),
            r"\newcommand{\MakerRealSharpe}{%+.2f}" % profitability.get("real_sharpe", 0.0),
        ]
    if headline is not None:
        hc = headline.engine.risk_manager.get_equity_curve()
        hrets = metrics.simple_returns(hc)
        hcap = headline.engine.position_manager.initial_capital or 0.0
        hret_pct = (headline.total_pnl / hcap * 100.0) if hcap else 0.0
        macros += [
            r"\newcommand{\HeadlinePnl}{%+.2f}" % headline.total_pnl,
            r"\newcommand{\HeadlineRetPct}{%+.3f}" % hret_pct,
            r"\newcommand{\HeadlineSharpe}{%+.2f}" % headline.sharpe,
            r"\newcommand{\HeadlineFills}{%d}" % headline.n_fills,
            # Magnitude for prose ("drawdown of just X%"); the table keeps the sign.
            r"\newcommand{\HeadlineMaxDD}{%.3f}" % abs(headline.max_drawdown_pct * 100.0),
            r"\newcommand{\HeadlineVaR}{%s}" % _bps(metrics.historical_var(hrets) * 1e4),
            r"\newcommand{\HeadlineWin}{%.1f}" % (metrics.hit_rate(hrets) * 100.0),
            # Honest decomposition: net = trading P&L (ex fees) + rebate. trading P&L
            # = total_pnl + total_fees (signed: rebate is a negative fee). The rebate
            # is the driver; spread-capture-net-of-adverse-selection is still negative.
            r"\newcommand{\HeadlineTradingPnl}{%+.2f}" % (headline.total_pnl + headline.total_fees),
            r"\newcommand{\HeadlineRebate}{%+.2f}" % (-headline.total_fees),
        ]
        mk = next((r for r in results if r.strategy_name == "inventory_market_maker"), None)
        if mk is not None:
            macros.append(
                r"\newcommand{\MakerRealTradingPnl}{%+.2f}" % (mk.total_pnl + mk.total_fees))
    FIGURES_DIR.mkdir(parents=True, exist_ok=True)
    (FIGURES_DIR / "results_table.tex").write_text("\n".join(table) + "\n")
    (FIGURES_DIR / "results_macros.tex").write_text("\n".join(macros) + "\n")
    print(f"  wrote {(FIGURES_DIR / 'results_table.tex').relative_to(PROJECT_ROOT)}")
    print(f"  wrote {(FIGURES_DIR / 'results_macros.tex').relative_to(PROJECT_ROOT)}")


def main() -> None:
    print("Generating report figures...")
    print("  running strategy backtest suite (net of maker/taker fees)...")
    # Realistic Binance USD-M fees so the reported PnL is net of trading costs;
    # the realistic "touch" fill model (mid reaches the quote) over real 1-minute
    # data is the honest headline.
    maker_bps, taker_bps = 2.0, 5.0
    base_cfg = BacktestConfig(maker_fee_bps=maker_bps, taker_fee_bps=taker_bps, fill_model="touch")
    # Retain the full equity history (not the bounded live deque) so every reported
    # metric, Sharpe, drawdown and VaR, is computed over the whole replay and agrees
    # with the full-run P&L instead of only the tail window.
    market_data = load_market_data(base_cfg)
    cfg = replace(base_cfg, equity_history=_full_retention(len(market_data)))
    results = run_strategy_suite(config=cfg)
    # Representative directional strategy for return/IC/drawdown detail.
    directional = next((r for r in results if r.strategy_name == "microprice_imbalance"), results[0])
    # The market maker has the most fills → best markout sample.
    maker = next((r for r in results if r.strategy_name == "inventory_market_maker"), results[0])

    print("  running headline maker (real 1-second data + maker rebate)...")
    headline = run_headline_maker()
    if headline is not None:
        print(f"    headline PnL={headline.total_pnl:+.2f} fills={headline.n_fills} "
              f"Sharpe={headline.sharpe:+.2f}")
    else:
        print("    1-second slice not found; equity/risk figures fall back to the 1-minute suite")

    print("  running latency benchmark...")
    bench_engine = run_benchmark(["BTCUSDT", "ETHUSDT", "SOLUSDT"], ticks=15_000,
                                 strategy_kind="inventory_market_maker")

    # Headline (1-second + rebate) drives the hero equity curve and the risk
    # figures; the 1-minute suite stays the honest contrast in the table,
    # strategy comparison and maker-profitability chart.
    risk_result = headline if headline is not None else directional
    risk_name = "market maker (real 1s + rebate)" if headline is not None else None
    chart_equity_curves(headline, fallback_results=results)
    chart_drawdown(risk_result, name=risk_name)
    chart_return_distribution(risk_result, name=risk_name)
    chart_strategy_comparison(results)
    chart_ic_by_horizon(directional)
    chart_markout(maker)
    chart_market_impact()
    chart_latency(bench_engine)
    latency_opt = chart_latency_optimization()
    chart_scale_invariance()
    chart_inventory_skew()
    chart_spread_vs_vol()
    print("  running parameter-sensitivity sweep (γ)...")
    chart_param_sensitivity(market_data, cfg)
    print("  running Monte-Carlo bootstrap of the equity curve...")
    chart_mc_bootstrap(risk_result, name=risk_name)
    print("  running maker-profitability demonstration (regime/fee dependence)...")
    profitability = chart_maker_profitability(market_data, headline=headline, contrast=maker)
    print(f"    profitable-regime Sharpe={profitability['profitable_sharpe']:+.2f}")
    equity_by_strategy = {r.strategy_name: r.engine.risk_manager.get_equity_curve() for r in results}
    reality = reality_check(equity_by_strategy)
    print(f"  reality check: best={reality['best_strategy']} p={reality['p_value']:.3f}")
    benchmark = benchmark_rows(market_data, cfg)
    write_results_table(results, bench_engine, maker_bps, taker_bps, reality,
                        benchmark=benchmark, profitability=profitability, headline=headline,
                        latency_opt=latency_opt)
    print("Done. Figures in deliverables/report/figures/.")


if __name__ == "__main__":
    main()
