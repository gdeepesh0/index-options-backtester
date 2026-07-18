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

class RealizedVol:
    def __init__(s):s._rt=[];s._maxlen=CFG.get("RV_MAXLEN",7500)
    def add_bar(s,close,prev_close):
        if prev_close>0:
            s._rt.append(_m.log(close/prev_close))
            if len(s._rt)>s._maxlen:s._rt.pop(0)
    def compute(s):
        if len(s._rt)<2:return 0.0
        n=len(s._rt);mean=sum(s._rt)/n;vs=sum((x-mean)**2 for x in s._rt)/(n-1)
        return _m.sqrt(vs)*_m.sqrt((CFG.get("RV_SESSION_MINUTES",375)/CFG.get("RV_BAR_MINUTES",5))*CFG.get("RV_TRADING_DAYS",252))if vs>0 else 0.0
class IVPercentile:
    def __init__(s,maxlen=None):s._ht=[];s._mx=maxlen if maxlen is not None else CFG.get("IV_HISTORY_MAXLEN",7500)
    def seed(s,iv):
        s._ht.append(iv)
        if len(s._ht)>s._mx:s._ht.pop(0)
    def to_list(s):return list(s._ht)
    def compute(s,current_iv):
        if len(s._ht)<2:return CFG.get("IV_PCT_DEFAULT",50.0)
        below=sum(1 for x in s._ht if x<current_iv);equal=sum(1 for x in s._ht if x==current_iv)
        return(below+equal*0.5)/len(s._ht)*100.0
class MomentumTracker:
    def __init__(s,period=20,slope_min=0.001,candles_min=3):
        s._k=2.0/(period+1);s._sm=slope_min;s._cm=candles_min;s._vs=[];s._pv=None;s._pr=period;s._dir=None
    def add_candle(s,close):
        s._vs.append(close)
        if s._pv is None:s._pv=close;s._dir=None;s._slope=0;return
        ema=close*s._k+s._pv*(1-s._k)
        if len(s._vs)<s._cm:s._pv=ema;s._dir=None;s._slope=0;return
        slope=(ema-s._pv)/s._pv if s._pv!=0 else 0
        s._slope=slope
        s._pv=ema
        s._dir="bearish"if slope<-s._sm else("bullish"if slope>s._sm else None)
    def direction(s):return s._dir
    def slope(s):return getattr(s, "_slope", 0)
class RateLimiter:
    def __init__(s,cfg):
        rl=cfg["RATE_LIMITS"];s.cfg=cfg;s._b={"orders":{"sec":rl["orders_per_sec"],"min":rl["orders_per_min"],"st":rl["orders_per_sec"],"mt":rl["orders_per_min"]},
              "livedata":{"sec":10,"min":300,"st":10,"mt":300},
              "nontrade":{"sec":rl["nontrade_per_sec"],"min":rl["nontrade_per_min"],"st":rl["nontrade_per_sec"],"mt":rl["nontrade_per_min"]}}
        s._ls=s._lm=time.monotonic();s._th=False;s._tu=0;s._lk=threading.RLock()
    def _refill(s):
        now=time.monotonic()
        ds=max(0,now-s._ls)
        if ds>0:
            for bk in ("orders","nontrade","livedata"):
                s._b[bk]["st"]=min(2.0 * float(s._b[bk]["sec"]),s._b[bk]["st"]+ds * s._b[bk]["sec"])
            s._ls=now
        dm=max(0,now-s._lm)
        if dm>0:
            for bk in ("orders","nontrade","livedata"):
                s._b[bk]["mt"]=min(float(s._b[bk]["min"]),s._b[bk]["mt"]+(dm/60.0) * s._b[bk]["min"])
            s._lm=now
    def consume(s,bucket):
        if s.cfg.get("MODE") == "BACKTEST" and not s.cfg.get("SIMULATE_RATE_LIMITS", False):
            return True
        with s._lk:
            if s._th and time.monotonic()<s._tu:return False
            if s._th and time.monotonic()>=s._tu:s._th=False
            s._refill();b=s._b[bucket]
            if b["st"]<1.0 or b["mt"]<1.0:le("RTL2","_","RTL2","rate_limit_exceeded");return False
            b["st"]-=1.0;b["mt"]-=1.0;return True
    def throttle(s):
        with s._lk:s._th=True;s._tu=time.monotonic()+s.cfg["RATE_LIMITS"]["throttle_duration_sec"]
    def available(s,bucket):
        with s._lk:s._refill();b=s._b[bucket];return int(min(b["st"],b["mt"]))
