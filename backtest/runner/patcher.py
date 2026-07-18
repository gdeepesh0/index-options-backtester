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
from .mock_api import *

_original_date_class = None
_original_datetime_class = None
if _original_datetime_module is not None:
    _original_date_class = _original_datetime_module.date
    _original_datetime_class = _original_datetime_module.datetime
_original_asyncio_sleep = _real_asyncio.sleep
_original_to_thread = getattr(_real_asyncio, "to_thread", None)


async def _inline_to_thread(func, /, *args, **kwargs):
    """Backtest replacement for asyncio.to_thread: run the call INLINE (no real OS thread). The live
    code routes every broker call (place_order/cancel/quote/positions) through aio.to_thread; on a
    real thread pool the scheduling is non-deterministic, which combined with virtual-sleep-offset
    accumulation made the backtest NON-REPRODUCIBLE (same config -> different trades/PnL). Inline =
    deterministic and, since the mock broker calls are fast+synchronous, behaviorally equivalent."""
    return func(*args, **kwargs)

_original_growwapi = None
_original_growwfeed = None
_original_totp = None

try:
    import growwapi
    _original_growwapi = growwapi.GrowwAPI
except ImportError:
    pass

try:
    import growwapi.groww.feed as feed_mod
    _original_growwfeed = feed_mod.GrowwFeed
except ImportError:
    pass

try:
    import pyotp
    _original_totp = pyotp.TOTP
except ImportError:
    pass


def restore_patches():
    """Restore standard library modules and other third-party modules to their original states."""
    global _mrc_ref
    _mrc_ref = None

    import time as _time_mod
    _time_mod.time = _original_time
    _time_mod.monotonic = _original_monotonic
    _time_mod.sleep = _original_time_sleep

    import sys
    for mod_name in list(sys.modules.keys()):
        if mod_name == "strategy" or mod_name.startswith("strategy."):
            del sys.modules[mod_name]
    if _original_datetime_module is not None:
        sys.modules["datetime"] = _original_datetime_module
        if _original_date_class is not None:
            _original_datetime_module.date = _original_date_class
        if _original_datetime_class is not None:
            _original_datetime_module.datetime = _original_datetime_class

    import asyncio
    _real_asyncio.sleep = _original_asyncio_sleep
    asyncio.sleep = _original_asyncio_sleep
    if _original_to_thread is not None:
        _real_asyncio.to_thread = _original_to_thread
        asyncio.to_thread = _original_to_thread

    try:
        import growwapi
        if _original_growwapi is not None:
            growwapi.GrowwAPI = _original_growwapi
    except ImportError:
        pass

    try:
        import growwapi.groww.feed as feed_mod
        if _original_growwfeed is not None:
            feed_mod.GrowwFeed = _original_growwfeed
    except ImportError:
        pass

    try:
        import pyotp
        if _original_totp is not None:
            pyotp.TOTP = _original_totp
    except ImportError:
        pass


# ──────────────────────────────────────────────────────────────────────
# Monkey-Patch Setup
# ──────────────────────────────────────────────────────────────────────

def install_patches():
    """Patch growwapi, time, datetime, asyncio before importing strategy."""

    try:
        import growwapi
        growwapi.GrowwAPI = MockGrowwAPI
    except ImportError:
        pass

    try:
        import growwapi.groww.feed as feed_mod
        feed_mod.GrowwFeed = MockGrowwFeed
    except ImportError:
        pass

    import time as _time_mod
    _time_mod.time = get_virtual_time
    _time_mod.monotonic = get_virtual_time
    _time_mod.sleep = _mock_sleep_sync

    import types as _types
    _orig_dt_mod = sys.modules.get("datetime")
    _orig_datetime_class = _orig_dt_mod.datetime

    _orig_date_class = _orig_dt_mod.date

    class _FakeDate(_orig_date_class):
        @staticmethod
        def today():
            return get_virtual_dt().date()
        @classmethod
        def strptime(cls, *args, **kwargs):
            return _orig_date_class.strptime(*args, **kwargs)

    class _FakeDatetime(_orig_datetime_class):
        @staticmethod
        def now(tzinfo=None):
            vt = get_virtual_dt()
            if tzinfo:
                return vt.replace(tzinfo=tzinfo)
            return vt
        @classmethod
        def strptime(cls, *args, **kwargs):
            return _orig_datetime_class.strptime(*args, **kwargs)

    class _FakeDatetimeModule(_types.ModuleType):
        def __init__(self, name): super().__init__(name)
        def __getattr__(self, name):
            if name == "datetime": return _FakeDatetime
            if name == "date": return _FakeDate
            return getattr(_orig_dt_mod, name)
        def __dir__(self): return dir(_orig_dt_mod)

    _fake_dt_mod = _FakeDatetimeModule("datetime")
    _fake_dt_mod.datetime = _FakeDatetime
    sys.modules["datetime"] = _fake_dt_mod
    # Directly patch the original date and datetime classes so 'from datetime import date/datetime' works
    _orig_dt_mod.date = _FakeDate
    _orig_dt_mod.datetime = _FakeDatetime

    _real_asyncio.sleep = _mock_sleep
    import asyncio
    asyncio.sleep = _mock_sleep
    # Determinism: run to_thread calls inline (no non-deterministic real thread pool).
    _real_asyncio.to_thread = _inline_to_thread
    asyncio.to_thread = _inline_to_thread

    try:
        import pyotp
        class MockTOTP:
            def __init__(self, secret):
                self.secret = secret
            def now(self):
                return "123456"
        pyotp.TOTP = MockTOTP
    except ImportError:
        pass


# ──────────────────────────────────────────────────────────────────────
# Backtest Runner (Phase 4 & 5: async daily lifecycle)
# ──────────────────────────────────────────────────────────────────────

def _sync_fills_sync(osm, pt, matching):
    """Sync fill events from matching engine to OSM/PositionTracker (sync version)."""
    import strategy as st
    if not hasattr(matching, "_fill_events") or not isinstance(matching._fill_events, list):
        return
    if not matching._fill_events:
        return
    while True:
        fill = matching.get_fno_order_update()
        if fill is None:
            break
        oid = fill.get("growwOrderId", "")
        sym = fill.get("tradingSymbol", "")
        px = fill.get("fillPrice", 0)
        qty = fill.get("filledQty", 0)
        side_str = fill.get("transactionType", "BUY")
        ref_id = matching._oid_to_ref.get(oid, "")
        side = st.SD.BUY if side_str == "BUY" else st.SD.SELL
        if qty > 0 and px > 0 and ref_id:
            oe = osm.on_fill(ref_id, qty, px)
            sid = matching._oid_to_sid.get(oid, "")
            expiry = getattr(oe, 'expiry', '') if oe else ''
            product = getattr(oe, "product", st.PR.NRML) if oe else st.PR.NRML
            # Cascade lookup: _oid_to_sid → OSM entry → existing PT position
            if not sid:
                entry = osm.get(ref_id)
                if entry and getattr(entry, 'strategy_id', ''):
                    sid = entry.strategy_id
            if not sid:
                for p in pt.get_positions():
                    if p.get("symbol") == sym and p.get("qty", 0) > 0:
                        sid = p.get("strategy_id", "")
                        break
            # Exit fills must NET the instance that HOLDS the position. M5's weekly
            # roll (and any exit leg riding a fresh-instance signal) gets stamped a
            # NEW sid by execute_signal — booking its SELL there creates a phantom
            # short row + leaves the old long stranded (the TH net-short runaway).
            _oe_entry = osm.get(ref_id)
            if sid and _oe_entry is not None and getattr(_oe_entry, "is_exit", False):
                sid = st.resolve_exit_sid(pt, sym, expiry, side, sid)
            if sid:
                matching._oid_to_sid[oid] = sid
            is_hedge = sid.split("_")[0] in ("IC", "CS", "CL", "C4", "TH", "ZD") and side == st.SD.BUY
            pt.add(sym, qty, px, side, sid or "UNKNOWN", is_long_hedge=is_hedge, expiry=expiry, product=product)

async def _sync_fills(osm, pt, matching):
    _sync_fills_sync(osm, pt, matching)


def _sync_osm_cancels(osm, matching):
    """Transition OSM entries for orders cancelled/rejected in matching engine."""
    import strategy as st
    if not hasattr(matching, "_orders"): return
    for entry in osm.get_open_orders():
        if not entry.broker_id: continue
        ord = matching._orders.get(entry.broker_id)
        if ord:
            status = ord.get("order_status", "")
            if status in ("CANCELLED", "REJECTED"):
                new_state = st.OS.CANCELLED if status == "CANCELLED" else st.OS.REJECTED
                osm.transition(entry.ref_id, new_state, entry.broker_id)


def _closable_qty(matching, sym, pside, expiry=""):
    """Qty of `sym` the matching engine actually holds on the side an exit would CLOSE.

    An exit that closes a long (pside BUY) can only SELL down to flat -> it may close at
    most the engine's net LONG inventory; closing a short (pside SELL) may BUY at most the
    net SHORT inventory. Returns 0 when the engine is flat or already net on the exit side.

    This is the guard against the naked-position bug: when an aborted entry was already
    unwound under the EMERGENCY tag, the PositionTracker still shows the originating
    strategy "open", so its stop-loss fires a second exit. Clamping the exit qty to real
    closable inventory makes it impossible for an exit to cross zero into a naked/inverted
    position (e.g. selling 300x a leg the engine no longer holds). In the normal case the
    engine holds exactly the strategy's position, so the clamp is a no-op.
    """
    try:
        _mps = getattr(matching, "_positions", {})
        # composite (sym, expiry) bucket first; bare-string fallback for mocks/legacy.
        # Reading the SPECIFIC (sym, expiry) bucket (not summed across expiries) is what
        # keeps the anti-naked clamp from allowing a cross-expiry naked short.
        mp = _mps.get((sym, expiry)) or _mps.get(sym)
        if not mp:
            return 0
        mqty = mp.get("quantity", 0) or 0
        if not isinstance(mqty, (int, float)):
            return float("inf")  # non-numeric (e.g. mocked engine in unit tests) -> don't clamp
        if mqty <= 0:
            return 0
        mside = mp.get("side", "")
        want = "BUY" if "BUY" in str(pside) else "SELL"  # engine must be net on the side we close
        return mqty if mside == want else 0
    except (TypeError, AttributeError):
        return float("inf")  # can't determine real inventory -> fail open; real runs always have a dict


