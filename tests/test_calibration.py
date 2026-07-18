"""Leg C — calibration tests: catch MODEL bugs (correct code, wrong-vs-reality math).

These are the bug class that no logic/known-answer test can catch: the realized_vol
2.35x over-annualization passed all 400+ tests because the code did exactly what it
was written to do — the math was just wrong relative to reality. Calibration pins the
model's numbers against ground truth (a known-sigma process and the real spot/parquet).

realized_vol design (verified in two implementations):
  - backtest PricingEngine.add_bar buffers 6 one-minute closes and forms a 5-minute
    overlapping return; realized_vol() annualizes with sqrt((375/5)*252)=sqrt(75*252).
  - live strategy.models.RealizedVol.add_bar(close, prev_close) stores
    log(close/prev_close); the live caller (core.py) passes the 5-MIN-AGO close as
    prev_close, so it too forms 5-minute returns, annualized identically.
A wrong period count (375 instead of 75) inflates rv by sqrt(5)≈2.24x.
"""
import math

import numpy as np
import pandas as pd
import pytest

import backtest.runner.pricing as P
import strategy as st
from backtest.runner.core import _black_scholes_greeks, _black_scholes_price

SPOT_CSV = "backtest/upstox_data/nifty_spot.csv"
PARQUET = "backtest/upstox_data/merged.parquet"


def _gbm_minute_closes(sigma_annual, n, seed=42, s0=20000.0):
    rng = np.random.default_rng(seed)
    dt = 1.0 / (375 * 252)               # one trading minute, in years
    rets = rng.normal(0.0, sigma_annual * math.sqrt(dt), size=n)
    return s0 * np.exp(np.cumsum(rets))


class TestRealizedVolAnnualization:
    """Exact recovery: feed a process of KNOWN annual vol, get that vol back.

    This is the precise regression-pin for the 2.35x bug — a wrong period count
    would return ~0.447 (=0.20*sqrt(5)) instead of ~0.20.
    """

    def test_pricing_engine_recovers_known_sigma(self):
        closes = _gbm_minute_closes(0.20, 9000)
        pe = P.PricingEngine()
        prev = closes[0]
        for c in closes:
            pe.add_bar(float(c), float(prev)); prev = c
        rv = pe.realized_vol()
        assert 0.16 < rv < 0.25, f"expected ~0.20, got {rv:.4f} (0.447 would mean the sqrt(5) bug)"

    def test_live_realizedvol_recovers_known_sigma(self):
        closes = _gbm_minute_closes(0.20, 9000)
        rv = st.RealizedVol()
        for i in range(5, len(closes)):
            rv.add_bar(float(closes[i]), float(closes[i - 5]))  # 5-min-ago, as core.py does
        out = rv.compute()
        assert 0.16 < out < 0.25, f"expected ~0.20, got {out:.4f}"

    def test_wrong_period_count_would_be_caught(self):
        # Demonstrates the band bites: the buggy sqrt(375*252) annualization on the
        # same data lands at ~0.447, outside the [0.16, 0.25] assertion above.
        closes = _gbm_minute_closes(0.20, 9000)
        rets = [math.log(closes[i] / closes[i - 5]) for i in range(5, len(closes))]
        var = np.var(rets, ddof=1)
        buggy = math.sqrt(var) * math.sqrt(375 * 252)   # 1-min period count (the bug)
        assert buggy > 0.25, f"buggy value {buggy:.4f} should exceed the pass band"


class TestLiveBacktestAgreement:
    """The live and backtest realized-vol must agree on the same price series.

    If they diverged, a strategy tuned on the backtest would behave differently live
    (rv gates entries) — the 'backtest right, live wrong' failure mode. They share the
    5-min-return + sqrt(75*252) design, so they must match closely on identical data.
    """

    def test_live_and_backtest_rv_agree(self):
        closes = _gbm_minute_closes(0.22, 9000, seed=7)
        pe = P.PricingEngine()
        prev = closes[0]
        for c in closes:
            pe.add_bar(float(c), float(prev)); prev = c
        live = st.RealizedVol()
        for i in range(5, len(closes)):
            live.add_bar(float(closes[i]), float(closes[i - 5]))
        bt, lv = pe.realized_vol(), live.compute()
        assert abs(bt - lv) / bt < 0.02, f"live {lv:.4f} vs backtest {bt:.4f} diverge"


@pytest.mark.skipif(not __import__("os").path.exists(SPOT_CSV), reason="real spot data not present")
class TestRealizedVolVsRealSpot:
    """Calibrate against real NIFTY 1-minute spot: the engine's realized vol must track
    daily close-to-close vol (ratio ~1.0-1.1, empirically 1.09), NOT ~2.4 (the bug)."""

    @staticmethod
    def _slice(days=40):
        df = pd.read_csv(SPOT_CSV, parse_dates=["timestamp"]).tail(days * 375).reset_index(drop=True)
        return df

    def test_engine_rv_tracks_daily_close_to_close(self):
        df = self._slice()
        pe = P.PricingEngine()
        prev = df["close"].iloc[0]
        for c in df["close"].values:
            pe.add_bar(float(c), float(prev)); prev = c
        eng = pe.realized_vol()

        daily = df.assign(day=df["timestamp"].dt.date).groupby("day")["close"].last()
        daily_vol = np.diff(np.log(daily.values)).std(ddof=1) * math.sqrt(252)

        ratio = eng / daily_vol
        assert 0.7 < ratio < 1.6, (
            f"engine rv {eng:.4f} vs daily c2c {daily_vol:.4f} (ratio {ratio:.3f}); "
            "a ratio near 2.4 would indicate the over-annualization bug regressed")


