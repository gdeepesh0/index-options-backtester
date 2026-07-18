"""Leg 0 — runner FIDELITY invariants (the layer the golden/KAT tests lacked).

These pin that the SIMULATION behaves like reality during a run, not just that its
output snapshot is unchanged. The _osm_ref exit-fill misattribution runaway (fixed in
849de31) passed every golden/KAT test yet ballooned PositionTracker to ~2080 phantom
positions with date-laden strategy_ids (IC_1 -> IC_1040626 -> ...). _assert_runtime_
invariants now asserts (every bar) that this class can't happen; these tests prove it
fires on the runaway shape and not on sane state.
"""
import pytest

import strategy as st
from backtest.runner import MatchingEngine
from backtest.runner.patcher import _assert_runtime_invariants


def _setup():
    osm = st.OSM(st.CFG, None)
    pt = st.PositionTracker()
    matching = MatchingEngine(total_capital=600000)
    return pt, osm, matching


def test_sane_state_passes():
    pt, osm, matching = _setup()
    # a normal iron-condor-ish book: short + long, sane ids
    pt.add("NIFTY26060224000CE", 65, 100.0, st.SD.SELL, "IC_1", product=st.PR.NRML)
    pt.add("NIFTY26060224100CE", 65, 50.0, st.SD.BUY, "IC_1", product=st.PR.NRML)
    _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")  # must not raise


def test_date_laden_strategy_id_is_caught():
    # The exact runaway signature: an id with the date appended (huge numeric suffix).
    pt, osm, matching = _setup()
    pt.add("NIFTY26060224000CE", 65, 100.0, st.SD.BUY, "IC_1040626080626", product=st.PR.NRML)
    with pytest.raises(AssertionError, match="Runaway|strategy_id"):
        _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")


def test_position_count_runaway_is_caught():
    # Phantom-position explosion: far more open positions than any real book.
    pt, osm, matching = _setup()
    for i in range(600):
        pt.add(f"NIFTY260602{20000 + i}CE", 65, 10.0, st.SD.BUY, "IC_1", product=st.PR.NRML)
    with pytest.raises(AssertionError, match="Runaway|exceeds"):
        _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")


# ── A3: per-structure leg-balance / credit-sign invariants ──────────────────
# The forensic audit (2026-07-02) showed fill fabrication deploying imbalanced
# multi-leg books (825 long / 600 short) whose corrupted credit basis fabricated
# losses. These pin that such shapes cannot exist silently: live-risk shapes
# raise, P&L-pollution shapes warn (raise under BACKTEST_STRICT_INVARIANTS=1).
from backtest.runner.patcher import _leg_balance_violation
import backtest.runner.patcher as _patcher


def _clear_warned():
    _patcher._LEG_BALANCE_WARNED.clear()


def test_ic_per_wing_naked_short_raises_even_when_totals_balance():
    # CE wing short-heavy, PE wing long-heavy: TOTALS balance (195/195) so the
    # old family-1 check passes — the per-wing check must still catch it.
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26060224100CE", 130, 100.0, st.SD.SELL, "IC_1", product=st.PR.NRML)
    pt.add("NIFTY26060224200CE", 65, 50.0, st.SD.BUY, "IC_1", product=st.PR.NRML)
    pt.add("NIFTY26060223900PE", 65, 100.0, st.SD.SELL, "IC_1", product=st.PR.NRML)
    pt.add("NIFTY26060223800PE", 130, 50.0, st.SD.BUY, "IC_1", product=st.PR.NRML)
    with pytest.raises(AssertionError, match="LEG-BALANCE live_risk"):
        _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")


def test_cs_imbalance_warns_not_raises(capsys):
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26060224000CE", 65, 42.0, st.SD.SELL, "CS_1", product=st.PR.NRML)
    pt.add("NIFTY26060224200CE", 130, 10.0, st.SD.BUY, "CS_1", product=st.PR.NRML)
    _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")  # must not raise
    assert "LEG-BALANCE pollution" in capsys.readouterr().out


def test_cs_imbalance_raises_under_strict(monkeypatch):
    _clear_warned()
    monkeypatch.setenv("BACKTEST_STRICT_INVARIANTS", "1")
    pt, osm, matching = _setup()
    pt.add("NIFTY26060224000CE", 65, 42.0, st.SD.SELL, "CS_1", product=st.PR.NRML)
    pt.add("NIFTY26060224200CE", 130, 10.0, st.SD.BUY, "CS_1", product=st.PR.NRML)
    with pytest.raises(AssertionError, match="LEG-BALANCE pollution"):
        _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")