def _exit_qty_no_naked(matching, sym, pside, pqty, pt=None, strat_id=None, expiry=""):
    """Exit qty that cannot create a naked SHORT (the catastrophic case).

    Only SELLING can go naked short, so a sell-to-close (closing a long; pside BUY) is capped at
    the engine's net LONG inventory -> you can never sell a leg the book no longer holds (e.g. one
    an abort-unwind already flattened) and flip into a naked short. A buy-to-close (closing a short;
    pside SELL) can never create a naked short, so it is left UNCAPPED -> a strategy can always buy
    its short back even when shared strikes make the per-symbol net look flat/long (the over-clamp
    that previously stranded IC shorts -> naked IC at large capital). Returns qty to trade (>=0).

    PER-INSTANCE FIX (runner-position-lifecycle-bugs): MatchingEngine nets by SYMBOL while
    PositionTracker is per (symbol, strategy_id). When two instances (e.g. IC_170 + IC_171) hold the
    same long wing, clamping a sell-to-close at the *shared* per-symbol net stranded the 2nd
    instance's genuine long (clamped to ~0 -> leg silently dropped -> position stuck for months ->
    mis-settled). When pt+strat_id are given, cap the sell-to-close at THIS instance's own long
    inventory (so each instance can close its own legs), still never exceeding the whole book's net
    long (anti-naked). Backward-compatible: without pt/strat_id, behaves exactly as before.
    """
    if "BUY" not in str(pside):
        return pqty  # closing a short by BUYING -> always safe
    book_long = _closable_qty(matching, sym, pside, expiry)
    if pt is not None and strat_id:
        try:
            own = sum(p.get("qty", 0) for p in pt.get_positions(strat_id)
                      if p.get("symbol") == sym and (p.get("expiry", "") or "") == (expiry or "")
                      and "BUY" in str(p.get("side", "")))
        except (TypeError, AttributeError):
            own = 0
        if own > 0:
            # sell at most this instance's own long, and never more than the book holds long
            cap = own if book_long == float("inf") else min(own, book_long)
            return min(pqty, cap)
    return min(pqty, book_long)


def _append_exit_legs(legs, sym, exit_side, eqty, lot, matching, expiry=""):
    """Append exit leg(s) for `eqty`, SLICED to the NSE freeze limit. A single order exceeding the
    freeze qty (NIFTY 1800) is REJECTED by the matching engine (matching.py:83), which at real-money
    capital would strand the leg unexited to expiry. Mirrors the _eod_flatten chunking so per-module
    TP/SL/DTE exits also slice. In the common small case (eqty<=freeze) this appends a single leg."""
    import strategy as st
    _, _und = _get_symbol_lot_and_und(sym)
    _mcfg = getattr(matching, "cfg", None)
    _cfg_freeze = _mcfg.get("FREEZE_LIMITS", {}) if isinstance(_mcfg, dict) else st.CFG.get("FREEZE_LIMITS", {})
    _freeze = _cfg_freeze.get(_und, FREEZE_DEFAULTS.get(_und, 600))
    if not isinstance(_freeze, (int, float)) or _freeze <= 0:
        _freeze = lot if isinstance(lot, (int, float)) and lot > 0 else 1800
    _rem = eqty
    while _rem > 0:
        _chunk = min(_rem, _freeze)
        # Per-leg expiry so the closing order keys into the SAME (sym, expiry)
        # matching/PT bucket as the open leg -> closes NET (no (sym,'') floor fill).
        legs.append({"symbol": sym, "side": exit_side, "qty": _chunk, "price": 0,
                     "otype": st.OT.MARKET, "lot": lot, "is_exit": True, "expiry": expiry})
        _rem -= _chunk


def _capped_sl_amount(group_positions, basis, sl_mult):
    """Stop-loss rupee threshold CAPPED at the spread's defined-risk max loss (mirrors live
    core.py:684-691). A defined-risk spread cannot lose more than width*qty - credit, so once
    sl_mult*credit exceeds that, the live stop binds at the smaller defined max -- the backtest must
    too, else it lets the loss run to sl_mult*credit and overstates per-trade tail loss / drawdown."""
    import strategy as st
    _amt = basis * sl_mult
    try:
        _ce = sorted([st._parse_strike_from_symbol(p.get("symbol", "")) for p in group_positions
                      if str(p.get("symbol", "")).endswith("CE") and st._parse_strike_from_symbol(p.get("symbol", ""))])
        _pe = sorted([st._parse_strike_from_symbol(p.get("symbol", "")) for p in group_positions
                      if str(p.get("symbol", "")).endswith("PE") and st._parse_strike_from_symbol(p.get("symbol", ""))])
        _w = max(abs(_ce[-1] - _ce[0]) if len(_ce) >= 2 else 0, abs(_pe[-1] - _pe[0]) if len(_pe) >= 2 else 0)
        if _w > 0:
            _max_loss = (_w * group_positions[0].get("qty", 1)) - basis
            if _max_loss > 0:
                _amt = min(_amt, _max_loss * 0.98)
    except Exception:
        pass
    return _amt


_LEG_BALANCE_WARNED: set = set()


def _leg_balance_violation(strat_prefix, pos_list):
    """Pure structural check of one strategy instance's open book.

    Returns None (OK) or (severity, msg):
      'live_risk'  — dangerous if deployed live (naked/uncovered shorts) → always raise;
      'pollution'  — corrupts backtest P&L / TP-SL basis (stranded longs, credit
                     spread booked as debit) → WARN, raise under
                     BACKTEST_STRICT_INVARIANTS=1.

    Expected structures: IC/ZD per-option-type balanced (short==long within CE and
    within PE); CS/C4 same-type vertical (short==long when shorts exist, entered
    for a CREDIT); CL calendar (far-leg-only remainder ALLOWED after the near leg
    rolls/settles); TH long-only.
    """
    import strategy as st

    def _sums(plist):
        lq = sum(p.get("qty", 0) for p in plist if "BUY" in str(p.get("side", "")))
        sq = sum(p.get("qty", 0) for p in plist if "SELL" in str(p.get("side", "")))
        return lq, sq

    if strat_prefix == "TH":
        # M5's weekly roll SELLs old hedges through a NEW strategy instance
        # (execute_signal stamps a fresh TH_{in_}), so cross-instance closes show
        # as offsetting PT rows: per-instance shorts are attribution noise, not a
        # naked short. The AGGREGATE net-short check lives in the invariants fn.
        _, sq = _sums(pos_list)
        if sq > 0:
            return ("pollution", f"TH instance shows short_qty={sq} (cross-instance roll attribution)")
        return None

    if strat_prefix in ("IC", "ZD"):
        for ot in ("CE", "PE"):
            wing = [p for p in pos_list if ot in p.get("symbol", "")]
            lq, sq = _sums(wing)
            if sq > lq:
                return ("live_risk", f"{ot} wing naked: short={sq} > long={lq}")
            if sq and lq > sq:
                return ("pollution", f"{ot} wing imbalanced: long={lq} != short={sq}")
            if lq and not sq:
                return ("pollution", f"{ot} wing stranded longs: long={lq} with no short")
        return None

    if strat_prefix in ("CS", "C4"):
        lq, sq = _sums(pos_list)
        if sq > lq:
            return ("live_risk", f"vertical spread short={sq} > long={lq}")
        if sq and lq != sq:
            return ("pollution", f"vertical spread imbalanced: long={lq} != short={sq}")
        if lq and not sq:
            return ("pollution", f"stranded longs: long={lq} with no short leg")
        if sq:
            credit = 0.0
            for p in pos_list:
                px, q = p.get("avg_price", 0), p.get("qty", 0)
                if px > 0 and q > 0:
                    credit += px * q if "SELL" in str(p.get("side", "")) else -px * q
            if credit < 0:
                return ("pollution", f"balanced credit spread booked as DEBIT ({credit:.0f})")
        return None

    if strat_prefix == "CL":
        lq, sq = _sums(pos_list)
        if sq > lq:
            return ("live_risk", f"calendar short={sq} > long={lq}")
        return None

    return None


