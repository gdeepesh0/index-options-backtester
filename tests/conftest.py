"""Repo-wide test config.

Tests are the sanctioned synthetic realm: unit/golden/e2e suites intentionally run
on generated fixtures (or no chains at all), so they opt in to synthetic BS chains.
REAL runs (oneshot/tuner/baseline) do NOT set this env var — a missing parquet is a
hard RuntimeError there (A4: the silent fallback fabricated confident fake results).
"""
import os

os.environ.setdefault("BACKTEST_ALLOW_SYNTHETIC_CHAINS", "1")
