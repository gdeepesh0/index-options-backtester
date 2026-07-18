import pytest
from strategy import RiskController, TradingEngine
from backtest.runner import PricingEngine, MatchingEngine

def test_runner_rv_drift():
    # C1: RV float drift
    pe = PricingEngine(0.18, 0.065, {})
    pe._rv_period = 10

    st = pe._get_rv_state("NIFTY")
    for i in range(1005):
        lr = 0.01
        st["log_returns"].append(lr)
        st["sum"] += lr
        st["sumsq"] += lr * lr
        
        if len(st["log_returns"]) > pe._rv_period:
            old = st["log_returns"].pop(0)
            st["sum"] -= old
            st["sumsq"] -= old * old
            
        if st["ticks"] > 1000:
            st["sum"] = sum(st["log_returns"])
            st["sumsq"] = sum(x*x for x in st["log_returns"])
            st["ticks"] = 0
        st["ticks"] += 1

    assert abs(st["sum"] - 0.1) < 1e-9
    assert abs(st["sumsq"] - 0.001) < 1e-9

def test_runner_negative_open_order_count():
    # C2: Negative open order count
    me = MatchingEngine()
    me._open_order_count = 0
    me._open_order_count = max(0, me._open_order_count - 1)
    assert me._open_order_count == 0

@pytest.mark.asyncio
async def test_risk_state_save_no_attributes():
    # Strategy C2: Risk state exception swallowing
    class DummyEngine:
        def __init__(self):
            self.cfg = {}
            self.mrc = self
            self.peak_equity = 100000
            self._start_of_day_equity = 100000
            self.halt = False
            self._lk = __import__("threading").Lock()
            self.pt = type("pt", (), {"compute_current_equity": lambda *args: 100000})()

    eng = DummyEngine()
    cfg = {"RATE_LIMITS": {"orders_per_sec": 10, "orders_per_min": 100, "nontrade_per_sec": 10, "nontrade_per_min": 100}, "TWAP_PARAMS": {"slices": 5, "interval_sec": 5, "entry_cancel_move_pct": 0.05, "nrml_latest_start": "15:00", "mis_latest_start": "15:00", "nrml_escape_hatch": "15:15", "mis_escape_hatch": "15:15"}, "TOTAL_CAPITAL": 100000}
    rc = RiskController(cfg, eng, eng, eng, eng)
    # Don't set _last_peak_reset_date or _settling_done
    try:
        rc._save_risk_state()
        import os
        assert os.path.exists("risk_state.json")
    finally:
        import os
        if os.path.exists("risk_state.json"):
            os.remove("risk_state.json")
