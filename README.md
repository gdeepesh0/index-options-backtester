# index-options-backtester

**A backtesting engine for Indian index options — multi-leg strategies, realistic fills, SPAN-style margin, real cost modeling. Bring your own index.**

[![tests](https://github.com/aryanj723/index-options-backtester/actions/workflows/test.yml/badge.svg)](https://github.com/aryanj723/index-options-backtester/actions/workflows/test.yml)
![python](https://img.shields.io/badge/python-3.12-blue)
![rust](https://img.shields.io/badge/rust-extension-orange)
![license](https://img.shields.io/badge/license-MIT-green)

## What this is

A Python (+ Rust) engine for simulating **options trading strategies on Indian index derivatives** — NIFTY, BANKNIFTY, SENSEX, FINNIFTY, or any index label you configure — against minute-bar option-chain data. You give it a spot price series and an option-chain parquet; it replays the market bar by bar, generates orders from strategy modules, fills them through a simulated exchange, charges real-world costs and margin, manages exits and expiry settlement, and reports P&L, drawdown, and a full trade log.

It was built to answer a real research question with real money on the line, so it prioritizes **fidelity over convenience**: the strategy code that runs in the backtest is the same code that runs against a live broker, fills are modeled pessimistically, and the engine ships an unusual amount of tooling for catching its own bugs (see [Verification](#verification--why-the-numbers-can-be-trusted)).

## What it does

- **Event-driven simulation** at minute-bar resolution with intra-bar sub-steps (open/high/low/close), so stop-losses and margin calls trigger on intra-bar price action, not just closes.
- **Multi-leg order execution**: iron condors, spreads, calendars, strangles. Legs of one structure fill atomically (one probability draw per order group) with limit-order chasing, partial-fill handling, and automatic unwind of failed entries — the same sequencing logic used live.
- **Realistic frictions**: taker slippage, queue-depth absorption, and three bid/ask **spread profiles** (`realistic` / `medium` / `punitive`) so every result can be bracketed by cost assumptions.
- **Margin**: an NSE SPAN + Exposure style margin model, implemented in Rust (pyo3) because it recomputes on every order; a margin breach blocks the trade, exactly as a broker would.
- **Costs**: the full NSE charge stack — brokerage, STT, exchange transaction charges, SEBI fees, IPFT, stamp duty, GST.
- **Lifecycle management**: take-profit/stop-loss/time/momentum exits, calendar rolls, EOD flattening, cash settlement of expired legs, circuit-breaker halts.
- **Six bundled strategy modules** as working examples: iron condor, credit spreads, calendar spreads, bull put spreads, a long-convexity tail hedge, and a 0-DTE iron fly.
- **Any index via config + data**: per-index lot sizes (static or date-tiered schedules), freeze quantities, expiry rules, strike steps. A test proves a completely fictional index label backtests end-to-end ([docs/DATA.md](docs/DATA.md)).
- **Research tooling**: a walk-forward tuner with purged K-fold cross-validation and embargos, per-module rejection diagnostics, and deterministic runs (seeded RNG, subprocess isolation).
- **Live path**: broker adapters (Groww / Upstox / Dhan / dry-run) so a strategy validated in backtest runs unmodified against a real account. *(The engine's author ultimately chose not to — see the postmortem.)*

## Quickstart

```bash
git clone https://github.com/aryanj723/index-options-backtester
cd index-options-backtester
./setup.sh                                  # venv + deps + Rust build + smoke test
source .venv/bin/activate
pytest tests/ -q                            # 600+ tests, no market data needed
python examples/run_synthetic_backtest.py   # full engine on generated synthetic data
```

Everything above runs on **deterministic synthetic data** — no credentials, no dataset download. A real backtest looks like:

```python
from backtest.runner.oneshot import run_backtest_isolated

result = run_backtest_isolated(
    data_file="data/nifty_spot.csv",                # primary index spot (drives the clock)
    spot_files={"BANKNIFTY": "data/bnf_spot.csv"},  # any additional indices
    data_dir="data",                                # holds merged_sorted.parquet
    start="2025-01-01", end="2025-06-30",
    cfg_overrides={"TOTAL_CAPITAL": 1_000_000.0},
)
print(result["total_pnl"], result["max_drawdown"], result["trade_count"])
```

## Bring your own data

One parquet of option bars + one spot CSV per index ([full contract in docs/DATA.md](docs/DATA.md)):

```
timestamp, trading_symbol, strike, option_type, expiry, close, bid, ask, ltp,
volume, oi, iv, delta, gamma, theta, vega, dte, spot     # dte in YEARS, iv decimal
```

The bundled pipeline (`backtest/upstox_gen.py`, `backtest/dhan_gen.py`, `backtest/preprocess.py`, `backtest/audit_data.py`) builds this from two Indian data vendors; any tool that emits the same schema works. Vendor terms don't allow redistributing the dataset the author used (128M rows, 290 expiries, 2020–2026).

## Architecture

```
strategy/               shared by LIVE and BACKTEST (same code path — no sim-only logic)
  modules/              M1 iron condor · M2 credit spreads · M3 calendars ·
                        M4 bull puts · M5 tail hedge · M6 0-DTE iron fly
  state.py              order state machine + position tracker
  execution.py          order sequencing, leg chasing, failure unwind
  margin.py             NSE SPAN + exposure margin model
broker_adapters.py      Groww / Upstox / Dhan / dry-run adapters
backtest/runner/        the harness: engine, matching (fills/slippage/queue),
                        chain pricing + spread profiles, exits/settlement/invariants
runner_rs/              Rust (pyo3): SPAN margin recalc + zero-copy chain decode (~9x)
backtest/               data pipeline: vendor fetchers, preprocess -> parquet, audits
tests/                  600+ tests incl. cross-process goldens and a positive-control gate
reconciliation/         backtest-vs-live fill reconciliation harness
```

## Verification — why the numbers can be trusted

Backtests fail silently: a subtle fill-model bug fabricates profits or losses and nothing crashes. This engine treats that as the central problem and ships instruments against it:

| Instrument | What it catches |
|---|---|
| **Positive-control gate** (`backtest/runner/probe.py`) | An env-gated probe injects a lookahead "cheat" signal and coin-flip nulls through the full engine. The cheat must profit and the nulls must lose exactly their structural expectancy — otherwise the harness itself is broken and no result is trusted. |
| **Golden equivalence tests** | A pinned backtest must reproduce byte-identically across processes and runs; changing it is an explicit, reviewed act. |
| **Runtime leg-balance invariants** | Wing-naked condors, unbalanced spreads, or credit-sign corruption raise *during* the run instead of quietly poisoning P&L. |
| **RNG-stream canary** | Detects refactors that shift the random fill stream and silently change every downstream number. |
| **Hard-fail data gates** | A missing dataset is a `RuntimeError`, never a silent fallback to synthetic prices. |
| **Spread-profile brackets** | Results are reported under multiple cost regimes; the cost model is never part of the tuning search space. |

These aren't hypothetical: the positive-control gate once caught this very harness fabricating losses on multi-leg strategies, which invalidated months of results and forced the repair that produced the current fill model. The full incident report — and the honest research outcome it led to (no deployable retail edge found in any strategy family tested; the bundled modules **lose** money at realistic costs) — is written up in **[docs/POSTMORTEM.md](docs/POSTMORTEM.md)**. It's a useful read on how backtests deceive their own authors.

## Roadmap

- **v0.2 (shipped)** — index-generic engine: any NSE-style index via config + data; per-index
  vol state (live parity); central longest-prefix symbol resolution; config-driven lots/freeze/
  expiry rules; the `TESTIDX` genericity proof test.
- **v1 (ideas, in rough order)** — pluggable margin models (Reg-T / custom) and fee schedules;
  non-IST sessions and timezones; a documented strategy-plugin API; pip packaging with prebuilt
  Rust wheels. Issues and PRs welcome — the bar for any contribution: goldens stay byte-identical
  unless a change is *intended*, and the positive-control gate stays green.

## License

MIT. Not investment advice; nothing here is a recommendation to trade derivatives. The bundled
strategies are engineering examples, not profitable systems — the project's own research
concluded the opposite, and documented it.