def test_cs_booked_as_debit_warns(capsys):
    # Balanced credit spread whose fills crossed: short premium < long premium.
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26060224000CE", 65, 10.0, st.SD.SELL, "CS_1", product=st.PR.NRML)
    pt.add("NIFTY26060224200CE", 65, 42.0, st.SD.BUY, "CS_1", product=st.PR.NRML)
    _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")
    assert "booked as DEBIT" in capsys.readouterr().out


def test_cl_far_leg_only_remainder_is_allowed(capsys):
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26063024000CE", 65, 80.0, st.SD.BUY, "CL_1", product=st.PR.NRML)
    _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")
    assert "LEG-BALANCE" not in capsys.readouterr().out


def test_th_aggregate_net_short_raises():
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26060222000PE", 130, 5.0, st.SD.SELL, "TH_1", product=st.PR.NRML)
    with pytest.raises(AssertionError, match="net short"):
        _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")


def test_th_cross_instance_roll_offset_is_tolerated(capsys):
    # M5 roll: the close (SELL) books under a NEW instance (TH_5) while the long
    # sits under TH_3 — aggregate is flat, so no raise; instance-level WARN only.
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26060222000PE", 65, 5.0, st.SD.BUY, "TH_3", product=st.PR.NRML)
    pt.add("NIFTY26060222000PE", 65, 4.0, st.SD.SELL, "TH_5", product=st.PR.NRML)
    _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")  # must not raise
    assert "LEG-BALANCE pollution" in capsys.readouterr().out


def test_zd_balanced_iron_fly_passes(capsys):
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26060224000CE", 65, 100.0, st.SD.SELL, "ZD_1", product=st.PR.NRML)
    pt.add("NIFTY26060224300CE", 65, 20.0, st.SD.BUY, "ZD_1", product=st.PR.NRML)
    pt.add("NIFTY26060224000PE", 65, 100.0, st.SD.SELL, "ZD_1", product=st.PR.NRML)
    pt.add("NIFTY26060223700PE", 65, 20.0, st.SD.BUY, "ZD_1", product=st.PR.NRML)
    _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")
    assert "LEG-BALANCE" not in capsys.readouterr().out


def test_open_order_bypasses_leg_balance():
    # Mid-execution imbalance is legal while orders are still working.
    _clear_warned()
    pt, osm, matching = _setup()
    pt.add("NIFTY26060224100CE", 130, 100.0, st.SD.SELL, "IC_1", product=st.PR.NRML)
    pt.add("NIFTY26060224200CE", 65, 50.0, st.SD.BUY, "IC_1", product=st.PR.NRML)
    osm.create("R1", "NIFTY26060224200CE", "NSE", st.SG.FNO, 65, 50.0, st.SD.BUY, st.OT.LIMIT, "IC_1")
    _assert_runtime_invariants(pt, osm, matching, None, "2026-06-08")  # must not raise


def test_leg_balance_helper_is_pure():
    assert _leg_balance_violation("IC", []) is None
    assert _leg_balance_violation("XX", [{"qty": 65, "side": st.SD.SELL, "symbol": "N24000CE"}]) is None
    sev, _ = _leg_balance_violation("CS", [{"qty": 65, "side": st.SD.SELL, "symbol": "N24000CE", "avg_price": 40.0}])
    assert sev == "live_risk"


# ── A4: no silent synthetic-chain fallback ──────────────────────────────────
def test_missing_parquet_is_a_hard_error(tmp_path, monkeypatch):
    """A run pointed at a dir with no merged(.sorted).parquet must refuse to start
    unless BACKTEST_ALLOW_SYNTHETIC_CHAINS=1 (tests set it via conftest.py)."""
    import csv as _csv
    monkeypatch.delenv("BACKTEST_ALLOW_SYNTHETIC_CHAINS", raising=False)
    spot = tmp_path / "spot.csv"
    with open(spot, "w", newline="") as f:
        w = _csv.writer(f); w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for m in range(15, 25):
            w.writerow([f"2025-01-02 09:{m}:00", 24000, 24010, 23990, 24005, 1000])
    from backtest.runner import run_backtest
    with pytest.raises(RuntimeError, match="synthetic BS chains"):
        run_backtest(data_file=str(spot), data_dir=str(tmp_path),
                     start="2025-01-02", end="2025-01-02", fast_mode=True,
                     cfg_overrides={"TOTAL_CAPITAL": 1000000.0})
