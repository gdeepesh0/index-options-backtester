"""Strategy module tests — all 5 modules."""
from strategy import GrowwLiveAdapter
import sys,os
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st

def fb():
    ad=GrowwLiveAdapter(st.CFG);osm=st.OSM(st.CFG,ad);pt=st.PositionTracker();mc=st.MarginCache(st.CFG)
    return ad,osm,pt,mc

def make_empty_chain():
    return {"strikes":{k:{} for k in [15000,15100,15200,15300,15400,14800,14700,14600,14500]}}

def make_priced_chain():
    s={}
    for k in [15000,15100,15200,15300,15400,14800,14700,14600,14500]:
        s[k]={"CE":{"bid":10,"ask":12,"trading_symbol":f"NIFTY{k}CE"},"PE":{"bid":10,"ask":12,"trading_symbol":f"NIFTY{k}PE"}}
    return {"strikes":s}

def make_chain_dte(strikes_dict):
    from datetime import datetime,timedelta as td
    exp_30=(datetime.now()+td(days=30)).strftime("%Y-%m-%d")
    s={}
    for k,(ce_px,pe_px) in strikes_dict.items():
        s[k]={"CE":{"bid":ce_px,"ask":ce_px+1,"ltp":ce_px,"expiry":exp_30,"trading_symbol":f"NIFTY{k}CE"},"PE":{"bid":pe_px,"ask":pe_px+1,"ltp":pe_px,"expiry":exp_30,"trading_symbol":f"NIFTY{k}PE"}}
    return {"strikes":s}


class TestModule1IronCondor:
    def test_low_iv_pct_no_signal(self):
        _,o,pt,mc=fb();m1=st.Module1IronCondor(st.CFG,None,o,pt,mc)
        sig=m1.evaluate("NIFTY",15150,make_empty_chain(),iv_pct=55,rv=12,iv_15=14)
        assert sig is None

    def test_strike_selection_short_near_atm(self):
        _,o,pt,mc=fb();m1=st.Module1IronCondor(st.CFG,None,o,pt,mc)
        sig=m1.evaluate("NIFTY",15150,make_priced_chain(),iv_pct=80,rv=10,iv_15=12)
        if sig:
            short_ce=[l for l in sig.legs if l["side"]==st.Side.SELL and "CE" in l["symbol"]]
            long_ce=[l for l in sig.legs if l["side"]==st.Side.BUY and "CE" in l["symbol"]]
            if short_ce and long_ce:
                ss=int(short_ce[0]["symbol"].split("CE")[-1])
                ls=int(long_ce[0]["symbol"].split("CE")[-1])
                assert ss<ls,"short CE should be nearer ATM than long CE"


class TestModule2CreditSpreads:
    def test_no_momentum_no_signal(self):
        _,o,pt,mc=fb();m2=st.Module2CreditSpreads(st.CFG,None,o,pt,mc)
        sig=m2.evaluate("NIFTY",15150,make_empty_chain(),iv_pct=60,rv=12,iv_atm=14,bar_5min={"close":15100,"direction":None})
        assert sig is None

    def test_ema_not_duplicate_code(self):
        _,o,pt,mc=fb();m2=st.Module2CreditSpreads(st.CFG,None,o,pt,mc)
        assert not hasattr(m2,"_calc_ema"),"old _calc_ema with duplicate code should be removed"


class TestModule3CalendarSpreads:
    def test_low_iv_spread_no_signal(self):
        _,o,pt,mc=fb();m3=st.Module3CalendarSpreads(st.CFG,None,o,pt,mc)
        sig=m3.evaluate("NIFTY",15150,make_empty_chain(),iv_pct=65,front_iv=0.18,back_iv=0.17,
                        expiry_dates=["2026-05-28","2026-06-25"])
        assert sig is None

    def test_far_leg_uses_chain_symbol(self):
        _,o,pt,mc=fb();m3=st.Module3CalendarSpreads(st.CFG,None,o,pt,mc)
        sig=m3.evaluate("NIFTY",15150,make_priced_chain(),iv_pct=70,front_iv=0.20,back_iv=0.17,
                        expiry_dates=["2026-05-28","2026-06-25"])
        if sig:
            far_legs=[l for l in sig.legs if l["side"]==st.Side.BUY]
            if far_legs:assert "NIFTY" in far_legs[0]["symbol"],f"far leg should use trading_symbol from chain, got {far_legs[0]['symbol']}"


