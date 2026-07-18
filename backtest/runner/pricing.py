from __future__ import annotations
import sys, os, math, json, csv, bisect, numpy as np, time as _real_time, types, asyncio as _real_asyncio, zlib
from datetime import datetime, timedelta as td, date as dtdate, timezone as tz
from collections import defaultdict, deque
import re
from dataclasses import dataclass, field
from typing import Optional, Callable
from threading import Thread, Event as ThreadEvent
from functools import wraps


from .core import *


def _spread_profile_cfg() -> str:
    """Active Workstream-B spread profile ('punitive' = legacy baked spreads)."""
    try:
        import strategy as st
        return str(st.CFG.get("SPREAD_PROFILE", "punitive")).lower()
    except Exception:
        return "punitive"


class PricingEngine:
    """Generates synthetic option chains from spot prices using Black-Scholes.

    Per underlying, per minute bar:
    1. Compute 20-period realized volatility from spot closes
    2. Apply intraday decay: IV scales down linearly from 09:15 to 15:30
    3. Apply skew: +IV for OTM puts, slight -IV for OTM calls
    4. For each expiry in range, generate option chain around spot
    5. Computes greeks (delta, vega, theta, IV) for each leg (Phase 2a)
    """

    def __init__(self, risk_free_rate: float = 0.065,
                 strike_step: int = 50, strike_range: int = 750,
                 base_vol: float = 0.18):
        self.r = risk_free_rate
        self.strike_step = strike_step
        self.strike_range = strike_range
        self.base_vol = base_vol
        self._rv_states = {}
        # Fidelity: read the SAME RV config the live path uses (strategy.models.RealizedVol)
        # instead of hardcoding the window + annualization. Defaults below equal the current
        # CFG values (RV_MAXLEN=7500, sqrt((375/5)*252)=sqrt(75*252)), so this is byte-identical
        # today; it just guarantees the backtest RV tracks live if those keys ever change —
        # the tuner must optimize IV/RV gates on the RV live will actually compute.
        _rv_maxlen, _rv_sess, _rv_bar, _rv_days = 7500, 375.0, 5.0, 252.0
        try:
            import strategy as st
            _rv_maxlen = int(st.CFG.get("RV_MAXLEN", _rv_maxlen))
            _rv_sess = float(st.CFG.get("RV_SESSION_MINUTES", _rv_sess))
            _rv_bar = float(st.CFG.get("RV_BAR_MINUTES", _rv_bar))
            _rv_days = float(st.CFG.get("RV_TRADING_DAYS", _rv_days))
        except Exception:
            pass
        self._rv_period = _rv_maxlen
        self._rv_annualize = math.sqrt((_rv_sess / _rv_bar) * _rv_days)
        self._subsample_counter: int = 0
        self._expiry_rules: dict[str, str] = {}
        
    def _get_rv_state(self, underlying: str):
        if underlying not in self._rv_states:
            self._rv_states[underlying] = {
                "log_returns": [], "sum": 0.0, "sumsq": 0.0,
                "ready": False, "buffer": [], "ticks": 0
            }
        return self._rv_states[underlying]


    def add_bar(self, close: float, prev_close: float, underlying: str = "NIFTY"):
        if close <= 0: return
        st = self._get_rv_state(underlying)
        st["buffer"].append(close)
        if len(st["buffer"]) > 6: st["buffer"].pop(0)
        if len(st["buffer"]) < 6: return
        close_5m_ago = st["buffer"][0]
        if close_5m_ago <= 0: return
        lr = math.log(close / close_5m_ago)
        st["log_returns"].append(lr)
        st["sum"] += lr
        st["sumsq"] += lr * lr
        if len(st["log_returns"]) > self._rv_period:
            old = st["log_returns"].pop(0)
            st["sum"] -= old
            st["sumsq"] -= old * old
        if st["ticks"] > 1000:
            st["sum"] = sum(st["log_returns"])
            st["sumsq"] = sum(x*x for x in st["log_returns"])
            st["ticks"] = 0
        st["ticks"] += 1
        if len(st["log_returns"]) >= 2: st["ready"] = True

    def realized_vol(self, underlying: str = "NIFTY") -> float:
        st = self._get_rv_state(underlying)
        if not st["ready"]: return self.base_vol
        n = len(st["log_returns"])
        if n < 2: return self.base_vol
        mean = st["sum"] / n
        var = max(0, (st["sumsq"] / n) - (mean * mean)) * n / (n - 1)
        if var <= 0: return self.base_vol
        # lr (add_bar) is a 5-MINUTE return (close vs close_5m_ago), so annualize with the
        # 5-min-period count: (RV_SESSION_MINUTES/RV_BAR_MINUTES) periods/day * RV_TRADING_DAYS.
        # Resolved from CFG in __init__ (= sqrt(75*252) by default). Using 375 (the 1-min count)
        # overstated rv ~2.35x; this matches standard daily close-to-close realized vol within
        # ~5% (calibrated NIFTY 2024-12..2025-04) AND tracks the live RealizedVol annualization.
        rv = math.sqrt(var) * self._rv_annualize
        return max(rv, 0.05)

    def _intraday_decay(self, current_time: datetime) -> float:
        market_open = current_time.replace(hour=9, minute=15, second=0, microsecond=0)
        market_close = current_time.replace(hour=15, minute=30, second=0, microsecond=0)
        if current_time < market_open:
            return 1.0
        if current_time >= market_close:
            return 0.85
        elapsed = (current_time - market_open).total_seconds()
        total = (market_close - market_open).total_seconds()
        fraction = elapsed / total if total > 0 else 0
        return 1.0 - 0.15 * fraction

    def _skew_iv(self, base_iv: float, spot: float, strike: float, opt_type: str) -> float:
        moneyness = (strike - spot) / spot
        if opt_type == "PE":
            if moneyness < 0:
                return base_iv * (1.0 + abs(moneyness) * 1.5)
            return base_iv * (1.0 - abs(moneyness) * 0.3)
        else:
            if moneyness > 0:
                return base_iv * (1.0 - abs(moneyness) * 0.5)
            return base_iv * (1.0 + abs(moneyness) * 0.3)

    def _spread_stress_factor(self, current_time, iv,
                               is_expiry_day=False):
        """Time-of-day, IV-regime, and expiry-day spread stress multiplier.

        Real NIFTY option spreads widen materially during:
        - Opening chaos: market makers price-discovery mode
        - Closing rush: unwinding, position squaring
        - High-IV regimes: quote width expands
        - Expiry day: repositioning volatility
        Factors compound multiplicatively.
        """
        factor = 1.0
        hour = current_time.hour + current_time.minute / 60.0
        if 9.25 <= hour <= 9.75:
            factor *= 1.8   # opening chaos
        if 14.75 <= hour <= 15.5:
            factor *= 1.5   # closing rush
        if iv > 0.25:       # IV > 25% (decimal, not percent)
            factor *= 1.4   # high vol regime
        if is_expiry_day:
            factor *= 1.3   # expiry day widening
        return factor

    _EXPIRY_WEEKDAY_THURSDAY = 3
    _EXPIRY_WEEKDAY_TUESDAY = 1
    _EXPIRY_WEEKDAY_WEDNESDAY = 2
    _LOT_25_TO_75_DATE = dtdate(2024, 11, 20)
    _BNF_LOT_30_TO_35_DATE = dtdate(2025, 4, 25)
    _LOT_75_TO_65_DATE = dtdate(2025, 12, 30)
    _BNF_THURSDAY_DATE = dtdate(2025, 1, 1)
    _EXPIRY_TUESDAY_DATE = dtdate(2025, 9, 1)  # NIFTY/BANKNIFTY standardized to Tuesday expiry from Sep 1, 2025

    # Labels whose lot history the date-tiered table below actually knows.
    # Anything else must configure INDICES[label]['lot'] / 'lot_schedule'.
    KNOWN_LOT_INDICES = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "NIFTYNXT50"})

    def _step_for(self, underlying: str) -> int:
        """Synthetic-chain strike interval: per-index config override, else the
        engine-wide default (kept at 50 for backward compatibility)."""
        import strategy as st
        _step = st.CFG.get("INDICES", {}).get(underlying, {}).get("strike_step")
        return int(_step) if _step else self.strike_step

    @staticmethod
    def lot_size_for(date_val, underlying: str = "NIFTY") -> int:
        if underlying == "BANKNIFTY":
            if date_val < PricingEngine._LOT_25_TO_75_DATE:
                return 15
            if date_val < PricingEngine._BNF_LOT_30_TO_35_DATE:
                return 30
            if date_val < PricingEngine._LOT_75_TO_65_DATE:
                return 35
            return 30
        if underlying == "FINNIFTY":
            return 60
        if underlying == "MIDCPNIFTY":
            return 120
        if underlying == "SENSEX":
            return 20
        if underlying == "NIFTYNXT50":
            return 25
        if date_val < PricingEngine._LOT_25_TO_75_DATE:
            return 25
        elif date_val < PricingEngine._LOT_75_TO_65_DATE:
            return 75
        return 65

    @staticmethod
    def expiry_weekday_for(date_val, underlying: str = "NIFTY") -> int:
        import strategy as st
        _wd = st.CFG.get("INDICES", {}).get(underlying, {}).get("expiry_weekday")
        if _wd is not None:
            return int(_wd)
        if underlying == "BANKNIFTY":
            if date_val < PricingEngine._BNF_THURSDAY_DATE:
                return PricingEngine._EXPIRY_WEEKDAY_WEDNESDAY
            if date_val < PricingEngine._EXPIRY_TUESDAY_DATE:
                return PricingEngine._EXPIRY_WEEKDAY_THURSDAY
            return PricingEngine._EXPIRY_WEEKDAY_TUESDAY
        return PricingEngine._EXPIRY_WEEKDAY_THURSDAY if date_val < PricingEngine._EXPIRY_TUESDAY_DATE else PricingEngine._EXPIRY_WEEKDAY_TUESDAY
        
    def _expiry_dates(self, current_date, count: int = 8,
                      current_time = None,
                      underlying: str = "NIFTY") -> list[str]:
        # Seed legacy defaults WITHOUT clobbering config-wired rules — INDICES
        # expiry_rule (wired in engine setup) must win for any label.
        self._expiry_rules.setdefault("BANKNIFTY", "MONTHLY")
        self._expiry_rules.setdefault("NIFTY", "WEEKLY")
        expiries = []
        # If virtual clock is before 15:30 EOD, include today in expiry scan
        include_today = False
        if current_time is not None:
            if current_time.tzinfo is None:
                current_time = current_time.replace(tzinfo=IST)
            hh = current_time.hour + current_time.minute / 60.0
            if hh < 15.66: # 15:40 closing time in 2026
                include_today = True
        from datetime import timedelta as td, date as dtdate
        d = current_date if include_today else current_date + td(days=1)
        target_wd = self.expiry_weekday_for(current_date, underlying)
        rule = self._expiry_rules.get(underlying, "WEEKLY")
        if rule == "MONTHLY":
            # Generate last target_wday of each month
            import calendar
            y, m = d.year, d.month
            while len(expiries) < count:
                last_day = calendar.monthrange(y, m)[1]
                # Find last target_wday in this month
                last_date = dtdate(y, m, last_day)
                offset = (last_date.weekday() - target_wd) % 7
                monthly_exp = last_date - td(days=offset)
                if monthly_exp >= d:
                    expiries.append(monthly_exp.strftime("%Y-%m-%d"))
                m += 1
                if m > 12:
                    m = 1; y += 1
            return expiries
        while len(expiries) < count:
            if d.weekday() == target_wd:
                expiries.append(d.strftime("%Y-%m-%d"))
            d += td(days=1)
        return expiries

    # Phase 2c: generate chain for a specific expiry
    def generate_chain_for_expiry(self, spot: float, current_time: datetime,
                                   specific_expiry: str,
                                   base_iv: Optional[float] = None,
                                   rv: Optional[float] = None,
                                   decay: Optional[float] = None,
                                   compute_greeks: bool = True,
                                   underlying: str = "NIFTY") -> dict:
        """Generate chain for a specific expiry date (e.g., back-month for M3)."""
        if rv is None:
            rv = self.realized_vol(underlying)
        if decay is None:
            decay = self._intraday_decay(current_time)
        if base_iv is None:
            base_iv = rv * decay * 1.25

        expiry_dt = datetime.strptime(specific_expiry, "%Y-%m-%d").replace(tzinfo=IST)
        dte = max((expiry_dt - current_time).total_seconds() / (365 * 24 * 3600), 0.002)
        exp_tag = expiry_dt.strftime("%d%b%y").upper()

        _step = self._step_for(underlying)
        atm = round(spot / _step) * _step
        low = atm - self.strike_range
        high = atm + self.strike_range
        K_vals = np.arange(low, high + _step, _step, dtype=float)
        n_strikes = len(K_vals)
        if n_strikes == 0:
            return {"strikes": {}, "_expiry": specific_expiry, "_spot": spot, "_timestamp": current_time.isoformat()}

        moneyness = (K_vals - spot) / spot
        iv_ce = np.where(moneyness > 0,
                         base_iv * (1.0 - np.abs(moneyness) * 0.5),
                         base_iv * (1.0 + np.abs(moneyness) * 0.3))
        iv_pe = np.where(moneyness < 0,
                         base_iv * (1.0 + np.abs(moneyness) * 1.5),
                         base_iv * (1.0 - np.abs(moneyness) * 0.3))

        strikes_out = {}
        for i, K in enumerate(K_vals):
            K_int = int(K)
            sK = str(K_int)
            ce_iv_val = float(iv_ce[i])
            pe_iv_val = float(iv_pe[i])
            # Price
            ce_theo = _black_scholes_price(spot, K, dte, self.r, ce_iv_val, "CE")
            pe_theo = _black_scholes_price(spot, K, dte, self.r, pe_iv_val, "PE")
            ce_theo = max(ce_theo, 0.01)
            pe_theo = max(pe_theo, 0.01)

            # Phase D1: Volatility-dependent spreads (replace fixed 1%)
            bsp_ce = 0.008  # 0.8% of option price (was ce_theo * 0.008 -- bug)
            bsp_pe = 0.008
            # Workstream B: keep model-marked (synthetic/OOB) spreads on the same
            # scale as the profile-adjusted real book, else marks and fills disagree.
            _bprof = OptionChainLoader.SPREAD_PROFILES.get(_spread_profile_cfg())
            if _bprof:
                bsp_ce = bsp_pe = _bprof["base_pct"]
            vf = 1.0 + abs(rv - base_iv) * 3.0
            mn = abs(K_vals[i] - spot) / spot if spot > 0 else 0
            of = 1.0 + mn * 1.5
            df = 1.0 + max(0.0, 0.3 / max(dte * 365, 1.0))
            sf = self._spread_stress_factor(current_time, base_iv,
                                             is_expiry_day=(current_time.date() == expiry_dt.date()))
            spd_ce = ce_theo * bsp_ce * vf * of * df * sf
            spd_pe = pe_theo * bsp_pe * vf * of * df * sf
            spd_ce = max(spd_ce, 0.05)
            spd_pe = max(spd_pe, 0.05)
            # Round to nearest 0.05 tick size
            bid_ce = max(round(round((ce_theo - spd_ce / 2) / 0.05) * 0.05, 2), 0.05)
            ask_ce = max(round(round((ce_theo + spd_ce / 2) / 0.05) * 0.05, 2), bid_ce + 0.05)
            bid_pe = max(round(round((pe_theo - spd_pe / 2) / 0.05) * 0.05, 2), 0.05)
            ask_pe = max(round(round((pe_theo + spd_pe / 2) / 0.05) * 0.05, 2), bid_pe + 0.05)
            
            # Greeks (Phase 2a)
            ce_greeks = _black_scholes_greeks(spot, K, dte, self.r, ce_iv_val, "CE") if compute_greeks else {}
            pe_greeks = _black_scholes_greeks(spot, K, dte, self.r, pe_iv_val, "PE") if compute_greeks else {}

            strikes_out[sK] = {
                "CE": {"bid": bid_ce, "ask": ask_ce, "ltp": max(round(round(ce_theo / 0.05) * 0.05, 2), 0.05),
                       "volume": 1000, "oi": 5000, "iv": round(ce_iv_val * 100, 2),
                       "trading_symbol": f"{underlying}{exp_tag}{K_int}CE", "expiry": specific_expiry,
                       "greeks": ce_greeks},
                "PE": {"bid": bid_pe, "ask": ask_pe, "ltp": max(round(round(pe_theo / 0.05) * 0.05, 2), 0.05),
                       "volume": 1000, "oi": 5000, "iv": round(pe_iv_val * 100, 2),
                       "trading_symbol": f"{underlying}{exp_tag}{K_int}PE", "expiry": specific_expiry,
                       "greeks": pe_greeks},
            }

        return {
            "underlying": underlying,
            "strikes": strikes_out,
            "_expiry": specific_expiry,
            "expiry_dates": [specific_expiry],
            "_spot": spot,
            "_timestamp": current_time.isoformat(),
        }

    def generate_chain(self, spot: float, current_time: datetime,
                       expiries: Optional[list[str]] = None,
                       compute_greeks: bool = True,
                       underlying: str = "NIFTY") -> dict:
        if expiries is None:
            expiries = self._expiry_dates(current_time.date(), current_time=current_time, underlying=underlying)

        nearest_expiry = expiries[0] if expiries else ""
        expiry_dt = datetime.strptime(nearest_expiry, "%Y-%m-%d").replace(tzinfo=IST)
        dte = max((expiry_dt - current_time).total_seconds() / (365 * 24 * 3600), 0.002)
        exp_tag = expiry_dt.strftime("%d%b%y").upper()

        rv = self.realized_vol(underlying)
        decay = self._intraday_decay(current_time)
        base_iv = rv * decay * 1.25

        _step = self._step_for(underlying)
        atm = round(spot / _step) * _step
        low = atm - self.strike_range
        high = atm + self.strike_range
        K_vals = np.arange(low, high + _step, _step, dtype=float)
        n_strikes = len(K_vals)
        if n_strikes == 0:
            return {"strikes": {}, "_expiry": nearest_expiry, "expiry_dates": expiries,
                    "spot": spot, "timestamp": current_time.isoformat()}

        moneyness = (K_vals - spot) / spot
        iv_ce = np.where(moneyness > 0,
                         base_iv * (1.0 - np.abs(moneyness) * 0.5),
                         base_iv * (1.0 + np.abs(moneyness) * 0.3))
        iv_pe = np.where(moneyness < 0,
                         base_iv * (1.0 + np.abs(moneyness) * 1.5),
                         base_iv * (1.0 - np.abs(moneyness) * 0.3))

        if dte > 0 and base_iv > 0:
            q = 0.012
            d1_ce = (np.log(spot / K_vals) + (self.r - q + 0.5 * iv_ce**2) * dte) / (iv_ce * np.sqrt(dte))
            d2_ce = d1_ce - iv_ce * np.sqrt(dte)
            theo_ce = spot * np.exp(-q * dte) * _norm_cdf_vec(d1_ce) - K_vals * np.exp(-self.r * dte) * _norm_cdf_vec(d2_ce)
            d1_pe = (np.log(spot / K_vals) + (self.r - q + 0.5 * iv_pe**2) * dte) / (iv_pe * np.sqrt(dte))
            d2_pe = d1_pe - iv_pe * np.sqrt(dte)
            theo_pe = K_vals * np.exp(-self.r * dte) * _norm_cdf_vec(-d2_pe) - spot * np.exp(-q * dte) * _norm_cdf_vec(-d1_pe)
        else:
            theo_ce = np.maximum(0.0, spot - K_vals)
            theo_pe = np.maximum(0.0, K_vals - spot)

        theo_ce = np.maximum(theo_ce, 0.01)
        theo_pe = np.maximum(theo_pe, 0.01)
        # Phase D1: Volatility-dependent spreads (replace fixed 1%)
        base_spread_pct_ce = 0.008  # 0.8% of option price (was theo_ce * 0.008 -- bug)
        base_spread_pct_pe = 0.008
        vol_factor = 1.0 + abs(rv - base_iv) * 3.0
        otm_factor = 1.0 + np.abs(moneyness) * 1.5
        dte_factor = 1.0 + max(0.0, 0.3 / max(dte * 365, 1.0))
        stress_factor = self._spread_stress_factor(current_time, base_iv,
                                                    is_expiry_day=(current_time.date() == expiry_dt.date()))
        spread_ce = theo_ce * base_spread_pct_ce * vol_factor * otm_factor * dte_factor * stress_factor
        spread_pe = theo_pe * base_spread_pct_pe * vol_factor * otm_factor * dte_factor * stress_factor
        floor_ce = np.where(moneyness > 0.03, 0.10, 0.05)
        floor_pe = np.where(moneyness < -0.03, 0.10, 0.05)
        spread_ce = np.maximum(spread_ce, floor_ce)
        spread_pe = np.maximum(spread_pe, floor_pe)
        bid_ce = np.maximum(np.floor((theo_ce - spread_ce / 2) * 20) / 20, 0.05)
        ask_ce = np.maximum(np.ceil((theo_ce + spread_ce / 2) * 20) / 20, bid_ce + 0.05)
        ltp_ce = np.round(theo_ce, 2)
        bid_pe = np.maximum(np.floor((theo_pe - spread_pe / 2) * 20) / 20, 0.05)
        ask_pe = np.maximum(np.ceil((theo_pe + spread_pe / 2) * 20) / 20, bid_pe + 0.05)
        ltp_pe = np.round(theo_pe, 2)

        strikes = {}
        for i, K in enumerate(K_vals):
            K_int = int(K)
            sK = str(K_int)
            ce_iv_val = float(iv_ce[i])
            pe_iv_val = float(iv_pe[i])
            # Greeks (Phase 2a)
            ce_greeks = _black_scholes_greeks(spot, K, dte, self.r, ce_iv_val, "CE") if compute_greeks else {}
            pe_greeks = _black_scholes_greeks(spot, K, dte, self.r, pe_iv_val, "PE") if compute_greeks else {}
            strikes[sK] = {
                "CE": {"bid": float(bid_ce[i]), "ask": float(ask_ce[i]), "ltp": float(ltp_ce[i]),
                       "volume": 1000, "oi": 5000, "iv": round(float(iv_ce[i]) * 100, 2),
                       "trading_symbol": f"{underlying}{exp_tag}{K_int}CE", "expiry": nearest_expiry,
                       "greeks": ce_greeks},
                "PE": {"bid": float(bid_pe[i]), "ask": float(ask_pe[i]), "ltp": float(ltp_pe[i]),
                       "volume": 1000, "oi": 5000, "iv": round(float(iv_pe[i]) * 100, 2),
                       "trading_symbol": f"{underlying}{exp_tag}{K_int}PE", "expiry": nearest_expiry,
                       "greeks": pe_greeks},
            }

        return {
            "underlying": underlying,
            "strikes": strikes,
            "_expiry": nearest_expiry,  # Phase 2b
            "expiry_dates": expiries,
            "spot": spot,
            "timestamp": current_time.isoformat(),
        }


