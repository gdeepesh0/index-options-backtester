"""A2 — chase-failure unwind (strategy/execution.py, SHARED WITH LIVE).

Pre-fix bug: after the straggler chase, only a chase order that TIMED OUT
(stayed non-terminal for 30 ticks) triggered `_unwind_filled_legs`. A chase
order that reached CANCELLED/REJECTED *during* the wait — or cancelled after a
partial fill — escaped the `unfilled` list entirely and the entry fell through
to DEPLOYED with an incomplete structure (the forensic 825-long/600-short
imbalance). Fix: ANY chase order that ends not-fully-FILLED aborts + unwinds.

These tests drive the real ExecutionSequencer + real OrderStateMachine +
real PositionTracker against a scripted fake broker; an async sim task plays
the broker side (fills the BUY leg, part-fills the SELL leg so a chase is
spawned, then applies the scenario outcome to the chase order).
"""
import asyncio as aio

import pytest

from strategy import ExecutionSequencer
from strategy.state import OSM as OrderStateMachine, PositionTracker
from strategy.types import OS, OT, QT, SD, SS

LOT = 65
CFG_T = {
    "MODE": "BACKTEST",
    "INDICES": {"NIFTY": {"lot": LOT, "modules": [2], "enabled": True}},
    "EXECUTION_CONFIG": {"fill_wait_ticks": 20, "sell_fill_wait_ticks": 1, "sell_fill_wait_sec": 0.02},
    "MIN_EXECUTION_RATIO": 0.5,
    "FREEZE_LIMITS": {"NIFTY": 1800},
}
BUY_SYM, SELL_SYM = "NIFTY25000CE", "NIFTY25100CE"
QTY = 2 * LOT           # entry intent per leg
SELL_PART = LOT         # SELL entry fills 1 lot, leaving 1 lot for the chase


class _RL:
    def consume(self, bucket):
        return True


class ScriptedBroker:
    """Records placements/cancels; mirrors OSM state into the polled order_list.
    Order OUTCOMES are applied by the _broker_sim task, like a real feed would."""

    def __init__(self):
        self.placed = []
        self.cancelled = set()
        self.osm = None  # wired after OSM construction
        self._n = 0

    def place_order(self, symbol, qty, price, side, otype, ref_id, exchange="NSE", seg=None, product=None):
        self._n += 1
        oid = f"B{self._n:03d}"
        self.placed.append({"rid": ref_id, "oid": oid, "symbol": symbol, "qty": qty, "side": side})
        return {"order_id": oid, "status": "OPEN"}

    def cancel_order(self, broker_id):
        self.cancelled.add(broker_id)
        return {"status": "ok"}

    def get_order_list(self, seg=None):
        ol = []
        for oe in list(self.osm._od.values()):
            if not oe.broker_id:
                continue
            smap = {OS.FILLED: "FILLED", OS.CANCELLED: "CANCELLED", OS.REJECTED: "REJECTED"}
            status = smap.get(oe.state, "OPEN")
            if status == "OPEN" and oe.broker_id in self.cancelled:
                status = "CANCELLED"
            ol.append({"order_id": oe.broker_id, "order_status": status,
                       "filled_qty": oe.filled_qty, "average_price": oe.avg_fill_price or 100.0})
        return {"order_list": ol}

    def get_quote(self, exchange, seg, symbol):
        return QT(bid=99.0, ask=101.0, ltp=100.0, volume=10000, oi=10000)


def _fill(osm, pt, rid, qty, px=100.0):
    oe = osm.get(rid)
    if osm.on_fill(rid, qty, px) is not None:
        pt.add(oe.symbol, qty, px, oe.side, oe.strategy_id, expiry=getattr(oe, "expiry", "") or "")