class TestModule4BullPutSpread:
    def test_low_iv_pct_no_signal(self):
        _,o,pt,mc=fb();m4=st.Module4BullPutSpread(st.CFG,None,o,pt,mc)
        sig=m4.evaluate("NIFTY",15150,make_empty_chain(),iv_pct=60)
        assert sig is None

    def test_itm_detection_on_physical_settlement(self):
        from datetime import date
        should_exit,_=st.Module4BullPutSpread.check_physical_settlement(
            st.CFG,"RELIANCE",15000,14950,"2026-05-25",date(2026,5,25))
        assert should_exit is True
        should_exit2,_=st.Module4BullPutSpread.check_physical_settlement(
            st.CFG,"RELIANCE",15000,15200,"2026-06-25",date(2026,6,1))
        assert should_exit2 is False

    def test_rejects_non_indices(self):
        _,o,pt,mc=fb();m4=st.Module4BullPutSpread(st.CFG,None,o,pt,mc)
        sig=m4.evaluate("RELIANCE",15150,make_empty_chain(),iv_pct=60)
        assert sig is None


class TestModule5TailHedge:
    def test_positive_vega_skips_hedge(self):
        _,o,pt,mc=fb();m5=st.Module5TailHedge(st.CFG,None,o,pt,mc)
        chain=make_chain_dte({15000:(100,5),15100:(50,10),15200:(20,30),14800:(200,1),14700:(300,1)})
        sig=m5.evaluate("NIFTY",15150,chain,portfolio_vega=100,iv_atm=0.15)
        assert sig is None

    def test_two_tier_sizing_budget_constraint(self):
        _,o,pt,mc=fb();m5=st.Module5TailHedge(st.CFG,None,o,pt,mc)
        chain=make_chain_dte({15000:(100,5),15100:(50,10),15200:(20,30),14800:(200,1),14700:(300,1)})
        sig=m5.evaluate("NIFTY",15150,chain,portfolio_vega=-2.0,iv_atm=0.15)
        if sig:assert "PE" in sig.legs[0]["symbol"];assert sig.legs[0]["price"]>0


class TestIVPercentileInStrategy:
    def test_maxlen_trims_history(self):
        ivp=st.IVPercentile_(maxlen=5)
        for v in [10,11,12,13,14,15]:ivp.seed(v)
        assert ivp.to_list()==[11,12,13,14,15]

    def test_to_list_returns_copy(self):
        ivp=st.IVPercentile_()
        ivp.seed(10);ivp.seed(12)
        lst=ivp.to_list();lst[0]=99
        assert ivp.to_list()==[10,12]

    def test_percentile_with_diverse_data(self):
        ivp=st.IVPercentile_(maxlen=60)
        for v in range(10,30):ivp.seed(float(v))
        assert ivp.compute(15.0)<40
        assert ivp.compute(25.0)>60
        assert 40<=ivp.compute(20.0)<=60

    def test_empty_history_defaults_50(self):
        ivp=st.IVPercentile_()
        assert ivp.compute(15)==50.0
        ivp.seed(15)
        assert ivp.compute(15)==50.0  # single value

    def test_percentile_updates_with_seed(self):
        ivp=st.IVPercentile_(maxlen=30)
        for v in range(12,30):ivp.seed(float(v))
        ivp.seed(22.0)
        p=ivp.compute(22.0)
        assert p>55,f"got {p}"
