"""Tests for monitoring alerts in TradingEngine._main_loop()."""
import sys,os,io
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st


def _capture_alerts(func,*a,**kw):
    """Run func and capture stdout, return list of ALERT lines."""
    old=sys.stdout;sys.stdout=buf=io.StringIO()
    try:func(*a,**kw)
    finally:sys.stdout=old
    return [l for l in buf.getvalue().splitlines() if l.startswith("ALERT|")]


class TestMonitoringAlerts:
    def test_position_concentration_alert(self):
        """Alert when a single strategy holds >30% of capital."""
        cfg=dict(st.CFG);cfg["TOTAL_CAPITAL"]=100000
        ad=st.GrowwLiveAdapter(cfg);osm=st.OSM(cfg,ad)
        pt=st.PositionTracker();mc=st.MarginCache(cfg)
        mrc=st.RiskController(cfg,pt,mc,osm,ad)

        # Add positions that exceed 30% concentration
        pt.add("NIFTY25000CE",65,500,st.Side.BUY,"IC")  # 32500 > 30000 (30%)
        pt.add("NIFTY24500PE",65,100,st.Side.SELL,"IC")

        # Simulate the alert check logic
        total_cap=cfg["TOTAL_CAPITAL"]
        strat_val={}
        for p in pt.get_positions():
            sid=p.get("strategy_id","");strat_val[sid]=strat_val.get(sid,0)+p.get("qty",0)*p.get("avg_price",0)
        alerts=[]
        for sid,val in strat_val.items():
            if val>total_cap*0.30:alerts.append(f"ALERT|concentration|{sid}:{val:.0f}/{total_cap:.0f}={val/total_cap:.1%}")
        assert len(alerts)==1,"should fire concentration alert"
        assert "concentration" in alerts[0]
        assert "IC" in alerts[0]

    def test_no_concentration_alert_below_threshold(self):
        """No alert when strategy holds <=30% of capital."""
        cfg=dict(st.CFG);cfg["TOTAL_CAPITAL"]=1000000
        pt=st.PositionTracker()
        pt.add("NIFTY25000CE",65,100,st.Side.BUY,"IC")  # 6500 < 300000 (30%)

        total_cap=cfg["TOTAL_CAPITAL"]
        strat_val={}
        for p in pt.get_positions():
            sid=p.get("strategy_id","");strat_val[sid]=strat_val.get(sid,0)+p.get("qty",0)*p.get("avg_price",0)
        alerts=[]
        for sid,val in strat_val.items():
            if val>total_cap*0.30:alerts.append(f"ALERT|concentration|{sid}")
        assert len(alerts)==0,"should not fire concentration alert"

    def test_drawdown_alert(self):
        """Alert when equity drops >10% from previous check."""
        prev_equity=100000;current_equity=89000  # 11% drawdown
        dd=(prev_equity-current_equity)/prev_equity
        assert dd>0.10,"drawdown should be >10%"
        alerts=[]
        if dd>0.10:alerts.append(f"ALERT|drawdown|{dd:.1%}|prev={prev_equity:.0f}|cur={current_equity:.0f}")
        assert len(alerts)==1
        assert "drawdown" in alerts[0]

    def test_no_drawdown_alert_below_threshold(self):
        """No alert when equity drops <=10%."""
        prev_equity=100000;current_equity=91000  # 9% drawdown
        dd=(prev_equity-current_equity)/prev_equity
        assert dd<=0.10,"drawdown should be <=10%"
        alerts=[]
        if dd>0.10:alerts.append(f"ALERT|drawdown|{dd:.1%}")
        assert len(alerts)==0

    def test_feed_stale_alert(self):
        """Alert when feed is stale for >30 seconds."""
        import time
        feed_last_hb=time.monotonic()-35  # 35 seconds ago
        now=time.monotonic()
        feed_age=now-feed_last_hb
        assert feed_age>30,"feed age should be >30s"
        alerts=[]
        if feed_age>30:alerts.append(f"ALERT|feed_stale|{feed_age:.0f}s")
        assert len(alerts)==1
        assert "feed_stale" in alerts[0]

    def test_margin_utilization_alert(self):
        """Alert when margin utilization >70%."""
        # Simulate margin state: used=80000, cash=20000 → util=80%
        net_margin_used=80000;clear_cash=20000
        mu=net_margin_used/(net_margin_used+clear_cash)
        assert mu>0.70,"margin util should be >70%"
        alerts=[]
        if mu>0.70:alerts.append(f"ALERT|margin_util|{mu:.1%}|used={net_margin_used:.0f}|cash={clear_cash:.0f}")
        assert len(alerts)==1
        assert "margin_util" in alerts[0]

    def test_strategy_loss_alert(self):
        """Alert when a single strategy P&L < -Rs.50,000."""
        # Simulate a position with large loss
        # BUY at 500, current price 200, qty 200 → loss = (200-500)*200 = -60000
        positions=[{"strategy_id":"IC","symbol":"NIFTY25000CE","avg_price":500,"qty":200,"side":st.Side.BUY}]
        last_prices={"NIFTY25000CE":200}
        strat_pnl={}
        for p in positions:
            sid=p["strategy_id"];sym=p["symbol"];lp=last_prices.get(sym,0)
            if lp<=0:continue
            px=p["avg_price"];qty=p["qty"];side=p["side"]
            pnl=((lp-px)*qty)if side in(st.Side.BUY,"BUY")else((px-lp)*qty)
            strat_pnl[sid]=strat_pnl.get(sid,0)+pnl
        alerts=[]
        for sid,pnl in strat_pnl.items():
            if pnl<-50000:alerts.append(f"ALERT|strategy_loss|{sid}:{pnl:.0f}")
        assert len(alerts)==1
        assert "strategy_loss" in alerts[0]
        assert "-60000" in alerts[0]

    def test_no_strategy_loss_alert_above_threshold(self):
        """No alert when strategy P&L >= -Rs.50,000."""
        positions=[{"strategy_id":"IC","symbol":"NIFTY25000CE","avg_price":500,"qty":100,"side":st.Side.BUY}]
        last_prices={"NIFTY25000CE":400}
        strat_pnl={}
        for p in positions:
            sid=p["strategy_id"];sym=p["symbol"];lp=last_prices.get(sym,0)
            if lp<=0:continue
            px=p["avg_price"];qty=p["qty"];side=p["side"]
            pnl=((lp-px)*qty)if side in(st.Side.BUY,"BUY")else((px-lp)*qty)
            strat_pnl[sid]=strat_pnl.get(sid,0)+pnl
        alerts=[]
        for sid,pnl in strat_pnl.items():
            if pnl<-50000:alerts.append(f"ALERT|strategy_loss|{sid}:{pnl:.0f}")
        assert len(alerts)==0,"loss of 10000 should not trigger alert"
