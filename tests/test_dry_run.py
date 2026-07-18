"""DryRunAdapter tests — fill simulation, logging, interface contract."""
import sys,os,json,tempfile,pytest
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
from strategy import DryRunAdapter,Side,OType,Segment,Product,Quote

def _mk(log_path):
    cfg={**st.CFG,"TOTAL_CAPITAL":750000}
    state_file = os.path.join(os.path.dirname(log_path), "paper_state.json")
    return DryRunAdapter(cfg,log_path=log_path,state_file=state_file)

def _log_lines(path):
    lines=[]
    if os.path.exists(path):
        with open(path) as f:
            for l in f:
                l=l.strip()
                if l:lines.append(json.loads(l))
    return lines

def _mock_quote(bid,ask,ltp=0):
    return Quote(bid=bid,ask=ask,ltp=ltp or((bid+ask)/2),volume=1000,oi=5000,iv=0.18)


class TestFillSimulationBuy:
    def test_buy_crosses_ask_fills(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400CE",65,90.00,Side.BUY,OType.LIMIT,"REF001")
            assert r["status"]=="FILLED",f"Expected FILLED, got {r['status']}"
            assert r["order_id"].startswith("DR_")
    def test_buy_crosses_ask_exact(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.05)
            r=dr.place_order("NIFTY25MAY23400CE",65,89.05,Side.BUY,OType.LIMIT,"REF002")
            assert r["status"]=="FILLED"
    def test_buy_below_ask_no_fill(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400CE",65,88.00,Side.BUY,OType.LIMIT,"REF003")
            assert r["status"]=="OPEN",f"Expected OPEN (no fill), got {r['status']}"


class TestFillSimulationSell:
    def test_sell_crosses_bid_fills(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400PE",65,88.50,Side.SELL,OType.LIMIT,"REF004")
            assert r["status"]=="FILLED"
    def test_sell_crosses_bid_below(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400PE",65,87.00,Side.SELL,OType.LIMIT,"REF005")
            assert r["status"]=="FILLED"
    def test_sell_above_bid_no_fill(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400PE",65,90.00,Side.SELL,OType.LIMIT,"REF006")
            assert r["status"]=="OPEN"


class TestFillSimulationMarket:
    def test_market_buy_always_fills(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400CE",65,0,Side.BUY,OType.MARKET,"REF007")
            assert r["status"]=="FILLED"
    def test_market_sell_always_fills(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400PE",65,0,Side.SELL,OType.MARKET,"REF008")
            assert r["status"]=="FILLED"
    def test_market_order_no_quote_still_fills(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(0,0)
            r=dr.place_order("NIFTY25MAY23400CE",65,0,Side.BUY,OType.MARKET,"REF009")
            assert r["status"]=="FILLED"


class TestDryRunLogging:
    def test_order_event_logged(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            dr.place_order("NIFTY25MAY23400CE",65,89.05,Side.BUY,OType.LIMIT,"REF010")
            lines=_log_lines(lp)
            ords=[l for l in lines if l.get("event")=="ORDER"]
            assert len(ords)==1
            o=ords[0]
            assert o["ref"]=="REF010";assert o["sym"]=="NIFTY25MAY23400CE"
            assert o["side"]=="BUY";assert o["qty"]==65
            assert o["limit"]==89.05;assert o["bid"]==88.50;assert o["ask"]==89.50
            assert "ts" in o
    def test_fill_event_logged_with_slippage(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            dr.place_order("NIFTY25MAY23400CE",65,90.00,Side.BUY,OType.LIMIT,"REF011")
            lines=_log_lines(lp)
            fills=[l for l in lines if l.get("event")=="FILL"]
            assert len(fills)==1
            f=fills[0]
            assert f["ref"]=="REF011";assert f["fill_px"]==89.55
            assert f["would_fill"]==True;assert f["slippage_bps"]>0
    def test_no_fill_event_still_logged(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            dr.place_order("NIFTY25MAY23400CE",65,85.00,Side.BUY,OType.LIMIT,"REF012")
            lines=_log_lines(lp)
            fills=[l for l in lines if l.get("event")=="FILL"]
            assert len(fills)==1
            f=fills[0]
            assert f["ref"]=="REF012";assert f["would_fill"]==False
            assert f["slippage_bps"]==0
    def test_cancel_event_logged(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr.cancel_order("DR_000001")
            lines=_log_lines(lp)
            cancels=[l for l in lines if l.get("event")=="CANCEL"]
            assert len(cancels)==1;assert cancels[0]["ref"]=="DR_000001"
    def test_signal_log_method(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._dr_log_signal("IC",25000.0,4,25000.0)
            lines=_log_lines(lp)
            sigs=[l for l in lines if l.get("event")=="SIGNAL"]
            assert len(sigs)==1
            s=sigs[0]
            assert s["sid"]=="IC";assert s["spot"]==25000.0
            assert s["legs"]==4;assert s["credit"]==25000.0
    def test_modify_event_logged(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr.modify_order("DR_000001",{"quantity":65,"price":90.0})
            lines=_log_lines(lp)
            mods=[l for l in lines if l.get("event")=="MODIFY"]
            assert len(mods)==1;assert mods[0]["ref"]=="DR_000001"
    def test_log_format_is_jsonl(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            dr.place_order("NIFTY25MAY23400CE",65,90.00,Side.BUY,OType.LIMIT,"REF013")
            dr.cancel_order("DR_000001")
            with open(lp) as f:raw=f.read()
            lines_raw=raw.strip().split("\n")
            assert len(lines_raw)==3  # ORDER, FILL, CANCEL
            for line in lines_raw:
                obj=json.loads(line)
                assert "ts" in obj;assert "event" in obj


class TestCancelOrder:
    def test_cancel_returns_cancelled(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            r=dr.cancel_order("DR_000001")
            assert r["status"]=="CANCELLED"
    def test_cancel_logs_event(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr.cancel_order("DR_000042")
            lines=_log_lines(lp)
            assert any(l.get("event")=="CANCEL" and l.get("ref")=="DR_000042" for l in lines)


class TestPositionsInternal:
    def test_positions_empty_initially(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            pos=dr.get_positions()
            assert pos==[]
    def test_positions_after_fill(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            dr.place_order("NIFTY25MAY23400CE",65,90.00,Side.BUY,OType.LIMIT,"REF014")
            pos=dr.get_positions()
            assert len(pos)==1;assert pos[0]["qty"]==65
            assert pos[0]["side"]=="BUY"
    def test_positions_for_user_same_as_positions(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            dr.place_order("NIFTY25MAY23400CE",65,90.00,Side.BUY,OType.LIMIT,"REF015")
            pos1=dr.get_positions();pos2=dr.get_positions_for_user()
            assert len(pos1)==len(pos2);assert pos1[0]["qty"]==pos2[0]["qty"]
    def test_snapshot_logged_on_get_positions(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr.get_positions()
            lines=_log_lines(lp)
            snaps=[l for l in lines if l.get("event")=="SNAPSHOT"]
            assert len(snaps)==1;assert snaps[0]["positions"]==0


class TestMarginInternal:
    def test_margin_returns_default_capital(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            m=dr.get_margin()
            assert m["clear_cash"]==750000
            assert m["net_margin_used"]==0
    def test_margin_event_logged(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr.get_margin()
            lines=_log_lines(lp)
            margs=[l for l in lines if l.get("event")=="MARGIN"]
            assert len(margs)==1;assert margs[0]["cash"]==750000


class TestOrderIDSequence:
    def test_order_ids_increment(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r1=dr.place_order("NIFTY25MAY23400CE",65,90.00,Side.BUY,OType.LIMIT,"R1")
            r2=dr.place_order("NIFTY25MAY23500CE",65,90.00,Side.BUY,OType.LIMIT,"R2")
            assert r1["order_id"]!=r2["order_id"]
            assert r1["order_id"]=="DR_000001";assert r2["order_id"]=="DR_000002"
    def test_empty_symbol_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            r=dr.place_order("",65,89.05,Side.BUY,OType.LIMIT,"R3")
            assert r["status"]=="REJECTED"


class TestDryRunAdapterClass:
    def test_is_subclass_of_gl(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            assert isinstance(dr,st.GrowwLiveAdapter)
    def test_alias_dry_run_live_adapter(self):
        assert st.DryRunLiveAdapter is st.DryRunAdapter

class TestDryRunSlippage:
    def test_slippage_added_on_buy(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400CE",65,91.00,Side.BUY,OType.LIMIT,"R1")
            assert r["status"]=="FILLED"
            assert r["fill_price"]==89.55

    def test_slippage_subtracted_on_sell(self):
        with tempfile.TemporaryDirectory() as td:
            lp=os.path.join(td,"dr.log");dr=_mk(lp)
            dr._fetch_quote=lambda*_,**__: _mock_quote(88.50,89.50)
            r=dr.place_order("NIFTY25MAY23400PE",65,87.00,Side.SELL,OType.LIMIT,"R2")
            assert r["status"]=="FILLED"
            assert r["fill_price"]==88.45


class TestSimulatedClockRealTimeFlow:
    def test_clock_flows_with_real_time(self):
        import time
        from broker_adapters import SimulatedClock
        c = SimulatedClock()
        t0 = c.time()
        m0 = c.monotonic()
        time.sleep(0.01)
        t1 = c.time()
        m1 = c.monotonic()
        assert t1 > t0
        assert m1 >= m0
        
        # Test advance adds offset
        c.advance(10.0)
        assert c.time() >= t1 + 10.0
        assert c.monotonic() >= m1 + 10.0

class TestDryRunWebSocketFeed:
    @pytest.mark.asyncio
    async def test_dry_run_websocket_mode(self):
        import asyncio
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as td:
            lp = os.path.join(td, "dr.log")
            dr = _mk(lp)
            dr._tm = {"NIFTY": "12345"}
            
            # Mock GrowwFeed and s._ap
            mock_feed = MagicMock()
            mock_ap = MagicMock()
            dr._ap = mock_ap
            
            # Patch GrowwFeed inside broker_adapters module
            import broker_adapters
            orig_feed = broker_adapters.GrowwFeed
            broker_adapters.GrowwFeed = MagicMock(return_value=mock_feed)
            
            try:
                loop = asyncio.get_running_loop()
                q = asyncio.Queue()
                dr.start_feed(loop, q)
                
                # Check that GrowwFeed was instantiated and consume thread started
                assert dr._fd is not None
                mock_feed.subscribe_index_value.assert_called_once()
            finally:
                broker_adapters.GrowwFeed = orig_feed
