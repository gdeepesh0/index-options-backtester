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
    # longest-prefix-wins so NIFTYNXT50 symbols never read NIFTY's lot
    ix=next((idx for idx in sorted(cfg.get('INDICES',{}), key=len, reverse=True) if symbol.startswith(idx)), symbol)
    return cfg.get('INDICES',{}).get(ix,{}).get('lot',65 if 'NIFTY' in symbol else 30)

CFG={
    "DEBUG":True,
    "BROKER_CREDENTIALS":{},
    "TOTAL_CAPITAL":150000,
    "MAX_DEPLOYMENT_PCT":0.40,
    # Book-wide vol-based SIZE THROTTLE applied to the deployable pool (CapitalAllocator.dynamic_pool):
    # multiplier = clamp(k - rv/iv, floor, 1) so deployment shrinks as realized vol expands vs implied.
    # Disabled by default (multiplier stays 1.0 -> inert). Regime book turns it on. See strategy/risk.py.
    "SIZE_THROTTLE":{"enabled":False,"k":2.0,"floor":0.0},
    # Per-index keys: modules, enabled, lot, expiry_rule (WEEKLY|MONTHLY), freeze_quantity.
    # Optional (v0.2 generic-index support): lot_schedule [["YYYY-MM-DD", lot], ...] (date-tiered,
    # beats everything), strike_step (synthetic-chain strike interval, default 50), fallback_spot
    # (moneyness sim when no live spot), expiry_weekday (synthetic expiry calendar). Known NSE
    # names (NIFTY/BANKNIFTY/FINNIFTY/MIDCPNIFTY/SENSEX/NIFTYNXT50) get their historical lot
    # tiering automatically; any other label MUST set lot or lot_schedule.
    "INDICES":{
        "NIFTY":{"modules":[1,2,3,4,5],"enabled":True,"lot":65,"expiry_rule":"WEEKLY","freeze_quantity":1800}
    },
    "MODULE_1":{"delta_short_target":0.20,"iv_pct_min":20,"vix_max":20.0,"max_risk_pct":0.03,"max_concurrent":1,"dte_weekly":[4, 7],"dte_monthly":[25, 40],"cost_credit_max":0.3,"max_wing_strikes":4,"stop_loss_mult":2.50,"take_profit_pct":0.60,"time_exit_dte":1,"trend_filter":True},
    "MODULE_2":{"iv_pct_min":20,"max_risk_pct":0.03,"max_concurrent":1,"dte_min":7,"momentum_slope_min":0.00005,"momentum_candles":5,"momentum_period":20,"stop_loss_mult":2.00,"take_profit_pct":0.50,"time_exit_dte":1,"trend_filter":True,"violent_slope_threshold":0.0005},
    "MODULE_3":{"trend_filter":True,"time_exit_dte":1,"iv_pct_min":20,"max_risk_pct":0.02,"max_concurrent":1,"near_dte_min":2,"far_dte_min":10,"iv_spread_min":0.02,"stop_loss_mult":1.50,"take_profit_pct":0.56},
    "MODULE_4":{"iv_pct_min":10,"max_risk_pct":0.04,"max_concurrent":1,"delta_short_target":0.20,"spread_width":2,"dte_min":3,"dte_max":10,"stop_loss_mult":2.18,"take_profit_pct":0.30,"time_exit_dte":0,"cooldown_sec":1800,"trend_filter":True},
    "MODULE_5":{"dte_min":2,"dte_max":14,"cost_cap_monthly":0.025,"delta_target":-0.13,"rebalance_weekday":3,"rebalance_time":"09:20","take_profit_pct":2.14,"vega_threshold":5.0,"stop_loss_mult":1.0,"cooldown_days":7,"budget_divisor":1.0,"require_short_vega":False,"arm_rv_iv_min":0.0},
    # M6 0-DTE iron fly: SELL ATM straddle + BUY wide (wing_pct) wings on expiry day, 09:30 in / 15:10 out.
    # The one edge that survived holdout + realistic costs. NOT in the default NIFTY modules list (keeps golden
    # byte-identical); enable via INDICES override. max_risk_pct sized so ~1 lot at 5L (matches the offline test).
    "MODULE_6":{"wing_pct":0.025,"entry_time":"09:30","entry_latest":"14:00","exit_time":"15:10","max_risk_pct":0.06,"max_concurrent":1,"margin_floor":20000.0},
    "COST_MODEL":{"brokerage_per_order":20,"stt_sell_options":0.001,"stt_exercise_options":0.00125,"exchange_txn_options":0.0003503,"gst_pct":0.18,"stamp_duty":3e-05,"sebi_turnover_fee":0.000001,"ipft_fee":0.0000005,"clearing_charges":0},
    # Workstream B: backtest bid/ask width. punitive = parquet's baked 0.8%-base model
    # (legacy, 3-10x real book); medium = campaign PASS bar; realistic = real-book scale.
    # Run-level knob (like COST_MODEL): NEVER enters any tuning search space.
    "SPREAD_PROFILE":"punitive",
    "RISK_LIMITS":{"kill_switch_pct":0.15,"cash_coverage_warn":0.55,"cash_coverage_halt":0.5,"cash_coverage_flatten":0.4,"margin_util_max":0.8,"circuit_breaker_levels":[0.10,0.15,0.20],"max_net_delta":500,"max_net_vega":1000},
    "OTR_PARAMS":{"chase_band_pct":0.04,"chase_band_abs":20,"low_premium_cap":5,"low_premium_threshold":10,"max_modifications":10,"aggressive_ticks":2},
    "TWAP_PARAMS":{"slices":5,"interval_sec":12,"nrml_latest_start":"15:20","mis_latest_start":"15:15","nrml_escape_hatch":"15:15","mis_escape_hatch":"15:10","entry_cancel_move_pct":0.005},
    "RATE_LIMITS":{"orders_per_sec":10,"orders_per_min":250,"nontrade_per_sec":20,"nontrade_per_min":500,"feed_subs_max":1000,"throttle_duration_sec":60},
    "LOGGING":True,
    
    "DELIVERY_MARGIN_SCHEDULE":{"E-4":0.1,"E-3":0.25,"E-2":0.45,"E-1":0.7,"EXPIRY":1.0},
    "FO_BAN_LIST": [],
    "NSE_HOLIDAYS_2025": ["2025-01-26","2025-02-26","2025-03-14","2025-03-31","2025-04-10","2025-04-14","2025-04-18","2025-05-01","2025-06-07","2025-07-17","2025-08-15","2025-08-16","2025-08-27","2025-10-01","2025-10-02","2025-10-21","2025-10-22","2025-11-05","2025-11-26","2025-12-25"],
    "NSE_HOLIDAYS_2026": ["2026-01-26","2026-02-17","2026-03-03","2026-03-30","2026-04-01","2026-04-02","2026-04-03","2026-04-06","2026-04-14","2026-05-01","2026-05-27","2026-08-15","2026-08-19","2026-09-16","2026-10-02","2026-10-20","2026-10-21","2026-11-04","2026-11-05","2026-12-25"],
    "FREEZE_LIMITS": {"NIFTY": 1800, "BANKNIFTY": 600, "FINNIFTY": 1200, "MIDCPNIFTY": 2800, "SENSEX": 1000, "NIFTYNXT50": 600},
    
"RISK_FREE_RATE":0.065,
"RV_SESSION_MINUTES":375,
"RV_TRADING_DAYS":252,
"RV_BAR_MINUTES":5,
"IV_HISTORY_MAXLEN":7500,
"IV_PCT_DEFAULT":50.0,
"RV_MAXLEN":7500,

"CAPITAL_BUFFER_MULTIPLIER":1.5,
"DAYS_PER_YEAR":365.0,
"MIN_TIME_TO_EXPIRY":0.01,
"BATCH_WINDOW_SEC":0.050,
"MIN_EXECUTION_RATIO":0.50,
"MARGIN_BUFFER":1.25,
"SESSION_TIMES":{"market_open":"09:15:00","market_close":"15:29:59","auction_start":"09:00:00","stt_check":"15:25:00","eod_start":"15:15:00","eod_end":"15:30:00"},
"ALERT_THRESHOLDS":{"heartbeat_sec":1800,"alert_interval_sec":60,"concentration_pct":0.30,"drawdown_alert_pct":0.10,"feed_stale_sec":30,"margin_util_alert":0.70,"strategy_loss_limit":-50000},
"FEED_CONFIG":{"heartbeat_stale_sec":15,"max_respawns":3,"chain_cache_ttl":5,"expiry_cache_ttl":30,"queue_maxsize":10000,"closed_poll_sec":60},
"EXECUTION_CONFIG":{"fill_wait_ticks":5,"fill_wait_sec":0.5,"sell_fill_wait_ticks":10,"sell_fill_wait_sec":0.5,"fill_ratio_threshold":0.85,"sleep_between_retries":0.12,"emergency_settle_sec":2,"emergency_retry_backoff":0.5},
"SPAN_MARGIN":{"strike_fraction":0.12,"spot_fraction":0.05},
"MARGIN":{"exposure_pct":0.02,"span_strike_pct":0.10,"span_scan_pct":0.05,"buffer":1.0},
"STRESS":{"enabled":False,"rv_iv_factor":1.05,"dd_trigger":0.10},   # defensive overlay: halt NEW short-vol (IC/CS/C4) when realized>=implied*factor (variance premium inverted) or book DD>=trigger; M5 hedge/M3 not gated. Default OFF; the defensive book enables via override.

"DEEP_OTM":{"moneyness_threshold":0.05,"floor_spot_fraction":0.0005},
"CASH_DROP":{"alert_threshold":0.10,"collateral_ceiling_mult":2},
"BYPASS_SETTLING_WINDOW":False
}

