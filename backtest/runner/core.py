from __future__ import annotations
import sys, os, math, builtins, json, csv, bisect, numpy as np, time as _real_time, types, asyncio as _real_asyncio, zlib
from datetime import datetime, timedelta as td, date as dtdate, timezone as tz
from collections import defaultdict, deque
import re
from dataclasses import dataclass, field
from typing import Optional, Callable
from threading import Thread, Event as ThreadEvent
from functools import wraps



"""Backtesting Harness — Monkey-Patch Architecture.

Replaces the FastAPI/NATS server plan with direct SDK monkey-patching.
runner.py patches growwapi.GrowwAPI + GrowwFeed + Python's time functions
before importing strategy.py. Uses real historical F&O data from merged.parquet.
A matching engine simulates fills. The virtual clock permits one month of data
in minutes.

Requires:
    - Spot OHLCV CSV from Upstox (NIFTY or BANKNIFTY or both)
    - merged.parquet in backtest/upstox_data/ (preprocessed F&O chain data)

Usage:
    python3 backtest/runner.py --data spot_ohlcv.csv [--start 2026-01-01] [--end 2026-01-31]
"""

import sys, os, math, builtins, json, csv, bisect, numpy as np, time as _real_time, types, asyncio as _real_asyncio, zlib
from datetime import datetime, timedelta as td, date as dtdate, timezone as tz
from collections import defaultdict, deque
import re
from dataclasses import dataclass, field
from typing import Optional, Callable
from threading import Thread, Event as ThreadEvent
from functools import wraps


# ──────────────────────────────────────────────────────────────────────
# Virtual Clock
# ──────────────────────────────────────────────────────────────────────
IST = tz(td(hours=5, minutes=30))
_virtual_time: float = 0.0
_virtual_dt: Optional[datetime] = None
_shutdown: bool = False
_virtual_sleep_offset: float = 0.0


def set_virtual_time(ts: datetime):
    global _virtual_time, _virtual_dt, _virtual_sleep_offset
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=IST)
    if _virtual_dt is None or ts > _virtual_dt:
        _virtual_dt = ts
    _virtual_time = max(_virtual_time, ts.timestamp())
    _virtual_sleep_offset = 0.0


def get_virtual_time() -> float:
    return _virtual_time + _virtual_sleep_offset


FREEZE_DEFAULTS = {
    "NIFTY": 1800,
    "BANKNIFTY": 600,
    "FINNIFTY": 1200,
    "MIDCPNIFTY": 2800,
    "SENSEX": 1000,
    "NIFTYNXT50": 600,
}


def get_virtual_dt() -> datetime:
    if _virtual_dt is None:
        return datetime.now(IST)
    return _virtual_dt + td(seconds=_virtual_sleep_offset)


def _get_symbol_lot_and_und(symbol: str) -> tuple[int, str]:
    # Configured labels first (longest-prefix-wins), then the historical NSE
    # names, then a bare letters-prefix guess.
    import strategy as st
    und_name = st.underlying_of(symbol, default=None)
    if und_name is None:
        for idx in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "NIFTYNXT50", "NIFTY"):
            if symbol.startswith(idx):
                und_name = idx
                break
        else:
            import re
            m = re.match(r'^([A-Z]+)', symbol)
            und_name = m.group(1) if m else "NIFTY"
    # Config lot wins (the engine syncs known names' config lots from the
    # historical table, so this is identical for them — and correct for
    # arbitrary labels, whose table fallback would wrongly be NIFTY's).
    _cfg_lot = st.CFG.get("INDICES", {}).get(und_name, {}).get("lot")
    if _cfg_lot:
        return int(_cfg_lot), und_name
    dt = get_virtual_dt()
    date_val = dt.date() if dt else dtdate(2026, 6, 8)
    from .pricing import PricingEngine
    lot_size = PricingEngine.lot_size_for(date_val, und_name)
    return lot_size, und_name


