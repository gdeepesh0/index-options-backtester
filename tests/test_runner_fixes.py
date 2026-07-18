import sys, os, csv, tempfile, datetime
import pytest
from datetime import timedelta as td

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Define IST
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

def test_mock_gl_get_quote_fallback():
    from backtest.runner import MockGL
    import sys
    
    # Backup strategy module if it exists
    strategy_backup = sys.modules.pop("strategy", None)
    
    class DummyAPI:
        def __init__(self):
            self.feed = None
        def get_quote(self, trading_symbol, exchange, segment):
            return {
                "bid_price": 100.0,
                "offer_price": 101.0,
                "last_price": 100.5,
                "volume": 1000,
                "open_interest": 500,
                "implied_volatility": 0.25
            }
            
    try:
        api = DummyAPI()
        mgl = MockGL(api, {})
        q = mgl.get_quote("NSE", "FNO", "NIFTY24000CE")
        
        # Verify fields
        assert q.bid == 100.0
        assert q.ask == 101.0
        assert q.ltp == 100.5
        assert q.volume == 1000
        assert q.oi == 500
        assert q.iv == 0.25
    finally:
        # Restore strategy module
        if strategy_backup:
            sys.modules["strategy"] = strategy_backup

@pytest.mark.asyncio
async def test_eod_flatten_sync():
    from backtest.runner import MatchingEngine, _eod_flatten, _sync_fills
    import strategy as st
    
    # Setup state
    pt = st.PositionTracker()
    osm = st.OSM(st.CFG, None)
    # Add a position to position tracker
    pt.add("NIFTY23000PE", 65, 100.0, st.SD.BUY, "C4_1")
    
    # Initialize MatchingEngine
    matching = MatchingEngine(total_capital=1000000.0)
    # Put corresponding position in MatchingEngine
    matching._positions[("NIFTY23000PE", "")] = {
        "symbol": "NIFTY23000PE",
        "expiry": "",
        "quantity": 65,
        "side": "BUY",
        "avg_price": 100.0
    }
    
    # Create matching entry in OSM
    osm.create("REF_999", "NIFTY23000PE", "NSE", st.SG.FNO, 65, 0.0, st.SD.SELL, st.OT.MARKET, "C4_1", is_exit=True)
    
    # Place order via matching engine
    res = matching.place_order(
        symbol="NIFTY23000PE",
        qty=65,
        price=0,
        side="SELL",
        order_type="MARKET",
        reference_id="REF_999",
        segment="FNO",
        product="NRML"
    )
    assert "groww_order_id" in res, f"Order placement failed: {res}"
    order_id = res["groww_order_id"]
    matching._orders[order_id]["is_exit"] = True
    matching._oid_to_sid[order_id] = "C4_1"
    
    # Correct state transition sequence: INITIATED -> PENDING_NEW -> OPEN
    osm.transition("REF_999", st.OS.PENDING_NEW)
    osm.transition("REF_999", st.OS.OPEN, order_id)
    
    bid_ask = {
        "NIFTY23000PE": {
            "bid": 50.0,
            "ask": 51.0,
            "ltp": 50.5
        }
    }
    
    # Verify that before EOD flatten, PT and MatchingEngine have the position
    assert len(pt.get_positions()) == 1
    assert matching._positions[("NIFTY23000PE", "")]["quantity"] == 65
    
    # Run _eod_flatten (it will find the open exit order and force fill it)
    current_date = datetime.date(2026, 6, 29)
    
    class DummyAdapter:
        pass
    class DummyCA:
        def __init__(self):
            self._al = {}
        def release(self, sid):
            pass
    class DummyEX:
        pass
    class DummyTWAP:
        slices = 1
        
    await _eod_flatten(
        pt=pt,
        osm=osm,
        matching=matching,
        adapter=DummyAdapter(),
        ca=DummyCA(),
        ex=DummyEX(),
        bid_ask=bid_ask,
        underlying="NIFTY",
        twap=DummyTWAP(),
        cfg={},
        current_date=current_date,
        force_all=True
    )
    
    # Verify that the order is marked FILLED
    assert matching._orders[order_id]["order_status"] == "FILLED"
    # Verify that the position is closed in MatchingEngine
    assert matching._positions[("NIFTY23000PE", "")]["quantity"] == 0
    # Verify that PositionTracker is updated and closed (no active positions)
    active_positions = [p for p in pt.get_positions() if p["qty"] > 0]
    assert len(active_positions) == 0
    # Verify OSM order is transitioned to FILLED
    assert osm.get("REF_999").state == st.OS.FILLED

def test_deterministic_instrument_tokens():
    from backtest.runner import MockGrowwAPI, PricingEngine
    
    api = MockGrowwAPI()
    api._pricing = PricingEngine()
    api._current_bar_idx = 0
    api._csv_bars = [{
        "close": 23000.0,
        "_ts": datetime.datetime(2026, 6, 1, 9, 15, tzinfo=IST)
    }]
    
    df1 = api.get_all_instruments()
    
    # Recreate API instance
    api2 = MockGrowwAPI()
    api2._pricing = PricingEngine()
    api2._current_bar_idx = 0
    api2._csv_bars = [{
        "close": 23000.0,
        "_ts": datetime.datetime(2026, 6, 1, 9, 15, tzinfo=IST)
    }]
    
    df2 = api2.get_all_instruments()
    
    # Ensure they have generated instruments
    assert len(df1) > 2
    assert len(df2) > 2
    
    # Verify all exchange tokens are identical between the two runs (deterministic)
    tokens1 = df1.set_index("trading_symbol")["exchange_token"].to_dict()
    tokens2 = df2.set_index("trading_symbol")["exchange_token"].to_dict()
    
    assert tokens1 == tokens2

def test_generate_walk_forward_windows_no_drift():
    from backtest.runner import generate_walk_forward_windows
    
    # Let's generate daily bars starting on Jan 31
    bars = []
    # Jan 31 is Friday
    dt = datetime.datetime(2025, 1, 31, 9, 15)
    # Generate 150 calendar days (covers about 5 months)
    for _ in range(150):
        bars.append({
            "timestamp": dt.strftime("%Y-%m-%dT%H:%M:%S"),
            "open": 20000.0, "high": 20100.0, "low": 19900.0, "close": 20000.0, "volume": 1000
        })
        dt += td(days=1)
        
    with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
        csv_path = f.name
        # Write rows
        writer = csv.DictWriter(f, fieldnames=["timestamp", "open", "high", "low", "close", "volume"])
        writer.writeheader()
        writer.writerows(bars)
        
    try:
        # Generate windows with 1 month training
        windows = generate_walk_forward_windows(csv_path, months_per_window=1)
        
        # Verify the alignment of starts to month-end boundaries without drift
        expected_starts = ["2025-01-31", "2025-02-28", "2025-03-31", "2025-04-30"]
        
        for idx, start_date in enumerate(expected_starts):
            if idx < len(windows):
                assert windows[idx]["train_start"] == start_date, f"Drift detected at window {idx}: expected {start_date}, got {windows[idx]['train_start']}"
    finally:
        os.unlink(csv_path)
