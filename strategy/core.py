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
    return cfg.get('INDICES',{}).get(ix,{}).get('lot',65 if 'NIFTY' in symbol else 30)
from .config import *
from .types import *
from .models import *
from .state import *
from .risk import *
from .execution import *
from .modules.iron_condor import *
from .modules.credit_spreads import *
from .modules.calendar import *
from .modules.bull_put import *
from .modules.tail_hedge import *
from .modules.zero_dte import *

# _leg_is_long_hedge / resolve_exit_sid live in state.py (the lowest common module):
# execution.py referenced _leg_is_long_hedge but could not resolve it in the package
# layout (silent NameError swallowed by broad try/excepts) — both are star-imported
# from .state now so every fill-booking site sees them.
async def _cb(cfg,ada,osm,pt):
    all_orders=[];acts=set("OPEN PARTIAL_FILL PENDING_NEW PENDING_CANCEL FILLED EXECUTED CANCELLED REJECTED".split())
    for _ in range(3):
        try:
            pg=0
            while True:
                b=ada.get_order_list(SG.FNO,page=pg,page_size=25).get("order_list",[])
                if not b:break
                all_orders.extend(b)
                if len(b)<25:break
                pg+=1
            break
        except (ConnectionError, TimeoutError) as e:
            lw("BOOT", "_", "CONN_ERROR", f"Connection error: {e}")
            await aio.sleep(1)
        except Exception as e:
            le("BOOT", "_", "ERROR", f"Unexpected error during boot: {e}")
            await aio.sleep(1)
    try:positions=ada.get_positions_for_user(SG.FNO)
    except (ConnectionError, TimeoutError) as e:
        lw("BOOT", "_", "POS_CONN_ERROR", f"Connection error fetching positions: {e}")
        positions=[]
    except Exception as e:
        le("BOOT", "_", "POS_ERROR", f"Unexpected error fetching positions: {e}")
        positions=[]
    _pm={"I":"IC","IC":"IC","CS":"CS","CL":"CL","C4":"C4","C":"CS","L":"CL","4":"C4","T":"TH","TH":"TH","E":"EMERGENCY"};sidmap={}
    def _rid(o):return o.get("order_reference_id")or o.get("ref_id")or""
    def _ts(o):return o.get("trading_symbol")or o.get("symbol")or""
    for o in all_orders:
        r,t=_rid(o),_ts(o)
        if not r or not t:continue
        if r.startswith("EM_") or r.startswith("UW_"):
            parts = r.split("_")
            if len(parts) >= 3:
                sidmap[t] = f"{parts[1]}_{parts[2]}"
            continue
        if r.startswith("EM") or r.startswith("EOD") or r.startswith("EXT") or r.startswith("UW") or r.startswith("FL"):
            sidmap[t] = "EMERGENCY"
            continue
        p=OSM.parse_ref_id(r)
        if p:
            pref=p.get("strategy_prefix","")
            base_pref=_pm.get(pref) or _pm.get(pref[:1],"")
            inst = p.get("instance", 1)
            if base_pref:
                with osm._lk:
                    if inst >= osm._ni[base_pref]:
                        osm._ni[base_pref] = inst + 1
            if base_pref in ("IC","CS","CL","C4","TH"): sidmap[t] = pref
            else: sidmap[t] = base_pref
    def _is_from_today(o):
        ts_val = o.get("created_at") or o.get("order_timestamp") or o.get("orderTimestamp") or o.get("order_time") or o.get("orderDateTime") or o.get("order_date")
        if not ts_val:
            return True
        try:
            if isinstance(ts_val, str):
                dt_str = ts_val.split(" ")[0].split("T")[0]
                odate = datetime.strptime(dt_str, "%Y-%m-%d").date()
                return odate == datetime.now(IST).date()
            elif isinstance(ts_val, (int, float)):
                if ts_val > 1e11:
                    ts_val = ts_val / 1000.0
                odate = datetime.fromtimestamp(ts_val, IST).date()
                return odate == datetime.now(IST).date()
        except Exception:
            pass
        return True

    orphans=[]
    for o in reversed(all_orders):
        if not _is_from_today(o):
            continue
        r,t=_rid(o),_ts(o)
        if not t:continue
        bstatus = (o.get("order_status")or o.get("status")or"").upper()
        if bstatus not in acts:continue
        q=abs(int(o.get("quantity",0)or o.get("pending_quantity",0)or 0))
        if not q:continue
        bid = o.get("order_id") or o.get("orderId") or o.get("groww_order_id") or ""
        px=float(o.get("price",0)or o.get("limit_price",0)or 0)
        sd=SD.BUY if(o.get("transaction_type")or o.get("side")or"").upper()in("BUY","B")else SD.SELL
        r = r or (f"RECOV_{bid}" if bid else f"R_{t[:9]}_{q}_{px}_{sd}")
        try:
            prod=PR.MIS if (o.get("product")or"").upper()=="MIS" else PR.NRML
            sid=sidmap.get(t,"")
            if r.startswith("EM_") or r.startswith("UW_"):
                parts = r.split("_")
                if len(parts) >= 3:
                    sid = f"{parts[1]}_{parts[2]}"
            elif r.startswith("EM") or r.startswith("EOD") or r.startswith("EXT") or r.startswith("UW") or r.startswith("FL"):
                sid = "EMERGENCY"
            txn=(o.get("transaction_type")or o.get("side")or"").upper()
            is_exit=False
            if sid == "EMERGENCY" or r.startswith("E") or r.startswith("FL") or r.startswith("UW"):
                is_exit=True
            existing = osm.get(r)
            if existing:
                oe = existing
            else:
                oe=osm.create(r,t,"NSE",SG.FNO,q,px,sd,OT.LIMIT,sid if sid else "RECOVERED",is_exit=is_exit,product=prod)
            if oe:
                oe.expiry = (ada.get_instrument_info(t).get('expiry') if hasattr(ada, 'get_instrument_info') and ada.get_instrument_info(t) else '') or _parse_expiry_from_symbol(t)
            if bid:
                osm.transition(r,OS.PENDING_NEW)
                fq = int(o.get("filled_qty") or o.get("filledQty") or 0)
                avg_px = float(o.get("average_price") or o.get("averagePrice") or o.get("avg_fill_price") or px)
                delta_qty = fq - oe.filled_qty
                if delta_qty > 0:
                    osm.transition(r, OS.PARTIAL_FILL, bid)
                    _fe = osm.on_fill(r, delta_qty, avg_px)
                    if _fe is not None:
                        pt.add(t, delta_qty, avg_px, sd, sid if sid else "RECOVERED", is_long_hedge=_leg_is_long_hedge(sid, sd), expiry=oe.expiry, product=prod)
                if bstatus in ("FILLED", "EXECUTED"):
                    osm.transition(r, OS.FILLED, bid)
                elif bstatus == "PARTIAL_FILL":
                    pass
                elif bstatus == "CANCELLED":
                    osm.transition(r, OS.CANCELLED, bid)
                elif bstatus == "REJECTED":
                    osm.transition(r, OS.REJECTED, bid)
                else:
                    if fq <= 0:
                        osm.transition(r, OS.OPEN, bid)
        except Exception:
            pass
    all_syms = set(pos.get("trading_symbol") or pos.get("symbol") for pos in positions if (pos.get("trading_symbol") or pos.get("symbol")))
    all_syms.update(p.get("symbol") for p in pt.get_positions() if p.get("symbol"))
    
    broker_pos_map = {}
    for pos in positions:
        sym = pos.get("trading_symbol") or pos.get("symbol") or ""
        if sym:
            broker_pos_map[sym] = pos.get("quantity", 0)

    for sym in all_syms:
        broker_qty = broker_pos_map.get(sym, 0)
        tracker_qty = 0
        tracker_positions = []
        for p in pt.get_positions():
            if p.get("symbol") == sym:
                tracker_positions.append(p)
                p_qty = p.get("qty", 0)
                if p.get("side") == SD.BUY:
                    tracker_qty += p_qty
                else:
                    tracker_qty -= p_qty
                    
        diff = broker_qty - tracker_qty
        if diff == 0:
            continue
            
        sd = SD.BUY if diff > 0 else SD.SELL
        qty = abs(diff)
        
        sid = sidmap.get(sym, "")
        if not sid:
            if tracker_positions:
                sid = tracker_positions[0].get("strategy_id", "RECOVERED")
            else:
                sid = "RECOVERED"
                
        px = 0.0
        for pos in positions:
            if (pos.get("trading_symbol") or pos.get("symbol")) == sym:
                px = pos.get("net_price") or pos.get("credit_price") or pos.get("debit_price") or pos.get("last_price", 0)
                break
        if px <= 0:
            if tracker_positions:
                px = tracker_positions[0].get("avg_price", 0.05)
            else:
                px = 0.05
                
        exp = (ada.get_instrument_info(sym).get('expiry') if hasattr(ada, 'get_instrument_info') and ada.get_instrument_info(sym) else '') or _parse_expiry_from_symbol(sym)
        rid = f"R{int(time.time()//10)}{sym[:9]}"
        
        osm.create(rid, sym, "NSE", SG.FNO, qty, px, sd, OT.LIMIT, sid)
        pt.add(sym, qty, px, sd, sid, is_long_hedge=_leg_is_long_hedge(sid, sd), expiry=exp, product=PR.NRML)
        osm.transition(rid, OS.PENDING_NEW)
        osm.on_fill(rid, qty, px)

    for pos in positions:
        sym = pos.get("trading_symbol") or pos.get("symbol") or ""
        if sym and not sidmap.get(sym, "") and not any(p.get("symbol") == sym for p in pt.get_positions()):
            orphans.append(pos)
            
    return orphans
_online_holidays_cache = None
_online_holidays_cache_date = None
def _ht(cfg=None):
    global _online_holidays_cache, _online_holidays_cache_date
    now = datetime.now(IST)
    if now.weekday() >= 5: return True
    today = now.strftime("%Y-%m-%d")
    hols = set()
    if cfg:
        for k, v in cfg.items():
            if k.startswith("NSE_HOLIDAYS_") and isinstance(v, list): hols.update(v)
    year = now.year
    fixed_hols = [
        f"{year}-01-26",
        f"{year}-05-01",
        f"{year}-08-15",
        f"{year}-10-02",
        f"{year}-12-25",
    ]
    hols.update(fixed_hols)
    if _online_holidays_cache is None or _online_holidays_cache_date != today:
        try:
            import urllib.request, json
            req = urllib.request.Request("https://raw.githubusercontent.com/zerodha/pykiteconnect/master/kiteconnect/holidays.json", headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode())
                cache = set()
                for h in data:
                    try: cache.add(datetime.strptime(h.get("date",""), "%Y-%m-%d").strftime("%Y-%m-%d"))
                    except Exception: pass
                _online_holidays_cache = cache
                _online_holidays_cache_date = today
        except Exception:
            if _online_holidays_cache is None:
                _online_holidays_cache = set()
    hols.update(_online_holidays_cache)
    return today in hols
def _im(cfg=None):
    if _ht(cfg): return False
    now=datetime.now(IST)
    if now.weekday()>=5: return False
    ns=now.hour*3600+now.minute*60+now.second
    return 9*3600+15*60 <= ns <= 15*3600+30*60
class FeedHealth:
    def __init__(s,cfg=None):
        s._hb=time.monotonic();s.data_stale=False;s._respawn_count=0;s._shutdown=threading.Event()
        _fc=(cfg or CFG).get("FEED_CONFIG",{})
        s._stale_sec=_fc.get("heartbeat_stale_sec",15);s._max_respawns=_fc.get("max_respawns",3)
    def update_heartbeat(s):s._hb=time.monotonic();s._respawn_count=0
    def check(s):s.data_stale=time.monotonic()-s._hb>s._stale_sec;return s.data_stale
    def should_respawn(s):return s._respawn_count<s._max_respawns
    def inc_respawn(s):s._respawn_count+=1;return s._respawn_count<=s._max_respawns
class ThreadSafeQueueWrapper:
    def __init__(self, queue, loop=None):
        self._queue = queue
        self._loop = loop
    @property
    def maxsize(self):
        return self._queue.maxsize
    def qsize(self):
        return self._queue.qsize()
    def empty(self):
        return self._queue.empty()
    def full(self):
        return self._queue.full()
    def put_nowait(self, item):
        import queue
        loop = self._loop
        if loop is None:
            try:
                loop = aio.get_running_loop()
            except RuntimeError:
                try:
                    self._queue.put_nowait(item)
                except (aio.QueueFull, queue.Full):
                    le("QUEUE", "_", "QUEUE_FULL", f"Queue is full (size={self._queue.qsize()}), event dropped: {str(item)[:100]}")
                return
        try:
            current_loop = aio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is loop:
            try:
                self._queue.put_nowait(item)
            except (aio.QueueFull, queue.Full):
                le("QUEUE", "_", "QUEUE_FULL", f"Queue is full (size={self._queue.qsize()}), event dropped: {str(item)[:100]}")
        else:
            loop.call_soon_threadsafe(self._queue.put_nowait, item)
    async def put(self, item):
        loop = self._loop
        if loop is None:
            try:
                loop = aio.get_running_loop()
            except RuntimeError:
                await self._queue.put(item)
                return
        try:
            try:
                current_loop = aio.get_running_loop()
            except RuntimeError:
                current_loop = None
            if current_loop is loop:
                await self._queue.put(item)
            else:
                fut = aio.run_coroutine_threadsafe(self._queue.put(item), loop)
                return fut.result()
        except Exception:
            if loop:
                fut = aio.run_coroutine_threadsafe(self._queue.put(item), loop)
                return fut.result()
            else:
                await self._queue.put(item)
    def get_nowait(self):
        return self._queue.get_nowait()
    async def get(self):
        return await self._queue.get()
    def task_done(self):
        self._queue.task_done()
