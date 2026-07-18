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

def underlying_of(symbol, cfg=None, default="NIFTY"):
    """Resolve a trading symbol to its configured underlying label.

    Longest-prefix-wins over CFG['INDICES'] keys so a label that is a prefix of
    another (NIFTY vs NIFTYNXT50) never claims the longer label's symbols.
    Returns `default` when no configured label matches (pass default=None to
    detect a miss).
    """
    if cfg is None:
        import strategy as _st
        cfg = getattr(_st, "CFG", {})
    sym = str(symbol or "")
    indices = cfg.get("INDICES", {}) if isinstance(cfg, dict) else {}
    for ix in sorted(indices, key=len, reverse=True):
        if ix and sym.startswith(ix):
            return ix
    return default


# (get_lot lives in strategy/config.py — a truncated dead copy that used to sit
# here was removed; the wildcard import below is what actually provides it.)

from .config import *
from .types import *
from .models import *

class OSM:
    def __init__(s,cfg,adapter):
        s.cfg=cfg;s.ada=adapter;s._od:dict[str,OE]={};s._ni=defaultdict(lambda:1);s._rid_seq=0;s._lk=threading.RLock()
        # ref_ids of NON-terminal orders. get_open_orders() iterates this set instead of
        # all of _od, which otherwise grows unboundedly (archive_old_orders only prunes
        # after 24h of *real* monotonic time, which never elapses in a backtest) and made
        # the per-tick get_open_orders() calls O(all-orders-ever) -> quadratic backtests.
        s._open_rids:set[str]=set()
    def gen_ref_id(s,strategy_prefix,in_,leg_num,twap_slice,side):
        d=datetime.now(IST).strftime("%d%m%y");pref=strategy_prefix[:2].upper();sd="B" if side==SD.BUY else "S"
        with s._lk:s._rid_seq=(s._rid_seq+1)%1000;seq=s._rid_seq
        return f"{pref}{in_:02d}{d}L{leg_num}T{twap_slice}{sd}{seq:03d}"
    def gen_group_id(s,strategy_id):
        # Deterministic counter (no wall clock) so backtests replay identically.
        with s._lk:
            if not hasattr(s,"_gid_seq"):s._gid_seq=0
            s._gid_seq=(s._gid_seq+1)%100000;seq=s._gid_seq
        return f"G{strategy_id}_{seq:05d}"
    @staticmethod
    def parse_ref_id(ref_id):
        m=re.match(r"([A-Z0-9]{1,2})(\d{2})(\d{6})L(\d+)T(\d+)([BS])(\d{3})?",ref_id)
        if not m:return{}
        return{"strategy_prefix":m.group(1),"instance":int(m.group(2)),"date":m.group(3),"leg":int(m.group(4)),"twap":int(m.group(5)),"side":"BUY" if m.group(6)=="B" else "SELL"}
    def next_instance(s,strategy_prefix):
        with s._lk: n=s._ni[strategy_prefix];s._ni[strategy_prefix]=n+1
        return n
    def create(s,ref_id,symbol,exchange,seg,qty,price,side,otype,strategy_id,is_exit=False,twap_index=0,expected_debit=0,product=PR.NRML):
        e=OE(ref_id=ref_id,symbol=symbol,exchange=exchange,seg=seg,qty=qty,price=price,side=side,otype=otype,state=OS.INITIATED,strategy_id=strategy_id,is_exit=is_exit,twap_index=twap_index,expected_debit=expected_debit,chase_anchor=price if price>0 else 0,product=product,created_at=time.monotonic());s._od[ref_id]=e;s._open_rids.add(ref_id);return e
    def get(s,ref_id):return s._od.get(ref_id)
    def _transition_unlocked(s,ref_id,new_state,broker_id=""):
        e=s._od.get(ref_id)
        if not e:return None
        if e.state in (OS.FILLED, OS.CANCELLED, OS.REJECTED):
            if new_state == e.state:
                return e
            return None
        valid={
            OS.INITIATED: [OS.PENDING_NEW],
            OS.PENDING_NEW: [OS.OPEN, OS.REJECTED, OS.PARTIAL_FILL, OS.FILLED, OS.CANCELLED],
            OS.OPEN: [OS.PARTIAL_FILL, OS.FILLED, OS.CANCELLED, OS.PENDING_MODIFY, OS.REJECTED, OS.PENDING_CANCEL],
            OS.PARTIAL_FILL: [OS.PARTIAL_FILL, OS.FILLED, OS.CANCELLED, OS.PENDING_MODIFY, OS.PENDING_CANCEL, OS.REJECTED],
            OS.PENDING_MODIFY: [OS.OPEN, OS.PARTIAL_FILL, OS.FILLED, OS.REJECTED, OS.CANCELLED, OS.PENDING_MODIFY],
            OS.PENDING_CANCEL: [OS.CANCELLED, OS.REJECTED, OS.FILLED, OS.OPEN]
        }
        if new_state not in valid.get(e.state,[]):
            return None
        e.state=new_state
        if broker_id:e.broker_id=broker_id
        if new_state in (OS.FILLED, OS.CANCELLED, OS.REJECTED):
            e.last_fill_ts = time.monotonic()
            if not hasattr(e, "first_fill_ts") or e.first_fill_ts == 0:
                e.first_fill_ts = e.last_fill_ts
            s._open_rids.discard(ref_id)  # order reached a terminal state
        return e
    def transition(s,ref_id,new_state,broker_id=""):
        with s._lk:
            return s._transition_unlocked(ref_id,new_state,broker_id)
    def on_fill(s,ref_id,filled_qty,fill_price):
        with s._lk:
            e=s._od.get(ref_id)
            if not e or e.state not in(OS.PENDING_NEW,OS.PARTIAL_FILL,OS.OPEN,OS.PENDING_MODIFY):return None
            e.filled_qty+=filled_qty;e.last_fill_ts = time.monotonic()
            if not hasattr(e, "first_fill_ts") or e.first_fill_ts == 0:
                e.first_fill_ts = e.last_fill_ts
            if e.avg_fill_price==0:e.avg_fill_price=fill_price
            else:e.avg_fill_price=((e.avg_fill_price*(e.filled_qty-filled_qty))+(fill_price*filled_qty))/e.filled_qty if e.filled_qty>0 else fill_price
            if e.filled_qty>=e.qty:s._transition_unlocked(ref_id,OS.FILLED)
            elif e.filled_qty>0:s._transition_unlocked(ref_id,OS.PARTIAL_FILL)
            return e
    def timeout_expired(s,ref_id,is_expiry_day=False,is_after_1500=False):
        e=s._od.get(ref_id)
        if not e or e.state!=OS.PARTIAL_FILL or e.last_fill_ts==0:return False
        limit=60 if(is_expiry_day and is_after_1500)else 300
        return time.monotonic() - getattr(e, "first_fill_ts", e.last_fill_ts) >= limit
    def flag_unknown(s,ref_id):
        e=s._od.get(ref_id)
        if e:e.unknown_flag=True
    def get_open_orders(s,strategy_id=""):
        open_states={OS.PENDING_NEW,OS.OPEN,OS.PARTIAL_FILL,OS.PENDING_MODIFY}
        with s._lk:
            # Iterate only non-terminal ref_ids (bounded), not all of _od (unbounded).
            return[o for rid in sorted(s._open_rids) if (o:=s._od.get(rid)) is not None and o.state in open_states and(not strategy_id or o.strategy_id==strategy_id or o.strategy_id.startswith(strategy_id+"_"))]
    def archive_old_orders(s):
        with s._lk:
            now = time.monotonic()
            to_remove = []
            for rid, o in s._od.items():
                if o.state in (OS.FILLED, OS.CANCELLED, OS.REJECTED):
                    age = now - o.last_fill_ts if o.last_fill_ts > 0 else 86400
                    if age >= 86400:
                        to_remove.append(rid)
            for rid in to_remove:
                s._od.pop(rid, None)
