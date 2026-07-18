"""Load-once in-process tuning harness.

Runs many backtests in ONE process, reusing decoded option-chain data across
trials so each trial skips the ~13s/trial parquet decode (~3x faster tuning than a
fresh subprocess per trial). Two enablers:

  1. The in-process backtest leak (restore_patches deletes strategy.* -> the 2nd
     in-process run yields 0 trades) is neutralized by PRESERVING strategy.* across
     restore_patches. The leak is *purely* that deletion: with strategy.* kept,
     repeated in-process run_backtest() calls are bit-identical (verified).
  2. RUNNER_CHAIN_CACHE makes OptionChainLoader cache decoded batches at module
     level, so trial 2+ reuse trial 1's Arrow data instead of re-reading parquet.

Usage in an Optuna objective:

    from backtest.runner.tuning import TuningSession
    sess = TuningSession()                 # patches once, enables the chain cache
    def objective(trial):
        ovr = {...}
        m = sess.run_trial(
            data_file=NIFTY_CSV, spot_files={"BANKNIFTY": BNF_CSV}, data_dir=DATA_DIR,
            start=START, end=END, fast_mode=True, cfg_overrides=ovr,
        )
        return m["total_pnl"]

Single-process only (Optuna n_jobs=1). For process-parallel tuning, give each
worker process its own TuningSession. Patches stay installed for the session's
lifetime, so don't interleave sess.run_trial() with unrelated real-time code in the
same process. Results are identical to backtest.runner.oneshot.run_backtest_isolated
(the fresh-subprocess path); this just amortizes the data decode across trials.
"""
import os
import sys


class TuningSession:
    def __init__(self, chain_cache: bool = True):
        if chain_cache:
            os.environ["RUNNER_CHAIN_CACHE"] = "1"
        # Patch BEFORE importing strategy so the strategy modules bind the virtual
        # clock (importing strategy first leaves it on real datetime -> 0 trades).
        from backtest.runner.patcher import install_patches
        install_patches()
        import backtest.runner.engine as _engine
        self._engine = _engine
        # Preserve strategy.* across restore_patches so repeated in-process runs work.
        if not getattr(_engine, "_tuning_restore_wrapped", False):
            _orig_restore = _engine.restore_patches
            def _restore_protect():
                saved = {k: v for k, v in sys.modules.items()
                         if k == "strategy" or k.startswith("strategy.")}
                _orig_restore()
                sys.modules.update(saved)
            _engine.restore_patches = _restore_protect
            _engine._tuning_restore_wrapped = True
        from backtest.runner import run_backtest
        self._run_backtest = run_backtest

    def run_trial(self, **kwargs) -> dict:
        """Run one backtest in-process, reusing cached chain data. Returns metrics."""
        return self._run_backtest(**kwargs)

    @staticmethod
    def clear_cache():
        """Drop the cached batches (call between studies / to free memory)."""
        from backtest.runner.pricing import clear_chain_cache
        clear_chain_cache()
