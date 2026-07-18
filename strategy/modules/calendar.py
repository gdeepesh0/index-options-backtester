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

class Module3CalendarSpreads(_BS):
    def evaluate(s,underlying,ip,oc,iv_pct,front_iv,back_iv,expiry_dates,bc=None,available_cash: float = 0):
        if any(o.strategy_id.startswith("CL") and o.state not in(OS.FILLED,OS.CANCELLED) for o in (s.osm.get_open_orders() if getattr(s,"osm",None) else [])):s._rj("Module3CalendarSpreads","pending_ord");return None
        m3=s.cfg["MODULE_3"]
        if not oc.get("strikes", {}):s._rj("Module3CalendarSpreads","no_strikes");return None
        now_d=datetime.now(IST)
        _sp=back_iv-front_iv  # signed: positive = contango (back > front), required for long calendar
        if iv_pct<m3["iv_pct_min"]:s._rj("Module3CalendarSpreads","iv_low",iv_pct=iv_pct);return None
        if _sp<m3["iv_spread_min"]:s._rj("Module3CalendarSpreads","spread_low",spread=f"{_sp:.4f}",min=m3["iv_spread_min"]);return None
        if len(set(p["strategy_id"] for p in s.pt.get_positions("CL")))>=m3["max_concurrent"]:s._rj("Module3CalendarSpreads","max_conc");return None
        if len(expiry_dates)<2:s._rj("Module3CalendarSpreads","no_expiries",n=len(expiry_dates));return None
        el=sorted(expiry_dates);near_exp=el[0]
        bk_exp=None
        for exp in el[1:]:
            try:
                exp_dt=datetime.strptime(exp,"%Y-%m-%d").replace(tzinfo=IST)
                exp_dte=(exp_dt.date()-now_d.date()).days
                if exp_dte>=m3.get("far_dte_min",10):
                    bk_exp=exp
                    break
            except Exception:pass
        if bk_exp is None:
            s._rj("Module3CalendarSpreads", "no_far_dte")
            return None
        try:
            near_ed=datetime.strptime(near_exp,"%Y-%m-%d").replace(tzinfo=IST);near_dte=(near_ed.date()-now_d.date()).days
            far_ed=datetime.strptime(bk_exp,"%Y-%m-%d").replace(tzinfo=IST);far_dte=(far_ed.date()-now_d.date()).days
            if near_dte<m3.get("near_dte_min",5):s._rj("Module3CalendarSpreads","near_dte_low",near_dte=near_dte);return None
            if far_dte<m3.get("far_dte_min",10):s._rj("Module3CalendarSpreads","far_dte_low",far_dte=far_dte);return None
        except Exception:return None
        strikes=sorted(oc.get("strikes",{}).keys());ak=min(strikes,key=lambda x:abs(float(x)-ip))
        lot=s.cfg["INDICES"][underlying]["lot"]
        otype="CE";near_mid=_gpm(oc.get("strikes",{}),ak,"CE",SD.SELL)
        near_pe_mid=_gpm(oc.get("strikes",{}),ak,"PE",SD.SELL)
        if near_pe_mid>near_mid:near_mid=near_pe_mid;otype="PE"
        cap_req=50000;far_prem=near_mid
        back_ak = ak
        if bc and bc.get("strikes", {}):
            back_strikes = list(bc["strikes"].keys())
            if back_strikes:
                back_ak = min(back_strikes, key=lambda x: abs(float(x) - ip))
            back_row = _get_strike_data(bc.get("strikes", {}), back_ak)
            if isinstance(back_row, dict):
                back_opt = back_row.get(otype, {})
                if isinstance(back_opt, dict):
                    far_prem = _gpm(bc.get("strikes", {}), back_ak, otype, SD.BUY)
        if strikes and ak:
            near_prem = _gpm(oc.get("strikes", {}), ak, otype)
            if far_prem == 0:
                try:ed=datetime.strptime(bk_exp,"%Y-%m-%d").replace(tzinfo=IST);far_dte=(ed.date()-datetime.now(IST).date()).days;T=max(far_dte/s.cfg.get("DAYS_PER_YEAR",365.0),s.cfg.get("MIN_TIME_TO_EXPIRY",0.01))
                except Exception:T=0.01
                if back_iv>0 and T>0:
                    try:
                        far_d1=(_m.log(ip/float(back_ak))+(s.cfg.get("RISK_FREE_RATE",0.065)-0.015+0.5*back_iv*back_iv)*T)/(back_iv*_m.sqrt(T))
                        if otype=="PE":far_prem=float(back_ak)*_m.exp(-s.cfg.get("RISK_FREE_RATE",0.065)*T)*norm.cdf(-(far_d1-back_iv*_m.sqrt(T)))-(ip*_m.exp(-0.015*T))*norm.cdf(-far_d1)
                        else:far_prem=(ip*_m.exp(-0.015*T))*norm.cdf(far_d1)-float(back_ak)*_m.exp(-s.cfg.get("RISK_FREE_RATE",0.065)*T)*norm.cdf(far_d1-back_iv*_m.sqrt(T))
                    except Exception:pass
            if near_mid <= 0.05 or far_prem <= 0.05:
                s._rj("Module3CalendarSpreads","zero_premium",near=near_mid,far=far_prem);return None
            net_debit = far_prem - near_mid
        near_sym = _ts(oc.get("strikes", {}), ak, otype)
        far_sym = _ts((bc or oc).get("strikes", {}), back_ak, otype)
        if not near_sym or not far_sym or near_sym == far_sym:
            return None
        equity=getattr(s.mrc,"current_equity",0) if getattr(s,"mrc",None) and getattr(s.mrc,"current_equity",0)>0 else s.cfg["TOTAL_CAPITAL"]
        _risk_basis = net_debit if net_debit > 0 else 35000.0 / lot
        max_lots_margin = int((equity * m3.get("max_risk_pct", 0.03)) / (_risk_basis * lot))
        freeze = s.cfg.get("FREEZE_LIMITS", {}).get(underlying, 1800)
        lots = min(max_lots_margin, freeze // lot)
        if lots < 1:s._rj("Module3CalendarSpreads", "risk_high");return None
        near_price = near_mid if near_mid > 0 else _gpm(oc.get("strikes", {}), ak, otype, SD.SELL)
        qt = lot * lots
        _short_margin = 0.0
        if s.ada and hasattr(s.ada, "get_order_margin"):
            try:
                near_leg = {"symbol": near_sym, "qty": qt, "price": near_price, "side": SD.SELL}
                far_leg = {"symbol": far_sym, "qty": qt, "price": far_prem, "side": SD.BUY}
                margin_resp = s.ada.get_order_margin([near_leg, far_leg])
                _short_margin = margin_resp.get("margin", 0.0) if isinstance(margin_resp, dict) else float(margin_resp)
            except Exception:
                pass
        if _short_margin <= 0:
            try:
                _short_margin = max(15000.0, ip * 0.03 * lot * lots)
            except Exception:
                _short_margin = 80000.0 * lots
        _debit_cash = (net_debit * lot * lots) if net_debit > 0 else 0.0
        _cash_need = _debit_cash + _short_margin
        cc = available_cash if available_cash > 0 else s.mc.get_state().clear_cash
        if cc <= 0 or _cash_need > cc:s._rj("Module3CalendarSpreads", "insuf_cash");return None
        cap_req = max(net_debit * lot * 1.5, 35000.0) * lots
        # ROOT multi-expiry fix: near leg keeps near_exp, far leg keeps bk_exp so the
        # two legs net SEPARATELY (near SELL + far BUY) instead of cancelling to zero
        # under a shared trading_symbol. The composite (sym,expiry) key alone cannot
        # solve this -- the per-leg expiry IS the disambiguator.
        legs = [{"symbol": near_sym, "side": SD.SELL, "qty": qt, "price": near_mid if near_mid > 0 else _gpm(oc.get("strikes", {}), ak, otype, SD.SELL), "otype": OT.LIMIT, "expiry": near_exp}, {"symbol": far_sym, "side": SD.BUY, "qty": qt, "price": far_prem if far_prem > 0 else _gpm((bc or oc).get("strikes", {}), back_ak, otype, SD.BUY), "otype": OT.LIMIT, "expiry": bk_exp}]
        return SS(strategy_id="CL",module=3,underlying=underlying,legs=legs,opportunity_score=max(50,int(_sp*1000)),capital_required=cap_req,expiry=near_exp)

__all__ = [n for n in dir() if not n.startswith('__')]