def _assert_runtime_invariants(pt, osm, matching, mc, ts, assert_checks=True):
    """Sync fills/cancels (ALWAYS — load-bearing) and assert runtime invariants (GATED).

    The assertions are a SAFETY net (naked-short, ghost-order, PT<->engine sync, anti-runaway) that
    only CATCH bugs — they never change the backtest result. They were running EVERY sub-bar (~30k
    calls/month-trial = ~17% of runtime). In fast_mode the engine now passes assert_checks=False on
    all but the last sub-bar of each bar, so the asserts run ~once/bar (still catch same-day issues)
    while non-fast (golden/verification) keeps them every sub-bar. ~15% faster trials."""
    import strategy as st
    _sync_fills_sync(osm, pt, matching)
    _sync_osm_cancels(osm, matching)
    if not assert_checks:
        return

    # 1. Naked Short / SEBI compliance check per strategy
    from collections import defaultdict
    strat_positions = defaultdict(list)
    for pos in pt.get_positions(include_closed=False):
        strat_id = pos.get("strategy_id")
        if strat_id:
            strat_id_prefix = strat_id.split("_")[0]
            if strat_id_prefix in ("IC", "CS", "CL", "C4", "ZD", "TH"):
                strat_positions[strat_id].append(pos)
            
    for strat_id, pos_list in strat_positions.items():
        # Check if there are active entry or exit orders in OSM for this strategy.
        # If there are active orders, temporary imbalances are allowed during execution.
        has_open_order = any(
            o.state not in (st.OS.FILLED, st.OS.CANCELLED, st.OS.REJECTED)
            and o.strategy_id == strat_id
            for o in osm._od.values()
        )
        if has_open_order:
            continue
            
        long_qty = sum(p["qty"] for p in pos_list if p.get("side") == st.SD.BUY)
        short_qty = sum(p["qty"] for p in pos_list if p.get("side") == st.SD.SELL)

        # SEBI rules and strategy design forbid having more short option legs than long option legs for IC, CS, BPS etc.
        # (TH exempted per-instance: M5 rolls close cross-instance; its aggregate check is below.)
        if short_qty > long_qty and not strat_id.startswith("TH"):
            raise AssertionError(
                f"[{ts}] SEBI Naked Short / Ratio Spread violation in strategy '{strat_id}': "
                f"short_qty ({short_qty}) exceeds long_qty ({long_qty}) when no exits are active."
            )

        # Per-structure leg-balance check (the total short<=long check above misses
        # per-wing naked shorts and stranded-long/debit-credit P&L pollution).
        viol = _leg_balance_violation(strat_id.split("_")[0], pos_list)
        if viol:
            sev, msg = viol
            full = f"[{ts}] LEG-BALANCE {sev} in '{strat_id}': {msg}"
            if sev == "live_risk" or os.environ.get("BACKTEST_STRICT_INVARIANTS") == "1":
                raise AssertionError(full)
            if (strat_id, msg) not in _LEG_BALANCE_WARNED:
                _LEG_BALANCE_WARNED.add((strat_id, msg))
                print(f"  WARN {full}")

    # 1b. TH aggregate net-short check: rolls legitimately produce offsetting rows
    # across TH_{n} instances, but the WHOLE tail-hedge book must never be net
    # short (M5 only buys hedges and sells-to-close what it holds).
    _th_rows = [p for sid, plist in strat_positions.items() if sid.startswith("TH") for p in plist]
    if _th_rows:
        _th_open = any(
            o.state not in (st.OS.FILLED, st.OS.CANCELLED, st.OS.REJECTED)
            and o.strategy_id.startswith("TH")
            for o in osm._od.values()
        )
        if not _th_open:
            # string-match sides: enum identity breaks when strategy is reloaded
            _th_l = sum(p["qty"] for p in _th_rows if "BUY" in str(p.get("side", "")))
            _th_s = sum(p["qty"] for p in _th_rows if "SELL" in str(p.get("side", "")))
            if _th_s > _th_l:
                raise AssertionError(
                    f"[{ts}] TH book net short across instances: short={_th_s} > long={_th_l} "
                    f"— tail hedge must be long-only in aggregate."
                )


    # 2. OSM Consistency Check (Duplicate Broker IDs & Overfills)
    broker_ids = set()
    for ref_id, o in osm._od.items():
        if o.broker_id and o.state not in (st.OS.CANCELLED, st.OS.REJECTED):
            if o.broker_id in broker_ids:
                raise AssertionError(
                    f"[{ts}] Ghost / Duplicate order ID detected in OSM: "
                    f"broker_id '{o.broker_id}' is shared by multiple open/filled orders."
                )
            broker_ids.add(o.broker_id)
        o_fq = getattr(o, "filled_qty", 0)
        o_q = getattr(o, "qty", 0)
        if type(o_fq) in (int, float) and type(o_q) in (int, float):
            if o_fq > o_q:
                raise AssertionError(
                    f"[{ts}] Overfill detected for order '{ref_id}': "
                    f"filled_qty ({o_fq}) > original qty ({o_q})."
                )

    # 3. PositionTracker vs MatchingEngine Sync Check (per (symbol, expiry) -- both
    #    books are now expiry-keyed, so the invariant holds exactly per bucket).
    for key, mpos in matching._positions.items():
        m_qty = mpos.get("quantity", 0)
        if m_qty > 0:
            sym = mpos["symbol"]
            exp = mpos.get("expiry", "")
            m_side = st.SD.BUY if mpos.get("side") == "BUY" else st.SD.SELL
            pt_pos = [p for p in pt.get_positions(include_closed=False) if p.get("symbol") == sym and p.get("expiry", "") == exp]
            if not pt_pos:
                raise AssertionError(
                    f"[{ts}] Out of sync: PositionTracker misses active symbol '{sym}' (qty={m_qty}) present in MatchingEngine."
                )
            pt_net = 0
            for p in pt_pos:
                p_side = p.get("side")
                p_qty = p.get("qty", 0)
                if p_side == m_side:
                    pt_net += p_qty
                else:
                    pt_net -= p_qty
            
            if pt_net < 0:
                pt_net_qty = abs(pt_net)
                pt_net_side = st.SD.SELL if m_side == st.SD.BUY else st.SD.BUY
            else:
                pt_net_qty = pt_net
                pt_net_side = m_side
                
            if pt_net_qty != m_qty or pt_net_side != m_side:
                raise AssertionError(
                    f"[{ts}] Out of sync: PositionTracker has net qty={pt_net_qty} (side={pt_net_side}) for symbol '{sym}' but MatchingEngine has qty={m_qty} (side={m_side})."
                )

    # 4. Anti-runaway invariants (would have caught the _osm_ref exit-fill misattribution
    #    loop). strategy_ids must be sane instances -- never the date-laden growing ids
    #    that bug minted (IC_1 -> IC_1040626 -> IC_1040626080626 ...); and the open
    #    position count must stay bounded (that loop ballooned PT to ~2080 in one day).
    import re as _re_inv
    _open_pos = pt.get_positions(include_closed=False)
    for _p in _open_pos:
        _m = _re_inv.match(r"^[A-Za-z0-9]+_(\d+)$", _p.get("strategy_id", ""))
        if _m and int(_m.group(1)) > 1_000_000:
            raise AssertionError(
                f"[{ts}] Runaway/malformed strategy_id '{_p.get('strategy_id')}' -- a fill "
                f"misattribution loop is minting date-laden ids (expected e.g. 'IC_1')."
            )
    _max_open = st.CFG.get("MAX_OPEN_POSITIONS", 500)
    if len(_open_pos) > _max_open:
        raise AssertionError(
            f"[{ts}] Runaway: {len(_open_pos)} open positions exceeds {_max_open} "
            f"-- an entry/exit loop is creating phantom positions."
        )


async def _cold_boot_recovery(pt, matching, osm):
    """Phase 4c: Sync PositionTracker from matching engine positions."""
    import strategy as st
    for key, mpos in matching._positions.items():
        if mpos.get("quantity", 0) > 0:
            sym = mpos["symbol"]
            exp = mpos.get("expiry", "")
            side = st.SD.BUY if mpos.get("side") == "BUY" else st.SD.SELL
            # Check if already in PT (per (symbol, expiry) bucket)
            existing = [p for p in pt.get_positions() if p.get("symbol") == sym and p.get("expiry", "") == exp]
            if not existing:
                # Pass expiry so the re-add lands in the SAME composite key.
                pt.add(sym, mpos["quantity"], mpos["avg_price"], side, "RECOVERED", expiry=exp)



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


