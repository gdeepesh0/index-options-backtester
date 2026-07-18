"""Leg A — mutation gate: proof that the known-answer tests actually BITE.

A green suite is worthless if the tests can't tell correct code from broken code.
Each test here injects a realistic bug (a flipped comparison, a dropped stop-loss
cap, a missing far-leg guard, a wrong margin scale) by monkeypatching the function
under test, then asserts that the corresponding golden test now FAILS. If a mutant
slips through (the golden test still passes), that test does not protect us and the
mutation gate fails loudly.

Mutations target the extracted, monkeypatch-able decision functions and the Rust
margin call. The transaction-cost suite is guarded instead by its hardcoded
deterministic literal (total == 29.380476), which inherently fails on any rate or
formula change.
"""
import pytest

import strategy as st
from strategy.core import TradingEngine

from tests import test_exits_golden as EX
from tests import test_calendar_roll_golden as CR
from tests import test_margin_golden as MG


# --------------------------------------------------------------------------- #
# Exit decision (_eval_exit)
# --------------------------------------------------------------------------- #
def test_tp_positive_test_catches_disabled_take_profit(monkeypatch):
    # Mutant: take-profit never fires. The boundary test must catch it.
    monkeypatch.setattr(TradingEngine, "_eval_exit", staticmethod(lambda *a, **k: (False, "")))
    with pytest.raises(AssertionError):
        EX.TestTakeProfit().test_fires_exactly_at_threshold()


def test_tp_negative_test_catches_false_trigger(monkeypatch):
    # Mutant: always exits with a profit_target. The just-below test must catch it.
    monkeypatch.setattr(TradingEngine, "_eval_exit",
                        staticmethod(lambda *a, **k: (True, "profit_target|mutant")))
    with pytest.raises(AssertionError):
        EX.TestTakeProfit().test_does_not_fire_one_rupee_below()


def test_sl_positive_test_catches_disabled_stop_loss(monkeypatch):
    monkeypatch.setattr(TradingEngine, "_eval_exit", staticmethod(lambda *a, **k: (False, "")))
    with pytest.raises(AssertionError):
        EX.TestStopLossNaked().test_fires_exactly_at_threshold()


def _eval_exit_without_spread_cap(legs, total_pnl, total_credit, valid, mcfg, today, mom_dir=None):
    # Mutant: stop-loss ignores the max_loss*0.98 cap (uses the raw basis*mult).
    if not valid or total_credit == 0:
        return (False, "")
    basis = abs(total_credit)
    tp = mcfg.get("take_profit_pct", 0.50)
    sl = mcfg.get("stop_loss_mult", 2.0)
    if total_pnl >= basis * tp:
        return (True, "profit_target")
    if total_pnl <= -basis * sl:   # no cap -> fires far later than the capped version
        return (True, "stop_loss")
    return (False, "")


def test_spread_cap_test_catches_missing_cap(monkeypatch):
    monkeypatch.setattr(TradingEngine, "_eval_exit", staticmethod(_eval_exit_without_spread_cap))
    with pytest.raises(AssertionError):
        EX.TestStopLossSpreadCap().test_cap_makes_sl_fire_early()


# --------------------------------------------------------------------------- #
# Calendar roll (_calendar_roll_legs, _calendar_roll_due)
# --------------------------------------------------------------------------- #
def _roll_legs_no_far_guard(cal_positions, near_expiry):
    # Mutant: rolls EVERY leg, destroying the far leg of the calendar.
    out = []
    for pp in cal_positions:
        if pp.get("qty", 0) <= 0:
            continue
        pside = pp.get("side", st.SD.BUY)
        out.append((pp, st.SD.SELL if pside == st.SD.BUY else st.SD.BUY))
    return out


def test_far_leg_preservation_test_catches_rolling_everything(monkeypatch):
    monkeypatch.setattr(TradingEngine, "_calendar_roll_legs", staticmethod(_roll_legs_no_far_guard))
    with pytest.raises(AssertionError):
        CR.TestRollLegSelection().test_far_leg_is_preserved()


def _roll_legs_no_side_flip(cal_positions, near_expiry):
    # Mutant: exits on the SAME side as held (doubles exposure instead of closing).
    out = []
    for pp in cal_positions:
        if pp.get("expiry", "") != near_expiry or pp.get("qty", 0) <= 0:
            continue
        out.append((pp, pp.get("side", st.SD.BUY)))
    return out


def test_side_flip_test_catches_same_side_roll(monkeypatch):
    monkeypatch.setattr(TradingEngine, "_calendar_roll_legs", staticmethod(_roll_legs_no_side_flip))
    with pytest.raises(AssertionError):
        CR.TestRollLegSelection().test_exit_side_is_opposite_of_held()


def test_roll_trigger_test_catches_always_due(monkeypatch):
    # Mutant: roll fires at any time -> the just-before-1445 test must catch it.
    monkeypatch.setattr(TradingEngine, "_calendar_roll_due", staticmethod(lambda exp, now: True))
    with pytest.raises(AssertionError):
        CR.TestRollTrigger().test_does_not_fire_at_1444()


# --------------------------------------------------------------------------- #
# Portfolio margin (runner_rs.recalculate_total_margin_rs)
# --------------------------------------------------------------------------- #
def test_margin_test_catches_wrong_scale(monkeypatch):
    runner_rs = pytest.importorskip("runner_rs")
    real = runner_rs.recalculate_total_margin_rs
    monkeypatch.setattr(runner_rs, "recalculate_total_margin_rs",
                        lambda *a, **k: real(*a, **k) * 0.5)
    with pytest.raises(AssertionError):
        MG.TestKnownValues().test_naked_short_ce()
