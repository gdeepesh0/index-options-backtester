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

class Module1IronCondor(_BS):
    def evaluate(s,underlying,ip,oc,iv_pct,rv,iv_15,ind_data=None,available_cash: float = 0):
        if ind_data is None: ind_data = {"VIX": iv_15 * 100}
        if ind_data.get("VIX", 0) > s.cfg["MODULE_1"].get("vix_max", 20.0) or ind_data.get("vix_spiking", False): s._rj("Module1IronCondor","vix_high",vix=ind_data.get("VIX", 0));return None
        if not oc.get("strikes", {}):s._rj("Module1IronCondor","no_strikes");return None
        exp_str=oc.get("_expiry","");dte=-1
        if exp_str:
            try:
                ed=datetime.strptime(exp_str,"%Y-%m-%d").replace(tzinfo=IST);dte=(ed.date()-datetime.now(IST).date()).days
                m1=s.cfg["MODULE_1"];dw=m1.get("dte_weekly",[5,7]);dm=m1.get("dte_monthly",[25,35])
                if not(dw[0]<=dte<=dw[1] or dm[0]<=dte<=dm[1]):s._rj("Module1IronCondor","dte_range",dte=dte,dw=dw,exp=exp_str);return None
            except Exception:return None
        m1,cm=s.cfg["MODULE_1"],s.cfg["COST_MODEL"]
        if iv_pct<m1["iv_pct_min"]:s._rj("Module1IronCondor","iv_low",iv_pct=iv_pct,min=m1["iv_pct_min"]);return None
        if rv>=iv_15*m1.get("rv_iv_ratio_max",1.0):s._rj("Module1IronCondor","rv_high",rv=f"{rv:.4f}",atm=f"{iv_15:.4f}");return None
        if len(set(p["strategy_id"] for p in s.pt.get_positions("IC")))>=m1["max_concurrent"]:s._rj("Module1IronCondor","max_conc",n=len(set(p["strategy_id"] for p in s.pt.get_positions("IC"))));return None
        if any(o.strategy_id.startswith("IC") and o.state not in(OS.FILLED,OS.CANCELLED) for o in s.osm.get_open_orders()):s._rj("Module1IronCondor","pending_ord");return None
        strikes=sorted(oc.get("strikes",{}).keys());ak=min(strikes,key=lambda x:abs(float(x)-ip))if strikes else None
        if not ak or len(strikes)<5:s._rj("Module1IronCondor","no_atm",n=int(len(strikes)));return None
        cs2=sorted([k for k in strikes if float(k)>float(ak)],key=float);ps2=sorted([k for k in strikes if float(k)<float(ak)],key=float,reverse=True)
        chain_s=oc.get("strikes",{});_hq=lambda ks,ot:[k for k in ks if chain_s.get(k,{}).get(ot,{}).get("bid",0)>0 or chain_s.get(k,{}).get(ot,{}).get("ask",0)>0]
        cs2=_hq(cs2,"CE");ps2=_hq(ps2,"PE")
        if len(cs2)<2 or len(ps2)<2:s._rj("Module1IronCondor","no_wings",calls=int(len(cs2)),puts=int(len(ps2)));return None
        mw=m1.get("max_wing_strikes",99);lot=s.cfg["INDICES"][underlying]["lot"];_tgt_d=m1.get("delta_short_target",0.20)
        def _pick_delta(stks,otype):
            best,bd=None,9.0
            for k in stks:
                greeks = chain_s.get(k,{}).get(otype,{}).get("greeks",{})
                d = greeks.get("delta")
                if d is None or d == 0.0 or (d == 0.5 and float(k) != (float(ak) if ak else ip)): 
                    s_iv = chain_s.get(k,{}).get(otype,{}).get("iv", 0) or greeks.get("iv", 0) or iv_15 or 0.15
                    d = _estimate_delta(ip, float(k), dte, otype, s_iv)
                d = abs(d)
                if abs(d-_tgt_d)<bd:best,bd=k,abs(d-_tgt_d)
            return best or stks[min(len(stks)-1,int(m1.get("delta_fallback_idx",2)))]
        sc=_pick_delta(cs2,"CE");sp=_pick_delta(ps2,"PE");si_c=cs2.index(sc)if sc in cs2 else 0;si_p=ps2.index(sp)if sp in ps2 else 0
        lc_idx=min(len(cs2)-1,si_c+mw);lp_idx=min(len(ps2)-1,si_p+mw)
        lc=cs2[lc_idx];lp=ps2[lp_idx]
        if lc==sc or lp==sp:s._rj("Module1IronCondor","zero_width",lc=str(lc),sc=str(sc));return None
        prem_sc=_gpm(chain_s,sc,"CE",SD.SELL);prem_lc=_gpm(chain_s,lc,"CE",SD.BUY);prem_sp=_gpm(chain_s,sp,"PE",SD.SELL);prem_lp=_gpm(chain_s,lp,"PE",SD.BUY)
        if prem_sc<=0 or prem_sp<=0 or prem_lc<=0 or prem_lp<=0:s._rj("Module1IronCondor","zero_prem",sc=f"{prem_sc:.2f}",lc=f"{prem_lc:.2f}",sp=f"{prem_sp:.2f}",lp=f"{prem_lp:.2f}");return None
        ec=(prem_sc+prem_sp)-(prem_lc+prem_lp)
        if ec<=0:s._rj("Module1IronCondor","no_credit",ec=f"{ec:.2f}",psc=prem_sc,plc=prem_lc,psp=prem_sp,plp=prem_lp,sc=sc,lc=lc,sp=sp,lp=lp);return None
        _all_prem=prem_sc+prem_sp+prem_lc+prem_lp
        est_friction=cm["brokerage_per_order"]*4+cm["stt_sell_options"]*(prem_sc+prem_sp)*lot+cm["exchange_txn_options"]*_all_prem*lot+cm["stamp_duty"]*(prem_lc+prem_lp)*lot+cm["gst_pct"]*(cm["brokerage_per_order"]*4+cm["exchange_txn_options"]*_all_prem*lot+cm.get("sebi_turnover_fee",0)*_all_prem*lot)
        if ec*lot>0 and est_friction/(ec*lot)>m1["cost_credit_max"]:s._rj("Module1IronCondor","cost_high",friction_pct=f"{est_friction/(ec*lot):.3f}");return None
        _call_width = float(lc)-float(sc) if float(lc)>float(sc) else 0
        _put_width = float(sp)-float(lp) if float(lp)<float(sp) else 0
        _call_credit = prem_sc - prem_lc
        _put_credit = prem_sp - prem_lp
        _call_maxloss = max(0.0, _call_width - ec) * lot
        _put_maxloss = max(0.0, _put_width - ec) * lot
        max_loss = max(_call_maxloss, _put_maxloss)
        if max_loss <= max(ec * lot * 0.01, 1.0):s._rj("Module1IronCondor","zero_risk",max_loss=f"{max_loss:.0f}");return None
        _wing_width = max(_call_width, _put_width)
        temp_legs = [
            {"symbol": _ts(chain_s,lc,"CE"), "side": SD.BUY, "qty": lot, "price": prem_lc},
            {"symbol": _ts(chain_s,sc,"CE"), "side": SD.SELL, "qty": lot, "price": prem_sc},
            {"symbol": _ts(chain_s,sp,"PE"), "side": SD.SELL, "qty": lot, "price": prem_sp},
            {"symbol": _ts(chain_s,lp,"PE"), "side": SD.BUY, "qty": lot, "price": prem_lp}
        ]
        if s.ada and hasattr(s.ada, "get_order_margin"):
            _spread_margin = s.ada.get_order_margin(temp_legs)
        else:
            # Realistic SPAN margin fallback (per-lot) based on NSE norms as of 2026
            # NIFTY IC: ~1.5L per lot | BANKNIFTY IC: ~2L per lot
            _floor = s.cfg.get("INDICES", {}).get(underlying, {}).get("margin_floor_ic", 60000.0 if underlying == "BANKNIFTY" else 50000.0)
            _spread_margin = max(_wing_width * lot * 1.5, _floor)
        _margin_util = s.cfg.get("RISK_LIMITS",{}).get("margin_util_max",0.8)
        equity=getattr(s.mrc,"current_equity",0) if getattr(s,"mrc",None) and getattr(s.mrc,"current_equity",0)>0 else s.cfg["TOTAL_CAPITAL"]
        _max_lots_margin = _m.floor(equity * _margin_util / max(_spread_margin, 1))
        _max_lots_risk = _m.floor((equity * m1["max_risk_pct"]) / max_loss) if max_loss > 0 else 1
        lots = min(_max_lots_margin, _max_lots_risk)
        crq = _spread_margin
        cc = available_cash if available_cash > 0 else s.mc.get_state().clear_cash
        if lots<1:s._rj("Module1IronCondor","no_lots",margin=_max_lots_margin,risk=_max_lots_risk);return None
        if cc<=0 or _spread_margin * lots > cc:s._rj("Module1IronCondor","insuf_cash",need=int(_spread_margin*lots),cash=int(cc));return None
        freeze=s.cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
        max_lots_per_order=freeze//lot
        if lots>max_lots_per_order:
            lots=max_lots_per_order
            if lots<1:s._rj("Module1IronCondor","freeze_zero");return None
        qt=lot*lots;crq=crq*lots
        # All 4 IC legs share the front-month expiry; per-leg expiry de-conflates the
        # composite (sym,expiry) keying and makes the engine sig.expiry backfill moot.
        sig = SS(strategy_id="IC",module=1,underlying=underlying,legs=[{"symbol":_ts(chain_s,lc,"CE"),"side":SD.BUY,"qty":qt,"price":prem_lc,"otype":OT.MARKET,"expiry":exp_str},{"symbol":_ts(chain_s,sc,"CE"),"side":SD.SELL,"qty":qt,"price":prem_sc,"otype":OT.LIMIT,"expiry":exp_str},{"symbol":_ts(chain_s,sp,"PE"),"side":SD.SELL,"qty":qt,"price":prem_sp,"otype":OT.LIMIT,"expiry":exp_str},{"symbol":_ts(chain_s,lp,"PE"),"side":SD.BUY,"qty":qt,"price":prem_lp,"otype":OT.MARKET,"expiry":exp_str}],opportunity_score=int(iv_pct),capital_required=crq,expiry=exp_str)
        sig._spread_width = _wing_width
        return sig

__all__ = [n for n in dir() if not n.startswith('__')]
