"""Workstream B: spec-driven, hand-computed module tests.

PHILOSOPHY (per the plan): these assert the INTENDED design of each options
strategy — derived from options theory, not from reading the current code — so
that an inverted comparison, a sign flip, a debit-vs-credit confusion, or a
wrong OTM direction makes a test FAIL and surfaces the bug. Expected strikes,
net credit, and max-loss are computed by hand on a minimal deterministic chain.

Each entry test pins only the design-stable facts (strikes chosen, sides, net
credit, spread width) and a few sizing sanity checks; it does NOT over-assert on
lot counts (a sizing detail). Config values that drive strike selection
(delta target, wing width) are pinned via overrides so the arithmetic is exact
and robust to config drift.
"""
import copy, sys, os
from datetime import datetime, timedelta as td, timezone as tz
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st

IST = tz(td(hours=5, minutes=30))
SELL, BUY = st.Side.SELL, st.Side.BUY


def _cfg(**module_overrides):
    """Deep-copy CFG and apply nested overrides like MODULE_1={'max_wing_strikes':1}."""
    c = copy.deepcopy(st.CFG)
    for k, v in module_overrides.items():
        if isinstance(v, dict) and isinstance(c.get(k), dict):
            c[k].update(v)
        else:
            c[k] = v
    return c


def _mk(cls, cfg):
    ad = st.GrowwLiveAdapter(cfg); osm = st.OSM(cfg, ad)
    pt = st.PositionTracker(); mc = st.MarginCache(cfg)
    m = cls(cfg, None, osm, pt, mc); m._rj_sink = []
    return m


def _opt(bid, ask, delta=None, vega=None, iv=None, expiry="", ts=""):
    o = {"bid": bid, "ask": ask, "ltp": (bid + ask) / 2.0, "trading_symbol": ts}
    if expiry:
        o["expiry"] = expiry
    g = {}
    if delta is not None:
        g["delta"] = delta
    if vega is not None:
        g["vega"] = vega
    if iv is not None:
        g["iv"] = iv
    if g:
        o["greeks"] = g
    return o


def _legs_by(sig, side, opt_type):
    return [l for l in sig.legs if l["side"] == side and opt_type in l["symbol"]]


def _strike_of(symbol):
    import re
    m = re.search(r"(\d+)(CE|PE)$", symbol)
    return int(m.group(1)) if m else None


