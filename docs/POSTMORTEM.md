# Postmortem: the edge that wasn't there — and the backtester that had to be broken first

*Final campaign record, July 2026. All rupee figures are on a ₹10,00,000 (₹10L) test notional.*

## TL;DR

I spent months building a six-module NIFTY options trading system with a high-fidelity backtest
harness, then discovered — via a deliberately injected lookahead cheat — that the harness was
**fabricating losses** on multi-leg strategies. After repairing it and proving it could detect a
known edge (the positive-control gate), I re-ran the entire research program against a
pre-registered success bar. The honest answer: **no deployable retail edge in any family tested.**
Untuned: −11.2% over 20 months. Walk-forward tuning: 44 trials, every holdout negative. The one
"promising" module (0-DTE iron fly) died on complete data with t = −0.18. The book is closed; the
machinery that closed it honestly is this repo.

## The setup

Six strategy modules sharing one codebase between live and backtest:

- M1 iron condor, M2 credit spreads, M3 calendar spreads, M4 bull put spreads (premium selling)
- M5 tail hedge (long convexity, monetization rules)
- M6 0-DTE iron fly (expiry-day premium capture)

Data: 128M rows of minute-bar NIFTY options (290 expiries, 2020-12 → 2026-06) with greeks, audited
for expiry-day coverage. Costs: explicit NSE/SEBI charge model verified against contract notes, plus
three spread regimes (`realistic` ≈ tight ATM weeklies / `medium` / `punitive`), with the campaign
rule that an edge must survive `medium`.

**The pre-registered bar** (locked before the final run, so the goalposts couldn't move): the system
counts as an edge only if walk-forward *and* holdout are positive at `medium` costs at roughly
≥15% gross CAGR — because in my tax bracket, F&O income is taxed as ordinary income (~30%+) while
index funds compound at ~12.5% deferred LTCG, so ~15% gross is merely the *tie point* against
buying boring ETFs. Anything less: close the book permanently.

## Act I: the backtest that couldn't be trusted

The untuned system backtested at −17.9% over 20 months. Suspicious pattern: losses concentrated in
multi-leg structures, stop-losses firing on days the market barely moved, per-module results that
got *worse* as fill modeling got "more realistic."

The decisive idea was borrowed from lab science: **run a positive control.** If the harness is an
honest detector, a strategy with genuine foresight must show up as wildly profitable. I built a
signal file by peeking at each day's realized 09:20→09:20 spot move (~97% direction accuracy after
a dead-day filter) and injected it through an env-gated hook (`backtest/runner/probe.py`) that
overrides the momentum gate the directional module trades on.

**Result: the cheat LOST money.** ₹42–51k per quarter, zero winning round-trips — while the identical
signal, priced directly against the option chain with honest fills, made +₹237k. Coin-flip null
strategies lost ~10× their booked transaction costs. The harness wasn't measuring the strategies;
it was shredding them.

Every internal verdict produced to that point — the −17.9% baseline, the "untunable" tuning study,
each per-module judgment — was withdrawn as contaminated.

## Act II: the forensic

Five root causes, all confirmed at the code level:

1. **Per-leg independent fill RNG** (`matching.py`): each leg of a multi-leg entry rolled its own
   fill dice. Short legs systematically under-filled relative to hedges, leaving books wing-naked —
   the engine then "discovered" losses on structures the strategy never intended to hold. This was
   the fabrication core. Its P&L signature — per-instance leg imbalance — became a permanent runtime
   invariant.
2. **No-unwind on failed entries** (`execution.py`) — *a live bug, not just a sim bug*. Chase orders
   that went CANCELLED/REJECTED during the cancel-wait escaped the failure path entirely; the
   sequencer deployed the half-filled structure as if complete. Live, this would have carried naked
   short options overnight.
3. **Corrupted stop-loss basis** (`patcher.py`): exit logic computed "credit received" from those
   imbalanced books, producing hair-trigger stop-losses on flat days.
4. **Fantasy spreads**: synthetic bid/ask 3–10× wider than real NIFTY weeklies, plus a 1.8× "open
   stress" multiplier during the exact window the modules enter. Real edges drowned in fictional
   friction.
5. **Silent synthetic fallback** (`engine.py`): with the dataset missing/misplaced, the engine
   quietly generated Black-Scholes chains and kept trading. Some historical runs had measured
   nothing at all.

A sixth was caught later during by-hand verification: the **max-drawdown metric compared the global
equity minimum against the global peak with no time ordering** — an early trough vs a later peak
"fabricated" drawdown (one chunk reported 19.9% DD; the true time-ordered figure was 5.5%). The
tuner's hard DD≤20% constraint read that broken number, so it would have silently rejected honest
dip-then-recover configurations.

## Act III: the repair, and the gate

The fixes: atomic group fills (one RNG draw per co-open order group at the group-minimum fill
probability, all-or-none per tick, ungrouped path bit-identical under an RNG-stream canary test);
unwind-on-failed-entry; exit-fill attribution to the instance actually holding the position;
leg-balance/credit-sign invariants that raise mid-run; spread profiles recomputed at the single
chain choke point; hard-error on missing data; the DD metric rewritten as a running peak.

Then the **gate** — nothing downstream was allowed to run until all three held:

| Control | Broken harness (2026-07-02) | Repaired harness (2026-07-04) |
|---|---|---|
| Lookahead cheat, Q1-2025, medium costs | **−₹42–51k, 0 winning round-trips** | **+₹121,228, 17/17 round-trips won** |
| Coin-flip nulls | −10× booked costs, 0–10% win rate, leg-imbalanced books | Losses ≈ structural expectancy of the asymmetric exits (TP 0.5× / SL 1.5× credit ⇒ ~−0.5× credit per coin-flip trade), ~50% win rates, 20/20 books leg-balanced |
| Cost-direction control | — | Same-seed nulls across `punitive` vs `medium` differ <3% — losses are directional, not cost-fabricated |

A subtlety worth recording: the honest null does **not** land at zero. Asymmetric take-profit/stop
rules give a coin-flip trader structurally negative expectancy even with perfect fills, so
"nulls ≈ −costs" is the wrong assertion; the right ones are leg balance and a loss floor derived
from the exit asymmetry. Getting the null's *expected* behavior wrong is itself a way to fool
yourself.

The gate is now a permanent, env-gated test (`tests/e2e/test_positive_control.py`) so the detector
can never silently break again.

## Act IV: the honest re-adjudication

**Baseline (untuned, all modules, medium costs, 2024-10 → 2026-06):** −₹111,809 on ₹10L ≈ −11.2%,
1,476 trades (iron condor 672, tail hedge 658, bull put 148). So roughly a third of the old −17.9%
had been fabrication; the strategies still lose, just honestly now — premium selling at retail
costs bleeds, and the tail hedge's convexity payoffs don't cover its carry. Worst and best days
verified by hand against the chain (the best chunk's +₹151k traced to a tail-hedge call marked
22.25 → 70.65 into the March-2025 rally — real, not a mark artifact).

**Walk-forward tuning:** 44 completed trials of purged 5-fold CV with embargos, scoring
worst-active-fold Calmar minus a dispersion penalty, holdout tail never touched by selection. Best
objective: **−1.605. Every configuration's holdout was negative.** The search found nothing to find.

**M6, the 0-DTE iron fly — the cautionary tale.** On the original (incomplete) dataset it looked
like the first real edge. A four-way adversarial audit killed it: t-stat 0.26 over 24 trades, and
**a single expiry-pin day contributed 226% of the total P&L** (the strategy was unprofitable
without its best day). Worse, 34% of 0-DTE expiry days were missing from the data — survivorship by
data gap. After refilling the dataset to 90/90 expiry-day coverage and re-running through the
repaired harness: n = 86, mean −₹167/trade, **t = −0.18**, win rate 41.9%, total −₹14,324. Its best
day (+₹28,004) was *the same pin day* that created the original mirage; excluding it, −₹42,328.
A last-8-months subsample shows +₹55k at t ≈ 1.1 — and pre-registration exists precisely so that
post-hoc subsample selection doesn't get to reopen the verdict.

## The verdict

Against the pre-registered bar — walk-forward positive, holdout positive, survives medium costs,
~15% gross — the result is a clean **FAIL on every criterion**. Closed permanently, by the rule
set before the data came in.

The external evidence agrees with the internal measurement: SEBI's own studies put retail F&O loss
rates at ~89–93%, with aggregate retail losses flowing to proprietary and FPI algo desks; the
academic literature finds day-trading skill persistence in well under 1% of participants. Add the
tax asymmetry (slab-rate F&O vs deferred 12.5% LTCG on equity) and the rational allocation of this
much engineering effort is: index funds, and a backtester on GitHub as the souvenir.

## What I'd tell anyone building a backtester

1. **Run a positive control.** If an injected lookahead cheat doesn't get rich in your sim, your
   sim's verdicts are noise. This single test invalidated months of my results — and would have
   taken a day to write at the start.
2. **Fabrication has signatures.** Mine was per-instance leg imbalance. Assert structural
   invariants *during* the run; don't wait to notice weird P&L.
3. **Know your null's expected value.** Under asymmetric exits, a coin-flip strategy *should* lose.
   If you assert "null ≈ zero," you'll either miss fabrication or "fix" honesty away.
4. **Multi-leg fills are one event, not N events.** Independent per-leg fill RNG is not
   conservative realism — at retail size on liquid weeklies it's a fabrication machine.
5. **Failure paths are strategy code.** The no-unwind bug was invisible in every green-path test
   and would have been a live incident. Test CANCELLED/REJECTED/partial explicitly.
6. **Time-order your risk metrics.** A drawdown computed from unordered aggregates can invent
   drawdowns — and silently veto honest configs through a constraint.
7. **Costs deserve brackets, not point estimates.** Report every result under multiple spread
   regimes and keep the cost model out of the tuning space, or the tuner will learn to arbitrage
   your assumptions.
8. **Pin behavior with goldens; isolate runs in subprocesses; hard-fail on missing data.** Every
   silent fallback and leaked global eventually becomes a fabricated number.
9. **Pre-register the bar.** Decide what "edge" means — including taxes — before the final run, or
   you will negotiate with yourself afterward. (My 0-DTE subsample at t ≈ 1.1 was *right there*,
   whispering.)
10. **A negative result is a result.** The most valuable output of this project is a trustworthy
    "no." It cost less than the alternative: finding out live.
