"""POSITIVE CONTROL — can the harness detect a known edge? (Workstream C gate)

A detector that cannot flag a deliberately-injected, ~97%-accurate lookahead
cheat as PROFITABLE cannot be trusted when it says "no edge". This test runs the
FULL runner (engine/matching/margin/costs, real parquet) with the ProbeMomentum
hook (backtest/runner/probe.py) and asserts the three gate conditions:

  1. lookahead cheat -> NET PROFIT (chain-level reference: same signal, same
     data, same synthetic spreads, honest fills => +2.4 lakh ATM-long /
     +6.4k on the M2-mirror credit-spread structure, Q1-2025);
  2. random nulls -> lose no more than a small multiple of their booked costs
     (forensic RED state: nulls lost ~10x booked costs = structural fabrication);
  3. the run completes with actual round-trips (the probe really intercepts).

History: 2026-07-02 this control FAILED (cheat 0-win, -Rs 42-51k/quarter;
see docs/POSTMORTEM.md) -> all prior "no edge" verdicts withdrawn. This test exists so the detector can never silently break
again. It is RED until Workstream A (atomic group fills, unwind fix, basis
pre-checks) and B (spread recalibration) land.

Slow + needs the 7.1GB real parquet -> env-gated:
  RUN_POSITIVE_CONTROL=1 pytest tests/e2e/test_positive_control.py -x -s
Window: Jan 2025 (13 trading days) keeps a full lookahead+null cycle ~15-25 min.
"""
import json
import os
import unittest.mock

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DATA_DIR = os.environ.get("NIFTY_DATA_DIR", os.path.join(_ROOT, "historical_data"))
_SPOT = os.path.join(_DATA_DIR, "nifty_spot.csv")
_SIGNAL_BIG = os.environ.get(
    "EDGE_PROBE_SIGNAL_FILE", os.path.join(_DATA_DIR, "edge_probe_signal_big.json")
)

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSITIVE_CONTROL") != "1",
    reason="slow full-runner positive control; set RUN_POSITIVE_CONTROL=1 (needs real parquet)",
)

START, END = "2025-01-01", "2025-01-31"
# Null tolerance (calibrated 2026-07-04, gate adjudication): a coin-flip null under
# M2's ASYMMETRIC exits (TP +0.5x credit / SL -1.5x credit, breakeven ~75% WR) has
# structurally negative expectancy ~ -0.5x credit/trade even with PERFECT fills —
# same-seed punitive-vs-medium runs differed <3%, proving losses are directional.
# The fabrication signature is different: uniform seed-independent losses with
# 0-10% WR on LEG-IMBALANCED books. So the binding assertions are (a) per-instance
# leg balance and (b) a loose structural loss floor, NOT a costs-multiple.
NULL_ABS_FLOOR = 60000.0  # Rs/month; ~2x the structural coin-flip expectancy


def _probe_run(mode: str, seed: str = "0"):
    env = {
        "EDGE_PROBE_MODE": mode,
        "EDGE_PROBE_SIGNAL": _SIGNAL_BIG,
        "EDGE_PROBE_SEED": seed,
        "BACKTEST_EXPIRY_SETTLE": "1",
        "RUNNER_CHAIN_CACHE": "1",
    }
    with unittest.mock.patch.dict(os.environ, env):
        from backtest.runner.oneshot import run_backtest_isolated
        r = run_backtest_isolated(
            data_file=_SPOT, start=START, end=END, data_dir=_DATA_DIR,
            fast_mode=False,
            cfg_overrides={
                "TOTAL_CAPITAL": 1000000.0,
                "INDICES": {"NIFTY": {"modules": [2]}},
                "MODULE_2": {"iv_pct_min": 0, "max_concurrent": 3, "dte_min": 2},
                # the campaign's decision profile (edges must survive 'medium')
                "SPREAD_PROFILE": "medium",
            },
        )
    assert r is not None and not r.get("error"), f"probe run failed: {r}"
    return r


@pytest.fixture(scope="module")
def lookahead():
    if not os.path.exists(_SIGNAL_BIG):
        pytest.skip(
            "signal file missing — build a lookahead signal json "
            '({"YYYY-MM-DD": "bullish"|"bearish"} from realized spot moves) '
            "and point EDGE_PROBE_SIGNAL_FILE at it"
        )
    return _probe_run("lookahead")


@pytest.fixture(scope="module")
def nulls():
    return [_probe_run("random", seed) for seed in ("1", "2")]


def test_probe_intercepts(lookahead):
    """The hook must actually drive trades — otherwise the other tests test nothing."""
    assert (lookahead.get("trade_count") or 0) > 0, (
        "lookahead probe produced no fills — hook not intercepting (check "
        "EDGE_PROBE_MODE wiring at the engine momentum construction)")


def test_lookahead_cheat_profits(lookahead):
    net = lookahead.get("total_pnl") or 0.0
    assert net > 0, (
        f"POSITIVE CONTROL FAILED: a ~97%-accurate lookahead cheat NETS Rs {net:,.0f} "
        f"through the runner (chain-level reference is strongly positive). The harness "
        f"is fabricating losses — no 'no edge' verdict from it is valid.")


def test_random_null_books_are_leg_balanced(nulls):
    """THE fabrication signature: per-instance BUY != SELL fills (825/600 forensic).
    An honest null loses on direction; a fabricating harness loses on imbalance."""
    from collections import defaultdict
    for i, r in enumerate(nulls):
        by_sid = defaultdict(lambda: defaultdict(int))
        for t in r.get("trade_log", []):
            if t.get("type") == "FILL" and t.get("strategy_id"):
                side = "SELL" if "SELL" in str(t.get("side")) else "BUY"
                by_sid[t["strategy_id"]][side] += t.get("qty", 0)
        bad = {s: dict(v) for s, v in by_sid.items() if v.get("BUY", 0) != v.get("SELL", 0)}
        assert not bad, f"null seed {i + 1}: leg-imbalanced instances {bad}"


def test_random_null_loss_within_structural_bounds(nulls):
    for i, r in enumerate(nulls):
        net = r.get("total_pnl") or 0.0
        assert net >= -NULL_ABS_FLOOR, (
            f"null seed {i + 1}: net Rs {net:,.0f} beyond the structural coin-flip "
            f"floor (-Rs {NULL_ABS_FLOOR:,.0f}/month) — investigate before trusting.")


def test_evidence_recorded(lookahead, nulls):
    """Append gate results to the standing evidence file (audit trail)."""
    path = os.path.join(_ROOT, "scratch", "edge_probe_progress.txt")
    rows = [("lookahead", "0", lookahead)] + [("random", str(i + 1), r) for i, r in enumerate(nulls)]
    with open(path, "a") as f:
        for mode, seed, r in rows:
            f.write(json.dumps({
                "source": "test_positive_control", "mode": mode, "seed": seed,
                "start": START, "end": END,
                "net_pnl": r.get("total_pnl"), "total_cost": r.get("total_cost"),
                "fill_count": r.get("trade_count"),
            }) + "\n")