# The synthetic-chain Black-Scholes greeks (backtest/runner/core.py) are used only on
# the synthetic path (real runs use the parquet's pre-baked greeks -- see
# test_data_path_boundary). Still calibrated here so the synthetic golden contract is
# faithful. Inputs: sigma is a FRACTION, T in years, q (dividend) = 0.012.
class TestBlackScholesGreeks:
    S = 20000.0
    T = 30.0 / 365.0
    R = 0.065
    SIG = 0.15

    def test_atm_call_delta_near_half(self):
        g = _black_scholes_greeks(self.S, self.S, self.T, self.R, self.SIG, "CE")
        assert 0.50 < g["delta"] < 0.60, g  # slightly >0.5 from drift; hand-calc ~0.548

    def test_put_call_delta_relationship(self):
        # delta_CE - delta_PE == exp(-qT)  (q = 0.012)
        c = _black_scholes_greeks(self.S, self.S, self.T, self.R, self.SIG, "CE")["delta"]
        p = _black_scholes_greeks(self.S, self.S, self.T, self.R, self.SIG, "PE")["delta"]
        assert abs((c - p) - math.exp(-0.012 * self.T)) < 1e-3, (c, p)

    def test_signs_vega_positive_theta_negative(self):
        for ot in ("CE", "PE"):
            g = _black_scholes_greeks(self.S, self.S, self.T, self.R, self.SIG, ot)
            assert g["vega"] > 0, (ot, g)
            assert g["theta"] < 0, (ot, g)   # long options decay

    def test_deep_itm_call_delta_to_one(self):
        g = _black_scholes_greeks(24000.0, 20000.0, self.T, self.R, self.SIG, "CE")
        assert g["delta"] > 0.95, g

    def test_deep_otm_call_delta_to_zero(self):
        g = _black_scholes_greeks(20000.0, 24000.0, self.T, self.R, self.SIG, "CE")
        assert g["delta"] < 0.05, g

    def test_vega_peaks_atm(self):
        atm = _black_scholes_greeks(self.S, self.S, self.T, self.R, self.SIG, "CE")["vega"]
        otm = _black_scholes_greeks(self.S, 24000.0, self.T, self.R, self.SIG, "CE")["vega"]
        assert atm > otm, (atm, otm)

    def test_atm_price_matches_closed_form(self):
        # ATM call ~ 0.4*S*sigma*sqrt(T) ~= 344; vollib (when present) is exact.
        px = _black_scholes_price(self.S, self.S, self.T, self.R, self.SIG, "CE")
        assert 300.0 < px < 400.0, px

    def test_price_above_intrinsic(self):
        # ITM call price must exceed intrinsic (S-K).
        px = _black_scholes_price(22000.0, 20000.0, self.T, self.R, self.SIG, "CE")
        assert px > (22000.0 - 20000.0), px


class TestIVSkewShape:
    """The synthetic IV-skew model (pricing.py:_skew_iv) must reproduce the equity
    index skew: OTM puts richer than ATM, OTM calls cheaper than ATM."""

    pe = P.PricingEngine()
    BASE = 0.15
    SPOT = 20000.0

    def test_otm_put_iv_above_atm(self):
        otm = self.pe._skew_iv(self.BASE, self.SPOT, 19000.0, "PE")  # strike < spot
        assert otm > self.BASE, otm

    def test_otm_call_iv_below_atm(self):
        otm = self.pe._skew_iv(self.BASE, self.SPOT, 21000.0, "CE")  # strike > spot
        assert otm < self.BASE, otm

    def test_atm_iv_unchanged(self):
        assert abs(self.pe._skew_iv(self.BASE, self.SPOT, self.SPOT, "PE") - self.BASE) < 1e-9

    def test_further_otm_put_richer(self):
        near = self.pe._skew_iv(self.BASE, self.SPOT, 19500.0, "PE")
        far = self.pe._skew_iv(self.BASE, self.SPOT, 18500.0, "PE")
        assert far > near > self.BASE, (near, far)