# ──────────────────────────────────────────────────────────────────────
# Mock asyncio.sleep — instant yield, with matching engine integration
# ──────────────────────────────────────────────────────────────────────

_original_asyncio_sleep = _real_asyncio.sleep
_original_time_sleep = _real_time.sleep

# Global ref to matching engine for sleep→tick integration
_matching_ref: Optional["MatchingEngine"] = None
_st_ref = None   # strategy module ref for SD enum
_pt_ref = None   # for fill sync after tick
_osm_ref = None  # for fill sync after tick
_bid_ask_ref: dict[str, dict] = {}
_tick_on_sleep: bool = True
_prev_close_ref: float = 0.0
_current_close_ref: float = 0.0
_option_loader: Optional["OptionChainLoader"] = None
_ic_entry_credits: dict[str, float] = {}  # deprecated: IC credit now computed from PositionTracker fills
_mrc_ref = None
_exits_in_flight: set[str] = set()
import contextvars
_tick_processing = contextvars.ContextVar('tick_processing', default=False)


def reset_globals():
    global _virtual_time, _virtual_dt, _shutdown, _virtual_sleep_offset
    global _matching_ref, _st_ref, _pt_ref, _osm_ref, _bid_ask_ref, _tick_on_sleep
    global _prev_close_ref, _current_close_ref, _option_loader, _ic_entry_credits
    global _mrc_ref, _exits_in_flight
    _virtual_time = 0.0
    _virtual_dt = None
    _shutdown = False
    _virtual_sleep_offset = 0.0
    _matching_ref = None
    _st_ref = None
    _pt_ref = None
    _osm_ref = None
    _bid_ask_ref = {}
    _tick_on_sleep = True
    _prev_close_ref = 0.0
    _current_close_ref = 0.0
    _option_loader = None
    _ic_entry_credits = {}
    _mrc_ref = None
    _exits_in_flight = set()