async def _broker_sim(osm, pt, chase_action, stop):
    """Play the broker: entry BUY fills whole, entry SELL part-fills (forcing a
    chase), the chase order gets the scenario outcome. Runs until stop is set."""
    handled = set()
    while not stop.is_set():
        for rid, oe in list(osm._od.items()):
            if rid in handled or oe.state != OS.OPEN or rid.startswith("UW_"):
                continue
            handled.add(rid)
            if rid.startswith("AF"):  # the chase order
                if chase_action == "fill":
                    _fill(osm, pt, rid, oe.qty)
                elif chase_action == "reject":
                    osm.transition(rid, OS.REJECTED)
                elif chase_action == "cancel":
                    osm.transition(rid, OS.CANCELLED)
                elif chase_action == "partial_cancel":
                    _fill(osm, pt, rid, min(30, oe.qty))
                    osm.transition(rid, OS.CANCELLED)
            elif oe.side == SD.BUY:
                _fill(osm, pt, rid, oe.qty)
            else:  # entry SELL: part-fill and go quiet -> sequencer cancels + chases
                _fill(osm, pt, rid, SELL_PART)
        await aio.sleep(0.02)


def _sig(is_exit=False):
    return SS(strategy_id="CS01", module=2, underlying="NIFTY", expiry="2025-01-16", legs=[
        {"symbol": BUY_SYM, "qty": QTY, "price": 100.0, "side": SD.BUY, "otype": OT.LIMIT},
        {"symbol": SELL_SYM, "qty": QTY, "price": 100.0, "side": SD.SELL, "otype": OT.LIMIT},
    ])


async def _run(chase_action, is_exit=False):
    broker = ScriptedBroker()
    osm = OrderStateMachine(CFG_T, broker)
    broker.osm = osm
    pt = PositionTracker()
    es = ExecutionSequencer(osm, broker, _RL(), pt=pt)
    stop = aio.Event()
    sim = aio.ensure_future(_broker_sim(osm, pt, chase_action, stop))
    try:
        refs = await aio.wait_for(es.execute_signal(_sig(is_exit), 1, is_exit=is_exit), timeout=60)
    finally:
        stop.set()
        await sim
    return refs, broker, osm, pt


def _uw(broker, symbol=None):
    return [p for p in broker.placed
            if p["rid"].startswith("UW_") and (symbol is None or p["symbol"] == symbol)]


@pytest.mark.asyncio
async def test_chase_cancelled_unwinds_and_aborts():
    refs, broker, osm, pt = await _run("cancel")
    assert refs == [], "CANCELLED chase must ABORT the entry, not deploy it"
    assert sum(p["qty"] for p in _uw(broker, BUY_SYM)) == QTY, "filled BUY leg must be fully unwound"
    assert sum(p["qty"] for p in _uw(broker, SELL_SYM)) == SELL_PART, "part-filled SELL leg must be bought back"
    assert all(p["side"] == SD.SELL for p in _uw(broker, BUY_SYM))
    assert all(p["side"] == SD.BUY for p in _uw(broker, SELL_SYM))


@pytest.mark.asyncio
async def test_chase_rejected_unwinds_and_aborts():
    refs, broker, osm, pt = await _run("reject")
    assert refs == []
    assert _uw(broker), "REJECTED chase must trigger unwind"


@pytest.mark.asyncio
async def test_chase_partial_then_cancel_unwinds_filled_qty_only():
    refs, broker, osm, pt = await _run("partial_cancel")
    assert refs == []
    # SELL side got SELL_PART on the entry + 30 on the chase before cancel
    assert sum(p["qty"] for p in _uw(broker, SELL_SYM)) == SELL_PART + 30
    assert sum(p["qty"] for p in _uw(broker, BUY_SYM)) == QTY


@pytest.mark.asyncio
async def test_chase_filled_deploys_without_unwind():
    refs, broker, osm, pt = await _run("fill")
    assert refs, "fully-chased structure must deploy"
    assert not _uw(broker), "no unwind on a successful chase"
    filled = {BUY_SYM: 0, SELL_SYM: 0}
    for oe in osm._od.values():
        if not oe.ref_id.startswith("UW_"):
            filled[oe.symbol] += oe.filled_qty
    assert filled[BUY_SYM] == QTY and filled[SELL_SYM] == QTY, "structure must be leg-balanced"


@pytest.mark.asyncio
async def test_exit_signals_keep_partial_fills():
    refs, broker, osm, pt = await _run("cancel", is_exit=True)
    assert refs, "exit path must return its refs"
    assert not _uw(broker), "exits must never unwind partial fills"
    assert not any(p["rid"].startswith("AF") for p in broker.placed), "exit path places no chase orders"