class PositionTracker:
    def __init__(s):s._ps:dict[str,dict]={};s._lk=threading.RLock()
    def add(s, symbol, qty, price, side, strategy_id, is_long_hedge=False, expiry="", product=PR.NRML):
        with s._lk:
            if isinstance(side, str):
                side = SD.BUY if side.upper() == "BUY" else SD.SELL
            if not expiry:
                expiry = _parse_expiry_from_symbol(symbol)
            _prod_name = product.name if hasattr(product, "name") else str(product)
            # Composite key: symbol|strategy_id|product|expiry. The 4th segment
            # (expiry) de-conflates same-strike legs of DIFFERENT expiries that share
            # one expiry-less trading_symbol (the merged.parquet conflation bug).
            # symbol reconstruction stays k.split("|")[0]; expiry is parts[3].
            key = f"{symbol}|{strategy_id}|{_prod_name}|{expiry}"
            if not hasattr(s, "_realized_ledger"): s._realized_ledger = {}
            if key in s._ps and s._ps[key]["qty"] == 0:
                del s._ps[key]
            while qty > 0:
                if key not in s._ps:
                    s._ps[key] = {"qty": 0, "avg_price": 0.0, "side": side, "strategy_id": strategy_id,
                                  "realized_pnl": 0.0, "is_long_hedge": is_long_hedge, "expiry": expiry, "product": product}
                p = s._ps[key]
                p["product"] = product
                old_qty = p["qty"]
                if p["side"] == side or old_qty == 0:
                    p["side"] = side
                    p["avg_price"] = ((p["avg_price"] * old_qty) + (price * qty)) / (old_qty + qty) if old_qty + qty > 0 else price
                    p["qty"] += qty
                    break
                else:
                    closed = min(qty, old_qty)
                    pnl_mul = 1 if p.get("side") in (SD.BUY, "BUY") else -1
                    trade_pnl = (price - p["avg_price"]) * closed * pnl_mul
                    p["realized_pnl"] += trade_pnl
                    p["qty"] -= closed
                    qty -= closed
                    if p["qty"] <= 0:
                        # Atomic: move to ledger AND delete in one locked operation
                        s._realized_ledger[key] = s._realized_ledger.get(key, 0.0) + p["realized_pnl"]
                        p["realized_pnl"] = 0.0
                        p["qty"] = 0
                        del s._ps[key]

    def get_positions(s,sid="",include_closed=False):
        with s._lk:
            res = []
            rl = getattr(s, "_realized_ledger", {})
            for k, v in s._ps.items():
                if not sid or v["strategy_id"] == sid or v["strategy_id"].startswith(sid + "_"):
                    if include_closed or v["qty"] > 0:
                        total_pnl = v["realized_pnl"]
                        if include_closed:
                            total_pnl += rl.get(k, 0.0)
                        res.append({**v, "symbol": k.split("|")[0], "realized_pnl": total_pnl})
            if include_closed:
                # O(1) dedup against (symbol, strategy_id) already in res. The old
                # `any(... for x in res)` scan per ledger entry was O(closed^2) and,
                # called every bar (core.py _strat_pnl), dominated long backtests.
                _seen = {(x["symbol"], x["strategy_id"], x.get("expiry", "")) for x in res}
                for k, pnl in rl.items():
                    try:
                        parts = k.split("|")
                        sym = parts[0]
                        strategy_id = parts[1] if len(parts) > 1 else ""
                        expiry = parts[3] if len(parts) > 3 else ""
                    except Exception:
                        continue
                    if not sid or strategy_id == sid or strategy_id.startswith(sid+"_"):
                        if (sym, strategy_id, expiry) in _seen:
                            continue
                        _seen.add((sym, strategy_id, expiry))
                        res.append({
                            "symbol": sym,
                            "qty": 0,
                            "avg_price": 0.0,
                            "side": SD.BUY,
                            "strategy_id": strategy_id,
                            "realized_pnl": pnl,
                            "is_long_hedge": False,
                            "expiry": expiry,
                            "product": PR.NRML
                        })
            return res
    def has_positions(s,sid=""):
        """Fast O(1) check if positions exist without building a list."""
        with s._lk:
            if not sid:return any(v["qty"]>0 for v in s._ps.values())
            return any((v["strategy_id"]==sid or v["strategy_id"].startswith(sid+"_")) and v["qty"]>0 for v in s._ps.values())

    def sync_with_broker(s, broker_positions):
        with s._lk:
            bp_map = {}
            for bp in broker_positions:
                sym = bp.get("symbol") or bp.get("trading_symbol")
                if not sym: continue
                qty = int(bp.get("qty", bp.get("quantity", 0)))
                side = bp.get("side", "BUY")
                if isinstance(side, str): side = SD.BUY if side.upper() == "BUY" else SD.SELL
                q_signed = qty if side == SD.BUY else -qty
                if sym in bp_map:
                    bp_map[sym]["qty"] += q_signed
                else:
                    bp_map[sym] = {"qty": q_signed, "avg_price": bp.get("avg_price", bp.get("price", 0))}

            internal_map = {}
            for k, p in s._ps.items():
                sym = k.split("|")[0]
                iqty = p["qty"]
                iside = p["side"]
                q_signed = iqty if iside == SD.BUY else -iqty
                internal_map[sym] = internal_map.get(sym, 0) + q_signed
            
            for sym, bp_info in bp_map.items():
                bp_qty = bp_info["qty"]
                bp_avg_price = bp_info["avg_price"]
                iqty = internal_map.get(sym, 0)
                if bp_qty != iqty:
                    diff = bp_qty - iqty
                    diff_side = SD.BUY if diff > 0 else SD.SELL
                    target_sid = "RECON"
                    matching_sids = set()
                    for k, p in list(s._ps.items()):
                        if k.split("|")[0] == sym and p["qty"] > 0:
                            matching_sids.add(p["strategy_id"])
                    if len(matching_sids) == 1:
                        target_sid = matching_sids.pop()
                    s.add(sym, abs(diff), bp_avg_price, diff_side, target_sid)
            
            for sym, iqty in internal_map.items():
                if sym not in bp_map and iqty != 0:
                    for k, p in list(s._ps.items()):
                        if k.split("|")[0] == sym:
                            q = p["qty"]
                            if q > 0:
                                diff_side = SD.BUY if p["side"] == SD.SELL else SD.SELL
                                s.add(sym, q, p.get("avg_price", 1.0), diff_side, p["strategy_id"])

    def compute_current_equity(s,ba,cfg,cash=0):
        import os, sys
        def _get_lp(p):
            lp_ts = p.get("last_price_ts", 0.0)
            
            return p.get("last_price", 0.0)
        
        e = float(cash)
        with s._lk:
            for sym_key,p in s._ps.items():
                if p["qty"] <= 0:
                    if p.get("realized_pnl", 0) != 0:
                        s._realized_ledger[sym_key] = s._realized_ledger.get(sym_key, 0) + p["realized_pnl"]
                    continue
                sym = sym_key.split("|")[0]
                exp = p.get("expiry", "")
                # Composite (sym,expiry) quote first; bare-string fallback keeps
                # this robust if a sentinel/legacy quote slipped in (rollout safety).
                q = ba.get((sym, exp)) or ba.get(sym) if isinstance(ba, dict) else None
                spot = 0
                if isinstance(ba, dict):
                    underlying = underlying_of(sym, cfg)
                    spot = ba.get(f"_spot_{underlying}", 0) or ba.get("_spot", 0)
                m_sym = re.search(r"(CE|PE)$", sym)
                intrinsic = 0.0
                strike = 0.0
                ot = ""
                if m_sym and spot > 0:
                    strike = _parse_strike_from_symbol(sym)
                    if strike:
                        ot = m_sym.group(1)
                        intrinsic = max(0.0, spot - strike if ot == "CE" else strike - spot)
                
                # Determine mark price (px)
                if not q or (q["bid"]==0 and q["ask"]==0):
                    if m_sym and spot > 0:
                        otm_pct = abs(strike - spot) / spot
                        _dotm = cfg.get("DEEP_OTM", {}) if cfg else {}
                        if otm_pct > _dotm.get("moneyness_threshold", 0.05) and ((ot == "CE" and strike > spot) or (ot == "PE" and strike < spot)):
                            if p["side"] == SD.BUY:
                                px = max(0.05, intrinsic)
                            else:
                                lp_val = _get_lp(p)
                                px = max(intrinsic, lp_val) if lp_val > 0 else max(p.get("avg_price", 0.05), intrinsic)
                            e += p["qty"] * px if p["side"] == SD.BUY else -p["qty"] * px
                            p["last_price"] = px
                            p["last_price_ts"] = time.monotonic()
                            continue
                    if p["side"] == SD.BUY:
                        lp_val = _get_lp(p)
                        px = max(intrinsic, lp_val) if lp_val > 0 else max(0.05, intrinsic)
                    else:
                        lp_val = _get_lp(p)
                        px = max(intrinsic, lp_val) if lp_val > 0 else max(p.get("avg_price", 0.05), intrinsic)
                    e += p["qty"] * px if p["side"] == SD.BUY else -p["qty"] * px
                    p["last_price"] = px
                    p["last_price_ts"] = time.monotonic()
                    continue
                
                if p.get("is_long_hedge"):
                    px = q["bid"] if q["bid"] > 0 else max(0.05, intrinsic)
                elif p["side"] == SD.BUY:
                    px = q["bid"]
                    if px <= 0:
                        px = max(0.05, intrinsic)
                else:
                    px = q["ask"]
                    if px <= 0:
                        lp_val = _get_lp(p)
                        px = max(intrinsic, lp_val) if lp_val > 0 else max(0.05, intrinsic)
                    else:
                        px = max(intrinsic, px)
                e += p["qty"] * px if p["side"] == SD.BUY else -p["qty"] * px
                p["last_price"] = px
                p["last_price_ts"] = time.monotonic()
        return e
