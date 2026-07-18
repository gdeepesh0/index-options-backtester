"""Regression test for the in-process backtest leak fix (unblocks Optuna tuning).

run_backtest() can only be called once per process: restore_patches() deletes
strategy.* from sys.modules after each run, so a 2nd in-process call silently
yields 0 trades. An Optuna objective that calls run_backtest() therefore makes
only trial #1 valid and the rest garbage.

run_backtest_isolated() runs each call in a FRESH subprocess, so repeated calls
in one process (exactly what tuning does) each get a clean run. This test calls
it twice IN ONE PROCESS and asserts both runs are valid and identical -- it would
FAIL on the old in-process path (2nd run -> 0 trades) and confirms the fix. It
also re-confirms across-process determinism (same input -> identical output),
the same property a Rust port must satisfy.
"""
import pytest

from backtest.runner.oneshot import run_backtest_isolated
from tests.e2e._golden_run import (
    NIFTY_SPOT, BNF_SPOT, FIXTURES_DIR, START, END, CFG_OVERRIDES, _normalize,
)


def _run():
    result = run_backtest_isolated(
        data_file=NIFTY_SPOT, banknifty_data_file=BNF_SPOT, data_dir=FIXTURES_DIR,
        start=START, end=END, fast_mode=True, cfg_overrides=CFG_OVERRIDES,
    )
    return _normalize(result)


def test_repeated_isolated_runs_valid_and_identical(synthetic_data):
    # Two calls in the SAME process. Old in-process path: 1st valid, 2nd -> 0 trades.
    first = _run()
    second = _run()
    assert first["metrics"]["trade_count"] > 0, "isolated run produced no trades"
    assert first["metrics"]["trade_count"] == second["metrics"]["trade_count"], (
        "2nd isolated run differs from 1st -> in-process leak is NOT fixed")
    assert first["metrics"]["total_pnl"] == second["metrics"]["total_pnl"]
    assert first["trades"] == second["trades"]


def test_isolated_failure_raises_not_silent():
    # A child crash must surface as RuntimeError, never a silent empty/garbage
    # result -- otherwise a tuning trial would score a broken run instead of
    # erroring. run_backtest() has a fixed signature, so an unknown kwarg is a
    # guaranteed child-side TypeError -> non-zero exit -> RuntimeError here.
    with pytest.raises(RuntimeError):
        run_backtest_isolated(data_file=NIFTY_SPOT, not_a_real_kwarg=True)
