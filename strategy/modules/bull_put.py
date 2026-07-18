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

class Module4BullPutSpread(_BS):
    def __init__(s,cfg,ada,osm,pt,mc):_BS.__init__(s,cfg,ada,osm,pt,mc);s._last_eval=None
    def evaluate(s,underlying,ip,oc,iv_pct,available_cash: float = 0):
        if any(o.strategy_id.startswith("C4") and o.state not in(OS.FILLED,OS.CANCELLED) for o in s.osm.get_open_orders()):s._rj("Module4BPS","pending_ord");return None
        if underlying not in s.cfg.get("INDICES", {}):s._rj("Module4BPS","no_und",und=underlying);return None
        if not oc.get("strikes", {}):s._rj("Module4BPS","no_strikes");return None
        exp_str=oc.get("_expiry","");m4=s.cfg["MODULE_4"]
        if iv_pct<m4.get("iv_pct_min",5):s._rj("Module4BPS","iv_low",iv_pct=iv_pct);return None
        
        cd=m4.get("cooldown_sec",1800)
        if s._last_eval and (datetime.now(IST)-s._last_eval).total_seconds()<cd:s._rj("Module4BPS","cooldown");return None
        
        if exp_str:
            try:ed=datetime.strptime(exp_str,"%Y-%m-%d").replace(tzinfo=IST);dte=(ed.date()-datetime.now(IST).date()).days
            except Exception:dte=0
            if dte<m4.get("dte_min",3) or dte>m4.get("dte_max",10):s._rj("Module4BPS","dte_range",dte=dte);return None
            
        if len(set(p["strategy_id"] for p in s.pt.get_positions("C4")))>=m4.get("max_concurrent",2):s._rj("Module4BPS","max_conc");return None
        
        strikes=sorted(oc.get("strikes",{}).keys(),key=float);ak=min(strikes,key=lambda x:abs(float(x)-ip))
        chain_s=oc.get("strikes",{});ps2=sorted([k for k in strikes if float(k)<=float(ak) and(chain_s.get(k,{}).get("PE",{}).get("bid",0)>0 or chain_s.get(k,{}).get("PE",{}).get("ask",0)>0)],reverse=True)
        if len(ps2)<2:s._rj("Module4BPS","no_puts");return None
        
        _tgt_d=m4.get("delta_short_target",0.20);best_s=None;bd=9.0
        for k in ps2:
            greeks = chain_s.get(k,{}).get("PE",{}).get("greeks",{})
            d = greeks.get("delta")
            if d is None or d == 0.0 or (d == 0.5 and float(k) != (float(ak) if ak else ip)): 
                s_iv = chain_s.get(k,{}).get("PE",{}).get("iv", 0) or greeks.get("iv", 0) or 0.15
                d = _estimate_delta(ip, float(k), dte, "PE", s_iv)
            d = abs(d)
            if abs(d-_tgt_d)<bd:best_s,bd=k,abs(d-_tgt_d)
            
        ssk_str=best_s or ps2[min(len(ps2)-1,2)]
        idx_s=ps2.index(ssk_str)
        spread_width=m4.get("spread_width",2)
        if idx_s+spread_width>=len(ps2):s._rj("Module4BPS","no_long_put");return None
        lsk_str=ps2[idx_s+spread_width]
        
        lot=s.cfg["INDICES"][underlying]["lot"]
        
        prem_s=_gpm(chain_s,ssk_str,"PE",SD.SELL)
        prem_l=_gpm(chain_s,lsk_str,"PE",SD.BUY)
        if prem_s<=0 or prem_l<=0:s._rj("Module4BPS","zero_prem");return None
        credit=prem_s-prem_l
        if credit<=0:s._rj("Module4BPS","no_credit");return None
        
        tsym_s=_ts(chain_s,ssk_str,"PE")
        tsym_l=_ts(chain_s,lsk_str,"PE")
        if not tsym_s or not tsym_l:return None
        
        max_loss_per_lot=max(0,(float(ssk_str)-float(lsk_str))-credit)*lot
        equity=getattr(s.mrc,"current_equity",0) if getattr(s,"mrc",None) and getattr(s.mrc,"current_equity",0)>0 else s.cfg["TOTAL_CAPITAL"]
        if max_loss_per_lot<=0:s._rj("Module4BPS","zero_risk");return None
        
        _spread_margin = 0
        if s.ada and hasattr(s.ada, "get_order_margin"):
            try:
                margin_resp = s.ada.get_order_margin([
                    {"symbol":tsym_s,"side":SD.SELL,"qty":lot,"price":prem_s},
                    {"symbol":tsym_l,"side":SD.BUY,"qty":lot,"price":prem_l}
                ])
                _spread_margin = margin_resp.get("margin", 0.0) if isinstance(margin_resp, dict) else float(margin_resp)
            except Exception: pass
        if _spread_margin <= 0:
            _spread_margin = max(max_loss_per_lot * s.cfg.get("CAPITAL_BUFFER_MULTIPLIER", 1.5), 30000.0)
            
        max_lots_risk=int((equity*m4.get("max_risk_pct",0.05))/_spread_margin)
        freeze=s.cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
        lots=min(max_lots_risk, freeze//lot)
        if lots<1:s._rj("Module4BPS","risk_high",crq=int(_spread_margin),max_risk=int(equity*m4.get("max_risk_pct",0.05)));return None
        cc = available_cash if available_cash > 0 else s.mc.get_state().clear_cash
        if cc<=0 or _spread_margin*lots > cc:s._rj("Module4BPS","insuf_cash");return None
        qt=lot*lots
        crq=_spread_margin*lots
        
        itm,reason=Module4BullPutSpread.check_physical_settlement(s.cfg,underlying,float(ssk_str),ip,exp_str,datetime.now(IST).date(),is_put=True)
        if itm:s._rj("Module4BPS","phys_settle",detail=reason);return None
        
        legs=[{"symbol":tsym_s,"side":SD.SELL,"qty":qt,"price":prem_s,"otype":OT.LIMIT,"expiry":exp_str},
              {"symbol":tsym_l,"side":SD.BUY,"qty":qt,"price":prem_l,"otype":OT.LIMIT,"expiry":exp_str}]
        return SS(strategy_id="C4",module=4,underlying=underlying,legs=legs,opportunity_score=int(iv_pct),capital_required=crq,expiry=exp_str)
    @staticmethod
    def check_physical_settlement(cfg,underlying,strike,ip,expiry_date,current_date,is_put=True):
        # Every configured INDICES label is an index => cash-settled, no physical
        # delivery. The name list is only a legacy fallback for unconfigured use.
        if str(underlying).upper() in {str(k).upper() for k in (cfg or {}).get("INDICES", {})}: return False,""
        if any(idx in str(underlying).upper() for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "NIFTYNXT50")): return False,""
        try:exp_d=datetime.strptime(expiry_date,"%Y-%m-%d").date();dl=(exp_d-current_date).days
        except Exception:return True,"MALFORMED_DATE"
        if dl>4: return (False,"")
        itm=(ip<strike)if is_put else(ip>strike)
        if not itm: return (False,"")
        schedule=cfg.get("DELIVERY_MARGIN_SCHEDULE", {});keys=["EXPIRY","E-1","E-2","E-3","E-4"];pct=schedule.get(keys[max(0, min(dl, 4))],1.0)if dl<=0 else schedule.get(keys[max(0, min(dl, 4))],0.1)
        if dl < 0: return (False, "EXPIRED")
        return (True,f"ITM_EX_{dl}d") if dl==0 else (True,f"STG_{pct}")

__all__ = [n for n in dir() if not n.startswith('__')]