class MarginCache:
    def __init__(s,cfg):
        s.cfg=cfg;s._mg=MS(clear_cash=cfg.get("TOTAL_CAPITAL",0),net_margin_used=0,collateral_used=0,collateral_available=0)
        s._lk=threading.RLock();s._ed:dict[str,float]={};s._pc=0
        s._pending_debits: list[tuple[float, float]] = []
    def update(s,am):
        with s._lk:s._mg=MS(clear_cash=am.get("clear_cash",am.get("cash",0)),net_margin_used=am.get("net_margin_used",am.get("used",0))or am.get("net_fno_margin_used",0),collateral_used=am.get("collateral_used",0),collateral_available=am.get("collateral_available",0))
    def track_expected_debit(s,ref_id,debit):
        with s._lk:
            s._ed[ref_id]={"debit":debit,"prev_cash":s._mg.clear_cash}
            s.add_debit(debit)
    def add_debit(s, amount):
        if amount <= 0: return
        with s._lk: s._pending_debits.append((time.monotonic(), amount))
    def get_effective_cash(s):
        with s._lk:
            now = time.monotonic()
            s._pending_debits = [(ts, amt) for ts, amt in s._pending_debits if now - ts < 60]
            return max(0.0, s._mg.clear_cash - sum(amt for ts, amt in s._pending_debits))
    def check_cash_drop(s,ref_id):
        with s._lk:
            entry=s._ed.get(ref_id)
            if entry is None:return"ok"
            expected=entry["debit"];baseline=entry["prev_cash"]
            if expected <= 0: return "ok"
            actual_drop=max(0,baseline-s._mg.clear_cash)
            if actual_drop<=expected*s.cfg.get("MARGIN_BUFFER",1.25):return"ok"
            excess=(actual_drop-expected*s.cfg.get("MARGIN_BUFFER",1.25))/expected if expected>0 else 1.0
            return"alert" if excess<=CFG.get("CASH_DROP",{}).get("alert_threshold",0.10) else"exceeds"
    def get_collateral_ceiling(s):
        with s._lk:c=s._mg;return min(c.collateral_available+c.clear_cash,c.clear_cash*CFG.get("CASH_DROP",{}).get("collateral_ceiling_mult",2))
    def get_cash_coverage(s):
        with s._lk:c=s._mg
        if c.net_margin_used<=0:return 999.0
        if c.clear_cash<0:return 0.0
        return c.clear_cash/c.net_margin_used
    def check_thresholds(s):
        cc=s.get_cash_coverage();r=s.cfg["RISK_LIMITS"]
        return"flatten"if cc<r["cash_coverage_flatten"]else("halt"if cc<r["cash_coverage_halt"]else("warn"if cc<r["cash_coverage_warn"]else"ok"))
    def get_state(s):
        with s._lk:return MS(s._mg.clear_cash,s._mg.net_margin_used,s._mg.collateral_used,s._mg.collateral_available)

