"""Workstream B: spec-driven tests for the RISK surface.

Targets the "hidden disaster" class for risk control: a kill switch that fires
the wrong way, a circuit breaker that halts on calm and trades on a crash, a
margin-coverage ladder that is inverted, or a pre-trade validator that ACCEPTS
when it should REJECT. Expected behaviour is derived from intent, not the code.
"""
import copy, sys, os
from datetime import datetime, timedelta as td, timezone as tz
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
from strategy.risk import RiskController
from strategy.execution import PreTradeValidator

IST = tz(td(hours=5, minutes=30))


def _cfg(**kw):
    c = copy.deepcopy(st.CFG)
    c["MODE"] = "BACKTEST"  # disable risk-state file writes during tests
    c.update(kw)
    return c


def _rc(cfg):
    return RiskController(cfg, st.PositionTracker(), st.MarginCache(cfg),
                          st.OSM(cfg, None), None)


class TestKillSwitch:
    def _prime(self, rc, peak, current):
        rc._settling_done = True
        rc._kill_switch_delay_sec = 0.0
        rc.peak_equity = peak
        rc._start_of_day_equity = peak
        rc.current_equity = current

    def test_halts_when_drawdown_exceeds_limit(self):
        cfg = _cfg(); cfg["RISK_LIMITS"]["kill_switch_pct"] = 0.15
        rc = _rc(cfg)
        self._prime(rc, peak=100000, current=80000)  # 20% drawdown > 15%
        assert rc.check_kill_switch() is True
        assert rc.halt is True

    def test_no_halt_within_limit(self):
        cfg = _cfg(); cfg["RISK_LIMITS"]["kill_switch_pct"] = 0.15
        rc = _rc(cfg)
        self._prime(rc, peak=100000, current=95000)  # 5% drawdown < 15%
        assert rc.check_kill_switch() is False
        assert rc.halt is False

    def test_gain_never_halts(self):
        # Equity above peak is impossible-drawdown; must never trip.
        cfg = _cfg(); cfg["RISK_LIMITS"]["kill_switch_pct"] = 0.15
        rc = _rc(cfg)
        self._prime(rc, peak=100000, current=130000)
        assert rc.check_kill_switch() is False
        assert rc.halt is False


class TestCircuitBreaker:
    def test_halts_on_large_index_move(self):
        cfg = _cfg(); cfg["RISK_LIMITS"]["circuit_breaker_levels"] = [0.10, 0.15, 0.20]
        rc = _rc(cfg)
        rc.set_prev_close("NIFTY", 20000)
        assert rc.check_circuit_breaker(18000, "NIFTY") is True  # -10% move
        assert rc.halt is True

    def test_no_halt_on_small_move(self):
        cfg = _cfg(); cfg["RISK_LIMITS"]["circuit_breaker_levels"] = [0.10, 0.15, 0.20]
        rc = _rc(cfg)
        rc.set_prev_close("NIFTY", 20000)
        assert rc.check_circuit_breaker(19900, "NIFTY") is False  # -0.5% move
        assert rc.halt is False


class TestPeakEquityTracking:
    def test_peak_rises_and_holds_on_drawdown(self):
        # Equity up -> peak up; equity down -> peak holds (so drawdown is real).
        cfg = _cfg(TOTAL_CAPITAL=100000); cfg["BYPASS_SETTLING_WINDOW"] = True
        rc = _rc(cfg)
        rc.update_equity({}, cash_balance=120000)
        assert rc.current_equity == 120000
        assert rc.peak_equity >= 120000
        rc.update_equity({}, cash_balance=110000)
        assert rc.current_equity == 110000
        assert rc.peak_equity >= 120000, "peak must not fall when equity dips"


class TestMarginCoverageLadder:
    def _mc(self, clear_cash, net_margin):
        cfg = _cfg()
        mc = st.MarginCache(cfg)
        mc.update({"clear_cash": clear_cash, "net_margin_used": net_margin})
        return mc

    def test_coverage_ratio(self):
        assert self._mc(100000, 50000).get_cash_coverage() == 2.0

    def test_ladder_severity_increases_as_coverage_falls(self):
        # warn 0.55 > halt 0.50 > flatten 0.40: lower coverage = more severe.
        assert self._mc(200000, 100000).check_thresholds() == "ok"      # 2.0
        assert self._mc(53000, 100000).check_thresholds() == "warn"     # 0.53
        assert self._mc(45000, 100000).check_thresholds() == "halt"     # 0.45
        assert self._mc(30000, 100000).check_thresholds() == "flatten"  # 0.30


class _MidSession(datetime):
    @classmethod
    def now(cls, tzinfo=None):
        return datetime(2026, 6, 25, 11, 0, 0, tzinfo=tzinfo or IST)


class TestPreTradeValidator:
    def _ptv(self, cfg, ban=None):
        # Resolve the class from the LIVE strategy.execution module: an earlier
        # in-process backtest's restore_patches() purges strategy.* from
        # sys.modules, so the module-level PreTradeValidator reference can be a
        # stale pre-purge class whose method globals ignore this file's
        # datetime monkeypatch (manifests as 'outside_session' off-hours).
        import strategy.execution as ex
        mrc = _rc(cfg); mc = st.MarginCache(cfg); rl = st.RateLimiter(cfg)
        osm = st.OSM(cfg, None)
        return ex.PreTradeValidator(cfg, mrc, mc, rl, ban or [], osm), mrc, mc

    def test_rejects_when_halted(self):
        cfg = _cfg()
        ptv, mrc, _ = self._ptv(cfg)
        mrc.halt = True
        ok, reason = ptv.validate("NIFTY20000CE", qty=65)
        assert ok is False and reason == "HALT_active"

    def test_rejects_banned_symbol(self):
        cfg = _cfg()
        ptv, _, _ = self._ptv(cfg, ban=["BANNED"])
        ok, reason = ptv.validate("BANNED20000CE", qty=65)
        assert ok is False and reason == "FO_ban"

    def test_rejects_non_lot_multiple(self):
        cfg = _cfg()
        ptv, _, _ = self._ptv(cfg)
        ok, reason = ptv.validate("NIFTY20000CE", qty=10)  # NIFTY lot 65
        assert ok is False and reason.startswith("lot_")

    def test_accepts_healthy_order_in_session(self, monkeypatch):
        import strategy.execution as ex
        monkeypatch.setattr(ex, "datetime", _MidSession)
        cfg = _cfg()
        ptv, _, _ = self._ptv(cfg)
        ok, reason = ptv.validate("NIFTY20000CE", qty=65)
        assert ok is True and reason == "ok", f"unexpected reject: {reason}"

    def test_rejects_when_margin_starved(self, monkeypatch):
        import strategy.execution as ex
        monkeypatch.setattr(ex, "datetime", _MidSession)
        cfg = _cfg()
        ptv, _, mc = self._ptv(cfg)
        mc.update({"clear_cash": 20000, "net_margin_used": 100000})  # coverage 0.2 -> flatten
        ok, reason = ptv.validate("NIFTY20000CE", qty=65)
        assert ok is False and reason in ("margin_flatten", "insufficient_cash_coverage")
