"""PositionTracker + MarginCache tests."""
import sys,os,time
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
# Save real time functions before e2e monkey-patches them
_real_monotonic=time.monotonic;_real_time=time.time

class TestPositionTracker:
    def setup_method(self):self.pt=st.PositionTracker()

    def test_add_long_position(self):
        self.pt.add('NIFTY26MAY15000CE',65,100,st.Side.BUY,'I01')
        pos=self.pt.get_positions();assert len(pos)==1;assert pos[0]['qty']==65

    def test_current_equity_bid_ask(self):
        self.pt.add('TESTCE',65,100,st.Side.BUY,'I01')
        self.pt.add('TESTPE',65,90,st.Side.SELL,'I01')
        ba={'TESTCE':{'bid':110,'ask':112},'TESTPE':{'bid':85,'ask':87}}
        eq=self.pt.compute_current_equity(ba,st.CFG)
        assert abs(eq-1495)<10

    def test_hedge_cost_basis_lock(self):
        self.pt.add('TAILPUT',65,50,st.Side.BUY,'M5',is_long_hedge=True)
        ba={'TAILPUT':{'bid':30,'ask':32}};eq=self.pt.compute_current_equity(ba,st.CFG)
        assert abs(eq-1950)<10  # 65*30 market bid, not 65*50 cost basis


class TestMarginCache:
    def setup_method(self):
        time.monotonic=_real_monotonic;time.time=_real_time
        self.mc=st.MarginCache(st.CFG)
        self.mc.update({'clear_cash':400000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})

    def test_cash_coverage(self):assert self.mc.get_cash_coverage()==0.8

    def test_collateral_ceiling(self):assert abs(self.mc.get_collateral_ceiling()-600000)<1000

    def test_threshold_warn(self):
        self.mc.update({'clear_cash':274000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})
        assert self.mc.check_thresholds()=="warn"

    def test_threshold_flatten(self):
        self.mc.update({'clear_cash':190000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})
        assert self.mc.check_thresholds()=="flatten"

    def test_expected_debit_check(self):
        # track at 400k, no drop -> ok
        self.mc.update({'clear_cash':400000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})
        self.mc.track_expected_debit('T01',5000);r=self.mc.check_cash_drop('T01');assert r=="ok"
        # track at 400k, drop to 395k (5k down=expected) -> ok
        self.mc.track_expected_debit('T02',5000)
        self.mc.update({'clear_cash':395000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})
        r=self.mc.check_cash_drop('T02');assert r=="ok"
        # track at 395k, drop to 385k (10k down, 100% excess) -> exceeds
        self.mc.track_expected_debit('T03',5000)
        self.mc.update({'clear_cash':385000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})
        r=self.mc.check_cash_drop('T03');assert r=="exceeds"
        # track at 385k, drop to 380k (5k down=expected) -> ok (zero drop case)
        self.mc.track_expected_debit('T04',5000)
        self.mc.update({'clear_cash':380000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})
        r=self.mc.check_cash_drop('T04');assert r=="ok"

    def test_capital_allocator(self):
        ca=st.CapitalAllocator(st.CFG)
        expected=st.CFG["TOTAL_CAPITAL"]*st.CFG["MAX_DEPLOYMENT_PCT"]
        assert abs(ca.get_available()-expected)<1
        ca.request('I01',50000,90);import time;time.sleep(0.12)
        approved=ca.request('I02',30000,70);assert approved>0,f"approved={approved}"
        # Both I01 and I02 are allocated in the batch; release both
        ca.release('I01');ca.release('I02')
        assert abs(ca.get_available()-expected)<1

    def test_cb_credit_is_buy(self):
        # credit_quantity > debit_quantity means net long (received > delivered)
        cq,dq=10,0
        side=st.SD.BUY if cq>dq else(st.SD.SELL if dq>cq else st.SD.BUY)
        assert side==st.SD.BUY
        cq,dq=3,8
        side=st.SD.BUY if cq>dq else(st.SD.SELL if dq>cq else st.SD.BUY)
        assert side==st.SD.SELL
