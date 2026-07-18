from __future__ import annotations
import sys, os, math, json, csv, bisect, numpy as np, time as _real_time, types, asyncio as _real_asyncio, zlib
from datetime import datetime, timedelta as td, date as dtdate, timezone as tz
from collections import defaultdict, deque
import re
from dataclasses import dataclass, field
from typing import Optional, Callable
from threading import Thread, Event as ThreadEvent
import builtins
import contextvars
from functools import wraps

_tick_processing = contextvars.ContextVar("_tick_processing", default=False)
_original_asyncio_sleep = _real_asyncio.sleep
_tick_on_sleep = True

async def _mock_sleep(delay, result=None):
    await _original_asyncio_sleep(0)
    if _tick_processing.get():
        return result
    if _tick_on_sleep and getattr(builtins, "_matching_ref", None) is not None and getattr(builtins, "_bid_ask_ref", None) is not None:
        token = _tick_processing.set(True)
        try:
            if builtins._matching_ref._open_order_count > 0:
                if getattr(builtins, "_osm_ref", None) and getattr(builtins, "_mrc_ref", None):
                    _now_dt = get_virtual_dt()
                    if _now_dt:
                        _now_sec = _now_dt.hour * 3600 + _now_dt.minute * 60 + _now_dt.second
                        await _backtest_otr_chase(builtins._osm_ref, builtins._matching_ref, builtins._bid_ask_ref, builtins._mrc_ref, _now_sec)
                builtins._matching_ref.tick(builtins._bid_ask_ref)
                if getattr(builtins, "_pt_ref", None):
                    await _sync_fills(builtins._osm_ref, builtins._pt_ref, builtins._matching_ref)
        finally:
            _tick_processing.reset(token)
    return result

from .core import *
from .pricing import *
from .matching import *
from .mock_api import *
from .patcher import *

class _TeeOut:
    """Writes to both a file and the original stdout."""
    def __init__(self, filepath, orig_stdout):
        self.f = open(filepath, 'w', buffering=1, encoding='utf-8')  # line-buffered
        self.orig = orig_stdout
    def write(self, s):
        self.orig.write(s); self.orig.flush()
        self.f.write(s); self.f.flush()
    def flush(self):
        self.orig.flush()
        self.f.flush()
    def close(self):
        self.f.close()
    def isatty(self):
        return self.orig.isatty()


def _en(x, d=""):
    return getattr(x, "name", str(x).split('.')[-1].upper()) if x else d


class MockGL:
    def __init__(self, api, cfg_dict):
        self._ap = api
        self._fd = api.feed
        self._tk = "mock_token"
        self._tm: dict[str, int] = {}
        self.cfg = cfg_dict
        # Rate limiter: track orders per virtual minute (mirrors live RTL.consume)
        rl = cfg_dict.get("RATE_LIMITS", {})
        self._rl_orders_per_min = rl.get("orders_per_min", 1000)
        self._order_timestamps = []

    def _ensure_auth(self): pass

    def _reauth(self): pass

    def _api_call(self, fn, *a, _default=None, **kw):
        try:
            return fn(*a, **kw)
        except Exception:
            return _default

    def build_token_map(self): pass

    def place_order(self, symbol, qty, price, side, order_type, reference_id,
                    exchange="NSE", segment="FNO", product="NRML",
                    validity="DAY", trigger_price=None, **kwargs):
        # Rate-limit gate: reject if orders/min exceeded (mirrors live RTL.consume) using a sliding 60-second window
        now = get_virtual_time()
        self._order_timestamps = [t for t in self._order_timestamps if now - t < 60.0]
        self._order_timestamps.append(now)
        if len(self._order_timestamps) > self._rl_orders_per_min:
            print(f"  RATE_LIMIT: {len(self._order_timestamps)} orders/min exceeds {self._rl_orders_per_min}")
            return {"order_id": "", "status": "RATE_LIMITED"}
        side_str = _en(side)
        
        sn = "BUY" if _en(side) == "BUY" else "SELL"
        ot_name = _en(order_type)
        ot = "SL" if ot_name in ("SL", "SL_M") else (ot_name if ot_name in ("LIMIT", "MARKET") else "LIMIT")
        vn = "IOC" if _en(validity) == "IOC" else "DAY"
        resp = self._ap.place_order(
            trading_symbol=symbol, quantity=qty, price=price,
            transaction_type=sn, order_type=ot, validity=vn,
            exchange=exchange, segment=_en(segment), product=_en(product),
            order_reference_id=str(reference_id),
            trigger_price=trigger_price,
            is_exit=kwargs.get("is_exit", False))
        return {"order_id": resp.get("groww_order_id", ""),
                "status": resp.get("status") or resp.get("order_status", "OPEN"),
                "message": resp.get("message", "")}

    def cancel_order(self, broker_order_id, segment="FNO"):
        self._ap.cancel_order(groww_order_id=str(broker_order_id),
                              segment=_en(segment))
        return {"status": "CANCELLED"}

    def modify_order(self, broker_order_id, order_context,
                     segment="FNO", order_type="LIMIT"):
        ot_name = _en(order_type)
        self._ap.modify_order(
            groww_order_id=str(broker_order_id),
            quantity=order_context.get("quantity", 0),
            price=order_context.get("price", 0),
            trigger_price=order_context.get("trigger_price"),
            order_type=ot_name if ot_name in ("LIMIT", "MARKET", "SL") else "LIMIT",
            segment=_en(segment))
        return {"status": "OPEN"}

    def get_quote(self, exchange, segment, trading_symbol):
        q = self._ap.get_quote(trading_symbol=trading_symbol,
                                exchange=exchange,
                                segment=segment.name if hasattr(segment, "name") else str(segment))
        import sys
        st_mod = sys.modules.get("strategy") or globals().get("_st_ref")
        if st_mod is not None and hasattr(st_mod, "QT"):
            QT = st_mod.QT
        else:
            from dataclasses import dataclass
            @dataclass
            class QT:
                bid: float
                ask: float
                ltp: float
                volume: int
                oi: int
                iv: float = 0.0
        return QT(bid=float(q.get("bid_price", q.get("bid", 0))),
                  ask=float(q.get("offer_price", q.get("ask", 0))),
                  ltp=float(q.get("last_price", q.get("ltp", 0))),
                  volume=int(q.get("volume", 0)),
                  oi=int(q.get("open_interest", q.get("oi", 0))),
                  iv=float(q.get("implied_volatility", 0)))

    def get_ltp(self, symbols):
        seg = "FNO"
        exs = tuple(f"NSE_{sym}" for sym in symbols)
        resp = self._ap.get_ltp(exchange_trading_symbols=exs, segment=seg)
        return {sym: float(resp.get(f"NSE_{sym}", {}).get("last_price", 0)
                          if isinstance(resp.get(f"NSE_{sym}", {}), dict)
                          else resp.get(f"NSE_{sym}", 0))
                for sym in symbols}

    def get_ohlc(self, symbols, segment="FNO"):
        seg = segment if isinstance(segment, str) else (segment.name if hasattr(segment, "name") else "FNO")
        exs = tuple(f"NSE_{sym.split(':')[-1]}" for sym in symbols)
        resp = self._ap.get_ohlc(exchange_trading_symbols=exs, segment=seg)
        result = {}
        for sym in symbols:
            u = sym.split(":")[-1] if ":" in sym else sym
            k = f"NSE_{u}"
            d = resp.get(k, {})
            result[sym] = {"open": float(d.get("open", 0)),
                           "high": float(d.get("high", 0)),
                           "low": float(d.get("low", 0)),
                           "close": float(d.get("close", 0))}
        return result

    def get_option_chain(self, u, expiry=None):
        if expiry:
            return self._ap.get_option_chain(exchange="NSE", underlying=u,
                                              expiry_date=expiry)
        exps = self._ap.get_expiries(underlying=u, exchange="NSE")
        if exps and exps.get("expiries"):
            return self._ap.get_option_chain(exchange="NSE", underlying=u,
                                              expiry_date=exps["expiries"][0])
        return {"strikes": {}}

    def get_expiry_dates(self, underlying):
        exps = self._ap.get_expiries(underlying=underlying, exchange="NSE")
        return exps.get("expiries", []) if isinstance(exps, dict) else []

    def get_index_tick(self, underlying):
        q = self._ap.get_quote(trading_symbol=underlying, exchange="NSE",
                                segment="CASH")
        return {"underlying": underlying,
                "ltp": float(q.get("last_price", 0)),
                "open": float(q.get("open", 0)),
                "high": float(q.get("high", 0)),
                "low": float(q.get("low", 0))}

    def get_index_prev_close(self, underlying):
        global _prev_close_ref
        return {"prev_close": _prev_close_ref, "underlying": underlying}

    def get_positions(self):
        return self._ap.get_positions_for_user(segment="FNO").get("positions", [])

    def get_positions_for_user(self, segment="FNO"):
        return self._ap.get_positions_for_user(
            segment=segment.name if hasattr(segment, "name") else str(segment)
        ).get("positions", [])

    def get_order_list(self, segment="FNO", page=0, page_size=25):
        return self._ap.get_order_list(
            segment=segment.name if hasattr(segment, "name") else str(segment),
            page=page, page_size=page_size)

    def get_margin(self):
        m = self._ap.get_available_margin_details()
        return {"clear_cash": float(m.get("clear_cash", 0)),
                "net_margin_used": float(m.get("net_margin_used", 0)),
                "collateral_used": float(m.get("collateral_used", 0)),
                "collateral_available": float(m.get("collateral_available", 0)),
                "fno_margin_details": m.get("fno_margin_details", {})}

    def get_available_margin_details(self):
        return self.get_margin()

    def get_all_instruments(self):
        return self._ap.get_all_instruments()

    def get_orders(self):
        return self._ap.get_order_list(segment="FNO").get("order_list", [])

    def generate_socket_token(self, key_pair):
        return {"socket_token": "mock"}

    def start_feed(self, main_loop, queue):
        pass

    def get_order_margin(self, legs):
        """NSE SPAN+Exposure pre-trade estimate via the shared model (strategy.margin), so the
        estimate == the live broker adapter == the Rust margin gate (supersedes the old #10
        per-formula estimate that drifted from the gate). Margin params in CFG['MARGIN'] (never
        tuned). spot=0 -> the short strike is used as the spot proxy (strikes ~ spot)."""
        from strategy.margin import compute_margin
        return compute_margin(legs, self.cfg, spot=0.0)

    def close(self):
        if hasattr(self._ap, 'feed') and self._ap.feed:
            if hasattr(self._ap.feed, 'close'):
                self._ap.feed.close()
        if hasattr(self._ap, 'close'):
            self._ap.close()


def _resolve_lot_for_date(ix_cfg: dict, ix: str, date_val):
    """Per-index lot for a date: lot_schedule > known-name historical table >
    static config lot. Returns None when nothing resolves (caller decides)."""
    _sched = ix_cfg.get("lot_schedule")
    if _sched:
        _lot = None
        for _from, _l in sorted(_sched, key=lambda r: str(r[0])):
            if str(date_val) >= str(_from):
                _lot = int(_l)
        return _lot
    if ix in PricingEngine.KNOWN_LOT_INDICES:
        return PricingEngine.lot_size_for(date_val, ix)
    _static = ix_cfg.get("lot")
    return int(_static) if _static else None


