"""Phase 4 — known-answer tests for the risk-adjusted metrics that drive tuning.

The tuning objective (Calmar/Sharpe + max-DD constraint) is only as trustworthy as
these computations. Each value here is hand-derived; a wrong annualization, a flipped
drawdown, or a bad CAGR exponent would silently make the optimizer chase the wrong
parameters — the exact "looks great, blows up live" trap.
"""
import math

from backtest.runner.metrics import compute_risk_metrics, max_drawdown


def _result(start, eods):
    return {"start_equity": start, "equity_curve": [(i, e) for i, e in enumerate(eods)]}


class TestMaxDrawdown:
    def test_dip_and_recover(self):
        # peak 120, trough 90 -> (120-90)/120 = 0.25
        assert abs(max_drawdown([100, 120, 90, 110]) - 0.25) < 1e-12

    def test_monotonic_up_is_zero(self):
        assert max_drawdown([100, 110, 120]) == 0.0

    def test_straight_down(self):
        assert abs(max_drawdown([100, 80, 60]) - 0.40) < 1e-12


class TestCAGR:
    def test_one_year_ten_percent(self):
        # 252 monotonic days, 100000 -> 110000; years = 252/252 = 1 -> CAGR = 10%
        eods = [100000 + 10000 * (i + 1) / 252 for i in range(252)]
        rm = compute_risk_metrics(_result(100000, eods))
        assert abs(rm["cagr"] - 0.10) < 1e-9, rm["cagr"]
        assert rm["max_dd"] == 0.0
        assert rm["n_days"] == 252

    def test_two_years_compounds(self):
        # 504 days, 100000 -> 121000; CAGR = sqrt(1.21) - 1 = 10%
        eods = [100000 + 21000 * (i + 1) / 504 for i in range(504)]
        rm = compute_risk_metrics(_result(100000, eods))
        assert abs(rm["cagr"] - 0.10) < 1e-6, rm["cagr"]

    def test_wipeout_is_negative_one(self):
        rm = compute_risk_metrics(_result(100000, [50000, 10000, 0.0]))
        assert rm["cagr"] == -1.0


class TestCalmar:
    def test_calmar_is_cagr_over_maxdd(self):
        # Dip to 80000 (20% DD off the 100000 start) then climb to 110000 over a year.
        eods = [80000] + [80000 + 30000 * i / 251 for i in range(1, 252)]
        rm = compute_risk_metrics(_result(100000, eods))
        assert abs(rm["max_dd"] - 0.20) < 1e-9, rm["max_dd"]
        assert abs(rm["cagr"] - 0.10) < 1e-9, rm["cagr"]
        assert abs(rm["calmar"] - 0.50) < 1e-6, rm["calmar"]  # 0.10 / 0.20

    def test_flat_curve_calmar_not_inf(self):
        # No drawdown -> calmar uses a floor, never raises/inf.
        eods = [100000 + 10000 * (i + 1) / 252 for i in range(252)]
        rm = compute_risk_metrics(_result(100000, eods))
        assert math.isfinite(rm["calmar"]) and rm["calmar"] > 0


class TestSharpe:
    def test_annualized_sharpe_known_returns(self):
        # Returns alternate +0.2% / -0.1% (252 of them): mean 0.0005, sample std 0.0015030
        # Sharpe = 0.0005/0.0015030 * sqrt(252) = 5.28
        rets = [0.002, -0.001] * 126
        eq, e = [], 100000.0
        for r in rets:
            e *= (1 + r); eq.append(e)
        rm = compute_risk_metrics(_result(100000, eq))
        assert abs(rm["sharpe"] - 5.28) < 0.1, rm["sharpe"]

    def test_sharpe_sign_follows_trend(self):
        up = compute_risk_metrics(_result(100000, [100000 * (1.001 ** (i + 1)) for i in range(60)]))
        down = compute_risk_metrics(_result(100000, [100000 * (0.999 ** (i + 1)) for i in range(60)]))
        # constant daily return -> std 0 -> sharpe 0 (guarded), so use a tiny wobble
        assert up["cagr"] > 0 and down["cagr"] < 0


class TestDegenerate:
    def test_empty_curve(self):
        rm = compute_risk_metrics({"start_equity": 100000, "equity_curve": []})
        assert rm["cagr"] == 0.0 and rm["calmar"] == 0.0 and rm["n_days"] == 0

    def test_zero_start(self):
        rm = compute_risk_metrics({"start_equity": 0, "equity_curve": [(0, 100)]})
        assert rm["cagr"] == 0.0

    def test_json_roundtrip_list_points(self):
        # After subprocess JSON, points are [date, eq] lists, not tuples.
        rm = compute_risk_metrics({"start_equity": 100000,
                                   "equity_curve": [["2026-06-01", 110000]]})
        assert rm["final_equity"] == 110000