@pytest.mark.skipif(not __import__("os").path.exists(PARQUET), reason="real parquet not present")
class TestBSDeltaVsRealChain:
    """Cross-check: the engine's BS delta must agree with the real chain's delta at the
    money (delta is dimensionless, so unaffected by the parquet's greek-unit conventions)."""

    def test_atm_delta_matches_real(self):
        import datetime as dt
        from backtest.runner.pricing import OptionChainLoader
        ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
        spot_df = pd.read_csv(SPOT_CSV, parse_dates=["timestamp"])
        when = dt.datetime(2026, 6, 2, 11, 0)
        spot = float(spot_df[spot_df["timestamp"] == when]["close"].iloc[0])
        ld = OptionChainLoader(PARQUET, start_date="2026-06-01", end_date="2026-06-05")
        ld.load_day(dt.date(2026, 6, 2))
        ch = ld.get_chain(spot, when.replace(tzinfo=ist), underlying="NIFTY")
        ks = sorted(ch["strikes"], key=float)
        atm = min(ks, key=lambda k: abs(float(k) - spot))
        ce = ch["strikes"][atm]["CE"]
        eng = _black_scholes_greeks(spot, float(atm), ce["dte"], 0.065, ce["iv"] / 100.0, "CE")
        assert abs(eng["delta"] - ce["greeks"]["delta"]) < 0.10, (eng["delta"], ce["greeks"]["delta"])


class TestSyntheticSpreadVsReal:
    """Synthetic spread model (pricing.py: theo * 0.008 * vol*otm*dte*stress).

    Real near-ATM liquid NIFTY spreads measured from the parquet: median 0.91% of mid
    (p25 0.88%, p75 0.97%, n=368k, |delta| in [0.4,0.6], volume>0). The synthetic ATM
    spread must land in that real band; OTM must be wider than ATM (otm_factor)."""

    pe = P.PricingEngine()
    TS = __import__("datetime").datetime(2026, 6, 2, 12, 0,
                                         tzinfo=__import__("datetime").timezone(
                                             __import__("datetime").timedelta(hours=5, minutes=30)))

    def _spread_pct(self, leg):
        mid = (leg["ask"] + leg["bid"]) / 2.0
        return (leg["ask"] - leg["bid"]) / mid if mid > 0 else 0.0

    def _chain_atm(self, spot=20000.0):
        ch = self.pe.generate_chain(spot, self.TS, underlying="NIFTY")
        atm = min(ch["strikes"], key=lambda k: abs(float(k) - spot))
        return ch, atm

    def test_atm_spread_in_real_band(self):
        ch, atm = self._chain_atm()
        sp = self._spread_pct(ch["strikes"][atm]["CE"])
        # real median 0.0091; allow a generous band that still rejects a 10x miss.
        assert 0.004 < sp < 0.02, f"synthetic ATM spread {sp:.4f} vs real ~0.0091"

    def test_otm_spread_wider_than_atm(self):
        ch, atm = self._chain_atm(20000.0)
        ks = sorted(ch["strikes"], key=float)
        far = ks[min(len(ks) - 1, ks.index(atm) + 8)]  # ~OTM call strikes higher
        sp_atm = self._spread_pct(ch["strikes"][atm]["CE"])
        sp_otm = self._spread_pct(ch["strikes"][far]["CE"])
        assert sp_otm > sp_atm, (sp_atm, sp_otm)


class TestSpanMarginVsBroker:
    """SPAN-margin sanity vs realistic Indian broker margin (real-data-path relevant).

    For a naked index short where SPAN dominates, the engine reserves
    strike*margin_span_pct*safety = 0.15*1.3 = 19.5% of notional (strike*lot). Real
    NIFTY/BANKNIFTY SPAN+exposure is ~10-13% of notional, so the engine is ~1.5x
    CONSERVATIVE -- the safe direction (a backtest that over-reserves under-trades, so
    live can do at least as much). These pin that margin is in a realistic band and
    that hedging genuinely reduces it; a value near 1% or 100% would be a model bug.
    """

    SPAN, SPOT, SAFE = 0.15, 0.05, 1.3

    def _margin(self, positions, orders=None):
        rs = pytest.importorskip("runner_rs")
        return rs.recalculate_total_margin_rs(positions, orders or {}, {"NIFTY": 24000.0, "BANKNIFTY": 52000.0},
                                              self.SPAN, self.SPOT, self.SAFE)

    def test_nifty_naked_short_margin_pct_realistic(self):
        m = self._margin({"NIFTY26060224000CE": {"quantity": 65, "side": "SELL", "avg_price": 100.0}})
        notional = 24000.0 * 65
        pct = m / notional
        assert 0.10 < pct < 0.30, f"naked NIFTY margin {pct:.3f} of notional (engine ~0.195, real ~0.12)"

    def test_banknifty_naked_short_margin_pct_realistic(self):
        m = self._margin({"BANKNIFTY26060252000CE": {"quantity": 30, "side": "SELL", "avg_price": 200.0}})
        notional = 52000.0 * 30
        pct = m / notional
        assert 0.10 < pct < 0.30, f"naked BANKNIFTY margin {pct:.3f} of notional"

    def test_hedging_reduces_margin_materially(self):
        naked = self._margin({"NIFTY26060224000CE": {"quantity": 65, "side": "SELL", "avg_price": 100.0}})
        spread = self._margin({"NIFTY26060224000CE": {"quantity": 65, "side": "SELL", "avg_price": 100.0},
                               "NIFTY26060224100CE": {"quantity": 65, "side": "BUY", "avg_price": 50.0}})
        assert spread < naked * 0.5, f"a hedged spread should cut margin sharply: {spread} vs {naked}"
