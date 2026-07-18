"""PreTradeValidator + ExecutionSequencer tests."""
import sys,os
from strategy import GrowwLiveAdapter
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st

class TestPreTradeValidator:
    def setup_method(self):
        self.ad=GrowwLiveAdapter(st.CFG);self.osm=st.OSM(st.CFG,self.ad)
        self.pt=st.PositionTracker();self.mc=st.MarginCache(st.CFG)
        self.mc.update({'clear_cash':400000,'net_fno_margin_used':500000,'collateral_used':0,'collateral_available':200000})
        self.mrc=st.MRC(st.CFG,self.pt,self.mc,self.osm,self.ad);self.rl=st.RateLimiter(st.CFG)
        self.ptv=st.PreTradeValidator(st.CFG,self.mrc,self.mc,self.rl,[])

    def test_fo_ban_rejects(self):
        ptv2=st.PreTradeValidator(st.CFG,self.mrc,self.mc,self.rl,['BANNED_SYMBOL'])
        ok,reason=ptv2.validate('BANNED_SYMBOL');assert not ok;assert reason=="FO_ban"

    def test_emergency_bypasses_halt(self):
        self.mrc.halt=True
        ok,reason=self.ptv.validate('TEST',is_emergency=True)
        assert reason in ('outside_session','ok','auction_period')

    def test_time_methods(self):
        assert self.ptv._t2s("09:15:05")==9*3600+15*60+5
        assert self.ptv._t2s("15:25:00")==15*3600+25*60


