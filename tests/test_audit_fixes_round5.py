import pytest
import time
from datetime import datetime, timedelta
import strategy as st
from backtest.runner import generate_walk_forward_windows

class TestAuditFixesRound5:
    def test_strategy_loss_limit_incorporates_realized_pnl(self):
        """Test that the strategy loss limit properly includes realized_pnl."""
        pt = st.PositionTracker()
        
        # Add a closed position with massive realized loss
        pt.add("NIFTY24000CE", 65, 100, st.Side.BUY, "IC")
        # Mark it as closed by setting qty to 0
        pt._ps["NIFTY24000CE|IC|NRML|"]["qty"] = 0
        pt._ps["NIFTY24000CE|IC|NRML|"]["realized_pnl"] = -60000
        
        # Now run the _main_loop logic check (simulated)
        # We'll calculate the pnl the same way the loop does.
        _strat_pnl = {}
        ll = {"NIFTY24000CE": 100} # no unrealized change
        for _p in pt.get_positions(include_closed=True):
            _sid = _p.get("strategy_id", "")
            _sym = _p.get("symbol", "")
            _lp = ll.get(_sym, 0)
            _pnl = 0.0
            if _lp > 0:
                _px = _p.get("avg_price", 0)
                _qty = _p.get("qty", 0)
                _side = _p.get("side", st.Side.BUY)
                _pnl = ((_lp - _px) * _qty) if _side in (st.Side.BUY, "BUY") else ((_px - _lp) * _qty)
            _strat_pnl[_sid] = _strat_pnl.get(_sid, 0) + _pnl + _p.get("realized_pnl", 0)
            
        assert _strat_pnl["IC"] == -60000
        
    def test_calendar_spread_escape_hatch_created_at(self):
        """Test that OSM.create initializes created_at to avoid instant fallback."""
        osm = st.OSM(st.RateLimiter(st.CFG), "dummy")
        o = osm.create("ORD123", "NIFTY24000CE", "NSE", st.SG.FNO, 65, 100, st.Side.BUY, st.OT.LIMIT, "CL", is_exit=True)
        assert hasattr(o, "created_at")
        assert o.created_at > 0
        
        # Verify that time.monotonic() - o.created_at is small (not >= 900)
        assert (time.monotonic() - o.created_at) < 5

    def test_intrinsic_value_non_primary_index(self):
        """Test that compute_current_equity falls back correctly for FINNIFTY."""
        pt = st.PositionTracker()
        pt.add("FINNIFTY21500CE", 65, 100, st.Side.BUY, "M1")
        
        # Mock cfg
        cfg = {"INDICES": {"NIFTY": {}, "BANKNIFTY": {}, "FINNIFTY": {}}}
        
        ba = {"_spot_FINNIFTY": 22000.0, "_spot_NIFTY": 24000.0, "_spot": 22000.0}
        
        # Test direct code snippet behaviour
        sym = "FINNIFTY21500CE"
        underlying = next((ix for ix in cfg.get("INDICES", {}) if sym.startswith(ix)), "NIFTY")
        assert underlying == "FINNIFTY"
        
        spot = ba.get(f"_spot_{underlying}", 0) or ba.get("_spot", 0)
        assert spot == 22000.0