def _fixed_dt(y, mo, d, hh, mm):
    """A datetime subclass whose now() is pinned (strptime inherited)."""
    class _F(datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return datetime(y, mo, d, hh, mm, tzinfo=tzinfo or IST)
    return _F


def _pin_now(monkeypatch, cls, fake):
    """Pin `datetime` inside the EXACT module namespace cls.evaluate runs in.

    We patch cls.evaluate.__globals__ (not `import ... as th`) because the e2e
    suite calls restore_patches(), which deletes & re-imports strategy.* — that
    leaves a stale module-identity skew where `import strategy.modules.x as th`
    is a *different* object than the one cls actually executes in. The function's
    __globals__ is always the live namespace, so this is skew-proof.
    """
    monkeypatch.setitem(cls.evaluate.__globals__, "datetime", fake)


# ---------------------------------------------------------------------------
# MODULE 1 — IRON CONDOR  (fully worked example)
# ---------------------------------------------------------------------------
# Spot 20000, strikes/100. With delta_short_target=0.20 and max_wing_strikes=1:
#   short CE 20200 (delta .20, bid 100) / long CE 20300 (ask 60)
#   short PE 19800 (delta .20, bid 100) / long PE 19700 (ask 60)
#   net credit = (100+100) - (60+60) = 80   width = 100
#   max loss   = (100 - 80) * 65 = 1300  (width - credit, never more than width)
def _ic_chain():
    s = {}
    ce_delta = {20100: .40, 20200: .20, 20300: .10, 20400: .05}
    pe_delta = {19900: -.40, 19800: -.20, 19700: -.10, 19600: -.05}
    for k in [19600, 19700, 19800, 19900, 20000, 20100, 20200, 20300, 20400]:
        ce = _opt(50, 52, delta=ce_delta.get(k, .5), ts=f"NIFTY{k}CE")
        pe = _opt(50, 52, delta=pe_delta.get(k, -.5), ts=f"NIFTY{k}PE")
        s[k] = {"CE": ce, "PE": pe}
    # pin the four legs' quotes
    s[20200]["CE"].update(bid=100, ask=102); s[20300]["CE"].update(bid=58, ask=60)
    s[19800]["PE"].update(bid=100, ask=102); s[19700]["PE"].update(bid=58, ask=60)
    return {"strikes": s, "_expiry": ""}


class TestM1IronCondor:
    def test_entry_strikes_credit_and_maxloss(self):
        m = _mk(st.Module1IronCondor, _cfg(MODULE_1={"max_wing_strikes": 1}))
        sig = m.evaluate("NIFTY", 20000, _ic_chain(), iv_pct=80, rv=0.10, iv_15=0.15,
                         ind_data={"VIX": 15.0})
        assert sig is not None, f"expected an IC entry, rejected: {m._rj_sink}"
        sc = _legs_by(sig, SELL, "CE")[0]; lc = _legs_by(sig, BUY, "CE")[0]
        sp = _legs_by(sig, SELL, "PE")[0]; lp = _legs_by(sig, BUY, "PE")[0]
        assert _strike_of(sc["symbol"]) == 20200 and _strike_of(lc["symbol"]) == 20300
        assert _strike_of(sp["symbol"]) == 19800 and _strike_of(lp["symbol"]) == 19700
        credit = (sc["price"] + sp["price"]) - (lc["price"] + lp["price"])
        assert abs(credit - 80.0) < 1e-6, f"net credit should be 80, got {credit}"
        assert sig._spread_width == 100
        assert sig.opportunity_score == 80
        # max loss per lot = (width - credit) * lot, bounded by width*lot
        lot = 65
        assert abs((100 - credit) * lot - 1300) < 1e-6

    def test_invariants_no_inverted_logic(self):
        m = _mk(st.Module1IronCondor, _cfg(MODULE_1={"max_wing_strikes": 1}))
        sig = m.evaluate("NIFTY", 20000, _ic_chain(), iv_pct=80, rv=0.10, iv_15=0.15,
                         ind_data={"VIX": 15.0})
        assert sig is not None
        sc = _legs_by(sig, SELL, "CE")[0]; lc = _legs_by(sig, BUY, "CE")[0]
        sp = _legs_by(sig, SELL, "PE")[0]; lp = _legs_by(sig, BUY, "PE")[0]
        spot = 20000
        # 1) credit positive — an iron condor RECEIVES premium, never pays
        credit = (sc["price"] + sp["price"]) - (lc["price"] + lp["price"])
        assert credit > 0
        # 2) shorts are NEARER the money than longs (you sell expensive, buy cheap wings)
        assert abs(_strike_of(sc["symbol"]) - spot) < abs(_strike_of(lc["symbol"]) - spot)
        assert abs(_strike_of(sp["symbol"]) - spot) < abs(_strike_of(lp["symbol"]) - spot)
        # 3) short premium > long premium on each side
        assert sc["price"] > lc["price"] and sp["price"] > lp["price"]
        # 4) call shorts above spot, put shorts below spot
        assert _strike_of(sc["symbol"]) > spot and _strike_of(sp["symbol"]) < spot
        # 5) bounded loss: width - credit must be < width (i.e. credit > 0) and >= 0
        assert 0 <= (100 - credit) < 100
        # 6) qty is a positive whole number of lots
        assert all(l["qty"] % 65 == 0 and l["qty"] >= 65 for l in sig.legs)
        assert sig.capital_required > 0

    def test_rejects_low_iv(self):
        m = _mk(st.Module1IronCondor, _cfg(MODULE_1={"max_wing_strikes": 1}))
        sig = m.evaluate("NIFTY", 20000, _ic_chain(), iv_pct=5, rv=0.10, iv_15=0.15,
                         ind_data={"VIX": 15.0})
        assert sig is None
        assert any(r == "iv_low" for _t, r, _k in m._rj_sink)

    def test_rejects_when_realized_vol_exceeds_implied(self):
        # rv >= iv: selling vol has no edge -> must decline
        m = _mk(st.Module1IronCondor, _cfg(MODULE_1={"max_wing_strikes": 1}))
        sig = m.evaluate("NIFTY", 20000, _ic_chain(), iv_pct=80, rv=0.20, iv_15=0.15,
                         ind_data={"VIX": 15.0})
        assert sig is None
        assert any(r == "rv_high" for _t, r, _k in m._rj_sink)

    def test_rejects_net_debit(self):
        # Invert the wing premiums so longs cost more than shorts -> net debit ->
        # an IC must NOT be opened (this is the credit-vs-debit disaster guard).
        ch = _ic_chain()
        ch["strikes"][20300]["CE"].update(bid=200, ask=210)  # long call now expensive
        ch["strikes"][19700]["PE"].update(bid=200, ask=210)  # long put now expensive
        m = _mk(st.Module1IronCondor, _cfg(MODULE_1={"max_wing_strikes": 1}))
        sig = m.evaluate("NIFTY", 20000, ch, iv_pct=80, rv=0.10, iv_15=0.15,
                         ind_data={"VIX": 15.0})
        assert sig is None
        assert any(r == "no_credit" for _t, r, _k in m._rj_sink)


# ---------------------------------------------------------------------------
# MODULE 2 — CREDIT SPREADS  (directional, no greeks)
# ---------------------------------------------------------------------------
# Bullish -> bull PUT spread (sell higher put, buy lower put).
# Bearish -> bear CALL spread (sell lower call, buy higher call).
# Short strike must be >=150 from ATM; spot 20000, strikes/200.
def _cs_chain():
    s = {}
    for k in [19600, 19800, 20000, 20200, 20400]:
        s[k] = {"CE": _opt(50, 52, ts=f"NIFTY{k}CE"), "PE": _opt(50, 52, ts=f"NIFTY{k}PE")}
    # bullish put spread legs: sell 19800 PE @120, buy 19600 PE @60
    s[19800]["PE"].update(bid=120, ask=122); s[19600]["PE"].update(bid=58, ask=60)
    # bearish call spread legs: sell 20200 CE @120, buy 20400 CE @60
    s[20200]["CE"].update(bid=120, ask=122); s[20400]["CE"].update(bid=58, ask=60)
    return {"strikes": s, "_expiry": ""}


class TestM2CreditSpreads:
    def test_bullish_makes_bull_put_spread(self):
        m = _mk(st.Module2CreditSpreads, _cfg(TOTAL_CAPITAL=2_000_000))
        sig = m.evaluate("NIFTY", 20000, _cs_chain(), iv_pct=80, rv=0.10, iv_atm=0.20,
                         bar_5min={"direction": "bullish"})
        assert sig is not None, f"expected a bull-put entry, rejected: {m._rj_sink}"
        short = _legs_by(sig, SELL, "PE")[0]; long = _legs_by(sig, BUY, "PE")[0]
        assert not _legs_by(sig, SELL, "CE"), "bullish must use PUTS, not calls"
        # bull put: short put strike HIGHER than long put strike
        assert _strike_of(short["symbol"]) > _strike_of(long["symbol"])
        credit = short["price"] - long["price"]
        assert abs(credit - 60.0) < 1e-6
        assert credit > 0 and short["price"] > long["price"]

    def test_bearish_makes_bear_call_spread(self):
        m = _mk(st.Module2CreditSpreads, _cfg(TOTAL_CAPITAL=2_000_000))
        sig = m.evaluate("NIFTY", 20000, _cs_chain(), iv_pct=80, rv=0.10, iv_atm=0.20,
                         bar_5min={"direction": "bearish"})
        assert sig is not None, f"expected a bear-call entry, rejected: {m._rj_sink}"
        short = _legs_by(sig, SELL, "CE")[0]; long = _legs_by(sig, BUY, "CE")[0]
        assert not _legs_by(sig, SELL, "PE"), "bearish must use CALLS, not puts"
        # bear call: short call strike LOWER than long call strike
        assert _strike_of(short["symbol"]) < _strike_of(long["symbol"])
        assert short["price"] - long["price"] > 0

    def test_rejects_no_momentum(self):
        m = _mk(st.Module2CreditSpreads, _cfg(TOTAL_CAPITAL=2_000_000))
        sig = m.evaluate("NIFTY", 20000, _cs_chain(), iv_pct=80, rv=0.10, iv_atm=0.20,
                         bar_5min={"direction": None})
        assert sig is None
        assert any(r == "no_momentum" for _t, r, _k in m._rj_sink)


# ---------------------------------------------------------------------------
# MODULE 4 — BULL PUT SPREAD
# ---------------------------------------------------------------------------
# Spot 20000, puts at/below ATM /100. delta_short_target 0.20, spread_width 2.
#   short PE 19800 (delta .20, bid 100) / long PE 19600 (ask 40, 2 strikes below)
#   credit = 60   width = 200   max loss = (200-60)*65
def _bp_chain(expiry):
    s = {}
    pe_delta = {20000: -.50, 19900: -.35, 19800: -.20, 19700: -.12, 19600: -.08, 19500: -.05}
    for k in [19500, 19600, 19700, 19800, 19900, 20000]:
        s[k] = {"CE": _opt(50, 52, ts=f"NIFTY{k}CE"),
                "PE": _opt(50, 52, delta=pe_delta[k], expiry=expiry, ts=f"NIFTY{k}PE")}
    s[19800]["PE"].update(bid=100, ask=102); s[19600]["PE"].update(bid=38, ask=40)
    return {"strikes": s, "_expiry": expiry}


class TestM4BullPutSpread:
    def test_entry_is_bull_put_with_credit(self, monkeypatch):
        _pin_now(monkeypatch, st.Module4BullPutSpread, _fixed_dt(2026, 6, 25, 11, 0))
        expiry = "2026-06-30"  # dte=5, within [3,10]
        m = _mk(st.Module4BullPutSpread, _cfg(TOTAL_CAPITAL=2_000_000))
        sig = m.evaluate("NIFTY", 20000, _bp_chain(expiry), iv_pct=80)
        assert sig is not None, f"expected a bull-put entry, rejected: {m._rj_sink}"
        short = _legs_by(sig, SELL, "PE")[0]; long = _legs_by(sig, BUY, "PE")[0]
        assert _strike_of(short["symbol"]) == 19800 and _strike_of(long["symbol"]) == 19600
        # bull put invariants
        assert _strike_of(short["symbol"]) > _strike_of(long["symbol"])
        credit = short["price"] - long["price"]
        assert abs(credit - 60.0) < 1e-6 and credit > 0
        assert short["price"] > long["price"]
        assert abs((200 - credit) * 65 - (200 - 60) * 65) < 1e-6  # bounded max loss

    def test_rejects_dte_out_of_range(self, monkeypatch):
        _pin_now(monkeypatch, st.Module4BullPutSpread, _fixed_dt(2026, 6, 25, 11, 0))
        expiry = "2026-08-05"  # dte=41, > dte_max 10
        m = _mk(st.Module4BullPutSpread, _cfg(TOTAL_CAPITAL=2_000_000))
        sig = m.evaluate("NIFTY", 20000, _bp_chain(expiry), iv_pct=80)
        assert sig is None
        assert any(r == "dte_range" for _t, r, _k in m._rj_sink)

    def test_physical_settlement_logic(self):
        # Index underlyings are cash-settled -> never blocked.
        from datetime import date
        blocked, _ = st.Module4BullPutSpread.check_physical_settlement(
            st.CFG, "NIFTY", 20000, 19500, "2026-06-25", date(2026, 6, 25), is_put=True)
        assert blocked is False
        # A stock put that is ITM near expiry -> blocked (physical delivery risk).
        blocked2, _ = st.Module4BullPutSpread.check_physical_settlement(
            st.CFG, "RELIANCE", 2500, 2400, "2026-06-25", date(2026, 6, 25), is_put=True)
        assert blocked2 is True
        # A stock put that is OTM -> not blocked.
        blocked3, _ = st.Module4BullPutSpread.check_physical_settlement(
            st.CFG, "RELIANCE", 2500, 2600, "2026-06-25", date(2026, 6, 23), is_put=True)
        assert blocked3 is False


# ---------------------------------------------------------------------------
# MODULE 5 — TAIL HEDGE  (buys deep-OTM puts when portfolio is short vega)
# ---------------------------------------------------------------------------
def _th_chain():
    expiry = "2026-07-02"  # 7 DTE from the pinned now -> within the convexity-core [2, 14] window
    s = {
        "19000": {"PE": _opt(48, 50, delta=-0.16, vega=10.0, expiry=expiry, ts="NIFTY19000PE")},
        "21000": {"CE": _opt(48, 50, delta=0.16, vega=10.0, expiry=expiry, ts="NIFTY21000CE")},
    }
    return {"strikes": s}


class TestM5TailHedge:
    def test_buys_otm_strangle(self, monkeypatch):
        # Convexity core: a STANDING long strangle (OTM put + OTM call), always-on.
        _pin_now(monkeypatch, st.Module5TailHedge, _fixed_dt(2026, 6, 25, 9, 25))  # Thursday
        m = _mk(st.Module5TailHedge, _cfg(TOTAL_CAPITAL=2_000_000))
        sig = m.evaluate("NIFTY", 20000, _th_chain(), portfolio_vega=-50.0, iv_atm=0.20)
        assert sig is not None, f"expected a tail-hedge entry, rejected: {m._rj_sink}"
        buys = [l for l in sig.legs if l["side"] == BUY]
        puts = [l for l in buys if "PE" in l["symbol"]]
        calls = [l for l in buys if "CE" in l["symbol"]]
        lot = m.cfg["INDICES"]["NIFTY"]["lot"]
        assert puts, "tail hedge must BUY a put"
        assert _strike_of(puts[0]["symbol"]) < 20000, "tail put must be OTM (below spot)"
        assert calls, "convexity core must also BUY a call (gap-up cover)"
        assert _strike_of(calls[0]["symbol"]) > 20000, "tail call must be OTM (above spot)"
        for l in puts + calls:
            assert l["price"] > 0 and l["qty"] % lot == 0 and l["qty"] >= lot

    def test_short_vega_gate_is_opt_in(self, monkeypatch):
        # The legacy "only hedge while short vega" gate is OPT-IN (require_short_vega);
        # by default the convexity core arms regardless of book vega.
        _pin_now(monkeypatch, st.Module5TailHedge, _fixed_dt(2026, 6, 25, 9, 25))  # Thursday
        m = _mk(st.Module5TailHedge,
                _cfg(TOTAL_CAPITAL=2_000_000, MODULE_5={"require_short_vega": True}))
        sig = m.evaluate("NIFTY", 20000, _th_chain(), portfolio_vega=+50.0, iv_atm=0.20)
        assert sig is None
        assert any(r == "vega_not_short" for _t, r, _k in m._rj_sink)

        m2 = _mk(st.Module5TailHedge, _cfg(TOTAL_CAPITAL=2_000_000))
        sig2 = m2.evaluate("NIFTY", 20000, _th_chain(), portfolio_vega=+50.0, iv_atm=0.20)
        assert sig2 is not None, f"default config must arm even long-vega: {m2._rj_sink}"

    def test_rejects_wrong_weekday(self, monkeypatch):
        _pin_now(monkeypatch, st.Module5TailHedge, _fixed_dt(2026, 6, 23, 9, 25))  # Tuesday
        m = _mk(st.Module5TailHedge, _cfg(TOTAL_CAPITAL=2_000_000))
        sig = m.evaluate("NIFTY", 20000, _th_chain(), portfolio_vega=-50.0, iv_atm=0.20)
        assert sig is None
        assert any(r == "wrong_day" for _t, r, _k in m._rj_sink)

    def test_roll_closes_old_hedge_and_buys_new(self, monkeypatch):
        # On the weekly rebalance, M5 must CLOSE the existing tail put and OPEN a
        # fresh one in a single signal: the old leg appears as a SELL/is_exit leg,
        # the new leg as a BUY put. A bug that forgot the close would leave a stale
        # hedge accumulating; one that forgot the buy would leave the book unhedged.
        _pin_now(monkeypatch, st.Module5TailHedge, _fixed_dt(2026, 6, 25, 9, 25))  # Thursday
        m = _mk(st.Module5TailHedge, _cfg(TOTAL_CAPITAL=2_000_000))
        old = [{"symbol": "NIFTY18000PE", "qty": 65, "side": BUY}]
        monkeypatch.setattr(m.pt, "get_positions", lambda sid=None: old if sid == "TH" else [])

        sig = m.evaluate("NIFTY", 20000, _th_chain(), portfolio_vega=-50.0, iv_atm=0.20)
        assert sig is not None, f"expected a roll signal, rejected: {m._rj_sink}"

        exits = [l for l in sig.legs if l.get("is_exit")]
        assert len(exits) == 1 and exits[0]["symbol"] == "NIFTY18000PE", exits
        assert exits[0]["side"] == SELL, "closing a long hedge must SELL it"
        assert exits[0]["qty"] == 65

        new = [l for l in sig.legs if l["side"] == BUY and not l.get("is_exit")]
        new_puts = [l for l in new if "PE" in l["symbol"]]
        assert len(new_puts) == 1, f"exactly one fresh tail put expected: {new}"
        assert _strike_of(new_puts[0]["symbol"]) < 20000, "new tail put must be OTM"

    def test_roll_closes_every_held_th_leg(self, monkeypatch):
        # Multiple stale hedge legs -> all of them must be closed, not just one.
        _pin_now(monkeypatch, st.Module5TailHedge, _fixed_dt(2026, 6, 25, 9, 25))  # Thursday
        m = _mk(st.Module5TailHedge, _cfg(TOTAL_CAPITAL=2_000_000))
        old = [{"symbol": "NIFTY18000PE", "qty": 65, "side": BUY},
               {"symbol": "NIFTY17500PE", "qty": 65, "side": BUY}]
        monkeypatch.setattr(m.pt, "get_positions", lambda sid=None: old if sid == "TH" else [])

        sig = m.evaluate("NIFTY", 20000, _th_chain(), portfolio_vega=-50.0, iv_atm=0.20)
        assert sig is not None, f"rejected: {m._rj_sink}"
        exited_syms = {l["symbol"] for l in sig.legs if l.get("is_exit")}
        assert exited_syms == {"NIFTY18000PE", "NIFTY17500PE"}


# ---------------------------------------------------------------------------
# MODULE 3 — CALENDAR SPREAD
# ---------------------------------------------------------------------------
# The entry GATE requires back_iv - front_iv >= iv_spread_min (back IV > front IV,
# "contango") -- confirmed intentional (see test_review_fixes.test_calendar_contango).
# The opportunity_score USED to use the opposite sign, (front_iv - back_iv)*1000,
# which is negative whenever the gate passes -> the score was always floored to 50
# and never discriminated weak vs strong setups. FIXED: the score now uses the same
# signed spread the gate uses (_sp = back_iv - front_iv), so steeper contango scores
# higher. Regression test: test_review_fixes.test_calendar_score_scales_with_contango.
class TestM3CalendarSpreadGate:
    def test_gate_rejects_when_back_iv_not_above_front(self):
        # front_iv > back_iv -> _sp negative -> spread_low rejection (gate intent).
        m = _mk(st.Module3CalendarSpreads, _cfg())
        sig = m.evaluate("NIFTY", 20000, {"strikes": {20000: {"CE": _opt(100, 102)}}},
                         iv_pct=80, front_iv=0.22, back_iv=0.18,
                         expiry_dates=["2026-06-26", "2026-07-31"])
        assert sig is None
        assert any(r == "spread_low" for _t, r, _k in m._rj_sink), \
            "current gate requires back_iv>front_iv; see DESIGN-AMBIGUITY FLAG"
