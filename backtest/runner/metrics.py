"""Risk-adjusted performance metrics for backtest results.

The backtest returns raw fields only (equity_curve, start_equity, max_drawdown) and
NOT Sharpe / Calmar / CAGR — yet tuning must optimize a risk-adjusted objective.
(The old scratch tune scripts even read a "cagr" key that the metrics dict never
contained, silently defaulting to 0.) This module computes those from the equity
curve so the tuning objective is well-defined and unit-tested.

A backtest result dict provides:
  - start_equity: float            (capital before day 1)
  - equity_curve: list[(date, eq)] (end-of-day equity per trading day; date may be a
                                    date object or an ISO string after JSON round-trip)
"""
from __future__ import annotations

import math


def _equity_series(result):
    """[start_equity, eod_day1, eod_day2, ...] as floats (start prepended)."""
    start = float(result.get("start_equity") or 0.0)
    curve = result.get("equity_curve") or []
    eods = []
    for point in curve:
        # tolerate (date, eq) tuples or [date, eq] lists (post-JSON)
        eq = point[1] if len(point) >= 2 else point
        eods.append(float(eq))
    return start, eods


def max_drawdown(series):
    """Largest peak-to-trough drop as a positive fraction of the peak."""
    peak, mdd = None, 0.0
    for x in series:
        if peak is None or x > peak:
            peak = x
        if peak and peak > 0:
            mdd = max(mdd, (peak - x) / peak)
    return mdd


def compute_risk_metrics(result, periods_per_year=252, rf_annual=0.0):
    """Return {cagr, sharpe, calmar, max_dd, total_return, n_days, final_equity}.

    - cagr:   compound annual growth = (final/start)^(1/years) - 1 (years = n_days/252)
    - sharpe: annualized mean/std of daily returns (excess of rf), 0 if std==0
    - calmar: cagr / max_dd (max_dd floored to avoid div-by-zero on a flat curve)
    - max_dd: peak-to-trough fraction of the [start, ...EOD] equity series
    All guard against empty/degenerate inputs (return 0.0 fields, never raise).
    """
    start, eods = _equity_series(result)
    n_days = len(eods)
    out = {"cagr": 0.0, "sharpe": 0.0, "calmar": 0.0, "max_dd": 0.0,
           "total_return": 0.0, "n_days": n_days, "final_equity": start}
    if start <= 0 or n_days == 0:
        return out

    final = eods[-1]
    out["final_equity"] = final
    out["total_return"] = final / start - 1.0

    series = [start] + eods
    eod_dd = max_drawdown(series)
    # Use the engine's TRUE intraday max drawdown when present (it tracks sub-bar dips the EOD-only
    # series smooths away). The live kill-switch acts on intraday DD, so the tuner's hard DD ceiling
    # and the Calmar denominator MUST use intraday too -- else a param set that intraday-dips past
    # the kill-switch level but recovers by EOD passes the gate with inflated Calmar (drives overfit).
    intraday_dd = float(result.get("max_drawdown") or 0.0)
    out["max_dd"] = max(eod_dd, intraday_dd)

    years = n_days / periods_per_year
    if years > 0:
        if final > 0:
            out["cagr"] = (final / start) ** (1.0 / years) - 1.0
        else:
            out["cagr"] = -1.0  # wiped out

    # daily simple returns over the [start, ...EOD] series
    rets = [series[i] / series[i - 1] - 1.0 for i in range(1, len(series)) if series[i - 1] > 0]
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        std = math.sqrt(var)
        if std > 0:
            daily_rf = rf_annual / periods_per_year
            out["sharpe"] = (mean - daily_rf) / std * math.sqrt(periods_per_year)

    out["calmar"] = out["cagr"] / max(out["max_dd"], 1e-9)
    return out
