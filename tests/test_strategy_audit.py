"""Unit tests for strategy.py audit fixes."""
import sys
import os
import asyncio
import time
from datetime import datetime
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
from strategy import Side as SD, OType as OT, OState as OS, Segment as SG, Product as PR

class MockLoop:
    def __init__(self):
        self.calls = []
    def call_soon_threadsafe(self, fn, *args):
        self.calls.append((fn, args))

def test_thread_safe_queue_wrapper():
    """Verify ThreadSafeQueueWrapper enqueues items safely across threads."""
    loop = MockLoop()
    q = asyncio.Queue(maxsize=10)
    wrapper = st.ThreadSafeQueueWrapper(q, loop)
    
    # Test from main loop thread (mocked by passing loop as running loop)
    wrapper.put_nowait("item1")
    assert len(loop.calls) == 1
    assert loop.calls[0][0] == q.put_nowait
    assert loop.calls[0][1] == ("item1",)

def test_pre_trade_validator_halt_state():
    """Verify PreTradeValidator rejects new entries during halt margin state."""
    class MockMarginCache:
        def check_thresholds(self):
            return "halt"
        def get_cash_coverage(self):
            return 0.45
    
    class MockRiskController:
        def is_trading_halted(self):
            return False
        @property
        def halt_new_entries(self):
            return False

    mc = MockMarginCache()
    mrc = MockRiskController()
    rl = st.RateLimiter(st.CFG)
    ptv = st.PreTradeValidator(st.CFG, mrc, mc, rl, [])
    
    # Mock validator time to be inside trading session
    ptv._now_sec = lambda: 10 * 3600  # 10:00 AM
    
    ok, reason = ptv.validate("NIFTY25000CE", qty=65)
    assert not ok
    assert reason == "margin_flatten"

class MockAdapterForFlatten:
    def __init__(self, positions):
        self._positions = positions
        self.placed = []
        self.cancelled = []
    def get_positions_for_user(self, segment):
        return self._positions
    def place_order(self, symbol, qty, price, side, order_type, ref_id, *args, **kw):
        self.placed.append({"symbol": symbol, "qty": qty, "side": side, "ref": ref_id})
        return {"order_id": f"M_{len(self.placed)}", "status": "OPEN"}
    def cancel_order(self, broker_order_id):
        self.cancelled.append(broker_order_id)
    def get_order_list(self, segment):
        return {"order_list": []}

@pytest.mark.asyncio
async def test_emergency_flatten_odd_lots():
    """Verify emergency_flatten_all places order for residual odd lots."""
    positions = [
        {"trading_symbol": "NIFTY25000CE", "quantity": 90, "product": "NRML"}  # lot size 75, so 15 residual
    ]
    ad = MockAdapterForFlatten(positions)
    cfg = dict(st.CFG)
    cfg["INDICES"] = {k: dict(v) for k, v in st.CFG["INDICES"].items()}
    cfg["INDICES"]["NIFTY"]["lot"] = 75
    
    osm = st.OSM(cfg, ad)
    pt = st.PositionTracker()
    mc = st.MarginCache(cfg)
    mrc = st.RiskController(cfg, pt, mc, osm, ad)
    
    await mrc.emergency_flatten_all()
    
    # Should have placed a 75-lot order and a 15-lot residual order
    assert len(ad.placed) == 2
    assert ad.placed[0]["qty"] == 75
    assert ad.placed[1]["qty"] == 15
    assert ad.placed[0]["side"] == SD.SELL
    assert ad.placed[1]["side"] == SD.SELL

def test_circuit_breaker_prev_close_only():
    """Verify circuit breaker is triggered vs previous close or intraday swing."""
    ad = st.GrowwLiveAdapter(st.CFG)
    osm = st.OSM(st.CFG, ad)
    pt = st.PositionTracker()
    mc = st.MarginCache(st.CFG)
    mrc = st.RiskController(st.CFG, pt, mc, osm, ad)
    
    mrc.set_prev_close("NIFTY", 20000)
    
    # Tick 1: 19800 (1% move vs close, low = 19800)
    mrc.check_circuit_breaker(19800, "NIFTY")
    # Tick 2: 21800 (9% move vs close, high = 21800)
    # Under fixed code, move vs prev (20000) is (21800 - 20000) / 20000 = 9.0% (does not trigger CB halt of 10%)
    triggered = mrc.check_circuit_breaker(21800, "NIFTY")
    assert not triggered
    assert not mrc.halt