# ──────────────────────────────────────────────────────────────────────
# Matching Engine
# ──────────────────────────────────────────────────────────────────────

import random

# ──────────────────────────────────────────────────────────────────────
# OptionChainLoader — Real Historical F&O Data from Parquet
# ──────────────────────────────────────────────────────────────────────

# Module-level per-batch cache for the load-once tuning harness. Survives across
# OptionChainLoader instances and across in-process backtests (restore_patches only
# deletes strategy.*, not backtest.runner.*). Off unless RUNNER_CHAIN_CACHE is set,
# so normal one-shot runs keep their original ~half-memory batched behaviour.
_BATCH_CACHE: dict = {}

def clear_chain_cache():
    """Drop all cached batches (call between tuning studies / to free memory)."""
    _BATCH_CACHE.clear()

class OptionChainLoader:
    """Loads preprocessed merged.parquet for O(1) option chain lookups.

    Keeps only the filtered DataFrame in memory (no dict-of-dicts) to
    avoid OOM on multi-month backtests. Queries per timestamp via
    pandas boolean indexing on the sorted timestamp column.
    """

    def __init__(self, merged_path: str | None = None,
                 start_date: str | None = None,
                 end_date: str | None = None):
        self._df = None
        self._active = False
        self._all_timestamps: list[str] = []
        self._last_nearest: str | None = None
        self._last_sym_map: dict[str, dict] = {}

        # Fall back to merged_sorted.parquet BEFORE the existence gate. merged_sorted.parquet is
        # THE canonical artifact (identical 137.8M rows; merged.parquet is the unsorted sibling and
        # may be absent — e.g. a fresh HF fetch ships only merged_sorted). Without this, an env that
        # has only merged_sorted.parquet never calls _load -> loader stays inactive -> 0 chains -> 0
        # trades (the in-_load fallback at ~469 is unreachable when merged.parquet is fully absent).
        if merged_path and not os.path.exists(merged_path):
            _alt = merged_path.replace('merged.parquet', 'merged_sorted.parquet')
            if os.path.exists(_alt):
                merged_path = _alt
        if merged_path and os.path.exists(merged_path):
            self._load(merged_path, start_date, end_date)

    def _load(self, path: str, start_date: str | None = None,
                end_date: str | None = None):
         """Initialize parquet path and filters. Dates discovered on demand via load_day.

         No upfront timestamp scan — load_day() reads data lazily in 5-day batches.
         """
         import pyarrow.parquet as pq
         from datetime import date as dtdate
         t0 = _real_time.time()
         self._pq_path = path
         if not os.path.exists(path):
             sp = path.replace('merged.parquet', 'merged_sorted.parquet')
             if os.path.exists(sp): self._pq_path = sp
         self._pq_filters = None
         if start_date or end_date:
             self._pq_filters = []
             if start_date: self._pq_filters.append(('timestamp', '>=', f"{start_date} 00:00:00"))
             if end_date: self._pq_filters.append(('timestamp', '<=', f"{end_date} 23:59:59"))
         self._need_cols = ["timestamp", "trading_symbol", "strike", "option_type", "expiry",
                            "bid", "ask", "close", "volume", "oi", "iv",
                            "delta", "gamma", "theta", "vega", "dte"]
         self._active = os.path.exists(self._pq_path)
         self._day_df = None
         self._day_local_index = {}
         self._day_current = None
         self._batch_start_date = None
         self._batch_end_date = None
         elapsed = _real_time.time() - t0
         print(f"OptionChainLoader: ready in {elapsed:.1f}s (lazy-load from {self._pq_path})")
    BATCH_DAYS = 5

    def load_day(self, target_date: dtdate):
        """Load option chain data for a batch of trading days around target_date.

        Uses Arrow-native path: reads parquet, builds row index directly from
        Arrow columns without intermediate pandas conversion. Significantly
        faster and uses ~half the memory.
        """
        import pyarrow.parquet as pq
        import pyarrow.compute as pc
        from datetime import timedelta as _td
        if self._day_current is not None:
            # Check if target is within current batch (with 1-day buffer)
            if (self._batch_start_date - _td(days=1) <= target_date <=
                self._batch_end_date + _td(days=1)):
                return
        # Compute batch: BATCH_DAYS window centered on target_date
        half = type(self).BATCH_DAYS // 2
        self._batch_start_date = target_date - _td(days=half)
        self._batch_end_date = target_date + _td(days=half)
        # Load data for the batch date range
        # Load-once cache: reuse a previously-decoded batch (same path+range+cols)
        # instead of re-reading the parquet. Enables ~3x faster tuning (no per-trial
        # decode). Gated by RUNNER_CHAIN_CACHE so default runs keep batched memory use.
        _cache_on = bool(os.environ.get("RUNNER_CHAIN_CACHE"))
        _ckey = (self._pq_path, self._batch_start_date, self._batch_end_date, tuple(self._need_cols))
        if _cache_on:
            _cached = _BATCH_CACHE.get(_ckey)
            if _cached is not None:
                (self._arrow_table, self._day_local_index, self._all_timestamps,
                 self._tsym_map, self._rs_chain) = _cached
                self._day_current = target_date
                return
        day_start = self._batch_start_date.strftime("%Y-%m-%d") + " 00:00:00"
        day_end = self._batch_end_date.strftime("%Y-%m-%d") + " 23:59:59"
        filters = [('timestamp', '>=', day_start), ('timestamp', '<=', day_end)]
        if self._pq_filters:
            filters = self._pq_filters + filters
        if hasattr(self, "_arrow_table") and self._arrow_table is not None:
            self._arrow_table = None
            import gc
            gc.collect()
        table = pq.read_table(self._pq_path, columns=self._need_cols, filters=filters, memory_map=True)
        if table.num_rows == 0:
            self._arrow_table = None
            self._day_local_index = {}
            self._all_timestamps = []
            self._tsym_map = {}
            self._rs_chain = None
            self._day_current = target_date
            if _cache_on:
                _BATCH_CACHE[_ckey] = (None, {}, [], {}, None)
            return
        # Sort by timestamp using Arrow compute
        _ts_col = table.column('timestamp')
        _sort_idx = pc.sort_indices(_ts_col)
        table = table.take(_sort_idx)
        # Build local row index — batch-convert timestamps via to_pylist()
        _local_idx: dict[str, tuple[int, int]] = {}
        _all_ts: list[str] = []
        _ts_list = table.column('timestamp').to_pylist()
        _prev = None
        _start = 0
        for _i, _v in enumerate(_ts_list):
            if _v is None:
                continue
            _s = str(_v)
            if '+' in _s:
                _s = _s.split('+')[0]
            _ts_str = _s[:19]
            if _ts_str != _prev:
                if _prev is not None:
                    _local_idx[_prev] = (_start, _i)
                    _all_ts.append(_prev)
                _prev = _ts_str
                _start = _i
        if _prev is not None:
            _local_idx[_prev] = (_start, table.num_rows)
            _all_ts.append(_prev)
        # Store Arrow table + index
        self._arrow_table = table
        self._day_local_index = _local_idx
        self._all_timestamps = _all_ts
        self._day_current = target_date
        # Pre-build underlying -> row-range map for fast symbol filtering
        self._tsym_map = {}
        _sym_col = table.column('trading_symbol')
        for _u in ('NIFTY', 'BANKNIFTY'):
            _pfx = _u.encode()
            _mask = pc.starts_with(_sym_col, _pfx)
            _indices = pc.indices_nonzero(_mask)
            if len(_indices) > 0:
                _first = _indices[0].as_py()
                _last = _indices[-1].as_py()
                self._tsym_map[_u] = (_first, _last + 1)
        # Build the zero-copy Rust chain accessor for this batch (drop-in for the
        # Python sym_map build loop; None -> Python fallback in _get_sym_map).
        self._rs_chain = self._build_rs_chain(table)
        if _cache_on:
            _BATCH_CACHE[_ckey] = (self._arrow_table, self._day_local_index,
                                   self._all_timestamps, self._tsym_map, self._rs_chain)

    @property
    def is_active(self) -> bool:
        return self._active

    def _nearest_ts(self, ts: datetime) -> str | None:
        """Find nearest timestamp <= ts, or the first available if before range."""
        if not self._all_timestamps:
            return None
        # Cache strftime result for fast sub-bar re-use
        if not hasattr(self, '_last_ts_obj') or self._last_ts_obj is not ts:
            self._last_ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
            self._last_ts_obj = ts
        ts_str = self._last_ts_str
        if ts_str == self._last_nearest:
            return ts_str
        # Forward-fill: nearest timestamp <= ts (handles off-grid sub-bar times
        # like +15/30/45s that never land exactly on the 1-min parquet grid).
        idx = bisect.bisect_right(self._all_timestamps, ts_str) - 1
        if idx >= 0:
            return self._all_timestamps[idx]
        return self._all_timestamps[0]  # before range: use first

    # Workstream B spread profiles (fraction-of-mid at ATM; wings/vol/open widen):
    #   realistic ~ real NIFTY weekly book (ATM Rs0.05-0.50 on Rs50-300 premiums)
    #   medium    ~ 2.5x realistic — the campaign's PASS bar
    #   punitive  = parquet's baked 0.8%-base model (None -> rows untouched)
    SPREAD_PROFILES = {
        "realistic": {"base_pct": 0.0015, "wing_mult": 4.0, "open_mult": 1.5},
        "medium": {"base_pct": 0.004, "wing_mult": 4.0, "open_mult": 1.5},
        "punitive": None,
    }

    def _apply_spread_profile(self, sym_map: dict, nearest: str) -> dict:
        """Workstream B: recompute bid/ask around close(=mid) per CFG['SPREAD_PROFILE'].

        The parquet's BAKED spreads (preprocess.py 0.8%-base model) measured 3-10x
        wider than the real NIFTY weekly book (2026-07-02 forensic) — enough drag
        alone (~2.8-3.5%/yr) to mask any plausible gross edge. This is the single
        choke point: every chain consumer (module eval, matching bid_ask, marks,
        settlement) funnels through _get_sym_map, so recomputing here keeps fills
        and marks consistent. 'punitive' (default) = baked values untouched, so
        goldens and old behavior are unchanged unless a run opts in.

        Campaign decision rule: an edge must survive 'medium'; report 'realistic'
        and 'punitive' as brackets. NOTE: matching.py adds taker impact as a
        MULTIPLE of the book spread, so these targets are calibrated NET of that
        layer (impact shrinks proportionally with the spread).
        """
        prof = self.SPREAD_PROFILES.get(self._spread_profile_name())
        if not prof or not sym_map:
            return sym_map
        open_stress = prof["open_mult"] if (len(nearest) >= 16 and nearest[11:16] < "09:20") else 1.0
        base = prof["base_pct"]
        wing_mult = prof["wing_mult"]
        for row in sym_map.values():
            mid = row.get("close") or 0.0
            if mid < 0.10:
                continue  # sub-2-tick premiums: baked 0.05/synthetic floor already binds
            d = abs(row.get("delta") or 0.0)
            # wingness: 0 at ATM (|delta|=0.5) -> 0.5 at far wing / deep ITM;
            # rows with no delta are treated as far (conservative).
            wingness = abs(0.5 - min(d, 1.0)) if d > 0 else 0.5
            iv = row.get("iv") or 0.0  # percent here (x100 at row build)
            vol_mult = 1.0 + max(0.0, iv - 25.0) / 25.0
            pct = base * (1.0 + wing_mult * 2.0 * wingness) * vol_mult * open_stress
            half = max(0.025, mid * pct / 2.0)
            bid = max(0.05, round(round((mid - half) / 0.05) * 0.05, 2))
            ask = max(bid + 0.05, round(round((mid + half) / 0.05) * 0.05, 2))
            row["bid"] = bid
            row["ask"] = ask
        return sym_map

    def _spread_profile_name(self) -> str:
        # read lazily (CFG overrides are merged after the loader may be built)
        return _spread_profile_cfg()

    def _get_sym_map(self, nearest: str, underlying: str, expiry: str = None) -> dict[str, dict]:
        """Build symbol->row dict for one timestamp + underlying (optionally filtered by expiry).

        Uses Arrow-native slicing — no pandas conversion needed.
        Caches the last result for repeated sub-bar queries.
        When *expiry* is given only rows matching that expiry are included —
        this prevents same-symbol different-expiry rows from overwriting each
        other (e.g. synthetic data where NIFTY24500CE appears for both weekly
        and monthly expiry).
        """
        cache_key = f"{nearest}:{underlying}:{expiry or ''}"
        if not hasattr(self, '_tick_cache_nearest') or self._tick_cache_nearest != nearest:
            self._tick_cache = {}
            self._tick_cache_nearest = nearest
        if cache_key in self._tick_cache:
            return self._tick_cache[cache_key]

        # Get row range from local index
        ts_range = self._day_local_index.get(nearest)
        if ts_range is None:
            return {}
        start, end = ts_range

        if start >= end:
            return {}

        # Fast path: Rust builds the per-timestamp sym_map natively from zero-copy
        # arrow arrays (no Arrow->pylist crossings, no Python build loop). Identical
        # dict shape; falls back to Python if the Rust accessor is absent or errors.
        rs = getattr(self, "_rs_chain", None)
        if rs is not None:
            try:
                sym_map = rs.build_sym_map(start, end, underlying, expiry or "")
            except Exception:
                sym_map = self._build_sym_map_py(start, end, underlying, expiry)
        else:
            sym_map = self._build_sym_map_py(start, end, underlying, expiry)

        # Prefix-shadow filter: attribution is startswith(underlying), so when a
        # DIFFERENT configured label extends this one (NIFTY vs NIFTYNXT50) its
        # rows would leak into this chain — drop them. No-op when no configured
        # label shadows `underlying` (the common case).
        import strategy as _st
        _shadows = [k for k in _st.CFG.get("INDICES", {})
                    if k != underlying and k.startswith(underlying)]
        if _shadows:
            sym_map = {k: v for k, v in sym_map.items()
                       if not any(str(v.get("trading_symbol", k)).startswith(_s) for _s in _shadows)}

        # Workstream B: spread-profile override applied once per (ts, und, expiry)
        # BEFORE caching — covers the Rust and Python builds identically.
        sym_map = self._apply_spread_profile(sym_map, nearest)

        self._tick_cache[cache_key] = sym_map
        self._last_nearest = nearest
        self._last_cache_key = cache_key
        self._last_sym_map = sym_map
        return sym_map



    def _build_sym_map_py(self, start: int, end: int, underlying: str, expiry: str = None) -> dict[str, dict]:
        """Python fallback for the per-timestamp sym_map build (mirrors the Rust
        RsChainData.build_sym_map fast path used by _get_sym_map). Kept exactly
        behavior-identical so the Rust port is validated against it by the golden
        snapshot — do not let the two drift."""
        scan_start, scan_end = start, end
        if scan_start >= scan_end:
            return {}
        # Batch-convert Arrow columns to Python lists (single C++→Python crossing per column)
        _n = scan_end - scan_start
        _sym_list = self._arrow_table.column('trading_symbol').slice(scan_start, _n).to_pylist()
        _strike_list = self._arrow_table.column('strike').slice(scan_start, _n).to_pylist()
        _otype_list = self._arrow_table.column('option_type').slice(scan_start, _n).to_pylist()
        _exp_list = self._arrow_table.column('expiry').slice(scan_start, _n).to_pylist()
        _bid_list = self._arrow_table.column('bid').slice(scan_start, _n).to_pylist()
        _ask_list = self._arrow_table.column('ask').slice(scan_start, _n).to_pylist()
        _close_list = self._arrow_table.column('close').slice(scan_start, _n).to_pylist()
        _vol_list = self._arrow_table.column('volume').slice(scan_start, _n).to_pylist()
        _oi_list = self._arrow_table.column('oi').slice(scan_start, _n).to_pylist()
        _iv_list = self._arrow_table.column('iv').slice(scan_start, _n).to_pylist()
        _delta_list = self._arrow_table.column('delta').slice(scan_start, _n).to_pylist()
        _gamma_list = self._arrow_table.column('gamma').slice(scan_start, _n).to_pylist()
        _theta_list = self._arrow_table.column('theta').slice(scan_start, _n).to_pylist()
        _vega_list = self._arrow_table.column('vega').slice(scan_start, _n).to_pylist()
        _dte_list = self._arrow_table.column('dte').slice(scan_start, _n).to_pylist()
        sym_map: dict[str, dict] = {}
        _exp_filter = expiry  # local for speed
        for _i in range(_n):
            _sym_val = _sym_list[_i]
            if _sym_val is None or not str(_sym_val).startswith(underlying):
                continue
            if _exp_filter and str(_exp_list[_i] or "") != _exp_filter:
                continue
            _sym = str(_sym_val)
            _cv = float(_close_list[_i] or 0)
            _bid = float(_bid_list[_i] or 0)
            _ask = float(_ask_list[_i] or 0)
            _iv = float(_iv_list[_i] or 0)
            # Use composite key when unfiltered to avoid same-symbol different-expiry overwrites
            _map_key = _sym if _exp_filter else f"{_sym}_{_exp_list[_i]}"
            sym_map[_map_key] = {
                "trading_symbol": _sym,
                "strike": int(_strike_list[_i] or 0),
                "option_type": str(_otype_list[_i] or ""),
                "expiry": str(_exp_list[_i] or ""),
                "bid": _bid,
                "ask": _ask,
                "ltp": _cv,
                "close": _cv,
                "volume": int(_vol_list[_i] or 0),
                "oi": int(_oi_list[_i] or 0),
                "iv": _iv * 100.0,
                "delta": float(_delta_list[_i] or 0),
                "gamma": float(_gamma_list[_i] or 0),
                "theta": float(_theta_list[_i] or 0),
                "vega": float(_vega_list[_i] or 0),
                "dte": float(_dte_list[_i] or 0),
            }
        return sym_map

    def _build_rs_chain(self, table):
        """Build a zero-copy Rust RsChainData for one batch's table, or None if the
        Rust accessor is unavailable / the schema is unexpected (-> Python fallback).
        Columns are cast to canonical arrow types (string/float64/int64) once per
        batch so the Rust side is robust to real-vs-synthetic schema differences."""
        if os.environ.get("RUNNER_DISABLE_RS_CHAIN"):
            return None  # escape hatch: force the Python build path (debug/benchmark)
        try:
            import runner_rs
            if not hasattr(runner_rs, "RsChainData"):
                return None
            import pyarrow as pa
            import pyarrow.compute as pc

            def _arr(name, typ):
                col = pc.cast(table.column(name), typ)  # ChunkedArray (cast is ~no-op when already typ)
                if col.num_chunks == 1:
                    return col.chunk(0)
                return pa.concat_arrays(col.chunks)

            f64, i64, s = pa.float64(), pa.int64(), pa.string()
            rs = runner_rs.RsChainData(
                _arr("trading_symbol", s), _arr("option_type", s), _arr("expiry", s),
                _arr("strike", f64), _arr("bid", f64), _arr("ask", f64), _arr("close", f64),
                _arr("iv", f64), _arr("delta", f64), _arr("gamma", f64), _arr("theta", f64),
                _arr("vega", f64), _arr("dte", f64),
                _arr("volume", i64), _arr("oi", i64),
            )
            # Indices from _day_local_index are absolute into the table; row counts must match.
            if rs.num_rows() != table.num_rows:
                return None
            return rs
        except Exception:
            return None

    def get_chain(self, spot: float, ts: datetime, underlying: str = "NIFTY") -> dict | None:
        """Return option chain dict from real parquet data for the given underlying."""
        if not self._active:
            return None

        nearest = self._nearest_ts(ts)
        if nearest is None:
            return None
        sym_map = self._get_sym_map(nearest, underlying)
        if not sym_map:
            return None

        # Build chain in same shape as generate_chain()
        # When same strike+otype appears for multiple expiries (synthetic data),
        # prefer the row whose expiry is nearest to the current date.
        expiries: set[str] = set()
        for row in sym_map.values():
            expiries.add(str(row["expiry"]))
        sorted_expiries = sorted(expiries)
        nearest_expiry = sorted_expiries[0] if sorted_expiries else ""

        strikes: dict = {}
        for sym, row in sym_map.items():
            if nearest_expiry and row.get("expiry", "") != nearest_expiry:
                continue
            sk = str(row["strike"])
            if sk not in strikes:
                strikes[sk] = {}
            ot = row["option_type"]
            strikes[sk][ot] = {
                "bid": row["bid"],
                "ask": row["ask"],
                "ltp": row["ltp"],
                "volume": row["volume"],
                "oi": row["oi"],
                "iv": row["iv"],
                "greeks": {
                    "delta": row["delta"],
                    "gamma": row["gamma"],
                    "theta": row["theta"],
                    "vega": row["vega"],
                    "iv": row["iv"],
                },
                "trading_symbol": row.get("trading_symbol", sym),
                "expiry": row["expiry"],
                "dte": row["dte"],
            }

        sorted_expiries = sorted(expiries)
        return {
            "strikes": strikes,
            "_expiry": sorted_expiries[0] if sorted_expiries else "",
            "_spot": spot,
            "_timestamp": ts.isoformat(),
            "expiry_dates": sorted_expiries,
        }

    def get_expiries(self, ts: datetime, underlying: str = "NIFTY") -> list[str]:
        """Return active expiry dates at the given timestamp."""
        if not self._active:
            return []
        nearest = self._nearest_ts(ts)
        if nearest is None:
            return []
        sym_map = self._get_sym_map(nearest, underlying)
        expiries: set[str] = set()
        for row in sym_map.values():
            expiries.add(str(row["expiry"]))
        return sorted(expiries)

    def get_quote(self, symbol: str, ts: datetime | None = None) -> dict | None:
        """Return quote dict for a specific trading symbol."""
        if not self._active:
            return None
        if ts is None:
            ts = get_virtual_dt()
        nearest = self._nearest_ts(ts)
        if nearest is None:
            return None
        # Direct Arrow table query for the symbol
        if self._arrow_table is None:
            return None
        ts_range = self._day_local_index.get(nearest)
        if ts_range is None:
            return None
        start, end = ts_range
        # Scan timestamp window for matching symbol
        _sym_arr = self._arrow_table.column('trading_symbol').slice(start, end - start)
        for _i in range(len(_sym_arr)):
            _s = _sym_arr[_i].as_py()
            if _s is not None and str(_s) == symbol:
                _abs_i = start + _i
                _iv_pct = float(self._arrow_table.column('iv')[_abs_i].as_py() or 0) * 100.0
                return {
                    "bid_price": float(self._arrow_table.column('bid')[_abs_i].as_py() or 0),
                    "offer_price": float(self._arrow_table.column('ask')[_abs_i].as_py() or 0),
                    "last_price": float(self._arrow_table.column('close')[_abs_i].as_py() or 0),
                    "volume": int(self._arrow_table.column('volume')[_abs_i].as_py() or 0),
                    "open_interest": int(self._arrow_table.column('oi')[_abs_i].as_py() or 0),
                    "implied_volatility": _iv_pct,
                    "bid": float(self._arrow_table.column('bid')[_abs_i].as_py() or 0),
                    "ask": float(self._arrow_table.column('ask')[_abs_i].as_py() or 0),
                    "ltp": float(self._arrow_table.column('close')[_abs_i].as_py() or 0),
                    "iv": _iv_pct,
                    "delta": float(self._arrow_table.column('delta')[_abs_i].as_py() or 0),
                    "gamma": float(self._arrow_table.column('gamma')[_abs_i].as_py() or 0),
                    "theta": float(self._arrow_table.column('theta')[_abs_i].as_py() or 0),
                    "vega": float(self._arrow_table.column('vega')[_abs_i].as_py() or 0),
                }
        return None

    def get_chain_for_expiry(self, spot: float, ts: datetime,
                              specific_expiry: str,
                              underlying: str = "NIFTY") -> dict | None:
        """Generate chain for a specific expiry (used for back-month lookups)."""
        if not self._active:
            return None

        nearest = self._nearest_ts(ts)
        if nearest is None:
            return None
        sym_map = self._get_sym_map(nearest, underlying, expiry=specific_expiry)
        if not sym_map:
            return None

        strikes: dict = {}
        for sym, row in sym_map.items():
            # Already filtered by expiry in _get_sym_map, but double-check
            if row["expiry"] != specific_expiry:
                continue
            sk = str(row["strike"])
            if sk not in strikes:
                strikes[sk] = {}
            ot = row["option_type"]
            strikes[sk][ot] = {
                "bid": row["bid"],
                "ask": row["ask"],
                "ltp": row["ltp"],
                "volume": row["volume"],
                "oi": row["oi"],
                "iv": row["iv"],
                "greeks": {
                    "delta": row["delta"],
                    "gamma": row["gamma"],
                    "theta": row["theta"],
                    "vega": row["vega"],
                    "iv": row["iv"],
                },
                "trading_symbol": row.get("trading_symbol", sym),
                "expiry": row["expiry"],
                "dte": row["dte"],
            }

        return {
            "strikes": strikes,
            "_expiry": specific_expiry,
            "_spot": spot,
            "_timestamp": ts.isoformat(),
        }

    def get_bid_ask(self, spot: float, ts: datetime, underlying: str = "NIFTY",
                    rv_val: float = 0.0) -> dict[str, dict] | None:
        """Build bid_ask dict directly from sym_map — skips intermediate chain dict.

        Returns {symbol: {bid, ask, ltp, iv, rv}} or None if no data.
        Used for the hot path; keep get_chain() for diagnostics/debug.
        """
        if not self._active:
            return None
        nearest = self._nearest_ts(ts)
        if nearest is None:
            return None
        chain = self.get_chain(spot, ts, underlying)
        nearest_expiry = chain.get("_expiry") if chain else None
        sym_map = self._get_sym_map(nearest, underlying, expiry=nearest_expiry)
        if not sym_map:
            return None
        bid_ask: dict[str, dict] = {}
        for sym, row in sym_map.items():
            real_sym = row.get("trading_symbol", sym.split("_")[0])
            bid_ask[real_sym] = {
                "bid": row["bid"],
                "ask": row["ask"],
                "ltp": row["ltp"],
                "iv": row["iv"],
                "rv": rv_val,
            }
        return bid_ask


