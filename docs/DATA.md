# Data contract — bring your own index

Since v0.2 the engine is **index-generic**: any NSE-style index label backtests end-to-end,
driven purely by config + data. `tests/test_generic_index.py` is the living proof — it relabels
the synthetic dataset to a made-up `TESTIDX` (lot 40, strike step 100) and runs the full engine
(chain loader, matching, SPAN margin, exits, settlement, invariants) against it.

## What an index needs

Two data inputs plus one config entry:

### 1. Option rows in the parquet

One shared file, `<data_dir>/merged_sorted.parquet` (or `merged.parquet`), holding every index's
option bars:

```
timestamp, trading_symbol, strike, option_type, expiry, close, bid, ask, ltp,
volume, oi, iv, delta, gamma, theta, vega, dte, spot
```

Semantics that bite if you get them wrong:

- **`trading_symbol` = `{LABEL}{strike}{CE|PE}`** and is **expiry-less** — e.g. `SENSEX81000CE`.
  The engine keys every instrument on the composite `(trading_symbol, expiry)` pair, so the same
  symbol may appear for many expiries.
- **`dte` is in YEARS**, `iv` is a decimal fraction (0.14 = 14%).
- Rows are attributed to an index by **symbol prefix** (longest configured label wins). Prefer
  **prefix-free labels**; if one label extends another (`NIFTY` ⊂ `NIFTYNXT50`), the loader
  shadow-filters and the engine warns, but don't create ambiguity you don't need.
- File must be timestamp-sorted (the loader reads lazy time-sliced batches).

The bundled pipeline (`backtest/upstox_gen.py`, `backtest/dhan_gen.py` → `backtest/preprocess.py`,
audited by `backtest/audit_data.py`) builds this for NSE/BSE indices; any tool that emits the same
schema works.

### 2. A spot OHLCV CSV

```
timestamp,open,high,low,close,volume
2026-06-01 09:15:00,24999.8,25004.8,24994.8,24999.8,10000
```

Minute bars, market hours. The **first enabled index** in `INDICES` is the *primary* — its CSV is
passed as `data_file` and drives the backtest clock. Every other enabled index gets its CSV via
`spot_files={"LABEL": path}` (an enabled index with no spot source is disabled with a loud
warning).

### 3. An `INDICES` config entry

```python
cfg_overrides = {
    "INDICES": {
        # overrides DEEP-MERGE into defaults — explicitly disable the default
        # NIFTY entry when it shouldn't trade
        "NIFTY": {"enabled": False},
        "SENSEX": {
            "modules": [1, 4],          # which strategy modules trade it
            "enabled": True,
            "lot": 20,                  # static lot — or lot_schedule below
            "expiry_rule": "WEEKLY",    # WEEKLY | MONTHLY
            "freeze_quantity": 1000,    # exchange freeze limit (order slicing)
            "strike_step": 100,         # synthetic-chain ATM rounding (default 50)
        },
    },
}
```

Optional per-index keys:

| Key | Meaning |
|---|---|
| `lot_schedule` | Date-tiered lots: `[["2024-01-01", 25], ["2025-04-25", 75]]` — beats everything else. The known NSE names (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX, NIFTYNXT50) get their historical lot tiering automatically; **any other label must set `lot` or `lot_schedule`** (the engine hard-errors otherwise rather than guessing). |
| `strike_step` | Strike interval for the synthetic Black-Scholes chain path (tests / no-parquet runs). Real-data runs read strikes from the parquet. |
| `expiry_weekday` | Weekday (0=Mon) for the synthetic expiry calendar and monthly-symbol parsing. Real-data expiry selection is **data-driven** (the parquet's `expiry` column), so most runs never need this. |
| `fallback_spot` | Rough spot level used by the partial-fill moneyness simulation when no live spot is known. |

## Running it

```python
from backtest.runner.oneshot import run_backtest_isolated

r = run_backtest_isolated(
    data_file="data/sensex_spot.csv",          # primary index spot (drives the clock)
    spot_files={"BANKNIFTY": "data/banknifty_spot.csv"},  # additional enabled indices
    data_dir="data",                            # holds merged_sorted.parquet
    start="2025-01-01", end="2025-06-30",
    cfg_overrides=cfg_overrides,
)
```

CLI: `python -m backtest.runner.engine --data sensex_spot.csv --spot BANKNIFTY=banknifty_spot.csv ...`

## Scope and honesty notes

- **Every configured label is treated as an index ⇒ cash-settled.** Physically-settled stock
  options are out of scope (v1).
- Costs model NSE charges; the SPAN-style margin model and spread profiles are calibrated for
  NIFTY-scale index options. A very different underlying deserves a re-check of both before you
  believe any number — that's the whole ethos of this repo (see the positive-control gate in
  `docs/POSTMORTEM.md`).
- Per-index vol state (realized vol, ATM IV, IV percentile, momentum) is tracked separately per
  underlying, matching the live engine's behavior.