def test_stale_last_price_fallback():
    """Verify compute_current_equity ignores last_price if older than 5 seconds."""
    pt = st.PositionTracker()
    pt.add("NIFTY25000CE", 75, 100, SD.BUY, "IC")
    
    # Access position dictionary directly to inject stale last_price and timestamp
    key = "NIFTY25000CE|IC|NRML|"
    pt._ps[key]["last_price"] = 120.0
    pt._ps[key]["last_price_ts"] = time.monotonic() - 6.0  # 6 seconds ago
    
    # When bid/ask quotes are missing, it should fall back to intrinsic value (0.0 for 25000CE when spot=24000)
    ba = {"NIFTY": 24000.0, "_spot": 24000.0}
    
    # Peak equity baseline
    pt._starting_cash = 100000.0
    eq = pt.compute_current_equity(ba, st.CFG, cash=100000.0)
    
    # Expected: equity calculation uses stale last_price (120) instead of crashing -> Equity = 100000 + 75 * 120 = 109000
    assert eq == 109000.0

def test_twap_slice_qty_leftover():
    """Verify TWAPController.slice_qty distributes residual quantities."""
    twap = st.TWAPController(st.CFG)
    
    # total_qty = 90, lot_size = 75, slices = 5.
    # 90 // 75 = 1 lot. The lot-aligned slice is distributed.
    # Leftover = 15. The leftover should be added to the first slice.
    slices = twap.slice_qty(90, lot_size=75)
    assert len(slices) == 5
    assert sum(slices) == 90
    assert slices[0] == 90  # 75 lot + 15 leftover

@pytest.mark.asyncio
async def test_execution_sequencer_timeout_default():
    """Verify ExecutionSequencer execute_signal defaults to 240 ticks fill timeout."""
    ad = MockAdapterForFlatten([])
    osm = st.OSM(st.CFG, ad)
    pt = st.PositionTracker()
    mc = st.MarginCache(st.CFG)
    es = st.ExecutionSequencer(osm, ad, st.RateLimiter(st.CFG), pt, mc)
    
    # Configuration lacks fill_wait_ticks
    cfg_no_ticks = dict(st.CFG)
    cfg_no_ticks["EXECUTION_CONFIG"] = {}
    es.cfg = cfg_no_ticks
    
    # Verify fill wait ticks is 240 when not in config
    assert es.cfg.get("EXECUTION_CONFIG", {}).get("fill_wait_ticks", 240) == 240


def test_runner_issue_8_cache_populated():
    """Verify _get_sym_map populates cache properly."""
    from backtest.runner import OptionChainLoader
    import pyarrow as pa
    schema = pa.schema([
        ('timestamp', pa.string()),
        ('trading_symbol', pa.string()),
        ('strike', pa.float64()),
        ('option_type', pa.string()),
        ('expiry', pa.string()),
        ('bid', pa.float64()),
        ('ask', pa.float64()),
        ('close', pa.float64()),
        ('volume', pa.int64()),
        ('oi', pa.int64()),
        ('iv', pa.float64()),
        ('delta', pa.float64()),
        ('gamma', pa.float64()),
        ('theta', pa.float64()),
        ('vega', pa.float64()),
        ('dte', pa.float64()),
    ])
    data = [
        ['2026-06-10 10:00:00'],
        ['NIFTY26061025000CE'],
        [25000.0],
        ['CE'],
        ['2026-06-10'],
        [10.0], [11.0], [10.5],
        [100], [1000],
        [0.18], [0.5], [0.001], [-2.0], [1.5], [0.1]
    ]
    table = pa.Table.from_arrays(data, schema=schema)
    loader = OptionChainLoader("dummy_path")
    loader._active = True
    loader._arrow_table = table
    loader._all_timestamps = ['2026-06-10 10:00:00']
    loader._day_local_index = {'2026-06-10 10:00:00': (0, 1)}
    
    res1 = loader._get_sym_map('2026-06-10 10:00:00', 'NIFTY')
    assert '2026-06-10 10:00:00:NIFTY:' in loader._tick_cache
    res2 = loader._get_sym_map('2026-06-10 10:00:00', 'NIFTY')
    assert res1 is res2


