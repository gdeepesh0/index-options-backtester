from __future__ import annotations
import sys, os, math, json, csv, bisect, numpy as np, time as _real_time, types, asyncio as _real_asyncio, zlib
from datetime import datetime, timedelta as td, date as dtdate, timezone as tz
from collections import defaultdict, deque
import re
from dataclasses import dataclass, field
from typing import Optional, Callable
from threading import Thread, Event as ThreadEvent
from functools import wraps


from .core import *
from .pricing import *
from .matching import *

class MockGrowwFeed:
    """Replaces NATS feed with an in-memory tick pump."""

    def __init__(self, api=None):
        self._api = api
        self._tick_event = ThreadEvent()
        self._shutdown = False
        self._index_value: dict = {}
        self._callbacks: dict[str, list[Callable]] = {
            "order": [],
            "position": [],
            "index": [],
        }

    def subscribe_fno_order_updates(self, on_data_received=None) -> bool:
        if on_data_received:
            self._callbacks["order"].append(on_data_received)
        return True

    def subscribe_fno_position_updates(self, on_data_received=None) -> bool:
        if on_data_received:
            self._callbacks["position"].append(on_data_received)
        return True

    def subscribe_index_value(self, instrument_list, on_data_received=None) -> dict:
        if on_data_received:
            self._callbacks["index"].append(on_data_received)
        return {"status": "subscribed"}

    def subscribe_ltp(self, instrument_list, on_data_received=None) -> dict:
        return {"status": "subscribed"}

    def get_index_value(self) -> dict:
        return dict(self._index_value)

    def get_fno_order_update(self) -> Optional[dict]:
        if hasattr(self._api, '_matching') and self._api._matching:
            return self._api._matching.get_fno_order_update()
        return None

    def get_fno_position_update(self) -> Optional[dict]:
        return None

    def get_ltp(self) -> dict:
        return {}

    def consume(self):
        while not self._shutdown:
            self._tick_event.wait(timeout=0.1)
            self._tick_event.clear()
            for cb in self._callbacks["order"]:
                try:
                    cb(None)
                except Exception:
                    pass
            for cb in self._callbacks["position"]:
                try:
                    cb(None)
                except Exception:
                    pass

    def push_tick(self, index_value: dict):
        self._index_value = index_value
        for cb in self._callbacks["index"]:
            try:
                cb(None)
            except Exception:
                pass
        self._tick_event.set()

    def close(self):
        self._shutdown = True
        self._tick_event.set()

    def unsubscribe_fno_order_updates(self) -> bool:
        self._callbacks["order"].clear()
        return True

    def unsubscribe_fno_position_updates(self) -> bool:
        self._callbacks["position"].clear()
        return True

    def unsubscribe_index_value(self, instrument_list) -> dict:
        self._callbacks["index"].clear()
        return {"status": "unsubscribed"}

    def unsubscribe_ltp(self, instrument_list) -> dict:
        return {"status": "unsubscribed"}

    def get_all_feed(self):
        return {}

    def get_market_depth(self) -> dict:
        return {}


# ──────────────────────────────────────────────────────────────────────
# MockGrowwAPI
# ──────────────────────────────────────────────────────────────────────

