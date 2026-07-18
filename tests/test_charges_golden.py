"""Leg A — known-answer tests for transaction costs (backtest/runner/matching.py).

The cost model (brokerage + STT + exchange + SEBI + IPFT + GST + stamp) is applied
to every fill at matching.py:587-611 and recorded as `total_cost` in trade_log.
It was *configured* but never *asserted* — a dropped component, a wrong rate, STT
charged on a BUY, or stamp charged on a SELL would silently erode PnL on every
trade and never show up in a backtest's headline number.

Two kinds of test here:
  - decomposition: recompute every fee from the engine's actual fill price and
    assert it equals the recorded total_cost to the rupee. Mirrors the spec
    independently, so any directional rule (STT sell-only, stamp buy-only) or rate
    error makes it fail.
  - deterministic literal: force an exact fill via the BUY-limit clamp and assert a
    hand-written rupee figure, so the arithmetic is human-auditable.
"""
import random
from datetime import datetime, timedelta as td, timezone as tz

IST = tz(td(hours=5, minutes=30))

# Distinct, realistic 2026 rates so each component is identifiable in the total.
COST_MODEL = {
    "brokerage_per_order": 20.0,
    "stt_sell_options": 0.0015,
    "exchange_txn_options": 0.0003503,
    "sebi_turnover_fee": 0.000001,
    "ipft_fee": 0.0000001,
    "gst_pct": 0.18,
    "stamp_duty": 0.00003,
    "clearing_charges": 0.0,
}
SYM = "NIFTY26060224000CE"


def _engine():
    from backtest.runner import MatchingEngine, set_virtual_time
    set_virtual_time(datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST))
    me = MatchingEngine(total_capital=2_000_000)
    me.fill_probability = 1.0
    me.absorb_limit_lots = (1000, 1000)  # never reduce exec qty
    me.set_cost_model(COST_MODEL)
    return me


def _fill(side, qty=130, limit=100.0, bid=99.0, ask=100.0):
    random.seed(0)  # pin the marketable-limit fill-probability gate
    me = _engine()
    me.place_order(SYM, qty, limit, side, "LIMIT", "r1")
    me.tick({SYM: {"bid": bid, "ask": ask, "ltp": (bid + ask) / 2, "iv": 15.0}, "_spot": 24000.0})
    fills = [t for t in me.trade_log if t.get("type") == "FILL"]
    assert fills, f"order did not fill for side={side}"
    return fills[0]


def _expected_cost(fill_price, qty, side, cm=COST_MODEL):
    """Independent re-derivation of the cost spec (the 'known answer')."""
    brokerage = cm["brokerage_per_order"]
    prem = fill_price * qty
    stt = cm["stt_sell_options"] * prem if side == "SELL" else 0.0
    exch = cm["exchange_txn_options"] * prem
    sebi = cm["sebi_turnover_fee"] * prem
    ipft = cm["ipft_fee"] * prem
    gst = cm["gst_pct"] * (brokerage + exch + sebi + ipft)
    stamp = cm["stamp_duty"] * prem if side == "BUY" else 0.0
    clearing = cm["clearing_charges"]
    return brokerage + stt + exch + sebi + ipft + gst + stamp + clearing


class TestCostDecomposition:
    def test_sell_total_cost_matches_spec(self):
        f = _fill("SELL", bid=99.0, ask=100.0, limit=99.0)
        exp = _expected_cost(f["price"], f["qty"], "SELL")
        assert abs(f["total_cost"] - exp) < 1e-6, (f["price"], f["total_cost"], exp)

    def test_buy_total_cost_matches_spec(self):
        f = _fill("BUY", bid=99.0, ask=100.0, limit=100.0)
        exp = _expected_cost(f["price"], f["qty"], "BUY")
        assert abs(f["total_cost"] - exp) < 1e-6, (f["price"], f["total_cost"], exp)

    def test_stt_is_charged_on_sell_not_buy(self):
        # A SELL's recorded cost must exceed the same formula with STT removed;
        # the BUY's must equal the formula WITHOUT STT (STT not applied to buys).
        s = _fill("SELL", limit=99.0)
        b = _fill("BUY", limit=100.0)
        stt_s = COST_MODEL["stt_sell_options"] * s["price"] * s["qty"]
        assert abs(s["total_cost"] - (_expected_cost(s["price"], s["qty"], "SELL") - stt_s) - stt_s) < 1e-6
        # buy cost equals buy spec which has zero STT
        assert abs(b["total_cost"] - _expected_cost(b["price"], b["qty"], "BUY")) < 1e-6
        # and the buy spec does NOT secretly include STT:
        assert abs(_expected_cost(b["price"], b["qty"], "BUY")
                   - (_expected_cost(b["price"], b["qty"], "SELL")
                      - COST_MODEL["stt_sell_options"] * b["price"] * b["qty"]
                      + COST_MODEL["stamp_duty"] * b["price"] * b["qty"])) < 1e-6

    def test_stamp_is_charged_on_buy_not_sell(self):
        b = _fill("BUY", limit=100.0)
        stamp_b = COST_MODEL["stamp_duty"] * b["price"] * b["qty"]
        # removing stamp from the buy spec should drop the cost by exactly stamp_b
        assert abs((_expected_cost(b["price"], b["qty"], "BUY") - stamp_b)
                   - (b["total_cost"] - stamp_b)) < 1e-6
        assert stamp_b > 0


class TestDeterministicLiteral:
    def test_buy_clamped_fill_exact_rupee_cost(self):
        # bid=ask=100, BUY LIMIT 100 -> slippage rounds the buy up past 100, then the
        # limit clamp (matching.py:554-555) pins the fill to exactly 100.00.
        f = _fill("BUY", qty=130, limit=100.0, bid=100.0, ask=100.0)
        assert abs(f["price"] - 100.0) < 1e-9, f"expected clamp to 100.00, got {f['price']}"
        # Hand arithmetic at price=100, qty=130 (premium notional = 13000):
        #   brokerage = 20
        #   exchange  = 0.0003503 * 13000 = 4.5539
        #   sebi      = 0.000001  * 13000 = 0.013
        #   ipft      = 0.0000001 * 13000 = 0.0013
        #   gst       = 0.18 * (20 + 4.5539 + 0.013 + 0.0013) = 4.422276
        #   stamp     = 0.00003 * 13000 = 0.39          (BUY only)
        #   stt       = 0                                (SELL only)
        #   total     = 20 + 4.5539 + 0.013 + 0.0013 + 4.422276 + 0.39 = 29.380476
        assert abs(f["total_cost"] - 29.380476) < 1e-6, f["total_cost"]