async def _run_backtest_async_inner(data_file: str, start: str = None, end: str = None,
                              fast_mode: bool = False,
                              accurate_mode: bool = False,
                              base_vol: float = 0.18,
                              risk_free_rate: float = 0.065,
                              data_dir: str = "",
                              banknifty_data_file: str = None,
                              spot_files: dict = None,
                              cfg_overrides: dict = None) -> dict:
    """Async daily lifecycle backtest loop with real historical F&O data.

    - Bars filtered to market hours (09:15-15:30 weekdays)
    - Grouped by trading day with pre-market boot, intraday loop, EOD flatten
    - Signals routed through EX.execute_signal()
    - _mock_sleep triggers matching.tick() for EX wait loops
    """
    global _shutdown, _matching_ref, _bid_ask_ref, _tick_on_sleep, _DATA_DIR, _virtual_dt, _virtual_time
    _virtual_dt = None
    _virtual_time = 0.0
    _shutdown = False
    _tick_on_sleep = True
    globals()["_DATA_DIR"] = data_dir

    _orig_stdout = sys.stdout
    _orig_stderr = sys.stderr
    _tee = None
    _tee_err = None
    _cfg_saved = {}

    # 1. Install patches (handled by wrapper)
    # 2. Load CSV data
    bars = load_csv_data(data_file, start, end)
    if not bars:
        print("ERROR: No CSV data loaded.")
        return {"error": "no_data"}

    # Phase 4a: Filter to market hours
    bars = filter_market_hours(bars)
    print(f"Loaded {len(bars)} bars (market-hours filtered) from {data_file}")

    # 2b. Load additional per-index spot data (multi-underlying backtests).
    # spot_files = {label: csv_path} for every NON-primary index; the legacy
    # banknifty_data_file kwarg maps to {"BANKNIFTY": path}, and the legacy
    # banknifty_spot.csv sibling of data_file is still auto-detected.
    aux_bar_by_ts: dict = {}    # {label: {ts: bar}}
    aux_close_by_ts: dict = {}  # {label: {ts: close}}
    aux_sorted_ts: dict = {}    # {label: sorted ts list}
    _spot_files = {k: v for k, v in (spot_files or {}).items() if v}
    if banknifty_data_file and "BANKNIFTY" not in _spot_files:
        _spot_files["BANKNIFTY"] = banknifty_data_file
    if "BANKNIFTY" not in _spot_files:
        _candidate = os.path.join(os.path.dirname(os.path.abspath(data_file)), "banknifty_spot.csv")
        if os.path.exists(_candidate):
            _spot_files["BANKNIFTY"] = _candidate
    for _lbl in list(_spot_files):
        _path = _spot_files[_lbl]
        if not os.path.exists(_path):
            print(f"WARNING: spot file for '{_lbl}' not found: {_path}")
            _spot_files.pop(_lbl)
            continue
        _raw = filter_market_hours(load_csv_data(_path, start, end))
        aux_bar_by_ts[_lbl] = {b["_ts"]: b for b in _raw}
        aux_close_by_ts[_lbl] = {b["_ts"]: float(b.get("close", 0)) for b in _raw}
        aux_sorted_ts[_lbl] = sorted(aux_bar_by_ts[_lbl])
        print(f"Loaded {len(_raw)} {_lbl} bars from {_path}")

    def _lookup_aux_bar(lbl: str, ts_val: datetime) -> dict | None:
        """Aux-index bar at ts: exact match first, then nearest within 5 min."""
        _bmap = aux_bar_by_ts.get(lbl)
        if not _bmap:
            return None
        exact = _bmap.get(ts_val)
        if exact is not None:
            return exact
        _sts = aux_sorted_ts.get(lbl) or []
        idx = bisect.bisect_left(_sts, ts_val)
        best_ts = None
        for candidate_idx in (idx - 1, idx):
            if 0 <= candidate_idx < len(_sts):
                if best_ts is None or abs((_sts[candidate_idx] - ts_val).total_seconds()) < abs((best_ts - ts_val).total_seconds()):
                    best_ts = _sts[candidate_idx]
        if best_ts is not None and abs((best_ts - ts_val).total_seconds()) <= 300:
            return _bmap[best_ts]
        return None

    def _lookup_aux_spot(lbl: str, ts_val: datetime) -> float:
        bar_val = _lookup_aux_bar(lbl, ts_val)
        return float(bar_val.get("close", 0.0)) if bar_val else 0.0

    # Phase 4b: Group by trading day
    day_groups = group_by_trading_day(bars)
    print(f"Grouped into {len(day_groups)} trading days")

    # Build prev_day_close map for Phase 3c
    prev_close_map = build_prev_close_map(bars)
    # Per-aux-index prev_close maps for the circuit breaker
    aux_prev_close_map: dict = {}
    for _lbl, _cmap in aux_close_by_ts.items():
        aux_prev_close_map[_lbl] = build_prev_close_map(
            [{"_ts": ts, "close": px} for ts, px in _cmap.items()])

    # 3. Import strategy (now patched)
    # Import strategy after patches are in place (for virtual clock, datetime overrides)
    # If strategy was already imported (e.g. by other test files), its `datetime` binding
    # is stale. Evict and re-import so `from datetime import datetime` picks up the patched class.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    # if "strategy" in sys.modules:
    #     del sys.modules["strategy"]
    import strategy as st
    
    class BacktestClock:
        def monotonic(self):
            return get_virtual_time()
        def time(self):
            return get_virtual_time()
        def now(self):
            return get_virtual_dt()

    st.clock = BacktestClock()

    # 3.5 Apply CFG overrides (e.g., for E2E tests with synthetic data)
    _cfg_saved = {}
    if getattr(globals().get("args", None), "override", None) or locals().get("cfg_overrides", None):
        cfg_overrides = locals().get("cfg_overrides", {})
        import copy
        def deep_update(d, u):
            for k, v in u.items():
                if isinstance(v, dict) and k in d and isinstance(d[k], dict):
                    deep_update(d[k], v)
                else:
                    d[k] = v
        for section, vals in cfg_overrides.items():
            if section in st.CFG:
                _cfg_saved[section] = copy.deepcopy(st.CFG[section])
                if isinstance(st.CFG[section], dict) and isinstance(vals, dict):
                    deep_update(st.CFG[section], vals)
                else:
                    st.CFG[section] = vals
            else:
                _cfg_saved[section] = None
                st.CFG[section] = vals

    # 4. Override CFG for backtest
    cfg = dict(st.CFG)
    # (Enabled indices with no spot source are disabled generically, with a loud
    # warning, right before module construction — see the enabled_underlyings block.)
    cfg["MODE"] = "BACKTEST"
    cfg["BYPASS_SETTLING_WINDOW"] = True
    cfg["BATCH_WINDOW_SEC"] = 0  # disable batching in backtest; every request processes immediately
    cfg["BACKTEST_FAST_MODE"] = fast_mode
    # 4.5: Seed RNG for reproducible backtests
    import random
    seed = cfg.get("BACKTEST_SEED", 42)
    if seed is not None:
        random.seed(seed)
        np.random.seed(seed)

    # 5. Set up file logging — custom log filename support for test isolation
    # repo_root/backtest/upstox_data: THREE dirname hops from backtest/runner/engine.py
    # (two hops — the pre-package-refactor count — landed in a stray backtest/backtest/upstox_data)
    _log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'backtest', 'upstox_data')
    os.makedirs(_log_dir, exist_ok=True)
    _log_filename = cfg.get("BACKTEST_LOG_FILENAME", "master.log")
    _log_path = os.path.join(_log_dir, _log_filename)
    
    # DO NOT REDIRECT STDOUT IN FAST MODE (It causes catastrophic Thread Race Conditions in Optuna)
    if not fast_mode:
        _orig_stdout = sys.stdout
        _orig_stderr = sys.stderr
        _tee = _TeeOut(_log_path, _orig_stdout)
        _tee_err = _TeeOut(_log_path, _orig_stderr)
        sys.stdout = _tee
        sys.stderr = _tee_err
        print(f"Log file: {_log_path}")
    else:
        _orig_stdout = sys.stdout
        _orig_stderr = sys.stderr
        _tee = None
        _tee_err = None

    total_capital = cfg["TOTAL_CAPITAL"]

    # 5.5. Load historical F&O data for the backtest date range
    global _option_loader
    _option_loader = None
    # Determine date range from actual bars
    _loader_start = None
    _loader_end = None
    if bars:
        _loader_start = bars[0]["_ts"].strftime("%Y-%m-%d")
        _loader_end = bars[-1]["_ts"].strftime("%Y-%m-%d")
    _dd = data_dir if data_dir else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "backtest", "upstox_data")
    _merged_p = os.path.join(_dd, "merged.parquet")
    # merged_sorted.parquet is THE canonical artifact (identical 137.8M rows); merged.parquet is the
    # unsorted sibling and may be absent (a fresh HF fetch ships only merged_sorted). Resolve to it
    # BEFORE the existence gate, else an env with only merged_sorted never builds the loader -> the
    # engine runs with NO real chains -> 0 trades, silently. (This gate, not the objective, is why
    # every AWS trial scored 0 trades.)
    if not os.path.exists(_merged_p):
        _alt = os.path.join(_dd, "merged_sorted.parquet")
        if os.path.exists(_alt):
            _merged_p = _alt
    if os.path.exists(_merged_p):
        _option_loader = OptionChainLoader(_merged_p,
                                           start_date=_loader_start,
                                           end_date=_loader_end)
        if not _option_loader.is_active:
            raise RuntimeError(
                f"OptionChainLoader failed to load data for range [{_loader_start}, {_loader_end}] "
                f"from {_merged_p}. Ensure merged.parquet covers the backtest date range.")
        print(f"Real F&O data active: {_merged_p}")
        # Report per-underlying timestamp counts
        if _option_loader._df is not None:
            for _u in ["NIFTY", "BANKNIFTY"]:
                _u_ts_count = _option_loader._df[_option_loader._df["trading_symbol"].str.startswith(_u)]["timestamp"].nunique()
                if _u_ts_count:
                    print(f"  {_u}: {_u_ts_count} timestamps loaded")
    if _option_loader is None:
        # A run with no real chains silently trades synthetic Black-Scholes prices
        # and produces confident fake results (2026-07-02 forensic finding; also
        # the AWS 0-trades incident). Refuse by default; only synthetic-fixture
        # tests may opt in.
        if os.environ.get("BACKTEST_ALLOW_SYNTHETIC_CHAINS") != "1":
            raise RuntimeError(
                f"No merged(.sorted).parquet found under '{_dd}' — refusing to backtest on "
                f"synthetic BS chains. Point data_dir at the real dataset, or set "
                f"BACKTEST_ALLOW_SYNTHETIC_CHAINS=1 (synthetic-fixture tests only).")
        print(f"[WARN] SYNTHETIC CHAINS: no parquet under {_dd} — BS-model pricing (env-allowed)")

    # 6. Create pricing and matching engines
    pricing = PricingEngine(risk_free_rate=risk_free_rate, base_vol=base_vol)
    # Wire expiry rules from INDICES config (WEEKLY/MONTHLY)
    for _uidx, _ucfg in cfg.get("INDICES", {}).items():
        pricing._expiry_rules[_uidx] = _ucfg.get("expiry_rule", "WEEKLY")
    matching = MatchingEngine(total_capital=total_capital)
    matching.set_cost_model(cfg.get("COST_MODEL", {}))
    # Backtest mode: fill orders in 1-2 ticks instead of 7-10
    matching.absorb_limit_lots = (20, 50)
    _matching_ref = matching
    builtins._matching_ref = matching

    # 6. Create MockGrowwAPI and wire it up
    from growwapi import GrowwAPI as PatchedGrowwAPI
    mock_api = PatchedGrowwAPI("mock_token")
    mock_api._matching = matching
    mock_api._pricing = pricing
    mock_api._csv_bars = bars
    mock_api._aux_bars_by_und = {lbl: [aux_bar_by_ts[lbl][t] for t in aux_sorted_ts[lbl]]
                                 for lbl in aux_bar_by_ts}
    mock_api._bnf_bars = mock_api._aux_bars_by_und.get("BANKNIFTY", [])
    mock_api._lookup_aux_bar = _lookup_aux_bar
    mock_api._lookup_bnf_bar = lambda ts_val: _lookup_aux_bar("BANKNIFTY", ts_val)

    mock_feed = MockGrowwFeed(mock_api)
    mock_api.feed = mock_feed

    # 7. Create GL adapter with mock API
    adapter = MockGL(mock_api, cfg)

    # 8. Create strategy components
    osm = st.OSM(cfg, adapter)
    pt = st.PositionTracker()
    global _osm_ref, _pt_ref, _st_ref
    builtins._osm_ref = osm
    builtins._pt_ref = pt
    builtins._st_ref = st
    mc = st.MarginCache(cfg)
    rl = st.RateLimiter(cfg)
    twap = st.TWAPController(cfg)
    ca = st.CapitalAllocator(cfg)
    mrc = st.RiskController(cfg, pt, mc, osm, adapter)
    global _mrc_ref
    builtins._mrc_ref = mrc
    builtins._mrc_ref = mrc
    builtins._osm_ref = osm
    builtins._pt_ref = pt
    ca.mrc = mrc
    ptv = st.PreTradeValidator(cfg, mrc, mc, rl, [])
    pt.cfg = cfg
    pt.ada = adapter
    pt.osm = osm

    _mod_cls = {1: st.Module1IronCondor, 2: st.Module2CreditSpreads, 3: st.Module3CalendarSpreads, 4: st.Module4BullPutSpread, 5: st.Module5TailHedge, 6: st.Module6ZeroDTE}

    # Build per-underlying module groups
    modules_by_und = {}
    enabled_underlyings = [u for u, c in cfg.get("INDICES", {}).items() if c.get("enabled")]
    if not enabled_underlyings:
        cfg["INDICES"]["NIFTY"] = {"modules": [1], "enabled": True, "lot": 65}
        enabled_underlyings = ["NIFTY"]
    # Label hygiene: chain attribution is prefix-based, so one enabled label being
    # a prefix of another (NIFTY vs NIFTYNXT50) relies on the loader's shadow
    # filter + longest-prefix symbol resolution. Surface it loudly.
    for _a in enabled_underlyings:
        for _b in enabled_underlyings:
            if _a != _b and _b.startswith(_a):
                print(f"WARNING: index label '{_a}' is a prefix of enabled label '{_b}' — "
                      f"symbols resolve longest-prefix-first and chains are shadow-filtered; "
                      f"prefer prefix-free labels if possible")
    # An enabled non-primary index with no spot source cannot trade honestly —
    # disable it loudly (the legacy BANKNIFTY-only behavior, made generic).
    if len(enabled_underlyings) > 1:
        for _lbl in enabled_underlyings[1:]:
            if _lbl not in aux_bar_by_ts:
                print(f"WARNING: no spot data for enabled index '{_lbl}' "
                      f"(pass spot_files={{'{_lbl}': <csv>}}) — disabling it for this run")
                cfg["INDICES"][_lbl]["enabled"] = False
        enabled_underlyings = [u for u in enabled_underlyings if cfg["INDICES"][u].get("enabled")]

    for und_name in enabled_underlyings:
        mod_nums = cfg["INDICES"][und_name].get("modules", [])
        modules_by_und[und_name] = [_mod_cls[m](cfg, adapter, osm, pt, mc)
                                     for m in mod_nums if m in _mod_cls]

    modules = []
    for ml in modules_by_und.values():
        modules.extend(ml)

    # Attach the risk controller to every module (live does this at core.py:369). Without it,
    # getattr(self,'mrc',None) is None and modules size off the STATIC TOTAL_CAPITAL instead of the
    # live current_equity -> wrong sizing/capital_required vs live. mrc.current_equity is updated each bar.
    for _m in modules:
        _m.mrc = mrc

    # Optional rejection observability (Workstream A): when BACKTEST_RECORD_RJ is
    # set, attach a counting sink to every module so metrics report why each module
    # rejected (counts + a sample payload per reason). Bounded memory; off by default.
    _rj_sink = None
    if cfg.get("BACKTEST_RECORD_RJ"):
        class _RJSink:
            __slots__ = ("counts", "samples")
            def __init__(self): self.counts = {}; self.samples = {}
            def append(self, item):
                k = (item[0], item[1])
                self.counts[k] = self.counts.get(k, 0) + 1
                if k not in self.samples: self.samples[k] = item[2]
        _rj_sink = _RJSink()
        for _m in modules:
            _m._rj_sink = _rj_sink

    underlying = enabled_underlyings[0] if enabled_underlyings else "NIFTY"
    primary_underlying = underlying

    # Inject dynamic lot/freeze
    for ix in cfg.get("INDICES", {}):
        if cfg["INDICES"][ix].get("enabled"):
            if day_groups and day_groups[0]:
                dt_val = day_groups[0][0]["_ts"].date()
            else:
                dt_val = dtdate.today()
            # Lot precedence: explicit lot_schedule > historical table for the
            # known NSE names > static config lot > hard error. Arbitrary labels
            # must configure their lot; known names keep the date-tiered history.
            _ix_cfg = cfg["INDICES"][ix]
            _lot = _resolve_lot_for_date(_ix_cfg, ix, dt_val)
            if _lot is None:
                if _ix_cfg.get("lot_schedule"):
                    raise RuntimeError(f"INDICES['{ix}'] lot_schedule has no entry on/before {dt_val}")
                raise RuntimeError(f"INDICES['{ix}'] needs 'lot' or 'lot_schedule' (unknown index label)")
            _ix_cfg["lot"] = _lot
            _ix_cfg["freeze_quantity"] = cfg.get("FREEZE_LIMITS", {}).get(
                ix, _ix_cfg.get("freeze_quantity") or FREEZE_DEFAULTS.get(ix, 1800))

    # Phase 5b: Create EX instance for signal routing
    ex = st.ExecutionSequencer(osm, adapter, rl, pt)

    # GUARDRAIL: rv_calc (the LIVE strategy.models.RealizedVol) is fed below but its
    # .compute() is intentionally NEVER consumed. The RV that reaches modules is
    # pricing.realized_vol() (see ~858/980), which derives a true 5-MIN return from a
    # 6-bar buffer. Do NOT "fix fidelity" by switching modules to rv_calc.compute(): it
    # is fed bar-to-bar (1-min) returns here, so the live class would annualize a 1-min
    # return by the 5-min factor and OVERSTATE rv ~2.24x (the exact bug pricing.py was
    # built to avoid). pricing.RealizedVol already shares live's RV config (RV_MAXLEN +
    # annualization) and is calibrated to live within ~5%; that is the faithful path.
    rv_calc = st.RealizedVol()
    # Pre-seed rv_calc with recent bar-to-bar returns (~3000 bars)
    if day_groups and day_groups[0]:
        _first_ts = day_groups[0][0]["_ts"]
        _rv_bars = []
        for _rb in bars:
            _rts = _rb["_ts"]
            if _rts >= _first_ts:
                break
            _rv_bars.append(float(_rb.get("close", 0)))
        _rv_bars = _rv_bars[-3000:]
        _rvprev = None
        for _rs in _rv_bars:
            if _rvprev is not None and _rvprev > 0:
                rv_calc.add_bar(_rs, _rvprev)
            _rvprev = _rs
        
        # Pre-seed pricing engine realised vol with historical data (up to 7500 bars)
        _p_bars = []
        for _rb in bars:
            _rts = _rb["_ts"]
            if _rts >= _first_ts:
                break
            _p_bars.append(float(_rb.get("close", 0)))
        _p_bars = _p_bars[-7500:]
        _pprev = None
        for _ps in _p_bars:
            if _pprev is not None and _pprev > 0:
                pricing.add_bar(_ps, _pprev, underlying)
            _pprev = _ps
        # Pre-seed per-index realized vol for aux indices from their own history
        for _lbl in aux_bar_by_ts:
            if _lbl not in enabled_underlyings:
                continue
            _ab = [float(aux_bar_by_ts[_lbl][t].get("close", 0))
                   for t in aux_sorted_ts[_lbl] if t < _first_ts][-7500:]
            _apv = None
            for _asx in _ab:
                if _apv is not None and _apv > 0:
                    pricing.add_bar(_asx, _apv, _lbl)
                _apv = _asx
    iv_pct_by_und = {u: st.IVPercentile() for u in enabled_underlyings}
    iv_pct = iv_pct_by_und.get(underlying) or st.IVPercentile()
    # (IV percentile seeded naturally from backtest bars; floor prevents zero-ivp regimes)
    # Must mirror the LIVE construction (core.py:736) exactly, else the backtest
    # under-represents M2: omitting slope_min defaulted it to 0.001 (20x the configured
    # momentum_slope_min=5e-05), so direction() was ~never set and M2.evaluate() was
    # never reached in backtest while it would fire live. Fidelity gap -> fixed.
    momentum_by_und = {u: st.MomentumTracker(
        period=cfg["MODULE_2"].get("momentum_period", 20),
        slope_min=cfg["MODULE_2"]["momentum_slope_min"],
        candles_min=cfg["MODULE_2"]["momentum_candles"]) for u in enabled_underlyings}
    if os.environ.get("EDGE_PROBE_MODE"):
        # Positive-control detector test (backtest-only, provably inert when unset).
        from .probe import ProbeMomentum
        momentum_by_und = {u: ProbeMomentum(m) for u, m in momentum_by_und.items()}
        print(f"[EDGE-PROBE] momentum direction overridden: mode={next(iter(momentum_by_und.values())).mode}")
    momentum = momentum_by_und.get(underlying) or next(iter(momentum_by_und.values()))

    eod_ivs: list[float] = []
    equity_curve: list[tuple] = []
    peak_equity = total_capital
    start_equity = total_capital
    min_equity_intraday = total_capital
    max_dd_intraday = 0.0
    iv_history: list[float] = []
    total_theta_decay = 0.0
    prev_vtime = None
    last_month = None

    # Phase 3c: prev_day_close tracking
    sorted_dates = sorted(prev_close_map.keys())
    prev_day_close = None
    _prev_bar_close = None  # For per-bar RV calculation (primary index)
    _prev_close_by_und: dict = {}  # per-index previous bar close (aux indices)
    # Find initial prev_close from day before first trading day
    if sorted_dates:
        first_date = day_groups[0][0]["_ts"].date()
        for i, d in enumerate(sorted_dates):
            if d >= first_date and i > 0:
                prev_day_close = prev_close_map[sorted_dates[i - 1]]
                break
        if prev_day_close is None and sorted_dates:
            # Use first day's close as fallback
            prev_day_close = prev_close_map.get(sorted_dates[0], float(bars[0].get("close", 24000.0)) if bars else 24000.0)

    und_info = ", ".join(f"{u}({len(modules_by_und[u])}m)" for u in modules_by_und)
    print(f"Starting backtest: {len(day_groups)} trading days, {len(bars)} bars, underlyings=[{und_info}]")
    globals()["_FAST_MODE"] = cfg.get("BACKTEST_FAST_MODE", False)  # sub-bar processing needed for fills

    globals()["_matching_ref"] = matching
    globals()["_ACCURATE_MODE"] = accurate_mode
    _FAST_MODE = globals()["_FAST_MODE"]
    _ACCURATE_MODE = globals()["_ACCURATE_MODE"]
    _timers: dict = {}
    globals()['_timers'] = _timers
    for k in ['chain','bidask','backchain','tick','sync','exitcheck','eval','sigexec','otr','other']:
        _timers.setdefault(k, 0.0)
    _bar_times: list = []
    globals()['_bar_times'] = _bar_times

    # Import OS.FILLED once for sync_fills

    # Phase 4c: Daily lifecycle loop
    _fallback_2025 = ["2025-01-26","2025-02-26","2025-03-14","2025-03-31","2025-04-10","2025-04-14","2025-04-18","2025-05-01","2025-06-07","2025-07-17","2025-08-15","2025-08-16","2025-08-27","2025-10-01","2025-10-02","2025-10-21","2025-10-22","2025-11-05","2025-11-26","2025-12-25"]
    _fallback_2026 = ["2026-01-26","2026-02-17","2026-03-03","2026-03-30","2026-04-01","2026-04-02","2026-04-03","2026-04-06","2026-04-14","2026-05-01","2026-05-27","2026-08-15","2026-08-19","2026-09-16","2026-10-02","2026-10-20","2026-10-21","2026-11-04","2026-11-05","2026-12-25"]
    h2025 = cfg.get("NSE_HOLIDAYS_2025")
    if not h2025:
        h2025 = _fallback_2025
    h2026 = cfg.get("NSE_HOLIDAYS_2026")
    if not h2026:
        h2026 = _fallback_2026
    _holidays = set(h2025 + h2026)
    _last_known_spots = {}
    _last_known_spot_ts = {}
    early_stop_triggered = False
    halted_early = False  # set if the fast_mode kill-switch aborts the run early
    fast_mode_cooldowns = set()
    for day_idx, day_bars in enumerate(day_groups):
        fast_mode_cooldowns.clear()
        if not day_bars:
            continue  # Phase 4d: skip empty days

        first_ts = day_bars[0]["_ts"]
        if first_ts.date().strftime("%Y-%m-%d") in _holidays:
            continue  # Skip NSE holidays
        last_ts = day_bars[-1]["_ts"]
        current_date = first_ts.date()
        current_month = current_date.month
        if last_month is not None and current_month != last_month:
            matching._symbol_costs.clear()
        last_month = current_month
        # Load this day's option chain data (keeps memory per-day)
        if _option_loader is not None:
            _option_loader.load_day(current_date)
        _exited_strategies: set = set()  # track which strategies exited today
        _exits_in_flight.clear()  # reset flight exits daily (Issue 15)
        _deploying = False  # True during EX.execute_signal

        # Phase 4c step 1: Pre-market boot (09:15)
        set_virtual_time(first_ts)
        current_bar_idx = bars.index(day_bars[0])
        mock_api._current_bar_idx = current_bar_idx

        # Update lot size for this date (same precedence as setup: lot_schedule >
        # known-name historical table > keep the validated static config lot)
        for ix in cfg.get("INDICES", {}):
            if cfg["INDICES"][ix].get("enabled"):
                _day_lot = _resolve_lot_for_date(cfg["INDICES"][ix], ix, current_date)
                if _day_lot:
                    cfg["INDICES"][ix]["lot"] = _day_lot

        # Seed IV percentile from previous EOD
        if eod_ivs:
            iv_pct.seed(eod_ivs[-1])  # Already in percent

        # Cold-boot recovery: sync PT from matching engine positions
        await _cold_boot_recovery(pt, matching, osm)

        # Reset kill-switch state at start of each day
        mrc.reset_peak_equity()
        mrc.halt = False  # clear halt flag so new day can trade
        mrc._kill_quiet = False  # reset kill switch log gate
        mrc.update_equity({}, float(matching.get_cash()))  # seed peak from current cash (pure cash, no MTM double-count)

        # Phase 3c: Set prev_day_close for circuit breaker (stable within day)
        if prev_day_close is not None:
            global _prev_close_ref; _prev_close_ref = prev_day_close
            mrc.set_prev_close(underlying, prev_day_close)
        # Set aux-index prev_close for the circuit breaker (any enabled non-primary index)
        for _lbl in enabled_underlyings:
            if _lbl == underlying:
                continue
            _pmap = aux_prev_close_map.get(_lbl)
            if not _pmap:
                continue
            _sorted_dates = sorted(_pmap.keys())
            _aux_prev = None
            for _bd in reversed(_sorted_dates):
                if _bd < current_date:
                    _aux_prev = _pmap[_bd]
                    break
            if _aux_prev is None:
                _aux_prev = _pmap.get(_sorted_dates[0])
            if _aux_prev is not None:
                mrc.set_prev_close(_lbl, _aux_prev)

        # Phase 4c step 2: Intraday loop with sub-bar processing (Phase C)
        for bar in day_bars:
            ts = bar["_ts"]
            set_virtual_time(ts)
            mock_api._current_bar_idx = current_bar_idx

            close_px = float(bar.get("close", 0))
            current_bar_idx += 1
            open_px = float(bar.get("open", close_px))
            high_px = float(bar.get("high", close_px))
            low_px = float(bar.get("low", close_px))
            # Phase H1: Set prev/current close and open for TWAP interpolation
            global _current_close_ref
            _current_close_ref = close_px
            _now_sec = _sec_of_day(ts)
            # Hourly equity snapshot (top of each hour)
            if _now_sec % 3600 < 60 and _now_sec >= 36000:
                eq = mrc.current_equity
                # print(f"  EQ {ts.strftime('%H:%M')} {current_date}  equity={eq:,.0f}  spot={close_px:,.0f}")
                # Native Optuna early-stopping killswitch (only active in fast_mode)
                if fast_mode and peak_equity > 0 and eq > 0:
                    current_dd = (max(peak_equity, eq) - eq) / max(peak_equity, eq)
                    kill_pct = cfg.get("RISK_LIMITS", {}).get("kill_switch_pct", 0.20)
                    if current_dd >= kill_pct:
                        print(f"  [KILLSWITCH] Drawdown hit {current_dd:.1%} (limit {kill_pct:.1%}). Pulling the plug.")
                        early_stop_triggered = True
                        break
            spot = close_px  # default for backward compat
            # Per-underlying spot: the primary index uses close_px, every other
            # enabled index reads its own spot series.
            spot_by_underlying: dict[str, float] = {primary_underlying: spot}
            for _lbl in enabled_underlyings:
                if _lbl == primary_underlying or _lbl not in aux_close_by_ts:
                    continue
                _aux_spot = _lookup_aux_spot(_lbl, ts)
                if _aux_spot > 0:
                    spot_by_underlying[_lbl] = _aux_spot
            # Maintain a cache of last known spots to prevent NIFTY fallback leaks
            for k, v in spot_by_underlying.items():
                _last_known_spots[k] = v
                _last_known_spot_ts[k] = ts
            # For non-primary underlyings not in spot_by_underlying, fail if spot is missing or stale
            for _eu in enabled_underlyings:
                if _eu not in spot_by_underlying:
                    last_ts = _last_known_spot_ts.get(_eu)
                    if last_ts and (ts - last_ts).total_seconds() <= 300:
                        spot_by_underlying[_eu] = _last_known_spots[_eu]
                    else:
                        raise ValueError(f"Spot data missing for underlying {_eu} at {ts}")

            # Phase C: Build sub-bar points (open, high, low, close) deduplicated
            # Set _FAST_MODE=True in globals to skip sub-bar processing for speed
            # Set _ACCURATE_MODE=True to use deterministic [open, close] sub-points
            # Force always using [open, high, low, close] (randomized order) to catch all intra-bar price action (stop losses, margin calls)
            import random
            if random.random() < 0.5:
                sub_spots = [open_px, high_px, low_px, close_px]
            else:
                sub_spots = [open_px, low_px, high_px, close_px]

            # Track if this is the first sub-bar for momentum/RV updates
            chain = None; expiries = []; atm_iv = 0; iv_pct_val = 0; rv_val = 0
            back_chain = None; back_iv = 0
            chains: dict = {}; back_chains: dict = {}

            _bar_t0 = _real_time.perf_counter()
            # Cache chains and bid_ask across sub-bars within same bar
            _cached_chains = None
            _cached_bid_ask = None
            _cached_back_chains = None
            _cached_back_chain = None
            _cached_back_iv = 0.0
            for sb_idx, sb_spot in enumerate(sub_spots):
                set_virtual_time(ts + td(seconds=sb_idx * 15))
                is_last = (sb_idx == len(sub_spots) - 1)
                spot = sb_spot
                # Per-underlying spot for this sub-bar: primary uses sub-bar spot,
                # aux indices use synchronized sub-bar spots from their own CSV OHLC (Issue 7)
                _sb_spot_by_und = dict(spot_by_underlying)
                _sb_spot_by_und[primary_underlying] = spot
                for _lbl in enabled_underlyings:
                    if _lbl == primary_underlying or _lbl not in aux_bar_by_ts:
                        continue
                    _abar = _lookup_aux_bar(_lbl, ts)
                    if _abar and len(sub_spots) == 4:
                        b_close = float(_abar.get("close", 0))
                        b_open = float(_abar.get("open", b_close))
                        b_high = float(_abar.get("high", b_close))
                        b_low = float(_abar.get("low", b_close))
                        if sub_spots[1] == low_px:
                            _aux_sub_spots = [b_open, b_low, b_high, b_close]
                        else:
                            _aux_sub_spots = [b_open, b_high, b_low, b_close]
                        _sb_spot_by_und[_lbl] = _aux_sub_spots[sb_idx]
                matching._current_sb_spots = _sb_spot_by_und

                # Update momentum and RV only once per bar (on close sub-point),
                # PER INDEX — each index's trackers see its own spot series (live parity)
                if sb_spot == close_px or is_last:
                    for _lbl in enabled_underlyings:
                        _lsp = _sb_spot_by_und.get(_lbl, spot)
                        _mt = momentum_by_und.get(_lbl)
                        if _mt is not None:
                            _mt.add_candle(_lsp)
                        _pcv = _prev_bar_close if _lbl == primary_underlying else _prev_close_by_und.get(_lbl)
                        if _pcv is not None and _pcv > 0:
                            if _lbl == primary_underlying:
                                rv_calc.add_bar(_lsp, _pcv)
                            pricing.add_bar(_lsp, _pcv, _lbl)

                # Reuse cached chains & bid_ask for sub-bar 2+ (same timestamp)
                if _cached_chains is not None and _option_loader is not None:
                    _chains = _cached_chains
                    bid_ask = {k: (dict(v) if isinstance(v, dict) else v) for k, v in _cached_bid_ask.items()}
                    bid_ask["_spot"] = spot
                    for _und in enabled_underlyings:
                        bid_ask[f"_spot_{_und}"] = _sb_spot_by_und.get(_und, spot)
                    _back_chains = _cached_back_chains
                    back_chain = _cached_back_chain
                    back_iv = _cached_back_iv
                    chain = _chains.get(primary_underlying, next(iter(_chains.values()), {}))
                    chains.clear(); chains.update(_chains)
                    expiries = chain.get("expiry_dates", [])
                else:
                    # First sub-bar: build everything fresh
                    _chains = {}
                    _t0_chain = _real_time.perf_counter()
                    for und_name in enabled_underlyings:
                        _und_spot = _sb_spot_by_und.get(und_name, spot)
                        if _option_loader:
                            c = _option_loader.get_chain(_und_spot, ts, underlying=und_name)
                        else:
                            c = pricing.generate_chain(_und_spot, ts, underlying=und_name)
                        if c is None:
                            c = {"strikes": {}, "_expiry": "", "expiry_dates": [], "_spot": _und_spot, "_timestamp": ts.isoformat(), "underlying": und_name}
                        _chains[und_name] = c
                    _timers['chain'] += _real_time.perf_counter() - _t0_chain
                    _t0_ba = _real_time.perf_counter()
                    chain = _chains.get(primary_underlying, list(_chains.values())[0] if _chains else {})
                    chains.clear(); chains.update(_chains)
                    expiries = chain.get("expiry_dates", [])

                    rv_val = pricing.realized_vol(primary_underlying)
                    base_iv = rv_val * 1.25
                    # Use chain ATM IV for iv_pct when available, fallback to RV-derived
                    _atm_iv_for_pct = base_iv * 100
                    _pc = chains.get(primary_underlying, chain)
                    if _pc and _pc.get("strikes"):
                        _sl = _sorted_strikes(_pc["strikes"])
                        if _sl:
                            _ak = _find_atm(_sl, spot)
                            _ad = _pc["strikes"].get(_ak, {})
                            _civ = _ad.get("CE", {}).get("iv", 0)
                            _piv = _ad.get("PE", {}).get("iv", 0)
                            if _civ > 0 and _piv > 0:
                                _atm_iv_for_pct = (_civ + _piv) / 2.0
                            elif _civ > 0:
                                _atm_iv_for_pct = _civ
                            elif _piv > 0:
                                _atm_iv_for_pct = _piv
                    iv_pct_val = _atm_iv_for_pct
                    # atm_iv (fraction) feeds module IV gates (e.g. M1 VIX = iv_15*100).
                    # Use the REAL chain ATM IV (_atm_iv_for_pct is in *100 units), falling
                    # back to the RV-derived proxy (base_iv*100) only when chain IV is absent.
                    atm_iv = _atm_iv_for_pct / 100.0

                    # Phase 3e: Generate back-month chains — ONLY when M3 (calendar)
                    # is enabled. Previously built every bar (~as costly as the front
                    # chain) and never used unless M3 was active. The comment said
                    # "skip if no M3" but the code didn't; now it does.
                    _t0_bc = _real_time.perf_counter()
                    _back_chains = {}
                    back_iv = atm_iv
                    back_chain = None
                    _m3_on = any(isinstance(_m, st.Module3CalendarSpreads) for _m in modules)
                    # M5 (the convexity core) trades a non-front weekly (expiries[1]) on rebalance
                    # days when the front is ~0-DTE. Without the back chain in the book, M5's far legs
                    # floor-fill at 0.05 (mispriced -> fabricated PnL). Build the back chain whenever M5
                    # is active too, not only M3. (Verified: target expiry was absent from the book.)
                    _m5_on = any(isinstance(_m, st.Module5TailHedge) for _m in modules)
                    if (_m3_on or _m5_on) and len(expiries) >= 2:
                        back_expiry = expiries[1]
                        back_dt = datetime.strptime(back_expiry, "%Y-%m-%d").replace(tzinfo=IST)
                        back_dte = max((back_dt - ts).total_seconds() / (365 * 24 * 3600), 0.01)
                        for und_name in enabled_underlyings:
                            und_chain = _chains.get(und_name, {})
                            und_expiries = und_chain.get("expiry_dates", expiries)
                            if len(und_expiries) < 2:
                                continue
                            und_back_expiry = und_expiries[1]
                            _und_spot = _sb_spot_by_und.get(und_name, spot)
                            if _option_loader:
                                bc = _option_loader.get_chain_for_expiry(_und_spot, ts, und_back_expiry, underlying=und_name)
                            else:
                                bc = pricing.generate_chain_for_expiry(_und_spot, ts, specific_expiry=und_back_expiry, underlying=und_name)
                            if bc:
                                _back_chains[und_name] = bc
                        back_chain = _back_chains.get(primary_underlying, next(iter(_back_chains.values()), None))
                        if back_chain:
                            _bsk = _sorted_strikes(back_chain.get("strikes", {}))
                            if _bsk:
                                _back_und_spot = _sb_spot_by_und.get(primary_underlying, spot)
                                batm = _find_atm(_bsk, _back_und_spot)
                                bstrike_data = back_chain["strikes"].get(batm, {})
                                for bt in ("CE", "PE"):
                                    bopt = bstrike_data.get(bt, {})
                                    bg = bopt.get("greeks", {})
                                    if bg and bg.get("iv", 0) > 0:
                                        back_iv = bg["iv"] / 100.0
                                        break
                    back_chains.clear(); back_chains.update(_back_chains)
                    _cached_back_iv = back_iv
                    _timers['backchain'] += _real_time.perf_counter() - _t0_bc

                    # Build bid_ask from all chains
                    _t0_bab = _real_time.perf_counter()
                    bid_ask = {}; builtins._bid_ask_ref = bid_ask
                    for und_name, c in _chains.items():
                        _c_exp = c.get("_expiry", "")
                        for sk, sdata in c.get("strikes", {}).items():
                            for ot in ("CE", "PE"):
                                if isinstance(sdata, dict) and ot in sdata:
                                    row = sdata[ot]
                                    sym = row.get("trading_symbol", f"{und_name}_{_c_exp}_{sk}{ot}")
                                    # Composite (sym, expiry) key -- prefer the row's own
                                    # expiry, fall back to the chain expiry.
                                    _exp = row.get("expiry", _c_exp)
                                    bid_ask[(sym, _exp)] = {
                                        "bid": float(row.get("bid", 0)),
                                        "ask": float(row.get("ask", 0)),
                                        "ltp": float(row.get("ltp", 0)),
                                        "iv": float(row.get("iv", 0)),
                                        "rv": 0.0,  # placeholder, set below
                                        "_und": und_name,
                                        "delta": _get_greek(row, "delta"),
                                        "gamma": _get_greek(row, "gamma"),
                                        "theta": _get_greek(row, "theta"),
                                        "vega": _get_greek(row, "vega"),
                                    }
                    for und_name, bc in _back_chains.items():
                        _bc_exp = bc.get("_expiry", "")
                        for sk, sdata in bc.get("strikes", {}).items():
                            for ot in ("CE", "PE"):
                                if isinstance(sdata, dict) and ot in sdata:
                                    row = sdata[ot]
                                    sym = row.get("trading_symbol", f"{und_name}_{_bc_exp}_{sk}{ot}")
                                    _exp = row.get("expiry", _bc_exp)
                                    _k = (sym, _exp)
                                    # Composite key removes the silent back-chain DROP
                                    # (the conflation trigger): a back-month leg sharing a
                                    # trading_symbol with a front-month leg now coexists.
                                    if sym and _k not in bid_ask:
                                        bid_ask[_k] = {
                                            "bid": float(row.get("bid", 0)),
                                            "ask": float(row.get("ask", 0)),
                                            "ltp": float(row.get("ltp", 0)),
                                            "iv": float(row.get("iv", 0)),
                                            "rv": 0.0,
                                            "_und": und_name,
                                            "delta": _get_greek(row, "delta"),
                                            "gamma": _get_greek(row, "gamma"),
                                            "theta": _get_greek(row, "theta"),
                                            "vega": _get_greek(row, "vega"),
                                        }
                    _timers['bidask'] += _real_time.perf_counter() - _t0_bab
                    _cached_chains = _chains
                    _cached_bid_ask = bid_ask
                    _cached_back_chains = _back_chains
                    _cached_back_chain = back_chain
                    _cached_back_iv = back_iv

                # PER-INDEX vol state (live parity: core.py keys rv/momentum/iv_pct
                # per index): each enabled underlying gets its own realized vol,
                # chain ATM IV, and IV percentile from ITS OWN chain + spot.
                _rv_by_und = {}; _atm_by_und = {}; _ivp_by_und = {}
                for _vu in enabled_underlyings:
                    _urv = pricing.realized_vol(_vu)
                    _uatm = _urv * 1.25 * 100
                    _uc = chains.get(_vu)
                    _uspot = _sb_spot_by_und.get(_vu, spot)
                    if _uc and _uc.get("strikes"):
                        _sl = _sorted_strikes(_uc["strikes"])
                        if _sl:
                            _ak = _find_atm(_sl, _uspot)
                            _ad = _uc["strikes"].get(_ak, {})
                            _civ = _ad.get("CE", {}).get("iv", 0)
                            _piv = _ad.get("PE", {}).get("iv", 0)
                            if _civ > 0 and _piv > 0:
                                _uatm = (_civ + _piv) / 2.0
                            elif _civ > 0:
                                _uatm = _civ
                            elif _piv > 0:
                                _uatm = _piv
                    _rv_by_und[_vu] = _urv
                    _atm_by_und[_vu] = _uatm / 100.0
                    _ivp_by_und[_vu] = iv_pct_by_und[_vu].compute(_uatm)
                rv_val = _rv_by_und.get(primary_underlying, 0.0)
                base_iv = rv_val * 1.25
                iv_pct_val = _ivp_by_und.get(primary_underlying, 0.0)
                # atm_iv (fraction): REAL chain ATM IV, fallback RV proxy.
                atm_iv = _atm_by_und.get(primary_underlying, base_iv)
                # Set per-index rv into bid_ask entries (rows carry their _und)
                for v in bid_ask.values():
                    if isinstance(v, dict):
                        v["rv"] = _rv_by_und.get(v.get("_und"), rv_val)
                # Phase 5c: Set bid_ask ref for mock_sleep -> matching.tick integration
                bid_ask["_spot"] = spot
                for _und in enabled_underlyings:
                    bid_ask[f"_spot_{_und}"] = _sb_spot_by_und.get(_und, spot)
                global _bid_ask_ref
                _bid_ask_ref = bid_ask

                # Bug-2 fix: model-mark OPEN positions whose strike has drifted OUT of the data's
                # chain band (no real quote this bar). Synthesizes a Black-Scholes quote (skew-
                # extrapolated from the nearest in-band IV, at the position's own dte) into bid_ask so
                # equity marking (state.py), fills + expiry settlement (matching.py) all see a faithful
                # MODEL price instead of the fabricated 0.05/intrinsic floor that produced fake P&L
                # (the -24% flat-day fabrication). Approximate-but-honest pricing for thin chains.
                _inject_oob_position_quotes(bid_ask, pt, _chains, _sb_spot_by_und, spot, ts, atm_iv, cfg)

                curr_vtime = get_virtual_time()
                if prev_vtime is not None:
                    elapsed_days = (curr_vtime - prev_vtime) / 86400.0
                    if elapsed_days > 0:
                        for pos in pt.get_positions(include_closed=False):
                            sym = pos.get("symbol", "")
                            qty = pos.get("qty", 0)
                            side = pos.get("side")
                            _exp = pos.get("expiry", "")
                            th_val = (bid_ask.get((sym, _exp)) or bid_ask.get(sym, {})).get("theta", 0.0)
                            p_decay = th_val * qty * elapsed_days
                            if str(side) in ("SELL", "SD.SELL"):
                                p_decay = -p_decay
                            total_theta_decay += p_decay
                prev_vtime = curr_vtime

                _t0_eval = _real_time.perf_counter()
                if sb_idx == 0 and "__FLATTEN__" not in _exited_strategies:
                    # EVALUATE STRATEGIES (START OF MINUTE)
                    available_cash = matching.available_cash()
                    for mod in modules:
                        if mrc.is_trading_halted():
                            break
                        mod_und = primary_underlying
                        for u_name, u_mods in modules_by_und.items():
                            if mod in u_mods:
                                mod_und = u_name
                                break
                        mod_spot = spot_by_underlying.get(mod_und, spot)
                        mod_chain = chains.get(mod_und, chain)
                        # Per-index vol state (live parity)
                        mod_rv = _rv_by_und.get(mod_und, rv_val)
                        mod_atm_iv = _atm_by_und.get(mod_und, atm_iv)
                        mod_ivp = _ivp_by_und.get(mod_und, iv_pct_val)
                        sig = None
                        
                        _pref = {st.Module1IronCondor:"IC", st.Module2CreditSpreads:"CS", st.Module3CalendarSpreads:"CL", st.Module4BullPutSpread:"C4", st.Module5TailHedge:"TH", st.Module6ZeroDTE:"ZD"}.get(type(mod))
                        # removed debug print
                        if _pref in fast_mode_cooldowns:
                            continue
                            
                        if isinstance(mod, st.Module1IronCondor):
                            sig = mod.evaluate(mod_und, mod_spot, mod_chain, mod_ivp, mod_rv, mod_atm_iv, available_cash=available_cash)
                        elif isinstance(mod, st.Module2CreditSpreads):
                            mom_dir = momentum_by_und.get(mod_und, momentum).direction()
                            if mom_dir is not None:
                                sig = mod.evaluate(mod_und, mod_spot, mod_chain, mod_ivp, mod_rv,
                                                   mod_atm_iv, {"close": mod_spot, "direction": mom_dir},
                                                   available_cash=available_cash)
                        elif isinstance(mod, st.Module3CalendarSpreads):
                            if len(expiries) >= 2:
                                _m3_near_min = st.CFG.get("MODULE_3", {}).get("near_dte_min", 5)
                                _m3_front_exp = expiries[0] if expiries else ""
                                if _m3_front_exp:
                                    try:
                                        _m3_dte = max((datetime.strptime(_m3_front_exp, "%Y-%m-%d").date() - ts.date()).days, 0)
                                    except Exception:
                                        _m3_dte = 999
                                    if _m3_dte < _m3_near_min and len(expiries) >= 3:
                                        if _option_loader:
                                            _m3_alt_chain = _option_loader.get_chain_for_expiry(mod_spot, ts, expiries[1], underlying=mod_und)
                                        else:
                                            _m3_alt_chain = pricing.generate_chain_for_expiry(mod_spot, ts, specific_expiry=expiries[1], underlying=mod_und)
                                        if _m3_alt_chain:
                                            mod_chain = _m3_alt_chain
                                            mod_chain["_expiry"] = expiries[1]
                                            mod_chain["expiry_dates"] = [expiries[1]] + [e for e in expiries if e != expiries[1]]
                                        else:
                                            continue
                            mod_back_chain = back_chains.get(mod_und, back_chain)
                            mod_back_iv = back_iv
                            if mod_back_chain:
                                _bstrikes = _sorted_strikes(mod_back_chain.get("strikes", {}))
                                if _bstrikes:
                                    _batm = _find_atm(_bstrikes, mod_spot)
                                    _bsd = mod_back_chain["strikes"].get(_batm, {})
                                    for _bt in ("CE", "PE"):
                                        _bopt = _bsd.get(_bt, {})
                                        _bg = _bopt.get("greeks", {})
                                        if _bg and _bg.get("iv", 0) > 0:
                                            mod_back_iv = _bg["iv"] / 100.0
                                            break
                            mod_front_iv = atm_iv
                            _fstrikes = _sorted_strikes(mod_chain.get("strikes", {}))
                            if _fstrikes:
                                _fatm = _find_atm(_fstrikes, mod_spot)
                                _fsd = mod_chain["strikes"].get(_fatm, {})
                                for _ft in ("CE", "PE"):
                                    _fopt = _fsd.get(_ft, {})
                                    _fg = _fopt.get("greeks", {})
                                    if _fg and _fg.get("iv", 0) > 0:
                                        mod_front_iv = _fg["iv"] / 100.0
                                        break
                            mod_expiries = mod_chain.get("expiry_dates", expiries)
                            sig = mod.evaluate(mod_und, mod_spot, mod_chain, mod_ivp,
                                               mod_front_iv, mod_back_iv,
                                               mod_expiries, bc=mod_back_chain,
                                               available_cash=available_cash)
                        elif isinstance(mod, st.Module4BullPutSpread):
                            sig = mod.evaluate(mod_und, mod_spot, mod_chain, mod_ivp, available_cash=available_cash)
                        elif isinstance(mod, st.Module6ZeroDTE):
                            sig = mod.evaluate(mod_und, mod_spot, mod_chain, mod_ivp, available_cash=available_cash)
                        elif isinstance(mod, st.Module5TailHedge):
                            # Mirror LIVE portfolio-vega (core.py:1028-1055): sum each open option
                            # position's REAL vega from the chain for ITS OWN expiry, summed with the
                            # position side. The old loop gated on the FRONT bid_ask (skipping any
                            # position not in the current front chain) and used a BS proxy -> it
                            # yielded net_vega=0.0 every bar, so M5 saw vega_not_short forever while
                            # live had the true (short) vega. Fidelity gap -> fixed. Only computed on
                            # the rebalance weekday (M5 rejects wrong_day otherwise) to bound cost.
                            net_vega = 0.0
                            _m5_rbday = st.CFG.get("MODULE_5", {}).get("rebalance_weekday", 3)
                            if ts.weekday() == _m5_rbday:
                                _vcache = {}
                                for pos in pt.get_positions():
                                    sym = pos.get("symbol", "")
                                    m = re.search(r"(\d+)(CE|PE)$", sym)
                                    if not m:
                                        continue
                                    pix = st.underlying_of(sym, cfg, default="")
                                    if not pix:
                                        continue
                                    pexp = pos.get("expiry", "")
                                    _ck = (pix, pexp)
                                    if _ck not in _vcache:
                                        _pspot = spot_by_underlying.get(pix, spot)
                                        if _option_loader and pexp:
                                            _vcache[_ck] = _option_loader.get_chain_for_expiry(_pspot, ts, pexp, underlying=pix) or {"strikes": {}}
                                        elif pexp:
                                            _vcache[_ck] = pricing.generate_chain_for_expiry(_pspot, ts, specific_expiry=pexp, underlying=pix) or {"strikes": {}}
                                        else:
                                            _vcache[_ck] = {"strikes": {}}
                                    _ps = _vcache[_ck].get("strikes", {})
                                    _kf = float(m.group(1))
                                    _kstr = str(int(_kf)) if _kf == int(_kf) else str(_kf)
                                    _sd = _ps.get(_kstr, {})
                                    if not _sd and _kf == int(_kf):
                                        _sd = _ps.get(int(_kf), {})
                                    if not _sd:
                                        _sd = _ps.get(_kf, {})
                                    _g = _sd.get(m.group(2), {}).get("greeks", {}) if isinstance(_sd, dict) else {}
                                    if _g:
                                        _mul = 1 if str(pos.get("side")) in ("BUY", "SD.BUY") else -1
                                        net_vega += _g.get("vega", 0) * pos.get("qty", 0) * _mul
                            # Mirror LIVE (core.py:1096-1098): M5 hedges with FAR-dated options
                            # (dte_min..dte_max, default 20-60), so it must receive a far/monthly
                            # chain, not the front weekly (dte<=7). Passing mod_chain made every leg
                            # fail M5's dte filter -> no_suitable_legs forever in backtest while live
                            # used the monthly chain. Fidelity gap -> fixed. (Data carries only ~4
                            # near weeklies, so a suitable expiry may not exist on every rebalance day.)
                            m5_chain = mod_chain
                            _m5cfg = st.CFG.get("MODULE_5", {})
                            _m5_dmin, _m5_dmax = _m5cfg.get("dte_min", 20), _m5cfg.get("dte_max", 60)
                            _m5_pick = None
                            for _e in expiries:
                                try:
                                    _edte = (datetime.strptime(_e, "%Y-%m-%d").date() - ts.date()).days
                                except Exception:
                                    continue
                                if _m5_dmin <= _edte <= _m5_dmax:
                                    _m5_pick = _e
                                    break
                            if _m5_pick is None and expiries:
                                _m5_pick = expiries[-1]  # farthest available (best effort)
                            if _m5_pick and _m5_pick != (expiries[0] if expiries else None):
                                if _option_loader:
                                    _m5c = _option_loader.get_chain_for_expiry(mod_spot, ts, _m5_pick, underlying=mod_und)
                                else:
                                    _m5c = pricing.generate_chain_for_expiry(mod_spot, ts, specific_expiry=_m5_pick, underlying=mod_und)
                                if _m5c and _m5c.get("strikes"):
                                    m5_chain = _m5c
                            # CONVEXITY ARMING GATE (regime): arm the long strangle only when vol is
                            # underpriced vs realized (rv/iv >= arm_rv_iv_min) -- the complement of the
                            # sellers' rich-VRP regime. Stands down in calm (rv/iv low) to avoid the theta
                            # bleed that made always-on convexity lose ~-14% over a mixed regime. Default
                            # 0.0 => always armed (back-compat; golden + live unchanged unless configured).
                            _arm = cfg.get("MODULE_5", {}).get("arm_rv_iv_min", 0.0)
                            if _arm > 0 and not (mod_rv and mod_atm_iv and (mod_rv / mod_atm_iv) >= _arm):
                                sig = None
                            else:
                                sig = mod.evaluate(mod_und, mod_spot, m5_chain, net_vega, mod_atm_iv, available_cash=available_cash)

                        if sig:
                            # DEFENSIVE stress overlay (Phase A): halt NEW short-vol entries (IC/CS/C4)
                            # when the variance premium has inverted (realized >= implied*factor) or the
                            # book is in a drawdown — exactly the regime short-vol bleeds. M5 (hedge) and
                            # M3 are NOT gated. Config-gated (CFG['STRESS'], default off). Mirrors the
                            # live gate in strategy/core.py so backtest==live.
                            _sc = cfg.get("STRESS", {})
                            if _sc.get("enabled", False) and sig.strategy_id in ("IC", "CS", "C4"):
                                _dd = (peak_equity - mrc.current_equity) / peak_equity if peak_equity else 0.0
                                if (mod_rv and mod_atm_iv and mod_rv >= mod_atm_iv * _sc.get("rv_iv_factor", 1.05)) or _dd >= _sc.get("dd_trigger", 0.10):
                                    print(f"  STRESS_HALT {sig.strategy_id} rv={mod_rv:.3f} iv={mod_atm_iv:.3f} dd={_dd:.3f}")
                                    continue
                            if sig.strategy_id in _exited_strategies:
                                continue
                            print(f"  SIG {sig.strategy_id} IV={mod_ivp:.0f} score={sig.opportunity_score} capital={sig.capital_required:.0f} legs={len(sig.legs)}")
                            if not sig.expiry:
                                sig.expiry = mod_chain.get("_expiry", "")
                            ca.set_vol_throttle(rv_val, atm_iv)  # vol size throttle (config-gated; inert unless SIZE_THROTTLE.enabled)
                            approved = ca.request(sig.strategy_id,
                                                  sig.capital_required or 10000,
                                                  sig.opportunity_score)
                            if approved <= 0:
                                print(f"  SIG_DROP {sig.strategy_id} capital={sig.capital_required:.0f} reason=capital_alloc" if approved == 0 else f"  SIG_BATCH {sig.strategy_id} capital={sig.capital_required:.0f} reason=batching")
                                continue
                            if approved > 0:
                                if sig.strategy_id == "TH":
                                    mod._lr = ts
                                    mod._rt = ts.strftime("%Y-%m-%d")
                                valid_legs = True
                                for leg in sig.legs:
                                    ok, reason = ptv.validate(leg.get("symbol", ""), qty=leg.get("qty", 0), is_emergency=False)
                                    if not ok:
                                        print(f"  SIG_REJ {sig.strategy_id} leg={leg.get('symbol','')} reason={reason}")
                                        valid_legs = False
                                        break
                                if not valid_legs:
                                    ca.release(sig.strategy_id, approved)
                                    continue
                                inst = osm.next_instance(sig.strategy_id)
                                base_id = sig.strategy_id
                                try:
                                    _deploying = True
                                    ref_ids = await ex.execute_signal(sig, inst)
                                    _deploying = False
                                except Exception as e:
                                    print(f"  EXEC error for {base_id}: {e}")
                                    ca.release(base_id, approved)
                                    continue

                                aborted = not any((e := osm.get(rid)) and e.state == st.OS.FILLED and e.filled_qty > 0 for rid in ref_ids)
                                print(f"[DEBUG EXEC] {sig.strategy_id} base_id={base_id} ref_ids={ref_ids} aborted={aborted}")
                                if aborted:
                                    ca.release(base_id, approved)

                                for rid in ref_ids:
                                    entry = osm.get(rid)
                                    if entry and entry.broker_id:
                                        matching._oid_to_sid[entry.broker_id] = sig.strategy_id
                                if not aborted:
                                    credit = sum(l["price"] * l["qty"] for l in sig.legs if str(l["side"]) in ("SELL", "SD.SELL")) - sum(l["price"] * l["qty"] for l in sig.legs if str(l["side"]) in ("BUY", "SD.BUY"))
                                    eq = mrc.current_equity
                                    print(f"  TRADE_OPEN  {sig.strategy_id} exp={sig.expiry or chain.get('_expiry','?')} credit={credit:,.0f} capital={sig.capital_required:,.0f} equity={eq:,.0f}")

                # eval bucket = strategy evaluate() + signal routing (the part that
                # would need a per-tick Python callback in a Rust runner).
                _timers['eval'] += _real_time.perf_counter() - _t0_eval

                # OTR chase: nudge unfilled limit orders toward market BEFORE tick
                # so modified prices are what the matching engine sees this sub-point
                _t0_otr = _real_time.perf_counter()
                await _backtest_otr_chase(osm, matching, bid_ask, mrc, _now_sec)
                _timers['otr'] += _real_time.perf_counter() - _t0_otr

                _t0_tick = _real_time.perf_counter()
                # Tick matching engine at every sub-point
                matching.tick(bid_ask)
                _timers['tick'] += _real_time.perf_counter() - _t0_tick
                _t0_sync = _real_time.perf_counter()
                await _sync_fills(osm, pt, matching)
                _sync_osm_cancels(osm, matching)
                _timers['sync'] += _real_time.perf_counter() - _t0_sync
                # Update risk controller with MTM equity.
                # Pass PURE CASH (get_cash), not get_equity: compute_current_equity()
                # adds open-position MTM itself. get_equity() already includes MTM, so
                # passing it double-counted MTM -> inflated intraday equity/drawdown and
                # spuriously tripped the kill-switch/EMERGENCY. Live passes pure cash
                # (get_effective_cash -> clear_cash); this makes backtest consistent.
                mrc.update_equity(bid_ask, float(matching.get_cash()))

                _t0_exit = _real_time.perf_counter()
                # Check IC take-profit / stop-loss (skip when no IC positions)
                if not mrc.is_trading_halted() and pt.has_positions("IC"):
                    exited = await _check_ic_exits(pt, osm, matching, ex, matching._last_bid_ask, cfg, current_date, underlying, twap, fast_mode_cooldowns)
                    if exited:
                        for _sid in exited:
                            ca.release(_sid.split("_")[0])
                            _exited_strategies.add(_sid)
                        mrc.update_equity(matching._last_bid_ask, float(matching.get_cash()))
                # Check CS (M2) take-profit / stop-loss / momentum-reversal (skip when no CS positions)
                if not mrc.is_trading_halted() and pt.has_positions("CS"):
                    exited_cs = await _check_cs_exits(pt, osm, matching, ex, matching._last_bid_ask, cfg, current_date, underlying, twap, momentum, fast_mode_cooldowns, momentum_by_und=momentum_by_und)
                    if exited_cs:
                        for _sid in exited_cs:
                            ca.release(_sid.split("_")[0])
                            _exited_strategies.add(_sid)
                        mrc.update_equity(matching._last_bid_ask, float(matching.get_cash()))
                # Check C4 (CSP) take-profit / stop-loss (skip when no C4 positions)
                if not mrc.is_trading_halted() and pt.has_positions("C4"):
                    exited_c4 = await _check_c4_exits(pt, osm, matching, ex, matching._last_bid_ask, cfg, current_date, underlying, twap, fast_mode_cooldowns)
                    if exited_c4:
                        for _sid in exited_c4:
                            ca.release(_sid.split("_")[0])
                            _exited_strategies.add(_sid)
                        mrc.update_equity(matching._last_bid_ask, float(matching.get_cash()))
                # Check TH (Tail Hedge) take-profit (skip when no TH positions)
                if not mrc.is_trading_halted() and pt.has_positions("TH"):
                    exited_th = await _check_th_exits(pt, osm, matching, ex, matching._last_bid_ask, cfg, current_date, underlying, twap, fast_mode_cooldowns)
                    if exited_th:
                        for _sid in exited_th:
                            ca.release(_sid.split("_")[0])
                            _exited_strategies.add(_sid)
                        mrc.update_equity(bid_ask, float(matching.get_cash()))
                # Check ZD (0-DTE iron fly) -- TIME-based exit; engine gates the time via _now_sec
                if not mrc.is_trading_halted() and pt.has_positions("ZD"):
                    _zh, _zm = map(int, cfg.get("MODULE_6", {}).get("exit_time", "15:10").split(":"))
                    if _now_sec >= _zh * 3600 + _zm * 60:
                        exited_zd = await _check_zerodte_exits(pt, osm, matching, ex, matching._last_bid_ask, cfg, current_date, underlying, twap, fast_mode_cooldowns)
                        if exited_zd:
                            for _sid in exited_zd:
                                ca.release(_sid.split("_")[0])
                                _exited_strategies.add(_sid)
                            mrc.update_equity(matching._last_bid_ask, float(matching.get_cash()))
                _timers['exitcheck'] += _real_time.perf_counter() - _t0_exit

                # Check kill switch at every sub-point
                if not mrc.halt and not _deploying and mrc.check_kill_switch():
                    if not fast_mode:
                        print(f"KILL SWITCH at {ts} sb={sb_idx} px={spot:.0f} eq={mrc.current_equity:.0f} pk={mrc.peak_equity:.0f}")
                # Check circuit breaker at every sub-point (per-underlying with correct spot)
                _cb_triggered = False
                for _cb_und in enabled_underlyings:
                    _cb_spot = spot_by_underlying.get(_cb_und, spot)
                    if _cb_spot > 0 and mrc.check_circuit_breaker(_cb_spot, _cb_und):
                        if not fast_mode:
                            print(f"CIRCUIT BREAKER at {ts} sb={sb_idx} und={_cb_und} px={_cb_spot:.0f}")
                        _cb_triggered = True
                        break
                if _cb_triggered:
                    mrc.halt = True
                    _exited_strategies.add("__HALT__")
                    await _eod_flatten(pt, osm, matching, adapter, ca, ex, bid_ask,
                                       underlying, twap, cfg,
                                       current_date=current_date, force_all=True)
                    break

                # Margin update
                margin_raw = matching.get_margin()
                mc.update(margin_raw)
                if mc.check_thresholds() in ("halt", "flatten"):
                    cc = mc.get_cash_coverage()
                    print(f"MARGIN HALT at {ts} sb={sb_idx} px={spot:.0f} cc={cc} cash={mc._mg.clear_cash} used={mc._mg.net_margin_used}")
                    if "__HALT__" not in _exited_strategies:
                        _exited_strategies.add("__HALT__")
                        mrc.halt = True
                        await _eod_flatten(pt, osm, matching, adapter, ca, ex, bid_ask,
                                           underlying, twap, cfg,
                                           current_date=current_date, force_all=True)
                    break

                # Assert runtime invariants
                _assert_runtime_invariants(pt, osm, matching, mc, ts,
                                           assert_checks=(not fast_mode or sb_idx == len(sub_spots) - 1))

            _bar_elapsed = _real_time.perf_counter() - _bar_t0
            _bar_times.append(_bar_elapsed)
            # Physical settlement check: exit ITM short options expiring today
            if _now_sec >= PSX_CHECK_SEC and not mrc.is_trading_halted() and "__FLATTEN__" not in _exited_strategies:
                await _backtest_psx(pt, osm, matching, ex, bid_ask, chain,
                                        current_date, underlying, cfg)

            # If circuit breaker or margin halt fired mid-bar, skip to next bar
            if mrc.halt:
                # Immediately flatten all positions on kill switch — don't wait for EOD
                _exited_strategies.add("__FLATTEN__")
                await _eod_flatten(pt, osm, matching, adapter, ca, ex, bid_ask,
                                   underlying, twap, cfg,
                                   current_date=current_date, force_all=True)
                # DO NOT break here, let the day finish its simulated ticks so MTM drawdowns are recorded

            # After sub-bar loop completes: update final state (per index)
            _prev_bar_close = close_px
            _prev_close_by_und[primary_underlying] = close_px
            for _lbl in enabled_underlyings:
                if _lbl == primary_underlying or _lbl not in aux_bar_by_ts:
                    continue
                _abar = _lookup_aux_bar(_lbl, ts)
                if _abar:
                    _prev_close_by_und[_lbl] = float(_abar.get("close", 0))
            # Use chain ATM IV for history
            _hist_atm_iv = base_iv * 100
            _hpc = chains.get(primary_underlying, chain)
            if _hpc and _hpc.get("strikes"):
                _hsl = _sorted_strikes(_hpc["strikes"])
                if _hsl:
                    _hak = _find_atm(_hsl, spot)
                    _had = _hpc["strikes"].get(_hak, {})
                    _hciv = _had.get("CE", {}).get("iv", 0)
                    _hpiv = _had.get("PE", {}).get("iv", 0)
                    if _hciv > 0 and _hpiv > 0:
                        _hist_atm_iv = (_hciv + _hpiv) / 2.0
                    elif _hciv > 0:
                        _hist_atm_iv = _hciv
                    elif _hpiv > 0:
                        _hist_atm_iv = _hpiv
            iv_history.append(_hist_atm_iv)

            # Phase 4c step 3: EOD flatten at 15:25 (MUST come before strategy eval)
            # Calendar roll check: before EOD flatten, roll M3 near-leg if expiring
            if _now_sec >= CAL_ROLL_SEC and not mrc.is_trading_halted():

                await _backtest_cal_roll(pt, osm, matching, ex, bid_ask, chain,
                                          expiries, pricing, current_date, ts,
                                          underlying, modules, cfg)

            if _now_sec >= EOD_FLATTEN_SEC:
                _exited_strategies.add("__FLATTEN__")
                import strategy as st
                # Only retry if there are positions that need flattening (MIS or expiring today)
                _has_to_flatten = False
                _today_str = current_date.strftime("%Y-%m-%d") if current_date else ""
                for _pos in pt.get_positions():
                    _pqty = _pos.get("qty", 0)
                    if _pqty <= 0:
                        continue
                    _prod = _pos.get("product", st.PR.NRML)
                    _exp = _pos.get("expiry", "")
                    if _prod == st.PR.MIS or (_exp and _exp == _today_str):
                        _has_to_flatten = True
                        break
                if _has_to_flatten:
                    await _eod_flatten(pt, osm, matching, adapter, ca, ex, bid_ask,
                                       underlying, twap, cfg,
                                       current_date=current_date)

            # Equity tracking: record per-bar for intraday MDD
            equity = mrc.current_equity
            if equity > peak_equity:
                peak_equity = equity
            if equity < min_equity_intraday:
                min_equity_intraday = equity
            if peak_equity > 0:
                dd = (peak_equity - equity) / peak_equity
                if dd > max_dd_intraday:
                    max_dd_intraday = dd
                    if os.environ.get("BACKTEST_DD_TRACE"):
                        print(f"  [DD-TRACE] new intraday maxDD {dd*100:.1f}% at {ts} "
                              f"(equity {equity:,.0f} vs peak {peak_equity:,.0f})")

        # End of day: Phase 4c step 4 — post-market shutdown
        # Purge any unfilled DAY orders
        matching.purge_day_orders()
        # Post-market expiry CASH-SETTLEMENT: settle index options that reached expiry today (the
        # broker does this overnight in live + sync_with_broker reconciles; the backtest engine has
        # no settlement, so an expired leg the EOD-flatten couldn't close would linger as a phantom
        # deep-ITM position whose intrinsic swings with spot -> fabricated drawdown). Equity-neutral
        # at settlement; kills the cross-month stuck-leg fabrication (the -24% flat-day loss).
        _n_settled = _settle_expired_positions(pt, matching, spot_by_underlying, spot, current_date, cfg)
        if _n_settled:
            mrc.update_equity(bid_ask, float(matching.get_cash()))  # refresh equity post-settlement
        # Record end-of-day equity
        equity_curve.append((current_date, mrc.current_equity))
        
        if fast_mode:
            _peak_eq = max(e for _, e in equity_curve)
            _global_dd = (_peak_eq - mrc.current_equity) / _peak_eq if _peak_eq > 0 else 0
            if _global_dd > cfg.get("RISK_LIMITS", {}).get("kill_switch_pct", 0.35):
                # Kill-switch tripped. Stop simulating (speed) but PAD the equity curve
                # flat to the full window so metrics annualize over real calendar time,
                # not the truncated stub. (Bug C: a -14% loss over 17 sim-days otherwise
                # mis-annualizes to CAGR -0.89 and corrupts the tuning Calmar objective;
                # it also made trade-count non-monotonic in capital.) Semantics: a 15%
                # blow-up means you'd stop trading for the period -> flat tail.
                halted_early = True
                _flat_eq = mrc.current_equity
                for _rest in day_groups[day_idx + 1:]:
                    try:
                        _rdate = _rest[0]["_ts"].date()
                    except Exception:
                        _rdate = current_date
                    equity_curve.append((_rdate, _flat_eq))
                break  # Abort early to massively speed up Optuna trials
                
        # Push EOD IV for next day
        if iv_history:
            last_iv = iv_history[-1]
            eod_ivs.append(last_iv)  # Already in percent from iv_history
            iv_pct.seed(last_iv)
        iv_history = []

        # Update prev_day_close for next day (Phase 3c)
        if current_date in prev_close_map:
            prev_day_close = prev_close_map[current_date]

        if day_idx % 10 == 0:
            eq = mrc.current_equity
            print(f"  Day {day_idx+1}/{len(day_groups)} ({current_date}): spot={spot:.0f}, equity={eq:,.0f}")
            
        if early_stop_triggered:
            break

    # Final EOD push
    if iv_history:
        last_iv = iv_history[-1]
        iv_pct.seed(last_iv)  # Already in percent from iv_history

    # Universal truncation guard (Bug C): if the day loop broke early via ANY path
    # (fast_mode EOD kill-switch, intraday early-stop killswitch, circuit breaker, ...),
    # pad the equity curve flat to the full requested window so metrics annualize over real
    # calendar time. Otherwise a small gain over a few simulated days mis-annualizes CAGR to
    # astronomical values (e.g. 5000%+) and corrupts the tuning objective. Idempotent — a
    # no-op when the loop completed or the fast_mode block already padded.
    if len(equity_curve) < len(day_groups):
        halted_early = True
        _flat_eq = mrc.current_equity
        for _j in range(len(equity_curve), len(day_groups)):
            try:
                _rdate = day_groups[_j][0]["_ts"].date()
            except Exception:
                _rdate = current_date
            equity_curve.append((_rdate, _flat_eq))

    # Metrics
    final_equity = mrc.current_equity
    total_pnl = final_equity - start_equity
    eq_vals = [e for _, e in equity_curve]
    max_dd = max_dd_intraday  # tracks sub-bar dips EOD-only would miss
    # EOD sweep with a RUNNING peak (catches post-loop settlement appends the
    # intraday tracker missed). The old global-peak-vs-global-min version was NOT
    # time-ordered: an early trough compared against a LATER peak fabricated
    # drawdowns that never happened (c2 2025-02..05: reported 19.9% vs true 5.5%),
    # and the tuner's hard maxDD ceiling then rejects honest dip-then-recover runs.
    _run_peak = 0.0
    for _e in eq_vals:
        if _e > _run_peak:
            _run_peak = _e
        elif _run_peak > 0:
            _eod_dd = (_run_peak - _e) / _run_peak
            if _eod_dd > max_dd:
                max_dd = _eod_dd

    metrics = {
        "total_pnl": total_pnl,
        "halted_early": halted_early,
        "total_cost": sum(t.get("total_cost", 0) for t in matching.trade_log if t.get("type") == "FILL"),
        "max_drawdown": max_dd,
        "trade_count": len([t for t in matching.trade_log if t.get("type") == "FILL"]),
        "start_equity": start_equity,
        "final_equity": final_equity,
        "peak_equity": peak_equity,
        "equity_curve": equity_curve,
        "trade_log": matching.trade_log,
        "theta_decay": total_theta_decay,
    }

    # Print summary
    print(f"\n{'='*60}")
    print(f"Backtest Complete")
    print(f"  Bars processed: {len(bars)}")
    print(f"  Trading days:   {len(day_groups)}")
    print(f"  Trades executed: {len([t for t in matching.trade_log if t.get('type') == 'FILL'])}")
    print(f"  Start equity:    Rs.{start_equity:,.0f}")
    print(f"  Final equity:    Rs.{final_equity:,.0f}")
    total_cost = sum(t.get("total_cost", 0) for t in matching.trade_log if t.get("type") == "FILL")
    print(f"  P&L:             Rs.{total_pnl:,.0f}")
    print(f"  Taxes & Fees:    Rs.{total_cost:,.0f}")
    print(f"  Net P&L:         Rs.{(total_pnl - total_cost):,.0f}")
    print(f"  Max drawdown:    {max_dd:.2%}")
    print(f"  Theta decay:     Rs.{total_theta_decay:,.0f}")
    print(f"{'='*60}")

    if matching.trade_log:
        # Backfill strategy IDs: early fills may have empty sid before
        # _oid_to_sid was populated; use the sid from later fills of same symbol
        sym_sid = {}
        for t in matching.trade_log:
            sid = t.get("strategy_id", "")
            sym = t.get("symbol", "")
            if sid and sym:
                sym_sid[sym] = sid
        for t in matching.trade_log:
            if not t.get("strategy_id") and t.get("symbol") in sym_sid:
                t["strategy_id"] = sym_sid[t["symbol"]]

        print()
        print(f"Trade Detail ({len(matching.trade_log)} fills):")
        print(f"{'Timestamp':<22} {'Symbol':<18} {'S':<4} {'Qty':>6} {'Price':>10} {'Strategy':>8}")
        print("-" * 80)
        for t in matching.trade_log:
            ts = t.get("timestamp", "")[:19]
            sym = t.get("symbol", "")[:17]
            side = t.get("side", "BUY")[:1]
            qty = t.get("qty", 0)
            price = t.get("price", 0)
            sid = t.get("strategy_id", "")[:8]
            print(f"{ts:<22} {sym:<18} {side:<4} {qty:>6} {price:>10.2f} {sid:>8}")

    if matching.trade_log:
        # Compute per-symbol P&L from matched buy/sell pairs
        symbol_trades = defaultdict(list)
        for t in matching.trade_log:
            sym = t.get("symbol", "")
            side = t.get("side", "BUY")
            qty = t.get("qty", 0)
            price = t.get("price", 0)
            sid = t.get("strategy_id", "")
            total_cost = t.get("total_cost", 0.0)
            if qty > 0 and price > 0:
                symbol_trades[sym].append((t.get("timestamp", "")[:19], side, qty, price, sid, total_cost))

        # Compute realized P&L: match buys to sells FIFO-style
        all_legs = []  # (symbol, strategy, entry_date, exit_date, pnl)
        for sym, trades in symbol_trades.items():
            # Maintain queues of unmatched fills: each element is [timestamp, qty, price, sid, cost_per_unit]
            buy_queue = []
            sell_queue = []

            for ts, side, qty, price, sid, total_cost in trades:
                cost_per_unit = total_cost / max(qty, 1)
                rem_qty = qty
                if side == "BUY":
                    # Match against outstanding sells (which represent short entry)
                    while rem_qty > 0 and sell_queue:
                        sell_item = sell_queue[0]
                        sell_ts, sell_q, sell_p, sell_sid, sell_cpu = sell_item
                        match_qty = min(rem_qty, sell_q)
                        
                        # Realized P&L for a short trade: entry was sell_p, exit is price (buy), less transaction costs for both entry and exit
                        pnl = (sell_p - price) * match_qty - (sell_cpu + cost_per_unit) * match_qty
                        
                        entry_dt = sell_ts[:10]
                        exit_dt = ts[:10]
                        all_legs.append((sym, sell_sid or sid, entry_dt, exit_dt, pnl))
                        
                        rem_qty -= match_qty
                        sell_item[1] -= match_qty
                        if sell_item[1] <= 0:
                            sell_queue.pop(0)
                    if rem_qty > 0:
                        buy_queue.append([ts, rem_qty, price, sid, cost_per_unit])
                else:  # side == "SELL"
                    # Match against outstanding buys (which represent long entry)
                    while rem_qty > 0 and buy_queue:
                        buy_item = buy_queue[0]
                        buy_ts, buy_q, buy_p, buy_sid, buy_cpu = buy_item
                        match_qty = min(rem_qty, buy_q)
                        
                        # Realized P&L for a long trade: entry was buy_p, exit is price (sell), less transaction costs for both entry and exit
                        pnl = (price - buy_p) * match_qty - (buy_cpu + cost_per_unit) * match_qty
                        
                        entry_dt = buy_ts[:10]
                        exit_dt = ts[:10]
                        all_legs.append((sym, buy_sid or sid, entry_dt, exit_dt, pnl))
                        
                        rem_qty -= match_qty
                        buy_item[1] -= match_qty
                        if buy_item[1] <= 0:
                            buy_queue.pop(0)
                    if rem_qty > 0:
                        sell_queue.append([ts, rem_qty, price, sid, cost_per_unit])

        winners = [l for l in all_legs if l[4] > 0]
        losers = [l for l in all_legs if l[4] < 0]

        print()
        print("Trade Analytics (realized P&L, FIFO-matched):")
        print(f"  Total legs:          {len(all_legs)}")
        print(f"  Winning legs:        {len(winners)}")
        print(f"  Losing legs:         {len(losers)}")
        if all_legs:
            print(f"  Leg win rate:        {len(winners)/len(all_legs):.1%}")
        if winners:
            print(f"  Avg win/leg:         Rs.{sum(l[4] for l in winners)/len(winners):,.0f}")
        if losers:
            print(f"  Avg loss/leg:        Rs.{sum(l[4] for l in losers)/len(losers):,.0f}")
        if winners and losers:
            total_win = sum(l[4] for l in winners)
            total_loss = abs(sum(l[4] for l in losers))
            if total_loss > 0:
                print(f"  Profit factor:       {total_win/total_loss:.2f}")
        if all_legs and len(all_legs) > 1:
            pnls = [l[4] for l in all_legs]
            mean_pnl = sum(pnls) / len(pnls)
            std_pnl = math.sqrt(sum((p - mean_pnl)**2 for p in pnls) / (len(pnls) - 1))
            if std_pnl > 0:
                print(f"  Sharpe-like (leg):   {mean_pnl/std_pnl:.2f}")

        # Daily P&L by exit date
        date_pnls = defaultdict(float)
        for _, sid, entry_dt, exit_dt, pnl in all_legs:
            date_pnls[exit_dt] += pnl
        daily_pnls = sorted(date_pnls.items())
        daily_winners = sum(1 for _, p in daily_pnls if p > 0)
        print(f"  Trading days (exits):{len(daily_pnls)}")
        if daily_pnls:
            print(f"  Winning days:        {daily_winners} ({daily_winners/len(daily_pnls):.0%})")
            day_pnls = [p for _, p in daily_pnls]
            print(f"  Best day:            Rs.{max(day_pnls):,.0f}")
            print(f"  Worst day:           Rs.{min(day_pnls):,.0f}")
            print(f"  Avg day P&L:         Rs.{sum(day_pnls)/len(day_pnls):,.0f}")

        # Per-strategy breakdown
        strategy_pnls = defaultdict(float)
        strategy_counts = defaultdict(int)
        for _, sid, _, _, pnl in all_legs:
            base_sid = sid.split("_")[0] if "_" in sid else sid
            strategy_pnls[base_sid] += pnl
            strategy_counts[base_sid] += 1
        print()
        print("Strategy P&L Breakdown:")
        print(f"  {'Strategy':<12} {'Legs':>6} {'P&L':>12} {'Avg/Leg':>10}")
        print(f"  {'-'*12} {'-'*6} {'-'*12} {'-'*10}")
        for sid in sorted(strategy_pnls.keys()):
            n = strategy_counts[sid]
            total = strategy_pnls[sid]
            print(f"  {sid:<12} {n:>6} {total:>12,.0f} {total/n:>10,.0f}")

    # Print detailed timing profile
    # _bar_times and _timers already cached above
    if _bar_times or _timers:
        _total = sum(_bar_times) if _bar_times else 0
        print(f"\n--- TIMING PROFILE ({len(_bar_times)} bars) ---")
        print(f"  Total bar time: {_total:.1f}s")
        if _bar_times:
            print(f"  Avg per bar:    {_total/len(_bar_times)*1000:.1f}ms")
            print(f"  Min:            {min(_bar_times)*1000:.1f}ms")
            print(f"  Max:            {max(_bar_times)*1000:.1f}ms")
            # Percentiles
            _sorted = sorted(_bar_times)
            print(f"  p50:            {_sorted[len(_sorted)//2]*1000:.1f}ms")
            print(f"  p90:            {_sorted[int(len(_sorted)*0.9)]*1000:.1f}ms")
            print(f"  p99:            {_sorted[int(len(_sorted)*0.99)]*1000:.1f}ms")
        if _timers:
            _ttotal = sum(v for k,v in _timers.items() if k != 'other')
            print(f"\n  Phase breakdown:")
            for k in ['chain','bidask','tick','sync','exitcheck','eval','sigexec','otr']:
                _tv = _timers.get(k, 0)
                _pct = (_tv / _ttotal * 100) if _ttotal > 0 else 0
                print(f"    {k:<12} {_tv:>7.1f}s ({_pct:>5.1f}%)")
    
    # Metrics JSON summary (to master.log before teardown)
    if "error" not in metrics:
        print("\n--- METRICS JSON ---")
        print(json.dumps({
            "total_pnl": metrics["total_pnl"],
            "max_drawdown": metrics["max_drawdown"],
            "trade_count": metrics["trade_count"],
            "start_equity": metrics["start_equity"],
            "final_equity": metrics["final_equity"],
            "peak_equity": metrics["peak_equity"],
        }, indent=2, default=str))

    # Restore original stdout/stderr and close log file
    sys.stdout = _orig_stdout
    sys.stderr = _orig_stderr
    if _tee is not None:
        _tee.close()
    if _tee_err is not None:
        _tee_err.close()
        print(f"Log written to {_log_path}")

    # Restore CFG overrides
    if _cfg_saved:
        for section, saved_vals in _cfg_saved.items():
            if saved_vals is None:
                if section in st.CFG:
                    del st.CFG[section]
            else:
                st.CFG[section] = saved_vals

    metrics["trades"] = matching.trade_log
    metrics["timing_profile"] = dict(_timers)
    if _rj_sink is not None:
        metrics["rejection_counts"] = {
            f"{m}:{r}": c for (m, r), c in
            sorted(_rj_sink.counts.items(), key=lambda x: -x[1])
        }
        metrics["rejection_samples"] = {
            f"{m}:{r}": _rj_sink.samples[(m, r)] for (m, r) in _rj_sink.counts
        }
    return metrics