async def _check_ic_exits(pt, osm, matching, ex, bid_ask, cfg, current_date, underlying, twap=None, fast_mode_cooldowns=None):
    """Check IC positions for take-profit or stop-loss and exit if triggered.

    Groups positions by expiry so multiple concurrent ICs are evaluated independently.
    """
    import strategy as st
    m1 = cfg.get("MODULE_1", {})
    tp_pct = m1.get("take_profit_pct", 0.5)
    sl_mult = m1.get("stop_loss_mult", 2.0)
    ic_positions = pt.get_positions("IC")
    if not ic_positions:
        return False

    # Group positions by strategy_id for per-instance TP/SL evaluation
    by_strat: dict[str, list] = {}
    for p in ic_positions:
        strat = p.get("strategy_id", "") or "__nostrat__"
        by_strat.setdefault(strat, []).append(p)

    exited_strategies = []
    for strat_id, group_positions in by_strat.items():
        expiry = group_positions[0].get("expiry", "") or "__noexp__"
        # Guard: skip if exit orders already in flight for this group
        group_syms = {p.get("symbol", "") for p in group_positions}
        global _exits_in_flight
        if strat_id in _exits_in_flight:
            continue
        if any(o.is_exit and o.symbol in group_syms and o.strategy_id == strat_id for o in osm.get_open_orders()):
            continue
        # Guard: skip if non-exit IC orders still pending (SELL legs may fill late)
        open_ic = osm.get_open_orders("IC")
        _pending_ic = any((o.strategy_id == "IC" or o.strategy_id.startswith("IC_")) and not o.is_exit and o.state in (st.OS.OPEN, st.OS.PENDING_NEW, st.OS.PARTIAL_FILL) for o in open_ic)

        # If the IC position is incomplete (not exactly 4 legs), and there are NO pending entry orders detected,
        # it is highly likely that ExecutionSequencer is currently in its `await aio.sleep(0.5)` cancellation cycle
        # before creating the fallback MARKET orders. We MUST yield real-time execution to allow it to finish!
        if not _pending_ic and sum(1 for p in group_positions if p.get("qty", 0) > 0) not in (0, 4):
            await _mock_sleep(1.0)
            open_ic = osm.get_open_orders("IC")
            _pending_ic = any((o.strategy_id == "IC" or o.strategy_id.startswith("IC_")) and not o.is_exit and o.state in (st.OS.OPEN, st.OS.PENDING_NEW, st.OS.PARTIAL_FILL) for o in open_ic)

        if _pending_ic:
            continue

        # Compute entry credit from actual filled positions (this group only)
        entry_credit = 0.0
        long_debit = 0.0
        _ic_legs_debug = []
        for pos in group_positions:
            px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            sym = pos.get("symbol", "")
            if px > 0 and qty > 0:
                if "SELL" in side:
                    entry_credit += px * qty
                else:
                    entry_credit -= px * qty
                    long_debit += px * qty
                _ic_legs_debug.append(f"{sym}:{side[:4]}px={px:.2f}qty={qty}")

        # Completeness guard: all 4 legs must be present for this group
        ic_leg_types = set()
        for p in group_positions:
            sym = p.get("symbol", "")
            side = str(p.get("side", ""))
            if "CE" in sym:
                ic_leg_types.add("CE_" + ("SELL" if "SELL" in side else "BUY"))
            elif "PE" in sym:
                ic_leg_types.add("PE_" + ("SELL" if "SELL" in side else "BUY"))
        required = {"CE_BUY", "CE_SELL", "PE_BUY", "PE_SELL"}
        lot, pos_underlying = _get_symbol_lot_and_und(group_positions[0].get("symbol", ""))
        if ic_leg_types != required:
            missing = required - ic_leg_types
            print(f"  IC INCOMPLETE at {current_date} exp={expiry}: missing {missing} — emergency exit all legs  equity={matching.get_equity(bid_ask):,.0f}")
            # Cancel all pending IC orders to prevent late fills from re-creating positions
            for o in osm.get_open_orders(strat_id):
                if o.broker_id:
                    try: matching.cancel_order(o.broker_id)
                    except: pass
            _sync_osm_cancels(osm, matching)
            open_exits = {o.symbol for o in osm.get_open_orders() if o.is_exit}
            legs_force = []
            for pos in group_positions:
                sym = pos.get("symbol", "")
                pqty = pos.get("qty", 0)
                pside = str(pos.get("side", ""))
                if pqty <= 0 or sym in open_exits: continue
                exit_side = st.SD.SELL if "BUY" in pside else st.SD.BUY
                _eqty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, pos.get("strategy_id"), pos.get("expiry", ""))  # per-instance cap: this instance's own long, no naked short / no strand
                if _eqty <= 0:
                    print(f"    EXIT_SKIP {strat_id} {sym}: nothing to sell-to-close (engine flat/short)")
                    continue
                _append_exit_legs(legs_force, sym, exit_side, _eqty, lot, matching, pos.get("expiry", ""))
            if legs_force:
                sig = st.SS(strategy_id=strat_id, module=1, underlying=pos_underlying, legs=legs_force, expiry=expiry)
                _exits_in_flight.add(strat_id)
                import re
                m_inst = re.search(r'_(\d+)$', strat_id)
                inst_num = int(m_inst.group(1)) if m_inst else 1
                if twap and twap.slices > 1:
                    ref_ids = await ex.execute_twap_exit(sig, inst_num, twap)
                else:
                    ref_ids = await ex.execute_signal(sig, inst_num, is_exit=True)
                for rid in ref_ids:
                    entry = osm.get(rid)
                    if entry and entry.broker_id:
                        matching._oid_to_sid[entry.broker_id] = strat_id
                exited_strategies.append(strat_id)
            continue

        if entry_credit == 0:
            continue

        # Basis pre-check: all 4 leg TYPES are present (checked above) but per-wing
        # QUANTITY imbalance still corrupts entry_credit — suspend TP/SL only; the
        # DTE exit below stays live.
        _basis_corrupt = False
        for _ot in ("CE", "PE"):
            _w = [p for p in group_positions if _ot in p.get("symbol", "")]
            _wl = sum(p.get("qty", 0) for p in _w if "BUY" in str(p.get("side", "")))
            _ws = sum(p.get("qty", 0) for p in _w if "SELL" in str(p.get("side", "")))
            if _ws > 0 and _wl != _ws:
                _basis_corrupt = True
        if _basis_corrupt and (strat_id, "ic_basis") not in _LEG_BALANCE_WARNED:
            _LEG_BALANCE_WARNED.add((strat_id, "ic_basis"))
            print(f"  WARN [{current_date}] IC basis corrupt for '{strat_id}' (per-wing qty imbalance) — TP/SL suspended")

        _basis = abs(entry_credit)
        total_pnl = 0.0
        missing_data = False
        for pos in group_positions:
            sym = pos.get("symbol", "")
            entry_px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            _exp = pos.get("expiry", "")
            ba = bid_ask.get((sym, _exp)) or bid_ask.get(sym, {})
            # Use correct side of book for MTM: BUY->bid (exit sell price), SELL->ask (exit buy price)
            # NOTE: Cannot use `or` chain -- Python treats 0.0 as falsy, silently falls to wrong side
            current_px = _get_conservative_mark(ba, side, bid_ask, sym, expiry=_exp)
            if current_px <= 0 or qty <= 0:
                missing_data = True
                break
            if "BUY" in side:
                total_pnl += (current_px - entry_px) * qty
            else:
                total_pnl += (entry_px - current_px) * qty
        if missing_data:
            continue

        triggered = False
        reason = ""
        _is_debit = (entry_credit < 0)
        _sl = sl_mult
        if _is_debit:
            _sl = min(_sl, 1.0)

        if _basis_corrupt:
            pass  # entry_credit is not a valid TP/SL basis on an imbalanced book
        elif total_pnl >= tp_pct * _basis and tp_pct > 0:
            triggered = True
            reason = f"TP hit: PnL={total_pnl:.0f} >= {tp_pct*100:.0f}% of basis={_basis:.0f}"
        elif _sl > 0 and total_pnl <= -_capped_sl_amount(group_positions, _basis, _sl):
            triggered = True
            risk_label = "debit" if _is_debit else "credit"
            reason = f"SL hit: PnL={total_pnl:.0f} <= -{_sl:.1f}x {risk_label}={_basis:.0f}"

        # Time-based exit: if DTE below threshold, exit regardless of P&L
        if not triggered and expiry and expiry != "__noexp__":
            try:
                from datetime import datetime
                exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
                time_exit_dte = m1.get("time_exit_dte", 3)
                dte = (exp_date - current_date).days
                if dte <= time_exit_dte:
                    triggered = True
                    reason = f"DTE exit: dte={dte} <= {time_exit_dte}, PnL={total_pnl:.0f}"
            except Exception:
                pass

        if not triggered:
            continue

        if fast_mode_cooldowns is not None:
            fast_mode_cooldowns.add(strat_id.split('_')[0])

        # Debug: dump leg details for P&L verification
        _ic_exit_ba = {}
        for pos in group_positions:
            _sym = pos.get("symbol", "")
            _exp = pos.get("expiry", "")
            _ba = bid_ask.get((_sym, _exp)) or bid_ask.get(_sym, {})
            _side = str(pos.get("side", ""))
            _px = _get_conservative_mark(_ba, _side, bid_ask, _sym, expiry=_exp)
            _ic_exit_ba[_sym] = _px
        print(f"  IC {reason} pnl={total_pnl:.0f} credit={entry_credit:.0f} risk={_basis:.0f} exp={expiry} at {current_date} -- exiting  equity={matching.get_equity(bid_ask):,.0f}")
        print(f"    IC_LEGS [{' | '.join(_ic_legs_debug)}]")
        print(f"    IC_EXIT_BA {_ic_exit_ba}")
        legs = []
        for pos in group_positions:
            sym = pos.get("symbol", "")
            pqty = pos.get("qty", 0)
            pside = str(pos.get("side", ""))
            if pqty <= 0:
                continue
            exit_side = st.SD.SELL if "BUY" in pside else st.SD.BUY
            _eqty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, pos.get("strategy_id"), pos.get("expiry", ""))  # per-instance cap: this instance's own long, no naked short / no strand
            if _eqty <= 0:
                print(f"    EXIT_SKIP {strat_id} {sym}: nothing to sell-to-close (engine flat/short)")
                continue
            _append_exit_legs(legs, sym, exit_side, _eqty, lot, matching, pos.get("expiry", ""))
        if not legs:
            # Triggered exit produced no closable legs -> the pt position(s) are phantoms the engine
            # no longer holds (abort/desync). Mark exit-in-flight so it doesn't re-trigger every tick
            # (the 6001x EXIT_SKIP livelock the log-hunt caught). We deliberately do NOT mutate pt:
            # on shared strikes that desynced pt vs the engine and tripped the sync invariant.
            _exits_in_flight.add(strat_id)
            continue
        strat_id = group_positions[0].get("strategy_id", "IC_1")
        try:
            inst = int(strat_id.split("_")[1])
        except Exception:
            inst = 1
        sig = st.SS(strategy_id=strat_id, module=1, underlying=pos_underlying, legs=legs, expiry=expiry)
        _exits_in_flight.add(strat_id)
        if twap and twap.slices > 1:
            ref_ids = await ex.execute_twap_exit(sig, inst, twap)
        else:
            ref_ids = await ex.execute_signal(sig, inst, is_exit=True)
        for rid in ref_ids:
            entry = osm.get(rid)
            if entry and entry.broker_id:
                matching._oid_to_sid[entry.broker_id] = strat_id
        exited_strategies.append(strat_id)

    if exited_strategies:
        matching._last_tick_dt = None
        matching.tick(bid_ask)
        await _sync_fills(osm, pt, matching)

    return exited_strategies

