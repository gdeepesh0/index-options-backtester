import pytest
import asyncio
from datetime import datetime, timezone
import strategy as st
from backtest import runner

def test_sl_limit_marketable_check():
    me = runner.MatchingEngine()
    me._orders["ORD1"] = {
        "order_type": "SL",
        "validity": "DAY",
        "side": "BUY",
        "limit_price": 100.0,
        "trigger_price": 95.0,
        "remaining_quantity": 50,
        "filled_quantity": 0,
        "average_fill_price": 0.0,
        "order_status": "OPEN",
        "symbol": "NIFTY24000CE",
        "product": "NRML",
        "_strike": 24000,
        "age_ticks": 0
    }
    me._open_order_count = 1
    me._open_orders.add("ORD1")
    
    bid_ask = {"_spot": 24000, "NIFTY24000CE": {"ask": 96.0, "bid": 95.0, "ltp": 95.5, "iv": 10}}
    me.tick(bid_ask)
    
    # Should be processed and filled
    assert "ORD1" not in me._open_orders

@pytest.mark.asyncio
async def test_mock_sleep_recursion():
    runner._tick_processing.set(True)
    initial_offset = runner._virtual_sleep_offset
    await runner._mock_sleep(5.0)
    assert runner._virtual_sleep_offset == initial_offset
    runner._tick_processing.set(False)

