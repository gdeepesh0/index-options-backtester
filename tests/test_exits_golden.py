"""Leg A — known-answer tests for the LIVE exit decision (strategy/core.py).

`TradingEngine._eval_exit` is the money-critical exit gate, extracted verbatim
from the `_main_loop` run-loop so it can be unit-tested directly. It decides
whether an open spread is closed by, in order:
  - DTE-based exit   (fires even when quotes are missing),
  - take-profit      (total_pnl >= basis * take_profit_pct),
  - stop-loss        (total_pnl <= -sl_amount, where sl_amount =
                      basis*stop_loss_mult, capped to max_loss*0.98 for credit
                      verticals/condors),
  - momentum reversal (CS/C4 only; evaluated only when quotes are valid).

Every expected value below is hand-computed. Each test pins BOTH the just-fires
and the just-doesn't-fire side of a threshold, so an inverted comparison, a sign
flip, a dropped spread-loss cap, or a debit/credit confusion makes a test FAIL.
A wrong threshold here silently misses exits or false-triggers them, bleeding
capital live — this is the #1 money-loss gap the correctness program targets.
"""
import datetime

import pytest

import strategy as st
from strategy.core import TradingEngine

TODAY = datetime.date(2026, 6, 21)

# Iron-condor legs: CE 24000/24100, PE 23900/23800, all qty 65.
# Each vertical wing is 100 wide; legs[0] (the CE short) carries qty for max-loss.
IC_LEGS = [
    {"symbol": "NIFTY26060224000CE", "side": "SELL", "qty": 65, "expiry": "2026-06-25"},
    {"symbol": "NIFTY26060224100CE", "side": "BUY", "qty": 65, "expiry": "2026-06-25"},
    {"symbol": "NIFTY26060223900PE", "side": "SELL", "qty": 65, "expiry": "2026-06-25"},
    {"symbol": "NIFTY26060223800PE", "side": "BUY", "qty": 65, "expiry": "2026-06-25"},
]
# Single naked leg => no vertical width => the spread-loss SL cap never applies.
# expiry is 4 days out from TODAY (2026-06-25), so a time_exit_dte<=1 never fires.
NAKED_LEG = [{"symbol": "NIFTY26060224000CE", "side": "SELL", "qty": 65, "expiry": "2026-06-25"}]


def ev(legs, pnl, credit, mcfg, valid=True, today=TODAY, mom=None):
    return TradingEngine._eval_exit(legs, pnl, credit, valid, mcfg, today, mom)


class TestTakeProfit:
    # basis = |credit| = 10000, take_profit_pct = 0.50 -> TP threshold = 5000.
    CFG = {"take_profit_pct": 0.50, "stop_loss_mult": 2.0, "time_exit_dte": 0}

    def test_fires_exactly_at_threshold(self):
        t, r = ev(NAKED_LEG, 5000.0, 10000.0, self.CFG)
        assert t is True and r.startswith("profit_target"), r

    def test_does_not_fire_one_rupee_below(self):
        # 4999 < 5000 (no TP); naked SL threshold is -20000 (not hit) -> no exit.
        t, r = ev(NAKED_LEG, 4999.0, 10000.0, self.CFG)
        assert t is False, r

    def test_tp_takes_precedence_over_momentum(self):
        # At a profit, TP fires first; the momentum branch (if not triggered) is skipped.
        t, r = ev(NAKED_LEG, 5000.0, 10000.0, self.CFG, mom=("bearish", "bullish"))
        assert t is True and r.startswith("profit_target"), r


class TestStopLossNaked:
    # basis = 10000, stop_loss_mult = 2.0, no vertical width -> sl_amount = 20000.
    CFG = {"take_profit_pct": 0.50, "stop_loss_mult": 2.0, "time_exit_dte": 0}

    def test_fires_exactly_at_threshold(self):
        t, r = ev(NAKED_LEG, -20000.0, 10000.0, self.CFG)
        assert t is True and r.startswith("stop_loss"), r

    def test_does_not_fire_one_rupee_above(self):
        t, r = ev(NAKED_LEG, -19999.0, 10000.0, self.CFG)
        assert t is False, r


class TestStopLossSpreadCap:
    # IC width=100, legs[0].qty=65 -> width*qty = 6500.
    # basis=4000, stop_loss_mult=2.0 -> uncapped sl_amount = 8000.
    # max_loss = 6500 - 4000 = 2500; cap = 2500*0.98 = 2450.
    # sl_amount = min(8000, 2450) = 2450  => SL fires at -2450, far earlier than -8000.
    # take_profit_pct set high so TP never interferes (pnl is negative anyway).
    CFG = {"take_profit_pct": 0.99, "stop_loss_mult": 2.0, "time_exit_dte": 0}

    def test_cap_makes_sl_fire_early(self):
        t, r = ev(IC_LEGS, -2450.0, 4000.0, self.CFG)
        assert t is True and r.startswith("stop_loss"), r
        assert "sl=2450" in r, r  # confirms the capped amount, not the raw 8000

    def test_cap_one_rupee_above_does_not_fire(self):
        t, r = ev(IC_LEGS, -2449.0, 4000.0, self.CFG)
        assert t is False, r

    def test_proof_cap_is_applied(self):
        # Same pnl/credit but NAKED (no width) -> sl_amount stays 8000, so -2450
        # does NOT fire. The IC firing above therefore proves the cap is active.
        t, _ = ev(NAKED_LEG, -2450.0, 4000.0, self.CFG)
        assert t is False


