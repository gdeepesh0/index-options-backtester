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

from .base import *
from .base import _BS
from ..config import *
from ..types import *
from ..models import *
from ..state import *
from ..risk import *
from ..execution import *

class Module6ZeroDTE(_BS):
    """Sell a WIDE ATM iron fly on the weekly EXPIRY DAY (0-DTE): SELL ATM CE + ATM PE,
    BUY ~wing_pct-OTM CE + ~wing_pct-OTM PE (defined risk). Enter ~09:30, exit ~15:10
    (time-based, in patcher._check_zerodte_exits). This is the only edge that survived the
    holdout AND realistic costs (~290-expiry sample). strategy_id 'ZD'. See memory
    zerodte-ironfly-edge. The wide wings are essential -- tight wings die to the 8-fill friction."""
    def __init__(s,cfg,ada,osm,pt,mc):_BS.__init__(s,cfg,ada,osm,pt,mc);s._rt=None
    def evaluate(s,underlying,ip,oc,iv_pct,available_cash: float = 0):
        if not oc.get("strikes", {}):s._rj("Module6ZeroDTE","no_strikes");return None
        m6=s.cfg.get("MODULE_6",{});now=datetime.now(IST)
        exp_str=oc.get("_expiry","")
        # 0-DTE ONLY: the front expiry must be TODAY (else not an expiry day / wrong chain).
        if not exp_str or exp_str!=now.strftime("%Y-%m-%d"):s._rj("Module6ZeroDTE","not_expiry_day",exp=exp_str);return None
        # entry-time window: not before entry_time, not after entry_latest (don't open late).
        eh,em=map(int,m6.get("entry_time","09:30").split(":"));lh,lm=map(int,m6.get("entry_latest","14:00").split(":"))
        now_hm=now.hour*60+now.minute
        if now_hm<eh*60+em:s._rj("Module6ZeroDTE","before_entry",now=now_hm);return None
        if now_hm>lh*60+lm:s._rj("Module6ZeroDTE","after_window",now=now_hm);return None
        if s._rt==now.strftime("%Y-%m-%d"):s._rj("Module6ZeroDTE","already_done");return None
        if len(set(p["strategy_id"] for p in s.pt.get_positions("ZD")))>=m6.get("max_concurrent",1):s._rj("Module6ZeroDTE","max_conc");return None
        if any(o.strategy_id.startswith("ZD") and o.state not in(OS.FILLED,OS.CANCELLED) for o in s.osm.get_open_orders()):s._rj("Module6ZeroDTE","pending_ord");return None
        chain_s=oc.get("strikes",{});strikes=sorted(chain_s.keys(),key=lambda x:float(x))
        if len(strikes)<5:s._rj("Module6ZeroDTE","thin_chain",n=int(len(strikes)));return None
        ak=min(strikes,key=lambda x:abs(float(x)-ip))
        lot=s.cfg["INDICES"][underlying]["lot"];wing_pct=m6.get("wing_pct",0.025)
        _hq=lambda k,ot:(chain_s.get(k,{}).get(ot,{}).get("bid",0)>0 or chain_s.get(k,{}).get(ot,{}).get("ask",0)>0)
        cu=[k for k in strikes if float(k)>float(ak) and _hq(k,"CE")]
        pdn=[k for k in strikes if float(k)<float(ak) and _hq(k,"PE")]
        if not cu or not pdn:s._rj("Module6ZeroDTE","no_wings",calls=int(len(cu)),puts=int(len(pdn)));return None
        wu=min(cu,key=lambda k:abs(float(k)-ip*(1+wing_pct)))
        wd=min(pdn,key=lambda k:abs(float(k)-ip*(1-wing_pct)))
        # SELL ATM straddle, BUY wings
        psc=_gpm(chain_s,ak,"CE",SD.SELL);psp=_gpm(chain_s,ak,"PE",SD.SELL)
        plc=_gpm(chain_s,wu,"CE",SD.BUY);plp=_gpm(chain_s,wd,"PE",SD.BUY)
        if min(psc,psp,plc,plp)<=0:s._rj("Module6ZeroDTE","zero_prem",psc=f"{psc:.1f}",psp=f"{psp:.1f}",plc=f"{plc:.1f}",plp=f"{plp:.1f}");return None
        credit=(psc+psp)-(plc+plp)
        if credit<=0:s._rj("Module6ZeroDTE","no_credit",ec=f"{credit:.2f}");return None
        call_w=float(wu)-float(ak);put_w=float(ak)-float(wd);max_w=max(call_w,put_w)
        max_loss=max(0.0,max_w-credit)*lot
        if max_loss<=max(credit*lot*0.01,1.0):s._rj("Module6ZeroDTE","zero_risk",max_loss=f"{max_loss:.0f}");return None
        temp_legs=[{"symbol":_ts(chain_s,wu,"CE"),"side":SD.BUY,"qty":lot,"price":plc},
                   {"symbol":_ts(chain_s,ak,"CE"),"side":SD.SELL,"qty":lot,"price":psc},
                   {"symbol":_ts(chain_s,ak,"PE"),"side":SD.SELL,"qty":lot,"price":psp},
                   {"symbol":_ts(chain_s,wd,"PE"),"side":SD.BUY,"qty":lot,"price":plp}]
        if s.ada and hasattr(s.ada,"get_order_margin"):
            _margin=s.ada.get_order_margin(temp_legs)
        else:
            _margin=max(max_w*lot*1.2, m6.get("margin_floor",20000.0))
        _mu=s.cfg.get("RISK_LIMITS",{}).get("margin_util_max",0.8)
        equity=getattr(s.mrc,"current_equity",0) if getattr(s,"mrc",None) and getattr(s.mrc,"current_equity",0)>0 else s.cfg["TOTAL_CAPITAL"]
        _ml_margin=_m.floor(equity*_mu/max(_margin,1));_ml_risk=_m.floor((equity*m6.get("max_risk_pct",0.01))/max_loss) if max_loss>0 else 1
        lots=min(_ml_margin,_ml_risk)
        if lots<1:s._rj("Module6ZeroDTE","no_lots",margin=_ml_margin,risk=_ml_risk);return None
        cc=available_cash if available_cash>0 else s.mc.get_state().clear_cash
        if cc<=0 or _margin*lots>cc:s._rj("Module6ZeroDTE","insuf_cash",need=int(_margin*lots),cash=int(cc));return None
        freeze=s.cfg.get("FREEZE_LIMITS",{}).get(underlying,1800);mlpo=freeze//lot
        if lots>mlpo:lots=mlpo
        if lots<1:s._rj("Module6ZeroDTE","freeze_zero");return None
        qt=lot*lots;crq=_margin*lots
        s._rt=now.strftime("%Y-%m-%d")
        sig=SS(strategy_id="ZD",module=6,underlying=underlying,legs=[
            {"symbol":_ts(chain_s,wu,"CE"),"side":SD.BUY,"qty":qt,"price":plc,"otype":OT.MARKET,"expiry":exp_str},
            {"symbol":_ts(chain_s,ak,"CE"),"side":SD.SELL,"qty":qt,"price":psc,"otype":OT.LIMIT,"expiry":exp_str},
            {"symbol":_ts(chain_s,ak,"PE"),"side":SD.SELL,"qty":qt,"price":psp,"otype":OT.LIMIT,"expiry":exp_str},
            {"symbol":_ts(chain_s,wd,"PE"),"side":SD.BUY,"qty":qt,"price":plp,"otype":OT.MARKET,"expiry":exp_str},
        ],opportunity_score=int(iv_pct),capital_required=crq,expiry=exp_str)
        sig._spread_width=max_w
        return sig

__all__ = [n for n in dir() if not n.startswith('__')]
