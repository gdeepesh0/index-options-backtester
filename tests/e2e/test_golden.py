"""Workstream C: full-backtest GOLDEN SNAPSHOT — the Rust-port equivalence contract.

Runs a short, fully-deterministic synthetic backtest (in a FRESH subprocess — see
_golden_run.py for why) and compares the resulting metrics + every fill against a
committed golden file, with per-field tolerances. This is the artifact that proves
a future Rust runner reproduces the Python runner: after each port step, this test
must still pass within tolerance.

Determinism is across-PROCESS (seeded RNG + fixed loop order). Tolerances exist
only for floating-point (Black-Scholes via py_vollib), NOT for nondeterminism.

Regenerate intentionally:  UPDATE_GOLDEN=1 pytest tests/e2e/test_golden.py
"""
import json, os, sys, subprocess, pytest

from tests.e2e._golden_run import _ROOT

try:
    from backtest.runner.core import _HAS_PYVOLLIB
except Exception:
    _HAS_PYVOLLIB = None

GOLDEN_DIR = os.path.join(os.path.dirname(__file__), "golden")
GOLDEN_FILE = os.path.join(GOLDEN_DIR, "backtest_short.json")
HELPER = "tests.e2e._golden_run"


def _run_subprocess_backtest():
    """Run the golden backtest in a clean subprocess; return the normalized dict."""
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".json"); os.close(fd)
    env = dict(os.environ); env["PYTHONHASHSEED"] = "0"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", HELPER, path],
            cwd=_ROOT, env=env, capture_output=True, text=True, timeout=300,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"golden subprocess failed (rc={proc.returncode}):\n{proc.stderr[-2000:]}")
        with open(path) as f:
            return json.load(f)
    finally:
        os.unlink(path)


# Per-field tolerances: catch real regressions, ignore fp noise.
def _money_close(a, b):
    return abs(a - b) <= max(1.0, 1e-4 * abs(b))

def _price_close(a, b):
    return abs(a - b) <= max(0.05, 1e-4 * abs(b))

def _cost_close(a, b):
    return abs(a - b) <= max(0.5, 1e-3 * abs(b))


@pytest.fixture(scope="module")
def actual(synthetic_data):
    # synthetic_data ensures the fixtures exist on disk before the subprocess runs.
    norm = _run_subprocess_backtest()
    if os.environ.get("UPDATE_GOLDEN"):
        os.makedirs(GOLDEN_DIR, exist_ok=True)
        with open(GOLDEN_FILE, "w") as f:
            json.dump(norm, f, indent=2, default=str)
        pytest.skip(f"golden regenerated ({norm['metrics']['trade_count']} trades)")
    return norm


@pytest.fixture(scope="module")
def golden():
    if not os.path.exists(GOLDEN_FILE):
        pytest.skip("golden file missing — generate with UPDATE_GOLDEN=1")
    with open(GOLDEN_FILE) as f:
        return json.load(f)


class TestGoldenSnapshot:
    def test_pyvollib_present(self):
        # If vollib presence differs from when the golden was generated, every BS
        # price shifts and the snapshot silently re-baselines. Fail loudly instead.
        assert _HAS_PYVOLLIB is True, (
            "py_vollib not available — Black-Scholes path differs from the golden "
            "baseline; install py_vollib or regenerate the golden on this machine.")

    def test_trade_count_exact(self, actual, golden):
        assert actual["metrics"]["trade_count"] == golden["metrics"]["trade_count"]

    def test_scalar_metrics_within_tolerance(self, actual, golden):
        a, g = actual["metrics"], golden["metrics"]
        for k in ("total_pnl", "start_equity", "final_equity", "peak_equity"):
            assert _money_close(a[k], g[k]), f"{k}: {a[k]} vs golden {g[k]}"
        assert abs(a["max_drawdown"] - g["max_drawdown"]) <= 1e-6, "max_drawdown drift"

    def test_fills_match(self, actual, golden):
        at, gt = actual["trades"], golden["trades"]
        assert len(at) == len(gt), f"fill count {len(at)} != golden {len(gt)}"
        for i, (a, g) in enumerate(zip(at, gt)):
            assert a["symbol"] == g["symbol"], f"trade {i} symbol {a['symbol']} != {g['symbol']}"
            assert a["side"] == g["side"], f"trade {i} side"
            assert a["qty"] == g["qty"], f"trade {i} qty"
            assert _price_close(a["price"], g["price"]), f"trade {i} price {a['price']} vs {g['price']}"
            assert a["strategy_id"] == g["strategy_id"], f"trade {i} strategy_id"
            assert _cost_close(a["total_cost"], g["total_cost"]), f"trade {i} total_cost"

    def test_determinism_across_processes(self, synthetic_data, golden):
        # A second FRESH subprocess must reproduce the golden — this is the exact
        # property a Rust port must satisfy (same input -> same output).
        norm = _run_subprocess_backtest()
        assert norm["metrics"]["trade_count"] == golden["metrics"]["trade_count"]
        assert _money_close(norm["metrics"]["total_pnl"], golden["metrics"]["total_pnl"])
        assert len(norm["trades"]) == len(golden["trades"])