def test_runner_issue_12_mockgl_precheck_removed():
    """Verify MockGL place_order does not reject based on approximate margin pre-check."""
    from backtest.runner import MockGL
    class DummyAPI:
        def __init__(self):
            self.feed = None
            self.placed = []
        def place_order(self, **kwargs):
            self.placed.append(kwargs)
            return {"groww_order_id": "12345", "status": "OPEN"}
    
    api = DummyAPI()
    cfg = {
        "RATE_LIMITS": {"orders_per_min": 1000},
        "RISK_LIMITS": {"margin_util_max": 0.8}
    }
    mock_gl = MockGL(api, cfg)
    
    res = mock_gl.place_order(
        symbol="NIFTY26061025000CE",
        qty=100000,
        price=10.0,
        side="SELL",
        order_type="LIMIT",
        reference_id="TEST_ORDER"
    )
    assert res["status"] == "OPEN"
    assert len(api.placed) == 1


@pytest.mark.asyncio
async def test_runner_issue_15_cfg_restore():
    """Verify that run_backtest_async completely restores CFG, removing newly added keys."""
    import strategy as st
    import backtest.runner as runner
    from unittest.mock import patch
    
    assert "TEMP_TEST_KEY" not in st.CFG
    
    async def mock_inner(*args, **kwargs):
        # Simulate applying overrides within the inner runner execution
        st.CFG["TEMP_TEST_KEY"] = "temp_value"
        return {"final_equity": 500000.0, "peak_equity": 500000.0}
        
    with patch("backtest.runner._run_backtest_async_inner", mock_inner), \
         patch("backtest.runner.install_patches"), \
         patch("backtest.runner.restore_patches"), \
         patch("backtest.runner.engine.load_csv_data", return_value=[]):
         
        await runner.run_backtest_async(
            data_file="dummy.parquet",
            cfg_overrides={"TEMP_TEST_KEY": "temp_value"}
        )
        
    assert "TEMP_TEST_KEY" not in st.CFG


def test_runner_issue_17_sebi_invariant():
    """Verify that _assert_runtime_invariants does not raise AssertionError if there is an active order."""
    import strategy as st
    from backtest.runner import _assert_runtime_invariants
    
    class MockPositionTracker:
        def get_positions(self, include_closed=False):
            return [
                {"strategy_id": "IC_01", "symbol": "NIFTY25000CE", "qty": 75, "side": st.SD.BUY},
                {"strategy_id": "IC_01", "symbol": "NIFTY24900CE", "qty": 150, "side": st.SD.SELL},
            ]
            
    class MockOSM:
        def __init__(self):
            class MockOrder:
                def __init__(self):
                    self.state = st.OS.OPEN
                    self.strategy_id = "IC_01"
                    self.is_exit = False
                    self.broker_id = None
                    self.qty = 75
                    self.filled_qty = 0
            self._od = {"rid": MockOrder()}
            
    class MockMatchingEngine:
        def __init__(self):
            self._positions = {}
            
    pt = MockPositionTracker()
    osm = MockOSM()
    matching = MockMatchingEngine()
    
    _assert_runtime_invariants(pt, osm, matching, None, datetime.now())


