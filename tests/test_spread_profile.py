"""Workstream B — SPREAD_PROFILE recalibration (backtest/runner/pricing.py).

The parquet's baked spreads (0.8%-base preprocess model) are 3-10x wider than the
real NIFTY weekly book; profiles recompute bid/ask around close(=mid) at the
_get_sym_map choke point. 'punitive' (default) must leave rows byte-untouched.
"""
import sys

import pytest

from backtest.runner.pricing import OptionChainLoader


class _Loader:
    SPREAD_PROFILES = OptionChainLoader.SPREAD_PROFILES
    _spread_profile_name = OptionChainLoader._spread_profile_name
    _apply_spread_profile = OptionChainLoader._apply_spread_profile


def _row(mid=150.0, delta=0.5, iv=15.0, bid=None, ask=None):
    # baked spreads ~0.8% of mid (the punitive preprocess model)
    w = mid * 0.008
    return {"close": mid, "ltp": mid, "delta": delta, "iv": iv,
            "bid": bid if bid is not None else round(mid - w / 2, 2),
            "ask": ask if ask is not None else round(mid + w / 2, 2)}


TS = "2025-01-02 10:30:00"


def _apply(monkeypatch, profile, rows, ts=TS):
    # resolve `strategy` at CALL time — exactly how _spread_profile_cfg() does —
    # so a suite-order module swap can't make us mutate a stale CFG object
    st_now = sys.modules.get("strategy") or __import__("strategy")
    monkeypatch.setitem(st_now.CFG, "SPREAD_PROFILE", profile)
    return _Loader()._apply_spread_profile(rows, ts)


def test_punitive_leaves_rows_untouched(monkeypatch):
    r = _row()
    before = dict(r)
    _apply(monkeypatch, "punitive", {"S1": r})
    assert r == before


def test_medium_atm_width(monkeypatch):
    r = _row(mid=150.0, delta=0.5, iv=15.0)
    _apply(monkeypatch, "medium", {"S1": r})
    # base 0.4%, wingness 0, no vol stress -> spread = 0.60 around 150
    assert r["bid"] == 149.70 and r["ask"] == 150.30


def test_realistic_atm_is_tick_scale(monkeypatch):
    r = _row(mid=150.0, delta=0.5, iv=15.0)
    _apply(monkeypatch, "realistic", {"S1": r})
    spread = round(r["ask"] - r["bid"], 2)
    assert 0.05 <= spread <= 0.30, f"ATM realistic spread {spread} not at real-book scale"


def test_override_is_narrower_than_baked(monkeypatch):
    r = _row(mid=100.0, delta=0.5, iv=15.0)
    baked = r["ask"] - r["bid"]  # ~0.8
    _apply(monkeypatch, "medium", {"S1": r})
    assert (r["ask"] - r["bid"]) < baked


def test_wings_wider_in_pct_but_floored(monkeypatch):
    atm = _row(mid=150.0, delta=0.5, iv=15.0)
    wing = _row(mid=150.0, delta=0.05, iv=15.0)
    tiny_wing = _row(mid=2.0, delta=0.03, iv=15.0)
    _apply(monkeypatch, "medium", {"a": atm, "w": wing, "t": tiny_wing})
    assert (wing["ask"] - wing["bid"]) > (atm["ask"] - atm["bid"])
    assert tiny_wing["bid"] >= 0.05 and tiny_wing["ask"] > tiny_wing["bid"]


def test_vol_stress_widens(monkeypatch):
    calm = _row(mid=150.0, delta=0.5, iv=15.0)
    hot = _row(mid=150.0, delta=0.5, iv=50.0)
    _apply(monkeypatch, "medium", {"c": calm, "h": hot})
    assert (hot["ask"] - hot["bid"]) > (calm["ask"] - calm["bid"])


def test_open_window_stress(monkeypatch):
    r1 = _row(mid=150.0, delta=0.5, iv=15.0)
    r2 = _row(mid=150.0, delta=0.5, iv=15.0)
    _apply(monkeypatch, "medium", {"r": r1}, ts="2025-01-02 09:16:00")
    _apply(monkeypatch, "medium", {"r": r2}, ts="2025-01-02 10:30:00")
    assert (r1["ask"] - r1["bid"]) > (r2["ask"] - r2["bid"])


def test_sub_tick_premiums_skipped(monkeypatch):
    r = _row(mid=0.05, delta=0.02, iv=15.0, bid=0.05, ask=0.10)
    _apply(monkeypatch, "medium", {"r": r})
    assert r["bid"] == 0.05 and r["ask"] == 0.10
