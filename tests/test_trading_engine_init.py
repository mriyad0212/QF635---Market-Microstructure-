from unittest.mock import MagicMock

from risk.risk_manager import RiskLimits
from engine.trading_engine import TradingEngine


def _make_live_engine(tmp_path, **kwargs):
    return TradingEngine(
        feed=MagicMock(),
        gw=MagicMock(),
        strategy=MagicMock(),
        order_manager=MagicMock(),
        symbol="BTCUSDT",
        initial_capital=1_000.0,
        dashboard_file=tmp_path / "dash.json",
        kill_switch_file=tmp_path / "kill.json",
        exit_program_file=tmp_path / "exit.json",
        **kwargs,
    )


def test_live_engine_initializes_thread_guards(tmp_path):
    # Regression: start() -> _start_poll_thread()/_start_exit_monitor() read these
    # guard flags; if __init__ does not set them the live path raises AttributeError.
    engine = _make_live_engine(tmp_path)
    assert engine._poll_thread_started is False
    assert engine._exit_monitor_started is False
    assert engine._resting_quotes == {}


def test_live_engine_start_is_idempotent_without_crashing(tmp_path):
    engine = _make_live_engine(tmp_path)
    engine.feed.is_synced.return_value = True
    engine.feed.get_bids.return_value = []
    engine.feed.get_asks.return_value = []
    engine.start()
    # Second start must be a no-op (guard flags already True), not a crash.
    engine.start()
    assert engine._poll_thread_started is True
    assert engine._exit_monitor_started is True


def test_circuit_breaker_folds_into_risk_limits(tmp_path):
    engine = _make_live_engine(tmp_path, circuit_breaker_pct=0.10)
    assert engine.risk_manager.limits.max_drawdown_pct == 0.10


def test_explicit_risk_limits_preserved(tmp_path):
    engine = _make_live_engine(tmp_path, risk_limits=RiskLimits(max_gross_leverage=2.0))
    assert engine.risk_manager.limits.max_gross_leverage == 2.0
