"""Composite (trading_symbol, expiry) keying — de-conflation regression tests.

merged.parquet's `trading_symbol` is EXPIRY-LESS, so one string (e.g. NIFTY25450PE)
maps to 30+ expiries. Before the fix the runner keyed instrument identity on
trading_symbol ALONE, conflating all expiries of a strike into one instrument —
corrupting netting (calendar legs cancelled to zero), marking (a back-chain quote was
silently dropped), and equity (same-strike multi-expiry legs marked at ONE quote).

The fix keys PositionTracker._ps (pipe string + 4th expiry segment),
MatchingEngine._positions (tuple), and bid_ask (tuple) on the composite. These tests
pin the de-conflated behavior; each docstring notes the PRE-FIX (buggy) result.
"""
import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st

SYM = "NIFTY25450PE"
EXP_A = "2026-01-29"
EXP_B = "2026-02-26"


class TestPositionTrackerCompositeKey:
    def setup_method(self):
        self.pt = st.PositionTracker()

    def test_two_expiries_same_symbol_are_distinct(self):
        # PRE-FIX: pt._ps has ONE conflated entry; get_positions returns 1.
        self.pt.add(SYM, 65, 100, st.SD.BUY, "IC", expiry=EXP_A)
        self.pt.add(SYM, 65, 120, st.SD.BUY, "IC", expiry=EXP_B)
        assert len(self.pt._ps) == 2, self.pt._ps
        pos = self.pt.get_positions()
        assert len(pos) == 2
        expiries = {p["expiry"] for p in pos}
        assert expiries == {EXP_A, EXP_B}
        # symbol reconstruction stays bare (k.split('|')[0])
        assert all(p["symbol"] == SYM for p in pos)

    def test_calendar_legs_do_not_net_to_zero(self):
        # The calendar pattern: SELL near-expiry, BUY far-expiry, SAME trading_symbol.
        # PRE-FIX: these net to ~0 under the conflated key (the legs vanish).
        self.pt.add(SYM, 65, 100, st.SD.SELL, "CL", expiry=EXP_A)
        self.pt.add(SYM, 65, 130, st.SD.BUY, "CL", expiry=EXP_B)
        pos = self.pt.get_positions()
        assert len(pos) == 2
        by_exp = {p["expiry"]: p for p in pos}
        assert by_exp[EXP_A]["side"] == st.SD.SELL and by_exp[EXP_A]["qty"] == 65
        assert by_exp[EXP_B]["side"] == st.SD.BUY and by_exp[EXP_B]["qty"] == 65

    def test_same_expiry_still_nets(self):
        # Within ONE expiry bucket, opposing legs net exactly as before.
        self.pt.add(SYM, 65, 100, st.SD.SELL, "IC", expiry=EXP_A)
        self.pt.add(SYM, 65, 110, st.SD.BUY, "IC", expiry=EXP_A)
        pos = self.pt.get_positions()
        assert pos == [] or all(p["qty"] == 0 for p in pos)

    def test_equity_marks_each_expiry_at_own_quote(self):
        # Two same-strike different-expiry SHORTS marked at their OWN ask.
        # PRE-FIX: one quote overwrote the other -> equity ~= 2x one quote (wrong).
        self.pt.add(SYM, 65, 100, st.SD.SELL, "IC", expiry=EXP_A)
        self.pt.add(SYM, 65, 100, st.SD.SELL, "IC", expiry=EXP_B)
        # spot ABOVE strike (25450) keeps the PE OTM so the intrinsic floor is 0
        # and each leg marks at its OWN ask (50 vs 80), not a shared/intrinsic value.
        ba = {
            (SYM, EXP_A): {"bid": 49, "ask": 50},
            (SYM, EXP_B): {"bid": 79, "ask": 80},
            "_spot": 26000.0, "_spot_NIFTY": 26000.0,
        }
        eq = self.pt.compute_current_equity(ba, st.CFG, cash=1_000_000)
        # short liability = -(65*50) - (65*80) = -8450
        assert abs(eq - (1_000_000 - 65 * 50 - 65 * 80)) < 1.0, eq

    def test_bare_string_quote_fallback_still_works(self):
        # Rollout-safety: a legacy bare-string quote is still honoured.
        self.pt.add(SYM, 65, 100, st.SD.SELL, "IC", expiry=EXP_A)
        ba = {SYM: {"bid": 49, "ask": 50}, "_spot": 26000.0, "_spot_NIFTY": 26000.0}
        eq = self.pt.compute_current_equity(ba, st.CFG, cash=1_000_000)
        assert abs(eq - (1_000_000 - 65 * 50)) < 1.0, eq