async def run_backtest_async(data_file: str, start: str = None, end: str = None,
                              fast_mode: bool = False,
                              accurate_mode: bool = False,
                              base_vol: float = 0.18,
                              risk_free_rate: float = 0.065,
                              data_dir: str = "",
                              banknifty_data_file: str = None,
                              spot_files: dict = None,
                              cfg_overrides: dict = None) -> dict:
    reset_globals()
    _orig_stdout = sys.stdout
    _orig_stderr = sys.stderr
    _tee = None
    _tee_err = None
    _cfg_saved = {}

    import sys as _sys
    
    install_patches()
    import strategy as st
    _st_mod = _sys.modules.get("strategy")
    if _st_mod is not None and cfg_overrides:
        import copy
        for section, vals in cfg_overrides.items():
            if section in _st_mod.CFG:
                _cfg_saved[section] = copy.deepcopy(_st_mod.CFG[section])
            else:
                _cfg_saved[section] = None
            if isinstance(vals, dict) and isinstance(_st_mod.CFG.get(section), dict):
                # DEEP merge (not shallow .update): a partial nested override like
                # {"INDICES":{"NIFTY":{"modules":[...]}}} must NOT clobber sibling keys
                # (lot/expiry_rule/enabled). Shallow update replaced the whole NIFTY dict ->
                # silent IC-only. Mirror the inner-loop deep_update so both sites agree.
                def _deep_merge(d, u):
                    for _k, _v in u.items():
                        if isinstance(_v, dict) and isinstance(d.get(_k), dict):
                            _deep_merge(d[_k], _v)
                        else:
                            d[_k] = _v
                _deep_merge(_st_mod.CFG[section], vals)
            else:
                _st_mod.CFG[section] = vals

    try:
        res = await _run_backtest_async_inner(
            data_file=data_file, start=start, end=end,
            fast_mode=fast_mode, accurate_mode=accurate_mode,
            base_vol=base_vol, risk_free_rate=risk_free_rate,
            data_dir=data_dir, banknifty_data_file=banknifty_data_file,
            spot_files=spot_files,
            cfg_overrides=cfg_overrides
        )
        if sys.stdout is not _orig_stdout and hasattr(sys.stdout, "close"):
            _tee = sys.stdout
        if sys.stderr is not _orig_stderr and hasattr(sys.stderr, "close"):
            _tee_err = sys.stderr
        return res
    finally:
        # Restore original stdout/stderr
        if sys.stdout is not _orig_stdout:
            try:
                if hasattr(sys.stdout, "close"):
                    sys.stdout.close()
            except Exception:
                pass
            sys.stdout = _orig_stdout
        if sys.stderr is not _orig_stderr:
            try:
                if hasattr(sys.stderr, "close"):
                    sys.stderr.close()
            except Exception:
                pass
            sys.stderr = _orig_stderr

        # Restore CFG overrides
        _st_mod = _sys.modules.get("strategy")
        if _st_mod is not None and _cfg_saved:
            for section, saved_vals in _cfg_saved.items():
                if saved_vals is None:
                    if section in _st_mod.CFG:
                        del _st_mod.CFG[section]
                else:
                    _st_mod.CFG[section] = saved_vals

        reset_globals()
        _expiry_parsed_cache.clear()
        restore_patches()


