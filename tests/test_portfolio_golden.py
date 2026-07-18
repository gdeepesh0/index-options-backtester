"""Workstream B: spec-driven tests for the PORTFOLIO/CAPITAL surface.

Catches inverted capital accounting (allocate that frees instead of consumes,
release that consumes, over-allocation beyond the pool) and PnL sign errors in
the position tracker (a long that "profits" when price falls, a short marked
with the wrong sign). Expected behaviour is derived from intent, not the code.
"""
import copy, sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
from strategy.risk import CapitalAllocator

BUY, SELL = st.Side.BUY, st.Side.SELL


def _cfg(**kw):
    c = copy.deepcopy(st.CFG)
    c.update(kw)
    return c


class TestCapitalAllocator:
    def _ca(self):
        # pool = TOTAL_CAPITAL * MAX_DEPLOYMENT_PCT = 1,000,000 * 0.5 = 500,000
        cfg = _cfg(TOTAL_CAPITAL=1_000_000, MAX_DEPLOYMENT_PCT=0.5)
        return CapitalAllocator(cfg)

    def test_pool_and_allocation_reduce_available(self):
        ca = self._ca()
        assert ca.dynamic_pool == 500_000
        assert ca.get_available() == 500_000
        approved = ca.request("IC", 100_000, 50)
        assert approved == 100_000
        assert ca.get_allocated("IC") == 100_000
        # allocating must REDUCE available, never increase it
        assert ca.get_available() == 400_000

    def test_partial_fill_caps_at_available(self):
        ca = self._ca()
        ca.request("IC", 100_000, 50)            # 400k left
        approved = ca.request("CS", 450_000, 50)  # only 400k available
        assert approved == 400_000, "must not over-allocate beyond the pool"
        assert ca.get_available() == 0

    def test_exhausted_pool_rejects(self):
        ca = self._ca()
        ca.request("IC", 500_000, 50)
        assert ca.get_available() == 0
        assert ca.request("CS", 50_000, 50) == 0  # nothing left -> 0

    def test_release_returns_capital(self):
        ca = self._ca()
        ca.request("IC", 200_000, 50)
        assert ca.get_available() == 300_000
        ca.release("IC", 50_000)                  # partial release
        assert ca.get_allocated("IC") == 150_000
        assert ca.get_available() == 350_000, "release must FREE capital"
        ca.release("IC")                          # full release
        assert ca.get_allocated("IC") == 0
        assert ca.get_available() == 500_000


class TestPositionTrackerPnLSigns:
    """The single most dangerous inversion: realized-PnL sign on close."""

    def _pt_realized(self, sid="IC"):
        pt = st.PositionTracker()
        return pt

    def test_long_closed_higher_is_profit(self):
        pt = st.PositionTracker()
        pt.add("NIFTY20000CE", 65, 100.0, BUY, "IC")
        pt.add("NIFTY20000CE", 65, 120.0, SELL, "IC")  # sell to close the long
        pos = pt.get_positions("IC", include_closed=True)
        realized = sum(p["realized_pnl"] for p in pos)
        assert abs(realized - (120 - 100) * 65) < 1e-6  # +1300

    def test_long_closed_lower_is_loss(self):
        pt = st.PositionTracker()
        pt.add("NIFTY20000CE", 65, 100.0, BUY, "IC")
        pt.add("NIFTY20000CE", 65, 80.0, SELL, "IC")
        realized = sum(p["realized_pnl"] for p in pt.get_positions("IC", include_closed=True))
        assert abs(realized - (80 - 100) * 65) < 1e-6  # -1300

    def test_short_closed_lower_is_profit(self):
        pt = st.PositionTracker()
        pt.add("NIFTY20000CE", 65, 100.0, SELL, "IC")   # open short @100
        pt.add("NIFTY20000CE", 65, 80.0, BUY, "IC")     # buy back @80
        realized = sum(p["realized_pnl"] for p in pt.get_positions("IC", include_closed=True))
        assert abs(realized - (100 - 80) * 65) < 1e-6   # +1300 (short profits when it falls)

    def test_short_closed_higher_is_loss(self):
        pt = st.PositionTracker()
        pt.add("NIFTY20000CE", 65, 100.0, SELL, "IC")
        pt.add("NIFTY20000CE", 65, 130.0, BUY, "IC")
        realized = sum(p["realized_pnl"] for p in pt.get_positions("IC", include_closed=True))
        assert abs(realized - (100 - 130) * 65) < 1e-6  # -1950


class TestMarkToMarketEquity:
    """compute_current_equity = cash + long_value - short_liability."""

    def test_long_adds_short_subtracts(self):
        cfg = _cfg()
        pt = st.PositionTracker()
        pt.add("NIFTY20000CE", 65, 100.0, BUY, "IC")    # long, marked at bid
        pt.add("NIFTY21000CE", 65, 100.0, SELL, "CS")   # short, marked at ask
        ba = {"NIFTY20000CE": {"bid": 110, "ask": 112},
              "NIFTY21000CE": {"bid": 88, "ask": 90}}
        eq = pt.compute_current_equity(ba, cfg, cash=500000)
        # long marks to bid (+65*110), short marks to ask (-65*90)
        assert abs(eq - (500000 + 65 * 110 - 65 * 90)) < 1e-6

    def test_short_liability_grows_when_price_rises(self):
        cfg = _cfg()
        pt = st.PositionTracker()
        pt.add("NIFTY21000CE", 65, 100.0, SELL, "CS")
        low = pt.compute_current_equity({"NIFTY21000CE": {"bid": 48, "ask": 50}}, cfg, cash=500000)
        pt2 = st.PositionTracker()
        pt2.add("NIFTY21000CE", 65, 100.0, SELL, "CS")
        high = pt2.compute_current_equity({"NIFTY21000CE": {"bid": 148, "ask": 150}}, cfg, cash=500000)
        assert high < low, "a short's equity must FALL as the option price rises"