def fetch_dynamic_config():
    api_url = os.environ.get("CONFIG_API_URL", "")
    if not api_url: return {}
    try:
        import urllib.request
        req = urllib.request.Request(api_url, headers={"Authorization": f"Bearer {os.environ.get('CONFIG_API_TOKEN', '')}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"BOOT|CFG|ERR|Failed to fetch dynamic config: {e}", flush=True)
        return {}

def merge_config(base, overrides):
    for k, v in overrides.items():
        if isinstance(v, dict) and k in base and isinstance(base[k], dict):
            merge_config(base[k], v)
        else:
            base[k] = v

DYNAMIC_CFG = fetch_dynamic_config()
merge_config(CFG, DYNAMIC_CFG)
IST=tz(td(hours=5,minutes=30))
import time as _real_time_mod
_original_monotonic = _real_time_mod.monotonic
_original_time = _real_time_mod.time

class SystemClock:
    def monotonic(self): return _real_time_mod.monotonic()
    def time(self): return _real_time_mod.time()
    def now(self):
        from datetime import datetime
        return datetime.fromtimestamp(self.time(), IST)

clock = SystemClock()

class _TimeNamespaceWrapper:
    def __getattr__(self, name):
        if name == "monotonic":
            return lambda: clock.monotonic()
        if name == "time":
            return lambda: clock.time()
        return getattr(_real_time_mod, name)

time = _TimeNamespaceWrapper()
def _s2(t):h,m,s_=map(int,t.split(":"));return h*3600+m*60+s_
def _parse_expiry_from_symbol(symbol: str) -> str:
    import re
    m0 = re.search(r'^[A-Z]+(\d{2})(\d{2})(\d{2})\d+(CE|PE)$', symbol)
    if m0:
        y, m, d = m0.groups()[:3]
        return f"20{y}-{int(m):02d}-{int(d):02d}"
    m1 = re.search(r'^[A-Z]+(\d{2})([1-9OND])(\d{2})\d+(CE|PE)$', symbol)
    if m1:
        y, m_str, d = m1.groups()[:3]
        month_map = {'1':1,'2':2,'3':3,'4':4,'5':5,'6':6,'7':7,'8':8,'9':9,'O':10,'N':11,'D':12}
        return f"20{y}-{month_map.get(m_str, 1):02d}-{int(d):02d}"
    m2 = re.search(r'^[A-Z]+(\d{2})([A-Z]{3})(\d{2})\d{4,}(CE|PE)$', symbol)
    if m2:
        y, m_str, d = m2.groups()[:3]
        month_map = {'JAN':1,'FEB':2,'MAR':3,'APR':4,'MAY':5,'JUN':6,'JUL':7,'AUG':8,'SEP':9,'OCT':10,'NOV':11,'DEC':12}
        return f"20{y}-{month_map.get(m_str, 1):02d}-{int(d):02d}"
    
    def _calc_monthly_expiry(year, month):
        import calendar
        from datetime import date as dtdate_cls, timedelta
        idx_weekday = 3 # Thursday default
        # Configured per-index expiry_weekday wins; name-keyed history as fallback.
        _cfg_wd = None
        for _ix in sorted(CFG.get("INDICES", {}), key=len, reverse=True):
            if symbol.startswith(_ix):
                _cfg_wd = CFG["INDICES"][_ix].get("expiry_weekday")
                break
        if _cfg_wd is not None:
            idx_weekday = int(_cfg_wd)
        elif symbol.startswith("MIDCPNIFTY"):
            idx_weekday = 0 # Monday
        elif symbol.startswith("FINNIFTY"):
            idx_weekday = 1 # Tuesday
        elif symbol.startswith("SENSEX"):
            idx_weekday = 4 # Friday
            
        last_day = calendar.monthrange(year, month)[1]
        expiry_day = last_day
        for day in range(last_day, 0, -1):
            if calendar.weekday(year, month, day) == idx_weekday:
                expiry_day = day
                break
        d_obj = dtdate_cls(year, month, expiry_day)
        holidays = set(CFG.get("NSE_HOLIDAYS_2025", []) + CFG.get("NSE_HOLIDAYS_2026", []))
        while d_obj.weekday() >= 5 or d_obj.isoformat() in holidays:
            d_obj -= timedelta(days=1)
        return d_obj.isoformat()

    m3 = re.search(r'^[A-Z]+(\d{2})([A-Z]{3})\d+(CE|PE)$', symbol)
    if m3:
        y, m_str = m3.groups()[:2]
        month_map = {'JAN':1,'FEB':2,'MAR':3,'APR':4,'MAY':5,'JUN':6,'JUL':7,'AUG':8,'SEP':9,'OCT':10,'NOV':11,'DEC':12}
        month = month_map.get(m_str, 1)
        year = 2000 + int(y)
        return _calc_monthly_expiry(year, month)
    m4 = re.search(r'(\d{2})([A-Z]{3})(\d{2})', symbol)
    if m4:
        d, m_str, y = m4.groups()
        month_map = {'JAN':1,'FEB':2,'MAR':3,'APR':4,'MAY':5,'JUN':6,'JUL':7,'AUG':8,'SEP':9,'OCT':10,'NOV':11,'DEC':12}
        return f"20{y}-{month_map.get(m_str.upper(), 1):02d}-{int(d):02d}"
    m5 = re.search(r'(\d{2})([A-Z]{3})', symbol)
    if m5:
        y, m_str = m5.groups()
        month_map = {'JAN':1,'FEB':2,'MAR':3,'APR':4,'MAY':5,'JUN':6,'JUL':7,'AUG':8,'SEP':9,'OCT':10,'NOV':11,'DEC':12}
        month = month_map.get(m_str.upper(), 1)
        year = 2000 + int(y)
        return _calc_monthly_expiry(year, month)
    return ""

def _parse_strike_from_symbol(symbol: str) -> float | None:
    # Pattern 1: Monthly option (contains letters for the month, e.g. JUN)
    m = re.match(r'^[A-Z\s\-]+\d{2}([A-Za-z]{3})(\d+)(?:CE|PE)$', symbol)
    if m:
        digs = m.group(2)
        if len(digs) > 5:
            try:
                day = int(digs[:2])
                strike = float(digs[2:])
                if 1 <= day <= 31 and strike >= 50.0:
                    return strike
            except ValueError:
                pass
        return float(digs)
        
    # Pattern 2: Purely numeric option (weekly format, e.g. NIFTY2660224000CE or NIFTY26060224100PE)
    m = re.match(r'^[A-Z\s\-]+(\d+)(?:CE|PE)$', symbol)
    if m:
        digs = m.group(1)
        # Try 6-digit date (YYMMDD) first
        if len(digs) > 6:
            d6 = digs[:6]
            try:
                y = int(d6[:2])
                m_val = int(d6[2:4])
                d_val = int(d6[4:6])
                strike = float(digs[6:])
                if 1 <= m_val <= 12 and 1 <= d_val <= 31 and strike >= 50.0:
                    return strike
            except ValueError:
                pass
        # Try 5-digit date first (YYMDD)
        if len(digs) > 5:
            d5 = digs[:5]
            try:
                y = int(d5[:2])
                m_char = d5[2]
                d = int(d5[3:])
                strike = float(digs[5:])
                if m_char in '123456789OND' and 1 <= d <= 31 and strike >= 50.0:
                    return strike
            except ValueError:
                pass
            except ValueError:
                pass
                
    # Fallback: simple trailing digits before CE/PE
    m = re.search(r"(\d+)(?:CE|PE)$", symbol)
    if m:
        return float(m.group(1))
    return None


__all__ = [n for n in dir() if not n.startswith('__')]
