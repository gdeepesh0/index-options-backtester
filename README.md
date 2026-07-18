# index-options-backtester

**An index-options backtesting engine that had to prove it wasn't lying — and the honest negative result it produced.**

[![tests](https://github.com/aryanj723/index-options-backtester/actions/workflows/test.yml/badge.svg)](https://github.com/aryanj723/index-options-backtester/actions/workflows/test.yml)
![python](https://img.shields.io/badge/python-3.12-blue)
![rust](https://img.shields.io/badge/rust-extension-orange)
![license](https://img.shields.io/badge/license-MIT-green)

This repo is a full multi-strategy NIFTY options trading system — six strategy modules, a live broker
layer, and a high-fidelity backtest harness with an NSE SPAN margin model in Rust. But the reason it
might be worth your time is what happened when I stopped trusting it:

> A backtest kept reporting losses. Instead of tuning harder, I injected a **lookahead cheat** — a
> signal with ~97% next-day direction accuracy — and ran it through the full engine. **It lost money.**
> A detector that can't flag perfect foresight as profitable can't be trusted when it says "no edge."
> Every prior result was thrown out, the harness was repaired until the cheat printed money and random
> nulls behaved, and only then was the edge question re-asked — with a pre-registered success bar.
>
> The final answer was **no** — no deployable retail edge in any of the strategy families tested. The
> full evidence chain is in **[docs/POSTMORTEM.md](docs/POSTMORTEM.md)**. This repo ships the machinery
> that made that answer trustworthy.

Most public backtesters show you an equity curve. This one shows you the instruments that decide
whether an equity curve deserves to be believed.

## The verification stack ("no sweet dreams")

The project rule was: *a backtest must not look good in simulation and then lose real money.* Every
number is distrusted until it survives:

| Instrument | What it catches | Where |
|---|---|---|
| **Positive-control gate** | A harness that fabricates losses (or profits). An env-gated probe injects lookahead / coin-flip / always-flat signals through the *full* engine; the cheat must profit, nulls must lose ≈ structural expectancy, books must stay leg-balanced. | `backtest/runner/probe.py`, `tests/e2e/test_positive_control.py` |
| **Golden equivalence tests** | Silent behavior drift. A pinned backtest must stay byte-identical across processes and runs; re-baselining is an explicit, reviewed act. | `tests/e2e/test_golden.py` |
| **Runtime leg-balance invariants** | The fabrication signature itself: wing-naked iron condors, short≠long spreads, credit-sign corruption — raised *during* the run, not discovered in the P&L. | `backtest/runner/patcher.py` |
| **RNG-stream canary** | Refactors that shift the random fill stream and quietly change every number downstream. | `tests/test_partial_fill_golden.py` |
| **Atomic group fills** | Per-leg independent fill RNG systematically under-filling one side of multi-leg entries (the original fabrication core). One draw per order group, all-or-none per tick. | `backtest/runner/matching.py` |
| **Spread-profile brackets** | Cost-model wishful thinking. Every result is reported under `realistic` / `medium` / `punitive` spread regimes; an edge must survive `medium`. The profiles are **never** in the tuning space. | `backtest/runner/pricing.py` |
| **Hard-fail data gates** | Silently trading synthetic prices when the real dataset is missing. Missing parquet = `RuntimeError`, not a fallback. | `backtest/runner/engine.py` |
| **Walk-forward tuner** | Single-window curve-fitting. Purged K-fold CV with embargos, anti-degeneracy floors, and an untouched holdout tail. | `backtest/runner/tuning.py` |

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
tests/                  550+ tests incl. cross-process goldens and the positive-control gate
reconciliation/         backtest-vs-live fill reconciliation harness
```

Design choices that mattered:

- **One strategy codebase for live and backtest.** The backtest imports the same module logic,
  order sequencer, and margin model the live engine runs — fidelity bugs become test failures, not
  live losses. (The positive control still caught a live-relevant bug: failed multi-leg entries
  were abandoned half-filled instead of unwound.)
- **Subprocess isolation per backtest** (`backtest/runner/oneshot.py`) — repeated in-process runs
  leak monkeypatched state; each run gets a fresh interpreter and returns a JSON metrics dict.
- **Margin in Rust** because SPAN recalc sits on the order hot path; the extension refuses to fall
  back to "0 margin" on error (unlimited leverage is worse than a crash).
- **Composite `(symbol, expiry)` instrument keying** — vendor symbols are expiry-less; keying on the
  pair killed a class of cross-expiry position-conflation bugs.

## Quickstart

```bash
git clone https://github.com/aryanj723/index-options-backtester
cd index-options-backtester
./setup.sh                                  # venv + deps + Rust build + smoke test
source .venv/bin/activate
pytest tests/ -q                            # full suite, no market data needed
python examples/run_synthetic_backtest.py   # full engine on generated synthetic data
```

The suite and demo run entirely on **deterministic synthetic data** (generated option chains +
spot). No credentials, no dataset download.

## Real data — bring your own index (v0.2)

The engine is **index-generic**: any NSE-style index label backtests end-to-end from config +
data. Give it a spot CSV and option rows in the shared parquet, add an `INDICES` entry (label,
lot, expiry rule, freeze quantity), and it trades — SENSEX, FINNIFTY, MIDCPNIFTY, or a label you
made up. `tests/test_generic_index.py` proves it by relabeling the synthetic dataset to a
fictional `TESTIDX` and running the full engine against it. The complete data contract lives in
**[docs/DATA.md](docs/DATA.md)**.

Expected parquet schema (`historical_data/merged_sorted.parquet`):

```
timestamp, trading_symbol, strike, option_type, expiry, close, bid, ask, ltp,
volume, oi, iv, delta, gamma, theta, vega, dte, spot     # dte in YEARS, iv decimal
```

Results in the postmortem come from a 128M-row, 290-expiry NIFTY options dataset (2020-12 → 2026-06,
minute bars, full greeks) assembled from two vendors and audited for expiry-day coverage. Vendor
terms don't allow redistribution, so it isn't included; the pipeline that builds it is
(`backtest/upstox_gen.py`, `backtest/dhan_gen.py`, `backtest/preprocess.py`, `backtest/audit_data.py`).

## The honest result

Through the repaired, gate-green harness (details + tables in [docs/POSTMORTEM.md](docs/POSTMORTEM.md)):

| Question | Answer |
|---|---|
| Can the harness detect a real edge? | **Yes** — lookahead cheat: +₹121,228/quarter, 17/17 winning trades (it *lost* through the pre-repair harness) |
| Do the six modules make money untuned? | No — −11.2% over 20 months at medium costs (₹10L notional) |
| Can walk-forward tuning find a config? | No — 44 trials, every holdout negative |
| Was the "promising" 0-DTE module real? | No — n=86, t=−0.18; its best day was one expiry pin worth more than the entire strategy P&L |
| Pre-registered bar (beat post-tax investing, ~15% gross) | **Failed — book closed** |

If you're here to copy a money-printing strategy: there isn't one, and the repo's core claim is that
*most backtests that say otherwise are broken in ways this tooling is designed to catch.*

## Roadmap

- **v0.2 (shipped)** — index-generic engine: any NSE-style index via config + data; per-index
  vol state (live parity); central longest-prefix symbol resolution; config-driven lots/freeze/
  expiry rules; the `TESTIDX` genericity proof test.
- **v1 (ideas, in rough order)** — pluggable margin models (Reg-T / custom) and fee schedules;
  non-IST sessions and timezones; a documented strategy-plugin API; pip packaging with prebuilt
  Rust wheels. Issues and PRs welcome — the bar for any contribution is the same as the repo's:
  the goldens stay byte-identical unless a change is *intended*, and the positive-control gate
  stays green.

## License

MIT. Not investment advice; nothing here constitutes a recommendation to trade derivatives. The
author's measured conclusion, documented at length, is that he — and statistically, you — should
probably just buy index funds.
