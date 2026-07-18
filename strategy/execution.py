from __future__ import annotations
import argparse,os,sys,time,json,re,threading,asyncio as aio,signal,pyotp,random
if __name__ == '__main__':
    sys.modules['strategy'] = sys.modules['__main__']
import math as _m
from scipy.stats import norm
from datetime import datetime,timedelta as td,date as dtdate,timezone as tz
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum,auto

def get_lot(cfg, symbol):
    if not symbol: return 65
    ix=next((idx for idx in cfg.get('INDICES',{}) if symbol.startswith(idx)), symbol)

from .config import *
from .types import *
from .models import *
from .state import *
from .risk import *

class PreTradeValidator:
    def __init__(s,cfg,mrc,mc,rl,osan,osm=None):
        s.cfg=cfg;s.mrc=mrc;s.mc=mc;s.rl=rl;s._bl=osan;s.osm=osm
        _st=cfg.get("SESSION_TIMES",{})
        s._mo=_s2(_st.get("market_open","09:15:00"));s._mc=_s2(_st.get("market_close","15:29:59"));s._as=_s2(_st.get("auction_start","09:00:00"));s._st=_s2(_st.get("stt_check","15:25:00"))
    _t2s=staticmethod(lambda t:_s2(t))
    def _now_sec(s):now=datetime.now(IST);return now.hour*3600+now.minute*60+now.second
    def validate(s,symbol,qty=0,is_emergency=False):
        ns=s._now_sec()
        if not is_emergency and s.mrc.is_trading_halted():return False,"HALT_active"
        if not is_emergency and s.mrc.halt_new_entries:return False,"halt_new_entries"
        if any(symbol.startswith(b) for b in s._bl):return False,"FO_ban"
        if qty>0:
            lot=get_lot(s.cfg, next((idx for idx in sorted(s.cfg["INDICES"], key=len, reverse=True) if symbol.startswith(idx)),""))
            if lot>1 and qty%lot!=0:return False,f"lot_{lot}"
        if ns<s._as or ns>s._mc:
            return False,"outside_session"
        if ns<s._mo and ns>=s._as:return False,"auction_period"
        if not is_emergency and s.mc.check_thresholds() in ("flatten", "halt"):return False,"margin_flatten"
        if not is_emergency and s.mc.get_cash_coverage()<s.cfg["RISK_LIMITS"]["cash_coverage_warn"]:return False,"insufficient_cash_coverage"
        if not is_emergency and s.rl.available("orders")<=0:return False,"rate_limit"
        pass
        return True,"ok"
    def is_stt_check_due(s):return s._now_sec()>=s._st
