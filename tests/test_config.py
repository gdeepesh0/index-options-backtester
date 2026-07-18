"""Config tests — CFG structure, enums, dataclasses."""
import sys,os
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st

class TestCFG:
    def test_cfg_has_required_sections(self):
        required=["BROKER_CREDENTIALS","TOTAL_CAPITAL",
                  "INDICES","MODULE_1","MODULE_2","MODULE_3","MODULE_4","MODULE_5",
                  "COST_MODEL","RISK_LIMITS","OTR_PARAMS","TWAP_PARAMS","RATE_LIMITS",
                  "LOGGING","NSE_HOLIDAYS_2026","DELIVERY_MARGIN_SCHEDULE","FREEZE_LIMITS",
                  "FO_BAN_LIST"]
        for k in required: assert k in st.CFG,f"Missing CFG key: {k}"

    def test_indices_have_lot_and_expiry(self):
        for name,idx in st.CFG["INDICES"].items():
            assert "lot" in idx and "expiry_rule" in idx and "modules" in idx

    def test_rate_limits_use_250_per_min(self):
        assert st.CFG["RATE_LIMITS"]["orders_per_min"]==250

    def test_freeze_limits_present(self):
        for idx in st.CFG["INDICES"]:
            assert idx in st.CFG["FREEZE_LIMITS"],f"Missing freeze limit for {idx}"


    def test_total_capital_1000000(self):
        assert st.CFG["TOTAL_CAPITAL"]==150000

    def test_max_position_size(self):
        m1=st.CFG.get("MODULE_1",{})
        assert m1.get("max_risk_pct")==0.03

    def test_tail_hedge_budget_cap(self):
        # convexity-core M5: 2.5% monthly premium budget, split across legs by budget_divisor
        m5=st.CFG.get("MODULE_5",{})
        assert m5.get("cost_cap_monthly")==0.025
        assert m5.get("budget_divisor")==1.0

class TestEnums:
    def test_ostate_values(self):
        assert st.OState.INITIATED.value==1;assert st.OState.FILLED.value==6
    def test_side_values(self):
        assert st.Side.BUY!=st.Side.SELL


class TestDataclasses:
    def test_quote_defaults(self):
        q=st.Quote(bid=10.5,ask=10.6,ltp=10.55,volume=1000,oi=5000)
        assert q.iv==0;assert q.bid==10.5
    def test_osmentry_defaults(self):
        e=st.OSMEntry(ref_id="test",symbol="NIFTY",exchange="NSE",seg=st.Segment.FNO,qty=65)
        assert e.state==st.OState.INITIATED;assert e.filled_qty==0;assert e.is_exit is False
    def test_signal_fields(self):
        s=st.StrategySignal(strategy_id="I01",module=1,underlying="NIFTY",legs=[])
        assert s.opportunity_score==0;assert s.capital_required==0
