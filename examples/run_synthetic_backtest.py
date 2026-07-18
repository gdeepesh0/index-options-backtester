"""Clone-and-see-it-work demo: a full backtest on generated synthetic data.

No real market data, credentials, or network access required. This generates
~3 months of deterministic synthetic NIFTY/BANKNIFTY spot + option-chain data
(the same generator the e2e test suite uses), then runs the full engine —
matching, SPAN margin (Rust), costs, exits, invariants — in an isolated
subprocess and prints the resulting metrics.

    python examples/run_synthetic_backtest.py

Expect a couple of minutes on first run (the Rust extension must already be
built — run ./setup.sh once). The numbers are meaningless as trading results
(the data is synthetic); the point is watching the whole pipeline execute.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
FIXTURES = os.path.join(ROOT, "examples", "_fixtures")

os.environ.setdefault("BACKTEST_ALLOW_SYNTHETIC_CHAINS", "1")
os.environ.setdefault("BACKTEST_EXPIRY_SETTLE", "1")


def main():
    from tests.e2e.gen_data import generate
    from backtest.runner.oneshot import run_backtest_isolated

    print("[1/2] generating synthetic fixtures ->", FIXTURES)
    os.makedirs(FIXTURES, exist_ok=True)
    generate(FIXTURES)

    print("[2/2] running the full backtest (isolated subprocess) ...")
    result = run_backtest_isolated(
        data_file=os.path.join(FIXTURES, "nifty_spot.csv"),
        spot_files={"BANKNIFTY": os.path.join(FIXTURES, "bnf_spot.csv")},
        data_dir=FIXTURES,
        start="2026-06-01",
        end="2026-08-28",
        fast_mode=True,
        cfg_overrides={
            "TOTAL_CAPITAL": 1000000.0,
            # loosened entry gates so the synthetic regime actually trades
            "MODULE_1": {"iv_pct_min": 0, "max_risk_pct": 0.06, "dte_weekly": [1, 7], "max_wing_strikes": 1},
            "MODULE_2": {"iv_pct_min": 0, "dte_min": 2, "momentum_slope_min": 0.0001},
            "MODULE_4": {"iv_pct_min": 0, "max_risk_pct": 0.05, "dte_min": 2, "cooldown_sec": 60,
                         "total_cap_lock_max": 0.80, "max_concurrent": 4},
            "INDICES": {
                "NIFTY": {"modules": [1, 3, 4], "enabled": True, "lot": 75,
                          "expiry_rule": "WEEKLY", "freeze_quantity": 1800},
                "BANKNIFTY": {"modules": [2, 4, 5], "enabled": True, "lot": 30,
                              "expiry_rule": "MONTHLY", "freeze_quantity": 900},
            },
        },
    )

    metrics = {k: v for k, v in result.items() if k != "trade_log"}
    fills = [t for t in result.get("trade_log", []) if t.get("type") == "FILL"]
    print("\n=== metrics ===")
    print(json.dumps(metrics, indent=2, default=str))
    print(f"\n=== fills: {len(fills)} (first 5) ===")
    for t in fills[:5]:
        print(f"  {t.get('timestamp')}  {t.get('side'):<4} {t.get('symbol', t.get('trading_symbol'))} "
              f"x{t.get('qty')} @ {t.get('price')}")
    assert (result.get("trade_count") or 0) > 0, "demo produced no trades — something is broken"
    print("\nOK — full pipeline (chains -> signals -> matching -> margin -> exits -> metrics) executed.")


if __name__ == "__main__":
    main()
