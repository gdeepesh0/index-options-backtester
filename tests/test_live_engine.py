import sys,os,asyncio,pytest,time
from unittest.mock import AsyncMock, patch, MagicMock
import strategy
from strategy import TradingEngine, CFG, GrowwLiveAdapter, FeedHealth, _cb, IST
import datetime

@pytest.mark.asyncio
async def test_live_engine_loop_one_iteration():
    adapter = GrowwLiveAdapter(CFG)
    engine = TradingEngine(CFG, adapter)
    engine._ivt = MagicMock()
    engine._fh = FeedHealth()
    engine._init_modules()
    
    # Mock methods to prevent infinite loops and network calls
    async def fake_fetch(*args, **kwargs):
        engine._shutdown = True # Shut down after one fetch
        return {
            "NIFTY": {"timestamp": int(time.time()), "spot": 25000, "strikes": {25000: {"CE": {"bid": 10, "ask": 11, "ltp": 10.5, "trading_symbol": "NIFTY25000CE"}, "PE": {"bid": 10, "ask": 11, "ltp": 10.5, "trading_symbol": "NIFTY25000PE"}}}},
            "BANKNIFTY": {"timestamp": int(time.time()), "spot": 50000, "strikes": {50000: {"CE": {"bid": 10, "ask": 11, "ltp": 10.5, "trading_symbol": "BNF50000CE"}, "PE": {"bid": 10, "ask": 11, "ltp": 10.5, "trading_symbol": "BNF50000PE"}}}}
        }
    
    engine._fetch_all_chains = AsyncMock(side_effect=fake_fetch)
    engine.ada.get_positions_for_user = MagicMock(return_value=[])
    engine.ada.get_order_list = MagicMock(return_value=[])
    
    # Mock asyncio.sleep to not wait and trigger shutdown
    sleep_count = 0
    async def fake_sleep(seconds):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count > 5:
            engine._shutdown = True
        await asyncio.sleep(0.001)
        
    with patch('strategy.aio.sleep', new=fake_sleep), \
         patch('strategy._im', return_value=True):
        await engine._main_loop()
    
    # Check that it started and shut down
    assert engine._shutdown == True