def run_backtest(data_file: str, start: str = None, end: str = None,
                 fast_mode: bool = False,
                 accurate_mode: bool = False,
                 base_vol: float = 0.18,
                 risk_free_rate: float = 0.065,
                 data_dir: str = "",
                 banknifty_data_file: str = None,
                 spot_files: dict = None,
                 cfg_overrides: dict = None) -> dict:
    import strategy.execution as ex_module
    _real_aio_sleep = ex_module.aio.sleep
    ex_module.aio.sleep = _mock_sleep
    
    try:
        """Synchronous entry point — delegates to async implementation."""
        return _real_asyncio.run(run_backtest_async(
            data_file, start, end,
            base_vol=base_vol, risk_free_rate=risk_free_rate,
            fast_mode=fast_mode, accurate_mode=accurate_mode, data_dir=data_dir,
            banknifty_data_file=banknifty_data_file,
            spot_files=spot_files,
            cfg_overrides=cfg_overrides))
    finally:
        ex_module.aio.sleep = _real_aio_sleep


def generate_walk_forward_windows(data_file: str, months_per_window: int,
                                   start: str = None, end: str = None) -> list[dict]:
    """Generate rolling walk-forward train/test window date ranges.

    Each window has ``months_per_window`` months of training data followed by
    1 month of test data.  The training window slides forward by 1 month each
    iteration.

    Returns a list of dicts with keys:
        window, train_start, train_end, test_start, test_end
    """
    all_bars = load_csv_data(data_file, start, end)
    if not all_bars:
        return []
    range_start = all_bars[0]["_ts"].date()
    range_end = all_bars[-1]["_ts"].date()

    def _add_months(d, n):
        """Add n months to a date, clamping day to end of month."""
        m = d.month - 1 + n
        y = d.year + m // 12
        m = m % 12 + 1
        import calendar
        max_day = calendar.monthrange(y, m)[1]
        return dtdate(y, m, min(d.day, max_day))

    windows = []
    win_num = 0
    i = 0
    while True:
        train_start = _add_months(range_start, i)
        train_end = _add_months(train_start, months_per_window) - td(days=1)
        test_start = train_end + td(days=1)
        test_end = _add_months(test_start, 1) - td(days=1)
        if test_start > range_end:
            break
        if test_end > range_end:
            test_end = range_end
        # Skip degenerate windows with fewer than 5 calendar days of test data
        if (test_end - test_start).days < 5:
            break
        win_num += 1
        windows.append({
            "window": win_num,
            "train_start": str(train_start),
            "train_end": str(train_end),
            "test_start": str(test_start),
            "test_end": str(test_end),
        })
        i += 1
    return windows


