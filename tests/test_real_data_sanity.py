"""Leg 0 — REAL-data sanity (fidelity), the layer synthetic golden tests lacked.

Synthetic data was too clean to trigger the _osm_ref runaway (it added just +1 trade in
the 9-day synthetic golden, but 2088 on the real 2026-06-08 expiry). These run real
windows and assert sane behavior end-to-end. They also implicitly exercise the per-bar
runtime invariants (which raise on a runaway), so a regression fails fast instead of
hanging for minutes.
"""
import os

import pytest

from backtest.runner.oneshot import run_backtest_isolated as run_backtest

PARQUET = "backtest/upstox_data/merged.parquet"
pytestmark = pytest.mark.skipif(not os.path.exists(PARQUET), reason="real parquet not present")


def _run(start, end, modules=(1, 2, 3, 4, 5), capital=600000.0):
    return run_backtest(
        data_file="backtest/upstox_data/nifty_spot.csv",
        banknifty_data_file="backtest/upstox_data/banknifty_spot.csv",
        data_dir="backtest/upstox_data", start=start, end=end, fast_mode=True,
        cfg_overrides={"TOTAL_CAPITAL": capital, "INDICES": {"NIFTY": {"modules": list(modules)}}})


def test_active_window_trades_sanely():
    # 2026-06-01..08 is a known-active window. Pre-fix it produced 2088 phantom exits
    # (the runaway); it must now be a sane handful, and the run must complete (the runtime
    # invariants would raise if the runaway returned).
    r = _run("2026-06-01", "2026-06-08")
    n = r.get("trade_count", 0)
    assert 1 <= n <= 60, f"trade_count {n} implausible (runaway was 2088; 0 = strategy silent)"


def test_two_weeks_no_runaway():
    # The runaway compounded across days; a 2-week window must also stay sane and finish.
    r = _run("2026-06-01", "2026-06-12")
    n = r.get("trade_count", 0)
    assert 1 <= n <= 150, f"trade_count {n} implausible over two weeks"
