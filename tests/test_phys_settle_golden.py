"""Leg A — known-answer tests for the physical-settlement / exercise-STT exit path.

Two distinct expiry-day hazards, both handled in TradingEngine._psx (core.py:567-639):

  1. Exercise STT: an ITM *long* held to expiry incurs 0.125% STT on its intrinsic
     value (applies to index options too). The STT gate (core.py:585) exits such
     legs early when that cost exceeds the exit fee. UNTESTED before this file.
  2. Physical delivery: ITM *stock* options near expiry get delivered into shares.
     Module4BullPutSpread.check_physical_settlement (bull_put.py:108-117) flags them;
     indices are cash-settled and never flagged.

A wrong comparison here either lets an ITM long bleed exercise STT (silent cost) or
force-exits positions that should be left alone. Each test pins both the fires and
does-not-fire side.
"""
import datetime

import pytest
from unittest.mock import MagicMock

import strategy as st
import strategy.core as core
from strategy.modules.bull_put import Module4BullPutSpread

IST = core.IST
# A FIXED "today" (no wall-clock dependency). The STT-gate tests pin core.datetime
# to this so the gate's "expiry == today" check is deterministic even if an earlier
# test in the suite left strategy.core.datetime patched to virtual time.
TODAY = datetime.date(2026, 6, 25)
TODAY_STR = "2026-06-25"