def compute_split_metrics(metrics_train: dict, metrics_test: dict) -> dict:
    """Combine train and test metrics into an out-of-sample summary dict."""
    return {
        "train_pnl": metrics_train.get("total_pnl", 0),
        "test_pnl": metrics_test.get("total_pnl", 0),
        "train_drawdown": metrics_train.get("max_drawdown", 0),
        "test_drawdown": metrics_test.get("max_drawdown", 0),
        "train_trades": metrics_train.get("trade_count", 0),
        "test_trades": metrics_test.get("trade_count", 0),
        "train_final_equity": metrics_train.get("final_equity", 0),
        "test_final_equity": metrics_test.get("final_equity", 0),
    }


# ──────────────────────────────────────────────────────────────────────
# CLI Entry Point
# ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Backtesting Harness with Real Historical F&O Data")
    ap.add_argument("--data", required=True,
                    help="Path to spot OHLCV CSV (Upstox format: timestamp,open,high,low,close,volume)")
    ap.add_argument("--data-banknifty", default=None,
                    help="Path to BANKNIFTY spot OHLCV CSV. Auto-detects banknifty_spot.csv in same dir as --data if omitted.")
    ap.add_argument("--spot", action="append", default=None, metavar="LABEL=PATH",
                    help="Spot OHLCV CSV for an additional index, e.g. --spot SENSEX=sensex_spot.csv (repeatable)")
    ap.add_argument("--start", default=None,
                    help="Start timestamp filter (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)")
    ap.add_argument("--end", default=None,
                    help="End timestamp filter")
    ap.add_argument("--base-vol", type=float, default=0.18,
                    help="Base volatility for RV calculations (default: 0.18)")
    ap.add_argument("--rate", type=float, default=0.065,
                    help="Risk-free rate (default: 0.065)")
    ap.add_argument("--fast", action="store_true",
                    help="Fast mode: skip sub-bar processing (~4x speedup)")
    ap.add_argument("--accurate", action="store_true",
                    help="Accurate mode: deterministic [open,close] sub-bar points (no random OHLC noise)")
    ap.add_argument("--data-dir", default="",
                    help="Directory with merged.parquet (defaults to backtest/upstox_data)")
    ap.add_argument("--train-end", default=None,
                    help="Out-of-sample split date (YYYY-MM-DD). "
                         "Runs train on [--start, --train-end] and validation on [--train-end+1, --end].")
    ap.add_argument("--walk-forward", type=int, default=0, metavar="N",
                    help="Walk-forward validation with N-month training windows and 1-month test windows.")
    ap.add_argument("--override", action="append", default=[],
                    help="Override strategy config keys (e.g. --override MODULE_1.take_profit_pct=0.3)")
    args = ap.parse_args()

    _bt_kwargs = dict(
        data_file=args.data,
        base_vol=args.base_vol,
        risk_free_rate=args.rate,
        fast_mode=args.fast,
        accurate_mode=args.accurate,
        data_dir=args.data_dir,
        banknifty_data_file=args.data_banknifty,
        spot_files={k: v for k, v in (s.split("=", 1) for s in args.spot)} if args.spot else None,
    )

    if args.override:
        cfg_overrides = {}
        for ov in args.override:
            if "=" not in ov: continue
            k, v = ov.split("=", 1)
            parts = k.split(".")
            try:
                import ast
                val = ast.literal_eval(v)
            except:
                val = v
            d = cfg_overrides
            for p in parts[:-1]:
                if p not in d: d[p] = {}
                d = d[p]
            d[parts[-1]] = val
        _bt_kwargs["cfg_overrides"] = cfg_overrides

    def _print_metrics(label: str, m: dict):
        """Pretty-print a metrics dict under a section label."""
        if "error" in m:
            print(f"\n  [{label}] ERROR: {m['error']}")
            return
        print(f"\n{'='*60}")
        print(f"  {label}")
        print(f"  Start equity:    Rs.{m['start_equity']:,.0f}")
        print(f"  Final equity:    Rs.{m['final_equity']:,.0f}")
        print(f"  P&L:             Rs.{m['total_pnl']:,.0f}")
        print(f"  Max drawdown:    {m['max_drawdown']:.2%}")
        print(f"  Trades:          {m['trade_count']}")
        print(f"{'='*60}")

    if args.walk_forward > 0:
        # ── Walk-Forward Validation ──
        N = args.walk_forward
        windows = generate_walk_forward_windows(args.data, N, args.start, args.end)

        if not windows:
            print(f"ERROR: Not enough data for walk-forward with {N}-month windows.")
            sys.exit(1)

        print(f"\nWalk-Forward Validation: {N}-month train, 1-month test, {len(windows)} windows\n")

        all_wf_metrics = []
        for w in windows:
            ws, we = w["train_start"], w["train_end"]
            ts_, te = w["test_start"], w["test_end"]
            wn = w["window"]
            print(f"--- Window {wn}: train [{ws} .. {we}], test [{ts_} .. {te}] ---")
            m_train = run_backtest(start=ws, end=we, **_bt_kwargs)
            m_test = run_backtest(start=ts_, end=te, **_bt_kwargs)
            _print_metrics(f"Window {wn} -- Train", m_train)
            _print_metrics(f"Window {wn} -- Test", m_test)
            split = compute_split_metrics(m_train, m_test)
            split["window"] = wn
            split["train_start"] = ws
            split["train_end"] = we
            split["test_start"] = ts_
            split["test_end"] = te
            split["test_max_dd"] = m_test.get("max_drawdown", 0)
            all_wf_metrics.append(split)

        # Summary
        print(f"\n{'='*60}")
        print(f"Walk-Forward Summary ({len(windows)} windows)")
        print(f"{'='*60}")
        total_test_pnl = sum(w["test_pnl"] for w in all_wf_metrics)
        profitable_windows = sum(1 for w in all_wf_metrics if w["test_pnl"] > 0)
        print(f"  Total test P&L:       Rs.{total_test_pnl:,.0f}")
        print(f"  Profitable windows:   {profitable_windows}/{len(windows)}")
        print(f"  Avg test P&L/window:  Rs.{total_test_pnl/len(windows):,.0f}")
        worst_dd = max((w["test_max_dd"] for w in all_wf_metrics), default=0)
        print(f"  Worst window DD:      {worst_dd:.2%}")
        print(f"{'='*60}")

    elif args.train_end:
        # ── Out-of-Sample Split ──
        train_end_date = _parse_csv_timestamp(args.train_end).date()
        test_start = train_end_date + td(days=1)

        print(f"\nOut-of-Sample Split: train ends {train_end_date}, test starts {test_start}")

        m_train = run_backtest(start=args.start, end=args.train_end, **_bt_kwargs)
        m_test = run_backtest(start=str(test_start), end=args.end, **_bt_kwargs)

        _print_metrics("Training Period", m_train)
        _print_metrics("Validation Period", m_test)

        # Combined summary
        if "error" not in m_train and "error" not in m_test:
            print(f"\n{'='*60}")
            print(f"Out-of-Sample Summary")
            print(f"{'='*60}")
            print(f"  Train P&L:    Rs.{m_train['total_pnl']:,.0f}")
            print(f"  Test P&L:     Rs.{m_test['total_pnl']:,.0f}")
            print(f"  Train DD:     {m_train['max_drawdown']:.2%}")
            print(f"  Test DD:      {m_test['max_drawdown']:.2%}")
            print(f"  Train trades: {m_train['trade_count']}")
            print(f"  Test trades:  {m_test['trade_count']}")
            print(f"{'='*60}")

    else:
        # ── Standard single-period backtest ──
        metrics = run_backtest(
            start=args.start,
            end=args.end,
            **_bt_kwargs,
        )

__all__ = [n for n in dir() if not n.startswith('__')]