class TWAPController:
    def __init__(s,cfg):
        tp=cfg["TWAP_PARAMS"];s.slices,s.interval,s._cp=tp["slices"],tp["interval_sec"],tp["entry_cancel_move_pct"]
        s._nl,s._ml,s._nh,s._mh=[((lambda t:int(t[0])*3600+int(t[1])*60)(tp[k].split(":")))for k in["nrml_latest_start","mis_latest_start","nrml_escape_hatch","mis_escape_hatch"]]
    def slice_qty(s,total_qty,lot_size=1,freeze_limit=None):
        q=total_qty
        if q<=0: return [0]*s.slices
        if lot_size<=0: lot_size=1
        lots=q//lot_size
        if lots==0:
            res=[0]*s.slices
            res[0]=q
            if freeze_limit is not None and res[0] > freeze_limit:
                res[0] = (freeze_limit // lot_size) * lot_size
                if res[0] <= 0: res[0] = freeze_limit
            return res
        max_lots_per_slice = lots
        if freeze_limit is not None and freeze_limit > 0:
            max_lots_per_slice = freeze_limit // lot_size
            if max_lots_per_slice <= 0:
                max_lots_per_slice = 1
        res_lots = [0] * s.slices
        remaining_lots = lots
        base = min(max_lots_per_slice, remaining_lots // s.slices)
        for i in range(s.slices):
            res_lots[i] = base
        remaining_lots -= base * s.slices
        for i in range(s.slices):
            if remaining_lots <= 0:
                break
            if res_lots[i] < max_lots_per_slice:
                res_lots[i] += 1
                remaining_lots -= 1
        res = [r * lot_size for r in res_lots]
        leftover = q - sum(res)
        leftover_lots = leftover // lot_size
        if leftover_lots > 0:
            for i in range(s.slices - 1, -1, -1):
                if freeze_limit is not None:
                    capacity_lots = (freeze_limit - res[i]) // lot_size
                    if capacity_lots > 0:
                        add_lots = min(leftover_lots, capacity_lots)
                        res[i] += add_lots * lot_size
                        leftover_lots -= add_lots
                else:
                    res[i] += leftover_lots * lot_size
                    leftover_lots = 0
                    break
        leftover = q - sum(res)
        if leftover > 0:
            for i in range(len(res)):
                if freeze_limit is None or res[i] + leftover <= freeze_limit:
                    res[i] += leftover
                    leftover = 0
                    break
                else:
                    if freeze_limit is not None:
                        capacity = freeze_limit - res[i]
                        if capacity > 0:
                            res[i] += capacity
                            leftover -= capacity
            if leftover > 0:
                res.append(leftover)
        return res
def _handle_task_result(t):
    try:
        t.result()
    except aio.CancelledError:
        lw("TASK_CANCEL", "_", "CANCELLED", "Task cancelled in background")
    except (TimeoutError, ConnectionError) as e:
        lw("TASK_EXCEPTION", "_", "TIMEOUT_OR_CONN", str(e)[:120])
    except Exception as e:
        le("TASK_EXCEPTION", "_", "CRASH", str(e)[:120])
def _t():return datetime.now().strftime("%H:%M:%S.%f")[:-3]
def _lg(lv,sid,sym,evt,det="",force=False):
    if not CFG.get("SILENT_MODE") and (force or CFG["LOGGING"]):print(f"{_t()}|{lv}|{sid}|{sym}|{evt}"+(f"|{det}" if det else ""),flush=True)
def li(sid,sym,evt,det=""):_lg("INFO",sid,sym,evt,det)
def lw(sid,sym,evt,det=""):_lg("WARN",sid,sym,evt,det)
def le(sid,sym,evt,det=""):_lg("ERROR",sid,sym,evt,det,force=True)
def lks(dd,peak,cur):le("RiskController","_","KILL",f"dd={dd:.1%}|peak={peak:.0f}|eq={cur:.0f}")
def lma(cc,th):lw("RiskController","_","MG",f"cov={cc:.2f}|limit={th}")
def lx(sid,sym,evt,det=""):_lg("EXIT",sid,sym,evt,det)


__all__ = [n for n in dir() if not n.startswith('__')]
