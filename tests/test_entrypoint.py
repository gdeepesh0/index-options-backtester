"""Leg A — guard the LIVE/dry-run launch path (the entrypoint the deploy uses).

Why this exists: the monolith->package refactor renamed strategy.py ->
strategy/core.py. The package MUST be launched as a module (`python -m strategy.core`),
NOT as a script (`python strategy/core.py`) — running it as a script puts strategy/
on sys.path so strategy/types.py shadows the stdlib `types` module, causing a
circular-import crash (enum -> types -> strategy/types.py). This broke the EC2
dry-run deployment for days, yet ALL backtest tests passed — because they import
`strategy` under the test/backtest harness and never exercise the real entrypoint.
These tests close that gap so the launch path can't silently regress.
"""
import os
import subprocess
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _run(args):
    return subprocess.run(
        [sys.executable, *args], cwd=_ROOT,
        capture_output=True, text=True, timeout=90,
    )


def test_package_launches_as_module():
    """`python -m strategy.core --help` must import + parse args without crashing.

    This is the exact invocation the systemd unit / deploy uses (minus --help).
    A regression in the package's import graph (e.g. a new stdlib-shadowing module
    name, or a broken relative import) fails here.
    """
    p = _run(["-m", "strategy.core", "--help"])
    assert p.returncode == 0, (
        "`python -m strategy.core --help` failed — the live entrypoint is broken:\n"
        + p.stderr[-3000:]
    )
    # argparse surface the deploy depends on:
    assert "--dry-run" in p.stdout, p.stdout[-1500:]
    assert "--broker" in p.stdout, p.stdout[-1500:]


def test_core_importable_as_submodule():
    """Importing strategy.core (launcher style) must work and expose main()."""
    p = _run(["-c", "from strategy.core import main; assert callable(main); print('OK')"])
    assert p.returncode == 0 and "OK" in p.stdout, p.stderr[-3000:]
