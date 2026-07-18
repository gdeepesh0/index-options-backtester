"""Leg C — the synthetic-vs-real DATA PATH BOUNDARY (so tuning isn't biased).

This is the deliverable that tells us which model calibrations matter for real-data
tuning. The engine has two chain sources (engine.py:838-841):

  REAL path (merged.parquet present):  chain = OptionChainLoader.get_chain(...)
  SYNTHETIC path (no parquet):         chain = pricing.generate_chain(...)

On the REAL path, the option chain — bid, ask, IV, the four greeks, and dte — comes
straight from the parquet. pricing.py's synthetic models are NOT called:
  - generate_chain / generate_chain_for_expiry (synthetic strikes/quotes)  -> skipped
  - the IV-skew model (pricing.py:96-105)                                   -> skipped
  - the Black-Scholes greeks                                                -> skipped
  - the rv*1.25 synthetic base IV (pricing.py:227,318)                      -> skipped
atm_iv is taken from the REAL chain's ATM IV (engine.py:856-873); rv*1.25 is only a
fallback used when chain IV is absent.

CONSEQUENCE for tuning (run on real data): the model parameters that actually affect
results are (1) realized_vol from spot [calibrated: test_calibration.py], (2) the
MatchingEngine slippage/impact applied to the real bid/ask at fill time, and (3) the
SPAN margin. The synthetic spread/skew/greeks models only affect synthetic/golden
runs, so they cannot bias real-data tuning.

These tests pin the boundary: a real chain must deliver real, finite IV + greeks, so
a future refactor can't silently route real-data backtests through synthetic models.
"""
import datetime as dt
import math
import os

import pytest

from backtest.runner.pricing import OptionChainLoader

PARQUET = "backtest/upstox_data/merged.parquet"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DAY = dt.date(2026, 6, 2)
TS = dt.datetime(2026, 6, 2, 11, 0, tzinfo=IST)

pytestmark = pytest.mark.skipif(not os.path.exists(PARQUET), reason="real parquet not present")


@pytest.fixture(scope="module")
def real_chain():
    ld = OptionChainLoader(PARQUET, start_date="2026-06-01", end_date="2026-06-05")
    assert ld.is_active, "loader inactive for a date range the parquet covers"
    ld.load_day(DAY)
    ch = ld.get_chain(0, TS, underlying="NIFTY")
    assert ch and ch.get("strikes"), "real chain failed to load"
    return ch


def test_real_chain_delivers_real_iv_and_all_greeks(real_chain):
    # Every leg must carry IV and all four greeks (delta/gamma/theta/vega), finite.
    checked = 0
    for k, sd in real_chain["strikes"].items():
        for ot in ("CE", "PE"):
            leg = sd.get(ot)
            if not leg:
                continue
            g = leg.get("greeks", {})
            for key in ("delta", "gamma", "theta", "vega"):
                assert key in g and math.isfinite(g[key]), (k, ot, g)
            assert leg.get("iv", 0) > 0 and math.isfinite(leg["iv"]), (k, ot, leg.get("iv"))
            checked += 1
    assert checked > 50, f"expected a populated chain, only {checked} legs"


def test_atm_greeks_are_physically_sane(real_chain):
    # Find the ATM call (delta closest to 0.5) from the REAL greeks and sanity-check
    # the textbook signs/ranges. This both validates the real data and would catch a
    # greeks pipeline that mangled signs.
    best, best_d = None, 1e9
    for k, sd in real_chain["strikes"].items():
        ce = sd.get("CE")
        if not ce:
            continue
        d = ce.get("greeks", {}).get("delta")
        if d is None:
            continue
        if abs(d - 0.5) < best_d:
            best, best_d = (k, ce), abs(d - 0.5)
    assert best is not None, "no CE with delta found"
    k, ce = best
    g = ce["greeks"]
    assert 0.3 < g["delta"] < 0.7, f"ATM call delta off: {g['delta']}"
    assert g["theta"] < 0, f"long option theta must be negative: {g['theta']}"
    assert g["vega"] > 0, f"vega must be positive: {g['vega']}"
    assert g["gamma"] > 0, f"gamma must be positive: {g['gamma']}"
    # ATM IV should be a sane equity-index level (stored in percentage points).
    assert 4.0 < ce["iv"] < 60.0, f"ATM IV implausible: {ce['iv']}"
