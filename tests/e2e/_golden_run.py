"""Subprocess helper: run ONE deterministic golden backtest in a FRESH process.

Why a subprocess? Repeated in-process run_backtest() calls are broken:
run_backtest_async() calls install_patches() at start and restore_patches() at
end, and restore_patches() DELETES strategy.* from sys.modules. The 2nd+
in-process run then re-imports a fresh strategy mid-process and yields 0 trades
(see PHASE1_FINDINGS — also why Optuna must use a fresh process per trial). By
running here in our own process, the golden backtest is always a clean first run.
This is also exactly the across-process reproducibility a Rust port must match.

Usage:  python -m tests.e2e._golden_run <out.json>
"""
import sys, os, json

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
NIFTY_SPOT = os.path.join(FIXTURES_DIR, "nifty_spot.csv")
BNF_SPOT = os.path.join(FIXTURES_DIR, "bnf_spot.csv")
START, END = "2026-06-01", "2026-06-09"  # short window -> fast, deterministic

# Same overrides the e2e suite uses to make all modules fire, + a pinned seed.
CFG_OVERRIDES = {
    "TOTAL_CAPITAL": 1000000.0,
    "BACKTEST_SEED": 42,
    "BACKTEST_LOG_FILENAME": "golden.log",
    "MODULE_1": {"iv_pct_min": 0, "max_risk_pct": 0.06, "dte_weekly": [1, 7], "max_wing_strikes": 1},
    "MODULE_2": {"iv_pct_min": 0, "dte_min": 2, "momentum_slope_min": 0.0001},
    "MODULE_4": {"iv_pct_min": 0, "max_risk_pct": 0.05, "dte_min": 2, "cooldown_sec": 60,
                 "total_cap_lock_max": 0.80, "max_concurrent": 4},
    "INDICES": {
        "NIFTY": {"modules": [1, 2, 3, 4, 5], "enabled": True, "lot": 75, "expiry_rule": "WEEKLY", "freeze_quantity": 1800},
    },
}


def _normalize(result):
    """Stable, comparable view of a backtest result: scalar metrics + fills."""
    m = {}
    for k in ("total_pnl", "max_drawdown", "start_equity", "final_equity", "peak_equity"):
        m[k] = round(float(result[k]), 6)
    m["trade_count"] = int(result["trade_count"])
    trades = []
    for t in result.get("trades", []):
        if t.get("type") != "FILL":
            continue
        trades.append({
            "symbol": t.get("symbol", ""),
            "side": str(t.get("side", "")),
            "qty": int(t.get("qty", 0)),
            "price": round(float(t.get("price", 0)), 4),
            "strategy_id": t.get("strategy_id", ""),
            "total_cost": round(float(t.get("total_cost", 0)), 4),
        })
    return {"metrics": m, "trades": trades}


def run_once():
    from backtest.runner.patcher import install_patches
    install_patches()
    from backtest.runner import run_backtest
    result = run_backtest(
        data_file=NIFTY_SPOT, spot_files={"BANKNIFTY": BNF_SPOT}, data_dir=FIXTURES_DIR,
        start=START, end=END, fast_mode=True, cfg_overrides=CFG_OVERRIDES,
    )
    return _normalize(result)


if __name__ == "__main__":
    out_path = sys.argv[1]
    norm = run_once()
    with open(out_path, "w") as f:
        json.dump(norm, f, indent=2, default=str)
