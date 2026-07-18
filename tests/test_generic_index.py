"""v0.2 genericity proof: an ARBITRARY index label backtests end-to-end.

The engine must not care that an index is called NIFTY. This suite:
  1. unit-tests the longest-prefix symbol->underlying resolver (the collision
     rule that makes generic labels safe), and
  2. generates the standard synthetic dataset, RELABELS it to a made-up index
     ("TESTIDX", lot 40, strike step 100) and runs a real one-month backtest
     through the full engine (loader, matching, SPAN margin, exits,
     settlement, invariants). Trades must happen, every fill must belong to
     TESTIDX, quantities must respect the configured lot, and M4 must not
     self-reject on the physical-settlement path (indexes are cash-settled).

Relabeling (instead of parametrizing the generator) is deliberate: it proves
the ENGINE is label-agnostic without touching the golden-stable fixture
generator.
"""
import json
import os
import shutil

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LABEL = "TESTIDX"
LOT = 40
FREEZE = 800


def test_underlying_of_longest_prefix_wins():
    import strategy as st
    cfg = {"INDICES": {"NIFTY": {}, "NIFTYNXT50": {}, "BANKNIFTY": {}, LABEL: {}}}
    assert st.underlying_of("NIFTY24800PE", cfg) == "NIFTY"
    assert st.underlying_of("NIFTYNXT5024800PE", cfg) == "NIFTYNXT50"
    assert st.underlying_of("BANKNIFTY52400CE", cfg) == "BANKNIFTY"
    assert st.underlying_of(f"{LABEL}20000CE", cfg) == LABEL
    # miss -> default (None detectable)
    assert st.underlying_of("SENSEX81000CE", cfg, default=None) is None
    assert st.underlying_of("SENSEX81000CE", cfg) == "NIFTY"


def test_get_lot_uses_longest_prefix():
    import strategy as st
    cfg = {"INDICES": {"NIFTY": {"lot": 65}, "NIFTYNXT50": {"lot": 25}}}
    assert st.get_lot(cfg, "NIFTYNXT5024800PE") == 25
    assert st.get_lot(cfg, "NIFTY24800PE") == 65


@pytest.fixture(scope="module")
def testidx_dataset(tmp_path_factory):
    """Generate the synthetic fixtures, then relabel NIFTY -> TESTIDX."""
    import pandas as pd
    from tests.e2e.gen_data import generate

    gen_dir = tmp_path_factory.mktemp("gen_src")
    out_dir = tmp_path_factory.mktemp("testidx_data")
    generate(str(gen_dir))

    df = pd.read_parquet(os.path.join(str(gen_dir), "merged.parquet"))
    df = df[df["trading_symbol"].str.startswith("NIFTY")].copy()
    df["trading_symbol"] = LABEL + df["trading_symbol"].str[len("NIFTY"):]
    df.to_parquet(os.path.join(str(out_dir), "merged.parquet"))
    shutil.copy(os.path.join(str(gen_dir), "nifty_spot.csv"),
                os.path.join(str(out_dir), "testidx_spot.csv"))
    return str(out_dir)


def test_arbitrary_label_backtests_end_to_end(testidx_dataset):
    from backtest.runner.oneshot import run_backtest_isolated

    os.environ.setdefault("BACKTEST_EXPIRY_SETTLE", "1")
    os.environ["BACKTEST_RECORD_RJ"] = "1"
    try:
        result = run_backtest_isolated(
            data_file=os.path.join(testidx_dataset, "testidx_spot.csv"),
            data_dir=testidx_dataset,
            start="2026-06-01", end="2026-06-30",
            fast_mode=True,
            cfg_overrides={
                "TOTAL_CAPITAL": 1000000.0,
                "INDICES": {
                    # cfg overrides DEEP-MERGE into the defaults, so the default
                    # NIFTY entry must be explicitly disabled for a TESTIDX-only run
                    "NIFTY": {"enabled": False},
                    LABEL: {"modules": [1, 4], "enabled": True, "lot": LOT,
                            "expiry_rule": "WEEKLY", "freeze_quantity": FREEZE,
                            "strike_step": 100},
                },
                # loosened gates so the synthetic regime actually trades (mirrors e2e)
                "MODULE_1": {"iv_pct_min": 0, "max_risk_pct": 0.06,
                             "dte_weekly": [1, 7], "max_wing_strikes": 1},
                "MODULE_4": {"iv_pct_min": 0, "max_risk_pct": 0.05, "dte_min": 2,
                             "cooldown_sec": 60, "total_cap_lock_max": 0.80,
                             "max_concurrent": 4},
            },
        )
    finally:
        os.environ.pop("BACKTEST_RECORD_RJ", None)

    assert "error" not in result, result.get("error")
    fills = [t for t in result.get("trade_log", []) if t.get("type") == "FILL"]
    assert (result.get("trade_count") or 0) > 0, "arbitrary label produced no trades"
    assert fills, "no fills recorded"

    for t in fills:
        sym = str(t.get("symbol") or t.get("trading_symbol") or "")
        assert sym.startswith(LABEL), f"fill on foreign symbol: {sym}"
        qty = int(t.get("qty", 0))
        assert qty > 0 and qty % LOT == 0, f"qty {qty} not a multiple of configured lot {LOT}"

    # Index options are cash-settled: M4 must never self-reject on the
    # physical-settlement whitelist for a configured label.
    rj = result.get("rejection_counts") or {}
    phys = {k: v for k, v in rj.items() if "phys_settle" in k}
    assert not phys, f"configured index label hit the physical-settlement path: {phys}"

    # Sanity: the run produced a coherent metrics dict
    assert isinstance(result.get("total_pnl"), (int, float))
    assert isinstance(result.get("max_drawdown"), (int, float))