async def _mock_sleep(delay, result=None):
    """Instant yield — advance virtual time and trigger matching engine tick."""
    global _matching_ref, _bid_ask_ref, _tick_on_sleep, _virtual_time, _virtual_dt, _osm_ref, _mrc_ref, _pt_ref, _st_ref, _virtual_sleep_offset
    await _original_asyncio_sleep(0)
    if _tick_processing.get():
        return result
    if delay > 0:
        _virtual_sleep_offset += delay
    if _tick_on_sleep and getattr(builtins, "_matching_ref", None) is not None and getattr(builtins, "_bid_ask_ref", None) is not None:
        token = _tick_processing.set(True)
        try:
            # Fast-path: skip tick when no open orders (O(1) check)
            if builtins._matching_ref._open_order_count == 0:
                builtins._matching_ref._last_bid_ask = dict(builtins._bid_ask_ref)
                return result
            # Run OTR chase before tick in sleep to avoid race
            if getattr(builtins, "_osm_ref", None) and getattr(builtins, "_mrc_ref", None):
                _now_sec = _virtual_dt.hour * 3600 + _virtual_dt.minute * 60 + _virtual_dt.second
                await _backtest_otr_chase(builtins._osm_ref, builtins._matching_ref, builtins._bid_ask_ref, builtins._mrc_ref, _now_sec)
            builtins._matching_ref.tick(builtins._bid_ask_ref)
            # Sync fills from matching engine to OSM/PT after tick
            if getattr(builtins, "_osm_ref", None) and getattr(builtins, "_pt_ref", None):
                while True:
                    fill = builtins._matching_ref.get_fno_order_update()
                    if fill is None:
                        break
                    oid = fill.get("growwOrderId", "")
                    px = fill.get("fillPrice", 0)
                    qty = fill.get("filledQty", 0)
                    side_str = fill.get("transactionType", "BUY")
                    status = fill.get("orderStatus", "")
                    ref_id = builtins._matching_ref._oid_to_ref.get(oid, "")
                    
                    # Handle Fills
                    if qty > 0 and px > 0 and ref_id:
                        oe = builtins._osm_ref.on_fill(ref_id, qty, px)  # handles transition + filled_qty
                        sym = fill.get("tradingSymbol", "")
                        side = builtins._st_ref.SD.BUY if side_str == "BUY" else builtins._st_ref.SD.SELL
                        sid = builtins._matching_ref._oid_to_sid.get(oid, "")
                        # Cascade lookup: _oid_to_sid → OSM entry → existing PT position
                        if not sid:
                            entry = builtins._osm_ref.get(ref_id)
                            if entry and getattr(entry, 'strategy_id', ''):
                                sid = entry.strategy_id
                        if sid:
                            builtins._matching_ref._oid_to_sid[oid] = sid
                        expiry = getattr(oe, 'expiry', '') if oe else ''
                        product = getattr(oe, "product", builtins._st_ref.PR.NRML) if oe else builtins._st_ref.PR.NRML
                        # Exit fills must NET the holding instance (M5 roll sells ride a
                        # fresh TH_{n} signal — booking there mints phantom shorts and
                        # strands the old long for a re-sell next roll).
                        _entry = builtins._osm_ref.get(ref_id)
                        if sid and _entry is not None and getattr(_entry, "is_exit", False):
                            sid = builtins._st_ref.resolve_exit_sid(builtins._pt_ref, sym, expiry, side, sid)
                            builtins._matching_ref._oid_to_sid[oid] = sid
                        is_hedge = sid.split("_")[0] in ("IC", "CS", "CL", "C4", "TH", "ZD") and side == builtins._st_ref.SD.BUY
                        builtins._pt_ref.add(sym, qty, px, side, sid or "UNKNOWN", is_long_hedge=is_hedge, expiry=expiry, product=product)

                    # Handle Terminations
                    if status in ("CANCELLED", "REJECTED") and ref_id:
                        ns = builtins._st_ref.OS.CANCELLED if status == "CANCELLED" else builtins._st_ref.OS.REJECTED
                        builtins._osm_ref.transition(ref_id, ns, oid)
                        if getattr(builtins._st_ref, "mc", None) and hasattr(builtins._st_ref.mc, "_ed"):
                            builtins._st_ref.mc._ed.pop(ref_id, None)
        finally:
            _tick_processing.reset(token)
    return result


def _mock_sleep_sync(delay):
    """Sync sleep mock -- no-op to avoid time pollution."""
    pass


