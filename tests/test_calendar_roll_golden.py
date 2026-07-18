"""Leg A — known-answer tests for the M3 calendar-spread near-leg roll.

A calendar spread is short a near-dated option and long a far-dated one. On the
near leg's expiry day it must be rolled/closed — but ONLY the near leg; rolling
the far leg would destroy the position. The live logic lives in _main_loop and was
extracted into two pure helpers so its two correctness-critical decisions are
testable:
  - TradingEngine._calendar_roll_due(expiry, now): when to roll.
  - TradingEngine._calendar_roll_legs(positions, near_expiry): which legs to roll
    (near only) and on which side (opposite of held).

FIXED 2026-06-21 (was flagged): the trigger used to be `now.hour >= 14 and
now.minute >= 45`, which only fired in minutes 45-59 of hours >= 14 -- so 15:00-15:29
(market open until 15:30) never rolled, risking an un-rolled near leg into expiry
settlement. It is now a true wall-clock `>= 14:45` test (fires 14:45 through close),
verified by test_fires_after_1500.
"""
import datetime

import strategy as st
from strategy.core import TradingEngine, IST

EXPIRY = "2026-06-25"
OTHER_DAY = "2026-06-26"


def at(h, m, day=25):
    return datetime.datetime(2026, 6, day, h, m, tzinfo=IST)


class TestRollTrigger:
    def test_fires_at_1445_on_expiry_day(self):
        assert TradingEngine._calendar_roll_due(EXPIRY, at(14, 45)) is True

    def test_fires_through_1459(self):
        assert TradingEngine._calendar_roll_due(EXPIRY, at(14, 59)) is True

    def test_does_not_fire_at_1444(self):
        assert TradingEngine._calendar_roll_due(EXPIRY, at(14, 44)) is False

    def test_does_not_fire_in_the_morning(self):
        assert TradingEngine._calendar_roll_due(EXPIRY, at(10, 50)) is False

    def test_does_not_fire_on_a_non_expiry_day(self):
        # Same wall-clock time, but the leg expires tomorrow -> no roll today.
        assert TradingEngine._calendar_roll_due(OTHER_DAY, at(14, 50)) is False

    def test_malformed_date_does_not_fire(self):
        assert TradingEngine._calendar_roll_due("not-a-date", at(14, 50)) is False

    def test_fires_after_1500(self):
        # 15:10 is after 14:45 and before the 15:30 close -> must roll (regression
        # guard for the fixed wall-clock comparison; the old gate returned False here).
        assert TradingEngine._calendar_roll_due(EXPIRY, at(15, 10)) is True

    def test_fires_right_before_close(self):
        assert TradingEngine._calendar_roll_due(EXPIRY, at(15, 29)) is True


class TestRollLegSelection:
    def _calendar(self):
        # A NIFTY calendar: SELL near (expires EXPIRY), BUY far (later expiry).
        return [
            {"symbol": "NIFTY26060224000CE_near", "qty": 65, "side": st.SD.SELL, "expiry": EXPIRY},
            {"symbol": "NIFTY26073024000CE_far", "qty": 65, "side": st.SD.BUY, "expiry": "2026-07-30"},
        ]

    def test_only_near_leg_is_rolled(self):
        legs = TradingEngine._calendar_roll_legs(self._calendar(), EXPIRY)
        rolled_syms = [p["symbol"] for p, _ in legs]
        assert rolled_syms == ["NIFTY26060224000CE_near"], rolled_syms

    def test_far_leg_is_preserved(self):
        legs = TradingEngine._calendar_roll_legs(self._calendar(), EXPIRY)
        rolled_syms = {p["symbol"] for p, _ in legs}
        assert "NIFTY26073024000CE_far" not in rolled_syms

    def test_exit_side_is_opposite_of_held(self):
        # Near leg is held SHORT -> it is rolled by BUYing it back.
        legs = TradingEngine._calendar_roll_legs(self._calendar(), EXPIRY)
        (_, exit_side), = legs
        assert exit_side == st.SD.BUY

    def test_long_near_leg_rolled_by_selling(self):
        pos = [{"symbol": "X_near", "qty": 65, "side": st.SD.BUY, "expiry": EXPIRY}]
        (_, exit_side), = TradingEngine._calendar_roll_legs(pos, EXPIRY)
        assert exit_side == st.SD.SELL

    def test_zero_qty_leg_skipped(self):
        pos = [{"symbol": "X_near", "qty": 0, "side": st.SD.SELL, "expiry": EXPIRY}]
        assert TradingEngine._calendar_roll_legs(pos, EXPIRY) == []

    def test_multi_leg_near_all_rolled_far_kept(self):
        # Two near legs (a vertical at the near expiry) + one far leg.
        pos = [
            {"symbol": "near_ce", "qty": 65, "side": st.SD.SELL, "expiry": EXPIRY},
            {"symbol": "near_pe", "qty": 65, "side": st.SD.SELL, "expiry": EXPIRY},
            {"symbol": "far_ce", "qty": 65, "side": st.SD.BUY, "expiry": "2026-07-30"},
        ]
        rolled = {p["symbol"] for p, _ in TradingEngine._calendar_roll_legs(pos, EXPIRY)}
        assert rolled == {"near_ce", "near_pe"}