class TradingEngine:
    def __init__(s,cfg,ada):
        global clock
        if hasattr(ada, "clock"):
            clock = ada.clock
            
        # --- DYNAMIC CAPITAL AND TIER ALLOCATION ---
        try:
            if hasattr(ada, "get_margin"):
                ms = ada.get_margin()
                if ms and "equity" in ms and ms.get("equity", 0) > 0:
                    cfg["TOTAL_CAPITAL"] = ms["equity"]
        except Exception:
            pass
            
        pass
        # -------------------------------------------

        s.cfg=cfg;s.ada=ada;s.osm=OSM(cfg,ada);s.pt=PositionTracker();s.mc=MarginCache(cfg)
        s.mrc=RiskController(cfg,s.pt,s.mc,s.osm,ada);s.rl=RateLimiter(cfg);s.twap=TWAPController(cfg);s._ic={}
        s.mrc.rl = s.rl
        s._ll:dict[str,float]={};s._exiting_syms = set();s._eod_processed_syms = set()
        s._live_idx = {}
        s.ca=CapitalAllocator(cfg);s.ca.mrc=s.mrc;s._shutdown=False;s._dt=s._ft=s._ot=None
        s._ch:dict={};s._xc:dict={};s._ch_ttl=cfg.get("FEED_CONFIG", {}).get("option_chain_ttl_sec", 5);s._xc_ttl=30
        s._bl=list(s.cfg.get("FO_BAN_LIST",[]));s.ptv=PreTradeValidator(s.cfg,s.mrc,s.mc,s.rl,s._bl,s.osm);s.feed_health=FeedHealth();s._md=[];s._queue=ThreadSafeQueueWrapper(aio.Queue(maxsize=10000))
        s._exec_sem={ix:aio.Semaphore(1)for ix in s.cfg.get("INDICES",{})}
        s._prev_hb_equity=0;s._last_alert_ts=0
        s._exit_locks = defaultdict(aio.Lock)
        s._chasing_ref_ids = set()
    def _init_modules(s):
        s._md=[M(s.cfg,s.ada,s.osm,s.pt,s.mc)for M in(Module1IronCondor,Module2CreditSpreads,Module3CalendarSpreads,Module4BullPutSpread,Module5TailHedge,Module6ZeroDTE)]
        for m in s._md: m.mrc = s.mrc
    def _save_cooldowns(s):
        if getattr(s, "cfg", {}).get("MODE") == "BACKTEST": return
        try:
            m4 = next((m for m in s._md if isinstance(m, Module4BullPutSpread)), None)
            m5 = next((m for m in s._md if isinstance(m, Module5TailHedge)), None)
            data = {}
            if m4 and getattr(m4, "_last_eval", None):
                data["m4_last_eval"] = m4._last_eval.isoformat()
            if m5:
                if getattr(m5, "_lr", None):
                    data["m5_lr"] = m5._lr.isoformat()
                if getattr(m5, "_rt", None):
                    data["m5_rt"] = m5._rt
            with open("cooldowns.json", "w") as f:
                json.dump(data, f)
        except Exception:
            pass

    def _load_cooldowns(s):
        if getattr(s, "cfg", {}).get("MODE") == "BACKTEST": return
        try:
            with open("cooldowns.json", "r") as f:
                data = json.load(f)
            m4 = next((m for m in s._md if isinstance(m, Module4BullPutSpread)), None)
            m5 = next((m for m in s._md if isinstance(m, Module5TailHedge)), None)
            if m4 and "m4_last_eval" in data:
                m4._last_eval = datetime.fromisoformat(data["m4_last_eval"])
            if m5:
                if "m5_lr" in data:
                    m5._lr = datetime.fromisoformat(data["m5_lr"])
                if "m5_rt" in data:
                    m5._rt = data["m5_rt"]
        except Exception:
            pass
    async def boot(s):
        orphans=await _cb(s.cfg,s.ada,s.osm,s.pt)
        if orphans:
            for o in orphans:le("BOOT",o.get("symbol","unknown"),"ORPHAN",f"no strategy mapping for {o.get('symbol')}")
        if hasattr(s.ada,"build_token_map"):
            for tma in range(3):
                try:
                    await aio.to_thread(s.ada.build_token_map)
                    break
                except Exception as e:
                    if tma<2:await aio.sleep(2**tma)
                    else:le("BOOT","_","TOKEN_MAP_FAIL",str(e))
        # Self-heal lot/freeze from the broker on EVERY broker (fail-safe: keeps config + warns
        # loudly if a broker can't report it) -- so an NSE lot change never silently mis-sizes.
        if hasattr(s.ada,"sync_lots_from_broker"):
            try:await aio.to_thread(s.ada.sync_lots_from_broker)
            except Exception as e:le("BOOT","_","LOT_SYNC_FAIL",str(e)[:60])
        tm_sz=len(getattr(s.ada,"_tm",{}))
        if tm_sz==0:
            le("BOOT","_","FATAL","token map empty");return
        active_sids={p.get("strategy_id","") for p in s.pt.get_positions()}
        for sid in list(s.ca._al.keys()):
            if sid not in active_sids:s.ca._al.pop(sid,None)
            if not sid: continue
            ac=sum(p.get("qty",0)*p.get("avg_price",0) if p.get("side")==SD.BUY else p.get("qty",0)*1500 for p in s.pt.get_positions(sid))
            if ac>0:
                with s.ca._lk: s.ca._al[sid]=ac
        for _ in range(3):
            try:
                mraw=await aio.to_thread(s.ada.get_margin)
                if mraw: s.mc.update(mraw); break
            except Exception: await aio.sleep(1)
        if not _im(s.cfg):
            reason="weekend" if (datetime.now(IST)).weekday()>=5 else "after-hours"
            wait_time = 0
            while not s._shutdown and not _im(s.cfg):
                if wait_time % 3600 == 0:
                    print(f"{_t()}|INFO|BOOT|waiting for market open: elapsed={wait_time//3600}h", flush=True)
                if wait_time >= 86400:
                    le("BOOT", "_", "TIMEOUT", "Market closed for > 24 hours. Shutting down boot process.")
                    s._shutdown = True
                    break
                await aio.sleep(60)
                wait_time += 60
            if s._shutdown:return
            print(f"{_t()}|INFO|BOOT|open",flush=True)
        try:
            import urllib.request
            req = urllib.request.Request("https://nsearchives.nseindia.com/content/fo/fo_secban.csv", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = resp.read().decode().splitlines()
                s._bl = [line.split(",")[1].strip() for line in data if "," in line and len(line.split(","))>1 and line.split(",")[1].strip()]
        except Exception as e:
            lw("BOOT", "_", "BAN_LIST_FAIL", f"Failed to download NSE ban list: {str(e)[:60]}")
            if getattr(s, "cfg", {}).get("MODE") != "BACKTEST" and not s._bl:
                raise RuntimeError("Failed to fetch FO ban list and no local fallback available.")
        s._ivt={}
        for ix in s.cfg["INDICES"]:
            if not s.cfg["INDICES"][ix]["enabled"]:continue
            px=0
            for pc_attempt in range(3):
                try:
                    res=await aio.to_thread(s.ada.get_index_prev_close,ix)if hasattr(s.ada,"get_index_prev_close")else 0
                    if isinstance(res, dict):
                        res = res.get("prev_close") or res.get("close") or res.get("prevClose")
                    try: px = float(res)
                    except (TypeError, ValueError): px = 0.0
                    if px<=0:
                        ohlc=await aio.to_thread(s.ada.get_ohlc,[ix])
                        try: px=float(ohlc.get(ix,{}).get("close",0))
                        except (TypeError, ValueError): px=0.0
                    if px>0:break
                except Exception:await aio.sleep(1)
            if px>0:s.mrc.set_prev_close(ix,px)
            s._ivt[ix]=IVPercentile()
            try:
                if getattr(s, "cfg", {}).get("MODE") != "BACKTEST":
                    history_file = f"iv_history_{ix}.json"
                    if os.path.exists(history_file):
                        with open(history_file, "r") as f:
                            data = json.load(f)
                            if isinstance(data, list):
                                s._ivt[ix]._ht = data[-s._ivt[ix]._mx:]
            except Exception as e:
                lw("BOOT", ix, "IV_LOAD_FAIL", f"Failed to load IV history: {e}")
        s._init_modules()
        s._load_cooldowns()
        s._exiting_syms = set()
        s._eod_processed_syms = set()
        s._start_feed()
        enabled_ixs=[ix for ix in s.cfg["INDICES"] if s.cfg["INDICES"][ix].get("enabled",False)]
        tm_sz=len(getattr(s.ada,"_tm",{}))
        _enx=",".join(enabled_ixs) if enabled_ixs else "none"
        _mode="DRY_RUN" if getattr(s.ada, '__class__', None) and s.ada.__class__.__name__ in ("DryRunAdapter", "DynamicDryRunAdapter", "MockGL") else "LIVE"
        print(f"{_t()}|INFO|BOOT|ok|ix={_enx}|tok={tm_sz}|mode={_mode}",flush=True)
        await s._main_loop()
    def _start_feed(s):
        s._mr=aio.get_running_loop()
        s._queue._loop = s._mr
        def _spawn():
            loop=aio.new_event_loop();aio.set_event_loop(loop)
            s.feed_health.update_heartbeat()
            try:
                if not s.feed_health._shutdown.is_set():
                    s.ada.start_feed(s._mr,s._queue)
            except Exception as e:
                if not s.feed_health._shutdown.is_set():
                    le("FEED","_","FSE",str(e))
            finally:
                try:loop.close()
                except Exception:pass
        s._dt=threading.Thread(target=_spawn,daemon=True);s._dt.start()
    def _cached_chain(s,ix,expiry=None):
        key=(ix,expiry)if expiry else ix;now=time.monotonic();entry=s._ch.get(key)
        if entry and now-entry["ts"]<s._ch_ttl:return entry["data"]
        try:data=s.ada.get_option_chain(ix,expiry)if expiry else s.ada.get_option_chain(ix)
        except (ConnectionError, TimeoutError) as e:
            lw("FEED", ix, "CHAIN_CONN_ERR", f"Connection error fetching option chain: {e}")
            data={"strikes":{}}
        except Exception as e:
            le("FEED", ix, "CHAIN_ERR", f"Unexpected error fetching option chain: {e}")
            data={"strikes":{}}
        s._ch[key]={"ts":now,"data":data};return data
    def _cached_expiries(s,ix):
        now=time.monotonic();entry=s._xc.get(ix)
        if entry and now-entry["ts"]<s._xc_ttl:return entry["data"]
        try:data=s.ada.get_expiry_dates(ix)
        except (ConnectionError, TimeoutError) as e:
            lw("FEED", ix, "EXP_CONN_ERR", f"Connection error fetching expiries: {e}")
            data=[]
        except Exception as e:
            le("FEED", ix, "EXP_ERR", f"Unexpected error fetching expiries: {e}")
            data=[]
        s._xc[ix]={"ts":now,"data":data};return data
    async def _respawn_feed(s):
        if not s.feed_health.should_respawn():le("FEED","_","FDX","respawn max");s.mrc.halt=True;return False
        s.feed_health._shutdown.set()
        try:
            fd=getattr(s.ada,"_fd",None)
            if fd:
                try:fd.close()
                except Exception:pass
                s.ada._fd=None
        except Exception:pass
        if s._dt and s._dt.is_alive():
            try:await aio.to_thread(s._dt.join,timeout=5)
            except Exception:pass
            if s._dt.is_alive():
                le("FEED","_","FDX_ERR","old thread still alive after 5s join, aborting respawn")
                s.feed_health._shutdown.clear()
                return False
        try:
            ap=getattr(s.ada,"_ap",None)
            if ap and getattr(ap,"feed",None):
                try:ap.feed.close()
                except Exception:pass
                ap.feed=None
        except Exception:pass
        s.feed_health._shutdown.clear()
        s.feed_health.data_stale=False
        s._start_feed();s.feed_health.inc_respawn();le("FEED","_","FR",f"r{s.feed_health._respawn_count}/3");return True
    def _si(s,sym,live_prices):
        sk = _parse_strike_from_symbol(sym) or None
        for idx in s.cfg["INDICES"]:
          if sym.startswith(idx):idn=idx;break
        else:idn=None
        if not idn or sk is None:return(None,None,None,None)
        exps=s._cached_expiries(idn);p=live_prices.get(idn,0);return(idn,sk,exps,p)
    async def _psx(s,pxdict,tag,istt=False):
        exited_sids = set()
        cost_cm = s.cfg.get("COST_MODEL", {})
        stt_ex_rate = cost_cm.get("stt_exercise_options", 0.00125)
        for p in s.pt.get_positions():
            sid=p.get("strategy_id","")
            if sid and sid in exited_sids:continue
            try:
                sym=p.get("symbol","");idn,sk,exps,idxp=s._si(sym,pxdict)
                if idn and sk and exps and idxp>0:
                    exp_str=exps[0] if exps else p.get("expiry","");is_put="PE" in sym
                    today_str=datetime.now(IST).date().strftime("%Y-%m-%d")
                    qty = p.get("qty", 0)
                    intrinsic = max(0.0, sk - idxp if is_put else idxp - sk)
                    stt_exercise_cost = intrinsic * qty * stt_ex_rate
                    exit_fee = cost_cm.get("brokerage_per_order", 20) + 10.0
                    side_str = str(p.get("side", ""))
                    is_long = side_str in ("SD.BUY", "BUY") or p.get("side") == SD.BUY
                    if istt and exp_str == today_str and is_long and stt_exercise_cost > exit_fee:
                        itm = intrinsic > 0
                        reason = "ITM_STT_expiry"
                    else:
                        itm,reason=Module4BullPutSpread.check_physical_settlement(s.cfg,idn,sk,idxp,exp_str,datetime.now(IST).date(),is_put=is_put)
                    if itm:
                        if istt:le("STT",sym,"STX",f"ITM near expiry: {reason}, exiting")
                    else: continue
                    if sid.split("_")[0] != "TH":
                        spread_positions = s.pt.get_positions(sid)
                        for sp in spread_positions:
                            sp_sym = sp.get("symbol", "")
                            sp_qty = sp.get("qty", 0)
                            sp_side = sp.get("side", "")
                            if sp_qty <= 0:
                                continue
                            if any(o.symbol == sp_sym and o.is_exit for o in s.osm.get_open_orders()):
                                continue
                            if f"{sid}|{sp_sym}" in s._exiting_syms:
                                continue
                            exit_side = SD.SELL if (sp_side == SD.BUY or str(sp_side) == "BUY") else SD.BUY
                            while not s.rl.consume("orders"): await aio.sleep(0.12)
                            rid = f"ST{int(time.time()*1000)}"
                            sp_pos = next((p for p in s.pt.get_positions() if p.get("symbol") == sp_sym), {})
                            prod = sp_pos.get("product", PR.NRML)
                            s.osm.create(rid, sp_sym, "NSE", SG.FNO, sp_qty, 0, exit_side, OT.MARKET, sid, is_exit=True, product=prod)
                            s._exiting_syms.add(f"{sid}|{sp_sym}")
                            try:
                                await aio.to_thread(s.ada.place_order, sp_sym, sp_qty, 0, exit_side, OT.MARKET, rid, product=prod)
                                if istt:
                                    le("STT", sp_sym, "STX", f"Spread {sid} exit: {sp_sym} ITM near expiry: {reason}")
                                else:
                                    le(sid, sp_sym, "CI", f"Spread {sid} exit: {sp_sym} ITM near expiry: {reason}")
                            except Exception as e:
                                s._exiting_syms.discard(f"{sid}|{sp_sym}")
                                le("STT", sp_sym, "FAIL", str(e)[:40])
                        exited_sids.add(sid)
                        continue
                    if any(o.symbol==sym and o.is_exit for o in s.osm.get_open_orders()):
                        continue
                    if f"{sid}|{sym}" in s._exiting_syms:
                        continue
                    while not s.rl.consume("orders"): await aio.sleep(0.12)
                    exit_side = SD.SELL if p.get("side")==SD.BUY else SD.BUY
                    rid = f"EX{int(time.time()*1000)}"
                    prod = p.get("product", PR.NRML)
                    s.osm.create(rid,sym,"NSE",SG.FNO,qty,0,exit_side,OT.MARKET,sid,is_exit=True, product=prod)
                    s._exiting_syms.add(f"{sid}|{sym}")
                    try:
                        await aio.to_thread(s.ada.place_order,sym,qty,0,exit_side,OT.MARKET,rid, product=prod)
                    except Exception as e:
                        s._exiting_syms.discard(f"{sid}|{sym}")
                        le("STT",sym,"FAIL",str(e)[:40])
                    if not istt:le(sid,sym,"CI",f"{sym} ITM near expiry:{reason}")
            except Exception:pass
    @staticmethod
    def _eval_exit(legs, total_pnl, total_credit, valid, mcfg, today, mom_dir=None):
        """Pure exit decision for one open spread -> (triggered: bool, reason: str).

        Extracted verbatim from _main_loop's stop-loss/take-profit block so the
        money-critical exit thresholds are directly unit-testable. Order of checks
        (preserved): DTE-based exit first (fires even when quotes are missing),
        then take-profit / stop-loss (only when quotes are valid), then
        momentum-reversal (CS/C4 only).
          legs:         list of position dicts (symbol, side, qty, expiry, ...)
          total_pnl:    summed leg PnL at current marks (>0 = profit)
          total_credit: net premium at entry (>0 credit spread, <0 debit spread)
          valid:        False if any quote was missing (skips TP/SL, keeps DTE)
          mcfg:         module config (take_profit_pct, stop_loss_mult, time_exit_dte)
          today:        date for DTE math (datetime.now(IST).date())
          mom_dir:      (trade_dir, current_dir) for CS/C4 momentum reversal, else None
        """
        _texit=mcfg.get("time_exit_dte",0)
        triggered=False;reason=""
        if _texit>0:
            for pos in legs:
                _exp=pos.get("expiry","")
                if _exp:
                    try:
                        _ed=datetime.strptime(_exp,"%Y-%m-%d").date()
                        _dte=(_ed-today).days
                        if _dte<=_texit:triggered=True;reason=f"DTE exit: dte={_dte} <= {_texit}";break
                    except Exception:pass
        if not valid or total_credit==0:
            pass # allow time_exit_dte to trigger even if quotes are missing
        else:
            _basis=abs(total_credit)
            _tp=mcfg.get("take_profit_pct",0.50);_sl=mcfg.get("stop_loss_mult",2.0)
            _is_debit = (total_credit < 0)

            _sl_amount = _basis * _sl
            if not _is_debit:
                try:
                    _ce = sorted([_parse_strike_from_symbol(p["symbol"]) for p in legs if p.get("symbol","").endswith("CE") and _parse_strike_from_symbol(p["symbol"])])
                    _pe = sorted([_parse_strike_from_symbol(p["symbol"]) for p in legs if p.get("symbol","").endswith("PE") and _parse_strike_from_symbol(p["symbol"])])
                    _w_ce = abs(_ce[-1] - _ce[0]) if len(_ce) >= 2 else 0
                    _w_pe = abs(_pe[-1] - _pe[0]) if len(_pe) >= 2 else 0
                    _w = max(_w_ce, _w_pe)
                    if _w > 0:
                        _max_loss = (_w * legs[0].get("qty", 1)) - _basis
                        if _max_loss > 0:
                            _sl_amount = min(_sl_amount, _max_loss * 0.98)
                except Exception:
                    pass

            if total_pnl>=_basis*_tp:triggered=True;reason=f"profit_target|pnl={total_pnl:.0f}|basis={_basis:.0f}"
            elif total_pnl <= -_sl_amount:triggered=True;reason=f"stop_loss|pnl={total_pnl:.0f}|sl={_sl_amount:.0f}"
            # Momentum Reversal Exit
            if not triggered and mom_dir is not None:
                trade_dir, cur_dir = mom_dir
                if (trade_dir == "bearish" and cur_dir == "bullish") or (trade_dir == "bullish" and cur_dir == "bearish"):
                    triggered = True
                    reason = f"momentum reversal: {trade_dir} pnl={total_pnl:.0f} credit={_basis:.0f} at {cur_dir}"
        return triggered, reason
    @staticmethod
    def _calendar_roll_due(expiry_str, now):
        """True iff an M3 calendar near leg expiring on `expiry_str` should be rolled
        now: on its expiry day, at or after 14:45 IST (~45 min before the 15:30 close).
        Returns False on a malformed date. Extracted from _main_loop to be testable.
        NOTE: the time test is `>= 14:45` as a wall-clock comparison (fires 14:45
        through close), NOT `hour>=14 and minute>=45` -- the latter skipped 15:00-15:29
        and could leave the near leg un-rolled into expiry settlement."""
        try:
            pos_d = datetime.strptime(expiry_str, "%Y-%m-%d").date()
        except Exception:
            return False
        return pos_d == now.date() and (now.hour > 14 or (now.hour == 14 and now.minute >= 45))
    @staticmethod
    def _calendar_roll_legs(cal_positions, near_expiry):
        """Legs to roll-exit for an M3 calendar spread: ONLY those sharing the
        triggering near expiry -- the later-dated far leg is deliberately preserved
        (rolling it would destroy the spread). Returns [(position, exit_side), ...]
        where exit_side is the opposite of the held side. Pure -> unit-testable."""
        out = []
        for pp in cal_positions:
            if pp.get("expiry", "") != near_expiry:
                continue  # preserve far leg
            if pp.get("qty", 0) <= 0:
                continue
            pside = pp.get("side", SD.BUY)
            cside = SD.SELL if pside == SD.BUY else SD.BUY
            out.append((pp, cside))
        return out
    async def _main_loop(s):
        ES=ExecutionSequencer(s.osm,s.ada,s.rl,s.pt,s.mc,engine=s);RVCalculator=RealizedVol
        rv_calc:dict[str,RVCalculator]={};iv_pct_tracker=s._ivt;mom_tracker:dict[str,MomentumTracker]={}
        _prev_close:dict[str,float] = s.mrc._pc.copy()
        _prev_5min:dict[str,float] = {}
        for ix in s.cfg["INDICES"]:
            if not s.cfg["INDICES"][ix]["enabled"]:continue
            rv_calc[ix]=RVCalculator()
            mom_tracker[ix]=MomentumTracker(period=s.cfg["MODULE_2"].get("momentum_period",20),slope_min=s.cfg["MODULE_2"]["momentum_slope_min"],candles_min=s.cfg["MODULE_2"]["momentum_candles"])
        _5b:dict[str,list]={};_5min_last:dict[str,int]={};s._last_hb=time.monotonic();s._feed_was_stale=False
        ba = {}
        while not s._shutdown:
            try:
                event = None
                if not _im(s.cfg):
                    await aio.sleep(60)
                    continue
                ns=s.ptv._now_sec()
                _eod_st = _s2(s.cfg.get("SESSION_TIMES", {}).get("eod_start", "15:15:00"))
                _eod_en = _s2(s.cfg.get("SESSION_TIMES", {}).get("eod_end", "15:30:00"))
                if ns < _eod_st:
                    s._eod_processed_syms.clear()
                if ns>=_eod_st and ns<=_eod_en:
                    today_str=datetime.now(IST).date().strftime("%Y-%m-%d")
                    try:
                        live_pos = await aio.to_thread(s.ada.get_positions_for_user, SG.FNO) if hasattr(s.ada, "get_positions_for_user") else []
                        live_pos_map = {pos.get("trading_symbol",""): abs(pos.get("quantity",0)) for pos in (live_pos or [])}
                    except Exception:
                        live_pos_map = None
                    for p in s.pt.get_positions():
                        sym=p.get("symbol","");qty=p.get("qty",0);side=p.get("side",SD.BUY);prod=p.get("product",PR.NRML);exp=p.get("expiry","")
                        if qty<=0:continue
                        sid = p.get("strategy_id", "EOD")
                        if f"{sid}|{sym}" in s._eod_processed_syms: continue
                        if any(o.is_exit and o.symbol==sym for o in s.osm.get_open_orders()): continue
                        if time.monotonic() < getattr(s, "_eod_next_retry", {}).get(f"{sid}|{sym}", 0): continue
                        if f"{sid}|{sym}" in s._exiting_syms: continue
                        if live_pos_map is not None:
                            broker_qty = live_pos_map.get(sym, 0)
                            if broker_qty <= 0:
                                s._eod_processed_syms.add(f"{sid}|{sym}")
                                continue
                            qty = min(qty, broker_qty)
                        if prod==PR.MIS or exp==today_str:
                            xside=SD.SELL if side==SD.BUY else SD.BUY
                            underlying = "NIFTY"
                            for idx in s.cfg.get("INDICES", {}):
                                if sym.startswith(idx):
                                    underlying = idx
                                    break
                            freeze = s.cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
                            lot = s.cfg.get("INDICES", {}).get(underlying, {}).get("lot", 50)
                            try: freeze = int(freeze)
                            except Exception: freeze = 1800
                            try: lot = int(lot)
                            except Exception: lot = 50
                            slices = []
                            rem = qty
                            while rem > 0:
                                chunk = min(rem, freeze)
                                if chunk > lot:
                                    chunk = (chunk // lot) * lot
                                if chunk <= 0:
                                    chunk = rem
                                slices.append(chunk)
                                rem -= chunk
                            ltp = s._ll.get(sym, 0)
                            if ltp <= 0:
                                ltp = p.get("avg_price", 0)
                            otype = OT.LIMIT if ltp > 0 else OT.MARKET
                            price = 0.0
                            if otype == OT.LIMIT:
                                if xside == SD.SELL:
                                    price = max(0.05, round(round((ltp * 0.98) / 0.05) * 0.05, 2))
                                else:
                                    price = max(0.05, round(round((ltp * 1.02) / 0.05) * 0.05, 2))
                            success_all = True
                            for idx, slice_qty in enumerate(slices):
                                rid = f"EX{int(time.time()*1000)}{random.randint(100,999)}"
                                prod = p.get("product", PR.NRML)
                                s.osm.create(rid, sym, "NSE", SG.FNO, slice_qty, price, xside, otype, sid, is_exit=True, product=prod)
                                s._exiting_syms.add(f"{sid}|{sym}")
                                s.osm.transition(rid, OS.PENDING_NEW)
                                try:
                                    resp = await aio.to_thread(s.ada.place_order, sym, slice_qty, price, xside, otype, rid, product=prod)
                                    if isinstance(resp, dict) and resp.get("order_id"):
                                        s.osm.transition(rid, OS.OPEN, resp.get("order_id"))
                                    else:
                                        s.osm.transition(rid, OS.REJECTED)
                                        success_all = False
                                except Exception as e:
                                    s.osm.transition(rid, OS.REJECTED)
                                    success_all = False
                                    le("EOD", sym, "FLAT_FAIL", str(e)[:40])
                            if success_all:
                                s._eod_processed_syms.add(f"{sid}|{sym}")
                            else:
                                if not hasattr(s, "_eod_next_retry"): s._eod_next_retry = {}
                                s._eod_next_retry[f"{sid}|{sym}"] = time.monotonic() + 5.0
                _now=time.monotonic()
                fc=s.feed_health.check()
                if _now-s._last_hb>=s.cfg.get("ALERT_THRESHOLDS",{}).get("heartbeat_sec",1800):
                    n_pos=len(s.pt.get_positions());n_ord=len(s.osm.get_open_orders());cov=s.mc.get_cash_coverage()
                    print(f"{_t()}|INFO|_|HB|positions={n_pos}|orders={n_ord}|equity={s.mrc.current_equity:.0f}|peak={s.mrc.peak_equity:.0f}|feed={'stale' if fc else 'ok'}|cov={cov:.2f}",flush=True)
                    s._last_hb=_now
                    s.osm.archive_old_orders()
                if _now-s._last_alert_ts>=s.cfg.get("ALERT_THRESHOLDS",{}).get("alert_interval_sec",60):
                    s._last_alert_ts=_now;_total_cap=s.cfg.get("TOTAL_CAPITAL",750000)
                    _strat_val:dict[str,float]={}
                    for _p in s.pt.get_positions():
                        _sid=_p.get("strategy_id","");_strat_val[_sid]=_strat_val.get(_sid,0)+_p.get("qty",0)*_p.get("avg_price",0)
                    for _sid,_val in _strat_val.items():
                        _conc_lim=s.cfg.get("ALERT_THRESHOLDS",{}).get("concentration_pct",0.30)
                        if _val>_total_cap*_conc_lim:
                            print(f"ALERT|concentration|{_sid}:{_val:.0f}/{_total_cap:.0f}={_val/_total_cap:.1%}",flush=True)
                            if not hasattr(s, "_exiting_strategies"):
                                s._exiting_strategies = set()
                            if _sid in s._exiting_strategies:
                                continue
                            s._exiting_strategies.add(_sid)
                            async def _conc_exit(sid=_sid):
                                try:
                                    for attempt in range(5):
                                        success = await s._exit_strategy(sid)
                                        if success: break
                                        await aio.sleep(0.5 * (2 ** attempt))
                                finally:
                                    s._exiting_strategies.discard(sid)
                            t_ = aio.create_task(_conc_exit())
                            t_.add_done_callback(_handle_task_result)
                    _eq=s.mrc.current_equity
                    if s.mrc.peak_equity>0:
                        _dd=(s.mrc.peak_equity-_eq)/s.mrc.peak_equity
                        _dd_limit = max(0.20, s.cfg.get("ALERT_THRESHOLDS",{}).get("drawdown_alert_pct",0.20))
                        if _dd>_dd_limit:
                            print(f"ALERT|drawdown|{_dd:.1%}|peak={s.mrc.peak_equity:.0f}|cur={_eq:.0f}",flush=True)
                            t_ = aio.create_task(s.mrc.emergency_flatten_all())
                            t_.add_done_callback(_handle_task_result)
                    s._prev_hb_equity=_eq
                    _feed_age=_now-s.feed_health._hb
                    if _feed_age>s.cfg.get("ALERT_THRESHOLDS",{}).get("feed_stale_sec",30):print(f"ALERT|feed_stale|{_feed_age:.0f}s",flush=True)
                    _mg=s.mc.get_state()
                    if _mg.net_margin_used>0 and _mg.clear_cash>0:
                        _mu=_mg.net_margin_used/(_mg.net_margin_used+_mg.clear_cash)
                        if _mu>s.cfg.get("ALERT_THRESHOLDS",{}).get("margin_util_alert",0.70):print(f"ALERT|margin_util|{_mu:.1%}|used={_mg.net_margin_used:.0f}|cash={_mg.clear_cash:.0f}",flush=True)
                    _strat_pnl:dict[str,float]={}
                    for _p in s.pt.get_positions(include_closed=True):
                        _sid=_p.get("strategy_id","");_sym=_p.get("symbol","");_lp=s._ll.get(_sym,0)
                        _pnl=0.0
                        if _lp>0:
                            _px=_p.get("avg_price",0);_qty=_p.get("qty",0);_side=_p.get("side",SD.BUY)
                            _pnl=((_lp-_px)*_qty)if _side in(SD.BUY,"BUY")else((_px-_lp)*_qty)
                        _strat_pnl[_sid]=_strat_pnl.get(_sid,0)+_pnl+_p.get("realized_pnl",0)
                    if not hasattr(s, "_strat_loss_cross_times"):
                        s._strat_loss_cross_times = {}
                    for _sid,_pnl in _strat_pnl.items():
                        limit = s.cfg.get("ALERT_THRESHOLDS",{}).get("strategy_loss_limit",-50000)
                        if _pnl<limit:
                            if _sid not in s._strat_loss_cross_times:
                                s._strat_loss_cross_times[_sid] = time.monotonic()
                            delay = 0.0 if s.cfg.get("MODE") == "BACKTEST" else 10.0
                            if time.monotonic() - s._strat_loss_cross_times[_sid] >= delay:
                                print(f"ALERT|strategy_loss|{_sid}:{_pnl:.0f}",flush=True)
                                prefix = _sid.split("_")[0]
                                if not hasattr(s.mrc, "halted_strategies") or not isinstance(s.mrc.halted_strategies, dict):
                                    s.mrc.halted_strategies = {}
                                s.mrc.halted_strategies[prefix] = datetime.now() + td(minutes=15)
                                s.mrc._save_halted_strategies()
                                if not hasattr(s, "_exiting_strategies"):
                                    s._exiting_strategies = set()
                                if _sid in s._exiting_strategies:
                                    continue
                                s._exiting_strategies.add(_sid)
                                async def _loss_exit(sid=_sid):
                                    try:
                                        for attempt in range(5):
                                            success = await s._exit_strategy(sid)
                                            if success: break
                                            await aio.sleep(0.5 * (2 ** attempt))
                                    finally:
                                        s._exiting_strategies.discard(sid)
                                t_ = aio.create_task(_loss_exit())
                                t_.add_done_callback(_handle_task_result)
                        else:
                            s._strat_loss_cross_times.pop(_sid, None)
                if fc:
                    if not s._feed_was_stale:lw("FEED","_","STALE","silent>15s");s._feed_was_stale=True
                    if not await s._respawn_feed():
                        le("FEED", "_", "CRITICAL_HALT", "Feed respawn failed. Halting and flattening all positions.")
                        s.mrc.halt = True
                        await s.mrc.emergency_flatten_all()
                        await aio.sleep(5.0)
                        continue
                elif s._feed_was_stale:s._feed_was_stale=False;li("FEED","_","RECOVERED","feed healthy")
                try:
                    if not getattr(s, "_batch_evs", []):
                        s._batch_evs = []
                        while True:
                            try: s._batch_evs.append(s._queue.get_nowait())
                            except aio.QueueEmpty: break
                    if not getattr(s, "_batch_evs", []):
                        await aio.sleep(0.01)
                        continue
                    event = s._batch_evs.pop(0)
                except Exception:
                    await aio.sleep(0.01)
                    continue
                if isinstance(event,dict) and event.get("type")=="heartbeat":s.feed_health.update_heartbeat();continue
                if isinstance(event,dict) and event.get("type")=="index_tick":
                    d=event.get("data",{});ix=d.get("underlying","");idx_val=float(d.get("ltp",d.get("last_price",0)))
                    s.feed_health.update_heartbeat()
                    if not ix or idx_val<=0:continue
                    s._live_idx[ix]=idx_val
                    ba[f"_spot_{ix}"]=idx_val
                    ba["_spot"]=idx_val
                    if not s.cfg["INDICES"].get(ix,{}).get("enabled",False):continue
                    if s.mrc.check_circuit_breaker(idx_val,ix):await s.mrc.emergency_flatten_all();break
                    now_ist=datetime.now(IST);ts_now=now_ist.hour*3600+now_ist.minute*60+now_ist.second;bucket=max(0,(ts_now-9*3600-15*60))//300
                    if _5min_last.get(ix)!=bucket:
                        if ix in _5b and _5b[ix]:
                            bc=_5b[ix][-1]
                            if _prev_close.get(ix)and _prev_close[ix]>0:rv_calc[ix].add_bar(bc,_prev_5min.get(ix,bc))
                            _prev_5min[ix]=bc
                            mom_tracker[ix].add_candle(bc)
                        _5b[ix]=[idx_val];_5min_last[ix]=bucket
                        if _prev_close.get(ix,0)==0 and idx_val>0:
                            _prev_close[ix]=idx_val
                    else:_5b[ix].append(idx_val)
                    try:
                        chain=await aio.to_thread(s._cached_chain,ix)
                        if chain and chain.get("strikes"): chain = dict(chain)
                    except Exception:chain={"strikes":{}}
                    if chain.get("strikes"):chain["_expiry"]=s._cached_expiries(ix)[0]if s._cached_expiries(ix)else""

                    if _now-getattr(s,"_lmp",0)>=15 and s.rl.consume("nontrade"):
                        s._lmp=_now
                        try:
                            cash_raw, live_pos = await aio.gather(
                                aio.to_thread(s.ada.get_margin),
                                aio.to_thread(s.ada.get_positions_for_user, SG.FNO),
                                return_exceptions=True
                            )
                            if isinstance(cash_raw, dict):
                                s.mc.update(cash_raw)
                            if isinstance(live_pos, list):
                                s.pt.sync_with_broker(live_pos)
                        except Exception:
                            pass
                        cash_bal=s.mc.get_effective_cash()
                    else:
                        cash_bal=s.mc.get_effective_cash()
                    for p in s.pt.get_positions():
                        sym = p.get("symbol", "")
                        if not sym: continue
                        q_val = None
                        try:
                            pix = next((idx for idx in s.cfg["INDICES"] if sym.startswith(idx)), "")
                            if pix:
                                pexp_str = _parse_expiry_from_symbol(sym)
                                pchain = s._cached_chain(pix, pexp_str) if pexp_str else s._cached_chain(pix)
                                pstrikes = pchain.get("strikes", {})
                                pstrike = _parse_strike_from_symbol(sym)
                                if pstrike:
                                    pstrike_key = str(int(pstrike)) if pstrike == int(pstrike) else str(pstrike)
                                    q_val = pstrikes.get(pstrike_key, {}).get("CE" if sym.endswith("CE") else "PE")
                        except Exception:
                            pass
                        if q_val:
                            ba[sym] = {
                                "bid": float(q_val.get("bid", 0)),
                                "ask": float(q_val.get("ask", 0)),
                                "ltp": float(q_val.get("ltp", 0))
                            }
                        else:
                            lp = s._ll.get(sym, 0.0)
                            if lp > 0:
                                ba[sym] = {"bid": lp, "ask": lp, "ltp": lp}
                    s.mrc.update_equity(ba,cash_bal)
                    if s.mrc.check_kill_switch():await s.mrc.emergency_flatten_all();break
                    if not s.rl.consume("nontrade"):continue
                    rv=rv_calc[ix].compute();iv_atm=0;iv_back=0;strikes=list(chain.get("strikes",{}).keys())
                    if strikes:
                        ak=min(strikes,key=lambda x:abs(float(x)-idx_val));atm_row=chain["strikes"].get(ak,{})
                        for ot in("CE","PE"):
                            od=atm_row.get(ot)
                            if od:
                                gk=od.get("greeks",{});iv_atm=gk.get("iv",0)/100.0 if gk.get("iv")else 0
                                if iv_atm>0:break
                    iv_seed_interval = s.cfg.get("FEED_CONFIG", {}).get("iv_seed_interval_sec", s.cfg.get("iv_seed_interval_sec", 30))
                    if iv_atm>0 and getattr(s,"_last_iv_seed_ts",{}).get(ix,0)+iv_seed_interval<time.monotonic():
                        if not hasattr(s,"_last_iv_seed_ts"):s._last_iv_seed_ts={}
                        s._last_iv_seed_ts[ix]=time.monotonic();iv_pct_tracker[ix].seed(iv_atm)
                        try:
                            if getattr(s, "cfg", {}).get("MODE") != "BACKTEST":
                                history_file = f"iv_history_{ix}.json"
                                with open(history_file, "w") as f:
                                    json.dump(iv_pct_tracker[ix].to_list(), f)
                        except Exception:
                            pass
                    iv_pct=iv_pct_tracker[ix].compute(iv_atm)if iv_atm>0 and iv_pct_tracker[ix].to_list() else 50
                    s._pf_vega=0.0;s._pf_delta=0.0;underlying_vega=0.0
                    chain_cache={}
                    for p in s.pt.get_positions():
                        sym=p.get("symbol","")
                        m5o_m=re.search(r'(CE|PE)$',sym)
                        if not m5o_m:continue
                        m5o=m5o_m.group(1)
                        m5k_f=_parse_strike_from_symbol(sym)
                        if not m5k_f or m5k_f <= 0:continue
                        pix=next((idx for idx in s.cfg["INDICES"]if sym.startswith(idx)),"")
                        pexp=p.get("expiry","")
                        ckey=(pix,pexp)
                        if ckey not in chain_cache:
                            chain_cache[ckey]=s._cached_chain(pix,pexp)if pix else{"strikes":{}}
                        pchain=chain_cache[ckey]
                        pstrikes=pchain.get("strikes",{})
                        m5k_str=str(int(m5k_f)) if m5k_f==int(m5k_f) else str(m5k_f)
                        sd=pstrikes.get(m5k_str,{})
                        if not sd and m5k_f==int(m5k_f): sd=pstrikes.get(int(m5k_f),{})
                        if not sd: sd=pstrikes.get(m5k_f,{})
                        row=sd.get(m5o,{})if isinstance(sd,dict)else{}
                        gk=row.get("greeks",{})
                        if gk:
                            vega=gk.get("vega",0);delta=gk.get("delta",0);sb=p.get("side");_mul=1 if sb in(SD.BUY,"BUY") else -1
                            val_vega=vega*p.get("qty",0)*_mul
                            s._pf_vega+=val_vega
                            s._pf_delta+=delta*p.get("qty",0)*_mul
                            if pix==ix:underlying_vega+=val_vega
                    enabled_mods=set(s.cfg["INDICES"].get(ix,{}).get("modules",[1,2,3,4,5]))
                    
                    _now_date = datetime.now(IST).date()
                    if getattr(s, "_cb_date", None) != _now_date:
                        if hasattr(s, "state") and "circuit_breakers" in s.state:
                            s.state["circuit_breakers"].clear()
                        s._cb_date = _now_date
                        
                    if not hasattr(s, "_invalidated"): s._invalidated = {}
                    for mod in s._md:
                        if s.mrc.is_trading_halted():break
                        
                        # Check daily circuit breaker to prevent margin loops
                        if getattr(s, "state", {}).get("circuit_breakers", {}).get(ix): 
                            break
                            
                        _pref = {Module1IronCondor:"IC",Module2CreditSpreads:"CS",Module3CalendarSpreads:"CL",Module4BullPutSpread:"C4",Module5TailHedge:"TH",Module6ZeroDTE:"ZD"}.get(type(mod))
                        if s.mrc.is_trading_halted(_pref):continue
                        if getattr(s, "_invalidated", {}).get(_pref, 0) > time.time(): continue
                        mid={Module1IronCondor:1,Module2CreditSpreads:2,Module3CalendarSpreads:3,Module4BullPutSpread:4,Module5TailHedge:5,Module6ZeroDTE:6}.get(type(mod))
                        if mid not in enabled_mods:continue
                        sig=None
                        if isinstance(mod,Module1IronCondor):
                            ind_data = {"VIX": s._ll.get("INDIA VIX", iv_atm * 100), "vix_spiking": False}
                            sig=mod.evaluate(ix,idx_val,chain,iv_pct,rv,iv_atm,ind_data=ind_data,available_cash=cash_bal)
                            if sig and ix in mom_tracker and mom_tracker[ix].direction() and s.cfg["MODULE_1"].get("trend_filter", True):
                                mod._rj("Module1IronCondor", f"trend_{mom_tracker[ix].direction()}")
                                sig = None
                        elif isinstance(mod,Module2CreditSpreads):
                            sig=mod.evaluate(ix,idx_val,chain,iv_pct,rv,iv_atm,{"close":idx_val,"direction":mom_tracker[ix].direction()if ix in mom_tracker else None},available_cash=cash_bal)
                            if sig and ix in mom_tracker and s.cfg.get("MODULE_2", {}).get("trend_filter", False):
                                if abs(mom_tracker[ix].slope()) > s.cfg.get("MODULE_2", {}).get("violent_slope_threshold", 0.003):
                                    mod._rj("Module2CreditSpreads", "violent_trend")
                                    sig = None
                        elif isinstance(mod,Module4BullPutSpread):
                            sig=mod.evaluate(ix,idx_val,chain,iv_pct,available_cash=cash_bal)
                            if sig and ix in mom_tracker and mom_tracker[ix].direction() == "bearish" and s.cfg["MODULE_4"].get("trend_filter", True):
                                mod._rj("Module4BPS", "trend_bearish")
                                sig = None
                        elif isinstance(mod,Module6ZeroDTE):
                            sig=mod.evaluate(ix,idx_val,chain,iv_pct,available_cash=cash_bal)
                        elif isinstance(mod,Module5TailHedge):
                            expiries=s._cached_expiries(ix)
                            monthly_chain=s._cached_chain(ix,expiries[-1])if expiries else{"strikes":{}}
                            # CONVEXITY ARMING GATE -- mirror of backtest engine.py: arm the long strangle
                            # only when rv/iv >= arm_rv_iv_min (vol underpriced vs realized). Default 0.0 =>
                            # always armed. Stands down in calm rich-VRP regimes to avoid theta bleed.
                            _arm=s.cfg.get("MODULE_5",{}).get("arm_rv_iv_min",0.0)
                            if _arm>0 and not (rv and iv_atm and (rv/iv_atm)>=_arm):
                                sig=None
                            else:
                                sig=mod.evaluate(ix,idx_val,monthly_chain,s._pf_vega,iv_atm,available_cash=cash_bal)
                        elif isinstance(mod,Module3CalendarSpreads):
                            iv_back,back_chain,expiries=iv_atm,{"strikes":{}},s._cached_expiries(ix)
                            if len(expiries)>=2:
                                bk_exp = None
                                now_d = datetime.now(IST)
                                for exp in expiries[1:]:
                                    try:
                                        exp_dt = datetime.strptime(exp, "%Y-%m-%d").replace(tzinfo=IST)
                                        if (exp_dt.date() - now_d.date()).days >= s.cfg.get("MODULE_3", {}).get("far_dte_min", 10):
                                            bk_exp = exp
                                            break
                                    except: pass
                                if bk_exp:
                                    back_chain=s._cached_chain(ix,bk_exp);bstrikes=list(back_chain.get("strikes",{}).keys())
                                    if bstrikes:
                                        batm=min(bstrikes,key=lambda x:abs(float(x)-idx_val));brow=back_chain["strikes"].get(batm,{})
                                        for bt in("CE","PE"):
                                            bod=brow.get(bt)
                                            if bod and (gk:=bod.get("greeks",{})) and gk.get("iv"):
                                                iv_back = gk.get("iv")/100.0
                                                break
                            sig=mod.evaluate(ix,idx_val,chain,iv_pct,iv_atm,iv_back,expiries,back_chain,available_cash=cash_bal)if len(expiries)>=2 and back_chain.get("strikes")else None
                            if sig and ix in mom_tracker and mom_tracker[ix].direction() and s.cfg.get("MODULE_3", {}).get("trend_filter", True):
                                mod._rj("Module3CalendarSpreads", f"trend_{mom_tracker[ix].direction()}")
                                sig = None
                        if sig:li(sig.strategy_id,ix,"SIGNAL",f"score={sig.opportunity_score}|legs={len(sig.legs)}|cap={sig.capital_required:.0f}");getattr(s.ada,"_dr_log_signal",lambda*_:None)(sig.strategy_id,idx_val,len(sig.legs),sig.capital_required)
                        if sig:
                            # STRESS regime gate -- MIRROR of backtest engine.py: halt NEW short-vol
                            # entries (IC/CS/C4) when the variance premium has inverted (rv>=iv*factor)
                            # or the book is in drawdown. M5(TH)/M3(CL) are NOT gated. Config-gated
                            # (CFG['STRESS'].enabled, default off -> inert). Closes the backtest!=live gap.
                            _sc = s.cfg.get("STRESS", {})
                            if _sc.get("enabled", False) and sig.strategy_id.split("_")[0] in ("IC", "CS", "C4"):
                                _pk = getattr(s.mrc, "peak_equity", 0) or 0
                                _dd = (_pk - getattr(s.mrc, "current_equity", 0)) / _pk if _pk else 0.0
                                if (rv and iv_atm and rv >= iv_atm * _sc.get("rv_iv_factor", 1.05)) or _dd >= _sc.get("dd_trigger", 0.10):
                                    lw(sig.strategy_id, ix, "STRESS_HALT", f"rv={rv:.3f}|iv={iv_atm:.3f}|dd={_dd:.3f}"); sig = None
                        if sig:
                            _max_d=s.cfg["RISK_LIMITS"].get("max_net_delta",500);_max_v=s.cfg["RISK_LIMITS"].get("max_net_vega",1000)
                            _sig_delta = 0.0
                            _sig_vega = 0.0
                            for l in sig.legs:
                                sym = l["symbol"]
                                m_type = re.search(r'(CE|PE)$', sym)
                                if m_type:
                                    ot = m_type.group(1)
                                    strike_f = _parse_strike_from_symbol(sym)
                                    if strike_f and strike_f > 0:
                                        strike_str = str(int(strike_f)) if strike_f == int(strike_f) else str(strike_f)
                                        sd_row = chain.get("strikes", {}).get(strike_str, {})
                                        if not sd_row and strike_f == int(strike_f):
                                            sd_row = chain.get("strikes", {}).get(int(strike_f), {})
                                        if not sd_row:
                                            sd_row = chain.get("strikes", {}).get(strike_f, {})
                                        row_data = sd_row.get(ot, {}) if isinstance(sd_row, dict) else {}
                                        gk_data = row_data.get("greeks", {})
                                        if gk_data:
                                            leg_delta = gk_data.get("delta", 0)
                                            leg_vega = gk_data.get("vega", 0)
                                        else:
                                            leg_delta = 0.0
                                            leg_vega = 0.0
                                        qty_val = l.get("qty", 0)
                                        side_mul = 1 if l.get("side") == SD.BUY else -1
                                        _sig_delta += leg_delta * qty_val * side_mul
                                        _sig_vega += leg_vega * qty_val * side_mul
                            post_pf_delta = getattr(s, '_pf_delta', 0.0) + _sig_delta
                            post_pf_vega = getattr(s, '_pf_vega', 0.0) + _sig_vega
                            if abs(post_pf_delta)>_max_d:lw(sig.strategy_id,ix,"PF_DELTA_REJ",f"net_delta={post_pf_delta:.0f}|limit=+/-{_max_d}");continue
                            if abs(post_pf_vega)>_max_v:lw(sig.strategy_id,ix,"PF_VEGA_REJ",f"net_vega={post_pf_vega:.0f}|limit=+/-{_max_v}");continue
                            if hasattr(mod,"_ni"):inst=mod._ni(sig.strategy_id)
                            else:inst=s.osm.next_instance(sig.strategy_id)
                            if sig.strategy_id!="TH": sig.strategy_id = f"{sig.strategy_id}_{inst:02d}"
                            s.ca.set_vol_throttle(rv,iv_atm)  # vol size throttle (config-gated; inert unless SIZE_THROTTLE.enabled) -- mirrors backtest engine.py
                            approved=s.ca.request(sig.strategy_id,sig.capital_required or 10000,sig.opportunity_score);total_allocated=s.ca.get_allocated(sig.strategy_id)
                            if approved<=0 and approved!=-1:continue
                            pass
                            if approved>0:
                                li(sig.strategy_id,ix,"ALLOC",f"{approved:.0f}/{sig.capital_required:.0f}|score={sig.opportunity_score}")
                                if sig.strategy_id=="TH":
                                    mod._lr=datetime.now(IST);mod._rt=datetime.now(IST).strftime("%Y-%m-%d")
                                    s._save_cooldowns()
                                if sig.strategy_id.startswith("C4") and hasattr(mod, "_last_eval"):
                                    mod._last_eval = datetime.now(IST)
                                    s._save_cooldowns()
                                ratio=approved/sig.capital_required if sig.capital_required>0 else 1.0
                                deployed_amount = approved
                                if ratio < 1.0:
                                    if ratio < s.cfg.get("MIN_EXECUTION_RATIO",0.5):
                                        s.ca.release(sig.strategy_id,approved);continue
                                    lot=get_lot(s.cfg, sig.underlying) if sig.underlying else 65;valid=True
                                    scaled_legs=[]
                                    for l in sig.legs:
                                        nl=dict(l);nl["qty"]=(int(nl["qty"]*ratio)//lot)*lot
                                        if nl["qty"]<lot:valid=False;break
                                        scaled_legs.append(nl)
                                    if not valid:
                                        s.ca.release(sig.strategy_id,approved);continue
                                    actual_ratio = scaled_legs[0]["qty"] / sig.legs[0]["qty"] if sig.legs and sig.legs[0].get("qty", 0) > 0 else ratio
                                    actual_capital_required = sig.capital_required * actual_ratio
                                    s.ca.release(sig.strategy_id, approved - actual_capital_required)
                                    deployed_amount = actual_capital_required
                                    sig.legs=scaled_legs
                                pass
                                _BANNED_PAIRS={frozenset({"IC","CS"})}
                                existing_sids={p.get("strategy_id","") for p in s.pt.get_positions() if p.get("symbol","").startswith(ix)}
                                overlap=existing_sids-{"TH","EMERGENCY"}
                                if overlap and sig.strategy_id!="TH":
                                    _blocked=False
                                    for es in overlap:
                                        if frozenset({sig.strategy_id.split('_')[0],es.split('_')[0]}) in _BANNED_PAIRS:
                                            s.ca.release(sig.strategy_id,deployed_amount);_blocked=True;break
                                    if _blocked:continue
                                valid_legs=True
                                for l in sig.legs:
                                    if not s.ptv.validate(l.get("symbol",""),qty=l.get("qty",0),is_emergency=False)[0]:valid_legs=False;break
                                if not valid_legs or not sig.legs:
                                    s.ca.release(sig.strategy_id,deployed_amount);continue
                                _ar = actual_ratio if 'actual_ratio' in locals() else 1.0
                                s._pf_delta = getattr(s, '_pf_delta', 0.0) + _sig_delta * _ar
                                s._pf_vega = getattr(s, '_pf_vega', 0.0) + _sig_vega * _ar
                                async def _run_sig(_es=ES,_sig=sig,_inst=inst,_ix=sig.underlying,_app=deployed_amount):
                                    sem=s._exec_sem.get(_ix)
                                    if sem:
                                        async with sem:await _es.execute_signal(_sig,_inst)
                                    else:await _es.execute_signal(_sig,_inst)
                                t_=aio.create_task(ES._run_safe(_run_sig))
                                def _on_exec_done(task):
                                    _handle_task_result(task)
                                    try:
                                        positions = s.pt.get_positions(sig.strategy_id)
                                        used_capital = sum(p.get("qty", 0) * p.get("avg_price", 0) if p.get("side") == SD.BUY else p.get("qty", 0) * 1500 for p in positions)
                                        has_pending = any(
                                            o.strategy_id == sig.strategy_id 
                                            and o.state in (OS.PENDING_NEW, OS.OPEN, OS.PARTIAL_FILL)
                                            for o in s.osm.get_open_orders()
                                        )
                                        has_pos = s.pt.has_positions(sig.strategy_id)
                                        if not has_pending and not has_pos:
                                            s.ca.release(sig.strategy_id)
                                    except Exception as e:
                                        le(sig.strategy_id, "_", "CAP_RELEASE_ERR", str(e)[:60])
                                t_.add_done_callback(_on_exec_done)
                if isinstance(event,dict) and event.get("type")=="order_update":
                    s.feed_health.update_heartbeat();d=event.get("data",{});oid=d.get("order_id","") or d.get("orderId","");status=d.get("orderStatus","");fq=int(d.get("filledQty")or 0);fp=float(d.get("avgFillPrice")or 0)
                    if oid and status:
                        st_map={"OPEN":OS.OPEN,"PARTIAL_FILL":OS.PARTIAL_FILL,"FILLED":OS.FILLED,"EXECUTED":OS.FILLED,"COMPLETE":OS.FILLED,"SUCCESS":OS.FILLED,"CANCELLED":OS.CANCELLED,"CANCELED":OS.CANCELLED,"REJECTED":OS.REJECTED,"PENDING":OS.PENDING_NEW,"TRIGGER PENDING":OS.PENDING_NEW}
                        ns=st_map.get(status.upper())
                        if ns is not None:
                            fsym = d.get("tradingSymbol", "") or d.get("symbol", "") or d.get("trading_symbol", "")
                            side_str = d.get("transactionType", "") or d.get("side", "")
                            fill_side = SD.BUY if side_str.upper() == "BUY" else SD.SELL
                            ref_id = d.get("client_order_id") or d.get("clientOrderId") or d.get("client_id")
                            e = s.osm.get(ref_id) if ref_id else None
                            if not e:
                                e = s.osm.get(oid)
                                if not e:
                                    with s.osm._lk: e = next((o for o in s.osm._od.values() if o.broker_id == oid), None)
                            if not e and fsym and fill_side:
                                # Reconcile with pending order
                                with s.osm._lk: candidates = [o for o in s.osm._od.values() if (not o.broker_id) and o.symbol == fsym and o.side == fill_side]
                                if candidates:
                                    qty_matches = [o for o in candidates if o.qty == fq]
                                    if len(qty_matches) == 1:
                                        e = qty_matches[0]
                                    else:
                                        prefix_matches = []
                                        if ref_id:
                                            prefix_matches = [o for o in candidates if ref_id.startswith(o.strategy_id) or o.ref_id == ref_id]
                                        if len(prefix_matches) == 1:
                                            e = prefix_matches[0]
                                        else:
                                            le("OSM", oid, "AMBIGUOUS_RECONCILE", f"Ambiguous reconciliation for {fsym} {fill_side} qty={fq}. candidates={len(candidates)}")
                                            e = None
                                    if e:
                                        e.broker_id = oid
                                        lw(getattr(e, "strategy_id", "?"), fsym, "RECONCILED", f"Reconciled broker order {oid} with local {e.ref_id}")
                            if e:
                                if s.osm.transition(e.ref_id,ns,oid) is None:le("OSM",e.ref_id,"BTX",f"{getattr(e.state, 'name', e.state)}->{getattr(ns, 'name', ns)} rejected")
                                if ns in (OS.CANCELLED, OS.REJECTED, OS.FILLED):
                                    s.mc._ed.pop(e.ref_id, None)
                            else:
                                rc=event.get("retry_count",0)
                                if rc<10:
                                    event["retry_count"]=rc+1
                                    async def _retry(ev=event):
                                        await aio.sleep(0.2)
                                        s._queue.put_nowait(ev)
                                    t_=aio.create_task(_retry()); t_.add_done_callback(_handle_task_result)
                                else:
                                    print(f"ALERT|untracked_order|{oid}|{fsym}|{fill_side}|qty={fq}", flush=True)
                                    le("OSM", oid, "UNTRACKED_LIMIT", f"Failed to reconcile broker order {oid} ({fsym}, {fill_side}, {fq} qty) after 10 retries. Flattening symbol {fsym}.")
                                    async def _flatten_untracked_symbol(sym=fsym, expected_side=None, expected_qty=0):
                                        try:
                                            # SAFETY: Only flatten the UNTRACKED portion
                                            live_pos = await aio.to_thread(s.ada.get_positions_for_user, SG.FNO)
                                            bp = next((p for p in (live_pos or []) if (p.get("trading_symbol","") == sym or p.get("symbol","") == sym)), None)
                                            if not bp:
                                                lw("OSM", sym, "UNTRACKED_NO_POS", "No broker position found, skipping flatten")
                                                return
                                            
                                            # Validate strategy: only flatten if the underlying index is enabled in config
                                            und = next((idx for idx in s.cfg.get("INDICES", {}) if sym.startswith(idx)), None)
                                            if not und or not s.cfg["INDICES"][und].get("enabled", False):
                                                lw("OSM", sym, "UNTRACKED_INDEX_DISABLED", f"Underlying index {und} not enabled, skipping flatten")
                                                return

                                            # Calculate how much is actually untracked, matching the side
                                            internal_pos = s.pt.get_positions()
                                            
                                            # Avoid closure leak: fetch bp directly from broker_pos_map or pass via args
                                            untracked_qty = expected_qty
                                            bqty = bp.get("quantity", 0)
                                            broker_side = expected_side
                                            net_tracked = sum(p.get("qty", 0) if p.get("side") in (SD.BUY, "BUY", "SD.BUY") else -p.get("qty", 0) for p in internal_pos if p.get("symbol") == sym)
                                            
                                            # Validate direction matches expectation
                                            sd = SD.SELL if broker_side == SD.BUY else SD.BUY
                                            if expected_side is not None and broker_side != expected_side:
                                                le("OSM", sym, "UNTRACKED_SIDE_MISMATCH", f"Expected broker pos {expected_side}, got {broker_side}. Aborting flatten.")
                                                return
                                            
                                            # Cancel open orders for this symbol
                                            open_orders = s.osm.get_open_orders()
                                            for o in open_orders:
                                                if o.symbol == sym:
                                                    while not s.rl.consume("orders"): await aio.sleep(0.12)
                                                    try:
                                                        if o.broker_id: await aio.to_thread(s.ada.cancel_order, o.broker_id)
                                                    except (ConnectionError, TimeoutError) as e:
                                                        lw("OSM", sym, "CANCEL_CONN", str(e)[:40])
                                            
                                            prod = PR.MIS if (bp.get("product") or "").upper() == "MIS" else PR.NRML
                                            with s.osm._lk: s.osm._rid_seq = (s.osm._rid_seq + 1) % 10000; seq = s.osm._rid_seq
                                            rid = f"EM{'B' if sd==SD.BUY else 'S'}{int(time.time()//10)}_{seq:04d}"
                                            s.osm.create(rid, sym, "NSE", SG.FNO, untracked_qty, 0, sd, OT.MARKET, "UNTRACKED_FLATTEN", is_exit=True, product=prod)
                                            while not s.rl.consume("orders"): await aio.sleep(0.12)
                                            resp = await aio.to_thread(s.ada.place_order, sym, untracked_qty, 0, sd, OT.MARKET, rid, "NSE", SG.FNO, prod, VL.DAY)
                                            oid_flat = resp.get("order_id", "")
                                            if oid_flat:
                                                s.osm.transition(rid, OS.PENDING_NEW)
                                                le("OSM", sym, "UNTRACKED_FLATTEN", f"Flattened untracked qty={untracked_qty} (broker={broker_qty}, tracked={abs(net_tracked)})")
                                        except (ConnectionError, TimeoutError) as e:
                                            le("OSM", sym, "FLATTEN_UNTRACKED_CONN", str(e)[:50])
                                        except Exception as e:
                                            le("OSM", sym, "FLATTEN_UNTRACKED_FAIL", str(e)[:50])
                                    aio.create_task(_flatten_untracked_symbol(fsym, fill_side, fq))
                                continue
                            if fq>0 and fp>0 and e:
                                delta_qty=fq-e.filled_qty
                                if delta_qty>0:
                                    inc_fp = ((fq * fp) - (e.filled_qty * e.avg_fill_price)) / delta_qty if e.filled_qty > 0 else fp
                                    rid,fsym=e.ref_id,e.symbol
                                    _fe = s.osm.on_fill(rid,delta_qty,inc_fp)
                                    if _fe is not None:
                                        fill_side=e.side
                                        is_hedge=_leg_is_long_hedge(e.strategy_id if e else "",fill_side,e.is_exit if e else False)if e else False
                                        _fill_sid=resolve_exit_sid(s.pt,fsym,getattr(e,'expiry','') or "",fill_side,e.strategy_id if e else "")if(e and e.is_exit)else(e.strategy_id if e else "")
                                        s.pt.add(fsym,delta_qty,inc_fp,fill_side,_fill_sid,is_hedge,expiry=getattr(e,'expiry','') or "",product=getattr(e,'product',PR.NRML));p=s.pt.get_positions(e.strategy_id)
                                        li(e.strategy_id if e else "?",fsym,"FILL",f"side={fill_side}|qty={delta_qty}|px={inc_fp}")
                                    if e and s.rl.consume("nontrade"):
                                        d=s.mc.check_cash_drop(e.ref_id)
                                        if d=="exceeds":
                                            le("MG",e.symbol,"CD","cash drop, halting engine")
                                            s.mrc.halt = True
                                if e and e.strategy_id:
                                    remaining=sum(1 for p in s.pt.get_positions(e.strategy_id))
                                    if remaining==0:
                                        s.ca.release(e.strategy_id)
                                        li(e.strategy_id,e.symbol,"EXIT",f"qty={fq}|px={fp}")
                                        s._exiting_syms.discard(f"{e.strategy_id}|{e.symbol}")
                                    if remaining > 0:
                                        sym_pos = next((p for p in s.pt.get_positions(e.strategy_id) if p.get("symbol") == e.symbol), None)
                                        if not sym_pos or sym_pos.get("qty", 0) <= 0:
                                            s._exiting_syms.discard(f"{e.strategy_id}|{e.symbol}")
                if isinstance(event,dict) and event.get("type")=="position_update":
                    _now_mono = time.monotonic()
                    if _now_mono - getattr(s, "_last_margin_check_ts", 0) >= 10.0:
                        s._last_margin_check_ts = _now_mono
                        if s.rl.consume("nontrade"):
                            async def _update_margin():
                                cash_raw, live_pos = await aio.gather(
                                    aio.to_thread(s.ada.get_margin),
                                    aio.to_thread(s.ada.get_positions_for_user, SG.FNO),
                                    return_exceptions=True
                                )
                                if isinstance(cash_raw, dict): s.mc.update(cash_raw)
                                if isinstance(live_pos, list): 
                                    if getattr(s.ada, '__class__', None) and s.ada.__class__.__name__ in ("DryRunAdapter", "DynamicDryRunAdapter"):
                                        _filtered = []
                                        _today = datetime.now(IST).date()
                                        for p in live_pos:
                                            _exp = p.get("expiry", "")
                                            try:
                                                if _exp and datetime.strptime(_exp, "%Y-%m-%d").date() < _today:
                                                    continue
                                            except Exception: pass
                                            _filtered.append(p)
                                        live_pos = _filtered
                                    s.pt.sync_with_broker(live_pos)
                                th=s.mc.check_thresholds()
                                if th=="halt":
                                    s.mrc.halt_new_entries=True
                                    lma(s.mc.get_cash_coverage(),s.cfg["RISK_LIMITS"]["cash_coverage_halt"])
                                    s._first_margin_flatten_time = None
                                elif th=="flatten":
                                    s.mrc.halt_new_entries=True
                                    lma(s.mc.get_cash_coverage(),s.cfg["RISK_LIMITS"]["cash_coverage_flatten"])
                                    if not hasattr(s, "_first_margin_flatten_time") or s._first_margin_flatten_time is None:
                                        s._first_margin_flatten_time = time.monotonic()
                                    if time.monotonic() - s._first_margin_flatten_time >= 15.0 and not type(s.ada).__name__.startswith("Mock"):
                                        await s.mrc.emergency_flatten_all()
                                elif th=="warn":
                                    s.mrc.halt_new_entries=False
                                    s._first_margin_flatten_time = None
                                    lma(s.mc.get_cash_coverage(),s.cfg["RISK_LIMITS"]["cash_coverage_warn"])
                                else:
                                    s._first_margin_flatten_time = None
                                    if s.mrc.halt_new_entries:
                                        s.mrc.halt_new_entries=False
                                        li("RiskController","_","RESUME","new entries enabled")
                            t_=aio.create_task(ES._run_safe(_update_margin)); t_.add_done_callback(_handle_task_result)
                active_exit_syms={o.symbol for o in s.osm.get_open_orders()if o.is_exit}
                if time.monotonic() - getattr(s, "_last_sl_check", 0) > 1.0:
                    s._last_sl_check = time.monotonic()
                    s._exiting_syms = s._exiting_syms.intersection({f"{p.get('strategy_id','')}|{p.get('symbol','')}" for p in s.pt.get_positions()})
                    strat_legs=defaultdict(list)
                    for p in s.pt.get_positions():strat_legs[p.get("strategy_id","")].append(p)
                    _mod_cfg_map={"IC":"MODULE_1","CS":"MODULE_2","CL":"MODULE_3","C4":"MODULE_4","TH":"MODULE_5"}
                    for sid,legs in strat_legs.items():
                        prefix = ""
                        for k in _mod_cfg_map:
                            if sid.startswith(k):
                                prefix = k
                                break
                        if not prefix: continue
                        leg_syms={p.get("symbol")for p in legs}
                        if any(o.is_exit and o.symbol in leg_syms for o in s.osm.get_open_orders()):continue
                        if any(f"{sid}|{sym}" in s._exiting_syms for sym in leg_syms):continue
                        total_credit=0.0;total_pnl=0.0;valid=True;ix=""
                        for p in legs:
                            sym=p.get("symbol","");side=p.get("side",SD.BUY);qty=p.get("qty",0);px=p.get("avg_price",0)
                            if not ix:ix=next((idx for idx in s.cfg["INDICES"]if sym.startswith(idx)),"")
                            cur_px=s._ll.get(sym,0)
                            if cur_px<=0 and ba.get(sym):cur_px=ba[sym]["bid"]if side==SD.BUY else ba[sym]["ask"]
                            if cur_px<=0 and ba.get(sym):cur_px=ba[sym].get("ltp",0)
                            if cur_px<=0:
                                if sym.endswith("CE") or sym.endswith("PE"):
                                    strike = _parse_strike_from_symbol(sym)
                                    idx_val = s._ll.get(ix, 0)
                                    if strike and strike > 0 and idx_val > 0:
                                        is_call = sym.endswith("CE")
                                        intrinsic = max(0.0, idx_val - strike) if is_call else max(0.0, strike - idx_val)
                                        last_known = s._ll.get(sym, 0.0)
                                        if last_known <= 0:
                                            last_known = px
                                        cur_px = last_known if last_known > 0 else max(0.05, intrinsic)
                                    else:
                                        cur_px = px
                                else:
                                    cur_px = px
                            if px<=0 or qty<=0:valid=False;break
                            leg_pnl=(px-cur_px)*qty if side==SD.SELL else(cur_px-px)*qty
                            if side==SD.SELL:total_credit+=px*qty
                            else:total_credit-=px*qty
                            total_pnl+=leg_pnl
                        _mcfg=s.cfg.get(_mod_cfg_map.get(prefix,"MODULE_1"),{})
                        _mom_dir=None
                        if prefix in ("CS","C4") and ix in mom_tracker:
                            _cd=mom_tracker[ix].direction()
                            if _cd:
                                _is_call=any(p.get("symbol","").endswith("CE") for p in legs)
                                _mom_dir=("bearish" if _is_call else "bullish",_cd)
                        triggered,reason=TradingEngine._eval_exit(legs,total_pnl,total_credit,valid,_mcfg,datetime.now(IST).date(),_mom_dir)

                        if triggered:
                            if "stop_loss" in reason:
                                if not hasattr(s, "_invalidated"): s._invalidated = {}
                                s._invalidated[prefix] = time.time() + 3600
                            exit_legs = []
                            for p in legs:
                                sym=p.get("symbol","");qty=p.get("qty",0);side=p.get("side",SD.BUY)
                                if qty<=0:continue
                                s._exiting_syms.add(f"{sid}|{sym}")
                                _px=s._ll.get(sym, 0)
                                _otype=OT.LIMIT if _px > 0 else OT.MARKET
                                exit_legs.append({"symbol":sym,"side":SD.SELL if side==SD.BUY else SD.BUY,"qty":qty,"price":_px,"otype":_otype,"lot":get_lot(s.cfg, next((idx for idx in s.cfg["INDICES"]if sym.startswith(idx)),sym)),"product":p.get("product",PR.NRML)})
                            if exit_legs:
                                async def _do_exit(_es=ES, _sig=SS(strategy_id=sid,module=0,underlying=ix,legs=exit_legs,opportunity_score=100,capital_required=0), _inst=s.osm.next_instance("EXIT"), _syms=[l["symbol"] for l in exit_legs]):
                                    try: await _es.execute_signal(_sig, _inst, is_exit=True)
                                    finally: 
                                        for sym in _syms: s._exiting_syms.discard(f"{sid}|{sym}")
                                t_=aio.create_task(_do_exit()); t_.add_done_callback(_handle_task_result)
                            lw(sid,legs[0].get("symbol",""),"EXIT",reason)
                s._ltw=getattr(s,"_ltw",0)
                ns=s.ptv._now_sec()
                if time.monotonic()-s._ltw>=30:
                    s._ltw=time.monotonic()
                    for p in s.pt.get_positions():
                        sid=p.get("strategy_id","")
                        sym=p.get("symbol","")
                        p_prefix = ""
                        for k in _mod_cfg_map:
                            if sid.startswith(k):
                                p_prefix = k
                                break
                        if p_prefix in ("IC","CS","CL","C4","TH"):continue
                        if getattr(s,"_twap_exiting",{}).get(sym):continue
                        if any(o.is_exit and o.symbol==sym for o in s.osm.get_open_orders()):continue
                        prod=p.get("product",PR.NRML)
                        start_sec=min(s.twap._nl, s.twap._nh) if prod==PR.NRML else min(s.twap._ml, s.twap._mh)
                        end_sec  =max(s.twap._nl, s.twap._nh) if prod==PR.NRML else max(s.twap._ml, s.twap._mh)
                        if ns<start_sec or ns>=end_sec: continue
                        if not hasattr(s,"_twap_exiting"):s._twap_exiting={}
                        s._twap_exiting[sym]=True
                        esig=SS(strategy_id=p.get("strategy_id",""),module=0,underlying="",
                            legs=[{"symbol":sym,"side":SD.SELL if p["side"]==SD.BUY else SD.BUY,"qty":p["qty"],"price":0,"otype":OT.MARKET,"lot":get_lot(s.cfg, next((idx for idx in s.cfg["INDICES"]if sym.startswith(idx)),sym)),"product":p.get("product",PR.NRML)}],
                            opportunity_score=100,capital_required=0)
                        inst=s.osm.next_instance("EXIT")
                        async def _tw(e_sig=esig, i_inst=inst, e_sym=sym, s_tw=s._twap_exiting):
                            try:await ES._run_safe(ES.execute_twap_exit,e_sig,i_inst,s.twap)
                            finally:s_tw.pop(e_sym,None)
                        t_=aio.create_task(_tw()); t_.add_done_callback(_handle_task_result)
                need_syms=list(dict.fromkeys(s for s in [*{o.symbol for o in s.osm.get_open_orders() if o.broker_id},*[p.get("symbol","") for p in s.pt.get_positions()]] if s))
                for i in range(0,len(need_syms),50):
                    batch=need_syms[i:i+50]
                    if batch and s.rl.consume("livedata"):
                        try:
                            new_ll=await aio.to_thread(s.ada.get_ltp,batch)
                            for sym,px in new_ll.items():
                                if px>0:s._ll[sym]=px
                        except Exception:pass
                for o in s.osm.get_open_orders():
                    if o.state!=OS.OPEN or o.broker_id=="":continue
                    if o.ref_id in s._chasing_ref_ids: continue
                    if s.mrc.otr_should_market(o.mod_count):
                        if s.rl.consume("orders"):
                            s._chasing_ref_ids.add(o.ref_id)
                            async def _chase(_o=o):
                                try:
                                    try:await aio.to_thread(s.ada.cancel_order,_o.broker_id)
                                    except Exception:pass
                                    broker_cancel_confirmed = False
                                    for _poll in range(10):
                                        try:
                                            ol = await aio.to_thread(s.ada.get_order_list, SG.FNO)
                                            broker_orders = ol.get("order_list", []) if isinstance(ol, dict) else []
                                            bo = next((x for x in broker_orders if (x.get("order_id") or x.get("orderId")) == _o.broker_id), None)
                                            if not bo:
                                                broker_cancel_confirmed = True
                                                break
                                            bstatus = (bo.get("order_status") or bo.get("status") or "").upper()
                                            if bstatus in ("CANCELLED", "REJECTED"):
                                                broker_cancel_confirmed = True
                                                s.osm.transition(_o.ref_id, OS.CANCELLED)
                                                break
                                            elif bstatus in ("FILLED", "EXECUTED"):
                                                s.osm.transition(_o.ref_id, OS.FILLED)
                                                fq = int(bo.get("filled_qty") or bo.get("filledQty") or _o.qty)
                                                fp = float(bo.get("average_price") or bo.get("averagePrice") or _o.price)
                                                if fq > _o.filled_qty and fp > 0:
                                                    _fe = s.osm.on_fill(_o.ref_id, fq - _o.filled_qty, fp)
                                                    if _fe is not None:
                                                        is_hedge = _leg_is_long_hedge(_o.strategy_id, _o.side, _o.is_exit)
                                                        _fill_sid = resolve_exit_sid(s.pt, _o.symbol, getattr(_o, 'expiry', '') or "", _o.side, _o.strategy_id) if _o.is_exit else _o.strategy_id
                                                        s.pt.add(_o.symbol, fq - _o.filled_qty, fp, _o.side, _fill_sid, is_hedge, expiry=getattr(_o, 'expiry', '') or "", product=getattr(_o, 'product', PR.NRML))
                                                return  # Abort chase, order is already filled
                                        except Exception:
                                            pass
                                        await aio.sleep(0.1)

                                    if not broker_cancel_confirmed:
                                        le("CHASE", _o.symbol, "CANCEL_UNCONFIRMED", f"Broker did not confirm cancel for {_o.broker_id}, aborting chase-to-market")
                                        return
                                    try:
                                        qty_rem = max(1,_o.qty-_o.filled_qty)
                                        rid=f"OT{int(time.time()//10)}{int(time.monotonic()*1e6)%10000:04d}"
                                        s.osm.create(rid,_o.symbol,"NSE",SG.FNO,qty_rem,0,_o.side,OT.MARKET,_o.strategy_id,is_exit=getattr(_o, "is_exit", False),product=getattr(_o, "product", PR.NRML))
                                        if _o.side == SD.BUY and getattr(_o, "price", 0) > 0 and getattr(s, "mc", None): s.mc.track_expected_debit(rid, qty_rem * _o.price)
                                        await aio.to_thread(s.ada.place_order,_o.symbol,qty_rem,0,_o.side,OT.MARKET,rid,product=getattr(_o, "product", PR.NRML))
                                    except Exception:pass
                                finally:
                                    s._chasing_ref_ids.discard(_o.ref_id)
                            t_=aio.create_task(ES._run_safe(_chase)); t_.add_done_callback(_handle_task_result)
                    else:
                        now_mono=time.monotonic();last_chase=getattr(o,"_last_chase_ts",0)
                        if now_mono-last_chase<3:continue
                        ltp = 0
                        if s.rl.consume("livedata"):
                            try:
                                ltp_dict = await aio.to_thread(s.ada.get_ltp, [o.symbol])
                                ltp = ltp_dict.get(o.symbol, 0)
                            except Exception:
                                pass
                        if ltp <= 0:
                            ltp = s._ll.get(o.symbol, 0)
                        if ltp <= 0: continue
                        chase_target = s.mrc.otr_chase_price(ltp, o.side, o.mod_count)
                        anchor = o.chase_anchor if o.chase_anchor > 0 else o.price
                        if anchor <= 0: continue
                        max_allowed_slip = min(anchor * s.cfg["OTR_PARAMS"]["chase_band_pct"], s.cfg["OTR_PARAMS"]["chase_band_abs"])
                        if anchor < s.cfg["OTR_PARAMS"]["low_premium_threshold"]:
                            max_allowed_slip = min(max_allowed_slip, s.cfg["OTR_PARAMS"]["low_premium_cap"])
                        
                        if o.side == SD.BUY:
                            np = min(chase_target, round(anchor + max_allowed_slip, 2))
                            np = max(np, o.price)
                        else:
                            np = max(chase_target, round(anchor - max_allowed_slip, 2))
                            np = min(np, o.price)
                        rem_qty=o.qty-o.filled_qty
                        if rem_qty <= 0: continue
                        if np!=o.price and s.rl.consume("orders"):
                            try:
                                ctx={"quantity":rem_qty,"price":np}
                                if o.otype==OT.SL: ctx["trigger_price"]=np
                                resp = await aio.to_thread(s.ada.modify_order,o.broker_id,ctx,o.seg,o.otype)
                                if isinstance(resp, dict) and resp.get("status") == "OPEN":
                                    s.osm.transition(o.ref_id,OS.PENDING_MODIFY)
                                    o.mod_count+=1;o.price=np;o._last_chase_ts=now_mono
                                else:
                                    le("CHASE",o.symbol,"MODIFY_REJECT",f"resp={resp}")
                            except Exception:pass
                s._csi=getattr(s,"_csi",0)
                if time.monotonic()-s._csi>=30 and not s.mrc.is_trading_halted():
                  s._csi=time.monotonic();await s._psx(s._live_idx,"CI")
                s._last_cal_roll=getattr(s,"_last_cal_roll",0)
                if time.monotonic()-s._last_cal_roll>=30 and not s.mrc.is_trading_halted():
                  s._last_cal_roll=time.monotonic()
                  for o in list(s.osm.get_open_orders()):
                      if o.strategy_id == "CL" and o.is_exit and o.otype == OT.LIMIT:
                          if time.monotonic() - getattr(o, "created_at", 0) >= 900:
                              lw("CALENDAR", o.symbol, "ESCAPE_HATCH", f"Limit order {o.broker_id} unfilled after 15m, falling back to market")
                              try:
                                  if o.broker_id:
                                      await aio.to_thread(s.ada.cancel_order, o.broker_id)
                              except Exception: pass
                              s.osm.transition(o.ref_id, OS.CANCELLED)
                              rem_qty = o.qty - o.filled_qty
                              if rem_qty > 0:
                                  m_rid = f"M{int(time.time())}{random.randint(100,999)}"
                                  prod = getattr(o, "product", PR.NRML)
                                  m_o = s.osm.create(m_rid, o.symbol, "NSE", SG.FNO, rem_qty, 0, o.side, OT.MARKET, "CL", is_exit=True, product=prod)
                                  s.osm.transition(m_rid, OS.PENDING_NEW)
                                  try:
                                      resp = await aio.to_thread(s.ada.place_order, o.symbol, rem_qty, 0, o.side, OT.MARKET, m_rid, product=prod)
                                      if isinstance(resp, dict) and resp.get("order_id"):
                                          s.osm.transition(m_rid, OS.OPEN, resp.get("order_id"))
                                      else:
                                          s.osm.transition(m_rid, OS.REJECTED)
                                  except Exception as ex:
                                      s.osm.transition(m_rid, OS.REJECTED)
                                      le("CALENDAR", o.symbol, "CRM_FAIL", str(ex)[:40])
                  for p in s.pt.get_positions("CL"):
                    sym=p.get("symbol","");qty=p.get("qty",0)
                    leg_exp=p.get("expiry","")
                    if not leg_exp:
                        continue
                    if TradingEngine._calendar_roll_due(leg_exp, datetime.now(IST)):
                      idn = next((ix for ix in sorted(s.cfg.get("INDICES", {}), key=len, reverse=True) if sym.startswith(ix)), "NIFTY")
                      cal_positions=[pp for pp in s.pt.get_positions("CL") if pp.get("symbol","").startswith(idn)]
                      cal_syms={pp.get("symbol","") for pp in cal_positions}
                      if any(o.is_exit and o.symbol in cal_syms for o in s.osm.get_open_orders()): continue
                      for pp,cside in TradingEngine._calendar_roll_legs(cal_positions, leg_exp):
                        psym=pp.get("symbol","");pqty=pp.get("qty",0)
                        rid=f"F{int(time.time())}{random.randint(100,999)}"
                        prod = getattr(pp, "product", PR.NRML) if isinstance(pp, dict) else PR.NRML
                        
                        chase_px = pp.get("last_price") or pp.get("avg_price", 0)
                        try:
                            q = await aio.to_thread(s.ada.get_quote, "NSE", SG.FNO.name, psym)
                            if q and q.ltp > 0:
                                ref_px = q.bid if cside == SD.SELL else q.ask
                                if ref_px <= 0: ref_px = q.ltp
                                chase_px = ref_px - 0.10 if cside == SD.SELL else ref_px + 0.10
                        except Exception:
                            pass
                        if chase_px <= 0:
                            chase_px = pp.get("avg_price", 0.05)
                        chase_px = max(0.05, round(round(chase_px / 0.05) * 0.05, 2))
                        
                        o_entry = s.osm.create(rid,psym,"NSE",SG.FNO,pqty,chase_px,cside,OT.LIMIT,"CL",is_exit=True, product=prod)
                        s.osm.transition(rid, OS.PENDING_NEW)
                        try:
                            resp = await aio.to_thread(s.ada.place_order,psym,pqty,chase_px,cside,OT.LIMIT,rid,product=prod)
                            if isinstance(resp, dict) and resp.get("order_id"): s.osm.transition(rid, OS.OPEN, resp.get("order_id"))
                        except Exception as e: le("CALENDAR",psym,"CRX_FAIL",str(e)[:40])
                      le("CALENDAR",sym,"CRX","exiting calendar spread near leg")
                s._lst=getattr(s,"_lst",0)
                if s.ptv.is_stt_check_due() and not s.mrc.is_trading_halted() and time.monotonic()-s._lst>=30:
                  s._lst=time.monotonic();await s._psx(s._live_idx,"ST",True)
                s._last_corp_check=getattr(s,"_last_corp_check",0)
                if time.monotonic()-s._last_corp_check>=60 and s.rl.consume("livedata"):
                    s._last_corp_check=time.monotonic()
                    for pos in s.pt.get_positions():
                        if not s.rl.consume("livedata"):continue
                        q=await aio.to_thread(s.ada.get_quote,"NSE","FNO",pos["symbol"])
                        if q and q.ltp==0 and q.bid==0 and q.ask==0:le("RiskController",pos["symbol"],"SUSPEND","suspended?")
                s._last_pf_check=getattr(s,"_last_pf_check",0)
                if time.monotonic()-s._last_pf_check>=30 and not s.mrc.is_trading_halted():
                    s._last_pf_check=time.monotonic();pfs=set(o.strategy_id for o in s.osm.get_open_orders()if o.state==OS.PARTIAL_FILL)
                    if not hasattr(s,"_pf_handled"):s._pf_handled=set()
                    s._pf_handled.intersection_update(pfs)
                    for sid in pfs:
                        if sid in s._pf_handled:continue
                        if any(s.osm.timeout_expired(o.ref_id,is_after_1500=datetime.now().hour>=15)for o in s.osm.get_open_orders(sid)):
                            s._pf_handled.add(sid);es=ES;t_=aio.create_task(es._run_safe(es.handle_partial_fill,sid,s.osm,s.pt,s.twap)); t_.add_done_callback(_handle_task_result)

                    # Capital Allocator Leak Self-Healing:
                    # Release capital for any strategy that has no positions and no open orders
                    with s.ca._lk:
                        allocated_sids = list(s.ca._al.keys())
                    for sid in allocated_sids:
                        if sid in ("EOD", "EXIT"): continue
                        _pos_list = s.pt.get_positions(sid)
                        has_pos = any(p.get("qty", 0) > 0 for p in _pos_list)
                        has_orders = any(
                            o.strategy_id == sid and o.state in (OS.OPEN, OS.PENDING_NEW, OS.PARTIAL_FILL)
                            for o in s.osm.get_open_orders()
                        )
                        if not has_pos and not has_orders:
                            s.ca.release(sid)
                            li(sid, "_", "RELEASE_LEAK", "Released leaked capital (no positions, no open orders)")
            except Exception as e:
                le("MAIN","_","LOOP_ERROR",str(e))
                if isinstance(e,(MemoryError,RecursionError,SystemError)):
                    s._shutdown=True;break
                # Re-queue failed events so fills are not lost
                if event and isinstance(event, dict) and event.get("type") in ("order_update", "position_update"):
                    rc = event.get("retry_count", 0)
                    if rc < 50:  # Max retries for critical events
                        event["retry_count"] = rc + 1
                        s._queue.put_nowait(event)
                        lw("MAIN", "_", "EVENT_RETRY", f"Re-queued {event.get('type')} retry={rc+1}")
        await s._shutdown_flush();s._shutdown=True;le("MAIN","_","SHUTDOWN","stop")
    async def _shutdown_flush(s):
        n_pos=len(s.pt.get_positions());eq=s.mrc.current_equity;peak=s.mrc.peak_equity;cash=s.mc._mg.clear_cash
        print(f"{_t()}|INFO|EOD|positions={n_pos}|equity={eq:.0f}|peak={peak:.0f}|cash={cash:.0f}",flush=True)
        if getattr(s.ada, '__class__', None) and s.ada.__class__.__name__ == "DryRunAdapter":
            trades=[{"symbol":p.get("symbol",""),"qty":p.get("qty",0),"avg_price":p.get("avg_price",0),"side":p.get("side","BUY"),"strategy_id":p.get("strategy_id",""),"realized_pnl":p.get("realized_pnl",0)}for p in s.pt.get_positions(include_closed=True)]
            s.ada._dr_log({"event":"SHUTDOWN","positions":n_pos,"equity":round(eq,2),"peak":round(peak,2),"cash":round(cash,2),"trades":trades})
    def stop(s):
        s._shutdown=True
        if hasattr(s, "feed_health"):
            s.feed_health._shutdown.set()
        if hasattr(s, "ada") and hasattr(s.ada, "close"):
            try: s.ada.close()
            except Exception: pass
    def stop(s):
        s._shutdown=True
        if hasattr(s, "feed_health"):
            s.feed_health._shutdown.set()
        if hasattr(s, "ada") and hasattr(s.ada, "close"):
            try: s.ada.close()
            except Exception: pass
    async def _exit_strategy(s, strategy_id):
        async with s._exit_locks[strategy_id]:
            open_orders = s.osm.get_open_orders(strategy_id)
            for o in open_orders:
                while not s.rl.consume("orders"): await aio.sleep(0.12)
                try:
                    if o.broker_id: await aio.to_thread(s.ada.cancel_order, o.broker_id)
                except (ConnectionError, TimeoutError) as ex:
                    lw("OSM", o.symbol if o else "unknown", "EXIT_CANCEL_CONN", str(ex)[:40])
                except Exception as ex:
                    le("OSM", o.symbol if o else "unknown", "EXIT_CANCEL_FAIL", str(ex)[:40])
            
            # Wait up to 5s for order cancellation confirmation
            for _ in range(50):
                still_open = False
                open_orders = s.osm.get_open_orders(strategy_id)
                broker_orders = []
                if any(o.broker_id for o in open_orders):
                    try:
                        ol = await aio.to_thread(s.ada.get_order_list, SG.FNO)
                        broker_orders = ol.get("order_list", []) if isinstance(ol, dict) else []
                    except Exception:
                        pass
                
                for o in open_orders:
                    if o.broker_id and o.state in (OS.PENDING_NEW, OS.OPEN, OS.PARTIAL_FILL):
                        if o.state != OS.PENDING_CANCEL:
                            s.osm.transition(o.ref_id, OS.PENDING_CANCEL)
                            try:
                                await aio.to_thread(s.ada.cancel_order, o.broker_id)
                            except (ConnectionError, TimeoutError) as ex:
                                lw("OSM", o.symbol if o else "unknown", "EXIT_CANCEL_PENDING_CONN", str(ex)[:40])
                            except Exception as ex:
                                le("OSM", o.symbol if o else "unknown", "EXIT_CANCEL_PENDING_FAIL", str(ex)[:40])
                    if o.broker_id and broker_orders:
                        bo_status = next((x.get("order_status","").upper() for x in broker_orders if (x.get("order_id") or x.get("orderId")) == o.broker_id), "")
                        if bo_status in ("CANCELLED", "REJECTED", "FILLED", "EXECUTED"):
                            target_state = OS.FILLED if bo_status in ("FILLED", "EXECUTED") else (OS.CANCELLED if bo_status == "CANCELLED" else OS.REJECTED)
                            s.osm.transition(o.ref_id, target_state)
                    state = s.osm.get(o.ref_id).state if s.osm.get(o.ref_id) else OS.CANCELLED
                    if state not in (OS.CANCELLED, OS.FILLED, OS.REJECTED):
                        still_open = True
                if not still_open:
                    break
                await aio.sleep(0.1)
                
            open_orders = s.osm.get_open_orders(strategy_id)
            for p in s.pt.get_positions(strategy_id):
                sym = p.get("symbol", "")
                qty = p.get("qty", 0)
                side = p.get("side", SD.BUY)
                if qty <= 0: continue
                
                symbol_orders = [o for o in open_orders if o.symbol == sym]
                still_open_at_broker = False
                for o in symbol_orders:
                    state = s.osm.get(o.ref_id).state if s.osm.get(o.ref_id) else OS.CANCELLED
                    if state not in (OS.CANCELLED, OS.FILLED, OS.REJECTED):
                        still_open_at_broker = True
                        break
                if still_open_at_broker:
                    le(strategy_id, sym, "CANCEL_FAILED", "Order still open at broker, skipping market exit")
                    continue
                    
                if any(o.is_exit and o.symbol == sym for o in s.osm.get_open_orders(strategy_id)): continue
                if f"{strategy_id}|{sym}" in s._exiting_syms: continue
                
                xside = SD.SELL if side == SD.BUY else SD.BUY
                prod = p.get("product", PR.NRML)
                
                underlying = "NIFTY"
                for idx in s.cfg.get("INDICES", {}):
                    if sym.startswith(idx):
                        underlying = idx
                        break
                freeze = s.cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
                lot = s.cfg.get("INDICES", {}).get(underlying, {}).get("lot", 50)
                try: freeze = int(freeze)
                except Exception: freeze = 1800
                try: lot = int(lot)
                except Exception: lot = 50

                slices = []
                rem = qty
                while rem > 0:
                    chunk = min(rem, freeze)
                    if chunk > lot:
                        chunk = (chunk // lot) * lot
                    if chunk <= 0:
                        chunk = rem
                    slices.append(chunk)
                    rem -= chunk

                ltp = s._ll.get(sym, 0)
                if ltp <= 0:
                    ltp = p.get("avg_price", 0)
                
                otype = OT.MARKET
                price = 0.0

                success_all = True
                for idx, slice_qty in enumerate(slices):
                    rid = f"EXT{int(time.time()//10)}{sym[:7]}{idx}"
                    s.osm.create(rid, sym, "NSE", SG.FNO, slice_qty, price, xside, otype, strategy_id, is_exit=True, product=prod)
                    s._exiting_syms.add(f"{strategy_id}|{sym}")
                    s.osm.transition(rid, OS.PENDING_NEW)
                    try:
                        resp = await aio.to_thread(s.ada.place_order, sym, slice_qty, price, xside, otype, rid, product=prod)
                        if isinstance(resp, dict) and resp.get("order_id"):
                            s.osm.transition(rid, OS.OPEN, resp.get("order_id"))
                        else:
                            s.osm.transition(rid, OS.REJECTED)
                            success_all = False
                    except Exception as e:
                        s.osm.transition(rid, OS.REJECTED)
                        success_all = False
                        le("ALERT_EXIT", sym, "FAIL", str(e)[:40])
                
                if not success_all:
                    s._exiting_syms.discard(f"{strategy_id}|{sym}")
            
            # Wait up to 5s for exit fills to resolve
            for _ in range(50):
                if not s.pt.has_positions(strategy_id):
                    break
                await aio.sleep(0.1)
                
            has_pos = s.pt.has_positions(strategy_id)
            if not has_pos:
                s.ca.release(strategy_id)
            return not has_pos
async def main(dry_run=False,log_path="dry_run.log",broker="groww"):
    global _engine_ref
    if broker.lower() == "upstox":
        DryRunAdapter.__bases__ = (UpstoxAdapter,)
        LiveBase = UpstoxAdapter
    elif broker.lower() == "dhan":
        DryRunAdapter.__bases__ = (DhanAdapter,)
        LiveBase = DhanAdapter
    else:
        DryRunAdapter.__bases__ = (GrowwAdapter,)
        LiveBase = GrowwAdapter
    if dry_run:
        ada=DryRunAdapter(CFG,log_path=log_path);le("MAIN","_","DRY_RUN","using DryRunAdapter")
    else:
        ada=LiveBase(CFG)
        CFG["BYPASS_SETTLING_WINDOW"] = False
    _engine_ref=engine=TradingEngine(CFG,ada);await engine.boot()
_engine_ref=None
def _handle_sigterm(signum,frame):
    if _engine_ref:_engine_ref._shutdown=True;le("MAIN","_","SIGTERM","shutdown")

from broker_adapters import BrokerAdapter, UpstoxAdapter, GrowwAdapter, DryRunAdapter, DryRunLiveAdapter, DhanAdapter
GL=GrowwAdapter;GrowwLiveAdapter=GrowwAdapter;RV=RealizedVol;IV=IVPercentile;MT=MomentumTracker;OM=OSM;PO=PositionTracker;MR=MarginCache;CP=CapitalAllocator;RK=RiskController;PV=PreTradeValidator;EX=ExecutionSequencer;EG=TradingEngine;FH=FeedHealth;RTL=RateLimiter;TW=TWAPController;DryRunAdapter=DryRunAdapter;DryRunLiveAdapter=DryRunLiveAdapter;Side=SD;OType=OT;OState=OS;Segment=SG;Product=PR;Validity=VL;Quote=QT;MarginSnap=MS;OSMEntry=OE;StrategySignal=SS;RVCalculator_=RealizedVol;IVPercentile_=IVPercentile;MomentumTracker_=MomentumTracker;MRC=RiskController;TWAP=TWAPController;M1=Module1IronCondor;M2=Module2CreditSpreads;M3=Module3CalendarSpreads;M4=Module4BullPutSpread;M5=Module5TailHedge;Module4CSP=Module4BullPutSpread;log_error=le;log_info=li;log_warn=lw;log_kill_switch=lks;log_margin_alert=lma;log_exit=lx;log_entry=lambda*a:None;is_holiday_today=_ht;is_market_open=_im;cold_boot_sync=_cb

if __name__=="__main__":
    parser=argparse.ArgumentParser(description="AlgoTrading Strategy Runner")
    parser.add_argument("--dry-run",action="store_true",help="Run in dry-run/simulation mode — no real orders placed, fills simulated against real quotes, logged to dry_run.log")
    parser.add_argument("--log-path",default="dry_run.log",help="Path for dry-run JSON-lines log (default: dry_run.log)")
    parser.add_argument("--broker",default="dhan",choices=["groww","upstox","dhan"],help="Broker adapter to use (groww, upstox, or dhan)")
    args=parser.parse_args()
    signal.signal(signal.SIGTERM,_handle_sigterm);signal.signal(signal.SIGINT,_handle_sigterm)
    
    try:aio.run(main(dry_run=args.dry_run,log_path=args.log_path,broker=args.broker))
    except Exception as e:le("MAIN","_","FATAL",str(e))


__all__ = [n for n in dir() if not n.startswith('__')]
