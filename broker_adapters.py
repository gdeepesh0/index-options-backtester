import time
import re
import json
import threading
import asyncio as aio
import pyotp
from datetime import datetime, timedelta as td
from strategy import SG, PR, VL, SD, OT, QT, IST, le
_GROWW_EXCEPTIONS={}
GrowwAPI=GrowwFeed=None
try:
    from growwapi import GrowwAPI
    from growwapi.groww.feed import GrowwFeed
    from growwapi.groww.exceptions import GrowwAPIAuthenticationException,GrowwAPIBadRequestException,GrowwAPITimeoutException,GrowwAPIRateLimitException
    _GROWW_EXCEPTIONS={"auth":GrowwAPIAuthenticationException,"bad_request":GrowwAPIBadRequestException,"timeout":GrowwAPITimeoutException,"rate_limit":GrowwAPIRateLimitException}
except ImportError:GrowwAPI=GrowwFeed=None

class BrokerAdapter:
    def __init__(self, cfg): self.cfg = cfg
    def place_order(self, symbol, qty, price, side, order_type, reference_id, exchange="NSE", segment=SG.FNO, product=PR.NRML, validity=VL.DAY): raise NotImplementedError
    def cancel_order(self, broker_order_id, segment=SG.FNO): raise NotImplementedError
    def modify_order(self, broker_order_id, order_context, segment=SG.FNO, order_type=OT.LIMIT): raise NotImplementedError
    def get_quote(self, exchange, segment, trading_symbol): raise NotImplementedError
    def get_ltp(self, symbols): raise NotImplementedError
    def get_ohlc(self, symbols, segment="FNO"): raise NotImplementedError
    def get_option_chain(self, underlying, expiry=None): raise NotImplementedError
    def get_expiry_dates(self, underlying): raise NotImplementedError
    def get_instrument_info(self, underlying): return None  # returns {"lot": int, "freeze_quantity": int}
    def sync_lots_from_broker(self):
        """Boot-time: refresh each enabled index's lot size (and freeze qty) from the broker's
        instrument master so the book SELF-HEALS when NSE changes the lot/freeze. Works for ANY
        broker via the get_instrument_info() contract. FAIL-SAFE: only overrides config when the
        broker returns a SANE lot (1..100000); otherwise keeps config and logs a LOUD warning -- so
        no broker is ever SILENTLY wrong (the prior Dhan/Upstox gap). Idempotent at boot."""
        for ix in list(self.cfg.get("INDICES", {})):
            meta = self.cfg["INDICES"][ix]
            if not meta.get("enabled"):
                continue
            cfg_lot = meta.get("lot")
            info = {}
            try:
                info = self.get_instrument_info(ix) or {}
            except Exception as e:
                le("BOOT", ix, "LOT_SYNC_ERR", str(e)[:60])
            try:
                blot = int(info.get("lot", 0) or 0)
            except Exception:
                blot = 0
            if 1 <= blot <= 100000:
                if blot != cfg_lot:
                    le("BOOT", ix, "LOT_SYNC", f"broker lot={blot} overrides config lot={cfg_lot}")
                meta["lot"] = blot
                try:
                    bfq = int(info.get("freeze_quantity", 0) or 0)
                except Exception:
                    bfq = 0
                if bfq > 0:
                    meta["freeze_quantity"] = bfq
            else:
                le("BOOT", ix, "LOT_SYNC_UNAVAILABLE",
                   f"broker returned no lot for {ix}; USING CONFIG lot={cfg_lot} -- VERIFY it matches the current NSE contract")
    def get_market_holidays(self):
        import urllib.request
        import json
        from datetime import datetime
        holidays = []
        try:
            req = urllib.request.Request('https://www.nseindia.com/api/holiday-master?type=trading', headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            data = json.loads(urllib.request.urlopen(req, timeout=10).read().decode('utf-8'))
            for k in ['FO', 'CM']:
                if k in data:
                    for item in data[k]:
                        try:
                            date_str = item.get('tradingDate')
                            if date_str:
                                holidays.append(datetime.strptime(date_str, '%d-%b-%Y').strftime('%Y-%m-%d'))
                        except Exception: pass
            return sorted(list(set(holidays)))
        except Exception:
            pass
        return None
    def get_index_tick(self, underlying): raise NotImplementedError
    def get_index_prev_close(self, underlying): raise NotImplementedError
    def get_positions(self): raise NotImplementedError
    def get_positions_for_user(self, segment=SG.FNO): raise NotImplementedError
    def get_order_list(self, segment=SG.FNO, page=0, page_size=25): raise NotImplementedError
    def get_margin(self): raise NotImplementedError
    def get_order_margin(self, legs):
        """NSE SPAN+Exposure via the shared model (strategy.margin) — the SINGLE source of truth,
        identical to the backtest pre-trade estimate and mirrored by the Rust matching gate, so the
        backtest deploys exactly what live does. Margin params live in CFG['MARGIN'] (never tuned).
        Drops the old arbitrary 80k spread floor (the over-conservative fidelity gap)."""
        from strategy.margin import compute_margin
        from collections import defaultdict
        groups = defaultdict(list)
        for leg in legs:
            sym = str(leg.get("symbol", ""))
            und = "NIFTY"
            for idx in self.cfg.get("INDICES", {}):
                if sym.startswith(idx):
                    und = idx
                    break
            groups[und].append(leg)
        return sum(compute_margin(ulegs, self.cfg, spot=0.0,
                                  is_sell=lambda l: l.get("side") == SD.SELL)
                   for ulegs in groups.values())
    def build_token_map(self): pass
    def start_feed(self, main_loop, queue): raise NotImplementedError
    def close(self): pass

class UpstoxAdapter(BrokerAdapter):
    def __init__(s, cfg):
        s.cfg = cfg
        import upstox_client
        s._config = upstox_client.Configuration()
        s._ensure_auth()
        s._client = upstox_client.ApiClient(s._config)
        
        # Instantiate the specific Upstox APIs
        s._order_api = upstox_client.OrderApi(s._client)
        s._options_api = upstox_client.OptionsApi(s._client)
        
        # Safely bind Market API regardless of SDK version
        if hasattr(upstox_client, "MarketQuoteApi"):
            s._market_api = upstox_client.MarketQuoteApi(s._client)
        else:
            s._market_api = upstox_client.MarketQuoteV3Api(s._client)
            
        s._user_api = upstox_client.UserApi(s._client)
        s._ix_map = {"NIFTY": "NSE_INDEX|Nifty 50", "BANKNIFTY": "NSE_INDEX|Nifty Bank", "FINNIFTY": "NSE_INDEX|Nifty Fin Service", "SENSEX": "BSE_INDEX|SENSEX"}
        s._fd = None
        s._tm = {}

    def _ensure_auth(s):
        import os
        access_token = os.environ.get("UPSTOX_ACCESS_TOKEN", "")
        upstox_totp = os.environ.get("UPSTOX_TOTP_SECRET", "")
        username = os.environ.get("UPSTOX_USERNAME", "")
        pin_code = os.environ.get("UPSTOX_PIN_CODE", "")
        
        if not access_token and username and pin_code and upstox_totp:
            try:
                from upstox_totp import UpstoxTOTP
                upx = UpstoxTOTP()
                resp = upx.app_token.get_access_token()
                if getattr(resp, "success", False) and getattr(resp, "data", None):
                    access_token = resp.data.access_token
                    print("BOOT|AUTH|ok|Upstox automatic login successful", flush=True)
                else:
                    print(f"BOOT|AUTH|FAIL|Upstox automatic login failed: {resp}", flush=True)
            except Exception as e:
                print(f"BOOT|AUTH|ERR|Upstox automatic login error: {e}", flush=True)
        if access_token:
            s._config.access_token = access_token
            if hasattr(s, "_client"):
                s._client.configuration.access_token = access_token

    def _reauth(s):
        import os
        if "UPSTOX_ACCESS_TOKEN" in os.environ:
            del os.environ["UPSTOX_ACCESS_TOKEN"]
        s._config.access_token = ""
        s._ensure_auth()

    def _api_call(s, fn, *a, **kw):
        s._ensure_auth()
        default = kw.pop("_default", None)
        for attempt in range(3):
            try: return fn(*a, **kw)
            except Exception as e:
                es = str(e)
                if "401" in es or "Unauthorized" in es:
                    s._reauth()
                    continue
                if attempt < 2: time.sleep(2**attempt); continue
                from strategy import le
                le("API", "_", "ERR", es[:150])
                raise
        return default

    def build_token_map(s): 
        s._tm = {"NIFTY": "NSE_INDEX|Nifty 50", "BANKNIFTY": "NSE_INDEX|Nifty Bank"}

    def place_order(s, symbol, qty, price, side, order_type, reference_id, exchange="NSE", segment=SG.FNO, product=PR.NRML, validity=VL.DAY):
        def _do():
            import upstox_client
            txn = "BUY" if side.name == "BUY" else "SELL"
            ot = order_type.name if order_type.name in ("LIMIT", "MARKET", "SL") else "LIMIT"
            
            # Extract the pure Upstox token from our synthetic symbol
            token = symbol.split("_")[1] if "_" in symbol else symbol
            
            body = upstox_client.PlaceOrderRequest(
                quantity=qty, product="D", validity=validity.name, price=float(price),
                instrument_token=f"{exchange}_FO|{token}", order_type=ot, transaction_type=txn,
                disclosed_quantity=0, trigger_price=0.0, is_amo=False
            )
            resp = s._order_api.place_order(body, "2.0")
            d = resp.data if isinstance(resp.data, dict) else getattr(resp.data, 'to_dict', lambda: resp.data)()
            return {"order_id": d.get("order_id", ""), "status": "OPEN"}
        return s._api_call(_do, _default={"order_id": "", "status": "API_UNAVAILABLE"})

    def cancel_order(s, broker_order_id, segment=SG.FNO):
        def _do(): s._order_api.cancel_order(str(broker_order_id), "2.0"); return {"status": "CANCELLED"}
        return s._api_call(_do, _default={"status": "API_UNAVAILABLE"})

    def modify_order(s, broker_order_id, order_context, segment=SG.FNO, order_type=OT.LIMIT):
        def _do():
            import upstox_client
            ot = order_type.name if order_type.name in ("LIMIT", "MARKET", "SL") else "LIMIT"
            body = upstox_client.ModifyOrderRequest(
                order_id=str(broker_order_id), order_type=ot, 
                price=float(order_context.get("price", 0)), 
                quantity=order_context.get("quantity", 0), 
                trigger_price=float(order_context.get("trigger_price", 0)), validity="DAY"
            )
            s._order_api.modify_order(body, "2.0")
            return {"status": "OPEN"}
        return s._api_call(_do, _default={"status": "API_UNAVAILABLE"})

    def get_option_chain(s, u, expiry=None):
        def _do():
            inst_key = s._ix_map.get(u, f"NSE_INDEX|{u}")
            exp = expiry or s.get_expiry_dates(u)[0]
            resp = s._options_api.get_put_call_option_chain(inst_key, exp)
            
            records = resp.data if isinstance(resp.data, list) else getattr(resp.data, 'to_dict', lambda: resp.data)()
            strikes_data = {}
            
            for record in records:
                if isinstance(record, dict):
                    sk_val, c_opt, p_opt = record.get("strike_price"), record.get("call_options"), record.get("put_options")
                else:
                    sk_val = getattr(record, "strike_price", None)
                    c_opt = getattr(record, "call_options", None)
                    p_opt = getattr(record, "put_options", None)
                    
                if not sk_val: continue
                sk = str(int(sk_val))
                if sk not in strikes_data: strikes_data[sk] = {}
                
                for opt_type, opt in [("CE", c_opt), ("PE", p_opt)]:
                    if opt:
                        if isinstance(opt, dict):
                            ikey = opt.get("instrument_key", "")
                            mkt = opt.get("market_data", {}) or {}
                            gk = mkt.get("option_greeks", {}) or {}
                            ltp, bid, ask = float(mkt.get("ltp", 0)), float(mkt.get("bid_price", 0)), float(mkt.get("ask_price", 0))
                            vol, oi = int(mkt.get("volume", 0)), int(mkt.get("oi", 0))
                            delta, theta, vega = float(gk.get("delta", 0.5)), float(gk.get("theta", 0)), float(gk.get("vega", 0))
                            iv = float(gk.get("iv", 0)) * 100
                        else:
                            ikey = getattr(opt, "instrument_key", "")
                            mkt = getattr(opt, "market_data", None)
                            gk = getattr(mkt, "option_greeks", None) if mkt else None
                            ltp = float(getattr(mkt, "ltp", 0)) if mkt else 0.0
                            bid = float(getattr(mkt, "bid_price", 0)) if mkt else 0.0
                            ask = float(getattr(mkt, "ask_price", 0)) if mkt else 0.0
                            vol = int(getattr(mkt, "volume", 0)) if mkt else 0
                            oi = int(getattr(mkt, "oi", 0)) if mkt else 0
                            delta = float(getattr(gk, "delta", 0.5)) if gk else 0.5
                            theta = float(getattr(gk, "theta", 0)) if gk else 0
                            vega = float(getattr(gk, "vega", 0)) if gk else 0
                            iv = float(getattr(gk, "iv", 0)) * 100 if gk else 0
                        
                        # Synthesize a symbol compatible with strategy.py Regex (e.g. NIFTY_51059_21100CE)
                        token = ikey.split("|")[-1] if "|" in ikey else ikey
                        sym = f"{u}_{token}_{sk}{opt_type}"
                        
                        strikes_data[sk][opt_type] = {
                            "trading_symbol": sym, "ltp": ltp, "bid": bid, "ask": ask, "volume": vol, "oi": oi,
                            "greeks": {"delta": delta, "theta": theta, "vega": vega, "iv": iv}
                        }
            return {"strikes": strikes_data, "_expiry": exp}
        return s._api_call(_do, _default={"strikes": {}})

    def get_expiry_dates(s, underlying):
        def _do():
            inst_key = s._ix_map.get(underlying, f"NSE_INDEX|{underlying}")
            resp = s._options_api.get_option_contracts(inst_key)
            records = resp.data if isinstance(resp.data, list) else getattr(resp.data, 'to_dict', lambda: resp.data)()
            dates = set()
            for r in records:
                exp = r.get("expiry") if isinstance(r, dict) else getattr(r, "expiry", "")
                if exp: dates.add(exp)
            return sorted(list(dates))
        return s._api_call(_do, _default=[])

    def get_ltp(s, symbols):
        def _do():
            sym_map = {}
            for sym in symbols:
                token = sym.split("_")[1] if "_" in sym else sym
                key = f"NSE_FO|{token}"
                sym_map[key] = sym
            
            keys_str = ",".join(sym_map.keys())
            # Safely locate the LTP method
            method = getattr(s._market_api, "ltp", getattr(s._market_api, "get_market_quote_ltp", None))
            if not method: return {sym: 0 for sym in symbols}
            
            resp = method(keys_str, "2.0")
            d = resp.data if isinstance(resp.data, dict) else getattr(resp.data, 'to_dict', lambda: resp.data)()
            res = {}
            for key, sym in sym_map.items():
                alt_key = key.replace("|", ":")
                obj = d.get(key) or d.get(alt_key)
                if obj:
                    val = obj.get("last_price", 0) if isinstance(obj, dict) else getattr(obj, "last_price", 0)
                    res[sym] = float(val)
            return res
        return s._api_call(_do, _default={sym: 0 for sym in symbols})

    def get_index_tick(s, underlying):
        def _do():
            inst_key = s._ix_map.get(underlying, f"NSE_INDEX|{underlying}")
            method = getattr(s._market_api, "ltp", getattr(s._market_api, "get_market_quote_ltp", None))
            if not method: return None
            
            resp = method(inst_key, "2.0")
            d = resp.data if isinstance(resp.data, dict) else getattr(resp.data, 'to_dict', lambda: resp.data)()
            
            obj = next(iter(d.values())) if d else None
            if obj:
                ltp = float(obj.get("last_price", 0) if isinstance(obj, dict) else getattr(obj, "last_price", 0))
                return {"underlying": underlying, "ltp": ltp, "open": ltp, "high": ltp, "low": ltp}
            return None
        return s._api_call(_do, _default=None)

    def get_margin(s):
        def _do():
            resp = s._user_api.get_user_fund_margin("sec")
            d = resp.data if isinstance(resp.data, dict) else getattr(resp.data, 'to_dict', lambda: resp.data)()
            eq = d.get("equity", {})
            if not isinstance(eq, dict): eq = getattr(eq, 'to_dict', lambda: eq)() if hasattr(eq, 'to_dict') else {}
            av = float(eq.get("available_margin", 0) if isinstance(eq, dict) else getattr(eq, "available_margin", 0))
            us = float(eq.get("used_margin", 0) if isinstance(eq, dict) else getattr(eq, "used_margin", 0))
            return {"clear_cash": av, "net_margin_used": us, "collateral_used": 0.0, "collateral_available": av}
        return s._api_call(_do, _default={"clear_cash":0, "net_margin_used":0, "collateral_used":0, "collateral_available":0})

    def get_quote(s, exchange, segment, trading_symbol): 
        token = trading_symbol.split("_")[1] if "_" in trading_symbol else trading_symbol
        ltps = s.get_ltp([trading_symbol])
        val = ltps.get(trading_symbol, 0)
        return QT(bid=val, ask=val, ltp=val, volume=0, oi=0)

    def get_index_prev_close(s, underlying): return 0.0
    def get_positions(s):
        import upstox_client
        try:
            api = upstox_client.PortfolioApi(s._client)
            resp = api.get_positions()
            pos_list = []
            if hasattr(resp, 'data') and resp.data:
                for p in resp.data:
                    pos_list.append({
                        "symbol": getattr(p, "tradingsymbol", ""),
                        "qty": getattr(p, "quantity", 0),
                        "price": getattr(p, "average_price", 0),
                        "side": "BUY" if getattr(p, "quantity", 0) > 0 else "SELL"
                    })
            return pos_list
        except Exception as e:
            raise NotImplementedError(f"UpstoxAdapter get_positions failed or not fully implemented: {e}")

    def get_positions_for_user(s, segment=SG.FNO):
        return s.get_positions()

    def get_order_list(s, segment=SG.FNO, page=0, page_size=25):
        import upstox_client
        try:
            api = upstox_client.OrderApi(s._client)
            resp = api.get_order_book()
            o_list = []
            if hasattr(resp, 'data') and resp.data:
                for o in resp.data:
                    o_list.append({
                        "order_id": getattr(o, "order_id", ""),
                        "symbol": getattr(o, "tradingsymbol", ""),
                        "status": getattr(o, "status", ""),
                        "filled_qty": getattr(o, "filled_quantity", 0),
                        "average_price": getattr(o, "average_price", 0)
                    })
            return {"order_list": o_list}
        except Exception as e:
            raise NotImplementedError(f"UpstoxAdapter get_order_list failed or not fully implemented: {e}")

    def get_ohlc(s, symbols, segment="FNO"): return {sym: {"open":0, "high":0, "low":0, "close":0} for sym in symbols}

    def start_feed(s, main_loop, queue):
        import upstox_client
        try:
            from upstox_client.feeder.market_data_feeder import MarketDataFeeder
            print("UpstoxAdapter: Initializing MarketDataFeeder...", flush=True)
            def on_message(message): pass
            def on_open(): print("Upstox feed opened", flush=True)
            def on_error(error): print(f"Upstox feed error: {error}", flush=True)
            def on_close(): print("Upstox feed closed", flush=True)
            s._feeder = MarketDataFeeder(s._client)
            s._feeder.on_message = on_message
            s._feeder.on_open = on_open
            s._feeder.on_error = on_error
            s._feeder.on_close = on_close
            s._feeder.connect()
        except Exception as e:
            print(f"UpstoxAdapter start_feed scaffolding requires valid configuration: {e}", flush=True)
            raise NotImplementedError("UpstoxAdapter start_feed failed.")


class GrowwAdapter(BrokerAdapter):
    def __init__(s,cfg):s.cfg=cfg;s._ap=None;s._tk="";s._tm={};s._fd=None
    def _ensure_auth(s):
        if not s._tk:
            try:from growwapi import GrowwAPI
            except:return
            import os
            api_key=os.environ.get("GROWW_API_KEY","")
            totp_secret=os.environ.get("GROWW_TOTP_SECRET","")
            if not totp_secret:return
            for attempt in range(5):
                try:
                    totp_val=pyotp.TOTP(totp_secret).now();s._tk=GrowwAPI.get_access_token(api_key=api_key,totp=totp_val);s._ap=GrowwAPI(s._tk);return
                except Exception as e:
                    es=str(e);delay=min(2**attempt+1,30)
                    if "rate limit" in es.lower() or "429" in es:time.sleep(delay)
                    elif attempt<4:time.sleep(delay)
                    else:raise
    def _reauth(s):s._tk="";s._ap=None;s._ensure_auth()
    def _api_call(s,fn,*a,**kw):
        s._ensure_auth();default=kw.pop("_default",None)
        if s._ap is None:return default
        for attempt in range(3):
            try:return fn(*a,**kw)
            except Exception as e:
                ae=_GROWW_EXCEPTIONS.get("auth")
                re=_GROWW_EXCEPTIONS.get("rate_limit")
                te=_GROWW_EXCEPTIONS.get("timeout")
                if ae and isinstance(e,ae):s._reauth();continue
                if re and isinstance(e,re):time.sleep(2**attempt);continue
                if te and isinstance(e,te):time.sleep(1);continue
                le("API","_","ERR",str(e)[:80])
                raise
        return default
    def build_token_map(s):
        for attempt in range(3):
            try:s._ensure_auth()
            except:pass
            if s._ap is None:break
            try:
                instruments=s._ap.get_all_instruments()
                if hasattr(instruments,"to_dict"):instruments=instruments.to_dict("records")
                for inst in instruments:
                    sym,xtok=inst.get("trading_symbol","") or inst.get("tradingsymbol",""),inst.get("exchange_token")
                    if sym and xtok:s._tm[sym]=int(xtok)
                _six=set();s._lotmap={}
                for inst in instruments:
                    us=inst.get("underlying_symbol","");ls=int(inst.get("lot_size",0)or 0);fq=int(inst.get("freeze_quantity",0)or 0)
                    if us and us not in _six and us in s.cfg.get("INDICES",{}):
                        if ls:s.cfg["INDICES"][us]["lot"]=ls;s._lotmap[us]={"lot":ls,"freeze_quantity":fq}
                        if fq:s.cfg["INDICES"][us]["freeze_quantity"]=fq
                        _six.add(us)
                if s._tm:le("BOOT","_","TM",f"loaded {len(s._tm)} instruments")
                for ix in s.cfg.get("INDICES",{}):
                    if s.cfg["INDICES"][ix].get("enabled"):
                        lot=s.cfg["INDICES"][ix].get("lot",65);fq=s.cfg["INDICES"][ix].get("freeze_quantity",1800)
                        le("BOOT",ix,"CFG",f"lot={lot}|freeze={fq}")
                return
            except:pass
            if attempt<2:time.sleep(2**attempt)
    def get_instrument_info(s,underlying):
        return getattr(s,"_lotmap",{}).get(underlying)  # cached from the broker's instrument list at build_token_map
    def place_order(s,symbol,qty,price,side,order_type,reference_id,exchange="NSE",segment=SG.FNO,product=PR.NRML,validity=VL.DAY):
        if not symbol:return{"order_id":"","status":"REJECTED","error":"empty_symbol"}
        def _do():
            sn="BUY"if side.name=="BUY"else"SELL";ot=order_type.name if order_type.name in("LIMIT","MARKET","SL")else"LIMIT";vn="IOC"if validity.name=="IOC"else"DAY"
            resp=s._ap.place_order(validity=vn,exchange=exchange,order_type=ot,product=product.name,quantity=qty,segment=segment.name,trading_symbol=symbol,transaction_type=sn,price=price,order_reference_id=str(reference_id))
            return{"order_id":resp.get("groww_order_id",""),"status":resp.get("order_status","OPEN")}
        return s._api_call(_do,_default={"order_id":"","status":"API_UNAVAILABLE"})
    def cancel_order(s,broker_order_id,segment=SG.FNO):
        def _do():s._ap.cancel_order(groww_order_id=str(broker_order_id),segment=segment.name);return{"status":"CANCELLED"}
        return s._api_call(_do,_default={"status":"API_UNAVAILABLE"})
    def modify_order(s,broker_order_id,order_context,segment=SG.FNO,order_type=OT.LIMIT):
        def _do():s._ap.modify_order(groww_order_id=str(broker_order_id),quantity=order_context.get("quantity",0),price=order_context.get("price",0),trigger_price=order_context.get("trigger_price"),order_type=order_type.name if order_type.name in("LIMIT","MARKET","SL")else"LIMIT",segment=segment.name);return{"status":"OPEN"}
        return s._api_call(_do,_default={"status":"API_UNAVAILABLE"})
    def get_quote(s,exchange,segment,trading_symbol):
        def _do():
            q=s._ap.get_quote(trading_symbol=trading_symbol,exchange=exchange,segment=segment.name if hasattr(segment,"name")else segment)
            return QT(bid=float(q.get("bid_price",q.get("bid",0))),ask=float(q.get("offer_price",q.get("ask",0))),ltp=float(q.get("last_price",q.get("ltp",0))),volume=int(q.get("volume",0)),oi=int(q.get("open_interest",q.get("oi",0))),iv=float(q.get("implied_volatility",0)))
        return s._api_call(_do,_default=QT(bid=0,ask=0,ltp=0,volume=0,oi=0))
    def get_ltp(s,symbols):
        def _do():
            seg="FNO";exs=tuple(f"NSE_{sym}"for sym in symbols);resp=s._ap.get_ltp(exchange_trading_symbols=exs,segment=seg)
            return{sym:float(resp.get(f"NSE_{sym}",{}).get("last_price",0)if isinstance(resp.get(f"NSE_{sym}",{}),dict)else resp.get(f"NSE_{sym}",0))for sym in symbols}
        return s._api_call(_do,_default={sym:0 for sym in symbols})
    def get_ohlc(s,symbols,segment="FNO"):
        def _do():
            seg=segment if isinstance(segment,str) else (segment.name if hasattr(segment,"name") else "FNO")
            exs=tuple(f"NSE_{sym.split(':')[-1]}"for sym in symbols);resp=s._ap.get_ohlc(exchange_trading_symbols=exs,segment=seg);result={}
            for sym in symbols:
                u=sym.split(":")[-1]if":"in sym else sym;k=f"NSE_{u}"
                d=resp.get(k,{})
                result[sym]={"open":float(d.get("open",d.get("o",0))),"high":float(d.get("high",d.get("h",0))),"low":float(d.get("low",d.get("l",0))),"close":float(d.get("close",d.get("c",0)))}
            return result
        return s._api_call(_do,_default={sym:{"open":0,"high":0,"low":0,"close":0}for sym in symbols})
    def get_option_chain(s,u,expiry=None):
        def _do():
            if expiry:return s._ap.get_option_chain(exchange="NSE",underlying=u,expiry_date=expiry)
            _exps=s._ap.get_expiries(underlying_symbol=u,exchange="NSE")
            if isinstance(_exps,dict):_exps=_exps.get("expiries",[])
            return s._ap.get_option_chain(exchange="NSE",underlying=u,expiry_date=_exps[0])if _exps else{"strikes":{}}
        return s._api_call(_do,_default={"strikes":{}})
    def get_expiry_dates(s,underlying):
        def _do(): return s._ap.get_expiries(underlying_symbol=underlying,exchange="NSE").get("expiries", [])
        return s._api_call(_do,_default=[])
    def get_index_tick(s,underlying)->dict|None:
        def _do():
            q=s._ap.get_quote(trading_symbol=underlying,exchange="NSE",segment="CASH")
            return{"underlying":underlying,"ltp":float(q.get("last_price",0)),"open":float(q.get("open",0)),"high":float(q.get("high",0)),"low":float(q.get("low",0))}
        return s._api_call(_do,_default=None)
    def get_index_prev_close(s,underlying)->float:
        def _do():
            q=s._ap.get_quote(trading_symbol=underlying,exchange="NSE",segment="CASH")
            ohlc=q.get("ohlc",{})if isinstance(q.get("ohlc"),dict)else{}
            pc=float(ohlc.get("close",0)or q.get("previous_close",0)or 0)
            if pc>0:return pc
            today=datetime.now(IST).date()
            for d_off in range(1,8):
                day=today-td(days=d_off)
                if day.weekday()>=5:continue
                st=f"{day.strftime('%Y-%m-%d')} 09:15:00";en=f"{day.strftime('%Y-%m-%d')} 15:30:00"
                try:
                    cint=getattr(s._ap,'CANDLE_INTERVAL_DAY','1day')
                    resp=s._ap.get_historical_candles(exchange="NSE",segment="CASH",groww_symbol=f"NSE-{underlying}",start_time=st,end_time=en,candle_interval=cint)
                    candles=resp.get("candles",[])if isinstance(resp,dict)else[]
                    if candles:
                        c=candles[-1]
                        if isinstance(c,(list,tuple))and len(c)>=5:return float(c[4])
                except:pass
            ohlc_r=s.get_ohlc([underlying],segment="CASH").get(underlying,{})
            return float(ohlc_r.get("close",0))
        return float(s._api_call(_do,_default=0)or 0)
    def get_positions(s):
        def _do():return s._ap.get_positions_for_user(segment="FNO").get("positions",[])
        return s._api_call(_do,_default=[])
    def get_positions_for_user(s,segment=SG.FNO):return s._api_call(lambda:s._ap.get_positions_for_user(segment=segment.name).get("positions",[]),_default=[])
    def get_order_list(s,segment=SG.FNO,page=0,page_size=25):
        def _do():return s._ap.get_order_list(segment=segment.name,page=page,page_size=page_size)
        return s._api_call(_do,_default={"order_list":[]})
    def get_margin(s):
        def _do():
            m=s._ap.get_available_margin_details()
            return{"clear_cash":float(m.get("clear_cash",m.get("available_cash",0))),"net_margin_used":float(m.get("net_margin_used",m.get("net_fno_margin_used",0))),"collateral_used":float(m.get("collateral_used",0)),"collateral_available":float(m.get("collateral_available",0)),"fno_margin_details":m.get("fno_margin_details",{})}
        return s._api_call(_do,_default={"clear_cash":0,"net_margin_used":0,"collateral_used":0,"collateral_available":0,"fno_margin_details":{}})
    def _sub(s,method,*a,**kw):
        if s._fd is None:return
        try:getattr(s._fd,method)(*a,**{**kw,"on_data_received":kw["cb"]})
        except:pass
    def subscribe_ltp(s,tokens,cb):
        insts=[{"exchange":"NSE","segment":"FNO","exchange_token":str(t)}for t in tokens];s._sub("subscribe_ltp",insts,cb=cb)
    def subscribe_index_value(s,syms,cb):
        insts=[i for i in[{"exchange":"NSE","segment":"CASH","exchange_token":s._tm.get(sym,"")}for sym in syms]if i["exchange_token"]];s._sub("subscribe_index_value",insts,cb=cb)if insts else None
    def subscribe_fno_order_updates(s,cb):s._sub("subscribe_fno_order_updates",cb=cb)
    def subscribe_fno_position_updates(s,cb):s._sub("subscribe_fno_position_updates",cb=cb)
    def start_feed(s,main_loop,queue:aio.Queue):
        try:
            s._fd=None
            if hasattr(s._ap,"feed"):s._ap.feed=None
            s._ap.feed=GrowwFeed(s._ap);s._fd=s._ap.feed
        except Exception as e:le("FEED","_","FCE",str(e));return
        def _on_order(meta):
            payload=s._fd.get_fno_order_update() if s._fd else None
            if payload:main_loop.call_soon_threadsafe(lambda d: queue.put_nowait(d) if queue.qsize()<queue.maxsize else le("FEED","_","QF","ord drop"),{"type":"order_update","data":payload})
        def _on_position(meta):
            payload=s._fd.get_fno_position_update() if s._fd else None
            if payload:main_loop.call_soon_threadsafe(lambda d: queue.put_nowait(d) if queue.qsize()<queue.maxsize else le("FEED","_","QF","pos drop"),{"type":"position_update","data":payload})
        s._ap.feed.subscribe_fno_order_updates(on_data_received=_on_order)
        s._ap.feed.subscribe_fno_position_updates(on_data_received=_on_position)
        it=[{"exchange":"NSE","segment":"CASH","exchange_token":str(tok)} for idx in s.cfg.get("INDICES",{}) if s.cfg["INDICES"][idx].get("enabled",False) and (tok:=s._tm.get(idx,""))]
        if it:
            try:
                _ti={str(s._tm.get(ix,"")):ix for ix in s.cfg.get("INDICES",{})if s.cfg["INDICES"][ix].get("enabled",False)}
                def _on_idx(meta):
                    raw=s._fd.get_index_value() if s._fd else {}
                    for ex,segs in raw.items():
                        for seg,toks in segs.items():
                            for tok,val in toks.items():
                                if isinstance(val,dict) and val.get("value",0)>0 and (ix:=_ti.get(str(tok))):
                                    main_loop.call_soon_threadsafe(lambda d: queue.put_nowait(d) if queue.qsize()<queue.maxsize else None,{"type":"index_tick","data":{"underlying":ix,"ltp":val.get("value",0),"open":0,"high":0,"low":0}})
                s._fd.subscribe_index_value(it,on_data_received=_on_idx)
                le("FEED","_","IS",f"subscribed {len(it)} index ticks")
            except Exception as e:le("FEED","_","ISF",str(e))
        def _consume():
            loop=aio.new_event_loop();aio.set_event_loop(loop)
            try:s._ap.feed.consume()
            except Exception as e:le("FEED","_","FDE",str(e))
        threading.Thread(target=_consume,daemon=True).start()
class SimulatedClock:
    def __init__(self):
        import time as _real_time_mod
        self._t_start = _real_time_mod.time()
        self._m_start = _real_time_mod.monotonic()
        self._offset = 0.0
    def time(self):
        import time as _real_time_mod
        return _real_time_mod.time() + self._offset
    def monotonic(self):
        import time as _real_time_mod
        return _real_time_mod.monotonic() + self._offset
    def now(self):
        from datetime import datetime, timezone, timedelta
        IST = timezone(timedelta(hours=5, minutes=30))
        return datetime.fromtimestamp(self.time(), IST)
    def advance(self, secs):
        self._offset += secs

class DryRunAdapter(GrowwAdapter):
    """Drop-in replacement for GrowwAdapter (GrowwLiveAdapter) for dry-run/simulation mode.
    Overrides order/placement methods to simulate fills.  Read-only methods
    (get_quote, get_option_chain, etc.) pass through to the real broker API.
    Index ticks come from real WebSocket feed; order/position updates are simulated.
    All signals, orders, and fills are logged as JSON-lines to a dedicated log file.
    """
    def __init__(s,cfg,log_path="dry_run.log",state_file="paper_state.json"):
        super().__init__(cfg)
        s.clock = SimulatedClock()
        s._dr_positions={}
        s._state_file = state_file
        try:
            with open(s._state_file,"r") as f: s._dr_positions = json.load(f)
        except: pass
        s._dr_capital=cfg.get("TOTAL_CAPITAL",750000)
        s._dr_margin={"clear_cash":s._dr_capital,"equity":s._dr_capital,"net_margin_used":0,"collateral_used":0,"collateral_available":s._dr_capital*0.5,"fno_margin_details":{}}
        s._dr_log_path=log_path
        s._dr_seq=0
        s._dr_filled_px={}  # track fill prices by mock_id for OSM
    def _dr_log(s,rec):
        rec["ts"]=datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S")
        try:
            with open(s._dr_log_path,"a") as f:f.write(json.dumps(rec)+"\n")
        except:pass
    def _dr_log_signal(s,strategy_id,spot,legs,credit):
        s._dr_log({"event":"SIGNAL","sid":strategy_id,"spot":round(spot,2),"legs":legs,"credit":round(credit,2)})
    def _dr_log_order(s,ref,sym,side,qty,limit,bid,ask):
        s._dr_log({"event":"ORDER","ref":ref,"sym":sym,"side":side,"qty":qty,"limit":round(limit,2),"bid":round(bid,2),"ask":round(ask,2)})
    def _dr_log_fill(s,ref,fill_px,would_fill,slippage_bps):
        s._dr_log({"event":"FILL","ref":ref,"fill_px":round(fill_px,2),"would_fill":would_fill,"slippage_bps":round(slippage_bps,2)})
    def _dr_log_cancel(s,ref):
        s._dr_log({"event":"CANCEL","ref":ref})
    def _dr_log_snapshot(s,n_pos):
        s._dr_log({"event":"SNAPSHOT","positions":n_pos})
    def _dr_log_margin(s):
        total_used=0
        for p in s._dr_positions.values():
            total_used+=abs(p.get("qty",0))*p.get("price",0)*0.12
        s._dr_margin["net_margin_used"]=total_used
        s._dr_margin["clear_cash"]=s._dr_capital-total_used
        s._dr_margin["collateral_available"]=max(0,s._dr_capital*0.5-total_used)
        s._dr_log({"event":"MARGIN","cash":s._dr_margin["clear_cash"],"used":total_used})
    def place_order(s,symbol,qty,price,side,order_type,reference_id,exchange="NSE",segment=SG.FNO,product=PR.NRML,validity=VL.DAY):
        s.clock.advance(0.1)
        if not symbol:return{"order_id":"","status":"REJECTED","error":"empty_symbol"}
        s._dr_seq+=1;mock_id=f"DR_{s._dr_seq:06d}"
        st_name="BUY"if side.name=="BUY"else"SELL"
        q=s._fetch_quote(exchange,segment,symbol)
        bid,ask=q.bid,q.ask
        s._dr_log_order(reference_id,symbol,st_name,qty,price,bid,ask)
        would_fill,fill_px,slip=s._simulate_fill(side,order_type,price,bid,ask)
        if would_fill:
            # Track net position with signed qty (BUY=+qty, SELL=-qty)
            cur=s._dr_positions.get(symbol,{})
            cur_qty=cur.get("qty",0)
            is_buy = (side == SD.BUY) or (getattr(side, "name", "") == "BUY") or (str(side) == "BUY")
            delta=qty if is_buy else -qty
            new_qty=cur_qty+delta
            if cur_qty != 0:
                if (cur_qty > 0) == (delta > 0):
                    old_val = cur.get("avg_price", 0) * abs(cur_qty)
                    new_val = fill_px * abs(delta)
                    avg = (old_val + new_val) / (abs(cur_qty) + abs(delta))
                else:
                    avg = cur.get("avg_price", fill_px)
            else:
                avg = fill_px
            s._dr_positions[symbol]={"trading_symbol":symbol,"symbol":symbol,"qty":new_qty,"quantity":new_qty,"side":st_name,"price":fill_px,"avg_price":avg,"product":product.name}
            try:
                with open(s._state_file,"w") as f: json.dump(s._dr_positions, f)
            except: pass
            s._dr_log_fill(reference_id,fill_px,would_fill,slip)
            s._dr_filled_px[mock_id]=fill_px
            return{"order_id":mock_id,"status":"FILLED","fill_price":fill_px,"filled_qty":qty}
        else:
            s._dr_log_fill(reference_id,price,False,0)
            return{"order_id":mock_id,"status":"OPEN","fill_price":0,"filled_qty":0}
    def _simulate_fill(s,side,order_type,limit_price,bid,ask):
        import random
        if not hasattr(s, "_rng"):
            s._rng = random.Random(42)
            
        ot_name=order_type.name if hasattr(order_type,"name")else str(order_type)
        is_buy = (side == SD.BUY) or (getattr(side, "name", "") == "BUY") or (str(side) == "BUY")
        
        limit_fill_prob = s.cfg.get("EXECUTION_CONFIG", {}).get("limit_fill_probability", 1.0)
        random_slippage = s.cfg.get("EXECUTION_CONFIG", {}).get("random_slippage", False)
        
        if ot_name != "MARKET" and limit_fill_prob < 1.0:
            if s._rng.random() > limit_fill_prob:
                return False, 0, 0
            
        if ot_name=="MARKET":
            fill_px=ask if is_buy else bid
            if fill_px<=0:
                fill_px=limit_price
                slippage_ticks = s.cfg.get("EXECUTION_CONFIG", {}).get("market_slippage_ticks", 1)
                slip = slippage_ticks * 0.05
                if is_buy:
                    fill_px = fill_px + slip
                else:
                    fill_px = fill_px - slip
            else:
                slippage_bps = s.cfg.get("EXECUTION_CONFIG", {}).get("market_slippage_bps", 50)
                slip = fill_px * (slippage_bps / 10000)
                if is_buy:
                    fill_px = fill_px + slip
                else:
                    fill_px = fill_px - slip
            fill_px = max(0.05, round(round(fill_px / 0.05) * 0.05, 2))
            return True,fill_px,slip
            
        if limit_price<=0:return False,0,0
        if is_buy and ask>0:
            if limit_price>=ask:
                if random_slippage:
                    slip = 0.05 if ask < 10 else (0.05 + s._rng.random() * 0.20)
                else:
                    slip = 0.05
                fill_px = min(limit_price, ask + slip)
                fill_px = max(0.05, round(round(fill_px / 0.05) * 0.05, 2))
                slip_bps=(fill_px-ask)/ask*10000 if ask>0 else 0
                return True,round(fill_px,2),slip_bps
            return False,0,0
        if (not is_buy) and bid>0:
            if limit_price<=bid:
                if random_slippage:
                    slip = 0.05 if bid < 10 else (0.05 + s._rng.random() * 0.20)
                else:
                    slip = 0.05
                fill_px = max(limit_price, bid - slip)
                fill_px = max(0.05, round(round(fill_px / 0.05) * 0.05, 2))
                slip_bps=(bid-fill_px)/bid*10000 if bid>0 else 0
                return True,round(fill_px,2),slip_bps
            return False,0,0
        return False,0,0
    def _fetch_quote(s,exchange,segment,symbol):
        s.clock.advance(0.05)
        try:
            q=super().get_quote(exchange,segment,symbol)
            if q and(q.bid>0 or q.ask>0):return q
        except:pass
        return QT(bid=0,ask=0,ltp=0,volume=0,oi=0)
    def cancel_order(s,broker_order_id,segment=SG.FNO):
        s.clock.advance(0.1)
        s._dr_log_cancel(str(broker_order_id));return{"status":"CANCELLED"}
    def get_positions(s):
        s.clock.advance(0.05)
        s._dr_log_snapshot(len(s._dr_positions))
        return[{"trading_symbol":v.get("trading_symbol",""),"symbol":v.get("symbol",""),"quantity":v.get("qty",0),"qty":v.get("qty",0),"side":v.get("side","BUY"),"price":v.get("price",0),"avg_price":v.get("avg_price",0),"product":v.get("product","NRML")}for v in s._dr_positions.values()]
    def get_positions_for_user(s,segment=SG.FNO):
        return s.get_positions()
    def get_margin(s):
        s.clock.advance(0.05)
        s._dr_log_margin();return dict(s._dr_margin)
    def get_quote(s,exchange,segment,trading_symbol):
        s.clock.advance(0.05)
        return super().get_quote(exchange,segment,trading_symbol)
    def get_ltp(s,symbols):
        s.clock.advance(0.05)
        return super().get_ltp(symbols)
    def get_ohlc(s,symbols,segment="FNO"):
        s.clock.advance(0.05)
        return super().get_ohlc(symbols,segment)
    def get_option_chain(s,u,expiry=None):
        s.clock.advance(0.05)
        return super().get_option_chain(u,expiry)
    def get_expiry_dates(s,underlying):
        s.clock.advance(0.05)
        return super().get_expiry_dates(underlying)
    def get_index_tick(s,underlying):
        s.clock.advance(0.05)
        return super().get_index_tick(underlying)
    def get_index_prev_close(s,underlying):
        s.clock.advance(0.05)
        return super().get_index_prev_close(underlying)
    def get_order_list(s,segment=SG.FNO,page=0,page_size=25):
        s.clock.advance(0.05)
        return{"order_list":[]}
    def modify_order(s,broker_order_id,order_context,segment=SG.FNO,order_type=OT.LIMIT):
        s.clock.advance(0.1)
        s._dr_log({"event":"MODIFY","ref":str(broker_order_id),"ctx":{k:v for k,v in order_context.items() if k!="trigger_price"}})
        new_px=order_context.get("price")or order_context.get("limit_price",0)
        if new_px>0:s._dr_filled_px[str(broker_order_id)]=new_px
        return{"status":"OPEN"}
    def build_token_map(s):
        try:super().build_token_map()
        except:pass
        if not getattr(s, '_tm', None): s._tm = {"NIFTY": "NSE_INDEX|Nifty 50", "BANKNIFTY": "NSE_INDEX|Nifty Bank"}
    def close(s):
        if hasattr(s, "_dr_feed_stop"):
            s._dr_feed_stop.set()
    def start_feed(s,main_loop,queue):
        s._mr=main_loop;s._dr_feed_stop=threading.Event()
        enabled=[ix for ix in s.cfg.get("INDICES",{}) if s.cfg["INDICES"][ix].get("enabled",False)]
        if getattr(s, "_ap", None) is not None and GrowwFeed is not None:
            try:
                s._fd=None
                if hasattr(s._ap,"feed"):s._ap.feed=None
                s._ap.feed=GrowwFeed(s._ap);s._fd=s._ap.feed
            except Exception as e:
                le("FEED","_","FCE",f"dry-run websocket connection failed: {e}")
                s._start_polling_feed(main_loop, queue, enabled)
                return

            it=[{"exchange":"NSE","segment":"CASH","exchange_token":str(tok)} for idx in s.cfg.get("INDICES",{}) if s.cfg["INDICES"][idx].get("enabled",False) and (tok:=s._tm.get(idx,""))]
            if it:
                try:
                    _ti={str(s._tm.get(ix,"")):ix for ix in s.cfg.get("INDICES",{})if s.cfg["INDICES"][ix].get("enabled",False)}
                    def _on_idx(meta):
                        raw=s._fd.get_index_value() if s._fd else {}
                        for ex,segs in raw.items():
                            for seg,toks in segs.items():
                                for tok,val in toks.items():
                                    if isinstance(val,dict) and val.get("value",0)>0 and (ix:=_ti.get(str(tok))):
                                        main_loop.call_soon_threadsafe(lambda d: queue.put_nowait(d) if queue.qsize()<queue.maxsize else None,{"type":"index_tick","data":{"underlying":ix,"ltp":val.get("value",0),"open":0,"high":0,"low":0}})
                        main_loop.call_soon_threadsafe(lambda: queue.put_nowait({"type":"heartbeat"}))
                    s._fd.subscribe_index_value(it,on_data_received=_on_idx)
                    le("FEED","_","IS",f"dry-run: subscribed websocket for {len(it)} index ticks")
                except Exception as e:
                    le("FEED","_","ISF",f"dry-run websocket sub error: {e}")
            
            def _consume():
                loop=aio.new_event_loop();aio.set_event_loop(loop)
                try:s._ap.feed.consume()
                except Exception as e:le("FEED","_","FDE",f"dry-run websocket consume error: {e}")
            threading.Thread(target=_consume,daemon=True).start()
        else:
            s._start_polling_feed(main_loop, queue, enabled)

    def _start_polling_feed(s, main_loop, queue, enabled):
        def _poll():
            while not s._dr_feed_stop.is_set():
                s.clock.advance(3.0)
                for ix in enabled:
                    try:
                        tick=super().get_index_tick(ix)
                        if tick and tick.get("ltp",0)>0:
                            main_loop.call_soon_threadsafe(lambda d: queue.put_nowait(d) if queue.qsize()<queue.maxsize else None,{"type":"index_tick","data":tick})
                    except:pass
                main_loop.call_soon_threadsafe(lambda: queue.put_nowait({"type":"heartbeat"}))
                for _ in range(30):
                    if s._dr_feed_stop.is_set():return
                    time.sleep(0.1)
        threading.Thread(target=_poll,daemon=True).start()
        le("FEED","_","IS",f"dry-run: polling {len(enabled)} indices every 3s")
DryRunLiveAdapter=DryRunAdapter

class DhanAdapter(BrokerAdapter):
    def __init__(s, cfg):
        s.cfg = cfg
        s._ix_map = {"NIFTY": "13", "BANKNIFTY": "25"}
        s._ensure_auth()
        s._fd = None
        s._tm = {}

    def _ensure_auth(s):
        import os
        client_id = os.environ.get("DHAN_CLIENT_ID", "")
        access_token = os.environ.get("DHAN_ACCESS_TOKEN", "")
        if client_id and access_token:
            try:
                from dhanhq import dhanhq, DhanContext
                # Try v2 initialization first, fallback to v1
                try:
                    ctx = DhanContext(client_id, access_token)
                    s._client = dhanhq(ctx)
                except Exception:
                    s._client = dhanhq(client_id, access_token)
            except Exception as e:
                s._client = None
                print(f"BOOT|AUTH|ERR|Dhan initialization error: {e}", flush=True)
        else:
            s._client = None

    def _api_call(s, fn, *a, **kw):
        default = kw.pop("_default", None)
        if not getattr(s, "_client", None):
            s._ensure_auth()
        if not getattr(s, "_client", None):
            return default
        for attempt in range(3):
            try:
                return fn(*a, **kw)
            except Exception as e:
                es = str(e)
                if "401" in es or "Unauthorized" in es:
                    s._ensure_auth()
                    continue
                if attempt < 2:
                    time.sleep(2**attempt)
                    continue
                from strategy import le
                le("API", "_", "ERR", es[:150])
                raise
        return default

    def build_token_map(s):
        s._tm = {"NIFTY": "13", "BANKNIFTY": "25"}

    _instrument_cache = {}
    def get_instrument_info(s, symbol):
        import urllib.request, csv
        if not s._instrument_cache:
            try:
                req = urllib.request.Request("https://images.dhan.co/api-data/api-scrip-master.csv", headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    lines = resp.read().decode('utf-8').splitlines()
                    for row in csv.DictReader(lines):
                        custom_sym = row.get("SEM_CUSTOM_SYMBOL", "")
                        trade_sym = row.get("SEM_TRADING_SYMBOL", "")
                        lot = int(float(row.get("SEM_LOT_UNITS", row.get("SEM_LOT_QTY", 0)) or 0))
                        exp = row.get("SEM_EXPIRY_DATE", "").split(" ")[0] if row.get("SEM_EXPIRY_DATE") else ""
                        info = {"lot": lot, "freeze_quantity": 0, "expiry": exp}
                        if custom_sym: s._instrument_cache[custom_sym] = info
                        if trade_sym: s._instrument_cache[trade_sym] = info
                        # Index name -> only map to an F&O row (lot>0); the index SPOT row has lot 0
                        # and would otherwise shadow the real contract lot for get_instrument_info("NIFTY").
                        if row.get("SM_SYMBOL_NAME") and lot > 0: s._instrument_cache[row.get("SM_SYMBOL_NAME")] = info
            except: pass
        if symbol in s._instrument_cache:
            return s._instrument_cache[symbol]
        return {"lot": getattr(s, "cfg", {}).get("INDICES", {}).get(symbol, {}).get("lot", 65), "freeze_quantity": 0}

    def place_order(s, symbol, qty, price, side, order_type, reference_id, exchange="NSE", segment=SG.FNO, product=PR.NRML, validity=VL.DAY):
        def _do():
            security_id = symbol.split("_")[1] if "_" in symbol else symbol
            
            if segment == SG.FNO or (hasattr(segment, "name") and segment.name == "FNO") or str(segment) == "SG.FNO":
                exchange_segment = "NSE_FNO"
            elif exchange == "BSE":
                exchange_segment = "BSE_EQ"
            else:
                exchange_segment = "NSE_EQ"
            
            txn = "BUY" if (side.name if hasattr(side, "name") else str(side)) == "BUY" else "SELL"
            
            ot = order_type.name if hasattr(order_type, "name") else str(order_type)
            if ot == "MARKET":
                ot_str = "MARKET"
            elif ot == "LIMIT":
                ot_str = "LIMIT"
            elif ot in ("SL", "STOP_LOSS"):
                ot_str = "STOP_LOSS"
            elif ot == "STOP_LOSS_MARKET":
                ot_str = "STOP_LOSS_MARKET"
            else:
                ot_str = "LIMIT"
            
            prod = product.name if hasattr(product, "name") else str(product)
            if prod == "MIS":
                prod_str = "INTRADAY"
            elif prod == "CNC":
                prod_str = "CNC"
            else:
                prod_str = "MARGIN"
                
            val_name = validity.name if hasattr(validity, "name") else str(validity)
            val_str = val_name if val_name in ("DAY", "IOC") else "DAY"
            
            price_val = float(price) if ot_str != "MARKET" else 0.0
            
            resp = s._client.place_order(
                security_id=security_id,
                exchange_segment=exchange_segment,
                transaction_type=txn,
                quantity=int(qty),
                order_type=ot_str,
                product_type=prod_str,
                price=price_val,
                validity=val_str
            )
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data", {}) if isinstance(d.get("data"), dict) else d
            order_id = data.get("orderId") or data.get("order_id") or ""
            status = data.get("orderStatus") or data.get("order_status") or d.get("status") or "OPEN"
            return {"order_id": order_id, "status": status}
        return s._api_call(_do, _default={"order_id": "", "status": "API_UNAVAILABLE"})

    def cancel_order(s, broker_order_id, segment=SG.FNO):
        def _do():
            resp = s._client.cancel_order(order_id=str(broker_order_id))
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            status = d.get("status", "")
            return {"status": "CANCELLED" if status == "success" else status}
        return s._api_call(_do, _default={"status": "API_UNAVAILABLE"})

    def modify_order(s, broker_order_id, order_context, segment=SG.FNO, order_type=OT.LIMIT):
        def _do():
            ot = order_type.name if hasattr(order_type, "name") else str(order_type)
            if ot == "MARKET":
                ot_str = "MARKET"
            elif ot in ("SL", "STOP_LOSS"):
                ot_str = "STOP_LOSS"
            elif ot == "STOP_LOSS_MARKET":
                ot_str = "STOP_LOSS_MARKET"
            else:
                ot_str = "LIMIT"
                
            resp = s._client.modify_order(
                order_id=str(broker_order_id),
                order_type=ot_str,
                quantity=int(order_context.get("quantity", 0)),
                price=float(order_context.get("price", 0)),
                trigger_price=float(order_context.get("trigger_price", 0.0)),
                disclosed_quantity=0,
                validity=order_context.get("validity", "DAY"),
                leg_name="ENTRY_LEG"
            )
            return {"status": "OPEN"}
        return s._api_call(_do, _default={"status": "API_UNAVAILABLE"})

    def get_option_chain(s, u, expiry=None):
        def _do():
            und_id = s._ix_map.get(u, "13")
            segment = "IDX_I"
            exp = expiry or s.get_expiry_dates(u)[0]
            
            resp = s._client.option_chain(
                under_security_id=int(und_id),
                under_exchange_segment=segment,
                expiry=exp
            )
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data", {})
            if not isinstance(data, dict):
                data = getattr(data, 'to_dict', lambda: {})()
            
            oc = data.get("oc", {})
            if not isinstance(oc, dict):
                oc = getattr(oc, 'to_dict', lambda: {})()
            
            strikes_data = {}
            for strike_key, strike_row in oc.items():
                if not isinstance(strike_row, dict):
                    strike_row = getattr(strike_row, 'to_dict', lambda: {})()
                try:
                    sk_val = float(strike_key)
                    sk = str(int(sk_val))
                except:
                    continue
                
                if sk not in strikes_data:
                    strikes_data[sk] = {}
                
                for opt_key, opt_type in [("ce", "CE"), ("pe", "PE"), ("CE", "CE"), ("PE", "PE")]:
                    opt = strike_row.get(opt_key)
                    if not opt:
                        continue
                    if not isinstance(opt, dict):
                        opt = getattr(opt, 'to_dict', lambda: {})()
                    
                    sec_id = opt.get("security_id") or opt.get("securityId")
                    if not sec_id:
                        continue
                    
                    ltp = float(opt.get("last_price") or opt.get("lastPrice") or 0.0)
                    bid = float(opt.get("bid_price") or opt.get("bidPrice") or opt.get("bid") or ltp)
                    ask = float(opt.get("ask_price") or opt.get("askPrice") or opt.get("ask") or ltp)
                    vol = int(opt.get("volume") or opt.get("volume_traded") or 0)
                    oi = int(opt.get("oi") or opt.get("openInterest") or 0)
                    
                    gk = opt.get("greeks", {})
                    if not isinstance(gk, dict):
                        gk = getattr(gk, 'to_dict', lambda: {})()
                    
                    delta = float(gk.get("delta") or 0.5)
                    theta = float(gk.get("theta") or 0.0)
                    vega = float(gk.get("vega") or 0.0)
                    iv = float(opt.get("implied_volatility") or opt.get("impliedVolatility") or 0.0)
                    
                    sym = f"{u}_{sec_id}_{sk}{opt_type}"
                    strikes_data[sk][opt_type] = {
                        "trading_symbol": sym,
                        "ltp": ltp,
                        "bid": bid,
                        "ask": ask,
                        "volume": vol,
                        "oi": oi,
                        "greeks": {
                            "delta": delta,
                            "theta": theta,
                            "vega": vega,
                            "iv": iv
                        }
                    }
            return {"strikes": strikes_data, "_expiry": exp}
        return s._api_call(_do, _default={"strikes": {}})

    def get_expiry_dates(s, underlying):
        def _do():
            und_id = s._ix_map.get(underlying, "13")
            segment = "IDX_I"
            resp = s._client.expiry_list(
                under_security_id=int(und_id),
                under_exchange_segment=segment
            )
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data")
            if isinstance(data, list):
                return sorted(data)
            elif isinstance(resp, list):
                return sorted(resp)
            return []
        return s._api_call(_do, _default=[])

    def get_ltp(s, symbols):
        def _do():
            symbol_to_seg_id = {}
            securities = {}
            for sym in symbols:
                sec_id = sym.split("_")[1] if "_" in sym else sym
                if sec_id in ("NIFTY", "13"):
                    actual_id = "13"
                    seg = "IDX_I"
                elif sec_id in ("BANKNIFTY", "25"):
                    actual_id = "25"
                    seg = "IDX_I"
                else:
                    actual_id = sec_id
                    seg = "NSE_FNO"
                
                symbol_to_seg_id[sym] = (seg, actual_id)
                if seg not in securities:
                    securities[seg] = []
                securities[seg].append(int(actual_id))
            
            resp = s._client.ticker_data(securities)
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data", {})
            if not isinstance(data, dict):
                data = getattr(data, 'to_dict', lambda: {})()
            
            res = {}
            for sym in symbols:
                seg, actual_id = symbol_to_seg_id[sym]
                seg_data = data.get(seg, {})
                if not isinstance(seg_data, dict):
                    seg_data = getattr(seg_data, 'to_dict', lambda: {})()
                sec_data = seg_data.get(str(actual_id)) or seg_data.get(int(actual_id))
                if sec_data:
                    if not isinstance(sec_data, dict):
                        sec_data = getattr(sec_data, 'to_dict', lambda: {})()
                    val = sec_data.get("last_price") or sec_data.get("lastPrice") or 0.0
                    res[sym] = float(val)
                else:
                    res[sym] = 0.0
            return res
        return s._api_call(_do, _default={sym: 0 for sym in symbols})

    def get_ohlc(s, symbols, segment="FNO"):
        def _do():
            symbol_to_seg_id = {}
            securities = {}
            for sym in symbols:
                sec_id = sym.split("_")[1] if "_" in sym else sym
                if sec_id in ("NIFTY", "13"):
                    actual_id = "13"
                    seg = "IDX_I"
                elif sec_id in ("BANKNIFTY", "25"):
                    actual_id = "25"
                    seg = "IDX_I"
                else:
                    actual_id = sec_id
                    seg = "NSE_FNO"
                
                symbol_to_seg_id[sym] = (seg, actual_id)
                if seg not in securities:
                    securities[seg] = []
                securities[seg].append(int(actual_id))
            
            resp = s._client.ohlc_data(securities)
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data", {})
            if not isinstance(data, dict):
                data = getattr(data, 'to_dict', lambda: {})()
            
            res = {}
            for sym in symbols:
                seg, actual_id = symbol_to_seg_id[sym]
                seg_data = data.get(seg, {})
                if not isinstance(seg_data, dict):
                    seg_data = getattr(seg_data, 'to_dict', lambda: {})()
                sec_data = seg_data.get(str(actual_id)) or seg_data.get(int(actual_id))
                if sec_data:
                    if not isinstance(sec_data, dict):
                        sec_data = getattr(sec_data, 'to_dict', lambda: {})()
                    res[sym] = {
                        "open": float(sec_data.get("open") or sec_data.get("open_price") or 0.0),
                        "high": float(sec_data.get("high") or sec_data.get("high_price") or 0.0),
                        "low": float(sec_data.get("low") or sec_data.get("low_price") or 0.0),
                        "close": float(sec_data.get("close") or sec_data.get("close_price") or 0.0)
                    }
                else:
                    res[sym] = {"open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0}
            return res
        return s._api_call(_do, _default={sym: {"open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0} for sym in symbols})

    def get_quote(s, exchange, segment, trading_symbol):
        def _do():
            sec_id = trading_symbol.split("_")[1] if "_" in trading_symbol else trading_symbol
            if sec_id in ("NIFTY", "13"):
                actual_id = "13"
                seg = "IDX_I"
            elif sec_id in ("BANKNIFTY", "25"):
                actual_id = "25"
                seg = "IDX_I"
            else:
                actual_id = sec_id
                seg = "NSE_FNO"
            
            securities = {seg: [int(actual_id)]}
            resp = s._client.quote_data(securities)
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data", {})
            if not isinstance(data, dict):
                data = getattr(data, 'to_dict', lambda: {})()
            
            seg_data = data.get(seg, {})
            if not isinstance(seg_data, dict):
                seg_data = getattr(seg_data, 'to_dict', lambda: {})()
            
            sec_data = seg_data.get(str(actual_id)) or seg_data.get(int(actual_id))
            if sec_data:
                if not isinstance(sec_data, dict):
                    sec_data = getattr(sec_data, 'to_dict', lambda: {})()
                
                ltp = float(sec_data.get("last_price") or sec_data.get("lastPrice") or 0.0)
                depth = sec_data.get("depth", {}) or sec_data.get("depth_list", {})
                if not isinstance(depth, dict):
                    depth = getattr(depth, 'to_dict', lambda: {})()
                
                buy_list = depth.get("buy") or depth.get("buy_depth", [])
                sell_list = depth.get("sell") or depth.get("sell_depth", [])
                
                bid = ltp
                if buy_list and len(buy_list) > 0:
                    first_buy = buy_list[0]
                    if isinstance(first_buy, dict):
                        bid = float(first_buy.get("price", ltp))
                
                ask = ltp
                if sell_list and len(sell_list) > 0:
                    first_sell = sell_list[0]
                    if isinstance(first_sell, dict):
                        ask = float(first_sell.get("price", ltp))
                
                vol = int(sec_data.get("volume") or sec_data.get("volume_traded") or 0)
                oi = int(sec_data.get("oi") or sec_data.get("openInterest") or 0)
                
                return QT(bid=bid, ask=ask, ltp=ltp, volume=vol, oi=oi)
            
            ltps = s.get_ltp([trading_symbol])
            val = ltps.get(trading_symbol, 0.0)
            return QT(bid=val, ask=val, ltp=val, volume=0, oi=0)
        return s._api_call(_do, _default=QT(bid=0.0, ask=0.0, ltp=0.0, volume=0, oi=0))

    def get_index_tick(s, underlying):
        ltps = s.get_ltp([underlying])
        ltp = ltps.get(underlying, 0.0)
        if ltp > 0:
            return {"underlying": underlying, "ltp": ltp, "open": ltp, "high": ltp, "low": ltp}
        return None

    def get_index_prev_close(s, underlying):
        def _do():
            sec_id = "13" if underlying == "NIFTY" else "25" if underlying == "BANKNIFTY" else underlying
            securities = {"IDX_I": [int(sec_id)]}
            resp = s._client.ohlc_data(securities)
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data", {})
            if not isinstance(data, dict):
                data = getattr(data, 'to_dict', lambda: {})()
            idx_data = data.get("IDX_I", {}).get(str(sec_id)) or data.get("IDX_I", {}).get(int(sec_id))
            if idx_data:
                if not isinstance(idx_data, dict):
                    idx_data = getattr(idx_data, 'to_dict', lambda: {})()
                return float(idx_data.get("close") or idx_data.get("close_price") or idx_data.get("prev_close") or idx_data.get("last_price") or 0.0)
            return 0.0
        return s._api_call(_do, _default=0.0)

    def get_margin(s):
        def _do():
            resp = s._client.get_fund_limits()
            d = resp if isinstance(resp, dict) else getattr(resp, 'to_dict', lambda: {})()
            data = d.get("data", {}) if "data" in d else d
            if not isinstance(data, dict):
                data = getattr(data, 'to_dict', lambda: {})()
            
            av = float(data.get("availabelBalance") or data.get("availableBalance") or data.get("available_balance") or 0.0)
            us = float(data.get("utilizedAmount") or data.get("utilized_amount") or 0.0)
            return {
                "clear_cash": av,
                "net_margin_used": us,
                "collateral_used": 0.0,
                "collateral_available": av
            }
        return s._api_call(_do, _default={"clear_cash": 0.0, "net_margin_used": 0.0, "collateral_used": 0.0, "collateral_available": 0.0})

    def get_positions(s):
        def _do():
            resp = s._client.get_positions()
            positions_list = resp if isinstance(resp, list) else resp.get("data", []) if isinstance(resp, dict) else []
            parsed = []
            for p in positions_list:
                if not isinstance(p, dict):
                    p = getattr(p, 'to_dict', lambda: {})()
                
                trading_symbol = p.get("tradingSymbol") or p.get("trading_symbol") or ""
                sec_id = p.get("securityId") or p.get("security_id") or ""
                
                net_qty = int(p.get("netQty") or p.get("net_qty") or 0)
                if net_qty == 0:
                    continue
                
                side = "BUY" if net_qty > 0 else "SELL"
                qty = abs(net_qty)
                
                buy_avg = float(p.get("buyAvg") or p.get("buy_avg") or 0.0)
                sell_avg = float(p.get("sellAvg") or p.get("sell_avg") or 0.0)
                avg_price = buy_avg if side == "BUY" else sell_avg
                if avg_price <= 0.0:
                    avg_price = float(p.get("costPrice") or p.get("cost_price") or 0.0)
                
                prod = p.get("productType") or p.get("product_type") or "MARGIN"
                prod_mapped = "NRML"
                if prod == "INTRADAY":
                    prod_mapped = "MIS"
                elif prod == "CNC":
                    prod_mapped = "CNC"
                
                underlying = "NIFTY"
                if "BANKNIFTY" in trading_symbol.upper():
                    underlying = "BANKNIFTY"
                elif "FINNIFTY" in trading_symbol.upper():
                    underlying = "FINNIFTY"
                
                m_opt = re.search(r"(\d+)\s*(CE|PE)", trading_symbol, re.IGNORECASE)
                if m_opt:
                    strike = m_opt.group(1)
                    opt_type = m_opt.group(2).upper()
                    sym = f"{underlying}_{sec_id}_{strike}{opt_type}"
                else:
                    sym = f"{underlying}_{sec_id}" if sec_id else trading_symbol
                
                parsed.append({
                    "trading_symbol": sym,
                    "symbol": sym,
                    "quantity": qty,
                    "qty": qty,
                    "side": side,
                    "price": avg_price,
                    "avg_price": avg_price,
                    "product": prod_mapped
                })
            return parsed
        return s._api_call(_do, _default=[])

    def get_positions_for_user(s, segment=SG.FNO):
        return s.get_positions()

    def get_order_list(s, segment=SG.FNO, page=0, page_size=25):
        def _do():
            resp = s._client.get_order_list()
            orders = resp if isinstance(resp, list) else resp.get("data", []) if isinstance(resp, dict) else []
            parsed = []
            for o in orders:
                if not isinstance(o, dict):
                    o = getattr(o, 'to_dict', lambda: {})()
                
                oid = o.get("orderId") or o.get("order_id") or ""
                status = o.get("orderStatus") or o.get("order_status") or ""
                
                mapped_status = "OPEN"
                if status == "TRADED":
                    mapped_status = "FILLED"
                elif status == "PART_TRADED":
                    mapped_status = "PARTIALLY_FILLED"
                elif status == "CANCELLED":
                    mapped_status = "CANCELLED"
                elif status == "REJECTED":
                    mapped_status = "REJECTED"
                
                raw_sym = o.get("tradingSymbol") or o.get("trading_symbol") or ""
                sec_id = o.get("securityId") or o.get("security_id") or ""
                
                underlying = "NIFTY"
                if "BANKNIFTY" in raw_sym.upper():
                    underlying = "BANKNIFTY"
                elif "FINNIFTY" in raw_sym.upper():
                    underlying = "FINNIFTY"
                
                m_opt = re.search(r"(\d+)\s*(CE|PE)", raw_sym, re.IGNORECASE)
                if m_opt:
                    strike = m_opt.group(1)
                    opt_type = m_opt.group(2).upper()
                    sym = f"{underlying}_{sec_id}_{strike}{opt_type}"
                else:
                    sym = f"{underlying}_{sec_id}" if sec_id else raw_sym
                
                parsed.append({
                    "order_id": oid,
                    "orderId": oid,
                    "status": mapped_status,
                    "orderStatus": mapped_status,
                    "trading_symbol": sym,
                    "symbol": sym,
                    "qty": int(o.get("quantity") or o.get("quantity") or 0),
                    "filled_qty": int(o.get("filledQty") or o.get("filled_qty") or 0),
                    "price": float(o.get("price") or 0.0),
                    "avg_price": float(o.get("avgPrice") or o.get("averagePrice") or o.get("price") or 0.0),
                    "side": o.get("transactionType") or o.get("transaction_type") or "BUY"
                })
            return {"order_list": parsed}
        return s._api_call(_do, _default={"order_list": []})

DryRunLiveAdapter=DryRunAdapter

class KotakNeoAdapter(BrokerAdapter):
    """
    Live Execution Adapter for Kotak Neo API.
    
    Installation required:
    pip install "git+https://github.com/Kotak-Neo/Kotak-neo-api-v2.git@v2.0.1#egg=neo_api_client"
    """
    def __init__(self, cfg):
        import os
        from neo_api_client import NeoAPI
        
        super().__init__(cfg)
        self.consumer_key = os.getenv("KOTAK_CONSUMER_KEY")
        self.mobile_number = os.getenv("KOTAK_MOBILE_NUMBER")
        self.ucc = os.getenv("KOTAK_UCC")
        self.mpin = os.getenv("KOTAK_MPIN")
        
        if not all([self.consumer_key, self.mobile_number, self.ucc, self.mpin]):
            pass # Handle silently for tests, but will fail in live
            
        self.client = NeoAPI(consumer_key=self.consumer_key, environment='prod') if self.consumer_key else None
        self._authenticate()

    def _authenticate(self):
        """Authenticates with the Kotak Neo Trade API via TOTP."""
        import os, pyotp
        if not self.client: return
        
        totp_secret = os.getenv("KOTAK_TOTP_SECRET")
        if not totp_secret:
            print("Missing KOTAK_TOTP_SECRET")
            return
            
        totp_code = pyotp.TOTP(totp_secret).now()
        
        try:
            self.client.totp_login(
                mobile_number=self.mobile_number,
                ucc=self.ucc,
                totp=totp_code
            )
            self.client.totp_validate(mpin=self.mpin)
            print("Kotak Neo Authentication Successful.")
        except Exception as e:
            print(f"Failed to authenticate with Kotak Neo: {e}")

    def place_order(self, symbol, qty, price, side, order_type, reference_id, exchange="NSE", segment=SG.FNO, product=PR.NRML, validity=VL.DAY):
        """Places an order through the Kotak API."""
        if not self.client: return {"order_id": "", "status": "REJECTED", "error": "not_authenticated"}
        
        transaction_type = "B" if side.name == "BUY" else "S"
        ot = "MKT" if order_type.name in ("MARKET",) else "L"
        
        try:
            order_params = {
                "exchange_segment": "nse_fo", 
                "product": product.name,             
                "price": str(price) if ot == "L" else "0",
                "order_type": ot,
                "quantity": str(qty),
                "validity": validity.name,
                "trading_symbol": symbol,
                "transaction_type": transaction_type,
            }
            
            response = self.client.place_order(**order_params)
            
            if response.get("stat") == "Ok":
                order_id = response.get("nOrdNo", str(reference_id))
                return {"order_id": order_id, "status": "OPEN"}
            else:
                return {"order_id": "", "status": "REJECTED"}
                
        except Exception as e:
            return {"order_id": "", "status": "API_UNAVAILABLE", "error": str(e)}

    def get_positions(self):
        if not self.client: return []
        try:
            return self.client.positions() or []
        except:
            return []

    def get_positions_for_user(self, segment=SG.FNO):
        return self.get_positions()

class ShoonyaAdapter(BrokerAdapter):
    """
    Live Execution Adapter for Shoonya (Finvasia).
    Implements aggressive exponential backoff retry logic to counteract known API instability (502/504 errors) during morning volatility.
    """
    def __init__(self, cfg):
        import os
        try:
            from api_helper import ShoonyaApiPy
        except ImportError:
            ShoonyaApiPy = None
            
        super().__init__(cfg)
        self.user = os.getenv("SHOONYA_USER")
        self.pwd = os.getenv("SHOONYA_PWD")
        self.totp_secret = os.getenv("SHOONYA_TOTP_SECRET")
        self.vc = os.getenv("SHOONYA_VENDOR_CODE")
        self.apikey = os.getenv("SHOONYA_API_KEY")
        self.imei = os.getenv("SHOONYA_IMEI", "abc1234")
        
        self.client = ShoonyaApiPy() if ShoonyaApiPy else None
        self._authenticate()

    def _safe_api_call(self, func, *args, max_retries=5, base_delay=0.5, **kwargs):
        """
        Executes an API call with exponential backoff.
        Specifically handles common 502/504 Bad Gateway/Timeout errors from Shoonya.
        """
        import time
        import urllib.error
        
        last_exception = None
        for attempt in range(max_retries):
            try:
                response = func(*args, **kwargs)
                # Shoonya sometimes returns HTTP 200 with stat="Not_Ok" or None response
                if response is None:
                    raise Exception("Empty response from Shoonya API")
                if isinstance(response, dict) and response.get('stat') == 'Not_Ok':
                    err_msg = response.get('emsg', 'Unknown Error')
                    # Don't retry on persistent validation errors (e.g. Insufficient Margin)
                    if "margin" in err_msg.lower() or "rejected" in err_msg.lower():
                        return response
                    raise Exception(f"API Error: {err_msg}")
                return response
                
            except Exception as e:
                last_exception = e
                err_str = str(e).lower()
                
                # Check for rate limit or gateway timeout
                if "502" in err_str or "504" in err_str or "timeout" in err_str or "rate limit" in err_str:
                    delay = base_delay * (2 ** attempt)
                    print(f"[Shoonya] Retry {attempt+1}/{max_retries} after {delay}s due to: {e}")
                    time.sleep(delay)
                else:
                    # Unknown exception, still retry but with less aggressive backoff
                    time.sleep(base_delay)
                    
        print(f"[Shoonya] Critical Failure after {max_retries} retries: {last_exception}")
        return None

    def _authenticate(self):
        import pyotp
        if not self.client or not all([self.user, self.pwd, self.totp_secret, self.vc, self.apikey]):
            return
            
        totp_code = pyotp.TOTP(self.totp_secret).now()
        
        def _login():
            return self.client.login(
                userid=self.user,
                password=self.pwd,
                twoFA=totp_code,
                vendor_code=self.vc,
                api_secret=self.apikey,
                imei=self.imei
            )
            
        res = self._safe_api_call(_login, max_retries=3, base_delay=1.0)
        if res and res.get('stat') == 'Ok':
            print("Shoonya Authentication Successful.")
        else:
            print("Shoonya Authentication Failed.")

    def place_order(self, symbol, qty, price, side, order_type, reference_id, exchange="NFO", segment=SG.FNO, product=PR.NRML, validity=VL.DAY):
        if not self.client: return {"order_id": "", "status": "REJECTED"}
        
        buy_or_sell = "B" if side.name == "BUY" else "S"
        prc_type = "MKT" if order_type.name == "MARKET" else "LMT"
        prd_type = "M" if product.name == "NRML" else "I" # Margin/Intraday
        
        def _place():
            return self.client.place_order(
                buy_or_sell=buy_or_sell,
                product_type=prd_type,
                exchange=exchange,
                tradingsymbol=symbol,
                quantity=qty,
                discloseqty=0,
                price_type=prc_type,
                price=price,
                trigger_price=None,
                retention=validity.name,
                remarks=str(reference_id)
            )
            
        res = self._safe_api_call(_place, max_retries=4, base_delay=0.2) # Fast retry for order placement
        
        if res and res.get('stat') == 'Ok':
            return {"order_id": res.get("norenordno", ""), "status": "OPEN"}
        return {"order_id": "", "status": "REJECTED", "error": res.get('emsg') if res else "Unknown API Failure"}

    def cancel_order(self, broker_order_id, segment=SG.FNO):
        if not self.client: return False
        
        def _cancel():
            return self.client.cancel_order(orderno=broker_order_id)
            
        res = self._safe_api_call(_cancel, max_retries=3)
        return res and res.get('stat') == 'Ok'

    def get_positions(self):
        if not self.client: return []
        res = self._safe_api_call(self.client.get_positions, max_retries=3)
        return res if isinstance(res, list) else []

    def get_positions_for_user(self, segment=SG.FNO):
        return self.get_positions()
