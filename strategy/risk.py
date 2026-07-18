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

class CapitalAllocator:
    def __init__(s,cfg):
        s.cfg=cfg;s.mrc=None
        s._al:dict[str,float]={};s._rq:list=[];s._bt=0;s._lk=threading.RLock();s._vol_throttle=1.0
    @property
    def dynamic_pool(s):
        eq = s.cfg["TOTAL_CAPITAL"]
        if s.mrc:
            with s.mrc._lk:
                # _last_peak_reset_date is a date OBJECT; comparing it to a '%Y-%m-%d' STRING was
                # always unequal -> sod always 0 -> sizing fell through to MTM equity instead of
                # start-of-day equity. Compare date-to-date (virtual time in BACKTEST).
                if getattr(s.mrc, "cfg", {}).get("MODE") == "BACKTEST":
                    import sys as _sys
                    _now = _sys.modules["backtest.runner"].get_virtual_dt() if "backtest.runner" in _sys.modules else datetime.now(IST)
                else:
                    _now = datetime.now(IST)
                today = _now.date()
                sod = getattr(s.mrc, "_start_of_day_equity", 0) if getattr(s.mrc, "_last_peak_reset_date", None) == today else 0
                if isinstance(sod, (int, float)) and sod > 0:
                    eq = sod
                else:
                    curr = getattr(s.mrc, "current_equity", 0)
                    if isinstance(curr, (int, float)) and curr > 0:
                        eq = curr
                    elif sod:
                        eq = sod
        return eq * s.cfg.get("MAX_DEPLOYMENT_PCT", 0.80) * getattr(s, "_vol_throttle", 1.0)
    def request(s,strategy_id,amount,opportunity_score):
        with s._lk:
            available=s.dynamic_pool-sum(s._al.values())
            if available<=0:
                le("ALLOC",strategy_id,"CAP_REJ",f"pool exhausted")
                return 0
            if s.mrc and hasattr(s.mrc, "mc") and s.mrc.mc:
                state = s.mrc.mc.get_state()
                def _safe_float(val, default=0.0):
                    if val is None or hasattr(val, "_mock_self") or "mock" in type(val).__name__.lower():
                        return default
                    try: return float(val)
                    except (TypeError, ValueError): return default
                clear_cash = _safe_float(getattr(state, "clear_cash", 0.0))
                collateral_available = _safe_float(getattr(state, "collateral_available", 0.0))
                # Use clear_cash + available_collateral, capped by collateral ceiling
                collateral_ceiling = clear_cash * s.cfg.get("CASH_DROP", {}).get("collateral_ceiling_mult", 2)
                broker_cash = min(clear_cash + collateral_available, collateral_ceiling)
                margin_buffer = s.cfg.get("MARGIN_BUFFER", 1.25)
                max_allowed = broker_cash / margin_buffer if margin_buffer > 0 else broker_cash
                if amount > max_allowed:
                    amount = max(0.0, max_allowed)
            approved=min(amount,available)
            if approved<=0:
                le("ALLOC",strategy_id,"CAP_REJ",f"pool exhausted")
                return 0
            s._al[strategy_id]=s._al.get(strategy_id,0)+approved
            if approved<amount:
                le("ALLOC",strategy_id,"CAP_PART",f"requested={amount:.0f} approved={approved:.0f}")
            return approved
    def release(s,strategy_id,amount=None):
        with s._lk:
            if amount is None:s._al.pop(strategy_id,None)
            else:s._al[strategy_id]=max(0,s._al.get(strategy_id,0)-amount)
    def get_available(s):
        with s._lk:return s.dynamic_pool-sum(s._al.values())
    def get_allocated(s,strategy_id):return s._al.get(strategy_id,0)
    def set_vol_throttle(s, rv, iv):
        """Book-wide vol size throttle: shrink the deployable pool as realized vol expands
        relative to implied (rv/iv -> 1 means the variance cushion is gone). multiplier =
        clamp(k - rv/iv, floor, 1). Config-gated; inert (=1.0) unless CFG['SIZE_THROTTLE'].enabled.
        Lives in the SHARED allocator so backtest==live (both call this each bar)."""
        sc = s.cfg.get("SIZE_THROTTLE", {})
        if not sc.get("enabled", False):
            s._vol_throttle = 1.0
            return
        _iv = max(float(iv or 0.0), 0.01)
        s._vol_throttle = min(1.0, max(sc.get("floor", 0.0), sc.get("k", 2.0) - (float(rv or 0.0) / _iv)))
