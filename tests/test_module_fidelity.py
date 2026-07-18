"""Leg 0 — per-module FIRING fidelity (regression for the 3 backtest-vs-live bugs in 8df5742).

The backtest dispatch must mirror the live dispatch closely enough that a module which
LIVE would trade also trades in backtest. Three runner bugs each silently suppressed a
module, making the strategy look IC-only:
  - M2: MomentumTracker built without slope_min (0.001 default vs configured 5e-05) ->
    direction() never set -> M2.evaluate() never reached.
  - M5: backtest passed the FRONT weekly chain (dte<=7) instead of a monthly chain ->
    every leg failed M5's dte 20-60 filter -> no_suitable_legs forever.
  - M5: net_vega computed from a front-bid_ask-gated BS proxy -> 0.0 every bar ->
    vega_not_short forever.
These assert the firing behavior, so a regression (e.g. someone re-breaking the momentum
wiring) fails here instead of silently zeroing a module's contribution.
"""
import os

import pytest

from backtest.runner.oneshot import run_backtest_isolated as run_backtest

PARQUET = "backtest/upstox_data/merged.parquet"
pytestmark = pytest.mark.skipif(not os.path.exists(PARQUET), reason="real parquet not present")


def _prefixes(start, end, capital):
    r = run_backtest(
        data_file="backtest/upstox_data/nifty_spot.csv",
        banknifty_data_file="backtest/upstox_data/banknifty_spot.csv",
        data_dir="backtest/upstox_data", start=start, end=end, fast_mode=True,
        cfg_overrides={"TOTAL_CAPITAL": capital,
                       "INDICES": {"NIFTY": {"modules": [1, 2, 3, 4, 5], "enabled": True, "lot": 75}}})
    pref = {}
    for t in (r.get("trade_log") or []):
        p = (t.get("strategy_id") or "").split("_")[0] or "?"
        pref[p] = pref.get(p, 0) + 1
    return pref


def test_m2_creditspreads_fires_at_6L():
    # The momentum-slope_min fidelity bug zeroed M2. May-2026 is a known-active window.
    pref = _prefixes("2026-05-01", "2026-05-31", 600000.0)
    assert pref.get("CS", 0) > 0, f"M2 CreditSpreads did not fire (momentum bug regressed?) — {pref}"


@pytest.mark.xfail(reason="After the NSE-margin fix (M4 defined-risk spread ~3.5x costlier) the 6L "
                          "pool is tight, and FCFS capital allocation (IC evaluated first eats the "
                          "pool) starves M4 — opportunity_score is taken but ignored in "
                          "risk.py CapitalAllocator.request. Backtest==live (same allocator), so this "
                          "is faithful, not a runner bug. Un-xfail when v2 score-based allocation lands. "
                          "See memory margin-nse-model / runner-bulletproofing-audit.", strict=False)
def test_m4_bullput_fires_at_6L():
    pref = _prefixes("2026-05-01", "2026-05-31", 600000.0)
    assert pref.get("C4", 0) > 0, f"M4 BullPut did not fire — {pref}"


def test_m5_tailhedge_fires_at_large_capital():
    # M5 is a large-capital feature: its per-rebalance hedge budget can't size a NIFTY lot
    # below ~20L. At 60L it must fire (proves the chain-source + net_vega fidelity fixes).
    pref = _prefixes("2026-05-01", "2026-05-31", 6000000.0)
    assert pref.get("TH", 0) > 0, f"M5 TailHedge did not fire at 60L (chain/vega bug regressed?) — {pref}"