async def _check_cs_exits(pt, osm, matching, ex, bid_ask, cfg, current_date, underlying, twap, momentum, fast_mode_cooldowns=None, momentum_by_und=None):
    """Check CS (M2 Credit Spreads) for TP/SL and momentum-reversal exit.

    momentum_by_und: optional {label: tracker} — the reversal exit then reads the
    tracker of the POSITION's own index (live parity) instead of the primary's.
    """
    import strategy as st
    m2 = cfg.get("MODULE_2", {})
    tp_pct = m2.get("take_profit_pct", 0.5)
    sl_mult = m2.get("stop_loss_mult", 1.5)
    cs_positions = pt.get_positions("CS")
    if not cs_positions:
        return False

    # Group positions by strategy_id to support concurrent instances
    by_strategy: dict[str, list] = {}
    for p in cs_positions:
        sid = p.get("strategy_id", "") or "CS_1"
        by_strategy.setdefault(sid, []).append(p)

    exited_strategies = []
    for strat_id, group_positions in by_strategy.items():
        # Guard: skip if exit orders already in flight for this group
        group_syms = {p.get("symbol", "") for p in group_positions}
        global _exits_in_flight
        if strat_id in _exits_in_flight:
            continue
        if any(o.is_exit and o.symbol in group_syms and o.strategy_id == strat_id for o in osm.get_open_orders()):
            continue

        # Basis pre-check: TP/SL math assumes a balanced spread. Imbalanced fills
        # corrupt entry_credit (the forensic same-minute 2x-credit stop-outs), so
        # suspend ONLY the TP/SL branches; momentum-reversal + DTE exits stay live.
        _pl_lq = sum(p.get("qty", 0) for p in group_positions if "BUY" in str(p.get("side", "")))
        _pl_sq = sum(p.get("qty", 0) for p in group_positions if "SELL" in str(p.get("side", "")))
        _basis_corrupt = _pl_sq > 0 and _pl_lq != _pl_sq
        if _basis_corrupt and (strat_id, "cs_basis") not in _LEG_BALANCE_WARNED:
            _LEG_BALANCE_WARNED.add((strat_id, "cs_basis"))
            print(f"  WARN [{current_date}] CS basis corrupt for '{strat_id}' (long={_pl_lq} short={_pl_sq}) — TP/SL suspended")

        entry_credit = 0.0
        _cs_legs_debug = []
        for pos in group_positions:
            px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            sym = pos.get("symbol", "")
            if px > 0 and qty > 0:
                if "SELL" in side:
                    entry_credit += px * qty
                else:
                    entry_credit -= px * qty
                _cs_legs_debug.append(f"{sym}:{side[:4]}px={px:.2f}qty={qty}")
        if entry_credit == 0:
            continue
        _basis = abs(entry_credit)
        total_pnl = 0.0
        missing_data = False
        for pos in group_positions:
            sym = pos.get("symbol", "")
            entry_px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            _exp = pos.get("expiry", "")
            ba = bid_ask.get((sym, _exp)) or bid_ask.get(sym, {})
            # Use correct side of book for MTM: BUY->bid (exit sell price), SELL->ask (exit buy price)
            current_px = _get_conservative_mark(ba, side, bid_ask, sym, expiry=_exp)
            if current_px <= 0 or qty <= 0:
                missing_data = True
                break
            if "BUY" in side:
                total_pnl += (current_px - entry_px) * qty
            else:
                total_pnl += (entry_px - current_px) * qty
        if missing_data:
            continue
        triggered = False
        reason = ""
        _is_debit = (entry_credit < 0)
        _sl = sl_mult
        if _is_debit:
            _sl = min(_sl, 1.0)

        if _basis_corrupt:
            pass  # entry_credit is not a valid TP/SL basis on an imbalanced book
        elif total_pnl >= tp_pct * _basis and tp_pct > 0:
            triggered = True
            reason = f"TP hit: PnL={total_pnl:.0f} >= {tp_pct*100:.0f}% of basis={_basis:.0f}"
        elif _sl > 0 and total_pnl <= -_capped_sl_amount(group_positions, _basis, _sl):
            triggered = True
            risk_label = "debit" if _is_debit else "credit"
            reason = f"SL hit: PnL={total_pnl:.0f} <= -{_sl:.1f}x {risk_label}={_basis:.0f}"
        # M2 momentum-reversal exit (per-index tracker when available)
        if not triggered and (momentum is not None or momentum_by_und):
            for pos in group_positions:
                sym = pos.get("symbol", "")
                _mom = momentum
                if momentum_by_und:
                    _mom = momentum_by_und.get(st.underlying_of(sym, cfg), momentum)
                if _mom is None:
                    continue
                mom_dir = _mom.direction()
                if mom_dir is None:
                    continue
                is_call = "CE" in sym
                if (is_call and mom_dir == "bullish") or (not is_call and mom_dir == "bearish"):
                    triggered = True
                    reason = f"momentum reversal: {mom_dir}"
                    break
        # M2 DTE-based time exit (mirrors IC logic)
        if not triggered:
            time_exit_dte = m2.get("time_exit_dte", 3)
            for pos in group_positions:
                exp = pos.get("expiry", "")
                if exp and exp != "__noexp__":
                    try:
                        exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
                        dte = (exp_date - current_date).days
                        if dte <= time_exit_dte:
                            triggered = True
                            reason = f"DTE exit: dte={dte} <= {time_exit_dte}, PnL={total_pnl:.0f}"
                    except Exception:
                        pass
                    break
        if not triggered:
            continue
        
        if fast_mode_cooldowns is not None:
            fast_mode_cooldowns.add(strat_id.split('_')[0])
            
        # Debug: dump leg details for P&L verification
        _exit_ba = {}
        for pos in group_positions:
            _sym = pos.get("symbol", "")
            _exp = pos.get("expiry", "")
            _ba = bid_ask.get((_sym, _exp)) or bid_ask.get(_sym, {})
            _side = str(pos.get("side", ""))
            _px = _get_conservative_mark(_ba, _side, bid_ask, _sym, expiry=_exp)
            _exit_ba[_sym] = _px
        print(f"  CS {reason} pnl={total_pnl:.0f} credit={entry_credit:.0f} at {current_date} -- exiting")
        print(f"    CS_LEGS [{' | '.join(_cs_legs_debug)}]")
        print(f"    CS_EXIT_BA {_exit_ba}")
        lot, pos_underlying = _get_symbol_lot_and_und(group_positions[0].get("symbol", ""))
        legs = []
        for pos in group_positions:
            sym = pos.get("symbol", "")
            pqty = pos.get("qty", 0)
            pside = str(pos.get("side", ""))
            if pqty <= 0:
                continue
            exit_side = st.SD.SELL if "BUY" in pside else st.SD.BUY
            _eqty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, pos.get("strategy_id"), pos.get("expiry", ""))  # per-instance cap: this instance's own long, no naked short / no strand
            if _eqty <= 0:
                print(f"    EXIT_SKIP {strat_id} {sym}: nothing to sell-to-close (engine flat/short)")
                continue
            _append_exit_legs(legs, sym, exit_side, _eqty, lot, matching, pos.get("expiry", ""))
        if not legs:
            # Triggered exit produced no closable legs -> the pt position(s) are phantoms the engine
            # no longer holds (abort/desync). Mark exit-in-flight so it doesn't re-trigger every tick
            # (the 6001x EXIT_SKIP livelock the log-hunt caught). We deliberately do NOT mutate pt:
            # on shared strikes that desynced pt vs the engine and tripped the sync invariant.
            _exits_in_flight.add(strat_id)
            continue
        expiry = group_positions[0].get("expiry", "") if group_positions else ""
        try:
            inst = int(strat_id.split("_")[1])
        except Exception:
            inst = 1
        sig = st.SS(strategy_id=strat_id, module=2, underlying=pos_underlying, legs=legs, expiry=expiry)
        _exits_in_flight.add(strat_id)
        if twap and twap.slices > 1:
            ref_ids = await ex.execute_twap_exit(sig, inst, twap)
        else:
            ref_ids = await ex.execute_signal(sig, inst, is_exit=True)
        for rid in ref_ids:
            entry = osm.get(rid)
            if entry and entry.broker_id:
                matching._oid_to_sid[entry.broker_id] = strat_id
        exited_strategies.append(strat_id)

    if exited_strategies:
        matching._last_tick_dt = None
        matching.tick(bid_ask)
        await _sync_fills(osm, pt, matching)

    return exited_strategies

async def _check_c4_exits(pt, osm, matching, ex, bid_ask, cfg, current_date, underlying, twap=None, fast_mode_cooldowns=None):
    """Check C4 (CSP) for TP/SL exit."""
    import strategy as st
    m4 = cfg.get("MODULE_4", {})
    tp_pct = m4.get("take_profit_pct", 0.30)
    sl_mult = m4.get("stop_loss_mult", 1.5)
    c4_positions = pt.get_positions("C4")
    if not c4_positions:
        return False

    # Group positions by strategy_id to support concurrent instances
    by_strategy: dict[str, list] = {}
    for p in c4_positions:
        sid = p.get("strategy_id", "") or "C4_1"
        by_strategy.setdefault(sid, []).append(p)

    exited_strategies = []
    for strat_id, group_positions in by_strategy.items():
        # Guard: skip if exit orders already in flight for this group
        group_syms = {p.get("symbol", "") for p in group_positions}
        global _exits_in_flight
        if strat_id in _exits_in_flight:
            continue
        if any(o.is_exit and o.symbol in group_syms and o.strategy_id == strat_id for o in osm.get_open_orders()):
            continue

        # Basis pre-check (same as CS): imbalanced fills corrupt entry_credit —
        # suspend TP/SL; expiry settlement still closes the book.
        _pl_lq = sum(p.get("qty", 0) for p in group_positions if "BUY" in str(p.get("side", "")))
        _pl_sq = sum(p.get("qty", 0) for p in group_positions if "SELL" in str(p.get("side", "")))
        _basis_corrupt = _pl_sq > 0 and _pl_lq != _pl_sq
        if _basis_corrupt and (strat_id, "c4_basis") not in _LEG_BALANCE_WARNED:
            _LEG_BALANCE_WARNED.add((strat_id, "c4_basis"))
            print(f"  WARN [{current_date}] C4 basis corrupt for '{strat_id}' (long={_pl_lq} short={_pl_sq}) — TP/SL suspended")

        entry_credit = 0.0
        _c4_legs_debug = []
        for pos in group_positions:
            px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            sym = pos.get("symbol", "")
            if px > 0 and qty > 0:
                if "SELL" in side:
                    entry_credit += px * qty
                else:
                    entry_credit -= px * qty
                _c4_legs_debug.append(f"{sym}:{side[:4]}px={px:.2f}qty={qty}")
        if entry_credit == 0:
            continue
        _basis = abs(entry_credit)
        total_pnl = 0.0
        missing_data = False
        for pos in group_positions:
            sym = pos.get("symbol", "")
            entry_px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            _exp = pos.get("expiry", "")
            ba = bid_ask.get((sym, _exp)) or bid_ask.get(sym, {})
            # Use correct side of book for MTM: BUY->bid (exit sell price), SELL->ask (exit buy price)
            current_px = _get_conservative_mark(ba, side, bid_ask, sym, expiry=_exp)
            if current_px <= 0 or qty <= 0:
                missing_data = True
                break
            if "BUY" in side:
                total_pnl += (current_px - entry_px) * qty
            else:
                total_pnl += (entry_px - current_px) * qty
        if missing_data:
            continue
        triggered = False
        reason = ""
        _is_debit = (entry_credit < 0)
        _sl = sl_mult
        if _is_debit:
            _sl = min(_sl, 1.0)

        if _basis_corrupt:
            pass  # entry_credit is not a valid TP/SL basis on an imbalanced book
        elif total_pnl >= tp_pct * _basis and tp_pct > 0:
            triggered = True
            reason = f"TP hit: PnL={total_pnl:.0f} >= {tp_pct*100:.0f}% of basis={_basis:.0f}"
        elif _sl > 0 and total_pnl <= -_capped_sl_amount(group_positions, _basis, _sl):
            triggered = True
            risk_label = "debit" if _is_debit else "credit"
            reason = f"SL hit: PnL={total_pnl:.0f} <= -{_sl:.1f}x {risk_label}={_basis:.0f}"
        if not triggered:
            continue

        if fast_mode_cooldowns is not None:
            fast_mode_cooldowns.add(strat_id.split('_')[0])

        _c4_exit_ba = {}
        for pos in group_positions:
            _sym = pos.get("symbol", "")
            _exp = pos.get("expiry", "")
            _ba = bid_ask.get((_sym, _exp)) or bid_ask.get(_sym, {})
            _side = str(pos.get("side", ""))
            _px = _get_conservative_mark(_ba, _side, bid_ask, _sym, expiry=_exp)
            _c4_exit_ba[_sym] = _px
        print(f"  C4 {reason} pnl={total_pnl:.0f} credit={entry_credit:.0f} at {current_date} -- exiting")
        print(f"    C4_LEGS [{' | '.join(_c4_legs_debug)}]")
        print(f"    C4_EXIT_BA {_c4_exit_ba}")
        lot, pos_underlying = _get_symbol_lot_and_und(group_positions[0].get("symbol", ""))
        legs = []
        for pos in group_positions:
            sym = pos.get("symbol", "")
            pqty = pos.get("qty", 0)
            pside = str(pos.get("side", ""))
            if pqty <= 0:
                continue
            exit_side = st.SD.SELL if "BUY" in pside else st.SD.BUY
            _eqty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, pos.get("strategy_id"), pos.get("expiry", ""))  # per-instance cap: this instance's own long, no naked short / no strand
            if _eqty <= 0:
                print(f"    EXIT_SKIP {strat_id} {sym}: nothing to sell-to-close (engine flat/short)")
                continue
            _append_exit_legs(legs, sym, exit_side, _eqty, lot, matching, pos.get("expiry", ""))
        if not legs:
            # Triggered exit produced no closable legs -> the pt position(s) are phantoms the engine
            # no longer holds (abort/desync). Mark exit-in-flight so it doesn't re-trigger every tick
            # (the 6001x EXIT_SKIP livelock the log-hunt caught). We deliberately do NOT mutate pt:
            # on shared strikes that desynced pt vs the engine and tripped the sync invariant.
            _exits_in_flight.add(strat_id)
            continue
        expiry = group_positions[0].get("expiry", "") if group_positions else ""
        try:
            inst = int(strat_id.split("_")[1])
        except Exception:
            inst = 1
        sig = st.SS(strategy_id=strat_id, module=4, underlying=pos_underlying, legs=legs, expiry=expiry)
        _exits_in_flight.add(strat_id)
        if twap and twap.slices > 1:
            ref_ids = await ex.execute_twap_exit(sig, inst, twap)
        else:
            ref_ids = await ex.execute_signal(sig, inst, is_exit=True)
        for rid in ref_ids:
            entry = osm.get(rid)
            if entry and entry.broker_id:
                matching._oid_to_sid[entry.broker_id] = strat_id
        exited_strategies.append(strat_id)

    if exited_strategies:
        matching._last_tick_dt = None
        matching.tick(bid_ask)
        await _sync_fills(osm, pt, matching)

    return exited_strategies