class ExecutionSequencer:
    async def _run_safe(s,fn,*a,**kw):
        try:await fn(*a,**kw)
        except Exception as e:
            le("EXEC","_","TASK_ERROR",str(e))
            raise
    def __init__(s,osm,ada,rl,pt=None,mc=None,engine=None):s.osm=osm;s.ada=ada;s.rl=rl;s.pt=pt;s.mc=mc;s.cfg=osm.cfg;s.engine=engine;s.mrc=engine.mrc if (engine and hasattr(engine, "mrc")) else None
    async def _cx(s,refs,skip):
        for r in refs:
            e=s.osm.get(r)
            if e and e.state not in skip:
                while not s.rl.consume("orders"): await aio.sleep(0.12)
                try:
                    if not e.broker_id:
                        for _ in range(20):
                            if e.broker_id:
                                break
                            await aio.sleep(0.1)
                    if e.broker_id:
                        await aio.to_thread(s.ada.cancel_order, e.broker_id)
                    else:
                        s.osm.flag_unknown(r)
                except (ConnectionError, TimeoutError) as ex:
                    lw("OSM", e.symbol if e else "unknown", "CANCEL_FAIL_CONN", str(ex)[:40])
                except Exception as ex:
                    le("OSM", e.symbol if e else "unknown", "CANCEL_FAIL", str(ex)[:40])
    async def _pl(s,sig,in_,leg,i,ref_ids,is_exit=False,qty=None,log_it=False,tw=0,group_id=""):
        q=leg["qty"] if qty is None else qty
        while not s.rl.consume("orders"): await aio.sleep(0.12)
        rid=s.osm.gen_ref_id(sig.strategy_id,in_,i,tw,leg["side"]);ref_ids.append(rid)
        if s.mc:
            if leg["side"] == SD.BUY:
                # Use LTP as fallback when price is 0 or missing
                _px = leg["price"]
                if _px <= 0:
                    _px = getattr(s.engine, "_ll", getattr(s, "_ll", {})).get(leg["symbol"], 0)
                    if _px <= 0 and s.engine and hasattr(s.engine, "_live_idx"):
                        # Fallback: 1% of spot as rough premium estimate
                        _spot = s.engine._live_idx.get(sig.underlying, 0)
                        _px = _spot * 0.01 if _spot > 0 else 1.0
                expected_debit = q * max(_px, 0.05)
            else:
                # SELL legs: expected_debit is margin blocked, not cash outflow
                _margin_mult = 4500.0 if "BANK" in sig.underlying else 2000.0
                expected_debit = q * _margin_mult
            s.mc.track_expected_debit(rid, expected_debit)
        prod=leg.get("product",PR.NRML);oe=s.osm.create(rid,leg["symbol"],"NSE",SG.FNO,q,leg["price"],leg["side"],leg.get("otype",OT.LIMIT),sig.strategy_id,is_exit=leg.get("is_exit",is_exit),twap_index=tw)
        # Prefer the PER-LEG expiry (multi-expiry correctness for M3 calendar / M5
        # tail-hedge rolls); fall back to sig.expiry. The backtest matching book keys
        # on this oe.expiry (composite (sym,expiry)).
        oe and setattr(oe,"expiry",leg.get("expiry") or sig.expiry or ""); oe and group_id and setattr(oe,"group_id",group_id); s.osm.transition(rid,OS.PENDING_NEW)
        try:
            resp=await aio.to_thread(s.ada.place_order,leg["symbol"],q,leg["price"],leg["side"],leg.get("otype",OT.LIMIT),rid,"NSE",SG.FNO,prod)
            oid=resp.get("order_id","")
            if log_it and s.cfg.get("VERBOSE", False):li(sig.strategy_id,leg["symbol"],"ORDER",f"side={type(leg['side'])}|qty={q}|px={leg['price']}|oid={oid}|{resp.get('order_status',resp.get('status','?'))}")
            if oid:
                s.osm.transition(rid,OS.OPEN,oid)
                # Dry-run synthetic fill: adapter returns FILLED immediately
                _is_dry = getattr(s.ada, "__class__", None) and s.ada.__class__.__name__ in ("DryRunAdapter", "DynamicDryRunAdapter", "MockGL")
                if _is_dry and resp.get("status","").upper()=="FILLED":
                    is_market = leg.get("otype", OT.LIMIT) == OT.MARKET
                    if is_market:
                        # Simulate fill at adverse side of spread (ask for buy, bid for sell)
                        q_quote = await aio.to_thread(s.ada.get_quote, "NSE", SG.FNO.name, leg["symbol"])
                        if q_quote and q_quote.ltp > 0:
                            fill_px = q_quote.ask if leg["side"] == SD.BUY else q_quote.bid
                            if fill_px <= 0:
                                spread = max(0.05, q_quote.ltp * 0.01)
                                fill_px = q_quote.ltp + spread if leg["side"] == SD.BUY else q_quote.ltp - spread
                        else:
                            spread = max(0.05, leg["price"] * 0.01)
                            fill_px = leg["price"] + spread if leg["side"] == SD.BUY else leg["price"] - spread
                        
                        market_slippage_bps = s.cfg.get("market_slippage_bps", s.cfg.get("EXECUTION_CONFIG", {}).get("market_slippage_bps", 5))
                        slippage = max(0.05, fill_px * (market_slippage_bps / 10000.0))
                        if leg["side"] == SD.BUY:
                            fill_px += slippage
                        else:
                            fill_px = max(0.05, fill_px - slippage)
                    else:
                        fill_px = leg["price"]

                    # Simulate partial fill probability based on moneyness + DTE
                    _strike = _parse_strike_from_symbol(leg["symbol"])
                    _moneyness = 0.0
                    if _strike and _strike > 0:
                        _spot = (s.engine._live_idx.get(sig.underlying, 0) if s.engine and hasattr(s.engine, "_live_idx") else 0) or float(CFG.get("INDICES", {}).get(sig.underlying, {}).get("fallback_spot") or (24000.0 if sig.underlying == "NIFTY" else 48000.0))
                        if _spot > 0:
                            _moneyness = abs(_strike - _spot) / _spot
                    
                    import random
                    rng = random
                    
                    dte = 5.0
                    if sig.expiry:
                        try:
                            exp_dt = datetime.strptime(sig.expiry, "%Y-%m-%d").date()
                            curr_dt = datetime.now(IST).date()
                            dte = max(0.1, (exp_dt - curr_dt).days)
                        except Exception:
                            pass
                    
                    fill_probability = 1.0
                    if not is_market:
                        if _moneyness > 0.02:
                            fill_probability *= max(0.0, 1.0 - (_moneyness - 0.02) * 25)
                        if dte < 1.0 and _moneyness > 0.03:
                            fill_probability *= 0.5
                    
                    if rng.random() > fill_probability:
                        fill_ratio = rng.choice([0.0, 0.25, 0.5, 0.75])
                    else:
                        if not is_market and _moneyness > 0.03:
                            fill_ratio = rng.choice([0.5, 0.75, 1.0])
                        else:
                            fill_ratio = 1.0
                    
                    lot = s.cfg["INDICES"].get(sig.underlying, {}).get("lot", 50)
                    fill_qty = max(0, int(q * fill_ratio // lot) * lot) if fill_ratio < 1.0 else q
                    
                    
                    if fill_px > 0 and fill_qty > 0:
                        _fe = s.osm.on_fill(rid, fill_qty, fill_px)
                        if _fe is not None:
                            is_hedge=_leg_is_long_hedge(sig.strategy_id,leg["side"],leg.get("is_exit",is_exit))
                            _lexp=leg.get("expiry") or sig.expiry or ""
                            _fsid=resolve_exit_sid(s.pt,leg["symbol"],_lexp,leg["side"],sig.strategy_id)if leg.get("is_exit",is_exit)else sig.strategy_id
                            s.pt.add(leg["symbol"],fill_qty,fill_px,leg["side"],_fsid,is_hedge,expiry=_lexp,product=prod)
                            li(sig.strategy_id,leg["symbol"],"DRY_FILL",f"side={leg['side']}|qty={fill_qty}|px={fill_px}")
            else:
                s.osm.transition(rid, OS.REJECTED); s.osm.flag_unknown(rid); le(sig.strategy_id,leg["symbol"],"PLACE_FAIL","no oid")
        except (ConnectionError, TimeoutError) as e:
            s.osm.transition(rid, OS.REJECTED); s.osm.flag_unknown(rid)
            le(sig.strategy_id, leg["symbol"], "PLACE_FAIL_CONN", str(e)[:60])
        except Exception as e:
            s.osm.transition(rid, OS.REJECTED); s.osm.flag_unknown(rid)
            le(sig.strategy_id, leg["symbol"], "PLACE_FAIL", str(e)[:60])
    async def _unwind_filled_legs(s,ref_ids,sig):
        _t = 0
        while _t < 10:
            if all((not s.osm.get(r) or s.osm.get(r).state in (OS.FILLED, OS.CANCELLED, OS.REJECTED)) for r in ref_ids): break
            await aio.sleep(0.5); _t += 1
        for r in ref_ids:
            e=s.osm.get(r)
            if not e or e.filled_qty<=0:continue
            pos_list = s.pt.get_positions(sig.strategy_id)
            pos = next((p for p in pos_list if p.get("symbol") == e.symbol), None)
            actual_qty = pos.get("qty", 0) if pos else 0
            if actual_qty <= 0: continue
            unwind_qty = min(e.filled_qty, actual_qty)
            xside=SD.SELL if e.side==SD.BUY else SD.BUY
            while not s.rl.consume("orders"): await aio.sleep(0.12)
            with s.osm._lk: s.osm._rid_seq = (s.osm._rid_seq + 1) % 10000; seq = s.osm._rid_seq
            xrid=f"UW_{sig.strategy_id}_{int(time.time()*1000)}_{seq:04d}"
            s.osm.create(xrid,e.symbol,"NSE",SG.FNO,unwind_qty,0,xside,OT.MARKET,sig.strategy_id,is_exit=True,product=getattr(e,"product",PR.NRML))
            s.osm.transition(xrid, OS.PENDING_NEW)
            try:
                resp=await aio.to_thread(s.ada.place_order,e.symbol,unwind_qty,0,xside,OT.MARKET,xrid,product=getattr(e,"product",PR.NRML))
                if isinstance(resp, dict) and resp.get("order_id"): s.osm.transition(xrid, OS.OPEN, resp.get("order_id"))
            except Exception:le(sig.strategy_id,e.symbol,"UNWIND_FAIL","unwind fail")
    async def execute_signal(s,sig,in_,is_exit=False):
        if not is_exit and "_" not in sig.strategy_id: sig.strategy_id = f"{sig.strategy_id}_{in_}"
        ref_ids=[];ll=[l for l in sig.legs if l["side"]==SD.BUY];sll=[l for l in sig.legs if l["side"]==SD.SELL]
        if not is_exit and sll and sum(l.get("qty",0) for l in sll if not l.get("is_exit")) > sum(l.get("qty",0) for l in ll if not l.get("is_exit")):
            le(sig.strategy_id, sig.underlying, "REJECTED", "naked short or unhedged ratio spread not allowed")
            return []
        # One group id per ENTRY signal: the backtest matching engine fills co-open
        # group members atomically (all-or-none per tick), killing the per-leg RNG
        # imbalance fabrication. Exits stay ungrouped (partial exit fills are legal;
        # an unexecutable leg must never block getting out). Live adapters never see it.
        _gid = s.osm.gen_group_id(sig.strategy_id) if not is_exit else ""
        legs=sig.legs if is_exit else ll
        for i,leg in enumerate(legs):await s._pl(sig,in_,leg,i+1,ref_ids,is_exit,log_it=bool(ll)and not is_exit,group_id=_gid)
        if any((o:=s.osm.get(r)) and o.unknown_flag for r in ref_ids):
            await s._cx(ref_ids,(OS.FILLED,OS.CANCELLED));await aio.sleep(0.5);await s._unwind_filled_legs(ref_ids,sig);le(sig.strategy_id,sig.underlying,"ABORT","cancelled");ref_ids.clear();return ref_ids
        if is_exit or not sll:return ref_ids
        t0 = time.monotonic()
        ticks=0
        _buy_filled=0
        limit_ticks = s.cfg.get("EXECUTION_CONFIG", {}).get("fill_wait_ticks", 240)
        while ticks<limit_ticks:
            ticks+=1
            _buy_filled=sum((s.osm.get(r).filled_qty if s.osm.get(r)else 0)for r in ref_ids if(o:=s.osm.get(r))and o.side==SD.BUY)
            if _buy_filled>=sum(l["qty"]for l in ll):break
            await aio.sleep(0.5)
        tf,tq=_buy_filled,sum(l["qty"]for l in ll)or 1
        _b_ticks = 0
        while _b_ticks < 20:
            if any((o:=s.osm.get(r)) and o.broker_id for r in ref_ids): break
            await aio.sleep(0.1)
            _b_ticks += 1
        ap=any((o:=s.osm.get(r)) and o.broker_id and o.state not in (OS.REJECTED, OS.CANCELLED) for r in ref_ids)  # G1: re-evaluate after wait
        if not ap and not is_exit:
            await s._cx(ref_ids,(OS.FILLED,OS.CANCELLED,OS.REJECTED));le(sig.strategy_id,sig.underlying,"ABORT","no long fill");ref_ids.clear();return ref_ids
        if not is_exit and ll:
            ro=[o for o in map(s.osm.get,ref_ids) if o and o.side==SD.BUY]
            for otyp in ("CE", "PE"):
                w_ro=[o for o in ro if otyp in o.symbol]
                w_ll=[l for l in ll if otyp in l["symbol"]]
                if w_ll:
                    lot=get_lot(s.cfg, sig.underlying) if sig.underlying else 65
                    filled = sum(o.filled_qty for o in w_ro)
                    if filled < lot:
                        lw(sig.strategy_id,sig.underlying,"WING_PARTIAL",f"wing unfilled or insufficient for 1 lot, filled={filled} lot={lot}, aborting deployment")
                        await s._cx(ref_ids,(OS.FILLED,OS.CANCELLED,OS.REJECTED))
                        await aio.sleep(0.5)
                        await s._unwind_filled_legs(ref_ids,sig)
                        ref_ids.clear()
                        return ref_ids
        ratio=min(1,tf/tq)if ll and ap else 1
        if ll and tf==0 and ap:await s._cx(ref_ids,(OS.FILLED,OS.CANCELLED));ref_ids.clear();return ref_ids
        if ratio < s.cfg.get("MIN_EXECUTION_RATIO", 0.5):
            await s._cx(ref_ids, (OS.FILLED, OS.CANCELLED, OS.REJECTED))
            await s._unwind_filled_legs(ref_ids, sig)
            ref_ids.clear();return ref_ids
        long_ratios={"CE":1.0,"PE":1.0}
        if ll:
            ro=[o for o in map(s.osm.get,ref_ids)if o and o.side==SD.BUY]
            for otyp in ("CE","PE"):
                w_ro=[o for o in ro if otyp in o.symbol]
                w_ll=[l for l in ll if otyp in l["symbol"]]
                if w_ll:
                    denom = sum(l["qty"] for l in w_ll)
                    long_ratios[otyp]=sum(o.filled_qty for o in w_ro)/denom if denom > 0 else 0.0
        for i,leg in enumerate(sll):
            lot=get_lot(s.cfg, sig.underlying) if sig.underlying else 65
            l_ratio=min(long_ratios.values()) if long_ratios else 1.0
            import math
            lots=max(1, math.ceil(leg["qty"]*l_ratio/lot)) if l_ratio > 0 else 0;sqty=lots*lot
            if sqty<1:continue
            await s._pl(sig,in_,leg,len(ll)+i+1,ref_ids,is_exit,qty=sqty,group_id=_gid)
        # Brief wait for SELL leg fills (tick-limited, time.monotonic doesnt advance in backtest)
        if any((o:=s.osm.get(r)) and o.unknown_flag for r in ref_ids):
            await s._cx(ref_ids,(OS.FILLED,OS.CANCELLED));await aio.sleep(0.5);await s._unwind_filled_legs(ref_ids,sig);le(sig.strategy_id,sig.underlying,"ABORT","cancelled_sell");ref_ids.clear();return ref_ids
        if sll:
            ticks=0
            limit_ticks = s.cfg.get("EXECUTION_CONFIG", {}).get("sell_fill_wait_ticks", 10)
            wait_sec = s.cfg.get("EXECUTION_CONFIG", {}).get("sell_fill_wait_sec", 0.5)
            while ticks<limit_ticks:
                if sum((s.osm.get(r).filled_qty if s.osm.get(r)else 0)for r in ref_ids)>=sum(l["qty"]for l in sig.legs):break
                ticks+=1;await aio.sleep(wait_sec)
        
        # CRITICAL SAFETY FIX: If any leg was REJECTED by broker, abort immediately!
        if any(s.osm.get(r) and s.osm.get(r).state == OS.REJECTED for r in ref_ids):
            le(sig.strategy_id, sig.underlying, "ABORT", "One or more legs were REJECTED by broker (likely margin limit). Unwinding and tripping circuit breaker.")
            
            # Trip a daily circuit breaker on the engine state to prevent infinite retries
            if s.engine and hasattr(s.engine, "state"):
                if "circuit_breakers" not in s.engine.state:
                    s.engine.state["circuit_breakers"] = {}
                # Freeze this underlying for the rest of the day
                s.engine.state["circuit_breakers"][sig.underlying] = True
                
            await s._cx([r for r in ref_ids if s.osm.get(r) and s.osm.get(r).state not in (OS.FILLED, OS.CANCELLED, OS.REJECTED)], (OS.FILLED, OS.CANCELLED, OS.REJECTED))
            await s._unwind_filled_legs(ref_ids, sig)
            ref_ids.clear()
            return ref_ids
            
        # Atomic fill: verify broker status before canceling stragglers
        c_r = [r for r in ref_ids if s.osm.get(r) and s.osm.get(r).state not in (OS.FILLED, OS.CANCELLED, OS.REJECTED)]
        if c_r:
            try:
                ol = await aio.to_thread(s.ada.get_order_list, SG.FNO)
                broker_orders = ol.get("order_list", []) if isinstance(ol, dict) else []
            except Exception:
                broker_orders = []
            for r in c_r:
                e = s.osm.get(r)
                if not e or not e.broker_id:
                    continue
                # Poll broker to confirm order is still open before canceling
                try:
                    bo = next((x for x in broker_orders if (x.get("order_id") or x.get("orderId")) == e.broker_id), None)
                    if bo:
                        bstatus = (bo.get("order_status") or bo.get("status") or "").upper()
                        bfilled = int(bo.get("filled_qty") or bo.get("filledQty") or 0)
                        # Sync any partial fill before cancel
                        if bfilled > e.filled_qty and bfilled > 0:
                            avg_px = float(bo.get("average_price") or bo.get("averagePrice") or e.price)
                            _fe = s.osm.on_fill(r, bfilled - e.filled_qty, avg_px)
                            if _fe is not None:
                                is_hedge = _leg_is_long_hedge(e.strategy_id, e.side, e.is_exit)
                                _fsid = resolve_exit_sid(s.pt, e.symbol, getattr(e, 'expiry', '') or "", e.side, e.strategy_id) if e.is_exit else e.strategy_id
                                s.pt.add(e.symbol, bfilled - e.filled_qty, avg_px, e.side, _fsid, is_hedge, expiry=getattr(e, 'expiry', '') or "", product=getattr(e, 'product', PR.NRML))
                        if bstatus in ("FILLED", "EXECUTED"):
                            s.osm.transition(r, OS.FILLED)
                            continue  # Already filled, skip cancel
                        elif bstatus in ("CANCELLED", "REJECTED"):
                            s.osm.transition(r, OS.CANCELLED if bstatus == "CANCELLED" else OS.REJECTED)
                            continue
                except Exception:
                    pass  # Fall through to cancel if broker query fails
                # Safe to cancel now
                await s._cx([r], (OS.FILLED, OS.CANCELLED, OS.REJECTED))
        chase_rids = []
        _t = 0
        while _t < 10:
            if all(s.osm.get(r).state in (OS.CANCELLED, OS.REJECTED, OS.FILLED) for r in c_r if s.osm.get(r)):
                break
            try:
                ol = await aio.to_thread(s.ada.get_order_list, SG.FNO)
                broker_orders = ol.get("order_list", []) if isinstance(ol, dict) else []
            except Exception:
                broker_orders = []
            for r in c_r:
                e = s.osm.get(r)
                if not e or not e.broker_id or e.state in (OS.CANCELLED, OS.REJECTED, OS.FILLED): continue
                try:
                    await aio.to_thread(s.ada.cancel_order, e.broker_id)
                except Exception: pass
                bo_status = next((x.get("order_status","").upper() for x in broker_orders if (x.get("order_id") or x.get("orderId")) == e.broker_id), "")
                if bo_status in ("CANCELLED", "REJECTED", "FILLED", "EXECUTED"):
                    target_state = OS.FILLED if bo_status in ("FILLED", "EXECUTED") else (OS.CANCELLED if bo_status == "CANCELLED" else OS.REJECTED)
                    s.osm.transition(e.ref_id, target_state)
            if all(s.osm.get(r).state in (OS.CANCELLED, OS.REJECTED, OS.FILLED) for r in c_r if s.osm.get(r)):
                break
            await aio.sleep(0.5)
            _t += 1
            
        try:
            ol = await aio.to_thread(s.ada.get_order_list, SG.FNO)
            broker_orders_chase = ol.get("order_list", []) if isinstance(ol, dict) else []
        except Exception:
            broker_orders_chase = []
        for r in c_r:
            e = s.osm.get(r)
            if not e: continue
            live_pos_map = {}
            try:
                live_pos = await aio.to_thread(s.ada.get_positions_for_user, SG.FNO) if hasattr(s.ada, "get_positions_for_user") else []
                live_pos_map = {p.get("trading_symbol",""): abs(p.get("quantity",0)) for p in (live_pos or [])}
            except Exception:
                pass
            if e.symbol in live_pos_map:
                other_qty = 0
                if s.pt:
                    for p in s.pt.get_positions(include_closed=False):
                        if p.get("symbol") == e.symbol and p.get("strategy_id") != sig.strategy_id:
                            other_qty += p.get("qty", 0)
                _broker_qty = max(0, live_pos_map[e.symbol] - other_qty)
                _target_qty = e.qty
                if _broker_qty >= _target_qty:
                    lw(sig.strategy_id, e.symbol, "CHASE_SKIP", f"Broker already shows {_broker_qty} qty (after other strat adjustment), skipping chase")
                    continue
            if e.state not in (OS.CANCELLED, OS.REJECTED, OS.FILLED):
                lw(sig.strategy_id, e.symbol, "CHASE_ABORT", f"Order {e.broker_id} cancel not confirmed at broker, skipping chase")
                continue
            if e.state == OS.FILLED: continue
            if e.broker_id:
                try:
                    bo_status = next((x.get("order_status","").upper() for x in broker_orders_chase if (x.get("order_id") or x.get("orderId")) == e.broker_id), "")
                    if bo_status and bo_status != "CANCELLED":
                        if bo_status in ("FILLED", "EXECUTED"):
                            s.osm.transition(e.ref_id, OS.FILLED)
                            e = s.osm.get(r)
                            if e.state == OS.FILLED:
                                continue
                        lw(sig.strategy_id, e.symbol, "CHASE_ABORT_NOT_CANCELLED", f"Broker order {e.broker_id} is {bo_status}, not CANCELLED. Skipping chase.")
                        continue
                except Exception as ex:
                    lw(sig.strategy_id, e.symbol, "CHASE_ABORT_API_ERR", f"Could not verify broker status for {e.broker_id}: {ex}. Skipping chase.")
                    continue
            remaining = e.qty - e.filled_qty
            if remaining <= 0: continue
            
            # Aggressive limit chasing for stragglers
            chase_px = e.price
            try:
                q = await aio.to_thread(s.ada.get_quote, "NSE", SG.FNO.name, e.symbol)
                if q and q.ltp > 0:
                    ref_px = q.ask if e.side == SD.BUY else q.bid
                    if ref_px <= 0: ref_px = q.ltp
                    chase_px = ref_px + 0.10 if e.side == SD.BUY else ref_px - 0.10
            except Exception:
                pass
            if e.price > 0:
                limit_cap = s.mrc.otr_chase_price(e.price, e.side, 1) if s.mrc else e.price
                if e.side == SD.BUY:
                    chase_px = min(chase_px, limit_cap)
                else:
                    chase_px = max(chase_px, limit_cap)
            chase_px = round(round(chase_px / 0.05) * 0.05, 2)
            
            chase_otype = OT.MARKET if e.otype == OT.MARKET else OT.LIMIT
            chase_limit_px = 0 if chase_otype == OT.MARKET else chase_px
            lw(sig.strategy_id,e.symbol,"STRAGGLER",f"qty={remaining} side={e.side} -> {chase_otype.name} chase-fill px={chase_limit_px}")
            xrid=f"AF{int(time.time()*1000)}_{e.symbol}_{e.side}"
            af_oe=s.osm.create(xrid,e.symbol,"NSE",SG.FNO,remaining,chase_limit_px,e.side,chase_otype,sig.strategy_id,is_exit=e.is_exit,product=getattr(e,"product",PR.NRML)); af_oe and setattr(af_oe,"expiry",getattr(e,"expiry","") or sig.expiry or "")
            s.osm.transition(xrid, OS.PENDING_NEW)
            chase_rids.append(xrid)
            ref_ids.append(xrid)
            try:
                while not s.rl.consume("orders"): await aio.sleep(0.12)
                resp = await aio.to_thread(s.ada.place_order,e.symbol,remaining,chase_limit_px,e.side,chase_otype,xrid,product=getattr(e,"product",PR.NRML))
                if isinstance(resp, dict) and resp.get("order_id"): s.osm.transition(xrid, OS.OPEN, resp.get("order_id"))
            except Exception: pass
        if chase_rids:
            _chase_ticks = 0
            while _chase_ticks < 30:
                if all((not s.osm.get(r) or s.osm.get(r).state in (OS.FILLED, OS.CANCELLED, OS.REJECTED)) for r in chase_rids):
                    break
                await aio.sleep(0.5)
                _chase_ticks += 1
            unfilled = [r for r in chase_rids if s.osm.get(r) and s.osm.get(r).state not in (OS.FILLED, OS.CANCELLED, OS.REJECTED)]
            if unfilled:
                lw(sig.strategy_id, sig.underlying, "CHASE_TIMEOUT", f"Chase orders {unfilled} did not fill. Cancelling and aborting.")
                await s._cx(unfilled, (OS.FILLED, OS.CANCELLED, OS.REJECTED))
                _t = 0
                while _t < 10:
                    if all((not s.osm.get(r) or s.osm.get(r).state in (OS.FILLED, OS.CANCELLED, OS.REJECTED)) for r in unfilled): break
                    await aio.sleep(0.5); _t += 1
            # A chase order that ends CANCELLED/REJECTED/short-filled leaves the
            # structure exactly as incomplete as a timed-out one — deploying anyway
            # is unhedged exposure, so ANY failed chase leg aborts the whole entry.
            failed = [r for r in chase_rids
                      if (fo := s.osm.get(r)) and (fo.state != OS.FILLED or fo.filled_qty < fo.qty)]
            if failed and not is_exit:
                lw(sig.strategy_id, sig.underlying, "CHASE_FAILED", f"Chase orders {failed} not fully filled. Unwinding entry.")
                await s._unwind_filled_legs(ref_ids, sig)
                le(sig.strategy_id, sig.underlying, "ABORT", "chase failed")
                ref_ids.clear()
                return ref_ids
        li(sig.strategy_id,sig.underlying,"DEPLOYED",f"legs={len(sig.legs)}|refs={len(ref_ids)}");return ref_ids
    async def execute_twap_exit(s,sig,in_,twap):
        ref_ids=[]
        for si in range(twap.slices):
            for i,leg in enumerate(sig.legs):
                underlying = sig.underlying
                freeze = s.cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
                slc=twap.slice_qty(leg["qty"],leg.get("lot",get_lot(s.cfg, underlying)),freeze_limit=freeze)[si]
                if slc<=0:continue
                leg=dict(leg);px=leg["price"]
                if px<=0:leg["otype"]=OT.MARKET;leg["price"]=px=0
                await s._pl(sig,in_,leg,i+1,ref_ids,True,slc,tw=si)
                li(sig.strategy_id,leg["symbol"],"TWAPController",f"slice={si+1}/{twap.slices}|qty={slc}|px={px}")
            if si<twap.slices-1:await aio.sleep(twap.interval)
        return ref_ids
    async def handle_partial_fill(s,strategy_id,osm,pt,twap):
        orders = osm.get_open_orders(strategy_id)
        long_filled=sum(o.filled_qty for o in orders if o.side==SD.BUY);short_pending=[o for o in orders if o.side==SD.SELL and o.state in(OS.PENDING_NEW,OS.OPEN,OS.PARTIAL_FILL)]
        # Fallback to ref_id if groww_order_id is not present but wait, they use ref_id!
        c_r = [o.ref_id for o in orders if o.side==SD.BUY and o.state not in (OS.FILLED, OS.CANCELLED, OS.REJECTED)]
        if c_r:
            try:
                ol = await aio.to_thread(s.ada.get_order_list, SG.FNO)
                broker_orders = ol.get("order_list", []) if isinstance(ol, dict) else []
            except Exception:
                broker_orders = []
            for r in c_r:
                e = osm.get(r)
                if not e or not e.broker_id:
                    continue
                # Poll broker to confirm order is still open before canceling
                try:
                    bo = next((x for x in broker_orders if (x.get("order_id") or x.get("orderId")) == e.broker_id), None)
                    if bo:
                        bstatus = (bo.get("order_status") or bo.get("status") or "").upper()
                        bfilled = int(bo.get("filled_qty") or bo.get("filledQty") or 0)
                        # Sync any partial fill before cancel
                        if bfilled > e.filled_qty and bfilled > 0:
                            avg_px = float(bo.get("average_price") or bo.get("averagePrice") or e.price)
                            _fe = osm.on_fill(r, bfilled - e.filled_qty, avg_px)
                            if _fe is not None:
                                is_hedge = _leg_is_long_hedge(e.strategy_id, e.side, e.is_exit)
                                _fsid = resolve_exit_sid(pt, e.symbol, getattr(e, 'expiry', '') or "", e.side, e.strategy_id) if e.is_exit else e.strategy_id
                                pt.add(e.symbol, bfilled - e.filled_qty, avg_px, e.side, _fsid, is_hedge, expiry=getattr(e, 'expiry', '') or "", product=getattr(e, 'product', PR.NRML))
                        if bstatus in ("FILLED", "EXECUTED"):
                            osm.transition(r, OS.FILLED)
                            continue  # Already filled, skip cancel
                        elif bstatus in ("CANCELLED", "REJECTED"):
                            osm.transition(r, OS.CANCELLED if bstatus == "CANCELLED" else OS.REJECTED)
                            continue
                except Exception:
                    pass  # Fall through to cancel if broker query fails
                # Safe to cancel now
                await s._cx([r], (OS.FILLED, OS.CANCELLED, OS.REJECTED))
        
        underlying=orders[0].symbol if orders else "";lot=get_lot(s.cfg, next((ix for ix in sorted(s.cfg.get("INDICES",{}), key=len, reverse=True) if underlying and underlying.startswith(ix)), underlying))
        ce_filled=sum(o.filled_qty for o in orders if o.side==SD.BUY and "CE" in o.symbol)
        pe_filled=sum(o.filled_qty for o in orders if o.side==SD.BUY and "PE" in o.symbol)
        ce_skq=(ce_filled//lot)*lot;pe_skq=(pe_filled//lot)*lot
        if (ce_skq+pe_skq)<lot:
            for sp in short_pending:
                if sp.broker_id:
                    try: await aio.to_thread(s.ada.cancel_order, sp.broker_id)
                    except Exception: pass
            for o in orders:
                if o.filled_qty>0:
                    while not s.rl.consume("orders"): await aio.sleep(0.12)
                    prod = getattr(o, "product", PR.NRML)
                    xside = SD.SELL if o.side == SD.BUY else SD.BUY
                    try:
                        with s.osm._lk: s.osm._rid_seq = (s.osm._rid_seq + 1) % 10000; seq = s.osm._rid_seq
                        rid=f"FL{int(time.time()//10)}_{seq:04d}_{o.symbol}"
                        s.osm.create(rid,o.symbol,"NSE",SG.FNO,o.filled_qty,0,xside,OT.MARKET,strategy_id,is_exit=True,product=prod)
                        s.osm.transition(rid, OS.PENDING_NEW)
                        await aio.to_thread(s.ada.place_order,o.symbol,o.filled_qty,0,xside,OT.MARKET,rid,product=prod)
                    except Exception:pass
            return
        short_pend_rids = {o.ref_id for o in short_pending}
        existing_shorts={o.symbol for o in osm.get_open_orders(strategy_id) if o.side==SD.SELL and o.ref_id not in short_pend_rids}
        for sp in short_pending:
            is_ce="CE" in sp.symbol;skq=ce_skq if is_ce else pe_skq
            # Cancel original limit order first
            if sp.broker_id:
                try: await aio.to_thread(s.ada.cancel_order, sp.broker_id)
                except Exception: pass
                _t = 0
                while _t < 10:
                    if not s.osm.get(sp.ref_id) or s.osm.get(sp.ref_id).state in (OS.FILLED, OS.CANCELLED, OS.REJECTED): break
                    await aio.sleep(0.2); _t += 1
            else:
                s.osm.transition(sp.ref_id, OS.CANCELLED)
                    
            remaining_to_short = skq - sp.filled_qty
            remaining_to_short = (remaining_to_short // lot) * lot
            if remaining_to_short < lot: continue
            if sp.symbol in existing_shorts: continue
            chase_px = sp.price
            try:
                q = await aio.to_thread(s.ada.get_quote, "NSE", SG.FNO.name, sp.symbol)
                if q and q.ltp > 0:
                    ref_px = q.bid if sp.side == SD.SELL else q.ask
                    if ref_px <= 0: ref_px = q.ltp
                    chase_px = ref_px - 0.10 if sp.side == SD.SELL else ref_px + 0.10
            except Exception:
                pass
            if sp.price > 0:
                limit_cap = s.mrc.otr_chase_price(sp.price, sp.side, 1) if s.mrc else sp.price
                if sp.side == SD.BUY:
                    chase_px = min(chase_px, limit_cap)
                else:
                    chase_px = max(chase_px, limit_cap)
            chase_px = round(round(chase_px / 0.05) * 0.05, 2)
            
            try:
                rid=f"SL{int(time.time()//10)}{int(time.monotonic()*1e6)%10000:04d}"
                prod = getattr(sp, "product", PR.NRML)
                s.osm.create(rid,sp.symbol,"NSE",SG.FNO,remaining_to_short,chase_px,sp.side,OT.LIMIT,strategy_id,is_exit=False,product=prod)
                s.osm.transition(rid, OS.PENDING_NEW)
                await aio.to_thread(s.ada.place_order,sp.symbol,remaining_to_short,chase_px,sp.side,OT.LIMIT,rid,product=prod)
            except Exception:pass

__all__ = [n for n in dir() if not n.startswith('__')]
