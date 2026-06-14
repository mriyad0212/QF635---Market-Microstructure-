from risk.risk_manager import RiskLimits, RiskManager


def feed_equity(rm, curve):
    for equity in curve:
        rm.on_equity_update(equity)


def test_drawdown_backwards_compatible():
    rm = RiskManager()
    feed_equity(rm, [100.0, 110.0, 90.0, 120.0, 60.0])
    assert round(rm.get_max_drawdown(), 6) == -60.0
    assert round(rm.get_max_drawdown_pct(), 6) == -0.5
    assert rm.get_peak_equity() == 120.0
    assert rm.get_latest_equity() == 60.0
    assert rm.get_equity_curve()[-1] == 60.0


def test_exposure_gross_net_and_leverage():
    rm = RiskManager()
    feed_equity(rm, [100_000.0])
    rm.on_positions_update(
        [
            {"symbol": "BTCUSDT", "position": 0.5, "mark_price": 100_000.0},
            {"symbol": "ETHUSDT", "position": -1.0, "mark_price": 3_000.0},
        ],
        equity=100_000.0,
    )
    assert rm.gross_notional == 53_000.0
    assert rm.net_notional == 47_000.0
    assert round(rm.get_gross_leverage(100_000.0), 4) == 0.53
    assert round(rm.get_net_leverage(100_000.0), 4) == 0.47
    assert rm.open_positions == 2
    assert rm.largest_position_notional == 50_000.0


def test_leverage_limit_breach_triggers_halt():
    rm = RiskManager(limits=RiskLimits(max_gross_leverage=0.4))
    feed_equity(rm, [100_000.0])
    rm.on_positions_update(
        [{"symbol": "BTCUSDT", "position": 0.5, "mark_price": 100_000.0}],
        equity=100_000.0,
    )
    breaches = rm.check_limits()
    assert any(b["name"] == "gross_leverage" for b in breaches)
    assert rm.is_halt_required() is True
    assert rm.worst_severity() == "critical"


def test_insolvency_triggers_leverage_halt():
    # Equity wiped to negative while still holding notional: the leverage cap must
    # halt even though get_gross_leverage() returns 0.0 for non-positive equity.
    rm = RiskManager(limits=RiskLimits(max_gross_leverage=2.0))
    for equity in [1_000.0, 500.0, -200.0]:
        rm.on_equity_update(equity)
    rm.on_positions_update([{"symbol": "BTCUSDT", "position": 1.0, "mark_price": 100_000.0}], -200.0)
    breaches = rm.check_limits()
    assert any(b["name"] == "gross_leverage" for b in breaches)
    assert rm.is_halt_required() is True


def test_drawdown_limit_breach():
    rm = RiskManager(limits=RiskLimits(max_drawdown_pct=0.10))
    feed_equity(rm, [100.0, 80.0])   # -20% drawdown
    assert rm.is_halt_required() is True


def test_var_limit_is_a_soft_warning_not_a_halt():
    rm = RiskManager(limits=RiskLimits(var_limit_pct=0.0001))
    feed_equity(rm, [100.0, 102.0, 98.0, 103.0, 95.0, 101.0])
    breaches = rm.check_limits()
    assert any(b["name"] == "var_95" and b["severity"] == "warning" for b in breaches)
    assert rm.is_halt_required() is False     # warnings do not halt trading


def test_turnover_tracking():
    rm = RiskManager()
    rm.on_turnover_update(traded_notional=12_345.0, n_trades=7)
    assert rm.turnover == 12_345.0
    assert rm.n_trades == 7


def test_risk_snapshot_has_expected_keys():
    rm = RiskManager(limits=RiskLimits(max_gross_leverage=2.0))
    feed_equity(rm, [100.0, 101.0, 99.0, 102.0])
    rm.on_positions_update([{"symbol": "BTCUSDT", "position": 0.001, "mark_price": 100.0}], 100.0)
    snap = rm.get_risk_snapshot()
    for key in ("equity", "sharpe", "sortino", "realized_vol", "var_95", "cvar_95",
                "gross_notional", "net_notional", "gross_leverage", "turnover",
                "n_trades", "breaches", "halt_required", "limit_utilization",
                "inventory", "hit_rate"):
        assert key in snap, f"missing risk key: {key}"


def test_is_halt_required_never_computes_var(monkeypatch):
    # The halt path must stay O(#symbols): it must NOT sort the returns buffer.
    # We prove it by making VaR explode if called.
    import analytics.metrics as m

    def _boom(*_a, **_k):
        raise AssertionError("VaR must not be computed on the halt hot path")

    rm = RiskManager(limits=RiskLimits(var_limit_pct=0.0001, max_gross_leverage=5.0))
    for equity in [100.0, 101.0, 99.0, 102.0]:
        rm.on_equity_update(equity)
    monkeypatch.setattr(m, "historical_var", _boom)
    assert rm.is_halt_required() is False          # no hard breach, and no VaR call


def test_check_limits_uses_precomputed_var(monkeypatch):
    import analytics.metrics as m
    monkeypatch.setattr(m, "historical_var",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not sort")))
    rm = RiskManager(limits=RiskLimits(var_limit_pct=0.01))
    for equity in [100.0, 101.0, 99.0, 102.0]:
        rm.on_equity_update(equity)
    # Passing var_95 lets check_limits avoid recomputing it.
    assert rm.check_limits(var_95=0.005) == []         # below limit, no warning
    breaches = rm.check_limits(var_95=0.05)            # above limit → soft warning
    assert any(b["name"] == "var_95" and b["severity"] == "warning" for b in breaches)


def test_sample_interval_gates_returns():
    times = iter([0.0, 0.4, 1.2, 1.5, 2.3])   # only ~1s gaps cross the threshold
    rm = RiskManager(sample_interval_seconds=1.0, clock=lambda: next(times))
    feed_equity(rm, [100.0, 101.0, 102.0, 103.0, 104.0])
    # 5 updates, first seeds the sampler, then ~2 cross the 1s boundary.
    assert len(rm.returns) <= 3
    # Annualization auto-derives from the 1s sampling interval.
    assert rm.periods_per_year > 1_000_000


def test_pct_drawdown_breaker_trips_on_worst_percentage_leg():
    # A 60% drawdown (100->40) followed by recovery and a small-% but larger-$ dip
    # (1000->930). The percentage circuit breaker must trip on the real 60% leg.
    rm = RiskManager(limits=RiskLimits(max_drawdown_pct=0.50))
    feed_equity(rm, [100.0, 40.0, 1000.0, 930.0])
    assert round(rm.max_drawdown_pct, 6) == -0.60
    assert round(rm.max_drawdown, 6) == -70.0
    assert rm.is_halt_required()
