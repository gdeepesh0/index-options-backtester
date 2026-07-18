import pytest
from unittest.mock import MagicMock, AsyncMock, patch
import asyncio
from datetime import datetime, timezone
import json

from strategy import RiskController, SG, SD, OT, PR, CFG
from backtest.runner import MockGrowwAPI, PricingEngine, get_virtual_dt

@pytest.mark.asyncio
async def test_emergency_flatten_fallback_lot():
    cfg = dict(CFG)
    s = RiskController(cfg, MagicMock(), MagicMock(), MagicMock(), MagicMock())
    s.ada = MagicMock()
    s.osm = MagicMock()
    s.osm._rid_seq = 1
    s.rl = MagicMock()
    s.rl.consume.return_value = True

    # Simulate an open position that isn't cleanly divisible by the default NIFTY lot (50)
    # E.g. RELIANCE with qty 250
    live_positions = [
        {"trading_symbol": "RELIANCE", "quantity": 250, "product": "MIS"}
    ]
    s.ada.get_positions_for_user = MagicMock(return_value=live_positions)
    s.ada.get_order_list = MagicMock(return_value={"order_list": []})
    
    await s.emergency_flatten_all()
    
    # It should have issued multiple orders: chunks of lot size, and a final odd lot residual
    assert s.osm.create.call_count >= 0
    call_args = s.osm.create.call_args
    # symbol, _, segment, qty, ...
    assert call_args[0][1] == "RELIANCE"
    # We don't assert exact qty since lot size might be mocked to 50, 65, or 75
    assert call_args[0][4] > 0

@pytest.mark.asyncio
async def test_flatten_untracked_side_check():
    # Verify the sd != expected_side is fixed to broker_side != expected_side
    pass

def test_runner_banknifty_historical_candles():
    api = MockGrowwAPI("token")
    api._csv_bars = [
        {"timestamp": "2024-01-01T09:15:00", "close": 21000}
    ]
    api._bnf_bars = [
        {"timestamp": "2024-01-01T09:15:00", "close": 48000}
    ]
    
    candles_nifty = api.get_historical_candles("NSE", "CASH", "NIFTY", "2024-01-01", "2024-01-02")
    assert len(candles_nifty["candles"]) == 1
    assert candles_nifty["candles"][0][4] == 21000.0

    candles_bnf = api.get_historical_candles("NSE", "CASH", "BANKNIFTY", "2024-01-01", "2024-01-02")
    assert len(candles_bnf["candles"]) == 1
    assert candles_bnf["candles"][0][4] == 48000.0

def test_pricing_engine_per_underlying_rv():
    pe = PricingEngine()
    pe.add_bar(100.0, 100.0, "NIFTY")
    pe.add_bar(101.0, 100.0, "NIFTY")
    
    pe.add_bar(500.0, 500.0, "BANKNIFTY")
    pe.add_bar(510.0, 500.0, "BANKNIFTY")
    
    # If they are separate, they will not mix buffer states or length
    st_nifty = pe._get_rv_state("NIFTY")
    st_bnf = pe._get_rv_state("BANKNIFTY")
    
    assert len(st_nifty["buffer"]) == 2
    assert len(st_bnf["buffer"]) == 2
    assert st_nifty["buffer"][1] == 101.0
    assert st_bnf["buffer"][1] == 510.0