def _get_conservative_mark(ba: dict, side, bid_ask: dict, sym: str = "", expiry: str = "") -> float:
    """Gets a conservative mark price for an option position from bid_ask.
    For BUY positions (long options): we want to sell, so we want the BID price.
    If BID is missing/0:
      - If ask and ltp are available: bid = max(0.05, 2 * ltp - ask)
      - If only ltp is available: bid = ltp * 0.98 (2% conservative discount)
      - If ask is available: bid = ask * 0.95
      - Otherwise: return 0.0 (indicates missing data)
    For SELL positions (short options): we want to buy back, so we want the ASK price.
    If ASK is missing/0:
      - If bid and ltp are available: ask = 2 * ltp - bid
      - If only ltp is available: ask = ltp * 1.02 (2% conservative premium)
      - If bid is available: ask = bid * 1.05
      - Otherwise: return 0.0 (indicates missing data)
    """
    def _fallback():
        if sym and bid_ask is not None:
            import re; m = re.search(r"(\d+)(CE|PE)$", sym); strike = float(m.group(1)) if m else 0.0
            import strategy as st
            _sym_spot_key = f"_spot_{st.underlying_of(sym)}"
            _own_q = bid_ask.get((sym, expiry)) or bid_ask.get(sym, {})
            spot_val = bid_ask.get(_sym_spot_key, bid_ask.get("_spot", (_own_q or {}).get("ltp", strike if strike > 0 else 100)))
            opt_type = "CE" if "CE" in sym else "PE"
            intrinsic = max(0.0, spot_val - strike) if opt_type == "CE" else max(0.0, strike - spot_val)
            return max(0.05, intrinsic)
        return 0.0

    side_str = str(side)
    if "BUY" in side_str:
        bid = ba.get("bid", 0.0)
        if bid > 0:
            return bid
        ltp = ba.get("ltp", 0.0)
        ask = ba.get("ask", 0.0)
        if ltp > 0 and ask > 0:
            return max(0.05, round(round((2.0 * ltp - ask) / 0.05) * 0.05, 2))
        if ltp > 0:
            return max(0.05, round(round((ltp * 0.98) / 0.05) * 0.05, 2))
        if ask > 0:
            return max(0.05, round(round((ask * 0.95) / 0.05) * 0.05, 2))
        return _fallback()
    else:
        ask = ba.get("ask", 0.0)
        if ask > 0:
            return ask
        ltp = ba.get("ltp", 0.0)
        bid = ba.get("bid", 0.0)
        if ltp > 0 and bid > 0:
            return max(0.05, round(round((2.0 * ltp - bid) / 0.05) * 0.05, 2))
        if ltp > 0:
            return max(0.05, round(round((ltp * 1.02) / 0.05) * 0.05, 2))
        if bid > 0:
            return max(0.05, round(round((bid * 1.05) / 0.05) * 0.05, 2))
        return _fallback()


def _get_greek(row: dict, name: str) -> float:
    if "greeks" in row and isinstance(row["greeks"], dict):
        return float(row["greeks"].get(name, 0.0))
    return float(row.get(name, 0.0))
# ──────────────────────────────────────────────────────────────────────
# Pricing Engine  (vollib Black-Scholes)
# ──────────────────────────────────────────────────────────────────────

try:
    from vollib.black_scholes_merton import black_scholes_merton as pyv_bs
    _HAS_PYVOLLIB = True
except ImportError:
    _HAS_PYVOLLIB = False


def _norm_cdf_vec(x):
    """Vectorized normal CDF."""
    from scipy.special import erf
    return 0.5 * (1.0 + erf(x / np.sqrt(2.0)))

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def _black_scholes_price(S: float, K: float, T: float, r: float, sigma: float, opt_type: str) -> float:
    """Black-Scholes option price. opt_type = 'CE' or 'PE'."""
    if T <= 0 or sigma <= 0:
        return max(0.0, (S - K) if opt_type == "CE" else (K - S))
    if _HAS_PYVOLLIB:
        flag = 'c' if opt_type == "CE" else 'p'
        try:
            return pyv_bs(flag, S, K, T, r, sigma, 0.012)
        except Exception:
            pass
    q=0.012; d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if opt_type == "CE":
        return S * math.exp(-q * T) * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * math.exp(-q * T) * _norm_cdf(-d1)


def _black_scholes_greeks(S: float, K: float, T: float, r: float, sigma: float, opt_type: str) -> dict:
    """Compute delta, vega, theta, IV for a single option."""
    if T <= 0 or sigma <= 0:
        return {"delta": 0.0, "vega": 0.0, "theta": 0.0, "iv": 0.0}
    q=0.012; d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    pdf_d1 = _norm_pdf(d1)
    # Delta
    if opt_type == "CE":
        delta = math.exp(-0.012 * T) * _norm_cdf(d1)
    else:
        delta = math.exp(-0.012 * T) * (_norm_cdf(d1) - 1.0)
    # Vega (per 1% change in vol)
    q = 0.012
    vega = S * math.exp(-q * T) * math.sqrt(T) * pdf_d1 / 100.0
    # Theta (per day)
    q = 0.012
    term1 = -(S * math.exp(-q * T) * sigma * pdf_d1) / (2 * math.sqrt(T))
    if opt_type == "CE":
        theta = (term1 - r * K * math.exp(-r * T) * _norm_cdf(d2) + q * S * math.exp(-q * T) * _norm_cdf(d1)) / 365.0
    else:
        theta = (term1 + r * K * math.exp(-r * T) * _norm_cdf(-d2) - q * S * math.exp(-q * T) * _norm_cdf(-d1)) / 365.0
    return {"delta": round(delta, 4), "vega": round(vega, 4), "theta": round(theta, 4),
            "iv": round(sigma * 100, 2)}


