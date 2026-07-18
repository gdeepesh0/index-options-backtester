"""Leg A — known-answer tests for partial-fill / lot-rounding invariants.

When fill_probability < 1.0 the MatchingEngine fills a large order across ticks in
queue-depth-limited chunks (matching.py:503-505):
    exec_qty = max(lot, int(exec_qty * queue_depth / lot) * lot)
The money-relevant invariants asserted here, which must hold regardless of the RNG:
  - every executed chunk is a whole number of lots (never a stray odd quantity),
  - the order never over-fills (no phantom position beyond what was requested),
  - filled_quantity + remaining_quantity always reconciles to the request.
A bug here mis-states position size and therefore margin and PnL.

(Spread-exit atomicity — all legs of a spread exiting together — is already covered
by tests/test_review_fixes.py::TestSTTCheckSoloExit::test_exits_entire_spread.)

OBSERVED + FLAGGED FOR Leg C/D (fill fidelity, not a logic bug): a marketable LIMIT
order fills once and then stalls (the post-tick-0 fill-probability gate keeps the
remainder unfilled for many ticks). A multi-lot entry can thus end up smaller than
intended, biasing backtest PnL. Worth reconciling against paper fills later.
"""
import random
from datetime import datetime, timedelta as td, timezone as tz

IST = tz(td(hours=5, minutes=30))
LOT = 65          # NIFTY lot size
QTY = LOT * 20    # 1300 (20 lots)
SYM = "NIFTY26060224000CE"


def _engine():
    from backtest.runner import MatchingEngine, set_virtual_time
    set_virtual_time(datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST))
    me = MatchingEngine(total_capital=5_000_000)
    me.fill_probability = 0.9            # < 1.0 -> exercise the fractional-fill path
    me.absorb_limit_lots = (50, 50)
    me.set_cost_model({"brokerage_per_order": 20, "stt_sell_options": 0,
                       "exchange_txn_options": 0, "gst_pct": 0, "stamp_duty": 0})
    return me


def _run(side="BUY", limit=100.0, ticks=200):
    random.seed(0)
    me = _engine()
    me.place_order(SYM, QTY, limit, side, "LIMIT", "r1")
    for _ in range(ticks):
        me.tick({SYM: {"bid": 99.0, "ask": 100.0, "ltp": 99.5, "iv": 15.0}, "_spot": 24000.0})
        if sum(t["qty"] for t in me.trade_log if t.get("type") == "FILL") >= QTY:
            break
    fills = [t for t in me.trade_log if t.get("type") == "FILL"]
    return me, fills


class TestFractionalFill:
    def test_every_chunk_is_whole_lots(self):
        _, fills = _run()
        assert fills, "a marketable order must fill at least once"
        for f in fills:
            assert f["qty"] > 0 and f["qty"] % LOT == 0, f

    def test_no_single_chunk_exceeds_request(self):
        _, fills = _run()
        for f in fills:
            assert f["qty"] <= QTY, f

    def test_cumulative_never_overfills(self):
        _, fills = _run()
        running = 0
        for f in fills:
            running += f["qty"]
            assert running <= QTY, f"overfill: cumulative {running} > requested {QTY}"

    def test_filled_plus_remaining_reconciles(self):
        # The single most important integrity check: no quantity is invented or lost.
        me, fills = _run()
        total = sum(f["qty"] for f in fills)
        o = [o for o in me._orders.values() if o.get("symbol") == SYM][0]
        assert o["filled_quantity"] == total
        assert o["filled_quantity"] + o["remaining_quantity"] == QTY