class ExpiriesResponse(dict):
    """Dict that supports both .get('expiries') and [0] indexing."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return self["expiries"][key]
        return super().__getitem__(key)


class MockGrowwAPI:
    """Replaces all REST methods with synthetic/matching-engine responses."""

    EXCHANGE_NSE = "NSE"
    EXCHANGE_BSE = "BSE"
    SEGMENT_CASH = "CASH"
    SEGMENT_FNO = "FNO"
    SEGMENT_COMMODITY = "COMMODITY"
    SEGMENT_CURRENCY = "CURRENCY"
    ORDER_TYPE_LIMIT = "LIMIT"
    ORDER_TYPE_MARKET = "MARKET"
    ORDER_TYPE_STOP_LOSS = "SL"
    ORDER_TYPE_STOP_LOSS_MARKET = "SL_M"
    TRANSACTION_TYPE_BUY = "BUY"
    TRANSACTION_TYPE_SELL = "SELL"
    PRODUCT_NRML = "NRML"
    PRODUCT_MIS = "MIS"
    PRODUCT_CNC = "CNC"
    VALIDITY_DAY = "DAY"
    VALIDITY_IOC = "IOC"
    VALIDITY_GTC = "GTC"
    VALIDITY_GTD = "GTD"
    VALIDITY_EOS = "EOS"
    SMART_ORDER_TYPE_GTT = "GTT"
    SMART_ORDER_TYPE_OCO = "OCO"
    TRIGGER_DIRECTION_UP = "UP"
    TRIGGER_DIRECTION_DOWN = "DOWN"
    CANDLE_INTERVAL_MIN_1 = "1minute"
    CANDLE_INTERVAL_MIN_5 = "5minute"
    CANDLE_INTERVAL_MIN_15 = "15minute"
    CANDLE_INTERVAL_MIN_30 = "30minute"
    CANDLE_INTERVAL_HOUR_1 = "60minute"
    CANDLE_INTERVAL_DAY = "day"

    def __init__(self, token: str = ""):
        self.token = token
        self.feed: Optional[MockGrowwFeed] = None
        self._matching: Optional[MatchingEngine] = None
        self._pricing: Optional[PricingEngine] = None
        self._csv_bars: list[dict] = []
        self._current_bar_idx: int = -1
        self._token_map: dict[str, int] = {}
        self._all_instruments_cache: list[dict] = []

        if self._matching is None:
            self._matching = MatchingEngine(total_capital=500000)
    def _ensure_matching(self):
        if self._matching is None:
            self._matching = MatchingEngine(total_capital=500000)
        return self._matching

    @staticmethod
    def get_access_token(api_key: str = "", totp: str = None,
                         secret: str = None) -> str:
        return "mock_access_token_eyJhbGciOiJIUzI1NiJ9.dummy"

    def generate_socket_token(self, key_pair) -> dict:
        return {"socket_token": "mock_socket_token"}

    def place_order(self, trading_symbol: str = "", quantity: int = 0,
                    price: float = 0, transaction_type: str = "BUY",
                    order_type: str = "LIMIT", validity: str = "DAY",
                    exchange: str = "NSE", segment: str = "FNO",
                    product: str = "NRML", order_reference_id: str = "",
                    trigger_price: float = None, is_exit: bool = False, *args, **kwargs) -> dict:
        m = self._ensure_matching()
        return m.place_order(
            symbol=trading_symbol, qty=quantity, price=price,
            side=transaction_type, order_type=order_type,
            reference_id=order_reference_id,
            exchange=exchange, segment=segment,
            product=product, validity=validity,
            trigger_price=trigger_price,
            is_exit=is_exit or kwargs.get("is_exit", False))

    def cancel_order(self, groww_order_id: str,
                     segment: str = "FNO") -> dict:
        return self._ensure_matching().cancel_order(groww_order_id, segment)

    def modify_order(self, groww_order_id: str, quantity: int = 0,
                     price: float = 0, trigger_price: float = None,
                     order_type: str = "LIMIT", segment: str = "FNO") -> dict:
        return self._ensure_matching().modify_order(groww_order_id, quantity,
                                            price, trigger_price, order_type, segment)

    def get_order_list(self, segment: str = "FNO", page: int = 0,
                       page_size: int = 25) -> dict:
        return self._ensure_matching().get_order_list(segment, page, page_size)

    def get_quote(self, trading_symbol: str, exchange: str,
                  segment: str = "FNO") -> dict:
        # If asking for an index (CASH segment), return from CSV bar
        if segment in ("CASH", self.SEGMENT_CASH):
            current_spot = self._ensure_matching()._current_sb_spots.get(trading_symbol)
            if self._csv_bars and self._current_bar_idx >= 0:
                _aux_lookup = getattr(self, "_lookup_aux_bar", None)
                if _aux_lookup and trading_symbol in getattr(self, "_aux_bars_by_und", {}):
                    bar = _aux_lookup(trading_symbol, get_virtual_dt())
                    if not bar: bar = {"open":0, "high":0, "low":0, "close":0, "volume":0}
                elif trading_symbol == "BANKNIFTY" and getattr(self, "_lookup_bnf_bar", None):
                    bar = self._lookup_bnf_bar(get_virtual_dt())
                    if not bar: bar = {"open":0, "high":0, "low":0, "close":0, "volume":0}
                else:
                    idx = min(self._current_bar_idx, len(self._csv_bars) - 1)
                    bar = self._csv_bars[idx]
                spot_val = current_spot if (current_spot is not None and current_spot > 0) else float(bar.get("close", 0))
                return {
                    "last_price": spot_val,
                    "open": float(bar.get("open", 0)),
                    "high": float(bar.get("high", 0)),
                    "low": float(bar.get("low", 0)),
                    "close": spot_val,
                    "volume": int(float(bar.get("volume", 0))),
                    "bid_price": spot_val,
                    "offer_price": spot_val,
                }
            return {"last_price": 0, "open": 0, "high": 0, "low": 0}

        # For FNO, check matching engine positions + pricing
        m = self._ensure_matching()
        bid_ask = m._last_bid_ask.get(trading_symbol, {})
        last_px = bid_ask.get("ltp", 0.0)
        
        if last_px <= 0:
            ts = get_virtual_dt()
            import strategy as st
            und_name = st.underlying_of(trading_symbol, default=None)
            if und_name is None:
                und_name = "NIFTY"
                for idx in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "NIFTYNXT50"):
                    if trading_symbol.startswith(idx):
                        und_name = idx
                        break
            spot = m._current_sb_spots.get(und_name, 0.0)
            if spot <= 0 and m._last_bid_ask and "_spot" in m._last_bid_ask:
                spot = m._last_bid_ask["_spot"]
            if spot > 0:
                global _option_loader
                row = None
                if _option_loader and _option_loader._active:
                    nearest = _option_loader._nearest_ts(ts)
                    if nearest:
                        sym_map = _option_loader._get_sym_map(nearest, und_name)
                        if sym_map and trading_symbol in sym_map:
                            row = sym_map[trading_symbol]
                        elif sym_map:
                            for k, r in sym_map.items():
                                if r.get("trading_symbol") == trading_symbol:
                                    row = r
                                    break
                if row:
                    bid_ask = {
                        "bid": row.get("bid", 0.0),
                        "ask": row.get("ask", 0.0),
                        "ltp": row.get("ltp", 0.0),
                        "iv": row.get("iv", 0.0),
                    }
                else:
                    pe = self._pricing
                    if pe:
                        opt_type = "CE" if trading_symbol.endswith("CE") else "PE"
                        c = pe.generate_chain(spot, ts, underlying=und_name)
                        if c and "strikes" in c:
                            for sk, sdata in c["strikes"].items():
                                if opt_type in sdata:
                                    r = sdata[opt_type]
                                    if r.get("trading_symbol") == trading_symbol:
                                        row = r
                                        break
                        if row:
                            bid_ask = {
                                "bid": row.get("bid", 0.0),
                                "ask": row.get("ask", 0.0),
                                "ltp": row.get("ltp", 0.0),
                                "iv": row.get("iv", 0.0),
                            }
            last_px = bid_ask.get("ltp", 0.0)
            
        iv_val = bid_ask.get("iv", 0)
        return {
            "bid_price": bid_ask.get("bid", 0),
            "offer_price": bid_ask.get("ask", 0),
            "last_price": last_px,
            "volume": 5000,
            "open_interest": 10000,
            "implied_volatility": iv_val,
            "bid": bid_ask.get("bid", 0),
            "ask": bid_ask.get("ask", 0),
            "ltp": last_px,
        }

    def get_ltp(self, exchange_trading_symbols, segment: str = "FNO") -> dict:
        result = {}
        for sym in exchange_trading_symbols:
            clean = sym.replace("NSE_", "") if "NSE_" in sym else sym
            q = self.get_quote(trading_symbol=clean, exchange="NSE", segment=segment)
            result[sym] = {"last_price": q.get("last_price", 0)}
        return result

    # Phase 2d: get_historical_candles returns the full range of bars
    def get_historical_candles(self, exchange: str, segment: str,
                                groww_symbol: str, start_time: str,
                                end_time: str, candle_interval: str = "1minute") -> dict:
        """Return all bars in the [start_time, end_time] range."""
        try:
            st = _parse_csv_timestamp(start_time) if start_time else None
            et = _parse_csv_timestamp(end_time) if end_time else None
        except Exception:
            return {"candles": []}

        v_dt = get_virtual_dt()
        if et is None or et > v_dt:
            et = v_dt

        candles = []
        _aux_all = getattr(self, "_aux_bars_by_und", {})
        if groww_symbol in _aux_all:
            source_bars = _aux_all[groww_symbol]
        else:
            source_bars = getattr(self, "_bnf_bars", []) if groww_symbol == "BANKNIFTY" else self._csv_bars
        for bar in source_bars:
            bt = bar.get("_ts") or _parse_csv_timestamp(bar.get("timestamp", ""))
            if st and bt < st:
                continue
            if et and bt > et:
                continue
            candles.append([
                bar.get("timestamp", ""),
                float(bar.get("open", 0)),
                float(bar.get("high", 0)),
                float(bar.get("low", 0)),
                float(bar.get("close", 0)),
                int(float(bar.get("volume", 0))),
            ])
        return {"candles": candles}

    def get_ohlc(self, exchange_trading_symbols, segment: str = "FNO") -> dict:
        result = {}
        curr_dt = get_virtual_dt()
        curr_date = str(curr_dt).split(" ")[0] if curr_dt else ""
        for sym in exchange_trading_symbols:
            clean = sym.replace("NSE_", "") if "NSE_" in sym else sym
            _aux_all = getattr(self, "_aux_bars_by_und", {})
            _is_aux = clean in _aux_all
            if (clean in ("NIFTY", "BANKNIFTY") or _is_aux) and self._csv_bars and self._current_bar_idx >= 0:
                if _is_aux:
                    bars_list = _aux_all[clean]
                elif clean == "BANKNIFTY":
                    bars_list = getattr(self, "_bnf_bars", [])
                else:
                    bars_list = self._csv_bars
                if not bars_list:
                    continue
                if _is_aux or clean == "BANKNIFTY":
                    import bisect
                    if not hasattr(self, "_aux_ts_keys"):
                        self._aux_ts_keys = {}
                    if clean not in self._aux_ts_keys:
                        self._aux_ts_keys[clean] = [b["_ts"] for b in bars_list]
                    idx = bisect.bisect_right(self._aux_ts_keys[clean], curr_dt) - 1
                    idx = max(0, min(idx, len(bars_list) - 1))
                else:
                    idx = min(self._current_bar_idx, len(self._csv_bars) - 1)

                d_close = float(bars_list[idx].get("close", 0))
                d_open = d_close
                d_high = 0.0
                d_low = float("inf")
                
                for i in range(idx, -1, -1):
                    bar = bars_list[i]
                    b_ts = str(bar.get("timestamp", bar.get("_ts", "")))
                    if not b_ts.startswith(curr_date):
                        break
                    o = float(bar.get("open", 0))
                    h = float(bar.get("high", 0))
                    l = float(bar.get("low", 0))
                    d_open = o
                    if h > d_high: d_high = h
                    if l < d_low: d_low = l
                    
                if d_low == float("inf"): d_low = d_close
                result[sym] = {
                    "open": d_open,
                    "high": d_high,
                    "low": d_low,
                    "close": d_close,
                }
            else:
                bid_ask = self._ensure_matching()._last_bid_ask.get(clean, {})
                px = bid_ask.get("ltp", 0.0)
                result[sym] = {"open": px, "high": px, "low": px, "close": px}
        return result

    def get_option_chain(self, exchange: str = "NSE", underlying: str = "NIFTY",
                          expiry_date: str = "") -> dict:
        global _option_loader
        if _option_loader and _option_loader.is_active:
            bar = self._csv_bars[min(self._current_bar_idx, len(self._csv_bars) - 1)]
            current_spot = self._ensure_matching()._current_sb_spots.get(underlying)
            spot = current_spot if (current_spot is not None and current_spot > 0) else float(bar.get("close", 0))
            ts = bar.get("_ts") or _parse_csv_timestamp(bar.get("timestamp", ""))
            if expiry_date:
                res = _option_loader.get_chain_for_expiry(spot, ts, expiry_date, underlying=underlying)
            else:
                res = _option_loader.get_chain(spot, ts, underlying=underlying)
            return res if res is not None else {"strikes": {}}

        if not self._pricing or self._current_bar_idx < 0:
            return {"strikes": {}}
        bar = self._csv_bars[min(self._current_bar_idx, len(self._csv_bars) - 1)]
        current_spot = self._ensure_matching()._current_sb_spots.get(underlying)
        spot = current_spot if (current_spot is not None and current_spot > 0) else float(bar.get("close", 0))
        ts = bar.get("_ts") or _parse_csv_timestamp(bar.get("timestamp", ""))
        if expiry_date:
            return self._pricing.generate_chain_for_expiry(spot, ts, expiry_date, underlying=underlying)
        return self._pricing.generate_chain(spot, ts, underlying=underlying)

    def get_expiries(self, underlying: str, exchange: str = "NSE") -> dict:
        global _option_loader
        if _option_loader and _option_loader.is_active:
            bar = self._csv_bars[min(self._current_bar_idx, len(self._csv_bars) - 1)]
            ts = bar.get("_ts") or _parse_csv_timestamp(bar.get("timestamp", ""))
            expiries = _option_loader.get_expiries(ts, underlying=underlying)
            if expiries:
                return ExpiriesResponse({"expiries": expiries})

        if not self._pricing or self._current_bar_idx < 0:
            return {"expiries": []}
        bar = self._csv_bars[min(self._current_bar_idx, len(self._csv_bars) - 1)]
        ts = bar.get("_ts") or _parse_csv_timestamp(bar.get("timestamp", ""))
        expiries = self._pricing._expiry_dates(ts.date(), current_time=ts, underlying=underlying)
        return ExpiriesResponse({"expiries": expiries})

    def get_positions_for_user(self, segment: str = "FNO") -> dict:
        return self._ensure_matching().get_positions(segment)

    def get_available_margin_details(self) -> dict:
        return self._ensure_matching().get_margin()

    def get_all_instruments(self):
        """Return a DataFrame-like structure with trading_symbol and exchange_token."""
        import pandas as pd
        global _option_loader
        records = []
        if self._pricing and self._current_bar_idx >= 0:
            bar = self._csv_bars[min(self._current_bar_idx, len(self._csv_bars) - 1)]
            spot = float(bar.get("close", 0))
            ts = bar.get("_ts") or _parse_csv_timestamp(bar.get("timestamp", ""))
            
            if _option_loader and _option_loader.is_active:
                import strategy as _st
                _aux_all = getattr(self, "_aux_bars_by_und", {})
                _und_list = list(_st.CFG.get("INDICES", {}) or ("NIFTY", "BANKNIFTY"))
                for und in _und_list:
                    und_spot = spot
                    _abars = _aux_all.get(und) or (getattr(self, "_bnf_bars", None) if und == "BANKNIFTY" else None)
                    if _abars and self._current_bar_idx >= 0:
                        b_bar = _abars[min(self._current_bar_idx, len(_abars) - 1)]
                        und_spot = float(b_bar.get("close", spot))
                    chain = _option_loader.get_chain(und_spot, ts, underlying=und)
                    if chain:
                        for sk, sdata in chain.get("strikes", {}).items():
                            for ot in ("CE", "PE"):
                                if ot in sdata:
                                    sym = sdata[ot].get("trading_symbol", f"{und}{sk}{ot}")
                                    _ic = _st.CFG.get("INDICES", {}).get(und, {})
                                    records.append({
                                        "trading_symbol": sym,
                                        "exchange_token": zlib.crc32(sym.encode()) % 10**9,
                                        "lot_size": _ic.get("lot") or PricingEngine.lot_size_for(ts.date(), und),
                                        "underlying_symbol": und,
                                        "freeze_quantity": _st.CFG.get("FREEZE_LIMITS", {}).get(
                                            und, _ic.get("freeze_quantity") or FREEZE_DEFAULTS.get(und, 600)),
                                    })
            else:
                chain = self._pricing.generate_chain(spot, ts)
                if chain:
                    for sk, sdata in chain.get("strikes", {}).items():
                        for ot in ("CE", "PE"):
                            sym = f"NIFTY{sk}{ot}"
                            records.append({
                                "trading_symbol": sym,
                                "exchange_token": zlib.crc32(sym.encode()) % 10**9,
                                "lot_size": PricingEngine.lot_size_for(ts.date(), "NIFTY"),
                                "underlying_symbol": "NIFTY",
                                "freeze_quantity": 1800,
                            })
        # Add underlyings
        records.append({
            "trading_symbol": "NIFTY",
            "exchange_token": 26009,
            "lot_size": 1,
            "underlying_symbol": "",
            "freeze_quantity": 0,
        })
        records.append({
            "trading_symbol": "BANKNIFTY",
            "exchange_token": 26001,
            "lot_size": 1,
            "underlying_symbol": "",
            "freeze_quantity": 0,
        })
        return pd.DataFrame(records)


# ──────────────────────────────────────────────────────────────────────
# CSV Helpers
# ──────────────────────────────────────────────────────────────────────

def _parse_csv_timestamp(ts_str: str) -> datetime:
    """Parse timestamps to IST-aware datetime using string slicing (no regex/strptime)."""
    s = ts_str.strip()
    if not s:
        raise ValueError(f"Cannot parse timestamp: {ts_str!r}")
    # Strip milliseconds and timezone suffixes before fast-path checks
    if '.' in s:
        s = s.split('.')[0]
    if s.endswith('Z'):
        s = s[:-1]
    # Fast path: 'YYYY-MM-DD HH:MM:SS' or 'YYYY-MM-DDTHH:MM:SS...'
    if len(s) >= 19 and s[4] == '-' and s[7] == '-' and (s[10] == ' ' or s[10] == 'T'):
        try:
            y = int(s[0:4]); mo = int(s[5:7]); d = int(s[8:10])
            h = int(s[11:13]); mi = int(s[14:16]); sec = int(s[17:19])
            return datetime(y, mo, d, h, mi, sec, tzinfo=IST)
        except (ValueError, IndexError):
            pass
    # Fast path: 'YYYY-MM-DD HH:MM' (len 16)
    if len(s) >= 16 and s[4] == '-' and s[7] == '-' and s[10] == ' ':
        try:
            y = int(s[0:4]); mo = int(s[5:7]); d = int(s[8:10])
            h = int(s[11:13]); mi = int(s[14:16])
            return datetime(y, mo, d, h, mi, 0, tzinfo=IST)
        except (ValueError, IndexError):
            pass
    # Fast path: date only 'YYYY-MM-DD'
    if len(s) >= 10 and s[4] == '-' and s[7] == '-':
        try:
            y = int(s[0:4]); mo = int(s[5:7]); d = int(s[8:10])
            return datetime(y, mo, d, tzinfo=IST)
        except (ValueError, IndexError):
            pass
    # Robust fallback for other formats (Issue 19)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            else:
                dt = dt.astimezone(IST)
            return dt
        except ValueError:
            pass
    raise ValueError(f"Cannot parse timestamp: {ts_str!r}")
def _sec_of_day(ts: datetime) -> int:
    return ts.hour * 3600 + ts.minute * 60 + ts.second


def _sorted_strikes(strikes: dict) -> list[str]:
    """Return sorted strike keys."""
    return sorted(strikes.keys(), key=float)


def _find_atm(sorted_keys: list[str], spot: float) -> str:
    """Find ATM strike using bisect on a pre-sorted list of string strike keys."""
    if not sorted_keys:
        return ""
    floats = [float(k) for k in sorted_keys]
    idx = bisect.bisect_left(floats, spot)
    if idx == 0:
        return sorted_keys[0]
    if idx >= len(sorted_keys):
        return sorted_keys[-1]
    # Check which neighbor is closer
    if abs(floats[idx] - spot) < abs(floats[idx - 1] - spot):
        return sorted_keys[idx]
    return sorted_keys[idx - 1]


# Timing constants — sourced from CFG.SESSION_TIMES where possible
def _s2(t):h,m,s_=map(int,t.split(":"));return h*3600+m*60+s_
MARKET_OPEN_SEC = _s2("09:15:00")   # 09:15
MARKET_CLOSE_SEC = _s2("15:30:00")  # 15:30
EOD_FLATTEN_SEC = _s2("15:25:00")   # 15:25
PSX_CHECK_SEC = _s2("15:10:00")     # 15:10 — physical settlement avoidance
CAL_ROLL_SEC = _s2("14:45:00")      # 14:45 — calendar spread roll window


def load_csv_data(filepath: str,
                  start: Optional[str] = None,
                  end: Optional[str] = None) -> list[dict]:
    """Load spot OHLCV CSV data. Expected format: timestamp, open, high, low, close, volume.

    Parses timestamps once and attaches ``bar["_ts"]`` (IST-aware datetime) to each
    bar dict so downstream functions avoid re-parsing.
    """
    bars = []
    start_dt = _parse_csv_timestamp(start) if start else None
    end_dt = (_parse_csv_timestamp(end) + td(days=1)) if end else None  # include full end day
    with open(filepath, newline='') as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = _parse_csv_timestamp(row.get("timestamp", ""))
            if start_dt and ts < start_dt:
                continue
            if end_dt and ts > end_dt:
                continue
            bars.append({
                "timestamp": row.get("timestamp", ts.isoformat()),
                "_ts": ts,
                "open": float(row.get("open", 0)),
                "high": float(row.get("high", 0)),
                "low": float(row.get("low", 0)),
                "close": float(row.get("close", 0)),
                "volume": int(float(row.get("volume") or 0)),
            })
    return sorted(bars, key=lambda b: b["_ts"])


# Phase 4a: Filter bars to market hours (09:15-15:30, weekdays only)
def filter_market_hours(bars: list[dict]) -> list[dict]:
    return [b for b in bars
            if (b["_ts"].weekday() < 5 and
                MARKET_OPEN_SEC <= _sec_of_day(b["_ts"]) <= MARKET_CLOSE_SEC)]


# Phase 4b: Group bars by trading day
def group_by_trading_day(bars: list[dict]) -> list[list[dict]]:
    if not bars:
        return []
    days = []
    current_day = []
    current_date = None
    for bar in bars:
        d = bar["_ts"].date()
        if current_date is None:
            current_date = d
        if d != current_date:
            days.append(current_day)
            current_day = []
            current_date = d
        current_day.append(bar)
    if current_day:
        days.append(current_day)
    return days


# Build prev_day_close map: for each date, store the last close of that day
def build_prev_close_map(bars: list[dict]) -> dict[dtdate, float]:
    """Returns {date: last_close_of_day} for all trading days."""
    from datetime import time
    pc_map = {}
    for bar in bars:
        ts = bar["_ts"]
        if ts.time() > time(15, 30, 0):
            continue
        d = ts.date()
        pc_map[d] = float(bar.get("close", 0))
    return pc_map


# Save original standard library functions and modules for restoration
_original_time = _real_time.time
_original_monotonic = _real_time.monotonic
_original_datetime_module = sys.modules.get("datetime")

__all__ = [n for n in dir() if not n.startswith('__')]