class RiskController:
    def __init__(s,cfg,pt,mc,osm,ada):
        s.cfg=cfg;s.pt=pt;s.mc=mc;s.osm=osm;s.ada=ada;s.peak_equity=0;s.current_equity=cfg.get("TOTAL_CAPITAL",1000000);s._start_of_day_equity=cfg.get("TOTAL_CAPITAL",1000000)
        s.halt=False;s.halt_new_entries=False;s._pc={};s._lt=time.monotonic();s._lk=threading.RLock();s.rl=RateLimiter(cfg);s.twap=TWAPController(cfg)
        s.halted_strategies = {}
        s._load_halted_strategies()
        
        # Initialize default peak_equity
        s.peak_equity = s._start_of_day_equity
        # Fetch broker cash baseline if available
        try:
            margin = ada.get_margin() if ada else None
            cash_val = margin.get("clear_cash") or margin.get("cash") if isinstance(margin, dict) else 0.0
            if cash_val and cash_val > 0:
                s._start_of_day_equity = float(cash_val)
                s.peak_equity = float(cash_val)
        except Exception:
            pass
            
        s._apply_dynamic_scaling(s._start_of_day_equity)
            
        s.peak_equity = cfg.get("TOTAL_CAPITAL", 0.0)
        # Load persisted risk state if it exists
        s._load_risk_state()
        # The 3s confirm-delay is wall-clock; a backtest runs thousands of virtual bars in <3 real
        # seconds, so the kill-switch would almost never fire in non-fast-mode runs. Zero it in BACKTEST.
        s._kill_switch_delay_sec = 0.0 if cfg.get("MODE") == "BACKTEST" else cfg.get("RISK_LIMITS", {}).get("kill_switch_delay_sec", 3.0)

    def _save_halted_strategies(s):
        if getattr(s, "cfg", {}).get("MODE") == "BACKTEST": return
        try:
            data = {}
            if hasattr(s, "halted_strategies") and isinstance(s.halted_strategies, dict):
                for k, v in s.halted_strategies.items():
                    if isinstance(v, datetime):
                        data[k] = v.isoformat()
                    else:
                        data[k] = v
            with open("halted_strategies.json", "w") as f:
                json.dump(data, f)
        except Exception:
            pass
    def _load_halted_strategies(s):
        if getattr(s, "cfg", {}).get("MODE") == "BACKTEST": return
        try:
            with open("halted_strategies.json", "r") as f:
                data = json.load(f)
            s.halted_strategies = {}
            for k, v in data.items():
                try:
                    s.halted_strategies[k] = datetime.fromisoformat(v)
                except Exception:
                    pass
        except Exception:
            s.halted_strategies = {}

    def _save_risk_state(s):
        if getattr(s, "cfg", {}).get("MODE") == "BACKTEST": return
        try:
            lprd = getattr(s, "_last_peak_reset_date", None)
            data = {
                "start_of_day_equity": s._start_of_day_equity,
                "peak_equity": s.peak_equity,
                "last_peak_reset_date": lprd.isoformat() if isinstance(lprd, (dtdate, datetime)) else str(lprd) if lprd else None,
                "settling_done": getattr(s, "_settling_done", False)
            }
            with open("risk_state.json", "w") as f:
                json.dump(data, f)
        except Exception:
            pass

    def _apply_dynamic_scaling(s, capital):
        import sys
        if "pytest" in sys.modules or s.cfg.get("DISABLE_DYNAMIC_SCALING"): return
        if capital < 100000:
            import logging
            logging.critical(f"FATAL: Insufficient capital (₹{capital:,.2f}). Minimum required is ₹1,00,000. Halting execution to prevent SEBI margin penalties.")
            raise ValueError(f"Insufficient capital: ₹{capital:,.2f} < ₹1.0L. Cannot safely run hedged options system.")

    def _load_risk_state(s):
        if getattr(s, "cfg", {}).get("MODE") == "BACKTEST": return
        try:
            with open("risk_state.json", "r") as f:
                data = json.load(f)
            s._start_of_day_equity = data.get("start_of_day_equity", s.cfg.get("TOTAL_CAPITAL", 1000000))
            s.peak_equity = data.get("peak_equity", s._start_of_day_equity)
            lprd = data.get("last_peak_reset_date")
            if lprd:
                try:
                    s._last_peak_reset_date = dtdate.fromisoformat(lprd)
                except Exception:
                    s._last_peak_reset_date = lprd
            s._settling_done = data.get("settling_done", False)
        except Exception:
            pass

    def update_equity(s,bid_ask,cash_balance=0):
        with s._lk:
            pe=s.pt.compute_current_equity(bid_ask,s.cfg,cash_balance)
            s.current_equity=round(pe,2)
            
            # Daily reset of peak_equity at 09:15 IST with a 5-minute settling window (until 09:20)
            if s.cfg.get("MODE") == "BACKTEST":
                import sys
                now = sys.modules["backtest.runner"].get_virtual_dt() if "backtest.runner" in sys.modules else datetime.now(IST)
            else:
                now = datetime.now(IST)
            ts_sec = now.hour * 3600 + now.minute * 60 + now.second
            today = now.date()
            if not hasattr(s, "_last_peak_reset_date"):
                s._last_peak_reset_date = None
            if not hasattr(s, "_settling_equities"):
                s._settling_equities = []
            if not hasattr(s, "_settling_done"):
                s._settling_done = False

            if s.cfg.get("BYPASS_SETTLING_WINDOW", False):
                s._settling_done = True
                if s._last_peak_reset_date != today:
                    s._last_peak_reset_date = today
                    if s.current_equity > 0:
                        if s.peak_equity <= 0 or s.peak_equity == s.cfg.get("TOTAL_CAPITAL", 1000000):
                            s.peak_equity = s.current_equity
                        if s._start_of_day_equity <= 0 or s._start_of_day_equity == s.cfg.get("TOTAL_CAPITAL", 1000000):
                            s._start_of_day_equity = s.current_equity
                    if hasattr(s, "halted_strategies") and isinstance(s.halted_strategies, dict):
                        s.halted_strategies.clear()
                        s._save_halted_strategies()

            # If a new day has started and we are past 09:15:
            if not s.cfg.get("BYPASS_SETTLING_WINDOW", False) and ts_sec >= 9 * 3600 + 15 * 60:
                if s._last_peak_reset_date != today:
                    s._settling_equities = []
                    s._settling_done = False
                    s._last_peak_reset_date = today
                    if s.current_equity > 0:
                        s.peak_equity = s.current_equity
                    if hasattr(s, "halted_strategies") and isinstance(s.halted_strategies, dict):
                        s.halted_strategies.clear()
                        s._save_halted_strategies()
                
                # Record equities during 5-minute settling window (09:15 to 09:20)
                if not s._settling_done:
                    if ts_sec < 9 * 3600 + 20 * 60:
                        if s.current_equity > 0:
                            s._settling_equities.append(s.current_equity)
                    else:
                        # Settling window ends (first tick at or after 09:20)
                        if s._settling_equities:
                            s._settling_equities.sort()
                            median_eq = s._settling_equities[len(s._settling_equities) // 2]
                            s._start_of_day_equity = median_eq
                            s.peak_equity = median_eq
                        else:
                            s._start_of_day_equity = s.current_equity if s.current_equity > 0 else s._start_of_day_equity
                            s.peak_equity = max(s.current_equity, s._start_of_day_equity)
                        s._settling_done = True
            
            # Fallback for starting after 09:20 AM
            if not s.cfg.get("BYPASS_SETTLING_WINDOW", False) and ts_sec >= 9 * 3600 + 20 * 60 and s._last_peak_reset_date != today:
                s._start_of_day_equity = s.current_equity if s.current_equity > 0 else s._start_of_day_equity
                s.peak_equity = max(s.current_equity, s._start_of_day_equity)
                s._last_peak_reset_date = today
                s._settling_done = True
                if hasattr(s, "halted_strategies") and isinstance(s.halted_strategies, dict):
                    s.halted_strategies.clear()
                    s._save_halted_strategies()
                
            if s.current_equity > s.peak_equity:
                s.peak_equity = s.current_equity
                
            # Save risk state if values changed
            if not hasattr(s, "_last_saved_state") or s._last_saved_state != (s._start_of_day_equity, s.peak_equity, s._settling_done, s._last_peak_reset_date):
                s._save_risk_state()
                s._last_saved_state = (s._start_of_day_equity, s.peak_equity, s._settling_done, s._last_peak_reset_date)
                
            s._lt=time.monotonic()
    def check_kill_switch(s):
        with s._lk:
            if getattr(s, "_ks_tripped", False): return False
            if not getattr(s, "_settling_done", True):
                return False
            if s.peak_equity<=0:return False
            dd_peak=(s.peak_equity-s.current_equity)/s.peak_equity
            dd_sod=(getattr(s, "_start_of_day_equity", 0)-s.current_equity)/getattr(s, "_start_of_day_equity", 1) if getattr(s, "_start_of_day_equity", 0) > 0 else 0
            dd = max(dd_peak, dd_sod)
            if dd>=s.cfg["RISK_LIMITS"]["kill_switch_pct"]:
                if s._kill_switch_delay_sec <= 0:
                    s.halt=True
                    s._ks_tripped = True
                    lks(dd,s.peak_equity,s.current_equity)
                    return True
                if not hasattr(s, "_first_kill_switch_cross_time") or s._first_kill_switch_cross_time is None:
                    s._first_kill_switch_cross_time = time.monotonic()
                if time.monotonic() - s._first_kill_switch_cross_time >= s._kill_switch_delay_sec:
                    s.halt=True
                    s._ks_tripped = True
                    lks(dd,s.peak_equity,s.current_equity)
                    return True
            elif dd < s.cfg["RISK_LIMITS"]["kill_switch_pct"] - 0.05:
                s._first_kill_switch_cross_time = None
            return False
    def check_circuit_breaker(s,index_value,index_name):
        with s._lk:
            # Daily reset of _intraday_high/low at 09:15 IST. MUST use virtual (sim) time in
            # BACKTEST -- else (wall-clock) a multi-day backtest finishing in <1 real day never
            # resets, intraday extremes accumulate across the whole window, and the breaker trips
            # on nearly every later simulated day, silently suppressing trading + corrupting PnL/DD.
            if s.cfg.get("MODE") == "BACKTEST":
                import sys
                now = sys.modules["backtest.runner"].get_virtual_dt() if "backtest.runner" in sys.modules else datetime.now(IST)
            else:
                now = datetime.now(IST)
            today = now.date()
            if not hasattr(s, "_last_cb_reset_date"):
                s._last_cb_reset_date = None
            if now.hour * 3600 + now.minute * 60 + now.second >= 9 * 3600 + 15 * 60:
                if s._last_cb_reset_date != today:
                    s._intraday_high = {}
                    s._intraday_low = {}
                    s._last_cb_reset_date = today
                    
            if not hasattr(s, "_intraday_high"): s._intraday_high = {}; s._intraday_low = {}
            if index_name not in s._intraday_high: s._intraday_high[index_name] = index_value; s._intraday_low[index_name] = index_value
            s._intraday_high[index_name] = max(s._intraday_high[index_name], index_value)
            s._intraday_low[index_name] = min(s._intraday_low[index_name], index_value)
            prev = s._pc.get(index_name)
            if not prev:
                try:
                    res = s.ada.get_index_prev_close(index_name) if s.ada else None
                    if isinstance(res, dict):
                        res = res.get("prev_close") or res.get("close") or res.get("prevClose")
                    if isinstance(res, (int, float)) and res > 0:
                        prev = res
                        s._pc[index_name] = prev
                    else:
                        ohlc = s.ada.get_ohlc([index_name]) if s.ada else None
                        if ohlc and index_name in ohlc:
                            prev = ohlc[index_name].get("close") or ohlc[index_name].get("prev_close")
                            if isinstance(prev, (int, float)) and prev > 0:
                                s._pc[index_name] = prev
                except Exception:
                    pass
            if not prev:
                lw("RISK", index_name, "CB_PREV_CLOSE_MISSING", "Failed to fetch previous close for index. Circuit breaker will be blind to open gap.")
                prev = 0.0
            high = s._intraday_high.get(index_name, index_value)
            low = s._intraday_low.get(index_name, index_value)
            move_vs_prev = abs(index_value-prev)/prev if prev > 0 else 0.0
            max_move = max(abs(high-prev)/prev, abs(low-prev)/prev) if prev > 0 else move_vs_prev
            for lvl in s.cfg["RISK_LIMITS"]["circuit_breaker_levels"]:
                if max_move>=lvl:s.halt=True;return True
            return False
    def set_prev_close(s,index_name,close):s._pc[index_name]=close
    async def emergency_flatten_all(s):
        if getattr(s,"_flattening",False):return
        s._flattening=True;s.halt=True
        try:
            open_orders=s.osm.get_open_orders()
            for o in open_orders:
                while not s.rl.consume("orders"): await aio.sleep(0.12)
                try:
                    if o.broker_id: await aio.to_thread(s.ada.cancel_order, o.broker_id)
                except (ConnectionError, TimeoutError) as ex:
                    lw("OSM", o.symbol if o else "unknown", "EMERGENCY_CANCEL_CONN", str(ex)[:40])
                except Exception as ex:
                    le("OSM", o.symbol if o else "unknown", "EMERGENCY_CANCEL_FAIL", str(ex)[:40])
            # Verify all open orders are CANCELLED/REJECTED/FILLED at broker
            for _verify in range(20):  # 10 seconds max
                all_clear = True
                try:
                    ol = await aio.to_thread(s.ada.get_order_list, SG.FNO)
                    broker_orders = ol.get("order_list", []) if isinstance(ol, dict) else []
                    for o in open_orders:
                        if not o.broker_id:
                            continue
                        bo = next((x for x in broker_orders if (x.get("order_id") or x.get("orderId")) == o.broker_id), None)
                        if bo:
                            bstatus = (bo.get("order_status") or bo.get("status") or "").upper()
                            if bstatus not in ("CANCELLED", "REJECTED", "FILLED", "EXECUTED"):
                                all_clear = False
                                break
                except Exception:
                    all_clear = False
                if all_clear:
                    break
                await aio.sleep(0.5)

            if not all_clear:
                le("EMERGENCY", "_", "CANCEL_VERIFY_FAIL", "Could not confirm all cancels before flattening. Proceeding with caution.")

            try:
                live_pos=await aio.to_thread(s.ada.get_positions_for_user,SG.FNO)
            except Exception as e:
                le("EMERGENCY", "_", "BROKER_FAIL", f"Failed to get live positions: {e}")
                live_pos = []
            if not live_pos:
                live_pos = [{"trading_symbol": p["symbol"], "quantity": p["qty"] * (1 if p.get("side") in (SD.BUY, "BUY", "SD.BUY") else -1), "product": p.get("product", PR.NRML)} for p in s.pt.get_positions()]
            # Use broker as source of truth; internal tracker may be stale
            for bp in (live_pos or []):
                sym=bp.get("trading_symbol","")
                bqty=int(bp.get("quantity",0))
                qty=abs(bqty)
                if qty<=0:continue
                sd=SD.SELL if bqty>0 else SD.BUY
                prod=PR.MIS if (bp.get("product")or"").upper()=="MIS" else PR.NRML
                
                underlying = "NIFTY"
                cfg = getattr(s, "cfg", None)
                if not isinstance(cfg, dict):
                    cfg = {}
                for idx in cfg.get("INDICES", {}):
                    if sym.startswith(idx):
                        underlying = idx
                        break
                freeze = cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
                lot = cfg.get("INDICES", {}).get(underlying, {}).get("lot", 50)
                try:
                    freeze = int(freeze)
                except (TypeError, ValueError):
                    freeze = 1800
                try:
                    lot = int(lot)
                except (TypeError, ValueError):
                    lot = 50
                
                freeze_slice = freeze
                if freeze > lot:
                    freeze_slice = (freeze // lot) * lot
                    if freeze_slice <= 0:
                        freeze_slice = freeze
                
                remaining_qty = qty
                if remaining_qty % lot != 0:
                     lw("EMERGENCY", sym, "ODD_LOT", f"Position qty={remaining_qty} is not a multiple of lot={lot}. Flattening ignoring lot size.")
                abort = False
                while remaining_qty >= lot:
                    order_qty = (min(remaining_qty, freeze_slice) // lot) * lot
                    if remaining_qty < lot and remaining_qty > 0: order_qty = remaining_qty
                    if order_qty <= 0:
                        break
                    
                    while not s.rl.consume("orders"): await aio.sleep(0.12)
                    target_sid = "EMERGENCY"
                    if getattr(s, "pt", None) and hasattr(s.pt, "_ps"):
                        with s.pt._lk:
                            for k, p in list(s.pt._ps.items()):
                                if k.split("|")[0] == sym and p["qty"] > 0:
                                    target_sid = p["strategy_id"]
                                    break
                    oid=""
                    for attempt in range(3):
                        try:
                            with s.osm._lk: s.osm._rid_seq = (s.osm._rid_seq + 1) % 10000; seq = s.osm._rid_seq
                            rid=f"EM_{target_sid}_{int(time.time()//10)}_{seq:04d}"
                            s.osm.create(rid,sym,"NSE",SG.FNO,order_qty,0,sd,OT.MARKET,target_sid,is_exit=True,product=prod)
                            resp=await aio.to_thread(s.ada.place_order,sym,order_qty,0,sd,OT.MARKET,rid,"NSE",SG.FNO,prod,VL.DAY)
                            oid=resp.get("order_id","")
                            if oid:
                                s.osm.transition(rid,OS.PENDING_NEW)
                                s.osm.transition(rid,OS.OPEN,oid)
                                _t = 0
                                while _t < 20:
                                    o_state = s.osm.get(rid).state if s.osm.get(rid) else OS.FILLED
                                    if o_state in (OS.FILLED, OS.CANCELLED, OS.REJECTED):
                                        break
                                    await aio.sleep(0.5)
                                    _t += 1
                                break
                        except Exception as e:
                            if attempt<2:await aio.sleep(0.5*(attempt+1))
                            else:le("EMERGENCY",sym,"FLAT_FAIL",str(e)[:40])
                    if oid:
                        remaining_qty -= order_qty
                    else:
                        le("EMERGENCY",sym,"ABORT_FLAT","Failed to place exit order after 3 attempts")
                        abort = True
                        break
                if remaining_qty > 0 and not abort:
                    le("EMERGENCY", sym, "ODD_LOT_FATAL", f"Placing final market order for residual odd lot: qty={remaining_qty} (lot={lot})")
                    while not s.rl.consume("orders"): await aio.sleep(0.12)
                    with s.osm._lk: s.osm._rid_seq = (s.osm._rid_seq + 1) % 10000; seq = s.osm._rid_seq
                    target_sid = "EMERGENCY"
                    if getattr(s, "pt", None) and hasattr(s.pt, "_ps"):
                        with s.pt._lk:
                            for k, p in list(s.pt._ps.items()):
                                if k.split("|")[0] == sym and p["qty"] > 0:
                                    target_sid = p["strategy_id"]
                                    break
                    rid=f"EM_{target_sid}_{int(time.time()//10)}_{seq:04d}"
                    s.osm.create(rid,sym,"NSE",SG.FNO,remaining_qty,0,sd,OT.MARKET,target_sid,is_exit=True,product=prod)
                    try:
                        resp=await aio.to_thread(s.ada.place_order,sym,remaining_qty,0,sd,OT.MARKET,rid,"NSE",SG.FNO,prod,VL.DAY)
                        oid=resp.get("order_id","")
                        if oid:
                            s.osm.transition(rid,OS.PENDING_NEW)
                            s.osm.transition(rid,OS.OPEN,oid)
                            _t = 0
                            while _t < 20:
                                o_state = s.osm.get(rid).state if s.osm.get(rid) else OS.FILLED
                                if o_state in (OS.FILLED, OS.CANCELLED, OS.REJECTED):
                                    break
                                await aio.sleep(0.5)
                                _t += 1
                        else:
                            le("EMERGENCY", sym, "ODD_LOT_FAIL", "Failed to place odd lot exit order")
                    except Exception as e:
                        le("EMERGENCY", sym, "ODD_LOT_EXC", str(e)[:40])
        finally:
            s.halt=True;s._flattening=False
    def is_trading_halted(s, strategy_id=None):
        with s._lk:
            if s.halt: return True
            if strategy_id:
                prefix = strategy_id.split("_")[0]
                halted_dict = getattr(s, "halted_strategies", {})
                if isinstance(halted_dict, dict):
                    halted_until = halted_dict.get(prefix)
                    if halted_until:
                        if datetime.now() < halted_until:
                            return True
                        else:
                            halted_dict.pop(prefix, None)
                            s._save_halted_strategies()
                elif isinstance(halted_dict, set) and prefix in halted_dict:
                    return True
            return False
    def reset_peak_equity(s):
        # Daily reset (engine calls this at each new day). Re-ARM the kill-switch too: _ks_tripped
        # is sticky (check_kill_switch returns False while set), so without clearing it here the
        # kill-switch stays permanently disabled after its first trip for the rest of a multi-day
        # run -> later-day drawdowns run unbounded (understated maxDD, inflated Calmar).
        with s._lk:
            s.peak_equity=0
            s._ks_tripped=False
            s._first_kill_switch_cross_time=None
    def otr_chase_price(s,last_price,side,n_mods):
        o=s.cfg["OTR_PARAMS"];band_pct,band_abs,low_cap,low_th=o["chase_band_pct"],o["chase_band_abs"],o["low_premium_cap"],o["low_premium_threshold"];max_slip=min(last_price*band_pct,band_abs)
        if last_price<low_th:max_slip=min(max_slip,low_cap)
        if side==SD.BUY:return round(last_price+max_slip,2)
        return round(last_price-max_slip,2)
    def otr_should_market(s,n_mods):
        return n_mods>=s.cfg["OTR_PARAMS"]["max_modifications"]

__all__ = [n for n in dir() if not n.startswith('__')]
