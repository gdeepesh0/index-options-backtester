"""Regression guards for the two runner-position-lifecycle bugs that fabricated a -24% loss on a
FLAT market day (see memory: runner-position-lifecycle-bugs).

  BUG 1 — per-SYMBOL vs per-INSTANCE book mismatch let a sell-to-close clamp at the *shared*
          per-symbol net, so one instance could sell another instance's inventory (and the
          desynced leg got stranded -> stuck-to-expiry -> mis-settled).  Fix: _exit_qty_no_naked
          caps the sell-to-close at THIS instance's own long, still never exceeding the book net
          long (anti-naked).

  BUG 2 — strikes that drift OUTSIDE the data's chain band had no quote and were marked / filled /
          settled at a fabricated floor (LONG max(0.05,intrinsic); SHORT max(avg_price,intrinsic);
          MARKET-fill max(0.05,intrinsic)) -> fake P&L.  Fix: _inject_oob_position_quotes model-
          prices them (skew-extrapolated Black-Scholes from the nearest in-band IV) so marking,
          fills and expiry settlement all see a faithful price; at expiry dte->0 => intrinsic.

These are UNIT guards (no backtest) so they stay fast and pin the exact properties.
"""
import sys, os
import datetime
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


# --------------------------------------------------------------------------------------
# test doubles mirroring MatchingEngine._positions (per-symbol, netted) and
# PositionTracker.get_positions(sid="", include_closed=False) (per symbol|strategy_id).
# --------------------------------------------------------------------------------------
class FakeMatching:
    def __init__(self, positions):
        # positions: {sym: {"quantity": int, "side": "BUY"/"SELL"}}
        self._positions = positions


class FakePT:
    def __init__(self, by_strat):
        # by_strat: {strategy_id: [ {"symbol","side","qty"}, ... ]}
        self._by = by_strat

    def get_positions(self, sid="", include_closed=False):
        if not sid:
            out = []
            for v in self._by.values():
                out.extend(v)
            return out
        return self._by.get(sid, [])


# ============================== BUG 1: per-instance exit clamp ==========================
def _clamp():
    from backtest.runner.patcher import _exit_qty_no_naked
    return _exit_qty_no_naked


def test_anti_naked_engine_flat_returns_zero():
    """The catastrophic case: PT thinks the instance is long but the engine holds nothing ->
    a sell-to-close must clamp to 0 (never sell into a naked short)."""
    f = _clamp()
    matching = FakeMatching({"NIFTY24000CE": {"quantity": 0, "side": "BUY"}})
    pt = FakePT({"IC_1": [{"symbol": "NIFTY24000CE", "side": "BUY", "qty": 390}]})
    assert f(matching, "NIFTY24000CE", "BUY", 390, pt, "IC_1") == 0


def test_per_instance_cap_does_not_sell_other_instances_leg():
    """Two instances hold the SAME long wing (engine net = 780). Even if the caller passes an
    inflated qty (e.g. a group total), one instance's sell-to-close must cap at ITS OWN 390 and
    never reach into the other instance's 390."""
    f = _clamp()
    sym = "NIFTY24000CE"
    matching = FakeMatching({sym: {"quantity": 780, "side": "BUY"}})  # 390 + 390 netted
    pt = FakePT({
        "IC_170": [{"symbol": sym, "side": "BUY", "qty": 390}],
        "IC_171": [{"symbol": sym, "side": "BUY", "qty": 390}],
    })
    # per-instance: capped at this instance's own 390 (the fix) ...
    assert f(matching, sym, "BUY", 780, pt, "IC_170") == 390
    # ... whereas the legacy 4-arg path would clamp only at the book net (780) -> over-sell.
    assert f(matching, sym, "BUY", 780) == 780


def test_per_instance_each_can_close_its_own():
    """Each instance can fully close its own leg (no false stranding)."""
    f = _clamp()
    sym = "NIFTY24000CE"
    matching = FakeMatching({sym: {"quantity": 780, "side": "BUY"}})
    pt = FakePT({
        "IC_170": [{"symbol": sym, "side": "BUY", "qty": 390}],
        "IC_171": [{"symbol": sym, "side": "BUY", "qty": 390}],
    })
    assert f(matching, sym, "BUY", 390, pt, "IC_170") == 390
    assert f(matching, sym, "BUY", 390, pt, "IC_171") == 390


def test_buy_to_close_short_is_uncapped():
    """Closing a SHORT (buy-to-close) can never create a naked short -> always allowed in full,
    even when shared strikes make the per-symbol net look flat/long."""
    f = _clamp()
    sym = "NIFTY24000CE"
    matching = FakeMatching({sym: {"quantity": 0, "side": "BUY"}})
    pt = FakePT({"IC_1": [{"symbol": sym, "side": "SELL", "qty": 390}]})
    assert f(matching, sym, "SELL", 390, pt, "IC_1") == 390


