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

from .base import *
from .base import _BS
from ..config import *
from ..types import *
from ..models import *
from ..state import *
from ..risk import *
from ..execution import *

class Module5TailHedge(_BS):
    def __init__(s,cfg,ada,osm,pt,mc):_BS.__init__(s,cfg,ada,osm,pt,mc);s._lr=s._rt=None
    def evaluate(s,underlying,ip,oc,portfolio_vega,iv_atm,available_cash: float = 0):
        if any(o.strategy_id.startswith("TH") and o.state not in(OS.FILLED,OS.CANCELLED) for o in s.osm.get_open_orders()):s._rj("Module5TailHedge","pending_ord");return None
        if not oc.get("strikes", {}):s._rj("Module5TailHedge","no_strikes");return None
        m5=s.cfg["MODULE_5"];now=datetime.now(IST)
        rb_day=m5.get("rebalance_weekday", 1)
        if now.weekday()!=rb_day:s._rj("Module5TailHedge","wrong_day",wd=now.weekday(),need=rb_day);return None
        if s._rt and s._rt==now.strftime("%Y-%m-%d"):s._rj("Module5TailHedge","already_done");return None
        rb_time=m5.get("rebalance_time","09:20");rb_h,rb_m=map(int,rb_time.split(":"));now_hm=now.hour*60+now.minute
        if now_hm<rb_h*60+rb_m:s._rj("Module5TailHedge","before_rebal",now_hm=now_hm,target=rb_h*60+rb_m);return None
        if s._lr and(now-s._lr).days<m5.get("cooldown_days",7):s._rj("Module5TailHedge","cooldown");return None
        lot=s.cfg["INDICES"][underlying]["lot"];budget=(s.cfg["TOTAL_CAPITAL"]*m5["cost_cap_monthly"])/m5.get("budget_divisor",4.0)
        budget_half=budget/2.0
        strikes_put=sorted([float(k)for k in oc.get("strikes",{})if float(k)<ip])
        strikes_call=sorted([float(k)for k in oc.get("strikes",{})if float(k)>ip])
        if not strikes_put or not strikes_call:s._rj("Module5TailHedge","no_otm_strikes");return None
        target_d=m5["delta_target"];target_d_call=abs(target_d)
        
        def _find_best(strikes, otype, tgt_d):
            best_sk,best_px,best_delta,best_vega,best_opt=None,0,0,0,None
            for sk in strikes:
                sd=oc["strikes"].get(str(int(sk))if isinstance(sk,float)else sk,{});opt=sd.get(otype,{});mid=_gpm(oc["strikes"],sk,otype,SD.BUY)
                if mid<=0:continue
                exp_str=opt.get("expiry","");dte=30
                if exp_str:
                    try:ed=datetime.strptime(exp_str,"%Y-%m-%d").replace(tzinfo=IST);dte=(ed.date()-now.date()).days
                    except Exception:pass
                if dte<m5["dte_min"] or dte>m5["dte_max"]:continue
                gk=opt.get("greeks",{})
                if not gk:continue
                delta=gk.get("delta",0);vega=gk.get("vega",0)
                if abs(delta)<0.01 or vega<=0:continue
                if best_sk is None or abs(abs(delta)-tgt_d)<abs(abs(best_delta)-tgt_d): best_sk,best_px,best_delta,best_vega,best_opt=int(sk),mid,delta,vega,opt
            return best_sk,best_px,best_delta,best_vega,best_opt

        best_sk_p,best_px_p,best_delta_p,best_vega_p,best_pe=_find_best(strikes_put, "PE", abs(target_d))
        best_sk_c,best_px_c,best_delta_c,best_vega_c,best_ce=_find_best(strikes_call, "CE", target_d_call)
        if best_pe is None and best_ce is None:s._rj("Module5TailHedge","no_suitable_legs");return None
        # CONVEXITY CORE: a STANDING long STRANGLE (long OTM put + long OTM call), always-on, that PAYS
        # on the spikes/gaps the short-vol book loses on. The CALL leg covers the gap-UP case (the worst
        # baseline day was a +3.7% gap up). The legacy "vega_not_short" gate (only hedge while the book is
        # net short vega) is now OPT-IN via require_short_vega — the core must stay long convexity
        # regardless of book vega. Both legs ~delta_target on the ~20-35 DTE chain (low theta).
        if m5.get("require_short_vega", False) and portfolio_vega > -m5.get("vega_threshold", 5.0):
            s._rj("Module5TailHedge","vega_not_short",vega=f"{portfolio_vega:.4f}");return None
        # Roll existing TH legs. Compare on (symbol, expiry) tuples so a roll of one expiry's hedge does
        # not mask an unrolled hedge of the same trading_symbol on a different expiry.
        exiting_syms={(o.symbol, getattr(o, "expiry", "")) for o in s.osm.get_open_orders() if o.is_exit}
        if not hasattr(s,"_rolling"):s._rolling=set()
        s._rolling.clear()
        # Only LONG rows are rollable: a short/SELL row in pt (roll fill attributed to a
        # newer TH instance) is a close of an older long — selling it AGAIN would compound
        # into a real naked short at the broker.
        roll_legs=[{"symbol":hp["symbol"],"side":SD.SELL,"qty":hp["qty"],"price":0,"otype":OT.MARKET,"is_exit":True,"expiry":hp.get("expiry","")}for hp in s.pt.get_positions("TH")if "BUY" in str(hp.get("side",""))and (hp["symbol"],hp.get("expiry",""))not in exiting_syms and (hp["symbol"],hp.get("expiry",""))not in s._rolling]
        for rl in roll_legs:s._rolling.add((rl["symbol"],rl.get("expiry","")))

        new_legs = roll_legs[:]
        cost = 0
        # Split the per-roll budget across the two legs; size each to whole lots.
        for _bpx,_bopt in ((best_px_p,best_pe),(best_px_c,best_ce)):
            if _bopt is None or _bpx<=0: continue
            _qty=(int(budget_half/_bpx)//lot)*lot
            if _qty>=lot:
                _tsx=_bopt.get("trading_symbol","");_expx=_bopt.get("expiry","")
                if _tsx:
                    # MARKET buy: a long convexity hedge must actually go ON. A BUY LIMIT at the mid
                    # sits below the ask, never fills immediately, and execute_signal's pure-long path
                    # cancels it (the old put-only M5 never hit this — it died at budget_too_small first).
                    new_legs.append({"symbol":_tsx,"side":SD.BUY,"qty":_qty,"price":_bpx,"otype":OT.MARKET,"expiry":_expx})
                    cost+=_qty*_bpx
        if cost > 0:
            return SS(strategy_id="TH",module=5,underlying=underlying,legs=new_legs,opportunity_score=90,capital_required=cost)
        # Per-leg budget (budget_half) could not afford one lot of either leg -> surface it.
        s._rj("Module5TailHedge","budget_too_small",budget=int(budget),put_px=f"{(best_px_p or 0):.1f}",call_px=f"{(best_px_c or 0):.1f}",lot=lot)
        return None

__all__ = [n for n in dir() if not n.startswith('__')]
