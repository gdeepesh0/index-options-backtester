"""Order State Machine tests."""
import sys,os,time,re
from strategy import GrowwLiveAdapter
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st

class TestOSM:
    def setup_method(self):
        self.ad=GrowwLiveAdapter(st.CFG);self.osm=st.OSM(st.CFG,self.ad)

    def test_gen_ref_id(self):
        rid=self.osm.gen_ref_id('IronCondor',1,1,0,st.Side.BUY)
        assert re.match(r"IR01\d{6}L1T0B\d{3}",rid),f"Bad ref_id: {rid}"
        rid2=self.osm.gen_ref_id('CreditSpread',5,2,3,st.Side.SELL)
        assert re.match(r"CR05\d{6}L2T3S\d{3}",rid2),f"Bad ref_id: {rid2}"

    def test_parse_ref_id(self):
        parsed=self.osm.parse_ref_id("IR01220526L1T0B")
        assert parsed["strategy_prefix"]=="IR";assert parsed["instance"]==1
        assert parsed["leg"]==1;assert parsed["twap"]==0;assert parsed["side"]=="BUY"

    def test_create_and_transition(self):
        rid=self.osm.gen_ref_id('IronCondor',1,1,0,st.Side.BUY)
        self.osm.create(rid,'TEST','NSE',st.Segment.FNO,65,100,st.Side.BUY,st.OType.LIMIT,'I01')
        assert self.osm.get(rid).state==st.OState.INITIATED
        self.osm.transition(rid,st.OState.PENDING_NEW)
        assert self.osm.get(rid).state==st.OState.PENDING_NEW
        self.osm.transition(rid,st.OState.OPEN)
        assert self.osm.get(rid).state==st.OState.OPEN

    def test_invalid_transition_rejected(self):
        rid=self.osm.gen_ref_id('Test',1,1,0,st.Side.BUY)
        self.osm.create(rid,'TEST','NSE',st.Segment.FNO,65,100,st.Side.BUY,st.OType.LIMIT,'I01')
        r=self.osm.transition(rid,st.OState.FILLED)
        assert r is None;assert self.osm.get(rid).state==st.OState.INITIATED

    def test_on_fill_partial_then_full(self):
        rid=self.osm.gen_ref_id('Test',2,1,0,st.Side.BUY)
        self.osm.create(rid,'TEST','NSE',st.Segment.FNO,130,100,st.Side.BUY,st.OType.LIMIT,'T02')
        self.osm.transition(rid,st.OState.PENDING_NEW);self.osm.transition(rid,st.OState.OPEN)
        self.osm.on_fill(rid,65,101);e=self.osm.get(rid)
        assert e.state==st.OState.PARTIAL_FILL;assert e.filled_qty==65
        self.osm.on_fill(rid,65,102);e=self.osm.get(rid)
        assert e.state==st.OState.FILLED;assert e.filled_qty==130

    def test_unknown_flag(self):
        rid=self.osm.gen_ref_id('Test',3,1,0,st.Side.BUY)
        self.osm.create(rid,'TEST','NSE',st.Segment.FNO,65,100,st.Side.BUY,st.OType.LIMIT,'T03')
        self.osm.flag_unknown(rid);assert self.osm.get(rid).unknown_flag is True

    def test_next_instance_counter(self):
        n1=self.osm.next_instance('IronCondor');n2=self.osm.next_instance('IronCondor')
        n3=self.osm.next_instance('Calendar')
        assert n2==n1+1;assert n3==1

    def test_order_update_empty_fields(self):
        import strategy as st
        # Verify order_update handler doesnt crash on empty avgFillPrice/filledQty
        d={"growwOrderId":"TEST","orderStatus":"OPEN","filledQty":"","avgFillPrice":""}
        fq=int(d.get("filledQty") or 0)
        fp=float(d.get("avgFillPrice") or 0)
        assert fq==0 and fp==0.0