class TestMatchingEngineCompositeKey:
    def _engine(self):
        from backtest.runner import MatchingEngine, set_virtual_time
        from datetime import datetime, timezone, timedelta
        IST = timezone(timedelta(hours=5, minutes=30))
        set_virtual_time(datetime(2026, 1, 5, 10, 0, 0, tzinfo=IST))
        me = MatchingEngine(total_capital=5_000_000)
        me.fill_probability = 1.0
        me.absorb_limit_lots = (1000, 1000)
        me.set_cost_model({})
        return me

    def test_netting_separates_expiries(self):
        import random
        random.seed(0)
        me = self._engine()
        # SELL of (SYM, EXP_A) and BUY of (SYM, EXP_B) — PRE-FIX nets to ~0.
        me.place_order(SYM, 65, 50.0, "SELL", "LIMIT", "r1", expiry=EXP_A)
        me.place_order(SYM, 65, 60.0, "BUY", "LIMIT", "r2", expiry=EXP_B)
        ba = {
            (SYM, EXP_A): {"bid": 50, "ask": 51, "ltp": 50.5, "iv": 15.0},
            (SYM, EXP_B): {"bid": 59, "ask": 60, "ltp": 59.5, "iv": 15.0},
            "_spot": 26000.0, "_spot_NIFTY": 26000.0,
        }
        me.tick(ba)
        keys = list(me._positions.keys())
        assert (SYM, EXP_A) in me._positions, keys
        assert (SYM, EXP_B) in me._positions, keys
        assert me._positions[(SYM, EXP_A)]["side"] == "SELL"
        assert me._positions[(SYM, EXP_B)]["side"] == "BUY"
        assert me._positions[(SYM, EXP_A)]["quantity"] == 65
        assert me._positions[(SYM, EXP_B)]["quantity"] == 65

    def test_get_positions_emits_expiry(self):
        import random
        random.seed(0)
        me = self._engine()
        me.place_order(SYM, 65, 50.0, "SELL", "LIMIT", "r1", expiry=EXP_A)
        me.tick({(SYM, EXP_A): {"bid": 50, "ask": 51, "ltp": 50.5, "iv": 15.0},
                 "_spot": 26000.0, "_spot_NIFTY": 26000.0})
        emit = me.get_positions()["positions"]
        assert len(emit) == 1
        assert emit[0]["trading_symbol"] == SYM
        assert emit[0]["expiry"] == EXP_A

    def test_margin_ffi_tolerates_tuple_keys(self):
        # The Rust FFI must read instrument from value['symbol'], NOT the tuple key.
        import random
        random.seed(0)
        me = self._engine()
        me.place_order(SYM, 65, 50.0, "SELL", "LIMIT", "r1", expiry=EXP_A)
        me.tick({(SYM, EXP_A): {"bid": 50, "ask": 51, "ltp": 50.5, "iv": 15.0},
                 "_spot": 26000.0, "_spot_NIFTY": 26000.0})
        # Must not raise an extract panic; must return a positive SPAN for a short.
        margin = me.recalculate_total_margin()
        assert margin > 0, margin

    def test_get_equity_marks_each_expiry(self):
        import random
        random.seed(0)
        me = self._engine()
        # MARKET orders always fill (removes the resting-limit fill-probability
        # variance); the point under test is that get_equity marks EACH expiry's
        # position at its OWN (sym,expiry) quote, not that one quote overwrites both.
        me.place_order(SYM, 65, 0.0, "SELL", "MARKET", "r1", expiry=EXP_A)
        me.place_order(SYM, 65, 0.0, "SELL", "MARKET", "r2", expiry=EXP_B)
        ba = {
            (SYM, EXP_A): {"bid": 49, "ask": 50, "ltp": 49.5, "iv": 15.0},
            (SYM, EXP_B): {"bid": 79, "ask": 80, "ltp": 79.5, "iv": 15.0},
            "_spot": 26000.0, "_spot_NIFTY": 26000.0,
        }
        me.tick(ba)
        # Both expiries must be present as DISTINCT shorts.
        assert (SYM, EXP_A) in me._positions and (SYM, EXP_B) in me._positions
        cash_after = me._cash  # both sells credited premium
        eq = me.get_equity(ba)
        # equity = cash - short_liability(EXP_A @ ask 50) - short_liability(EXP_B @ ask 80)
        assert abs(eq - (cash_after - 65 * 50 - 65 * 80)) < 1.0, (eq, cash_after)
