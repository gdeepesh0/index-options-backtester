from __future__ import annotations
import sys, os, math, json, csv, bisect, numpy as np, time as _real_time, types, asyncio as _real_asyncio, zlib
from datetime import datetime, timedelta as td, date as dtdate, timezone as tz
from collections import defaultdict, deque
import re
import builtins
from dataclasses import dataclass, field
from typing import Optional, Callable
from threading import Thread, Event as ThreadEvent
from functools import wraps


from .core import *
from .pricing import *


def _und_spot_key(sym):
    """bid_ask spot-key for a symbol via the configured-label resolver."""
    import strategy as st
    return f"_spot_{st.underlying_of(sym)}"

# Hot-loop debug prints (per-tick / per-order) dominate runtime under capture_output and are
# pure leftover diagnostics. Gated OFF by default; set BACKTEST_DEBUG_MATCH=1 to re-enable.
_MDBG = os.environ.get("BACKTEST_DEBUG_MATCH", "") == "1"

class MatchingEngine:
    """Realistic In-memory order book with slippage, partial fills, and tick-size enforcement.

    Phase 1 additions:
    - Short-option margin blocking (1a)
    - Position overshoot → flip (1b)
    - Mark-to-market equity (1c)
    - net_margin_used includes blocked margin (1d)
    - available_cash() property
    """

    def __init__(self, total_capital: float = 500000):
        global _virtual_sleep_offset
        _virtual_sleep_offset = 0.0
        self._orders: dict[str, dict] = {}
        self._open_orders = set()
        self._positions: dict[str, dict] = {}
        self._next_id: int = 1
        self._fill_events: list[dict] = []
        self._cash = total_capital
        self._margin_used = 0.0
        self._margin_blocked: dict[str, float] = {}  # Phase 1a: symbol -> blocked margin
        self._start_capital = total_capital
        self._last_tick_dt = None
        self.trade_log: list[dict] = []
        self._oid_to_ref: dict[str, str] = {}
        self._symbol_costs = defaultdict(float)
        self._current_sb_spots = {}
        self._oid_to_sid: dict[str, str] = {}
        # Phase 1c: store last bid/ask for MTM
        self._last_bid_ask: dict[str, dict] = {}
        # Phase A2: transaction cost model
        self._cost_model: dict = {}
        # Phase A4: configurable fill probability (1.0 = deterministic, 0.8 = realistic)
        self.fill_probability: float = 0.90
        # Phase A5: configurable absorb limit range (lots per tick)
        self.absorb_limit_lots: tuple = (20, 50)
        # Phase A6: age scaling for backtest tick frequency (1 sub-point ~15s wall-clock)
        self.age_scale: float = 1.0
        # Fast-path: skip tick() when no open orders (O(1) check)
        self._open_order_count: int = 0
        self._sym_index: dict[str, str] = {}
        # Phase A7: spread-crossing pad for limit orders (pads mid prices to cross bid/ask)
        self.spread_pad: float = 0.001  # 10 bps padding — helps LIMIT orders priced at ask/mid to fill
        self._parsed_symbols_cache: dict[str, tuple] = {}
        # A1 atomic group fills: oid -> group_id SIDE MAP (deliberately not inside the
        # order dicts, so the runner_rs FFI marshal never sees it). Co-open members of
        # a group fill all-or-none per tick with ONE RNG draw at min(leg fill probs) —
        # per-leg independent draws systematically underfilled the SELL legs of
        # multi-leg entries (the 2026-07-02 loss-fabrication core).
        self._oid_group: dict[str, str] = {}
        self._group_decisions: dict[str, dict] = {}

    def set_cost_model(self, cm: dict):
        """Set transaction cost model from CFG COST_MODEL."""
        self._cost_model = dict(cm)

    def place_order(self, symbol: str, qty: int, price: float, side: str,
                    order_type: str = "LIMIT", reference_id: str = "",
                    exchange: str = "NSE", segment: str = "FNO",
                    product: str = "NRML", validity: str = "DAY",
                    trigger_price: float = None, is_emergency: bool = False,
                    expiry: str = "", *args, **kwargs) -> dict:
        # Composite-key support: expiry de-conflates same-trading_symbol legs of
        # different expiries. The live broker adapter does NOT carry expiry, so it is
        # recovered from the OSM entry (oe.expiry) below.
        expiry = expiry or kwargs.get("expiry", "")

        # Check freeze quantity limits
        lot_size, und_name = _get_symbol_lot_and_und(symbol)
        cfg_freeze = getattr(self, "cfg", {}).get("FREEZE_LIMITS", {})
        if not cfg_freeze:
            import strategy as st
            cfg_freeze = st.CFG.get("FREEZE_LIMITS", {})
        freeze_limit = cfg_freeze.get(und_name, FREEZE_DEFAULTS.get(und_name, 600))
        if qty > freeze_limit:
            if _MDBG: print(f"REJECT REASON: qty {qty} > freeze {freeze_limit} for {symbol}")
            return {"status": "REJECTED", "order_status": "REJECTED", "message": f"Quantity {qty} exceeds freeze limit {freeze_limit}"}

        # Validate lot-size multiples (DISABLED to allow SEBI transition odd-lot exits)
        # if qty % lot_size != 0:
        #     print(f"REJECT REASON: qty {qty} % lot_size {lot_size} != 0 for {symbol}")
        #     return {"status": "REJECTED", 
        #             "order_status": "REJECTED", 
        #             "message": f"Quantity {qty} not multiple of lot size {lot_size}"}

        oid = f"mock_ord_{self._next_id}"
        self._next_id += 1

        if order_type == "LIMIT" and price > 0 and side in ("BUY", "SELL"):
            # Use integer arithmetic for reliable tick-size validation
            _tick_size = 0.05
            _tick_int = round(price / _tick_size)
            if abs(_tick_int * _tick_size - price) > 1e-9:
                price = round(_tick_int * _tick_size, 2)


        # Cache strike from symbol to avoid regex in hot tick() loop
        _strike = _parse_strike_from_symbol(symbol)
        self._open_orders.add(oid)
        self._orders[oid] = {
            "groww_order_id": oid,
            "order_id": oid,
            "orderId": oid,
            "order_status": "OPEN",
            "side": side,
            "quantity": qty,
            "price": price,
            "symbol": symbol,
            "order_type": order_type,
            "remaining_quantity": qty,
            "filled_quantity": 0,
            "average_fill_price": 0.0,
            "validity": validity
        }
        
        is_closing = False
        # Read the OSM the engine actually wired (builtins._osm_ref, like core.py). The
        # old module-global _osm_ref was NEVER set -> this lookup was always skipped, so
        # fills fell to the regex strategy_id reconstruction below, which mis-attributed
        # exit fills (date-laden, non-matching ids) -> positions never netted -> exit
        # runaway. Using the real OSM gives each fill its true strategy_id.
        _osm = getattr(builtins, "_osm_ref", None)
        oe = None
        if reference_id and _osm is not None:
            oe = _osm.get(reference_id)
            if oe and getattr(oe, 'is_exit', False):
                is_closing = True
        # Recover expiry from the OSM entry when the adapter signature did not carry it
        # (the SINGLE point expiry enters the matching book without touching the live
        # broker API shape; oe.expiry is stamped at execution.py).
        expiry = expiry or (getattr(oe, 'expiry', '') if oe else '')
        # A1: recover the atomic-fill group via the same OSM side-channel.
        _gid = getattr(oe, 'group_id', '') if oe else ''
        if _gid:
            self._oid_group[oid] = _gid

        self._orders[oid].update({
            "trigger_price": trigger_price,
            "reference_id": reference_id,
            "segment": segment,
            "created_at": get_virtual_dt().isoformat(),
            "product": product,
            "age_ticks": 0,
            "_strike": _strike,
            "_sym_spot_key": f"_spot_{und_name}",
            "_opt_type": "CE" if "CE" in symbol else "PE",
            "_lot_sz": lot_size,
            "_expiry": expiry,
        })

        _pkey = (symbol, expiry)
        if not is_closing:
            if side == "BUY" and _pkey in self._positions:
                if self._positions[_pkey].get("side") == "SELL" and self._positions[_pkey].get("quantity", 0) >= qty:
                    is_closing = True
            elif side == "SELL" and _pkey in self._positions:
                if self._positions[_pkey].get("side") == "BUY" and self._positions[_pkey].get("quantity", 0) >= qty:
                    is_closing = True
        
        # Check if this is an emergency exit order
        is_emergency = is_emergency or kwargs.get("is_emergency", False) or any(x in reference_id for x in ("EOD", "EM", "UW", "FL"))
        self._orders[oid]["is_exit"] = is_closing or is_emergency
        margin_cap = getattr(self, "cfg", {}).get("RISK_LIMITS", {}).get("margin_util_max", 0.8) if hasattr(self, "cfg") else 0.8
        
        if _MDBG: print(f"[PLACE_ORDER] oid={oid} sym={symbol} qty={qty} px={price} side={side} ot={order_type}")

        if not is_emergency and not is_closing and self.recalculate_total_margin() > self._start_capital * margin_cap:
            del self._orders[oid]
            if oid in self._open_orders:
                self._open_orders.remove(oid)
            return {"status": "REJECTED", "order_status": "REJECTED", "message": "RMS_LIMIT: insufficient margin"}
        self._open_order_count += 1
        self._oid_to_ref[oid] = reference_id
        
        # Resolve strategy ID from reference ID atomically upon placement
        sid = ""
        if reference_id:
            if any(reference_id.startswith(x) for x in ("EM", "EOD", "EXT", "UW", "FL")):
                sid = "EMERGENCY"
            else:
                if _osm is not None:
                    entry = _osm.get(reference_id)
                    if entry and getattr(entry, 'strategy_id', ''):
                        sid = entry.strategy_id
                if not sid:
                    m = re.match(r"^([A-Za-z]{1,2})(\d*)", reference_id)
                    if m:
                        pref, inst_val = m.groups()
                        pref_upper = pref.upper()
                        _pm = {"I": "IC", "IC": "IC", "CS": "CS", "CL": "CL", "C4": "C4", "T": "TH", "TH": "TH"}
                        base_pref = _pm.get(pref_upper) or _pm.get(pref_upper[:1], "")
                        if base_pref:
                            inst_num = int(inst_val) if inst_val else 1
                            sid = f"{base_pref}_{inst_num:02d}" if base_pref != "TH" else "TH"
        
        self._oid_to_sid[oid] = sid
        self._force_margin_recalc = True

        return {"groww_order_id": oid, "order_status": "OPEN",
                "order_reference_id": reference_id,
                "remark": "Order placed successfully"}

    def cancel_order(self, groww_order_id: str, segment: str = "FNO") -> dict:
        if groww_order_id in self._orders:
            ord = self._orders[groww_order_id]
            if ord.get("order_status") == "FILLED":
                return {"groww_order_id": groww_order_id, "order_status": "FILLED", "message": "Order already filled"}
            if ord.get("order_status") in ("OPEN", "PARTIALLY_FILLED"):
                self._open_order_count = max(0, self._open_order_count - 1)
                if groww_order_id in self._open_orders:
                    self._open_orders.remove(groww_order_id)
            ord["order_status"] = "CANCELLED"
            ord["is_exit"] = ord.get("is_exit", False)  # preserve flag for EOD flatten logic
            
            # Push CANCELLED event to feed
            event = {
                "growwOrderId": groww_order_id,
                "orderReferenceId": self._oid_to_ref.get(groww_order_id, ""),
                "tradingSymbol": ord.get("symbol", ""),
                "fillPrice": 0,
                "filledQty": 0,
                "remainingQty": ord.get("remaining_quantity", 0),
                "orderStatus": "CANCELLED",
                "transactionType": ord.get("side", "BUY"),
                "segment": segment,
            }
            self._fill_events.append(event)
            self.trade_log.append({
                "timestamp": get_virtual_dt().isoformat(),
                "order_id": groww_order_id,
                "symbol": ord.get("symbol", ""),
                "action": "CANCELLED",
                "qty": 0,
                "price": 0,
                "strategy_id": self._oid_to_sid.get(groww_order_id, "")
            })
            self._force_margin_recalc = True
            
        return {"groww_order_id": groww_order_id, "order_status": "CANCELLED"}

    def purge_day_orders(self):
        """Cancel all DAY orders and notify OSM via standard cancel path."""
        for oid, ord in list(self._orders.items()):
            if ord.get("validity", "DAY") == "DAY" and ord.get("order_status") in ("OPEN", "PARTIALLY_FILLED"):
                self.cancel_order(oid)  # Use standard path to emit OSM events

    def modify_order(self, groww_order_id: str, quantity: int = 0,
                     price: float = 0.0, trigger_price: float = None,
                     order_type: str = "LIMIT", segment: str = "FNO") -> dict:
        if groww_order_id in self._orders:
            ord = self._orders[groww_order_id]
            if ord.get("order_status") not in ("OPEN", "PARTIALLY_FILLED"):
                return {"groww_order_id": groww_order_id, "order_status": ord.get("order_status")}
            if quantity > 0:
                if quantity > ord.get("quantity", 0) and ord.get("side") == "SELL":
                    self.recalculate_total_margin()
                    cc = self._cash - self._total_margin
                    # Very rough check just to prevent huge blowouts
                    if cc < 0:
                        return {"groww_order_id": groww_order_id, "order_status": "REJECTED", "message": "Insufficient margin"}
                # Re-check freeze limits on quantity increase
                sym = ord.get("symbol", "")
                _, und_name = _get_symbol_lot_and_und(sym)
                cfg_freeze = getattr(self, "cfg", {}).get("FREEZE_LIMITS", {})
                if not cfg_freeze:
                    import strategy as st
                    cfg_freeze = st.CFG.get("FREEZE_LIMITS", {})
                freeze_limit = cfg_freeze.get(und_name, FREEZE_DEFAULTS.get(und_name, 600))
                if quantity > freeze_limit:
                    return {"groww_order_id": groww_order_id, "order_status": "REJECTED", 
                            "message": f"Modified quantity {quantity} exceeds freeze limit {freeze_limit}"}
                ord["quantity"] = quantity
                ord["remaining_quantity"] = quantity - ord["filled_quantity"]
            if price > 0:
                ord["price"] = round(round(price / 0.05) * 0.05, 2)
            if trigger_price is not None:
                ord["trigger_price"] = round(round(trigger_price / 0.05) * 0.05, 2)
            ord["order_type"] = order_type
            self._force_margin_recalc = True
        if _MDBG: print(f"[PLACE_ORDER_END] oid={groww_order_id} open_orders={self._open_orders}")
        return {"groww_order_id": groww_order_id, "order_status": "OPEN"}

    def recalculate_total_margin(self) -> float:
        try:
            import runner_rs
            import strategy as st
            spot_map = {}
            _cfg_unds = (getattr(self, "cfg", None) or st.CFG).get("INDICES", {}) or {}
            for und in (_cfg_unds or ("NIFTY", "BANKNIFTY")):
                _s_key = f"_spot_{und}"
                if getattr(self, "_last_bid_ask", None):
                    if _s_key in self._last_bid_ask:
                        spot_map[und] = self._last_bid_ask[_s_key]
                    elif "_spot" in self._last_bid_ask:
                        spot_map[und] = self._last_bid_ask["_spot"]
            
            cfg = getattr(self, "cfg", {})
            span_pct = cfg.get("margin_span_pct", 0.15) if isinstance(cfg, dict) else 0.15
            spot_pct = cfg.get("margin_spot_pct", 0.05) if isinstance(cfg, dict) else 0.05
            safety_mult = cfg.get("margin_safety_buffer", 1.3) if isinstance(cfg, dict) else 1.3
            
            # Since self._orders and self._positions might change during iteration in other threads,
            # we just pass them directly. Rust handles downcasting.
            # Marshal only ACTIVE orders/positions across the Rust FFI. self._orders
            # keeps every order ever placed (filled orders are removed from
            # _open_orders but NOT from _orders) and self._positions keeps closed
            # qty-0 entries -- passing the whole history made this O(all-orders-ever)
            # per bar, which is quadratic over a long backtest (a 1-month all-modules
            # run hit the 1h timeout). The Rust already filters to OPEN/PARTIALLY_FILLED
            # and qty>0, so the result is identical -- this only bounds the marshalling
            # to concurrently-live orders/positions.
            active_orders = {oid: self._orders[oid] for oid in self._open_orders if oid in self._orders}
            # NOTE: self._positions is now keyed by (symbol, expiry) TUPLES. The Rust
            # FFI no longer reads the key -- it reads the instrument from the value
            # dict's 'symbol' field (lib.rs) -- so tuple keys are tolerated natively.
            # Expiry is irrelevant to SPAN (groups by und,opt_type,strike).
            active_positions = {s: p for s, p in self._positions.items() if p.get("quantity", 0) > 0}
            return runner_rs.recalculate_total_margin_rs(
                active_positions,
                active_orders,
                spot_map,
                span_pct,
                spot_pct,
                safety_mult
            )
        except Exception as e:
            # Fail loud: returning 0.0 here means "unlimited margin", which silently
            # lets a backtest over-trade and produce optimistic, undeployable results.
            # A backtest must not run without a real margin number. (Live/paper margin
            # comes from the broker adapter, not from this MatchingEngine.)
            raise RuntimeError(f"recalculate_total_margin failed (runner_rs required): {e}") from e

    # Phase 1a: compute estimated SPAN margin for short options    # Phase 1a: compute estimated SPAN margin for short options
    def _compute_short_margin(self, sym: str, fill_price: float, exec_qty: int,
                               spot: float = 0, lot_size: int = None,
                               cached_strike: float = 0) -> float:
        """Estimate SPAN margin for a short option fill."""
        if lot_size is None:
            import strategy as st
            lot_size = ((getattr(self, "cfg", None) or st.CFG).get("INDICES", {})
                        .get(st.underlying_of(sym), {}).get("lot")
                        or (30 if sym.startswith("BANKNIFTY") else 65))
        strike = cached_strike
        if strike <= 0:
            import re
            m = re.search(r'(\d+)(?:CE|PE)$', sym)
            strike = float(m.group(1)) if m else 0
        if strike <= 0:
            return 0.0
        if spot <= 0:
            spot = strike  # fallback
        # SPAN-like: per-unit margin × lot_size = per-lot margin
        per_unit_margin = max(strike * getattr(self, 'cfg', {}).get('margin_span_pct', 0.15), fill_price + spot * getattr(self, 'cfg', {}).get('margin_spot_pct', 0.05))
        per_lot_margin = per_unit_margin * lot_size  # ₹/lot (e.g. 25000*0.12*65 = ₹195,000 for NIFTY)
        return per_lot_margin * (exec_qty / lot_size)

    def tick(self, bid_ask: dict[str, dict]):
        """Processes partial fills, bid-ask crossing, and volume-based slippage."""
        current_dt = bid_ask.get("_spot_dt", get_virtual_dt())
        spot = bid_ask.get("_spot", 0.0)

        # Broker order books reset each trading day. Drop terminal (filled/cancelled)
        # orders from prior days so self._orders stays bounded by the current day's
        # working set -- it otherwise keeps every order ever placed, making the
        # get_order_list reconciliation and EOD cancel sweep O(all-orders-ever) and the
        # whole backtest quadratic over a long run. Open orders carry forward; same-day
        # order-book semantics are unchanged.
        _day = current_dt.date() if hasattr(current_dt, "date") else None
        if _day is not None and getattr(self, "_orders_day", None) != _day:
            self._orders_day = _day
            if len(self._orders) > len(self._open_orders):
                self._orders = {oid: o for oid, o in self._orders.items()
                                if o.get("order_status") in ("OPEN", "PARTIALLY_FILLED")}

        if getattr(self, "_printed_open_orders", 0) < 50 and self._open_orders:
            if _MDBG: print(f"[TICK_START] open_orders={self._open_orders}")
            self._printed_open_orders = getattr(self, "_printed_open_orders", 0) + 1
            
        # Only ACTIVE orders matter here; self._orders retains all history (filled/
        # cancelled never deleted), so scanning .values() was O(all-orders-ever) every
        # tick. self._open_orders holds exactly the OPEN/PARTIALLY_FILLED oids.
        has_new_orders = any(self._orders[oid].get("age_ticks", 0) == 0
                             for oid in self._open_orders if oid in self._orders)
        if not has_new_orders and (getattr(self, "_last_tick_dt", None) == current_dt and
            getattr(self, "_last_tick_spot", None) == spot and
            getattr(self, "_last_bid_ask", None) == bid_ask):
            return
        self._last_tick_dt = current_dt
        self._last_tick_spot = spot

        # Store bid_ask for MTM (Phase 1c)
        self._last_bid_ask = dict(bid_ask)
        self._force_margin_recalc = True

        # A1: one group decision per tick (co-open members fill all-or-none)
        self._group_decisions = {}

        if bid_ask:
            pass

        for oid in sorted(self._open_orders):  # sorted (FIFO by oid) -> deterministic fill order,
            # independent of hash-set iteration order (which made the sim seed-dependent: same config
            # -> different trades across PYTHONHASHSEED). Sorted is also more realistic (time order).
            ord = self._orders.get(oid)
            if not ord or ord["order_status"] not in ("OPEN", "PARTIALLY_FILLED"):
                continue

            # A1: grouped orders take the atomic path; ungrouped code below is
            # UNTOUCHED (bit-identical RNG stream — pinned by test_partial_fill_golden).
            _gid = self._oid_group.get(oid, "")
            if _gid:
                _dec = self._group_decisions.get(_gid)
                if _dec is None:
                    _members = [m for m in sorted(self._open_orders) if self._oid_group.get(m) == _gid]
                    _dec = self._decide_group(_gid, _members, bid_ask)
                    self._group_decisions[_gid] = _dec
                _ev = _dec["evals"].get(oid)
                if (_dec["fill"] and _ev and _ev["executable"]
                        and ord["order_status"] in ("OPEN", "PARTIALLY_FILLED")):
                    self._apply_group_fill(oid, ord, _ev, _dec["queue_frac"])
                continue

            sym = ord["symbol"]
            exp = ord.get("_expiry", "")
            pkey = (sym, exp)
            side = ord["side"]
            ot = ord.get("order_type", "LIMIT")
            limit = ord.get("price", 0)

            # tuple-first quote lookup, bare fallback for sentinel-era safety
            ba = bid_ask.get(pkey) or bid_ask.get(sym, {})
            if not getattr(self, "_printed_ba_keys", False):
                if _MDBG: print(f"[BA_KEYS_DEBUG] target sym={sym}, sample ba keys: {list(bid_ask.keys())[:10]}")
                self._printed_ba_keys = True
            if not ba:
                # Symbol not in current chain (strike moved out of range).
                # MARKET orders still fill at a floor price; limits can't price.
                ord["age_ticks"] = ord.get("age_ticks", 0) + 1
                if ot == "MARKET":
                    strike = ord.get("_strike", 0)
                    if strike <= 0:
                        import re
                        m = re.search(r'(\d+)(CE|PE)$', sym)
                        if m: strike = float(m.group(1))
                    
                    # Use pre-cached symbol attributes
                    _sym_spot_key = ord.get("_sym_spot_key") or _und_spot_key(sym)
                    spot_val = bid_ask.get(_sym_spot_key, bid_ask.get("_spot", bid_ask.get(sym, {}).get("ltp", strike if strike > 0 else 100)))
                    
                    opt_type = ord.get("_opt_type", "CE")
                    intrinsic = max(0.0, spot_val - strike) if opt_type == "CE" else max(0.0, strike - spot_val)
                    
                    floor = 0.05
                    ltp = max(floor, intrinsic)
                    bid_px = ltp
                    ask_px = ltp
                else:
                    # Auto-cancel limit orders for missing symbols after 1000 ticks (~17 min)
                    if ord.get("age_ticks", 0) > 1000:
                        self.cancel_order(oid)
                    continue

            lot_sz = ord.get("_lot_sz", 65)
            if ba:
                ltp = ba.get("ltp", 0)
                bid_px = ba.get("bid", ltp)
                ask_px = ba.get("ask", ltp)

            if ltp <= 0 and bid_px <= 0 and ask_px <= 0 and ot != "MARKET":
                continue
            rem_qty = ord["remaining_quantity"]

            fill_price = 0.0

            if _MDBG: print(f"[TICK_OPEN] len={len(self._open_orders)} open_orders={self._open_orders}")
            is_executable = False
            if _MDBG: print(f"[TICK_DEBUG] oid={oid} sym={sym} ot={ot} side={side} limit={limit} bid={bid_px} ask={ask_px}")
            if ot == "MARKET":
                is_executable = True
                base_price = ask_px if side == "BUY" else bid_px
                if base_price <= 0:
                    base_price = 0.05
            elif ot == "LIMIT":
                if _MDBG: print(f"[LIMIT_DEBUG] {side} {sym} limit={limit} bid={bid_px} ask={ask_px} pad={self.spread_pad}")
                if side == "BUY" and limit >= bid_px * (1 - self.spread_pad):
                    is_executable = True
                    if _MDBG: print(f"[MATCH] EXEC LIMIT {side} {sym} limit={limit} bid={bid_px} ask={ask_px}")
                    base_price = limit if ord.get("age_ticks", 0) > 0 else min(ask_px, limit)
                elif side == "SELL" and limit <= ask_px * (1 + self.spread_pad):
                    is_executable = True
                    if _MDBG: print(f"[MATCH] EXEC LIMIT {side} {sym} limit={limit} bid={bid_px} ask={ask_px}")
                    base_price = limit if ord.get("age_ticks", 0) > 0 else max(bid_px, limit)
            elif ot == "SL":
                trigger = ord.get("trigger_price")
                if trigger is None or trigger <= 0:
                    trigger = limit
                if side == "BUY" and ask_px >= trigger * (1 - self.spread_pad):
                    ord["order_type"] = "LIMIT" if limit > 0 else "MARKET"
                    if limit > 0 and ask_px <= limit * (1 + self.spread_pad):
                        is_executable = True
                        base_price = ask_px
                    elif limit <= 0:
                        is_executable = True
                        base_price = ask_px
                elif side == "SELL" and bid_px <= trigger * (1 + self.spread_pad):
                    ord["order_type"] = "LIMIT" if limit > 0 else "MARKET"
                    if limit > 0 and bid_px >= limit * (1 - self.spread_pad):
                        is_executable = True
                        base_price = bid_px
                    elif limit <= 0:
                        is_executable = True
                        base_price = bid_px

            if ot == "SL" and ord["order_type"] != "SL":
                ot = ord["order_type"]

            if not is_executable:
                if ord.get("validity") == "IOC":
                    ord["order_status"] = "CANCELLED"
                    self._open_order_count = max(0, self._open_order_count - 1)
                    if oid in self._open_orders:
                        self._open_orders.remove(oid)
                continue

            # Track order resting age — incremented only after
            # the current tick is evaluated (so first tick uses age=0)

            absorb_limit_lots = int(random.uniform(*self.absorb_limit_lots))
            absorb_limit = absorb_limit_lots * lot_sz
            exec_qty = min(rem_qty, absorb_limit)

            # Phase A4: Probabilistic fill gate (not 100% of executable orders fill)
            _sym_spot_key = ord.get("_sym_spot_key") or _und_spot_key(ord.get("symbol", ""))
            spot = bid_ask.get(_sym_spot_key, bid_ask.get("_spot", 0)) if isinstance(bid_ask, dict) else 0
            fill_prob = self.fill_probability
            if ot == "MARKET":
                fill_prob = 1.0  # market orders always fill
            elif ot == "LIMIT":
                # Marketable limit orders: limit is at/better than current market,
                # meaning the order crosses the spread as a taker.
                is_marketable = (side == "BUY" and limit >= ask_px * (1 - self.spread_pad)) or (side == "SELL" and limit <= bid_px * (1 + self.spread_pad))
                if is_marketable and ord.get("age_ticks", 0) == 0:
                    # Marketable orders bypass OTM/IV gates — they are takers at
                    # the current market. Subject only to volume depth and queue.
                    fill_prob = 0.95 if fill_prob < 1.0 else 1.0
                else:
                    # Resting limit order: penalized by moneyness, IV, size, and age
                    strike = ord.get("_strike", 0)
                    if strike > 0 and spot > 0:
                        moneyness = abs(strike - spot) / spot
                        if moneyness > 0.02:
                            fill_prob *= 0.7
                    iv_val = ba.get("iv", 0)
                    if iv_val > 30:
                        fill_prob *= 0.8
                    # Apply configurable touch probability (default 0.5) to simulate queue priority & path variance
                    touch_prob = getattr(self, "cfg", {}).get("limit_touch_probability", 0.5)
                    fill_prob *= touch_prob
                # Size discount: large orders harder to fill (applies to all)
                if exec_qty > 200 * lot_sz:
                    fill_prob *= 0.9
                # Age-based queue-position: only in realistic mode (fill_prob < 1.0)
                if self.fill_probability < 1.0 and not is_marketable:
                    age = ord.get("age_ticks", 0) * self.age_scale
                    fill_prob *= min(1.0, 0.60 + 0.10 * age)  # base 60% -> first-tick fill ~54%
            ord["age_ticks"] = ord.get("age_ticks", 0) + 1
            if random.random() < fill_prob:
                # Proceed to fill matching the probability check
                pass
            else:
                if ord.get("validity") == "IOC":
                    ord["order_status"] = "CANCELLED"
                    self._open_order_count = max(0, self._open_order_count - 1)
                    if oid in self._open_orders:
                        self._open_orders.remove(oid)
                continue  # skip this fill this tick; order stays OPEN for next tick

            # Queue-position fractional fill: small orders don't capture full
            # available liquidity in one tick. Even at the front of the book,
            # other orders ahead in the queue absorb a share of the depth.
            if ot != "MARKET" and self.fill_probability < 1.0:
                queue_depth = random.uniform(0.3, 1.0)
                exec_qty = max(lot_sz, int(exec_qty * queue_depth / lot_sz) * lot_sz)

            # Taker adverse selection: slippage beyond the bid-ask spread.
            # PricingEngine already models realistic spread width; this is the
            # extra edge lost to adverse selection, which grows with volatility.
            # MARKET orders (especially stop-loss exits) face much higher
            # slippage during high-vol regimes (1-5% instead of 10 bps capped).
            iv_val = ba.get("iv", 0)
            rv_signal = ba.get("rv", 0)
            spread_width = max(0.05, ask_px - bid_px)
            mid_px = (ask_px + bid_px) / 2.0 if (ask_px + bid_px) > 0 else base_price
            spread_pct = spread_width / mid_px if mid_px > 0 else 0.01

            is_marketable_taker = False
            if ot == "LIMIT" and limit > 0:
                is_marketable_taker = ((side == "BUY" and limit >= ask_px) or (side == "SELL" and limit <= bid_px)) and ord.get("age_ticks", 0) == 0

            is_taker = (ot == "MARKET" or is_marketable_taker)
            if is_taker:
                # MARKET and Marketable LIMIT orders: dynamic slippage scaling with spread width to prevent double-penalizing
                if iv_val >= 35 or rv_signal >= 0.40:
                    impact_pct = spread_pct * random.uniform(0.3, 0.5)
                elif iv_val >= 28 or rv_signal >= 0.28:
                    impact_pct = spread_pct * 0.25
                elif iv_val >= 22:
                    impact_pct = spread_pct * 0.15
                else:
                    impact_pct = spread_pct * 0.08
            elif iv_val < 20:
                impact_pct = spread_pct * 0.05
            elif iv_val < 30:
                impact_pct = spread_pct * 0.08
            else:
                impact_pct = spread_pct * 0.12

            if side == "BUY":
                raw_fill = base_price * (1 + impact_pct)
            else:
                raw_fill = base_price * (1 - impact_pct)

            # Round against the trader: BUY up, SELL down
            if side == "BUY":
                fill_price = round(math.ceil((raw_fill - 1e-7) / 0.05) * 0.05, 2)
            else:
                fill_price = round(math.floor((raw_fill + 1e-7) / 0.05) * 0.05, 2)

            fill_price = max(0.05, fill_price)

            if (ot == "LIMIT" or ot == "SL") and limit > 0:
                if side == "BUY" and fill_price > limit:
                    fill_price = limit
                elif side == "SELL" and fill_price < limit:
                    fill_price = limit

            if fill_price > 0 and exec_qty > 0:
                self._settle_fill(oid, ord, sym, exp, pkey, side, fill_price, exec_qty)


        # Recompute margin used from open positions + blocked margin (Phase 1d)
        if getattr(self, "_force_margin_recalc", True):
            self._margin_blocked.clear()
            self._margin_blocked["_TOTAL"] = self.recalculate_total_margin()
            self._force_margin_recalc = False
        
        # Long options: premium debited from _cash, no additional margin required.
        # Short options: margin already tracked in _margin_blocked.
        # _margin_used kept at 0 since all option margin is handled via _margin_blocked.
        self._margin_used = 0.0

    def _settle_fill(self, oid, ord, sym, exp, pkey, side, fill_price, exec_qty):
        """Money-critical fill application shared by the ungrouped and grouped paths
        (RNG-free, verbatim extraction): order state, cash, transaction costs,
        position netting, fill events."""
        ord["filled_quantity"] += exec_qty
        ord["remaining_quantity"] -= exec_qty

        prev_val = ord["average_fill_price"] * (ord["filled_quantity"] - exec_qty)
        ord["average_fill_price"] = round((prev_val + (fill_price * exec_qty)) / ord["filled_quantity"], 2)

        if ord["remaining_quantity"] <= 0:
            ord["order_status"] = "FILLED"
            self._open_order_count = max(0, self._open_order_count - 1)
            if oid in self._open_orders:
                self._open_orders.remove(oid)
        else:
            ord["order_status"] = "PARTIALLY_FILLED"
            if ord.get("validity") == "IOC":
                ord["order_status"] = "CANCELLED"
                self._open_order_count = max(0, self._open_order_count - 1)
                if oid in self._open_orders:
                    self._open_orders.remove(oid)

        # Phase 1a: Short option margin blocking
        cost = fill_price * exec_qty
        if side == "SELL":
            self._cash += cost
        else:
            self._cash -= cost
        self._force_margin_recalc = True

        # Phase A2: Deduct realistic 2026 transaction costs from cash
        cm = self._cost_model if self._cost_model else {}
        if not ord.get("brokerage_charged", False):
            brokerage = cm.get("brokerage_per_order", 20.0)
            ord["brokerage_charged"] = True
        else:
            brokerage = 0.0

        # 2026 STT (0.15% on Options Sell Premium)
        stt = cm.get("stt_sell_options", 0.0015) * fill_price * exec_qty if side == "SELL" else 0

        # New NSE Flat Rate (0.03503% on Premium)
        exchange_cost = cm.get("exchange_txn_options", 0.0003503) * fill_price * exec_qty

        sebi = cm.get("sebi_turnover_fee", 0.000001) * fill_price * exec_qty
        ipft = cm.get("ipft_fee", 0.0000001) * fill_price * exec_qty

        # 18% GST applies to Brokerage, Exchange, and SEBI fees
        gst = cm.get("gst_pct", 0.18) * (brokerage + exchange_cost + sebi + ipft)

        stamp = cm.get("stamp_duty", 0.00003) * fill_price * exec_qty if side == "BUY" else 0
        clearing = cm.get("clearing_charges", 0.0)

        total_cost = brokerage + stt + exchange_cost + sebi + ipft + gst + stamp + clearing
        self._cash -= total_cost
        self._symbol_costs[sym] += total_cost

        # Phase 1b: Position overshoot → flip to opposite side.
        # Keyed by (sym, expiry) so different-expiry legs of one
        # trading_symbol net SEPARATELY (calendar correctness).
        pos = self._positions.get(pkey, {"symbol": sym, "expiry": exp, "quantity": 0, "side": side, "avg_price": 0.0})
        if pos["quantity"] == 0:
            pos["side"] = side
            pos["avg_price"] = fill_price
            pos["quantity"] = exec_qty
        elif pos["side"] == side:
            pos["avg_price"] = ((pos["avg_price"] * pos["quantity"]) + (fill_price * exec_qty)) / (pos["quantity"] + exec_qty)
            pos["quantity"] += exec_qty
        else:
            pos["quantity"] -= exec_qty
            if pos["quantity"] < 0:
                # Phase 1b: flip to opposite side
                pos["side"] = side
                pos["quantity"] = abs(pos["quantity"])
                pos["avg_price"] = fill_price
            elif pos["quantity"] == 0:
                pos = {"symbol": sym, "expiry": exp, "quantity": 0, "side": side, "avg_price": 0.0}
        pos["symbol"] = sym
        pos["expiry"] = exp
        self._positions[pkey] = pos

        # Clean up zero-blocked entries
        for s_key in list(self._margin_blocked.keys()):
            if self._margin_blocked[s_key] <= 0:
                del self._margin_blocked[s_key]

        event = {
            "growwOrderId": oid,
            "orderReferenceId": ord.get("reference_id", ""),
            "tradingSymbol": sym,
            "fillPrice": fill_price,
            "filledQty": exec_qty,
            "remainingQty": ord["remaining_quantity"],
            "orderStatus": ord["order_status"],
            "transactionType": side,
            "segment": ord.get("segment", "FNO"),
        }
        self._fill_events.append(event)
        sid = self._oid_to_sid.get(oid, "")
        self.trade_log.append({
            "timestamp": get_virtual_dt().isoformat(),
            "order_id": oid,
            "symbol": sym,
            "side": side,
            "qty": exec_qty,
            "price": fill_price,
            "type": "FILL",
            "strategy_id": sid,
            "total_cost": total_cost,
        })
        if globals().get("_VERBOSE_FILLS", False): print(f"  FILL {oid} {sym} {side} qty={exec_qty} px={fill_price:.2f} sid={sid}")

    # ── A1 atomic group fills ────────────────────────────────────────────────
    def _eval_group_member(self, oid, ord, bid_ask):
        """RNG-free executability/pricing eval for one grouped order.

        Mirrors the ungrouped tick() eval minus every probabilistic draw, so a
        whole group can be evaluated BEFORE any RNG is consumed. Returns
        {"executable", "base_price", "fill_prob", "ba", "bid", "ask"}.
        """
        sym = ord["symbol"]; exp = ord.get("_expiry", "")
        side = ord["side"]; ot = ord.get("order_type", "LIMIT"); limit = ord.get("price", 0)
        ba = bid_ask.get((sym, exp)) or bid_ask.get(sym, {})
        res = {"executable": False, "base_price": 0.0, "fill_prob": 0.0, "ba": ba, "bid": 0.0, "ask": 0.0}
        ltp = bid_px = ask_px = 0.0
        if not ba:
            if ot == "MARKET":
                strike = ord.get("_strike", 0) or 0
                _sk = ord.get("_sym_spot_key", "_spot_NIFTY")
                spot_val = bid_ask.get(_sk, bid_ask.get("_spot", strike if strike > 0 else 100))
                opt_type = ord.get("_opt_type", "CE")
                intrinsic = max(0.0, spot_val - strike) if opt_type == "CE" else max(0.0, strike - spot_val)
                ltp = bid_px = ask_px = max(0.05, intrinsic)
            else:
                return res  # missing symbol: LIMIT cannot price
        else:
            ltp = ba.get("ltp", 0); bid_px = ba.get("bid", ltp); ask_px = ba.get("ask", ltp)
        res["bid"], res["ask"] = bid_px, ask_px
        if ltp <= 0 and bid_px <= 0 and ask_px <= 0 and ot != "MARKET":
            return res
        age = ord.get("age_ticks", 0)
        if ot == "MARKET":
            res["executable"] = True
            res["base_price"] = ask_px if side == "BUY" else bid_px
            if res["base_price"] <= 0:
                res["base_price"] = 0.05
            res["fill_prob"] = 1.0
            return res
        if ot == "SL":
            trigger = ord.get("trigger_price")
            if trigger is None or trigger <= 0:
                trigger = limit
            if side == "BUY" and ask_px >= trigger * (1 - self.spread_pad):
                ord["order_type"] = "LIMIT" if limit > 0 else "MARKET"
                if limit <= 0 or ask_px <= limit * (1 + self.spread_pad):
                    res["executable"] = True
                    res["base_price"] = ask_px
            elif side == "SELL" and bid_px <= trigger * (1 + self.spread_pad):
                ord["order_type"] = "LIMIT" if limit > 0 else "MARKET"
                if limit <= 0 or bid_px >= limit * (1 - self.spread_pad):
                    res["executable"] = True
                    res["base_price"] = bid_px
            res["fill_prob"] = 1.0 if res["executable"] else 0.0
            return res
        # LIMIT
        if side == "BUY" and limit >= bid_px * (1 - self.spread_pad):
            res["executable"] = True
            res["base_price"] = limit if age > 0 else min(ask_px, limit)
        elif side == "SELL" and limit <= ask_px * (1 + self.spread_pad):
            res["executable"] = True
            res["base_price"] = limit if age > 0 else max(bid_px, limit)
        if not res["executable"]:
            return res
        fp = self.fill_probability
        is_marketable = (side == "BUY" and limit >= ask_px * (1 - self.spread_pad)) or \
                        (side == "SELL" and limit <= bid_px * (1 + self.spread_pad))
        if is_marketable and age == 0:
            fp = 0.95 if fp < 1.0 else 1.0
        else:
            strike = ord.get("_strike", 0)
            _sk = ord.get("_sym_spot_key", "_spot_NIFTY")
            spot = bid_ask.get(_sk, bid_ask.get("_spot", 0)) if isinstance(bid_ask, dict) else 0
            if strike > 0 and spot > 0 and abs(strike - spot) / spot > 0.02:
                fp *= 0.7
            if ba.get("iv", 0) > 30:
                fp *= 0.8
            fp *= getattr(self, "cfg", {}).get("limit_touch_probability", 0.5)
            if self.fill_probability < 1.0:
                fp *= min(1.0, 0.60 + 0.10 * age * self.age_scale)
        res["fill_prob"] = fp
        return res

    def _decide_group(self, gid, member_oids, bid_ask):
        """Evaluate all co-open members of a group and make ONE fill decision:
        all legs executable → one RNG draw at min(leg fill probs) decides the whole
        group; any leg not executable → nobody fills this tick. IOC members cancel
        together. A group stalled >1000 ticks is cancelled whole (structure can't
        complete; the sequencer's chase/abort path handles the fallout)."""
        evals = {}
        all_exec = True
        min_prob = 1.0
        for moid in member_oids:
            mord = self._orders.get(moid)
            if not mord or mord["order_status"] not in ("OPEN", "PARTIALLY_FILLED"):
                continue
            ev = self._eval_group_member(moid, mord, bid_ask)
            evals[moid] = ev
            mord["age_ticks"] = mord.get("age_ticks", 0) + 1
            if not ev["executable"]:
                all_exec = False
            else:
                min_prob = min(min_prob, ev["fill_prob"])
        decision = {"fill": False, "evals": evals, "queue_frac": 1.0}
        if evals and all_exec:
            decision["fill"] = random.random() < min_prob
        if decision["fill"]:
            # Deterministic absorb floor (min of the configured lot range): module
            # orders (1-6 lots) always clear it whole. Larger groups shrink by ONE
            # shared queue fraction so all legs stay proportionally balanced.
            needs_queue = False
            for moid in evals:
                mord = self._orders[moid]
                if mord["remaining_quantity"] > int(self.absorb_limit_lots[0]) * mord.get("_lot_sz", 65):
                    needs_queue = True
                    break
            if needs_queue and self.fill_probability < 1.0:
                decision["queue_frac"] = random.uniform(0.3, 1.0)
        else:
            live = [m for m in evals if self._orders.get(m, {}).get("order_status") in ("OPEN", "PARTIALLY_FILLED")]
            if any(self._orders.get(m, {}).get("validity") == "IOC" for m in live):
                for moid in live:
                    self.cancel_order(moid)
            elif any(self._orders.get(m, {}).get("age_ticks", 0) > 1000 for m in live):
                for moid in live:
                    self.cancel_order(moid)
        return decision

    def _apply_group_fill(self, oid, ord, ev, queue_frac):
        """Fill one grouped member per the group decision. Impact/slippage mirrors
        the ungrouped path but uses the deterministic midpoint of the high-vol
        impact band (no per-leg RNG — that asymmetry was the fabrication core)."""
        sym = ord["symbol"]; exp = ord.get("_expiry", ""); pkey = (sym, exp)
        side = ord["side"]; ot = ord.get("order_type", "LIMIT"); limit = ord.get("price", 0)
        lot_sz = ord.get("_lot_sz", 65)
        rem_qty = ord["remaining_quantity"]
        absorb_min = int(self.absorb_limit_lots[0]) * lot_sz
        exec_qty = min(rem_qty, absorb_min)
        if queue_frac < 1.0 and rem_qty > absorb_min:
            exec_qty = max(lot_sz, int(exec_qty * queue_frac / lot_sz) * lot_sz)
        exec_qty = min(exec_qty, rem_qty)
        ba = ev["ba"] or {}
        bid_px, ask_px, base_price = ev["bid"], ev["ask"], ev["base_price"]
        iv_val = ba.get("iv", 0)
        rv_signal = ba.get("rv", 0)
        spread_width = max(0.05, ask_px - bid_px)
        mid_px = (ask_px + bid_px) / 2.0 if (ask_px + bid_px) > 0 else base_price
        spread_pct = spread_width / mid_px if mid_px > 0 else 0.01
        if ot == "MARKET":
            if iv_val >= 35 or rv_signal >= 0.40:
                impact_pct = spread_pct * 0.4  # deterministic midpoint of the 0.3-0.5 band
            elif iv_val >= 28 or rv_signal >= 0.28:
                impact_pct = spread_pct * 0.25
            elif iv_val >= 22:
                impact_pct = spread_pct * 0.15
            else:
                impact_pct = spread_pct * 0.08
        elif iv_val < 20:
            impact_pct = spread_pct * 0.05
        elif iv_val < 30:
            impact_pct = spread_pct * 0.08
        else:
            impact_pct = spread_pct * 0.12
        raw_fill = base_price * (1 + impact_pct) if side == "BUY" else base_price * (1 - impact_pct)
        if side == "BUY":
            fill_price = round(math.ceil((raw_fill - 1e-7) / 0.05) * 0.05, 2)
        else:
            fill_price = round(math.floor((raw_fill + 1e-7) / 0.05) * 0.05, 2)
        fill_price = max(0.05, fill_price)
        if (ot == "LIMIT" or ot == "SL") and limit > 0:
            if side == "BUY" and fill_price > limit:
                fill_price = limit
            elif side == "SELL" and fill_price < limit:
                fill_price = limit
        if fill_price > 0 and exec_qty > 0:
            self._settle_fill(oid, ord, sym, exp, pkey, side, fill_price, exec_qty)

    def fill_atomic(self, legs: list[dict]) -> list[dict] | None:
        """DEPRECATED: DO NOT USE. Skips all transaction costs (brokerage, STT, exchange, GST, stamp, SEBI).
        Kept for reference only. Use tick()-based fills via OSM for accurate cost accounting.
        """
        raise NotImplementedError("fill_atomic() skips transaction costs — use OSM + tick() path instead")

    def get_order_list(self, segment: str = "FNO", page: int = 0, page_size: int = 25) -> dict:
        orders = [o for o in self._orders.values() if o.get("segment") == segment]
        return {"order_list": orders[page * page_size:(page + 1) * page_size]}

    def get_order_status(self, groww_order_id: str, segment: str = "FNO") -> dict:
        return self._orders.get(groww_order_id, {"order_status": "UNKNOWN"})

    def get_positions(self, segment: str = "FNO") -> dict:
        positions = []
        for key, pos in self._positions.items():
            if pos["quantity"] > 0:
                credit_qty = pos["quantity"] if pos["side"] == "SELL" else 0
                positions.append({
                    "trading_symbol": pos["symbol"],
                    "segment": segment,
                    "quantity": -pos["quantity"] if pos["side"] == "SELL" else pos["quantity"],
                    "credit_quantity": credit_qty,
                    "net_price": pos["avg_price"],
                    "expiry": pos.get("expiry", ""),
                })
        return {"positions": positions}

    def get_margin(self) -> dict:
        # Dynamic spread margin recalculation to avoid artificial margin halts
        if getattr(self, "_force_margin_recalc", True):
            self._margin_blocked.clear()
            self._margin_blocked["_TOTAL"] = self.recalculate_total_margin()
            self._force_margin_recalc = False
        total_blocked = self._margin_blocked.get("_TOTAL", 0.0)
        net_margin_used = self._margin_used + total_blocked
        return {
            "clear_cash": self._cash,
            "net_margin_used": net_margin_used,
            "collateral_used": total_blocked,
            "collateral_available": max(self._cash - net_margin_used, 0),
            "fno_margin_details": {"blocked_margin": total_blocked},
        }

    def get_fno_order_update(self) -> dict | None:
        return self._fill_events.pop(0) if self._fill_events else None

    def get_cash(self) -> float:
        return self._cash

    def available_cash(self) -> float:
        """Free cash minus blocked margin. Long premium is already debited from _cash at fill time."""
        if getattr(self, "_force_margin_recalc", True):
            self._margin_blocked.clear()
            self._margin_blocked["_TOTAL"] = self.recalculate_total_margin()
            self._force_margin_recalc = False
        return self._cash - self._margin_blocked.get("_TOTAL", 0.0)

    def get_equity(self, bid_ask: Optional[dict[str, dict]] = None) -> float:
        """Phase 1c: Mark-to-market equity using bid/ask."""
        ba = bid_ask or self._last_bid_ask
        equity = self._cash
        for key, pos in self._positions.items():
            if pos["quantity"] <= 0:
                continue
            sym = pos["symbol"]
            exp = pos.get("expiry", "")
            avg_px = pos.get("avg_price", 0)
            # Mark at bid for longs, ask for shorts. tuple-first quote lookup,
            # bare fallback for sentinel-era / partially-migrated safety.
            sym_ba = ba.get((sym, exp)) or ba.get(sym, {})
            mtm_px = avg_px
            if not sym_ba:
                last_sym_ba = (self._last_bid_ask.get((sym, exp)) or self._last_bid_ask.get(sym, {})) if hasattr(self, "_last_bid_ask") else {}
                if last_sym_ba and last_sym_ba.get("ltp", 0) > 0:
                    mtm_px = last_sym_ba.get("ltp")
                else:
                    import strategy as st
                    und = st.underlying_of(sym, getattr(self, "cfg", None) or None, default=None)
                    if und is not None and sym.endswith(("CE", "PE")):
                        opt_type = sym[-2:]
                        strike = _parse_strike_from_symbol(sym)
                        if strike > 0:
                            strike_val = str(int(strike)) if strike == int(strike) else str(strike)
                            _sym_spot_key = f"_spot_{und}"
                            spot_val = ba.get(_sym_spot_key, ba.get("_spot", self._last_bid_ask.get(_sym_spot_key, self._last_bid_ask.get("_spot", strike))))
                            otm_pct = abs(strike - spot_val) / spot_val
                            import strategy as st
                            _dotm = getattr(self, "cfg", {}).get("DEEP_OTM", {}) or st.CFG.get("DEEP_OTM", {})
                            is_otm = (opt_type == "CE" and strike > spot_val) or (opt_type == "PE" and strike < spot_val)
                            if otm_pct > _dotm.get("moneyness_threshold", 0.05) and is_otm:
                                if pos["side"] == "BUY":
                                    mtm_px = 0.05
                                else:
                                    mtm_px = 0.05
                            else:
                                intrinsic = max(0.0, spot_val - strike) if opt_type == "CE" else max(0.0, strike - spot_val)
                                if pos["side"] == "BUY":
                                    mtm_px = max(0.05, intrinsic)
                                else:  # SELL
                                    mtm_px = max(0.05, intrinsic)
            
            if pos["side"] == "BUY":
                mtm_px = sym_ba.get("bid") or mtm_px
                equity += pos["quantity"] * mtm_px
            else:  # SELL
                mtm_px = sym_ba.get("ask") or mtm_px
                equity -= pos["quantity"] * mtm_px
        return equity


# ──────────────────────────────────────────────────────────────────────
# MockGrowwFeed
# ──────────────────────────────────────────────────────────────────────


__all__ = [n for n in dir() if not n.startswith('__')]