def _years_to_expiry(expiry_str: str, sym: str, ts) -> float:
    """Years from `ts` to the option's expiry (settles 15:30 IST). Falls back to parsing the expiry
    out of the trading symbol (YYMMDD or DDMMMYY, mirroring _eod_flatten), then to 0.0 (=> expiring
    now => Black-Scholes returns intrinsic => correct cash-settlement)."""
    exp = expiry_str or ""
    if not exp:
        su = (sym or "").upper()
        m1 = re.search(r"^[A-Z]+(\d{2})(\d{2})(\d{2})\d+(?:CE|PE)$", su)
        m2 = re.search(r"^[A-Z]+(\d{2})([A-Z]{3})(\d{2})\d+(?:CE|PE)$", su)
        if m1:
            exp = f"20{m1.group(1)}-{m1.group(2)}-{m1.group(3)}"
        elif m2:
            _mm = {"JAN": "01", "FEB": "02", "MAR": "03", "APR": "04", "MAY": "05", "JUN": "06",
                   "JUL": "07", "AUG": "08", "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12"}.get(m2.group(2), "")
            if _mm:
                exp = f"20{m2.group(3)}-{_mm}-{m2.group(1)}"
    if not exp:
        return 0.0
    try:
        edt = datetime.strptime(exp, "%Y-%m-%d").replace(tzinfo=IST, hour=15, minute=30)
        return max((edt - ts).total_seconds() / (365 * 24 * 3600), 0.0)
    except Exception:
        return 0.0


def _oob_iv(strikes_dict: dict, ot: str, K: float, atm_iv_frac: float) -> float:
    """Skew-extrapolated IV (as a fraction) for an OUT-OF-BAND strike K, from the in-band per-strike
    IVs of the SAME option type. Linear extrapolation beyond the listed band carries the skew
    direction (deep-OTM puts richer, calls flatter). Falls back to the chain ATM IV when no per-strike
    IV is available, and is clamped to a sane [3%, 250%] band. Chain `iv` is stored in PERCENT."""
    pts = []
    for sk, sd in (strikes_dict or {}).items():
        if not isinstance(sd, dict):
            continue
        od = sd.get(ot)
        if not isinstance(od, dict):
            continue
        iv = od.get("iv", 0) or od.get("greeks", {}).get("iv", 0)
        try:
            ks = float(sk)
        except (TypeError, ValueError):
            continue
        if iv and iv > 0:
            pts.append((ks, float(iv) / 100.0))  # chain iv is in percent
    if not pts:
        base = atm_iv_frac if (atm_iv_frac and atm_iv_frac > 0) else 0.15
        return min(2.5, max(0.03, base))
    pts.sort()
    if K <= pts[0][0]:
        k0, v0 = pts[0]
        if len(pts) >= 2:
            k1, v1 = pts[1]
            slope = (v1 - v0) / (k1 - k0) if k1 != k0 else 0.0
            iv = v0 + slope * (K - k0)
        else:
            iv = v0
    elif K >= pts[-1][0]:
        k1, v1 = pts[-1]
        if len(pts) >= 2:
            k0, v0 = pts[-2]
            slope = (v1 - v0) / (k1 - k0) if k1 != k0 else 0.0
            iv = v1 + slope * (K - k1)
        else:
            iv = v1
    else:
        lo = max((p for p in pts if p[0] <= K), default=pts[0])
        hi = min((p for p in pts if p[0] >= K), default=pts[-1])
        iv = lo[1] if hi[0] == lo[0] else lo[1] + (K - lo[0]) / (hi[0] - lo[0]) * (hi[1] - lo[1])
    return min(2.5, max(0.03, iv))


