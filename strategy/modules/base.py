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

from ..config import *
from ..types import *
from ..models import *
from ..state import *
from ..risk import *
from ..execution import *

# Stable rejection-reason contract per module tag (the first arg passed to _rj).
# This is the observable interface for negative/known-answer tests and the
# equivalence contract a future Rust reimplementation must reproduce. Keep this
# in sync with the s._rj(...) call sites in each module.
RJ_REASONS = {
    "Module1IronCondor": ["vix_high","no_strikes","dte_range","iv_low","rv_high","max_conc",
                          "pending_ord","no_atm","no_wings","zero_width","zero_prem","no_credit",
                          "cost_high","zero_risk","no_lots","insuf_cash","freeze_zero"],
    "Module2CreditSpreads": ["pending_ord","no_strikes","dte_low","iv_low","rv_high","max_conc",
                             "no_momentum","no_atm","no_cand1","no_cand2","zero_prem","no_credit",
                             "zero_risk","risk_high","insuf_cash"],
    "Module3CalendarSpreads": ["pending_ord","no_strikes","iv_low","spread_low","max_conc",
                               "no_expiries","no_far_dte","near_dte_low","far_dte_low",
                               "zero_premium","risk_high","insuf_cash"],
    "Module4BPS": ["pending_ord","no_und","no_strikes","iv_low","cooldown","dte_range","max_conc",
                   "no_puts","no_long_put","zero_prem","no_credit","zero_risk","risk_high",
                   "insuf_cash","phys_settle"],
    "Module5TailHedge": ["pending_ord","no_strikes","wrong_day","already_done","before_rebal",
                         "cooldown","no_otm_strikes","no_suitable_legs","vega_not_short"],
}

class _BS:
    def __init__(s,cfg,ada,osm,pt,mc):s.cfg=cfg;s.ada=ada;s.osm=osm;s.pt=pt;s.mc=mc;s._nid=defaultdict(lambda:1);s._rj_last="";s._rj_sink=None
    def _ni(s,sid):n=s._nid[sid];s._nid[sid]=n+1;return n
    def _rj(s,mod,reason,**kw):
        # Opt-in structured rejection observability. When s._rj_sink is set to a
        # list (by a test, or by the backtest engine via BACKTEST_RECORD_RJ),
        # every rejection is recorded as (module_tag, reason_code, payload_dict)
        # with NO stdout — this is what negative/known-answer tests assert on,
        # and it is a stable contract (see RJ_REASONS) that a future Rust port
        # must mirror. When s._rj_sink is None (the default), behaviour is
        # unchanged from before (DEBUG-gated + deduped), so there is zero
        # extra cost on the hot path in production.
        sink=s._rj_sink
        if sink is not None:
            try:sink.append((mod,reason,dict(kw)))
            except Exception:pass
            return
        if not s.cfg.get("DEBUG",False):return
        tag=f"{mod}:{reason}"
        if tag==s._rj_last:return
        s._rj_last=tag
        parts=[f"{k}={v}" for k,v in kw.items()]
        # print(f"  RJCT {mod} {reason} " + " ".join(parts),flush=True)
def _get_strike_data(chain, k):
    if not isinstance(chain, dict):
        return {}
    if k in chain:
        return chain[k]
    s_k = str(k)
    if s_k in chain:
        return chain[s_k]
    try:
        f_k = float(k)
        if f_k in chain:
            return chain[f_k]
        i_k = int(f_k)
        if i_k in chain:
            return chain[i_k]
        s_i_k = str(i_k)
        if s_i_k in chain:
            return chain[s_i_k]
        s_f_k = f"{f_k:.1f}"
        if s_f_k in chain:
            return chain[s_f_k]
        s_f_k2 = f"{f_k:.2f}"
        if s_f_k2 in chain:
            return chain[s_f_k2]
    except (ValueError, TypeError):
        pass
    try:
        val_str = str(k)
        if val_str.endswith(".0"):
            val_str = val_str[:-2]
            if val_str in chain:
                return chain[val_str]
    except Exception:
        pass
    return {}

def _get_lot_size(symbol_or_underlying, cfg=None):
    if not symbol_or_underlying:
        return 75
    c = cfg or CFG
    for idx, idx_cfg in c.get("INDICES", {}).items():
        if symbol_or_underlying.startswith(idx):
            return idx_cfg.get("lot", 75)
    return 75

def _normal_cdf(x):
    return 0.5 * (1.0 + _m.erf(x / _m.sqrt(2.0)))

def _estimate_delta(spot, strike, dte, otype, iv):
    t = max(0.01, dte) / 365.0
    sigma = max(0.05, iv / 100.0 if iv > 1.0 else iv)
    try:
        r = CFG.get("RISK_FREE_RATE", 0.065)
    except Exception:
        r = 0.065
    q = 0.015 # Dividend yield fallback
    try:
        if not strike or strike <= 0:
            return (1.0 if float(spot) > float(strike) else 0.0) if otype == "CE" else (-1.0 if float(spot) < float(strike) else 0.0)
        d1 = (_m.log(spot / strike) + (r - q + (sigma ** 2) / 2.0) * t) / (sigma * _m.sqrt(t))
        delta = _normal_cdf(d1) * _m.exp(-q * t)
        if otype == "PE":
            delta = delta - _m.exp(-q * t)
        return delta
    except Exception:
        return (1.0 if float(spot) > float(strike) else 0.0) if otype == "CE" else (-1.0 if float(spot) < float(strike) else 0.0)

def _gpm(chain,k,ot,side=None):
    sd=_get_strike_data(chain,k)
    od=sd.get(ot,{})if isinstance(sd,dict)else{}
    bp=float(od.get("bid",0));ap=float(od.get("ask",0));lp=float(od.get("ltp",0))
    if side == SD.BUY:
        return ap if ap > 0 else (lp if lp > 0 else bp)
    elif side == SD.SELL:
        return bp if bp > 0 else (lp if lp > 0 else ap)
    return lp if lp > 0 else (bp if bp > 0 else ap)

def _ts(chain,k,ot):
    sd=_get_strike_data(chain,k)
    od=sd.get(ot,{})if isinstance(sd,dict)else{}
    return od.get("trading_symbol","")

def _ts_exp(chain,k,ot):
    """Like _ts but ALSO returns the per-strike expiry, for multi-expiry modules
    (M3 calendar / M5 tail-hedge) that must key legs by (trading_symbol, expiry)."""
    sd=_get_strike_data(chain,k)
    od=sd.get(ot,{})if isinstance(sd,dict)else{}
    return od.get("trading_symbol",""), od.get("expiry","")

__all__ = [n for n in dir() if not n.startswith('__')]