def _pin_today(monkeypatch):
    class _F(core.datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return core.datetime(2026, 6, 25, 10, 0, tzinfo=tzinfo or IST)
    monkeypatch.setitem(core.TradingEngine._psx.__globals__, "datetime", _F)


# --------------------------------------------------------------------------- #
# check_physical_settlement: the delivery-risk classifier (stocks only)
# --------------------------------------------------------------------------- #
class TestCheckPhysicalSettlement:
    CFG = st.CFG

    def test_index_never_physically_settled(self):
        # NIFTY is cash-settled: deeply ITM, on expiry day -> still not delivered.
        itm, _ = Module4BullPutSpread.check_physical_settlement(
            self.CFG, "NIFTY", 24000, 20000, TODAY_STR, TODAY, is_put=True)
        assert itm is False

    def test_stock_itm_put_near_expiry_flagged(self):
        # Stock put, spot below strike (ITM), 2 days to expiry -> delivery risk.
        exp = (TODAY + core.td(days=2)).strftime("%Y-%m-%d")
        itm, reason = Module4BullPutSpread.check_physical_settlement(
            self.CFG, "RELIANCE", 2500, 2400, exp, TODAY, is_put=True)
        assert itm is True and reason

    def test_stock_itm_call_near_expiry_flagged(self):
        exp = (TODAY + core.td(days=1)).strftime("%Y-%m-%d")
        itm, _ = Module4BullPutSpread.check_physical_settlement(
            self.CFG, "RELIANCE", 2400, 2500, exp, TODAY, is_put=False)
        assert itm is True

    def test_stock_otm_not_flagged(self):
        # Put OTM (spot above strike) -> no delivery, even on expiry day.
        itm, _ = Module4BullPutSpread.check_physical_settlement(
            self.CFG, "RELIANCE", 2400, 2500, TODAY_STR, TODAY, is_put=True)
        assert itm is False

    def test_stock_itm_but_far_from_expiry_not_flagged(self):
        # 10 days out (> 4) -> not yet in the delivery-margin window.
        exp = (TODAY + core.td(days=10)).strftime("%Y-%m-%d")
        itm, _ = Module4BullPutSpread.check_physical_settlement(
            self.CFG, "RELIANCE", 2500, 2400, exp, TODAY, is_put=True)
        assert itm is False


# --------------------------------------------------------------------------- #
# _psx STT gate: exit ITM longs on expiry day to dodge exercise STT
# --------------------------------------------------------------------------- #
def _make_engine(positions):
    """A MMock TradingEngine that records every place_order call."""
    s = MagicMock()
    s.cfg = st.CFG
    s._exiting_syms = set()
    s.rl.consume.return_value = True
    s.osm.get_open_orders.return_value = []

    def get_positions(sid=None):
        if sid:
            return [p for p in positions if p.get("strategy_id") == sid]
        return list(positions)
    s.pt.get_positions.side_effect = get_positions

    # _si(sym, pxdict) -> (underlying, strike, [expiry], index_spot)
    def si(sym, pxdict):
        meta = pxdict["_meta"][sym]
        return meta["und"], meta["strike"], [meta["expiry"]], meta["spot"]
    s._si.side_effect = si

    placed = []
    def place_order(symbol, qty, price, side, otype, rid, *a, **k):
        placed.append({"symbol": symbol, "qty": qty, "side": side, "otype": otype})
        return {"order_id": f"o_{symbol}", "status": "FILLED"}
    s.ada.place_order = place_order
    return s, placed


@pytest.mark.asyncio
class TestSTTExerciseGate:
    async def test_itm_long_on_expiry_day_is_exited(self, monkeypatch):
        _pin_today(monkeypatch)
        # Long CE 400 pts ITM, expiry today. exercise STT = 400*65*0.00125 = 32.5,
        # exit fee = brokerage(20)+10 = 30. 32.5 > 30 -> STT gate fires -> exit.
        pos = [{"symbol": "NIFTY26060224000CE", "qty": 65, "side": st.SD.BUY,
                "strategy_id": "C4_1", "avg_price": 50.0}]
        meta = {"NIFTY26060224000CE": {"und": "NIFTY", "strike": 24000,
                                       "expiry": TODAY_STR, "spot": 24400}}
        s, placed = _make_engine(pos)
        await core.TradingEngine._psx(s, {"_meta": meta}, "ST", istt=True)
        assert len(placed) == 1
        assert placed[0]["symbol"] == "NIFTY26060224000CE"
        assert placed[0]["side"] == st.SD.SELL  # exit a long by selling
        assert placed[0]["otype"] == st.OT.MARKET

    async def test_otm_long_not_exited(self, monkeypatch):
        _pin_today(monkeypatch)
        # Same leg but spot below strike -> intrinsic 0 -> STT cost 0 (not > 30);
        # NIFTY is cash-settled -> check_physical_settlement also False -> no exit.
        pos = [{"symbol": "NIFTY26060224000CE", "qty": 65, "side": st.SD.BUY,
                "strategy_id": "C4_1", "avg_price": 50.0}]
        meta = {"NIFTY26060224000CE": {"und": "NIFTY", "strike": 24000,
                                       "expiry": TODAY_STR, "spot": 23600}}
        s, placed = _make_engine(pos)
        await core.TradingEngine._psx(s, {"_meta": meta}, "ST", istt=True)
        assert placed == []

    async def test_itm_short_not_exited_by_stt_gate(self, monkeypatch):
        _pin_today(monkeypatch)
        # A SHORT does not pay exercise STT (the long holder exercises), so the STT
        # gate must not fire; NIFTY -> physical-settlement path also False -> no exit.
        pos = [{"symbol": "NIFTY26060224000CE", "qty": 65, "side": st.SD.SELL,
                "strategy_id": "C4_1", "avg_price": 50.0}]
        meta = {"NIFTY26060224000CE": {"und": "NIFTY", "strike": 24000,
                                       "expiry": TODAY_STR, "spot": 24400}}
        s, placed = _make_engine(pos)
        await core.TradingEngine._psx(s, {"_meta": meta}, "ST", istt=True)
        assert placed == []

    async def test_below_fee_threshold_not_exited(self, monkeypatch):
        _pin_today(monkeypatch)
        # Intrinsic small: 100 pts ITM -> STT = 100*65*0.00125 = 8.125 < 30 -> no exit.
        pos = [{"symbol": "NIFTY26060224000CE", "qty": 65, "side": st.SD.BUY,
                "strategy_id": "C4_1", "avg_price": 50.0}]
        meta = {"NIFTY26060224000CE": {"und": "NIFTY", "strike": 24000,
                                       "expiry": TODAY_STR, "spot": 24100}}
        s, placed = _make_engine(pos)
        await core.TradingEngine._psx(s, {"_meta": meta}, "ST", istt=True)
        assert placed == []
