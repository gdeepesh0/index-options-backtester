"""Unit tests for DhanAdapter class mapping and response parsing."""
import sys
import os
import time
from unittest.mock import MagicMock, patch
import pytest

# Define MockDhanHQ first
class MockDhanHQ:
    def __init__(self, *args, **kwargs):
        self.placed_orders = []
        self.cancelled_orders = []
        self.modified_orders = []
        
    def place_order(self, **kwargs):
        self.placed_orders.append(kwargs)
        return {
            "status": "success",
            "data": {
                "orderId": "mock_dhan_12345",
                "orderStatus": "TRANSIT"
            }
        }
        
    def cancel_order(self, **kwargs):
        self.cancelled_orders.append(kwargs)
        return {"status": "success"}
        
    def modify_order(self, **kwargs):
        self.modified_orders.append(kwargs)
        return {"status": "success"}

    def option_chain(self, **kwargs):
        return {
            "status": "success",
            "data": {
                "last_price": 24000.0,
                "oc": {
                    "24000.000000": {
                        "ce": {
                            "security_id": 999901,
                            "last_price": 150.0,
                            "bid_price": 149.0,
                            "ask_price": 151.0,
                            "volume": 1000,
                            "oi": 5000,
                            "implied_volatility": 0.15,
                            "greeks": {
                                "delta": 0.52,
                                "theta": -10.0,
                                "vega": 12.0
                            }
                        },
                        "pe": {
                            "security_id": 999902,
                            "last_price": 120.0,
                            "bid_price": 119.0,
                            "ask_price": 121.0,
                            "volume": 800,
                            "oi": 4000,
                            "implied_volatility": 0.16,
                            "greeks": {
                                "delta": -0.48,
                                "theta": -9.0,
                                "vega": 11.5
                            }
                        }
                    }
                }
            }
        }

    def expiry_list(self, **kwargs):
        return {
            "status": "success",
            "data": ["2026-06-18", "2026-06-25"]
        }

    def ticker_data(self, securities):
        res = {}
        if "IDX_I" in securities:
            res["IDX_I"] = {
                "13": {"last_price": 24050.0}
            }
        if "NSE_FNO" in securities:
            res["NSE_FNO"] = {
                "999901": {"last_price": 155.0}
            }
        return {"status": "success", "data": res}

    def ohlc_data(self, securities):
        res = {}
        if "IDX_I" in securities:
            res["IDX_I"] = {
                "13": {
                    "open": 24000.0,
                    "high": 24100.0,
                    "low": 23950.0,
                    "close": 24020.0
                }
            }
        return {"status": "success", "data": res}

    def quote_data(self, securities):
        res = {}
        if "NSE_FNO" in securities:
            res["NSE_FNO"] = {
                "999901": {
                    "last_price": 155.0,
                    "volume": 1200,
                    "oi": 5200,
                    "depth": {
                        "buy": [{"price": 154.5}],
                        "sell": [{"price": 155.5}]
                    }
                }
            }
        return {"status": "success", "data": res}

    def get_fund_limits(self):
        return {
            "status": "success",
            "data": {
                "availabelBalance": 180000.0,
                "utilizedAmount": 20000.0
            }
        }

    def get_positions(self):
        return [
            {
                "tradingSymbol": "NIFTY 18 Jun 24000 CE",
                "securityId": "999901",
                "netQty": 65,
                "buyAvg": 150.0,
                "sellAvg": 0.0,
                "productType": "MARGIN"
            },
            {
                "tradingSymbol": "NIFTY 18 Jun 24100 PE",
                "securityId": "999903",
                "netQty": -65,
                "buyAvg": 0.0,
                "sellAvg": 110.0,
                "productType": "INTRADAY"
            }
        ]

    def get_order_list(self):
        return [
            {
                "orderId": "dhan_ord_1",
                "orderStatus": "TRADED",
                "tradingSymbol": "NIFTY 18 Jun 24000 CE",
                "securityId": "999901",
                "quantity": 65,
                "filledQty": 65,
                "price": 150.0,
                "transactionType": "BUY"
            },
            {
                "orderId": "dhan_ord_2",
                "orderStatus": "CANCELLED",
                "tradingSymbol": "NIFTY 18 Jun 24100 PE",
                "securityId": "999903",
                "quantity": 65,
                "filledQty": 0,
                "price": 110.0,
                "transactionType": "SELL"
            }
        ]