def test_backward_compatible_without_pt():
    """Without pt/strat_id the clamp behaves exactly as the legacy 4-arg version (book-net cap)."""
    f = _clamp()
    sym = "NIFTY24000CE"
    matching = FakeMatching({sym: {"quantity": 200, "side": "BUY"}})
    assert f(matching, sym, "BUY", 390) == 200   # capped at engine net long
    assert f(matching, sym, "BUY", 100) == 100   # below net -> unchanged


# ============================== BUG 2: out-of-band model marking ========================
def _injector():
    from backtest.runner.core import _inject_oob_position_quotes
    return _inject_oob_position_quotes


def _chain(spot=24000.0):
    """Narrow in-band chain (spot +-1700) with a put skew (lower strike => richer IV, in %)."""
    strikes = {}
    for k in range(int(spot) - 1700, int(spot) + 1750, 50):
        otm = abs(k - spot) / spot
        strikes[str(k)] = {"CE": {"iv": 12.0 + otm * 30.0}, "PE": {"iv": 13.0 + otm * 60.0}}
    return {"NIFTY": {"strikes": strikes}}


CFG = {"INDICES": {"NIFTY": {}}, "RISK_FREE_RATE": 0.065}
TS = datetime.datetime(2026, 4, 22, 11, 0, tzinfo=IST)


def test_oob_long_put_model_priced_not_floored():
    """A far-OTM long put whose strike fell outside the band must be MODEL-priced (skew-extrapolated
    BS), not collapsed to the 0.05 floor that fabricated P&L."""
    f = _injector()
    ba = {}
    pt = FakePT({"TH_1": [{"symbol": "NIFTY21000PE", "side": "BUY", "qty": 65, "expiry": "2026-05-22"}]})
    n = f(ba, pt, _chain(), {"NIFTY": 24000.0}, 24000.0, TS, 0.15, CFG)
    assert n == 1
    q = ba[("NIFTY21000PE", "2026-05-22")]
    assert q["_model_marked"] is True
    assert q["ltp"] > 0.10, "must be a real model price, not the 0.05 floor"
    assert q["bid"] > 0 and q["ask"] > q["bid"]
    # skew extrapolation lifts the far-OTM put IV above the ~13% ATM
    assert q["iv"] > 13.0


def test_oob_otm_put_expiring_today_settles_worthless():
    """At expiry (dte->0) an OTM option collapses to intrinsic (0) -> 0.05 floor: correct
    cash-settlement, NOT a mid-session fabricated loss."""
    f = _injector()
    ba = {}
    pt = FakePT({"TH_1": [{"symbol": "NIFTY21000PE", "side": "BUY", "qty": 65, "expiry": "2026-04-22"}]})
    f(ba, pt, _chain(), {"NIFTY": 24000.0}, 24000.0, TS, 0.15, CFG)
    assert abs(ba[("NIFTY21000PE", "2026-04-22")]["ltp"] - 0.05) < 0.01


def test_oob_itm_short_put_expiring_today_settles_at_intrinsic():
    """A deep-ITM short put expiring today must settle at intrinsic (strike-spot), NOT at the
    fabricated max(avg_price,intrinsic) the old floor produced."""
    f = _injector()
    ba = {}
    pt = FakePT({"C4_1": [{"symbol": "NIFTY27000PE", "side": "SELL", "qty": 65, "expiry": "2026-04-22"}]})
    f(ba, pt, _chain(), {"NIFTY": 24000.0}, 24000.0, TS, 0.15, CFG)
    # intrinsic = 27000 - 24000 = 3000 (allow tiny residual time value at 11:00 on expiry day)
    assert abs(ba[("NIFTY27000PE", "2026-04-22")]["ltp"] - 3000.0) < 5.0


def test_in_band_position_with_real_quote_is_left_alone():
    """A position whose strike still has a real in-band quote must NOT be overwritten by a model
    quote (only out-of-band/zero-quote positions are injected)."""
    f = _injector()
    real = {"bid": 50.0, "ask": 52.0, "ltp": 51.0, "iv": 14.0}
    ba = {"NIFTY24000PE": dict(real)}
    pt = FakePT({"IC_1": [{"symbol": "NIFTY24000PE", "side": "BUY", "qty": 65, "expiry": "2026-05-22"}]})
    n = f(ba, pt, _chain(), {"NIFTY": 24000.0}, 24000.0, TS, 0.15, CFG)
    assert n == 0
    assert ba["NIFTY24000PE"] == real
    assert "_model_marked" not in ba["NIFTY24000PE"]


def test_injection_disable_switch():
    """The diagnostic kill-switch fully disables injection (for A/B against the pre-fix floor)."""
    f = _injector()
    ba = {}
    pt = FakePT({"TH_1": [{"symbol": "NIFTY21000PE", "side": "BUY", "qty": 65, "expiry": "2026-05-22"}]})
    os.environ["BACKTEST_DISABLE_OOB_INJECT"] = "1"
    try:
        assert f(ba, pt, _chain(), {"NIFTY": 24000.0}, 24000.0, TS, 0.15, CFG) == 0
        assert ba == {}
    finally:
        del os.environ["BACKTEST_DISABLE_OOB_INJECT"]