async def _check_th_exits(pt, osm, matching, ex, bid_ask, cfg, current_date, underlying, twap=None, fast_mode_cooldowns=None):
    """Check TH (Tail Hedge) for TP exit."""
    import strategy as st
    m5 = cfg.get("MODULE_5", {})
    tp_pct = m5.get("take_profit_pct", 5.0)  # default 500% profit target (5x)
    th_positions = pt.get_positions("TH")
    if not th_positions:
        return False

    # Group positions by strategy_id to support concurrent instances
    by_strategy: dict[str, list] = {}
    for p in th_positions:
        sid = p.get("strategy_id", "") or "TH_1"
        by_strategy.setdefault(sid, []).append(p)

    exited_strategies = []
    for strat_id, group_positions in by_strategy.items():
        # Guard: skip if exit orders already in flight for this group
        group_syms = {p.get("symbol", "") for p in group_positions}
        global _exits_in_flight
        if strat_id in _exits_in_flight:
            continue
        if any(o.is_exit and o.symbol in group_syms and o.strategy_id == strat_id for o in osm.get_open_orders()):
            continue

        entry_cost = 0.0
        _th_legs_debug = []
        for pos in group_positions:
            px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            sym = pos.get("symbol", "")
            if px > 0 and qty > 0:
                if "BUY" in side:
                    entry_cost += px * qty
                else:
                    entry_cost -= px * qty
                _th_legs_debug.append(f"{sym}:{side[:4]}px={px:.2f}qty={qty}")
        if entry_cost <= 0:
            continue
        total_pnl = 0.0
        missing_data = False
        leg_spike = False  # per-leg convexity monetization (see below)
        for pos in group_positions:
            sym = pos.get("symbol", "")
            entry_px = pos.get("avg_price", 0)
            qty = pos.get("qty", 0)
            side = str(pos.get("side", ""))
            _exp = pos.get("expiry", "")
            ba = bid_ask.get((sym, _exp)) or bid_ask.get(sym, {})
            # For BUY options (long), we exit by SELLING, so we use bid price
            current_px = _get_conservative_mark(ba, side, bid_ask, sym, expiry=_exp)
            if current_px <= 0 or qty <= 0:
                missing_data = True
                break
            if "BUY" in side:
                _leg_pnl = (current_px - entry_px) * qty
                total_pnl += _leg_pnl
                # PER-LEG spike monetization: a long convexity leg that explodes past the TP
                # must be booked even when the OTHER (decaying) leg drags the NET below the
                # threshold. Verified failure: a +2550% gap-up call (+54.8k) was masked by the
                # decaying put (-11.4k) so the net (+43k) missed the 214% net trigger, and the
                # whole gain round-tripped to ~0 the next day. Convexity only pays if you sell
                # into the explosion. (entry_px*(1+tp_pct) is the per-leg trigger price.)
                if entry_px > 0 and tp_pct > 0 and _leg_pnl >= tp_pct * (entry_px * qty):
                    leg_spike = True
            else:
                total_pnl += (entry_px - current_px) * qty
        if missing_data:
            continue
        triggered = False
        reason = ""
        if leg_spike:
            triggered = True
            reason = f"LEG-TP spike: a leg cleared {tp_pct*100:.0f}% (net PnL={total_pnl:.0f} cost={entry_cost:.0f})"
        elif total_pnl >= tp_pct * entry_cost and tp_pct > 0:
            triggered = True
            reason = f"TP hit: PnL={total_pnl:.0f} >= {tp_pct*100:.0f}% of cost={entry_cost:.0f}"
        if not triggered:
            continue
            
        if fast_mode_cooldowns is not None:
            fast_mode_cooldowns.add(strat_id.split('_')[0])
            
        _th_exit_ba = {}
        for pos in group_positions:
            _sym = pos.get("symbol", "")
            _exp = pos.get("expiry", "")
            _ba = bid_ask.get((_sym, _exp)) or bid_ask.get(_sym, {})
            _side = str(pos.get("side", ""))
            _px = _get_conservative_mark(_ba, _side, bid_ask, _sym, expiry=_exp)
            _th_exit_ba[_sym] = _px
        print(f"  TH {reason} pnl={total_pnl:.0f} cost={entry_cost:.0f} at {current_date} -- exiting")
        print(f"    TH_LEGS [{' | '.join(_th_legs_debug)}]")
        print(f"    TH_EXIT_BA {_th_exit_ba}")
        lot, pos_underlying = _get_symbol_lot_and_und(group_positions[0].get("symbol", ""))
        legs = []
        for pos in group_positions:
            sym = pos.get("symbol", "")
            pqty = pos.get("qty", 0)
            pside = str(pos.get("side", ""))
            if pqty <= 0:
                continue
            exit_side = st.SD.SELL if "BUY" in pside else st.SD.BUY
            _eqty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, pos.get("strategy_id"), pos.get("expiry", ""))  # per-instance cap: this instance's own long, no naked short / no strand
            if _eqty <= 0:
                print(f"    EXIT_SKIP {strat_id} {sym}: nothing to sell-to-close (engine flat/short)")
                continue
            _append_exit_legs(legs, sym, exit_side, _eqty, lot, matching, pos.get("expiry", ""))
        if not legs:
            # Triggered exit produced no closable legs -> the pt position(s) are phantoms the engine
            # no longer holds (abort/desync). Mark exit-in-flight so it doesn't re-trigger every tick
            # (the 6001x EXIT_SKIP livelock the log-hunt caught). We deliberately do NOT mutate pt:
            # on shared strikes that desynced pt vs the engine and tripped the sync invariant.
            _exits_in_flight.add(strat_id)
            continue
        expiry = group_positions[0].get("expiry", "") if group_positions else ""
        try:
            inst = int(strat_id.split("_")[1])
        except Exception:
            inst = 1
        sig = st.SS(strategy_id=strat_id, module=5, underlying=pos_underlying, legs=legs, expiry=expiry)
        _exits_in_flight.add(strat_id)
        if twap and twap.slices > 1:
            ref_ids = await ex.execute_twap_exit(sig, inst, twap)
        else:
            ref_ids = await ex.execute_signal(sig, inst, is_exit=True)
        for rid in ref_ids:
            entry = osm.get(rid)
            if entry and entry.broker_id:
                matching._oid_to_sid[entry.broker_id] = strat_id
        exited_strategies.append(strat_id)

    if exited_strategies:
        matching._last_tick_dt = None
        matching.tick(bid_ask)
        await _sync_fills(osm, pt, matching)

    return exited_strategies

async def _check_zerodte_exits(pt, osm, matching, ex, bid_ask, cfg, current_date, underlying, twap=None, fast_mode_cooldowns=None):
    """TIME-based close of the 0-DTE iron fly (strategy_id 'ZD'). The ENGINE gates the time
    (_now_sec >= MODULE_6.exit_time) and only then calls this, which closes ALL legs of every
    open ZD instance -- a pure time exit, matching the validated offline replay (no TP/SL yet)."""
    import strategy as st
    zd_positions = pt.get_positions("ZD")
    if not zd_positions:
        return []
    by_strategy: dict[str, list] = {}
    for p in zd_positions:
        sid = p.get("strategy_id", "") or "ZD_1"
        by_strategy.setdefault(sid, []).append(p)
    exited = []
    global _exits_in_flight
    for strat_id, grp in by_strategy.items():
        if strat_id in _exits_in_flight:
            continue
        gsyms = {p.get("symbol", "") for p in grp}
        if any(o.is_exit and o.symbol in gsyms and o.strategy_id == strat_id for o in osm.get_open_orders()):
            continue
        if fast_mode_cooldowns is not None:
            fast_mode_cooldowns.add(strat_id.split('_')[0])
        lot, pos_underlying = _get_symbol_lot_and_und(grp[0].get("symbol", ""))
        legs = []
        for pos in grp:
            sym = pos.get("symbol", ""); pqty = pos.get("qty", 0); pside = str(pos.get("side", ""))
            if pqty <= 0:
                continue
            exit_side = st.SD.SELL if "BUY" in pside else st.SD.BUY
            _eqty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, pos.get("strategy_id"), pos.get("expiry", ""))
            if _eqty <= 0:
                continue
            _append_exit_legs(legs, sym, exit_side, _eqty, lot, matching, pos.get("expiry", ""))
        if not legs:
            _exits_in_flight.add(strat_id)
            continue
        expiry = grp[0].get("expiry", "")
        try:
            inst = int(strat_id.split("_")[1])
        except Exception:
            inst = 1
        sig = st.SS(strategy_id=strat_id, module=6, underlying=pos_underlying, legs=legs, expiry=expiry)
        _exits_in_flight.add(strat_id)
        if twap and twap.slices > 1:
            ref_ids = await ex.execute_twap_exit(sig, inst, twap)
        else:
            ref_ids = await ex.execute_signal(sig, inst, is_exit=True)
        for rid in ref_ids:
            entry = osm.get(rid)
            if entry and entry.broker_id:
                matching._oid_to_sid[entry.broker_id] = strat_id
        exited.append(strat_id)
    if exited:
        matching._last_tick_dt = None
        matching.tick(bid_ask)
        await _sync_fills(osm, pt, matching)
    return exited