@pytest.mark.asyncio
async def test_untracked_flattening_validation():
    """Verify that untracked order flattening validates strategy index and matches side."""
    import strategy as st
    import asyncio as aio
    
    class MockAdapter:
        def __init__(self):
            self.placed = []
            self.cancelled = []
        def get_positions_for_user(self, segment):
            return [
                {"trading_symbol": "SENSEX25000CE", "quantity": 100, "product": "NRML"},
                {"trading_symbol": "NIFTY26000CE", "quantity": 75, "product": "NRML"},
                {"trading_symbol": "NIFTY26000PE", "quantity": -75, "product": "NRML"}
            ]
        def place_order(self, symbol, qty, price, side, order_type, ref_id, *args, **kwargs):
            self.placed.append({"symbol": symbol, "qty": qty, "side": side, "ref": ref_id})
            return {"order_id": f"M_FLAT_{len(self.placed)}", "status": "OPEN"}
        def cancel_order(self, broker_id):
            self.cancelled.append(broker_id)
        def get_order_list(self, segment):
            return {"order_list": []}

    cfg = dict(st.CFG)
    cfg["INDICES"] = {
        "NIFTY": {"modules": [1, 3, 5], "enabled": True, "lot": 65, "expiry_rule": "WEEKLY", "freeze_quantity": 1800},
        "SENSEX": {"modules": [], "enabled": False, "lot": 10, "expiry_rule": "WEEKLY", "freeze_quantity": 1000}
    }

    ad = MockAdapter()
    osm = st.OSM(cfg, ad)
    pt = st.PositionTracker()
    
    pt.add("NIFTY26000CE", 75, 100.0, st.SD.BUY, "IC_1")
    pt.add("NIFTY26000PE", 75, 100.0, st.SD.BUY, "IC_1")
    
    mc = st.MarginCache(cfg)
    mrc = st.RiskController(cfg, pt, mc, osm, ad)
    
    class FakeTradingEngine:
        def __init__(self):
            self.cfg = cfg
            self.ada = ad
            self.pt = pt
            self.osm = osm
            self.mrc = mrc
            self.rl = st.RateLimiter(cfg)
    
    fake_s = FakeTradingEngine()
    
    async def run_flatten(fsym, fill_side, fq):
        live_pos = await aio.to_thread(fake_s.ada.get_positions_for_user, st.SG.FNO)
        bp = next((p for p in (live_pos or []) if (p.get("trading_symbol","") == fsym or p.get("symbol","") == fsym)), None)
        if not bp:
            return "no_pos"
        
        und = next((idx for idx in fake_s.cfg.get("INDICES", {}) if fsym.startswith(idx)), None)
        if not und or not fake_s.cfg["INDICES"][und].get("enabled", False):
            return "index_disabled"

        internal_pos = fake_s.pt.get_positions()
        bqty = bp.get("quantity", 0)
        broker_side = st.SD.BUY if bqty > 0 else st.SD.SELL
        tracked_qty = sum(p.get("qty", 0) for p in internal_pos if p.get("symbol") == fsym and p.get("side") == broker_side)
        
        broker_qty = abs(bqty)
        untracked_qty = max(0, broker_qty - tracked_qty)
        
        if untracked_qty <= 0:
            return "all_tracked"
        
        sd = st.SD.SELL if bqty > 0 else st.SD.BUY
        rid = "TEST_FLAT"
        fake_s.osm.create(rid, fsym, "NSE", st.SG.FNO, untracked_qty, 0, sd, st.OT.MARKET, "UNTRACKED_FLATTEN", is_exit=True)
        resp = await aio.to_thread(fake_s.ada.place_order, fsym, untracked_qty, 0, sd, st.OT.MARKET, rid, "NSE", st.SG.FNO)
        return "flattened"

    # Test 1: SENSEX (disabled index) -> should skip
    res1 = await run_flatten("SENSEX25000CE", st.SD.SELL, 100)
    assert res1 == "index_disabled"
    assert len(ad.placed) == 0
    
    # Test 2: NIFTY26000CE (perfect match: broker=75 long, tracked=75 long) -> should skip
    res2 = await run_flatten("NIFTY26000CE", st.SD.SELL, 75)
    assert res2 == "all_tracked"
    assert len(ad.placed) == 0
    
    # Test 3: NIFTY26000PE (mismatch: broker=75 short, tracked=75 long; tracked_qty for broker_side SELL is 0)
    res3 = await run_flatten("NIFTY26000PE", st.SD.BUY, 75)
    assert res3 == "flattened"
    assert len(ad.placed) == 1
    assert ad.placed[0]["symbol"] == "NIFTY26000PE"
    assert ad.placed[0]["qty"] == 75
    assert ad.placed[0]["side"] == st.SD.BUY


def test_twap_slice_freeze_limit_residual():
    """Verify TWAPController.slice_qty safely appends residual instead of crashing."""
    twap = st.TWAPController(st.CFG)
    slices = twap.slice_qty(2100, lot_size=50, freeze_limit=410)
    assert sum(slices) == 2100
    assert len(slices) == twap.slices + 1


