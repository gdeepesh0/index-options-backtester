"""Unit tests for the positive-control ProbeMomentum hook (backtest/runner/probe.py).

Fast, no data needed. The full-runner control lives in tests/e2e/test_positive_control.py.
"""
import json
import random

import pytest

from backtest.runner import core
from strategy.models import MomentumTracker


def _mk(monkeypatch, tmp_path, mode, signal=None, seed="0"):
    monkeypatch.setenv("EDGE_PROBE_MODE", mode)
    if signal is not None:
        p = tmp_path / "sig.json"
        p.write_text(json.dumps(signal))
        monkeypatch.setenv("EDGE_PROBE_SIGNAL", str(p))
    monkeypatch.setenv("EDGE_PROBE_SEED", seed)
    from backtest.runner.probe import ProbeMomentum
    return ProbeMomentum(MomentumTracker(period=20, slope_min=5e-05, candles_min=3))


def _set_day(day):
    from datetime import datetime
    core._virtual_dt = None
    core._virtual_time = 0.0
    core.set_virtual_time(datetime.fromisoformat(day + "T09:20:00"))


def test_lookahead_reads_signal_by_virtual_day(monkeypatch, tmp_path):
    pm = _mk(monkeypatch, tmp_path, "lookahead",
             {"2025-01-02": "bullish", "2025-01-03": "bearish"})
    _set_day("2025-01-02")
    assert pm.direction() == "bullish"
    _set_day("2025-01-03")
    assert pm.direction() == "bearish"
    _set_day("2025-01-06")  # day filtered out of the signal -> no trade
    assert pm.direction() is None


def test_random_is_per_day_deterministic_and_rng_hygienic(monkeypatch, tmp_path):
    pm = _mk(monkeypatch, tmp_path, "random", seed="7")
    _set_day("2025-01-02")
    state = random.getstate()
    d1 = pm.direction()
    assert d1 in ("bullish", "bearish")
    assert pm.direction() == d1  # stable within the day
    assert random.getstate() == state  # global RNG stream untouched
    pm2 = _mk(monkeypatch, tmp_path, "random", seed="7")
    assert pm2.direction() == d1  # reproducible across instances
    pm3 = _mk(monkeypatch, tmp_path, "random", seed="8")
    days = [f"2025-01-{d:02d}" for d in (2, 3, 6, 7, 8, 9, 10, 13, 14, 15)]
    got = []
    for day in days:
        _set_day(day)
        got.append(pm3.direction())
    assert set(got) == {"bullish", "bearish"}  # not a constant signal


def test_null_never_directs(monkeypatch, tmp_path):
    pm = _mk(monkeypatch, tmp_path, "null")
    _set_day("2025-01-02")
    assert pm.direction() is None


def test_delegates_state_to_real_tracker(monkeypatch, tmp_path):
    pm = _mk(monkeypatch, tmp_path, "null")
    for px in (100.0, 101.0, 102.0, 103.0):
        pm.add_candle(px)
    inner = MomentumTracker(period=20, slope_min=5e-05, candles_min=3)
    for px in (100.0, 101.0, 102.0, 103.0):
        inner.add_candle(px)
    assert pm.slope() == inner.slope()


def test_invalid_mode_and_missing_signal_raise(monkeypatch, tmp_path):
    with pytest.raises(ValueError):
        _mk(monkeypatch, tmp_path, "cheat")
    monkeypatch.setenv("EDGE_PROBE_MODE", "lookahead")
    monkeypatch.setenv("EDGE_PROBE_SIGNAL", str(tmp_path / "nope.json"))
    from backtest.runner.probe import ProbeMomentum
    with pytest.raises(FileNotFoundError):
        ProbeMomentum(MomentumTracker())
