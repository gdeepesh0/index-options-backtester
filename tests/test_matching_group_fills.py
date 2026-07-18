"""A1 — atomic group fills in the MatchingEngine.

The 2026-07-02 forensic showed per-leg independent RNG fills systematically
underfilling the SELL leg of multi-leg entries (825 long / 600 short) — the loss
fabrication core. Co-open orders sharing a group_id must now fill ALL-OR-NONE per
tick with ONE RNG draw at min(leg fill probs); ungrouped orders keep the legacy
path bit-identically (pinned separately by tests/test_partial_fill_golden.py).
"""
import random
from datetime import datetime, timedelta as td, timezone as tz

IST = tz(td(hours=5, minutes=30))
LOT = 65
SYM_A = "NIFTY26060224000CE"
SYM_B = "NIFTY26060224100CE"
BA = {
    SYM_A: {"bid": 99.0, "ask": 100.0, "ltp": 99.5, "iv": 15.0},
    SYM_B: {"bid": 49.0, "ask": 50.0, "ltp": 49.5, "iv": 15.0},
    "_spot": 24000.0,
}


def _engine(fill_probability=0.9):
    from backtest.runner import MatchingEngine, set_virtual_time
    set_virtual_time(datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST))
    me = MatchingEngine(total_capital=10_000_000)
    me.fill_probability = fill_probability
    me.set_cost_model({"brokerage_per_order": 20})
    return me


def _place_group(me, gid, legs):
    """legs: list of (sym, qty, price, side, otype[, validity])."""
    oids = []
    for i, leg in enumerate(legs):
        sym, qty, price, side, otype = leg[:5]
        validity = leg[5] if len(leg) > 5 else "DAY"
        r = me.place_order(sym, qty, price, side, otype, f"{gid}_r{i}", validity=validity)
        oid = r["groww_order_id"]
        me._oid_group[oid] = gid
        oids.append(oid)
    return oids


def _filled(me, oid):
    return me._orders[oid]["filled_quantity"]


def test_group_all_or_none_every_tick_over_seeds():
    """Both legs' cumulative fills must be EQUAL after every tick, across seeds.
    One leg is marketable (high prob), the other resting (low prob) — under the
    old per-leg draws they desynchronized almost immediately."""
    for seed in range(50):
        random.seed(seed)
        me = _engine()
        # BUY at ask -> marketable (0.95); SELL at ask -> executable but resting
        oids = _place_group(me, f"G{seed}", [
            (SYM_A, 2 * LOT, 100.0, "BUY", "LIMIT"),
            (SYM_B, 2 * LOT, 50.0, "SELL", "LIMIT"),
        ])
        for _ in range(60):
            me.tick(dict(BA))
            assert _filled(me, oids[0]) == _filled(me, oids[1]), (
                f"seed {seed}: leg imbalance {_filled(me, oids[0])} vs {_filled(me, oids[1])}")
            if all(me._orders[o]["order_status"] == "FILLED" for o in oids):
                break


def test_group_market_orders_fill_first_tick_whole():
    random.seed(1)
    me = _engine()
    oids = _place_group(me, "GM", [
        (SYM_A, 2 * LOT, 0, "BUY", "MARKET"),
        (SYM_B, 2 * LOT, 0, "SELL", "MARKET"),
    ])
    me.tick(dict(BA))
    for o in oids:
        assert me._orders[o]["order_status"] == "FILLED"
        assert _filled(me, o) == 2 * LOT


def test_group_gate_uses_min_leg_probability():
    """Single-tick group fill frequency ~= min(leg probs), not the product
    (independent draws) nor the max. Marketable leg ~0.95; resting leg
    0.9*0.5*0.6=0.27 -> group should fill ~27% of first ticks (product would
    be ~26%... distinguish vs per-leg: assert legs NEVER split)."""
    fills = 0
    n = 400
    for seed in range(n):
        random.seed(1000 + seed)
        me = _engine()
        oids = _place_group(me, "GP", [
            (SYM_A, LOT, 100.0, "BUY", "LIMIT"),   # marketable 0.95
            (SYM_B, LOT, 50.0, "SELL", "LIMIT"),   # resting ~0.27
        ])
        me.tick(dict(BA))
        f0, f1 = _filled(me, oids[0]), _filled(me, oids[1])
        assert f0 == f1, "split fill inside a group"
        if f0 == LOT:
            fills += 1
    rate = fills / n
    assert 0.15 < rate < 0.40, f"group fill rate {rate:.2f} not ~min-prob (0.27)"


def test_grouped_ioc_cancels_together_when_one_leg_unexecutable():
    random.seed(2)
    me = _engine()
    oids = _place_group(me, "GI", [
        (SYM_A, LOT, 100.0, "BUY", "LIMIT", "IOC"),
        (SYM_B, LOT, 200.0, "SELL", "LIMIT", "IOC"),  # limit far above ask -> not executable
    ])
    me.tick(dict(BA))
    for o in oids:
        assert me._orders[o]["order_status"] == "CANCELLED", "IOC group must cancel together"
    assert _filled(me, oids[0]) == 0, "no leg may fill when a sibling is unexecutable"


def test_group_large_orders_shrink_identically():
    """Over the absorb floor (20 lots), both legs take the SAME shared queue
    fraction per tick — balance preserved even on partial group fills."""
    for seed in range(20):
        random.seed(3000 + seed)
        me = _engine()
        qty = 25 * LOT  # over the 20-lot absorb floor, under the 1800 freeze limit
        oids = _place_group(me, "GL", [
            (SYM_A, qty, 100.0, "BUY", "LIMIT"),
            (SYM_B, qty, 50.0, "SELL", "LIMIT"),
        ])
        for _ in range(300):
            me.tick(dict(BA))
            f0, f1 = _filled(me, oids[0]), _filled(me, oids[1])
            assert f0 == f1, f"seed {seed}: large-order legs diverged {f0} vs {f1}"
            assert f0 % LOT == 0
            if f0 >= qty:
                break


def test_ungrouped_orders_never_enter_group_machinery():
    random.seed(4)
    me = _engine()
    me.place_order(SYM_A, 2 * LOT, 100.0, "BUY", "LIMIT", "u1")
    for _ in range(20):
        me.tick(dict(BA))
    assert me._group_decisions == {}, "ungrouped order must use the legacy path"


def test_group_id_recovered_from_osm_side_channel():
    import builtins

    class _OE:
        group_id = "GX"
        is_exit = False
        expiry = "2026-06-02"

    class _OSM:
        def get(self, rid):
            return _OE() if rid == "gx_r0" else None

    old = getattr(builtins, "_osm_ref", None)
    builtins._osm_ref = _OSM()
    try:
        me = _engine()
        r = me.place_order(SYM_A, LOT, 100.0, "BUY", "LIMIT", "gx_r0")
        assert me._oid_group.get(r["groww_order_id"]) == "GX"
    finally:
        if old is None:
            delattr(builtins, "_osm_ref")
        else:
            builtins._osm_ref = old