def _leg_is_long_hedge(strategy_id,leg_side,is_exit=False,leg=None):
    if is_exit:return False
    if leg and leg.get("is_long_hedge") is not None:
        return bool(leg.get("is_long_hedge"))
    return leg_side==SD.BUY


def resolve_exit_sid(pt, symbol, expiry, side, sid):
    """Exit fills must NET the instance that HOLDS the opposite-side position.

    An exit leg riding a fresh-instance signal (M5's weekly roll: SELL old hedge +
    BUY new hedge in one signal, which execute_signal stamps with a NEW TH_{n})
    would otherwise book a phantom short row and strand the old long — next roll
    then re-sells the stale long: a REAL naked short at the broker. Re-attribute
    to the same-prefix instance that holds the position; no-op for normal exits
    (the stamped sid already holds it)."""
    if not sid or not pt:
        return sid
    opp = SD.SELL if side == SD.BUY else SD.BUY
    for p in pt.get_positions(sid):
        if p.get("symbol") == symbol and p.get("expiry", "") == expiry and p.get("side") == opp and p.get("qty", 0) > 0:
            return sid
    pref = sid.split("_")[0]
    for p in pt.get_positions():
        if (p.get("symbol") == symbol and p.get("expiry", "") == expiry and p.get("side") == opp
                and p.get("qty", 0) > 0 and p.get("strategy_id", "").split("_")[0] == pref):
            return p["strategy_id"]
    return sid


__all__ = [n for n in dir() if not n.startswith('__')]