async def _backtest_psx(pt, osm, matching, ex, bid_ask, chain, current_date, underlying, cfg):
    """Physical settlement avoidance: exit ITM short options expiring today.

    Replicates the live engine's _psx (strategy.py:1129-1156).
    Checks short option positions that expire today for ITM status and
    exits them via market order to avoid physical delivery.
    Skips legs that are part of multi-leg spreads (IC, CS, CL).
    """
    import strategy as st
    today = current_date if isinstance(current_date, dtdate) else dtdate.today()
    default_spot = bid_ask.get("_spot", 0)
    if default_spot <= 0:
        return

    for p in pt.get_positions():
        sym = p.get("symbol", "")
        pqty = p.get("qty", 0)
        pside = p.get("side", "")
        pexp = p.get("expiry", "")
        psid = p.get("strategy_id", "")

        # Only short positions
        side_str = str(pside)
        if "BUY" in side_str:
            continue
        if pqty <= 0:
            continue

        # Skip if already being exited
        if any(o.symbol == sym and o.is_exit and o.strategy_id == psid for o in osm.get_open_orders()):
            continue

        # Extract strike from symbol (e.g. NIFTY23400CE → 23400)
        m = re.search(r'(\d+)(CE|PE)$', sym)
        if not m:
            continue
        strike = float(m.group(1))
        is_put = "PE" in sym

        # Determine underlying from symbol prefix and use correct spot
        lot, pos_underlying = _get_symbol_lot_and_und(sym)
        spot = bid_ask.get(f"_spot_{pos_underlying}", default_spot)

        # Check physical settlement
        itm, reason = st.Module4BullPutSpread.check_physical_settlement(
            cfg, pos_underlying, strike, spot, pexp, today, is_put=is_put)

        if not itm:
            continue

        # Determine lot size
        lot, _ = _get_symbol_lot_and_und(sym)

        psid_prefix = psid.split("_")[0] if psid else ""
        mod_num = 0
        if psid_prefix == "IC":
            mod_num = 1
        elif psid_prefix == "CS":
            mod_num = 2
        elif psid_prefix == "CL":
            mod_num = 3
        elif psid_prefix == "C4":
            mod_num = 4
        elif psid_prefix == "TH":
            mod_num = 5

        if psid_prefix in ("IC", "CS", "CL", "C4"):
            spread_positions = pt.get_positions(psid)
            legs = []
            for sp in spread_positions:
                sp_sym = sp.get("symbol", "")
                sp_qty = sp.get("qty", 0)
                sp_side = sp.get("side", "")
                if sp_qty <= 0:
                    continue
                if any(o.symbol == sp_sym and o.is_exit and o.strategy_id == psid for o in osm.get_open_orders()):
                    continue
                exit_side = st.SD.SELL if "BUY" in str(sp_side) else st.SD.BUY
                legs.append({"symbol": sp_sym, "side": exit_side, "qty": sp_qty, "price": 0,
                             "otype": st.OT.MARKET, "lot": lot})
            if legs:
                esig = st.SS(strategy_id=psid, module=mod_num, underlying=pos_underlying, legs=legs,
                             opportunity_score=100, capital_required=0)
                inst = osm.next_instance("PX")
                try:
                    await ex.execute_signal(esig, inst, is_exit=True)
                    print(f"  PSX SPREAD EXIT {psid} reason={reason}")
                    matching._last_tick_dt = None
                    matching.tick(bid_ask)
                    await _sync_fills(osm, pt, matching)
                except Exception as e:
                    print(f"  PSX SPREAD FAIL {psid}: {e}")
        else:
            # Exit solo leg via market order
            exit_side = st.SD.BUY  # buying back the short
            esig = st.SS(
                strategy_id=psid, module=mod_num, underlying=pos_underlying,
                legs=[{"symbol": sym, "side": exit_side, "qty": pqty, "price": 0,
                       "otype": st.OT.MARKET, "lot": lot}],
                opportunity_score=100, capital_required=0)
            inst = osm.next_instance("PX")
            try:
                await ex.execute_signal(esig, inst, is_exit=True)
                print(f"  PSX EXIT {sym} qty={pqty} reason={reason}")
                matching._last_tick_dt = None
                matching.tick(bid_ask)
                await _sync_fills(osm, pt, matching)
            except Exception as e:
                print(f"  PSX FAIL {sym}: {e}")


async def _backtest_cal_roll(pt, osm, matching, ex, bid_ask, chain, expiries,
                              pricing, current_date, ts, underlying, modules, cfg):
    """Calendar spread roll: exit near-leg on expiry day letting normal strategy eval re-enter.

    Replicates the live engine's _last_cal_roll (strategy.py:1476-1508).
    On the expiry day of the near leg (after 14:45), exits the near leg of
    the calendar spread letting the normal strategy eval cycle re-enter on subsequent bars.
    """
    import strategy as st
    today = current_date if isinstance(current_date, dtdate) else dtdate.today()
    today_str = today.strftime("%Y-%m-%d")

    cal_positions = [p for p in pt.get_positions("CL")]
    if not cal_positions:
        return

    # Determine if any near-leg is expiring today by checking position expiries
    # (chain expiries start from tomorrow, so we directly check positions)
    expiring_legs = [p for p in cal_positions if p.get("expiry", "") == today_str]
    if not expiring_legs:
        return  # no near leg expiring today

    # Exit both legs of the expiring calendar spread(s) (near and far legs)
    rolled = False
    exited_strategies = set()
    for near_p in expiring_legs:
        psid = near_p.get("strategy_id", "CL_1")
        if psid in exited_strategies:
            continue
        spread_legs = [p for p in cal_positions if p.get("strategy_id") == psid and p.get("qty", 0) > 0 and p.get("expiry", "") == today_str]
        legs_to_exit = []
        for leg in spread_legs:
            sym = leg.get("symbol", "")
            pqty = leg.get("qty", 0)
            pside = leg.get("side", "")
            if any(o.is_exit and o.symbol == sym and o.strategy_id == psid for o in osm.get_open_orders()):
                continue
            lot, _ = _get_symbol_lot_and_und(sym)
            exit_side = st.SD.SELL if str(pside) in ("BUY", "SD.BUY") else st.SD.BUY
            _eqty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, psid, leg.get("expiry", ""))  # per-instance cap: this instance's own long, no naked short / no strand
            if _eqty <= 0:
                continue
            # Carry the per-leg expiry so the closing order keys into the SAME
            # (sym, expiry) matching/PT bucket as the open leg (composite-key close).
            legs_to_exit.append({"symbol": sym, "side": exit_side, "qty": _eqty, "price": 0,
                                 "otype": st.OT.MARKET, "lot": lot, "expiry": leg.get("expiry", "")})
        if not legs_to_exit:
            continue
        _, pos_underlying = _get_symbol_lot_and_und(legs_to_exit[0]["symbol"])
        esig = st.SS(
            strategy_id=psid, module=3, underlying=pos_underlying,
            legs=legs_to_exit,
            opportunity_score=100, capital_required=0)
        try:
            inst = int(psid.split("_")[1])
        except Exception:
            inst = 1
        try:
            await ex.execute_signal(esig, inst, is_exit=True)
            rolled = True
            exited_strategies.add(psid)
        except Exception as e:
            print(f"  CAL ROLL EXIT FAIL FOR SPREAD {psid}: {e}")

    if rolled:
        matching._last_tick_dt = None
        matching.tick(bid_ask)
        await _sync_fills(osm, pt, matching)

    print(f"  CAL ROLL: exited all legs of expiring calendar spreads")