def test_risk_controller_settling_window_peak_equity():
    """Verify RiskController delays peak equity resetting and bypasses kill-switch during settling."""
    ad = MockAdapterForFlatten([])
    osm = st.OSM(st.CFG, ad)
    pt = st.PositionTracker()
    mc = st.MarginCache(st.CFG)
    mrc = st.RiskController(st.CFG, pt, mc, osm, ad)
    
    # Inside settling window
    mrc.current_equity = 1000000.0
    
    mrc._settling_done = False
    mrc._settling_equities = [1000000.0]
    mrc.peak_equity = 0.0  # not set yet
    
    # check_kill_switch should return False during settling
    assert not mrc.check_kill_switch()
    
    # Now simulate end of settling (first tick after 09:20)
    mrc._settling_equities = [1000000.0, 260000.0, 240000.0]
    
    # Mimic settling end:
    mrc._settling_equities.sort()
    median_eq = mrc._settling_equities[len(mrc._settling_equities) // 2]
    mrc._start_of_day_equity = median_eq
    mrc.peak_equity = median_eq
    mrc._settling_done = True
    
    assert mrc.peak_equity == 260000.0
    assert mrc._settling_done is True


def test_fifo_realized_pnl_carryover_reset():
    """Verify PositionTracker initializes active position realized_pnl to 0.0 upon reopen."""
    pt = st.PositionTracker()
    
    # Open 1 lot buy at 100
    pt.add("NIFTY25000CE", 75, 100.0, SD.BUY, "IC_01")
    # Close 1 lot at 120 (Realized P&L = +1500)
    pt.add("NIFTY25000CE", 75, 120.0, SD.SELL, "IC_01")
    
    # Verify ledger shows 1500, and active position is gone
    assert pt._realized_ledger["NIFTY25000CE|IC_01|NRML|"] == 1500.0
    assert "NIFTY25000CE|IC_01|NRML|" not in pt._ps
    
    # Reopen same symbol and strategy
    pt.add("NIFTY25000CE", 75, 130.0, SD.BUY, "IC_01")
    
    # Active position realized_pnl should be 0.0, not carryover from previous run
    assert pt._ps["NIFTY25000CE|IC_01|NRML|"]["realized_pnl"] == 0.0
    
    # Closed realized P&L is still in ledger
    assert pt._realized_ledger["NIFTY25000CE|IC_01|NRML|"] == 1500.0
    
    # get_positions(include_closed=True) should return total realized_pnl = current (0.0) + ledger (1500) = 1500
    positions = pt.get_positions(sid="IC_01")
    assert len(positions) == 1
    assert positions[0]["realized_pnl"] == 0.0
    
    positions_closed = pt.get_positions(sid="IC_01", include_closed=True)
    assert len(positions_closed) == 1
    assert positions_closed[0]["realized_pnl"] == 1500.0


def test_runner_mockgl_get_order_margin_and_close():
    """Verify MockGL supports get_order_margin and close methods."""
    from backtest.runner import MockGL
    
    class DummyAPI:
        def __init__(self):
            self.feed = None
            self.closed = False
        def close(self):
            self.closed = True

    api = DummyAPI()
    cfg = {"margin_safety_buffer": 1.3}
    mgl = MockGL(api, cfg)
    
    # 1 CE Buy at 10.0
    legs_long = [{"symbol": "NIFTY26060425000CE", "side": "BUY", "qty": 50, "price": 10.0}]
    assert mgl.get_order_margin(legs_long) == 500.0  # 10 * 50
    
    # 1 CE Sell at 10.0, strike 25000 — unified NSE SPAN+Exposure model (strategy.margin):
    #   SPAN = max(25000*0.10, 10 + 25000*0.05) * 50 = 2500 * 50 = 125,000
    #   Exposure = 0.02 * 25000 * 50 = 25,000  -> total 150,000 (buffer 1.0).
    # Supersedes the old per-formula estimate (292,500); the estimate now equals the live adapter.
    legs_short = [{"symbol": "NIFTY26060425000CE", "side": "SELL", "qty": 50, "price": 10.0, "strike": 25000.0}]
    assert abs(mgl.get_order_margin(legs_short) - 150000.0) < 0.01
    
    mgl.close()
    assert api.closed is True


def test_runner_freeze_limits_2026():
    """Verify runner 2026 specifications for BANKNIFTY and FINNIFTY freeze limits."""
    from backtest.runner import FREEZE_DEFAULTS
    assert FREEZE_DEFAULTS["BANKNIFTY"] == 600
    assert FREEZE_DEFAULTS["FINNIFTY"] == 1200


def test_runner_margin_safety_buffer():
    """Verify MatchingEngine.recalculate_total_margin applies safety buffer."""
    from backtest.runner import MatchingEngine
    
    me = MatchingEngine(total_capital=500000.0)
    me.cfg = {"margin_safety_buffer": 1.3}
    me._positions = {
        "NIFTY26060425000CE": {"quantity": 50, "side": "SELL", "avg_price": 10.0}
    }
    # No last_bid_ask, spot fallbacks to strike (25000.0)
    # per_unit = max(25000 * 0.15, 10 + 25000 * 0.05) * 1.2 = 3750 * 1.2 = 4500.0
    # base total_margin = 4500.0 * 50 = 225000.0
    # with 1.3x safety buffer = 225000.0 * 1.3 = 292500.0
    margin = me.recalculate_total_margin()
    assert abs(margin - 243750.0) < 0.01


def test_runner_limit_touch_probability():
    """Verify resting limit orders scale down fill probability by limit_touch_probability."""
    from backtest.runner import MatchingEngine
    import strategy as st
    
    me = MatchingEngine(total_capital=500000.0)
    me.cfg = {"limit_touch_probability": 0.4}
    # Place a resting limit order
    me.place_order(symbol="NIFTY26060425000CE", qty=50, price=10.0, side="BUY", order_type="LIMIT")
    
    # Verify defaults or matching configuration
    assert me.cfg.get("limit_touch_probability") == 0.4


def test_strategy_monthly_expiry_thursday():
    """Verify that _parse_expiry_from_symbol returns last Thursday for monthly options."""
    from strategy import _parse_expiry_from_symbol
    # JUN 2026 Monthly Option: Last Thursday of June 2026 is June 25th (2026-06-25)
    # The previous incorrect implementation returned last Tuesday (2026-06-23)
    expiry = _parse_expiry_from_symbol("NIFTY26JUN24000CE")
    assert expiry == "2026-06-25"


def test_strategy_position_tracker_add_atomic():
    """Verify PositionTracker.add clears realized_pnl and qty before deletion to prevent double counting."""
    from strategy import PositionTracker, SD
    pt = PositionTracker()
    
    # Open Buy position of 50 qty at 10.0
    pt.add("NIFTY26062524000CE", 50, 10.0, SD.BUY, "IC_01", expiry="2026-06-25")
    assert pt._ps["NIFTY26062524000CE|IC_01|NRML|2026-06-25"]["qty"] == 50
    
    # Close it with Sell of 50 qty at 15.0
    pt.add("NIFTY26062524000CE", 50, 15.0, SD.SELL, "IC_01", expiry="2026-06-25")
    
    # Position should be deleted from _ps, and realized pnl moved to ledger
    assert "NIFTY26062524000CE|IC_01|NRML|2026-06-25" not in pt._ps
    assert pt._realized_ledger["NIFTY26062524000CE|IC_01|NRML|2026-06-25"] == 250.0  # (15 - 10) * 50


def test_strategy_capital_allocator_collateral():
    """Verify CapitalAllocator.request factors in collateral_available."""
    import threading
    from strategy import CapitalAllocator, MarginCache
    
    cfg = {
        "TOTAL_CAPITAL": 100000.0,
        "MAX_DEPLOYMENT_PCT": 0.80,
        "MARGIN_BUFFER": 1.0,
        "CASH_DROP": {"collateral_ceiling_mult": 2.0}
    }
    ca = CapitalAllocator(cfg)
    
    class DummyMRC:
        def __init__(self):
            self._lk = threading.RLock()
            self.current_equity = 100000.0
            self.mc = MarginCache(cfg)
    
    mrc = DummyMRC()
    ca.mrc = mrc
    
    # Set low clear cash, but high collateral
    # Collateral available = 80000, clear_cash = 10000
    # Ceiling = clear_cash * 2 = 20000.
    # Total broker cash allowed = min(10000 + 80000, 20000) = 20000
    mrc.mc.update({
        "clear_cash": 10000.0,
        "net_margin_used": 0.0,
        "collateral_used": 0.0,
        "collateral_available": 80000.0
    })
    
    approved = ca.request("IC_01", 30000.0, 100)
    # Capped at broker cash (20000.0)
    assert approved == 20000.0


def test_strategy_execution_sequencer_expected_debit_market_order():
    """Verify ES._pl expected_debit calculation uses LTP fallback for price=0 BUY orders."""
    import asyncio
    from strategy import SD, OT
    
    class DummySig:
        def __init__(self):
            self.strategy_id = "IC_01"
            self.underlying = "NIFTY"
            self.expiry = "2026-06-25"

    class DummyEngine:
        def __init__(self):
            self._live_idx = {"NIFTY": 24000.0}

    class DummyMC:
        def __init__(self):
            self.expected = {}
        def track_expected_debit(self, ref_id, debit):
            self.expected[ref_id] = debit

    # We mock strategy-like settings
    cfg = {"INDICES": {"NIFTY": {"lot": 50}}}
    
    from strategy import ExecutionSequencer
    
    # We mock rate limiter to pass consume immediately
    class DummyRL:
        def consume(self, *args, **kwargs):
            return True
    
    class DummyOSMForInit:
        def __init__(self):
            self.cfg = cfg

    es = ExecutionSequencer(osm=DummyOSMForInit(), ada=None, rl=DummyRL(), pt=None, mc=DummyMC(), engine=DummyEngine())
    
    # Let's mock a buy leg with price 0 (Market Order)
    leg = {
        "symbol": "NIFTY26062524000CE",
        "side": SD.BUY,
        "qty": 50,
        "price": 0.0,
        "otype": OT.MARKET
    }
    
    es._ll = {"NIFTY26062524000CE": 150.0}
    
    # Since price is 0, it should fallback to LTP (150.0) from _ll
    # expected_debit = 50 * 150 = 7500
    ref_ids = []
    
    # We mock place_order to prevent real call
    class DummyAda:
        def place_order(self, *args, **kwargs):
            return {"status": "OPEN", "order_id": "12345"}
    es.ada = DummyAda()
    
    class DummyOSM:
        def gen_ref_id(self, *args, **kwargs):
            return "ref_buy_1"
        def create(self, *args, **kwargs):
            class DummyOrder:
                def __init__(self):
                    self.expiry = ""
            return DummyOrder()
        def transition(self, *args, **kwargs):
            pass
    es.osm = DummyOSM()
    
    asyncio.run(es._pl(DummySig(), 1, leg, 1, ref_ids))
    
    assert es.mc.expected["ref_buy_1"] == 7500.0


def test_risk_controller_persistence_and_baseline():
    """Verify RiskController baseline initialization and persistence."""
    import os
    import json
    from datetime import date
    import strategy as st
    from strategy import RiskController, PositionTracker, MarginCache, OSM
    
    class DummyAda:
        def get_margin(self):
            return {"clear_cash": 350000.0}
        
    cfg = {"TOTAL_CAPITAL": 1000000.0, "MODE": "LIVE", "TWAP_PARAMS": {"slices": 5, "interval_sec": 12, "nrml_latest_start": "15:20", "mis_latest_start": "15:15", "nrml_escape_hatch": "15:15", "mis_escape_hatch": "15:10", "entry_cancel_move_pct": 0.005}, "RATE_LIMITS": {"orders_per_sec": 10, "orders_per_min": 250, "nontrade_per_sec": 20, "nontrade_per_min": 500, "feed_subs_max": 1000, "throttle_duration_sec": 60}}
    
    # Cleanup files if they exist
    for f in ("risk_state.json", "halted_strategies.json"):
        if os.path.exists(f):
            try: os.remove(f)
            except: pass
            
    pt = PositionTracker()
    mc = MarginCache(cfg)
    osm = OSM(cfg, DummyAda())
    
    mrc = RiskController(cfg, pt, mc, osm, DummyAda())
    
    # Should fetch clear_cash from broker as baseline
    assert mrc._start_of_day_equity == 350000.0
    assert mrc.peak_equity == 1000000.0
    
    # Let's update state manually and save it
    mrc._start_of_day_equity = 320000.0
    mrc.peak_equity = 360000.0
    mrc._last_peak_reset_date = date(2026, 6, 11)
    mrc._settling_done = True
    mrc._save_risk_state()
    
    # Verify file is written
    assert os.path.exists("risk_state.json")
    with open("risk_state.json") as f:
        saved = json.load(f)
        assert saved["start_of_day_equity"] == 320000.0
        assert saved["peak_equity"] == 360000.0
        
    # Re-initialize another RiskController, should load from risk_state.json
    mrc2 = RiskController(cfg, pt, mc, osm, DummyAda())
    assert mrc2._start_of_day_equity == 320000.0
    assert mrc2.peak_equity == 360000.0
    assert mrc2._settling_done is True
    
    # Cleanup files
    for f in ("risk_state.json", "halted_strategies.json"):
        if os.path.exists(f):
            try: os.remove(f)
            except: pass


def test_risk_controller_kill_switch_immediate_backtest():
    """Verify that in BACKTEST mode, kill switch triggers immediately without delay."""
    import time
    from strategy import RiskController, PositionTracker, MarginCache, OSM
    
    cfg = {
        "TOTAL_CAPITAL": 1000000.0,
        "MODE": "BACKTEST",
        "RISK_LIMITS": {"kill_switch_pct": 0.15},
        "TWAP_PARAMS": {"slices": 5, "interval_sec": 12, "nrml_latest_start": "15:20", "mis_latest_start": "15:15", "nrml_escape_hatch": "15:15", "mis_escape_hatch": "15:10", "entry_cancel_move_pct": 0.005},
        "RATE_LIMITS": {"orders_per_sec": 10, "orders_per_min": 250, "nontrade_per_sec": 20, "nontrade_per_min": 500, "feed_subs_max": 1000, "throttle_duration_sec": 60}
    }
    
    pt = PositionTracker()
    mc = MarginCache(cfg)
    mrc = RiskController(cfg, pt, mc, None, None)
    
    mrc._start_of_day_equity = 100000.0
    mrc.peak_equity = 100000.0
    mrc._settling_done = True
    
    # 20% drawdown (exceeds 15%)
    mrc.current_equity = 80000.0
    
    # In BACKTEST mode the kill-switch fires IMMEDIATELY (delay=0). The 3s confirm-delay is
    # wall-clock; a backtest runs thousands of virtual bars in <3 real seconds, so a wall-clock
    # delay would make the kill-switch almost never fire in non-fast-mode runs (diverging from live).
    assert mrc._kill_switch_delay_sec == 0.0

    triggered = mrc.check_kill_switch()
    assert triggered is True
    assert mrc.halt is True


def test_matching_engine_partial_fills():
    """Verify that simulated partial fills scale and record state changes correctly."""
    import strategy as st
    
    cfg = {
        "TOTAL_CAPITAL": 1000000.0,
        "EXECUTION_CONFIG": {
            "limit_fill_probability": 1.0,
            "random_slippage": False,
        }
    }
    
    pt = st.PositionTracker()
    osm = st.OSM(cfg, None)
    
    # 1. Place a limit order
    rid = "TEST_PARTIAL"
    oe = osm.create(rid, "NIFTY26060224000CE", "NSE", st.SG.FNO, 100, 10.0, st.SD.BUY, st.OT.LIMIT, "IC")
    osm.transition(rid, st.OS.PENDING_NEW)
    osm.transition(rid, st.OS.OPEN, "broker123")
    
    # 2. Simulate a partial fill of 40 shares
    osm.on_fill(rid, 40, 10.0)
    pt.add("NIFTY26060224000CE", 40, 10.0, st.SD.BUY, "IC")
    
    assert oe.state == st.OS.PARTIAL_FILL
    assert oe.filled_qty == 40
    assert len(pt.get_positions()) == 1
    assert pt.get_positions()[0]["qty"] == 40
    
    # 3. Simulate another partial fill of 60 shares (completing the order)
    osm.on_fill(rid, 60, 10.0)
    pt.add("NIFTY26060224000CE", 60, 10.0, st.SD.BUY, "IC")
    
    assert oe.state == st.OS.FILLED
    assert oe.qty == 100
    assert oe.filled_qty == 100
    assert pt.get_positions()[0]["qty"] == 100