# Inject the mock module before importing strategy
mock_dhanhq_module = MagicMock()
mock_dhanhq_module.dhanhq = MockDhanHQ
sys.modules['dhanhq'] = mock_dhanhq_module

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
from strategy import Side as SD, OType as OT, OState as OS, Segment as SG, Product as PR, Validity as VL
from broker_adapters import DhanAdapter

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_ensure_auth():
    ada = DhanAdapter(st.CFG)
    assert ada._client is not None
    assert isinstance(ada._client, MockDhanHQ)

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_place_order():
    ada = DhanAdapter(st.CFG)
    resp = ada.place_order(
        symbol="NIFTY_999901_24000CE",
        qty=65,
        price=150.0,
        side=SD.BUY,
        order_type=OT.LIMIT,
        reference_id="ref_123",
        segment=SG.FNO,
        product=PR.NRML,
        validity=VL.DAY
    )
    assert resp["order_id"] == "mock_dhan_12345"
    assert resp["status"] == "TRANSIT"
    
    assert len(ada._client.placed_orders) == 1
    placed = ada._client.placed_orders[0]
    assert placed["security_id"] == "999901"
    assert placed["exchange_segment"] == "NSE_FNO"
    assert placed["transaction_type"] == "BUY"
    assert placed["quantity"] == 65
    assert placed["order_type"] == "LIMIT"
    assert placed["product_type"] == "MARGIN"
    assert placed["price"] == 150.0
    assert placed["validity"] == "DAY"

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_cancel_order():
    ada = DhanAdapter(st.CFG)
    resp = ada.cancel_order("mock_dhan_12345")
    assert resp["status"] == "CANCELLED"
    assert len(ada._client.cancelled_orders) == 1
    assert ada._client.cancelled_orders[0]["order_id"] == "mock_dhan_12345"

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_modify_order():
    ada = DhanAdapter(st.CFG)
    resp = ada.modify_order(
        broker_order_id="mock_dhan_12345",
        order_context={"quantity": 130, "price": 148.5, "trigger_price": 147.0, "validity": "DAY"},
        order_type=OT.SL
    )
    assert resp["status"] == "OPEN"
    assert len(ada._client.modified_orders) == 1
    mod = ada._client.modified_orders[0]
    assert mod["order_id"] == "mock_dhan_12345"
    assert mod["order_type"] == "STOP_LOSS"
    assert mod["quantity"] == 130
    assert mod["price"] == 148.5
    assert mod["trigger_price"] == 147.0
    assert mod["leg_name"] == "ENTRY_LEG"

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_expiry_dates():
    ada = DhanAdapter(st.CFG)
    expiries = ada.get_expiry_dates("NIFTY")
    assert expiries == ["2026-06-18", "2026-06-25"]

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_option_chain():
    ada = DhanAdapter(st.CFG)
    chain = ada.get_option_chain("NIFTY", expiry="2026-06-18")
    assert chain["_expiry"] == "2026-06-18"
    assert "24000" in chain["strikes"]
    ce = chain["strikes"]["24000"]["CE"]
    pe = chain["strikes"]["24000"]["PE"]
    
    assert ce["trading_symbol"] == "NIFTY_999901_24000CE"
    assert ce["ltp"] == 150.0
    assert ce["bid"] == 149.0
    assert ce["ask"] == 151.0
    assert ce["greeks"]["delta"] == 0.52
    assert ce["greeks"]["iv"] == 0.15
    
    assert pe["trading_symbol"] == "NIFTY_999902_24000PE"
    assert pe["ltp"] == 120.0
    assert pe["bid"] == 119.0
    assert pe["ask"] == 121.0
    assert pe["greeks"]["delta"] == -0.48

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_ltp():
    ada = DhanAdapter(st.CFG)
    ltp_map = ada.get_ltp(["NIFTY", "NIFTY_999901_24000CE"])
    assert ltp_map["NIFTY"] == 24050.0
    assert ltp_map["NIFTY_999901_24000CE"] == 155.0

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_ohlc():
    ada = DhanAdapter(st.CFG)
    ohlc_map = ada.get_ohlc(["NIFTY"])
    assert ohlc_map["NIFTY"] == {
        "open": 24000.0,
        "high": 24100.0,
        "low": 23950.0,
        "close": 24020.0
    }

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_quote():
    ada = DhanAdapter(st.CFG)
    quote = ada.get_quote("NSE", "FNO", "NIFTY_999901_24000CE")
    assert quote.ltp == 155.0
    assert quote.bid == 154.5
    assert quote.ask == 155.5
    assert quote.volume == 1200
    assert quote.oi == 5200

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_margin():
    ada = DhanAdapter(st.CFG)
    margin = ada.get_margin()
    assert margin["clear_cash"] == 180000.0
    assert margin["net_margin_used"] == 20000.0
    assert margin["collateral_available"] == 180000.0

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_positions():
    ada = DhanAdapter(st.CFG)
    positions = ada.get_positions()
    assert len(positions) == 2
    
    p1 = positions[0]
    assert p1["symbol"] == "NIFTY_999901_24000CE"
    assert p1["qty"] == 65
    assert p1["side"] == "BUY"
    assert p1["avg_price"] == 150.0
    assert p1["product"] == "NRML"
    
    p2 = positions[1]
    assert p2["symbol"] == "NIFTY_999903_24100PE"
    assert p2["qty"] == 65
    assert p2["side"] == "SELL"
    assert p2["avg_price"] == 110.0
    assert p2["product"] == "MIS"

@patch.dict(os.environ, {"DHAN_CLIENT_ID": "mock_client", "DHAN_ACCESS_TOKEN": "mock_token"})
def test_dhan_adapter_get_order_list():
    ada = DhanAdapter(st.CFG)
    ol_resp = ada.get_order_list()
    orders = ol_resp["order_list"]
    assert len(orders) == 2
    
    o1 = orders[0]
    assert o1["order_id"] == "dhan_ord_1"
    assert o1["status"] == "FILLED"
    assert o1["symbol"] == "NIFTY_999901_24000CE"
    assert o1["qty"] == 65
    assert o1["filled_qty"] == 65
    assert o1["price"] == 150.0
    assert o1["avg_price"] == 150.0
    assert o1["side"] == "BUY"
    
    o2 = orders[1]
    assert o2["order_id"] == "dhan_ord_2"
    assert o2["status"] == "CANCELLED"
    assert o2["symbol"] == "NIFTY_999903_24100PE"
    assert o2["qty"] == 65
    assert o2["filled_qty"] == 0
    assert o2["price"] == 110.0
    assert o2["side"] == "SELL"