_expiry_parsed_cache = {}

def _pd(e: str) -> datetime:
    if e in _expiry_parsed_cache:
        return _expiry_parsed_cache[e]
    from datetime import datetime
    try:
        if len(e) == 6 and e.isdigit(): res = datetime.strptime(e, "%y%m%d")
        elif len(e) == 7: res = datetime.strptime(e, "%d%b%y")
        elif len(e) == 10 and e.count('-') == 2: res = datetime.strptime(e, "%Y-%m-%d")
        elif len(e) == 5 and e[2:].isalpha(): res = datetime.strptime(e, "%y%b").replace(day=28)
        elif len(e) == 5:
            y = int(e[:2])
            m_char = e[2].upper()
            d = int(e[3:])
            m_map = {'1':1,'2':2,'3':3,'4':4,'5':5,'6':6,'7':7,'8':8,'9':9,'O':10,'N':11,'D':12}
            m = m_map.get(m_char, 1)
            res = datetime(2000 + y, m, d)
        else:
            res = datetime.min
    except:
        res = datetime.min
    _expiry_parsed_cache[e] = res
    return res

def _parse_strike_from_symbol(symbol: str) -> float:
    import re
    MONTHS = r'(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)'
    
    # Pattern 1b: Monthly option MMMYYSTRIKE (e.g., NIFTYJUN2624500CE)
    m = re.match(r'^[A-Z\s\-]+' + MONTHS + r'\d{2}(\d+)(?:CE|PE)$', symbol)
    if m:
        return float(m.group(1))

    # Pattern 1c: Original Monthly option (fallback)
    m = re.match(r'^[A-Z\s\-]+\d{2}(' + MONTHS + r')(\d+)(?:CE|PE)$', symbol)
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
        # Try 6-digit date next (YYMMDD)
        if len(digs) > 6:
            d6 = digs[:6]
            try:
                y = int(d6[:2])
                m_val = int(d6[2:4])
                d = int(d6[4:])
                strike = float(digs[6:])
                if 1 <= m_val <= 12 and 1 <= d <= 31 and strike >= 50.0:
                    return strike
            except ValueError:
                pass
                
    # Fallback: simple trailing digits before CE/PE
    m = re.search(r"(\d+)(?:CE|PE)$", symbol)
    if m:
        return float(m.group(1))
    return 0.0


__all__ = [n for n in dir() if not n.startswith('__')]