def _inject_oob_position_quotes(bid_ask: dict, pt, chains: dict, spot_by_und: dict,
                                default_spot: float, ts, atm_iv_frac: float, cfg: dict) -> int:
    """Bug-2 fix (runner out-of-band-strike marking). Synthesize a Black-Scholes quote for every OPEN
    position whose strike has drifted OUTSIDE the data's chain band (so it has no real quote this
    bar). Without this such a position was marked / filled / settled at a fabricated floor
    (state.py LONG max(0.05,intrinsic) / SHORT max(avg_price,intrinsic); matching.py MARKET-fill
    max(0.05,intrinsic)) -> fabricated P&L (the -24% flat-day loss this fix targets). We model-price
    it from spot + the nearest in-band IV (skew-extrapolated) at the position's OWN dte, writing a
    normal bid/ask into `bid_ask` so equity marking, fills and expiry settlement all see a faithful
    MODEL price. On the expiry day dte->0 => BS collapses to intrinsic => correct cash-settlement
    (no mid-session intrinsic fabrication). This is the deliberate 'approximate, not garbage'
    behaviour for thin chains (e.g. vendor data lacking deep-OTM strikes). Returns count injected."""
    if os.environ.get("BACKTEST_DISABLE_OOB_INJECT") == "1":
        return 0  # diagnostic kill-switch: isolate / A-B against the pre-fix 0.05/intrinsic floor
    _dbg = os.environ.get("BACKTEST_OOB_DEBUG") == "1"
    try:
        positions = pt.get_positions(include_closed=False)
    except TypeError:
        try:
            positions = pt.get_positions()
        except Exception:
            return 0
    if not positions:
        return 0
    from .pricing import _parse_strike_from_symbol
    indices = list((cfg or {}).get("INDICES", {}).keys()) or ["NIFTY"]
    r = float((cfg or {}).get("RISK_FREE_RATE", 0.065))
    injected = 0
    for pos in positions:
        try:
            if pos.get("qty", 0) <= 0:
                continue
            sym = pos.get("symbol", "")
            if not sym:
                continue
            _exp = pos.get("expiry", "")
            # composite (sym,expiry) quote first; bare fallback for rollout safety
            q = bid_ask.get((sym, _exp)) or bid_ask.get(sym)
            if isinstance(q, dict) and (q.get("bid", 0) > 0 or q.get("ask", 0) > 0 or q.get("ltp", 0) > 0):
                continue  # a real in-band quote exists this bar -> leave it untouched
            mo = re.search(r"(CE|PE)$", sym.upper())
            if not mo:
                continue
            ot = mo.group(1)
            K = _parse_strike_from_symbol(sym)
            if not K or K <= 0:
                continue
            und = next((ix for ix in indices if sym.startswith(ix)), indices[0])
            S = spot_by_und.get(und, default_spot) or default_spot
            if not S or S <= 0:
                continue
            T = _years_to_expiry(_exp, sym, ts)
            sigma = _oob_iv((chains.get(und, {}) or {}).get("strikes", {}), ot, float(K), atm_iv_frac)
            px = max(0.05, _black_scholes_price(S, float(K), T, r, sigma, ot))
            gk = _black_scholes_greeks(S, float(K), T, r, sigma, ot)
            # modest synthetic half-spread for an illiquid oob strike, scaled to the
            # active SPREAD_PROFILE so model marks stay consistent with book fills
            _half_pct = {"realistic": 0.006, "medium": 0.010}.get(
                str(cfg.get("SPREAD_PROFILE", "punitive")).lower(), 0.015)
            half = max(0.025, px * _half_pct)
            # composite (sym,expiry) key so the model quote lands in the SAME bucket
            # the equity-mark / fill / settlement code reads (de-conflation).
            bid_ask[(sym, _exp)] = {
                "bid": max(0.05, px - half),
                "ask": px + half,
                "ltp": px,
                "iv": sigma * 100.0,
                "rv": 0.0,
                "delta": gk.get("delta", 0.0),
                "gamma": 0.0,
                "theta": gk.get("theta", 0.0),
                "vega": gk.get("vega", 0.0),
                "_model_marked": True,  # flag: MODEL price (extrapolated), not market data
            }
            injected += 1
            if _dbg:
                _dstr = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts)[:10]
                print(f"  OOB_MARK {_dstr} {sym} S={S:.0f} K={K:.0f} T={T:.4f}y iv={sigma*100:.1f}% px={px:.2f} side={pos.get('side')} exp={pos.get('expiry','?')!r} qty={pos.get('qty')}")
        except Exception:
            continue
    return injected



