"""Run run_backtest() in a FRESH subprocess — one clean process per call.

Why this exists
---------------
Calling run_backtest() more than once in the same Python process is broken:
run_backtest_async() calls install_patches() at start and restore_patches() at
end, and restore_patches() DELETES strategy.* from sys.modules. The 2nd+
in-process run then re-imports a fresh `strategy` mid-flight and the eval loop
never runs, so it silently produces 0 trades.

This matters for parameter tuning: an Optuna objective that calls run_backtest()
runs every trial in one process, so only trial #1 is valid and the rest are
garbage. Across SEPARATE processes the runner is bit-deterministic (seeded by
BACKTEST_SEED), so isolating each call in its own process fixes the leak at zero
cost to reproducibility — and, as a bonus, makes Optuna n_jobs>1 safe (each
worker thread blocks on its own child process instead of fighting over the
global monkeypatches).

Usage (drop-in replacement for run_backtest)
--------------------------------------------
    from backtest.runner.oneshot import run_backtest_isolated as run_backtest
    metrics = run_backtest(data_file, start=..., end=..., cfg_overrides=...)

`run_backtest_isolated` takes exactly the same *args/**kwargs as run_backtest and
returns the same metrics dict. Per-call timeout (seconds) comes from the env var
BACKTEST_ISOLATED_TIMEOUT (default 3600) so the signature stays a pure passthrough.
"""
from __future__ import annotations
import json
import os
import subprocess
import sys
import tempfile

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _json_default(o):
    """Keep numpy scalars numeric; stringify anything else non-serializable."""
    try:
        import numpy as _np
        if isinstance(o, _np.generic):
            return o.item()
    except Exception:
        pass
    return str(o)


def run_backtest_isolated(*args, **kwargs):
    """Run run_backtest(*args, **kwargs) in a fresh subprocess; return its metrics dict.

    Use this instead of calling run_backtest() repeatedly in one process. Raises
    RuntimeError if the child exits non-zero or writes no result.
    """
    timeout = float(os.environ.get("BACKTEST_ISOLATED_TIMEOUT", "3600"))
    fd, out_path = tempfile.mkstemp(suffix=".json", prefix="bt_isolated_")
    os.close(fd)
    try:
        payload = json.dumps({"out_path": out_path, "args": args, "kwargs": kwargs})
        env = dict(os.environ)
        env.setdefault("PYTHONHASHSEED", "0")  # belt-and-suspenders determinism
        proc = subprocess.run(
            [sys.executable, "-m", "backtest.runner.oneshot"],
            input=payload, capture_output=True, text=True,
            timeout=timeout, cwd=_ROOT, env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"isolated backtest failed (exit {proc.returncode}).\n"
                f"--- child stderr (tail) ---\n{proc.stderr[-4000:]}"
            )
        try:
            with open(out_path) as f:
                return json.load(f)
        except (OSError, ValueError) as e:
            raise RuntimeError(
                f"isolated backtest produced no readable result ({e}).\n"
                f"--- child stderr (tail) ---\n{proc.stderr[-4000:]}"
            )
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass


def _worker():
    """Child entrypoint: read spec from stdin, run one clean backtest, write JSON."""
    spec = json.loads(sys.stdin.read())
    out_path = spec["out_path"]
    bt_args = spec.get("args", [])
    bt_kwargs = spec.get("kwargs", {})
    # Mirror the proven-good golden harness: install patches before importing the
    # runner so the strategy package is imported under the patched environment.
    from backtest.runner.patcher import install_patches
    install_patches()
    from backtest.runner import run_backtest
    result = run_backtest(*bt_args, **bt_kwargs)
    with open(out_path, "w") as f:
        json.dump(result, f, default=_json_default)


if __name__ == "__main__":
    _worker()
