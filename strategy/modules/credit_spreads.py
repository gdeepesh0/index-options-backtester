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

class Module2CreditSpreads(_BS):
    def evaluate(s,underlying,ip,oc,iv_pct,rv,iv_atm,bar_5min,available_cash: float = 0):
        if any(o.strategy_id.startswith("CS") and o.state not in(OS.FILLED,OS.CANCELLED) for o in s.osm.get_open_orders()):s._rj("Module2CreditSpreads","pending_ord");return None
        if not oc.get("strikes", {}):s._rj("Module2CreditSpreads","no_strikes");return None
        exp_str=oc.get("_expiry","")
        if exp_str:
            try:
                ed=datetime.strptime(exp_str,"%Y-%m-%d").replace(tzinfo=IST);_d=(ed.date()-datetime.now(IST).date()).days
                if _d<s.cfg["MODULE_2"].get("dte_min",10):s._rj("Module2CreditSpreads","dte_low",dte=_d);return None
            except Exception:return None
        m2=s.cfg["MODULE_2"]
        if iv_pct<m2["iv_pct_min"]:s._rj("Module2CreditSpreads","iv_low",iv_pct=iv_pct);return None
        if rv>=iv_atm:s._rj("Module2CreditSpreads","rv_high",rv=f"{rv:.4f}",atm=f"{iv_atm:.4f}");return None
        if len(set(p["strategy_id"] for p in s.pt.get_positions("CS")))>=m2["max_concurrent"]:s._rj("Module2CreditSpreads","max_conc");return None
        direction=bar_5min.get("direction")if isinstance(bar_5min,dict)else None
        if direction is None:s._rj("Module2CreditSpreads","no_momentum");return None
        strikes=sorted(oc.get("strikes",{}).keys());ak=min(strikes,key=lambda x:abs(float(x)-ip))if strikes else None
        if not ak or len(strikes)<2:s._rj("Module2CreditSpreads","no_atm");return None
        lot=s.cfg["INDICES"][underlying]["lot"];chain_s=oc.get("strikes",{})
        ak_f=float(ak);o="CE"if direction=="bearish"else"PE";direction_factor=1 if direction=="bearish"else -1
        candidate=[float(k)for k in strikes if float(k)!=ak_f and (float(k)-ak_f)*direction_factor>0 and(_get_strike_data(chain_s,k).get(o,{}).get("bid",0)>0 or _get_strike_data(chain_s,k).get(o,{}).get("ask",0)>0)]
        valid_candidates = [x for x in candidate if abs(x - ak_f) >= m2.get("short_otm_min", 150)]
        if not valid_candidates:s._rj("Module2CreditSpreads","no_cand1");return None
        sk=min(valid_candidates,key=lambda x:abs(x-ak_f))
        candidate2=[float(k)for k in strikes if float(k)!=sk and (float(k)-sk)*direction_factor>0 and(_get_strike_data(chain_s,k).get(o,{}).get("bid",0)>0 or _get_strike_data(chain_s,k).get(o,{}).get("ask",0)>0)]
        if not candidate2:s._rj("Module2CreditSpreads","no_cand2");return None
        lk=min(candidate2,key=lambda x:abs(x-(sk+direction_factor*m2.get("spread_width_pts",50))))
        sk_str=str(int(sk))if sk==int(sk)else str(sk);lk_str=str(int(lk))if lk==int(lk)else str(lk)
        sw=abs(lk-sk)
        prem_buy=_gpm(chain_s,lk_str,o,SD.BUY);prem_sell=_gpm(chain_s,sk_str,o,SD.SELL)
        if prem_buy<=0 or prem_sell<=0:s._rj("Module2CreditSpreads","zero_prem");return None
        credit=prem_sell-prem_buy
        if credit<=0:s._rj("Module2CreditSpreads","no_credit");return None
        max_loss_per_lot=max(0,(sw-credit)*lot);equity=getattr(s.mrc,"current_equity",0) if getattr(s,"mrc",None) and getattr(s.mrc,"current_equity",0)>0 else s.cfg["TOTAL_CAPITAL"]
        if max_loss_per_lot<=0:s._rj("Module2CreditSpreads","zero_risk");return None
        max_lots_risk=int((equity*m2["max_risk_pct"])/max_loss_per_lot)
        temp_legs = [
            {"symbol": _ts(chain_s,lk_str,o), "side": SD.BUY, "qty": lot, "price": prem_buy},
            {"symbol": _ts(chain_s,sk_str,o), "side": SD.SELL, "qty": lot, "price": prem_sell}
        ]
        if s.ada and hasattr(s.ada, "get_order_margin"):
            _spread_margin = s.ada.get_order_margin(temp_legs)
        else:
            # Realistic SPAN: credit spread margin typically higher than theoretical max_loss
            _floor = s.cfg.get("INDICES", {}).get(underlying, {}).get("margin_floor_cs", 50000.0 if underlying == "BANKNIFTY" else 40000.0)
            _spread_margin = max(max_loss_per_lot * s.cfg.get("CAPITAL_BUFFER_MULTIPLIER", 1.5), _floor)
        _margin_util = s.cfg.get("RISK_LIMITS",{}).get("margin_util_max",0.8)
        _max_lots_margin = _m.floor(equity * _margin_util / max(_spread_margin, 1))
        freeze=s.cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
        lots=min(max_lots_risk, _max_lots_margin, freeze//lot)
        if lots<1:s._rj("Module2CreditSpreads","risk_high");return None
        cc = available_cash if available_cash > 0 else s.mc.get_state().clear_cash
        if cc<=0 or _spread_margin*lots > cc:s._rj("Module2CreditSpreads","insuf_cash");return None
        qt=lot*lots
        legs=[{"symbol":_ts(chain_s,lk_str,o),"side":SD.BUY,"qty":qt,"price":prem_buy,"otype":OT.LIMIT,"expiry":exp_str},{"symbol":_ts(chain_s,sk_str,o),"side":SD.SELL,"qty":qt,"price":prem_sell,"otype":OT.LIMIT,"expiry":exp_str}]
        return SS(strategy_id="CS",module=2,underlying=underlying,legs=legs,opportunity_score=int(iv_pct),capital_required=_spread_margin*lots,expiry=exp_str)

__all__ = [n for n in dir() if not n.startswith('__')]