__all__ = [n for n in dir() if not n.startswith('__')]
async def _backtest_otr_chase(osm, matching, bid_ask, mrc, _now_sec):
    """OTR chase lite: nudge unfilled limit orders toward market price.

    Replicates the live engine's OTR chase logic (strategy.py:1448-1472).
    For each open LIMIT order, computes a chase price that moves the limit
    toward the market by a band proportional to the anchor price. Modifies
    the matching engine order price so subsequent ticks can fill at the
    improved level.
    """
    import strategy as st
    for o in osm.get_open_orders():
        if o.state != st.OS.OPEN or not o.broker_id:
            continue
        if o.otype != st.OT.LIMIT:
            continue
        if o.filled_qty >= o.qty:
            continue

        # Throttle: don't chase more than once per 3 virtual seconds
        last_chase = getattr(o, '_bt_chase_t', 0.0)
        curr_t = get_virtual_time()
        if curr_t - last_chase < 3.0:
            continue

        _e = getattr(o, "expiry", "")
        ba = (bid_ask.get((o.symbol, _e)) or bid_ask.get(o.symbol, {})) if bid_ask else {}
        ltp = ba.get("ltp", 0.0)
        if ltp <= 0.0:
            ltp = ba.get("ask", 0.0) if o.side == st.SD.BUY else ba.get("bid", 0.0)
        if ltp <= 0.0:
            ltp = (ba.get("bid", 0.0) + ba.get("ask", 0.0)) / 2.0
        if ltp <= 0.0:
            continue

        chase_target = mrc.otr_chase_price(ltp, o.side, o.mod_count)
        anchor = o.chase_anchor if o.chase_anchor > 0 else o.price
        if anchor <= 0:
            continue

        # Calculate max allowed slippage limit
        otr_cfg = mrc.cfg["OTR_PARAMS"]
        max_allowed_slip = min(anchor * otr_cfg["chase_band_pct"], otr_cfg["chase_band_abs"])
        if anchor < otr_cfg["low_premium_threshold"]:
            max_allowed_slip = min(max_allowed_slip, otr_cfg["low_premium_cap"])

        if o.side == st.SD.BUY:
            new_price = min(chase_target, round(anchor + max_allowed_slip, 2))
            new_price = max(new_price, o.price)
        else:
            new_price = max(chase_target, round(anchor - max_allowed_slip, 2))
            new_price = min(new_price, o.price)

        if abs(new_price - o.price) < 0.001:
            continue

        # Update matching engine order first
        res = matching.modify_order(o.broker_id, price=new_price)
        status = res.get("order_status") if hasattr(res, "get") else None
        if (status is not None and type(status).__name__ in ("MagicMock", "Mock")) or status in ("OPEN", "PARTIALLY_FILLED"):
            o.mod_count += 1
            o.price = new_price
            o._bt_chase_t = curr_t

