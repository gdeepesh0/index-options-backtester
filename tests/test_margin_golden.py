"""Leg A — known-answer tests for portfolio margin (runner_rs.recalculate_total_margin_rs).

Margin is the gate on how much the backtest (and, by extension, the tuned strategy)
is allowed to trade. The full portfolio calc lives in Rust
(runner_rs/src/lib.rs:216-444); every value below is hand-computed from that formula
and verified against the compiled extension. A bug here makes the backtest reserve
too little capital (over-trading -> optimistic PnL that evaporates live) or too much
(under-trading). Cases cover: naked short, span-dominated vs width-dominated credit
spreads, zero-width, the debit branch, the CE/PE max-per-underlying SPAN benefit, and
pending-order cash blocks.

The deployed Python fallback `_compute_short_margin` is checked against the Rust value
for the one case where they compute the same thing (a single naked short).

NOTE (flagged for the checkpoint report): `MatchingEngine.recalculate_total_margin`
(matching.py:268-297) has NO Python fallback — if `runner_rs` is missing or raises, it
returns 0.0 ("unlimited margin"), which would silently make a backtest over-trade.
These tests therefore require runner_rs to be importable.
"""
import pytest

runner_rs = pytest.importorskip("runner_rs")

SPAN, SPOT, SAFE = 0.15, 0.05, 1.3
SPOT_MAP = {"NIFTY": 24000.0}


def margin(positions, orders=None):
    return runner_rs.recalculate_total_margin_rs(
        positions, orders or {}, SPOT_MAP, SPAN, SPOT, SAFE)


def short(qty, px):
    return {"quantity": qty, "side": "SELL", "avg_price": px}


def long_(qty, px):
    return {"quantity": qty, "side": "BUY", "avg_price": px}


def buy_order(sym, qty, px):
    return {"symbol": sym, "side": "BUY", "order_status": "OPEN",
            "remaining_quantity": qty, "price": px, "is_exit": False}


class TestKnownValues:
    def test_naked_short_ce(self):
        # per_unit = max(24000*0.15, 100 + 24000*0.05) = max(3600, 1300) = 3600
        # margin = 3600 * 65 = 234000 ; * safety 1.3 = 304200
        assert margin({"NIFTY26060224000CE": short(65, 100.0)}) == 304200.0

    def test_credit_spread_span_dominated(self):
        # CE 24000/24100 (width 100): spread_width*qty = 100*65 = 6500
        # span_of_short*qty*0.08 = 3600*65*0.08 = 18720 ; pair = max(6500,18720) = 18720
        # * 1.3 = 24336
        assert margin({"NIFTY26060224000CE": short(65, 100.0),
                       "NIFTY26060224100CE": long_(65, 50.0)}) == 24336.0

    def test_credit_spread_width_dominated(self):
        # CE 24000/24300 (width 300): spread_width*qty = 300*65 = 19500 > 18720
        # pair = 19500 ; * 1.3 = 25350
        assert margin({"NIFTY26060224000CE": short(65, 100.0),
                       "NIFTY26060224300CE": long_(65, 50.0)}) == 25350.0

    def test_zero_width_same_strike(self):
        # short CE 24000 + pending BUY CE 24000 (same strike): width 0, same strike ->
        # local_spot*0.05*qty*0.08 = 24000*0.05*65*0.08 = 6240 ; * 1.3 = 8112
        # (the pending BUY is fully offset by the short, so it blocks no extra cash)
        assert margin({"NIFTY26060224000CE": short(65, 100.0)},
                      {"o1": buy_order("NIFTY26060224000CE", 65, 30.0)}) == 8112.0

    def test_debit_branch(self):
        # short CE 24000@100 + long CE 23900@120 (long ITM, below short -> width 0,
        # different strike): net_premium = (120-100) = 20 ; debit_margin =
        # max(20*65, 24000*0.01*65) = max(1300, 15600) = 15600 ; * 1.3 = 20280
        assert margin({"NIFTY26060224000CE": short(65, 100.0),
                       "NIFTY26060223900CE": long_(65, 120.0)}) == 20280.0

    def test_pending_naked_buy_blocks_cash(self):
        # a pending BUY not covering any short blocks its premium: 65*50 = 3250 ; *1.3 = 4225
        assert margin({}, {"o1": buy_order("NIFTY26060224000CE", 65, 50.0)}) == 4225.0


class TestInvariants:
    def test_iron_condor_is_max_not_sum_of_wings(self):
        # CE spread margin = 18720 ; PE spread margin (23900/23800) = 18642.
        # SPAN benefit: a condor is margined as max(CE, PE) = 18720, NOT the sum.
        ic = margin({"NIFTY26060224000CE": short(65, 100.0),
                     "NIFTY26060224100CE": long_(65, 50.0),
                     "NIFTY26060223900PE": short(65, 80.0),
                     "NIFTY26060223800PE": long_(65, 40.0)})
        ce_only = margin({"NIFTY26060224000CE": short(65, 100.0),
                          "NIFTY26060224100CE": long_(65, 50.0)})
        assert ic == 24336.0
        assert ic == ce_only, "condor margin must equal the larger wing, not the sum"

    def test_spread_margin_below_naked(self):
        naked = margin({"NIFTY26060224000CE": short(65, 100.0)})
        spread = margin({"NIFTY26060224000CE": short(65, 100.0),
                         "NIFTY26060224100CE": long_(65, 50.0)})
        assert spread < naked, "hedging a short must reduce margin"


class TestPythonFallbackEquivalence:
    def test_naked_short_matches_compute_short_margin(self):
        # The deployed per-symbol fallback _compute_short_margin must agree with the
        # Rust portfolio calc for the one case they both model: a single naked short.
        from backtest.runner.matching import MatchingEngine
        me = MatchingEngine(total_capital=2_000_000)
        me.cfg = {"margin_span_pct": SPAN, "margin_spot_pct": SPOT}
        py = me._compute_short_margin("NIFTY26060224000CE", 100.0, 65,
                                      spot=24000.0, lot_size=65, cached_strike=24000.0)
        rust = margin({"NIFTY26060224000CE": short(65, 100.0)})
        assert py * SAFE == rust == 304200.0
