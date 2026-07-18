"""Positive-control probe (permanent, env-gated) — the detector's detector.

A backtest harness that cannot make a KNOWN edge profit cannot be trusted to say
"no edge exists" (2026-07-02 forensic: a 97.4%-accurate lookahead cheat LOST
through this runner while making +237k at chain level). This hook lets us re-run
that control at any time without touching engine code.

Activation: EDGE_PROBE_MODE env var (unset -> this module is never imported and
the run is provably unperturbed).
  lookahead  direction from a foresight signal file EDGE_PROBE_SIGNAL
             ({"YYYY-MM-DD": "bullish"|"bearish"}, built by peeking at each
             day's realized 09:20->09:20 spot move in the dataset). Must PROFIT
             through an honest harness. Days absent -> None (flat-day filter).
  random     coin-flip per day from EDGE_PROBE_SEED. A null strategy must lose
             ~= cost drag, nothing structural.
  null       always None -> M2 never enters; the book must stay flat.

ProbeMomentum wraps the real MomentumTracker: add_candle/slope delegate (state
warmup identical), ONLY direction() is overridden. Both consumers — the M2 entry
gate (engine.py) and the momentum-reversal exit (patcher._check_cs_exits) — read
direction(), so entry and exit see one consistent world.

RNG hygiene: per-day randomness comes from a PRIVATE random.Random seeded on
(seed, date). The global RNG stream (sub-bar order, fill draws) is never touched,
so fills stay bit-identical to an unprobed run with the same seed usage.
"""
from __future__ import annotations
import json
import os
import random

from .core import get_virtual_dt

_MODES = ("lookahead", "random", "null")


class ProbeMomentum:
    def __init__(self, inner):
        self._inner = inner
        self.mode = os.environ.get("EDGE_PROBE_MODE", "").strip().lower()
        if self.mode not in _MODES:
            raise ValueError(f"EDGE_PROBE_MODE must be one of {_MODES}, got {self.mode!r}")
        self._signal: dict = {}
        if self.mode == "lookahead":
            path = os.environ.get("EDGE_PROBE_SIGNAL", "")
            if not path or not os.path.exists(path):
                raise FileNotFoundError(f"EDGE_PROBE_SIGNAL file not found: {path!r}")
            with open(path) as f:
                self._signal = json.load(f)
            bad = {v for v in self._signal.values()} - {"bullish", "bearish"}
            if bad:
                raise ValueError(f"EDGE_PROBE_SIGNAL has invalid directions: {bad}")
        self._seed = os.environ.get("EDGE_PROBE_SEED", "0")
        self._day_cache: dict = {}

    def add_candle(self, close):
        return self._inner.add_candle(close)

    def slope(self):
        return self._inner.slope()

    def direction(self):
        if self.mode == "null":
            return None
        day = get_virtual_dt().date().isoformat()
        if self.mode == "lookahead":
            return self._signal.get(day)
        if day not in self._day_cache:
            rng = random.Random(f"{self._seed}:{day}")
            self._day_cache[day] = rng.choice(("bullish", "bearish"))
        return self._day_cache[day]