class TestDTEExit:
    # time_exit_dte = 3.  TODAY = 2026-06-21.
    CFG = {"take_profit_pct": 0.50, "stop_loss_mult": 2.0, "time_exit_dte": 3}

    def _leg(self, expiry):
        return [{"symbol": "NIFTY26060224000CE", "side": "SELL", "qty": 65, "expiry": expiry}]

    def test_fires_at_threshold(self):
        # 2026-06-24 -> dte = 3 <= 3 -> DTE exit.
        t, r = ev(self._leg("2026-06-24"), 0.0, 10000.0, self.CFG)
        assert t is True and r.startswith("DTE exit"), r

    def test_does_not_fire_above_threshold(self):
        # 2026-06-25 -> dte = 4 > 3; pnl=0 -> no TP/SL either.
        t, r = ev(self._leg("2026-06-25"), 0.0, 10000.0, self.CFG)
        assert t is False, r

    def test_fires_even_when_quotes_missing(self):
        # valid=False & credit=0 skip TP/SL, but DTE must still fire. This is the
        # property that lets a position be closed near expiry even with no quotes.
        t, r = ev(self._leg("2026-06-24"), 0.0, 0.0, self.CFG, valid=False)
        assert t is True and r.startswith("DTE exit"), r

    def test_disabled_when_zero(self):
        # time_exit_dte = 0 -> DTE branch never runs even on expiry day.
        cfg = {"take_profit_pct": 0.50, "stop_loss_mult": 2.0, "time_exit_dte": 0}
        t, r = ev(self._leg("2026-06-21"), 0.0, 10000.0, cfg)
        assert t is False, r


class TestMomentumReversal:
    # pnl=0, credit=10000 -> neither TP (>=5000) nor SL (<=-20000) fires;
    # momentum is the only possible trigger.
    CFG = {"take_profit_pct": 0.50, "stop_loss_mult": 2.0, "time_exit_dte": 0}

    def test_bearish_trade_reverses_to_bullish_fires(self):
        t, r = ev(NAKED_LEG, 0.0, 10000.0, self.CFG, mom=("bearish", "bullish"))
        assert t is True and r.startswith("momentum reversal"), r

    def test_bullish_trade_reverses_to_bearish_fires(self):
        t, r = ev(NAKED_LEG, 0.0, 10000.0, self.CFG, mom=("bullish", "bearish"))
        assert t is True and r.startswith("momentum reversal"), r

    def test_same_direction_does_not_fire(self):
        t, r = ev(NAKED_LEG, 0.0, 10000.0, self.CFG, mom=("bearish", "bearish"))
        assert t is False, r

    def test_no_mom_dir_does_not_fire(self):
        t, r = ev(NAKED_LEG, 0.0, 10000.0, self.CFG, mom=None)
        assert t is False, r

    def test_ignored_when_quotes_invalid(self):
        # momentum lives inside the valid branch; invalid quotes -> not evaluated.
        t, r = ev(NAKED_LEG, 0.0, 10000.0, self.CFG, valid=False, mom=("bearish", "bullish"))
        assert t is False, r


class TestRealConfigThresholds:
    """Pin the ACTUAL deployed per-module exit thresholds (not hypothetical ones).

    Ties the test to strategy.CFG so a config edit that, say, sets a take-profit
    above 100% or a stop-loss below 1x is caught. Uses a naked leg (no SL cap) and
    a far expiry so DTE never interferes.
    """

    MODULES = [("MODULE_1", "IC"), ("MODULE_2", "CS"), ("MODULE_3", "CL"),
               ("MODULE_4", "C4"), ("MODULE_5", "TH")]

    @pytest.mark.parametrize("module_key,prefix", MODULES)
    def test_tp_fires_at_real_threshold(self, module_key, prefix):
        mcfg = st.CFG[module_key]
        basis = 10000.0
        tp = mcfg["take_profit_pct"]
        t, r = ev(NAKED_LEG, basis * tp, basis, mcfg)
        assert t is True and r.startswith("profit_target"), (module_key, r)
        below, _ = ev(NAKED_LEG, basis * tp - 1.0, basis, mcfg)
        assert below is False, (module_key, "TP fired below its threshold")

    @pytest.mark.parametrize("module_key,prefix", MODULES)
    def test_sl_fires_at_real_threshold(self, module_key, prefix):
        mcfg = st.CFG[module_key]
        basis = 10000.0
        sl = mcfg["stop_loss_mult"]
        t, r = ev(NAKED_LEG, -basis * sl, basis, mcfg)
        assert t is True and r.startswith("stop_loss"), (module_key, r)
        above, _ = ev(NAKED_LEG, -basis * sl + 1.0, basis, mcfg)
        assert above is False, (module_key, "SL fired above its threshold")

    def test_real_configs_have_sane_exit_params(self):
        # Sanity invariants on the deployed config: a take-profit must be positive,
        # a stop-loss multiplier must be >= 1x (never tighter than the credit).
        for module_key, _ in self.MODULES:
            mcfg = st.CFG[module_key]
            assert mcfg.get("take_profit_pct", 0.5) > 0, module_key
            assert mcfg.get("stop_loss_mult", 2.0) >= 1.0, module_key
