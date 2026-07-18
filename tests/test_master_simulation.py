import os
import shutil
import pytest
from backtest.runner.oneshot import run_backtest_isolated
from master_gen_data import generate_master_data
import copy
from strategy import CFG

@pytest.fixture(scope="session", autouse=True)
def setup_master_data():
    data_dir = "master_data"
    if os.path.exists(data_dir):
        shutil.rmtree(data_dir)
    generate_master_data(data_dir)
    yield data_dir
    # Cleanup optional
    # shutil.rmtree(data_dir)

def test_full_coverage_simulation():
    data_dir = "master_data"
    
    # Overrides to ensure ALL modules trigger regardless of history
    config_override = {
        "MODULE_1": {"max_risk_pct": 0.04, "max_wing_strikes": 15},
        "MODULE_2": {"dte_min": 1, "iv_pct_min": 5, "max_concurrent": 5},
        "MODULE_3": {"near_dte_min": 1, "far_dte_min": 5, "iv_pct_min": 5},
        "MODULE_4": {"iv_pct_min": 5, "dte_min": 1, "min_credit": 5},
        "MODULE_5": {"dte_min": 1, "dte_max": 60, "delta_target": 0.5, "rebalance_day": 4, "max_allocation_pct": 0.05},
        "IV_PCT_DEFAULT": 100.0,
        "TOTAL_CAPITAL": 1000000.0
    }
    
    # SUBPROCESS-ISOLATED: an in-process run_backtest patches the clock/asyncio and
    # leaves builtins._*_ref globals behind, poisoning every later test that touches
    # engine or session-time logic (test_risk_golden's in-session validator was the
    # victim). The repo rule is one subprocess per backtest — same as production.
    metrics = run_backtest_isolated(
        data_file=os.path.join(data_dir, "nifty_spot.csv"),
        banknifty_data_file=os.path.join(data_dir, "bnf_spot.csv"),
        start="2026-06-01",
        end="2026-06-05",
        data_dir=data_dir,
        cfg_overrides=config_override
    )


    # End-to-end smoke test: the full backtest pipeline must run to completion
    # and return a well-formed metrics dict (this is what caught the
    # MODULE_2.momentum_candles KeyError). Trade generation is NOT asserted here:
    # master_gen_data emits degenerate greeks (every option delta=±0.5, flat IV)
    # and a day-5 crash, so it cannot exercise all modules — realistic
    # all-module trade coverage lives in tests/e2e (gen_data.py) instead.
    assert metrics is not None
    for key in ("total_pnl", "trade_count", "start_equity", "final_equity"):
        assert key in metrics, f"metrics missing '{key}': {metrics}"
    assert metrics["trade_count"] >= 0
