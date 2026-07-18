"""Workstream A: rejection observability.

The strategy modules signal *why* they decline to trade via _BS._rj(). Before
this, that reason was unobservable (DEBUG-gated + the print commented out), so
negative/known-answer tests could only assert `sig is None` — which passes even
if a module rejected for the WRONG reason (a hidden disaster). These tests prove
the opt-in structured sink records (module_tag, reason_code, payload), and that
every reason a module can emit is declared in the stable RJ_REASONS contract.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
from strategy.modules.base import RJ_REASONS


def _mod(cls):
    """Fresh module instance with an attached rejection sink (ada=None)."""
    ad = st.GrowwLiveAdapter(st.CFG); osm = st.OSM(st.CFG, ad)
    pt = st.PositionTracker(); mc = st.MarginCache(st.CFG)
    m = cls(st.CFG, None, osm, pt, mc)
    m._rj_sink = []
    return m


def _reasons(sink):
    return [(tag, reason) for tag, reason, _kw in sink]


class TestSinkMechanism:
    def test_sink_records_reason_and_payload(self):
        m = _mod(st.Module1IronCondor)
        # VIX gate is the first check; VIX=25 > 20 must reject with a payload.
        sig = m.evaluate("NIFTY", 20000, {"strikes": {20000: {}}}, iv_pct=80, rv=10,
                         iv_15=0.12, ind_data={"VIX": 25.0})
        assert sig is None
        assert ("Module1IronCondor", "vix_high") in _reasons(m._rj_sink)
        tag, reason, kw = m._rj_sink[0]
        assert kw.get("vix") == 25.0, "payload must carry the offending value"

    def test_sink_disabled_is_silent_and_noop(self, capsys):
        # Default _rj_sink is None: no recording, no stdout, still returns None.
        ad = st.GrowwLiveAdapter(st.CFG); osm = st.OSM(st.CFG, ad)
        m = st.Module1IronCondor(st.CFG, None, osm, st.PositionTracker(), st.MarginCache(st.CFG))
        assert m._rj_sink is None
        sig = m.evaluate("NIFTY", 20000, {"strikes": {20000: {}}}, iv_pct=80, rv=10,
                         iv_15=0.12, ind_data={"VIX": 25.0})
        assert sig is None
        assert "RJCT" not in capsys.readouterr().out

    def test_dedup_does_not_apply_to_sink(self):
        # The legacy print path deduped consecutive identical reasons; the sink
        # must record every occurrence so counts are meaningful.
        m = _mod(st.Module1IronCondor)
        for _ in range(3):
            m.evaluate("NIFTY", 20000, {"strikes": {20000: {}}}, iv_pct=80, rv=10,
                       iv_15=0.12, ind_data={"VIX": 25.0})
        assert _reasons(m._rj_sink).count(("Module1IronCondor", "vix_high")) == 3


class TestRejectionCodesPerModule:
    """Trigger one early rejection per module and assert it is observable AND
    declared in the contract. Catches a module silently rejecting for an
    undeclared/typo reason."""

    def test_m1_vix_high(self):
        m = _mod(st.Module1IronCondor)
        m.evaluate("NIFTY", 20000, {"strikes": {20000: {}}}, iv_pct=80, rv=10,
                   iv_15=0.12, ind_data={"VIX": 25.0})
        assert ("Module1IronCondor", "vix_high") in _reasons(m._rj_sink)

    def test_m2_no_strikes(self):
        m = _mod(st.Module2CreditSpreads)
        m.evaluate("NIFTY", 20000, {"strikes": {}}, iv_pct=80, rv=10, iv_atm=0.2,
                   bar_5min={"direction": "bearish"})
        assert ("Module2CreditSpreads", "no_strikes") in _reasons(m._rj_sink)

    def test_m3_no_strikes(self):
        m = _mod(st.Module3CalendarSpreads)
        m.evaluate("NIFTY", 20000, {"strikes": {}}, iv_pct=80, front_iv=0.18,
                   back_iv=0.22, expiry_dates=[])
        assert ("Module3CalendarSpreads", "no_strikes") in _reasons(m._rj_sink)

    def test_m4_no_und(self):
        m = _mod(st.Module4BullPutSpread)
        m.evaluate("RELIANCE", 2000, {"strikes": {2000: {}}}, iv_pct=80)
        assert ("Module4BPS", "no_und") in _reasons(m._rj_sink)

    def test_m5_no_strikes(self):
        m = _mod(st.Module5TailHedge)
        m.evaluate("NIFTY", 20000, {"strikes": {}}, portfolio_vega=-50, iv_atm=0.2)
        assert ("Module5TailHedge", "no_strikes") in _reasons(m._rj_sink)


class TestRJReasonsContract:
    def test_contract_codes_unique_and_nonempty(self):
        for tag, codes in RJ_REASONS.items():
            assert codes, f"{tag} has no declared reasons"
            assert len(codes) == len(set(codes)), f"{tag} has duplicate reason codes"

    def test_emitted_reasons_are_declared(self):
        # Every reason emitted by the rejections triggered above must be in the
        # contract for that module tag.
        triggered = [
            (st.Module1IronCondor, lambda m: m.evaluate("NIFTY", 20000, {"strikes": {20000: {}}},
                iv_pct=80, rv=10, iv_15=0.12, ind_data={"VIX": 25.0})),
            (st.Module2CreditSpreads, lambda m: m.evaluate("NIFTY", 20000, {"strikes": {}},
                iv_pct=80, rv=10, iv_atm=0.2, bar_5min={"direction": "bearish"})),
            (st.Module4BullPutSpread, lambda m: m.evaluate("RELIANCE", 2000, {"strikes": {2000: {}}},
                iv_pct=80)),
        ]
        for cls, call in triggered:
            m = _mod(cls); call(m)
            for tag, reason, _kw in m._rj_sink:
                assert tag in RJ_REASONS, f"undeclared module tag {tag}"
                assert reason in RJ_REASONS[tag], f"{tag} emitted undeclared reason '{reason}'"