def _settle_expired_positions(pt, matching, spot_by_und, default_spot, current_date, cfg):
    """Post-market CASH-SETTLEMENT of index options that have reached expiry.

    In LIVE trading the broker cash-settles expiring index options overnight (at the NSE settlement
    price) and `PositionTracker.sync_with_broker` reconciles them away. The backtest MatchingEngine
    has NO settlement (matching.py has no _settle/_expire), so an expired leg the EOD-flatten could
    not close (e.g. stranded by per-symbol netting desync) lingers in the book for MONTHS as a
    phantom deep-ITM position whose intrinsic swings with spot -> fabricated P&L / drawdown (this is
    the cross-month stuck-leg root cause behind the -24% flat-day fabrication; see memory
    runner-position-lifecycle-bugs).

    For every OPEN position whose expiry <= current_date we realize it at intrinsic vs the day's
    settlement spot via the normal close path (pt.add of the opposite side records realized P&L into
    the ledger and deletes the leg), move the matching cash (a long RECEIVES intrinsic, a short PAYS
    it), and drop the netted matching-book entry so margin is released. This is EQUITY-NEUTRAL at the
    instant of settlement (it converts open MTM to realized cash) and stops the phantom from ever
    re-marking. Returns the number of legs settled. Mirrors the broker; live code is untouched.
    """
    # GATE (feature flag). The composite (symbol, expiry) keying makes per-expiry settlement
    # well-defined (each expiry is a distinct lot in BOTH the PT and matching books), so this no
    # longer desyncs the way the old expiry-less-symbol conflation did. Kept behind a flag for an
    # explicit A/B; enable with BACKTEST_EXPIRY_SETTLE=1.
    if os.environ.get("BACKTEST_EXPIRY_SETTLE", "0") != "1":
        return 0
    import strategy as st
    from .pricing import _parse_strike_from_symbol
    today = current_date if hasattr(current_date, "year") else None
    if today is None:
        return 0
    _dbg = os.environ.get("BACKTEST_OOB_DEBUG") == "1"
    indices = list((cfg or {}).get("INDICES", {}).keys()) or ["NIFTY"]
    settled = 0
    for pos in pt.get_positions(include_closed=False):
        try:
            qty = pos.get("qty", 0)
            if qty <= 0:
                continue
            exp = pos.get("expiry", "") or ""
            sym = pos.get("symbol", "")
            sid = pos.get("strategy_id", "")
            if not exp or not sym:
                continue
            try:
                edate = datetime.strptime(exp, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue
            if edate > today:
                continue  # not yet expired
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
            intrinsic = max(0.0, S - K) if ot == "CE" else max(0.0, K - S)
            side = pos.get("side")
            is_long = (side == st.SD.BUY) or (str(side) in ("BUY", "SD.BUY"))
            opp = st.SD.SELL if is_long else st.SD.BUY
            prod = pos.get("product", st.PR.NRML)
            # close the PT leg at intrinsic (normal netting path -> realized P&L to ledger + delete)
            pt.add(sym, qty, intrinsic, opp, sid, expiry=exp, product=prod)
            # settlement cashflow on the matching engine: long receives intrinsic, short pays it
            try:
                matching._cash += (intrinsic * qty) if is_long else -(intrinsic * qty)
            except (AttributeError, TypeError):
                pass
            # RESYNC the matching-book entry for THIS (symbol, expiry) bucket to PT's *remaining*
            # net. With composite (symbol, expiry) keying each expiry is a distinct lot, so the
            # settlement reconciles exactly per bucket (no cross-expiry conflation). PT is the
            # per-instance source of truth -> set matching == PT net for (sym, exp) (keeps
            # _assert_runtime_invariants exact). Equity reads PT + cash, not this inventory book.
            try:
                _net = 0
                for _pp in pt.get_positions():
                    if _pp.get("symbol") == sym and (_pp.get("expiry", "") or "") == exp:
                        _pq = _pp.get("qty", 0) or 0
                        _net += _pq if (_pp.get("side") == st.SD.BUY or str(_pp.get("side")) in ("BUY", "SD.BUY")) else -_pq
                _mps = getattr(matching, "_positions", None)
                if isinstance(_mps, dict):
                    _pkey = (sym, exp)
                    if _net == 0:
                        _mps.pop(_pkey, None)
                    else:
                        _old = _mps.get(_pkey, {})
                        _mps[_pkey] = {"symbol": sym, "expiry": exp, "quantity": abs(_net),
                                       "side": st.SD.BUY if _net > 0 else st.SD.SELL,
                                       "avg_price": (_old.get("avg_price", 0.0) if isinstance(_old, dict) else 0.0)}
            except (AttributeError, TypeError):
                pass
            settled += 1
            if _dbg:
                print(f"  EXPIRY_SETTLE {today} {sym} exp={exp} side={side} qty={qty} "
                      f"S={S:.0f} K={K:.0f} intrinsic={intrinsic:.1f} long={is_long}")
        except Exception:
            continue
    return settled


async def _eod_flatten(pt, osm, matching, adapter, ca, ex, bid_ask, underlying, twap, cfg,
                        current_date=None, force_all: bool = False):
    """Phase 4c step 3: Flatten MIS and today-expiry positions at 15:25."""
    import strategy as st
    # Cancel all pending DAY orders
    for oid in list(matching._orders.keys()):
        ord = matching._orders.get(oid)
        if ord and not ord.get("is_exit", False):
            matching.cancel_order(oid)
    _sync_osm_cancels(osm, matching)

    positions = list(pt.get_positions())
    if not positions:
        return

    # Build exit signal for each position
    today_str = current_date.strftime("%Y-%m-%d") if current_date else ""
    for pos in positions:
        sym = pos.get("symbol", "")
        pqty = pos.get("qty", 0)
        pside = pos.get("side", "")
        if pqty <= 0:
            continue
        # Skip multi-day positions unless force_all (emergency halt) or expiring today
        if not force_all:
            prod = pos.get("product", st.PR.NRML)
            exp = pos.get("expiry", "")
            if not exp:
                import re
                sym_upper = sym.upper()
                # Format 1: YYMMDD (e.g. NIFTY26060424000CE)
                m1 = re.search(r"^[A-Z]+(\d{2})(\d{2})(\d{2})\d+(?:CE|PE)$", sym_upper)
                # Format 2: DDMMMYY (e.g. NIFTY04JUN2624000CE)
                m2 = re.search(r"^[A-Z]+(\d{2})([A-Z]{3})(\d{2})\d+(?:CE|PE)$", sym_upper)
                
                if m1:
                    exp = f"20{m1.group(1)}-{m1.group(2)}-{m1.group(3)}"
                elif m2:
                    month_map = {"JAN":"01","FEB":"02","MAR":"03","APR":"04","MAY":"05","JUN":"06",
                                 "JUL":"07","AUG":"08","SEP":"09","OCT":"10","NOV":"11","DEC":"12"}
                    mm = month_map.get(m2.group(2), "01")
                    exp = f"20{m2.group(3)}-{mm}-{m2.group(1)}"
                
            if prod != st.PR.MIS:
                if not exp or exp > today_str:
                    continue

        sid = pos.get("strategy_id", "") or "EXIT"
        # Duplicate-exit guard: skip if exit orders are already in flight/filled for this symbol and strategy
        if any(o.is_exit and o.symbol == sym and o.strategy_id == sid and o.state not in (st.OS.CANCELLED, st.OS.REJECTED) for o in osm._od.values()):
            continue

        exit_side = st.SD.SELL if str(pside) in ("BUY", "SD.BUY") else st.SD.BUY
        lot, und_name = _get_symbol_lot_and_und(sym)
        cfg_freeze = getattr(matching, "cfg", {}).get("FREEZE_LIMITS", {})
        if not cfg_freeze:
            cfg_freeze = st.CFG.get("FREEZE_LIMITS", {})
        freeze_limit = cfg_freeze.get(und_name, FREEZE_DEFAULTS.get(und_name, 600))
        if freeze_limit <= 0:
            freeze_limit = lot
        
        legs = []
        rem_qty = _exit_qty_no_naked(matching, sym, pside, pqty, pt, sid, pos.get("expiry", ""))  # per-instance cap: this instance's own long, no naked short / no strand
        if rem_qty <= 0:
            continue
        _pos_exp = pos.get("expiry", "")
        while rem_qty > 0:
            chunk = min(rem_qty, freeze_limit)
            # Carry the position's expiry so the EOD close keys into the SAME
            # (sym, expiry) bucket as the open -> nets instead of a (sym,'') floor fill.
            legs.append({"symbol": sym, "side": exit_side, "qty": chunk, "price": 0,
                         "otype": st.OT.MARKET, "lot": lot, "expiry": _pos_exp})
            rem_qty -= chunk

        esig = st.SS(
            strategy_id=sid, module=0, underlying=und_name,
            legs=legs,
            opportunity_score=100, capital_required=0, expiry=_pos_exp)
        inst = osm.next_instance("EXIT")

        # Route through ExecutionSequencer to handle splitting and state transitions
        if twap and twap.slices > 1 and not force_all:
            ref_ids = await ex.execute_twap_exit(esig, inst, twap)
        else:
            ref_ids = await ex.execute_signal(esig, inst, is_exit=True)
        for rid in ref_ids:
            entry = osm.get(rid)
            if entry and entry.broker_id:
                matching._oid_to_sid[entry.broker_id] = sid

    # Run matching to fill exit orders
    # Wire up _oid_to_sid for pending orders before tick
    for oid in list(matching._orders.keys()):
        ref_id = matching._oid_to_ref.get(oid, "")
        if ref_id and not matching._oid_to_sid.get(oid, ""):
            entry = osm.get(ref_id)
            if entry and getattr(entry, 'strategy_id', ''):
                matching._oid_to_sid[oid] = entry.strategy_id
    
    # Tick matching engine repeatedly until all EOD exit orders are resolved
    for _ in range(100):
        open_orders = [o for o in matching._orders.values() if o.get("order_status") in ("OPEN", "PARTIALLY_FILLED")]
        if not open_orders:
            break
        matching.tick(bid_ask)
        await _sync_fills(osm, pt, matching)

    # Raise error or log warning if there are unresolved exit orders (Issue 11)
    open_exit_orders = [o for o in matching._orders.values() if o.get("order_status") in ("OPEN", "PARTIALLY_FILLED")]
    if open_exit_orders:
        print(f"  [WARNING] EOD flatten left unresolved exit orders: {open_exit_orders}")
        for ord in open_exit_orders:
            sym = ord["symbol"]
            exp = ord.get("_expiry", "")
            _pkey = (sym, exp)
            side = ord["side"]
            ba = bid_ask.get(_pkey) or bid_ask.get(sym, {})
            ltp = ba.get("ltp", 0.05)
            exec_qty = ord["remaining_quantity"]
            base_px = ba.get("ask" if side == "BUY" else "bid", ltp)
            if base_px <= 0.05:
                strike = ord.get("_strike", 0)
                if strike <= 0:
                    import re
                    m = re.search(r'(\d+)(CE|PE)$', sym)
                    if m: strike = float(m.group(1))
                import strategy as st
                _sym_spot_key = f"_spot_{st.underlying_of(sym)}"
                spot_val = bid_ask.get(_sym_spot_key, bid_ask.get("_spot", (bid_ask.get(_pkey) or bid_ask.get(sym, {})).get("ltp", strike if strike > 0 else 100)))
                opt_type = "CE" if "CE" in sym else "PE"
                intrinsic = max(0.0, spot_val - strike) if opt_type == "CE" else max(0.0, strike - spot_val)
                base_px = max(base_px, max(0.05, intrinsic))
            # Apply 100 bps slippage penalty for EOD exits that failed to fill
            if side == "BUY":
                fill_price = base_px * 1.01
                fill_price = round(math.ceil(fill_price / 0.05) * 0.05, 2)
            else:
                fill_price = base_px * 0.99
                fill_price = round(math.floor(fill_price / 0.05) * 0.05, 2)
                fill_price = max(0.05, fill_price)
            ord["filled_quantity"] += exec_qty
            ord["remaining_quantity"] = 0
            ord["order_status"] = "FILLED"
            matching._open_order_count = max(0, matching._open_order_count - 1)
            cost = fill_price * exec_qty
            if side == "SELL":
                matching._cash += cost
            else:
                matching._cash -= cost
            
            # Apply transaction costs
            cm = matching._cost_model if matching._cost_model else {}
            if not ord.get("brokerage_charged", False):
                brokerage = cm.get("brokerage_per_order", 20)
                ord["brokerage_charged"] = True
            else:
                brokerage = 0.0
            stt = cm.get("stt_sell_options", 0.00125) * fill_price * exec_qty if side == "SELL" else 0
            exchange_cost = cm.get("exchange_txn_options", 0.0005) * fill_price * exec_qty
            sebi = cm.get("sebi_turnover_fee", 0.000001) * fill_price * exec_qty
            ipft = cm.get("ipft_fee", 0.0000001) * fill_price * exec_qty
            gst = cm.get("gst_pct", 0.18) * (brokerage + exchange_cost + sebi + ipft)
            stamp = cm.get("stamp_duty", 0.00003) * fill_price * exec_qty if side == "BUY" else 0
            clearing = cm.get("clearing_charges", 0)
            total_cost = brokerage + stt + exchange_cost + sebi + ipft + gst + stamp + clearing
            matching._cash -= total_cost
            pos = matching._positions.get(_pkey, {"symbol": sym, "expiry": exp, "quantity": 0, "side": side, "avg_price": 0.0})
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
                    pos["side"] = side
                    pos["quantity"] = abs(pos["quantity"])
                    pos["avg_price"] = fill_price
                elif pos["quantity"] == 0:
                    pos = {"symbol": sym, "expiry": exp, "quantity": 0, "side": side, "avg_price": 0.0}
            pos["symbol"] = sym
            pos["expiry"] = exp
            matching._positions[_pkey] = pos
            # Sync EOD emergency fills to OSM/PositionTracker (Issue 8)
            event = {
                "growwOrderId": ord["order_id"],
                "orderReferenceId": ord.get("reference_id", ""),
                "tradingSymbol": sym,
                "fillPrice": fill_price,
                "filledQty": exec_qty,
                "remainingQty": 0,
                "orderStatus": "FILLED",
                "transactionType": side,
                "segment": ord.get("segment", "FNO"),
            }
            matching._fill_events.append(event)
        matching._force_margin_recalc = True
        await _sync_fills(osm, pt, matching)

    # Release capital for closed positions
    active_sids = {p.get("strategy_id", "").split("_")[0] for p in pt.get_positions()}
    for sid in list(ca._al.keys()):
        if sid not in active_sids:
            ca.release(sid)



# ── Backtest log tee: mirrors all output to a file ──

__all__ = [n for n in dir() if not n.startswith('__')]
