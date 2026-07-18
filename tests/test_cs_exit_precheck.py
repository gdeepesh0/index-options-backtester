"""A3 — TP/SL basis pre-check in _check_cs_exits (and C4).

Forensic finding: imbalanced fills corrupt entry_credit (e.g. basis Rs 2,752 vs
~Rs 11k true credit) → same-minute 2x-credit stop-outs booking fabricated losses.
Fix: when a group's long/short quantities are imbalanced, the TP/SL branches are
SUSPENDED (their basis is meaningless); momentum-reversal and DTE exits stay live
so cleanup still happens.

Observable used here: a *triggered* exit on a flat matching book takes the
EXIT_SKIP path and marks the strategy in patcher._exits_in_flight, and prints
"-- exiting". A suspended one does neither.
"""
import datetime as dt

import pytest

import strategy as st
import backtest.runner.patcher as patcher
from backtest.runner import MatchingEngine
from backtest.runner.patcher import _check_cs_exits, _check_c4_exits

CFG = {
    "MODULE_2": {"take_profit_pct": 0.5, "stop_loss_mult": 1.5, "time_exit_dte": 3},
    "MODULE_4": {"take_profit_pct": 0.3, "stop_loss_mult": 1.5},
}
CUR = dt.date(2025, 1, 2)
EXP = "2025-02-27"  # far expiry: DTE exit must not fire
SHORT_SYM, LONG_SYM = "NIFTY24000CE", "NIFTY24200CE"
# Deep-loss marks: short leg mtm 105 vs entry 42.34 → SL would fire on any basis
BA = {SHORT_SYM: {"bid": 100.0, "ask": 105.0}, LONG_SYM: {"bid": 1.0, "ask": 1.2}}


class StubEx:
    """Records exit signals; the real sequencer is exercised elsewhere."""

    def __init__(self):
        self.calls = []

    async def execute_signal(self, sig, inst, is_exit=False):
        self.calls.append(sig)
        return []

    async def execute_twap_exit(self, sig, inst, twap):
        self.calls.append(sig)
        return []


def _setup(prefix, short_qty, long_qty):
    patcher._exits_in_flight.clear()
    patcher._LEG_BALANCE_WARNED.clear()
    pt = st.PositionTracker()
    osm = st.OSM(st.CFG, None)
    matching = MatchingEngine(total_capital=600000)
    sid = f"{prefix}_1"
    pt.add(SHORT_SYM, short_qty, 42.34, st.SD.SELL, sid, expiry=EXP, product=st.PR.NRML)
    pt.add(LONG_SYM, long_qty, 10.0, st.SD.BUY, sid, expiry=EXP, product=st.PR.NRML)
    ba = {(s, EXP): v for s, v in BA.items()}
    return pt, osm, matching, ba, sid


@pytest.mark.asyncio
async def test_cs_imbalanced_basis_suspends_sl(capsys):
    pt, osm, matching, ba, sid = _setup("CS", short_qty=65, long_qty=130)
    ex = StubEx()
    await _check_cs_exits(pt, osm, matching, ex, ba, CFG, CUR, "NIFTY", None, None)
    out = capsys.readouterr().out
    assert "TP/SL suspended" in out
    assert "-- exiting" not in out
    assert not ex.calls, "suspended basis must not trigger an SL exit"


@pytest.mark.asyncio
async def test_cs_balanced_basis_still_stops_out(capsys):
    pt, osm, matching, ba, sid = _setup("CS", short_qty=65, long_qty=65)
    ex = StubEx()
    await _check_cs_exits(pt, osm, matching, ex, ba, CFG, CUR, "NIFTY", None, None)
    out = capsys.readouterr().out
    assert "SL hit" in out and "-- exiting" in out
    assert ex.calls, "balanced basis must still stop out"


@pytest.mark.asyncio
async def test_cs_suspended_group_still_takes_dte_exit(capsys):
    # Imbalanced basis + expiry 2 days out: TP/SL suspended but DTE cleanup fires.
    pt, osm, matching, ba, sid = _setup("CS", short_qty=65, long_qty=130)
    near = dt.date(2025, 2, 25)  # dte = 2 <= 3
    ex = StubEx()
    await _check_cs_exits(pt, osm, matching, ex, ba, CFG, near, "NIFTY", None, None)
    out = capsys.readouterr().out
    assert "DTE exit" in out and "-- exiting" in out
    assert ex.calls, "DTE cleanup must stay live on a suspended group"


@pytest.mark.asyncio
async def test_c4_imbalanced_basis_suspends_sl(capsys):
    pt, osm, matching, ba, sid = _setup("C4", short_qty=65, long_qty=130)
    ex = StubEx()
    await _check_c4_exits(pt, osm, matching, ex, ba, CFG, CUR, "NIFTY")
    out = capsys.readouterr().out
    assert "TP/SL suspended" in out
    assert "-- exiting" not in out
    assert not ex.calls


@pytest.mark.asyncio
async def test_c4_balanced_basis_still_stops_out(capsys):
    pt, osm, matching, ba, sid = _setup("C4", short_qty=65, long_qty=65)
    ex = StubEx()
    await _check_c4_exits(pt, osm, matching, ex, ba, CFG, CUR, "NIFTY")
    out = capsys.readouterr().out
    assert "SL hit" in out and "-- exiting" in out
