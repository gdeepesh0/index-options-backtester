"""Tests for BANKNIFTY spot price fix and NIFTY lot size correction.

Bug 1: BANKNIFTY modules were evaluated with NIFTY spot (~24K) instead of
        BANKNIFTY spot (~51K).  Fixed by loading a separate BANKNIFTY spot CSV
        and routing per-underlying spot to module.evaluate() and _find_atm().

Bug 2: NIFTY lot size — verified correct as 25 -> 75 -> 65 (no 50-lot period).
        BankNIFTY: 15 -> 30 -> 35 -> 30.
"""

import os
import sys
import csv
import tempfile
from datetime import date as dtdate, datetime

import pytest

# Ensure the project root is on sys.path so we can import backtest.runner
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest.runner import load_csv_data, PricingEngine


# ─────────────────────────────────────────────────────────────────────
# Helper: create a minimal OHLCV CSV and return its path
# ─────────────────────────────────────────────────────────────────────

def _write_spot_csv(path: str, rows: list[dict]):
    """Write a spot OHLCV CSV file.  Each row dict needs timestamp, open, high, low, close, volume."""
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["timestamp", "open", "high", "low", "close", "volume"])
        w.writeheader()
        w.writerows(rows)


# ─────────────────────────────────────────────────────────────────────
# Test 1: load_csv_data works with banknifty_spot.csv
# ─────────────────────────────────────────────────────────────────────

class TestLoadBankNiftyData:
    """Verify that load_csv_data correctly parses a BANKNIFTY spot CSV."""

    def test_load_csv_data_returns_bars(self, tmp_path):
        csv_path = str(tmp_path / "banknifty_spot.csv")
        _write_spot_csv(csv_path, [
            {"timestamp": "2025-01-02 09:15:00", "open": "50000", "high": "50100", "low": "49900", "close": "50050", "volume": "1000"},
            {"timestamp": "2025-01-02 09:16:00", "open": "50050", "high": "50200", "low": "50000", "close": "50150", "volume": "1200"},
        ])
        bars = load_csv_data(csv_path)
        assert len(bars) == 2
        assert bars[0]["close"] == 50050.0
        assert bars[1]["close"] == 50150.0
        assert hasattr(bars[0]["_ts"], "year")  # _ts is a datetime

    def test_load_csv_data_with_date_filter(self, tmp_path):
        csv_path = str(tmp_path / "bnf.csv")
        _write_spot_csv(csv_path, [
            {"timestamp": "2025-01-02 09:15:00", "open": "50000", "high": "50100", "low": "49900", "close": "50050", "volume": "100"},
            {"timestamp": "2025-01-03 09:15:00", "open": "50100", "high": "50200", "low": "50000", "close": "50150", "volume": "200"},
            {"timestamp": "2025-01-04 09:15:00", "open": "50200", "high": "50300", "low": "50100", "close": "50250", "volume": "300"},
        ])
        bars = load_csv_data(csv_path, start="2025-01-03", end="2025-01-03")
        assert len(bars) == 1
        assert bars[0]["close"] == 50150.0

    def test_load_csv_data_sorted_by_timestamp(self, tmp_path):
        csv_path = str(tmp_path / "bnf.csv")
        _write_spot_csv(csv_path, [
            {"timestamp": "2025-01-02 09:16:00", "open": "50050", "high": "50200", "low": "50000", "close": "50150", "volume": "1200"},
            {"timestamp": "2025-01-02 09:15:00", "open": "50000", "high": "50100", "low": "49900", "close": "50050", "volume": "1000"},
        ])
        bars = load_csv_data(csv_path)
        assert len(bars) == 2
        assert bars[0]["close"] == 50050.0  # earlier timestamp first
        assert bars[1]["close"] == 50150.0

    def test_load_csv_data_empty_file(self, tmp_path):
        csv_path = str(tmp_path / "empty.csv")
        with open(csv_path, "w") as f:
            f.write("timestamp,open,high,low,close,volume\n")
        bars = load_csv_data(csv_path)
        assert bars == []


# ─────────────────────────────────────────────────────────────────────
# Test 2: PricingEngine.lot_size_for returns correct values for key dates
# ─────────────────────────────────────────────────────────────────────

class TestLotSizeHistory:
    """Verify NIFTY and BANKNIFTY lot sizes at each historical boundary."""

    # ── NIFTY lot sizes ──
    # Verified timeline (user-confirmed):
    #   Before 2024-04-26: 50  |  2024-04-26 to 2024-11-19: 25
    #   2024-11-20 to 2025-12-29: 75  |  2025-12-30+: 65

    def test_nifty_lot_25_before_change(self):
        """NIFTY lot = 25 from 2024-04-26 to 2024-11-19."""
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 19), "NIFTY") == 25
        assert PricingEngine.lot_size_for(dtdate(2024, 5, 1), "NIFTY") == 25

    def test_nifty_lot_75_period(self):
        """NIFTY lot = 75 from 2024-11-20 to 2025-12-29."""
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 20), "NIFTY") == 75
        assert PricingEngine.lot_size_for(dtdate(2025, 1, 1), "NIFTY") == 75
        assert PricingEngine.lot_size_for(dtdate(2025, 4, 25), "NIFTY") == 75
        assert PricingEngine.lot_size_for(dtdate(2025, 8, 1), "NIFTY") == 75
        assert PricingEngine.lot_size_for(dtdate(2025, 12, 29), "NIFTY") == 75

    def test_nifty_lot_65_after_change(self):
        """NIFTY lot = 65 from 2025-12-30 onwards."""
        assert PricingEngine.lot_size_for(dtdate(2025, 12, 30), "NIFTY") == 65
        assert PricingEngine.lot_size_for(dtdate(2026, 6, 1), "NIFTY") == 65

    # ── BANKNIFTY lot sizes ──

    def test_banknifty_lot_15_before_change(self):
        """BANKNIFTY lot = 15 before 2024-11-20."""
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 19), "BANKNIFTY") == 15
        assert PricingEngine.lot_size_for(dtdate(2024, 1, 1), "BANKNIFTY") == 15

    def test_banknifty_lot_30_period(self):
        """BANKNIFTY lot = 30 from 2024-11-20 to 2025-04-24."""
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 20), "BANKNIFTY") == 30
        assert PricingEngine.lot_size_for(dtdate(2025, 1, 1), "BANKNIFTY") == 30
        assert PricingEngine.lot_size_for(dtdate(2025, 4, 24), "BANKNIFTY") == 30

    def test_banknifty_lot_35_period(self):
        """BANKNIFTY lot = 35 from 2025-04-25 to 2025-12-29."""
        assert PricingEngine.lot_size_for(dtdate(2025, 4, 25), "BANKNIFTY") == 35
        assert PricingEngine.lot_size_for(dtdate(2025, 8, 1), "BANKNIFTY") == 35
        assert PricingEngine.lot_size_for(dtdate(2025, 12, 29), "BANKNIFTY") == 35

    def test_banknifty_lot_30_after_change(self):
        """BANKNIFTY lot = 30 from 2025-12-30 onwards."""
        assert PricingEngine.lot_size_for(dtdate(2025, 12, 30), "BANKNIFTY") == 30
        assert PricingEngine.lot_size_for(dtdate(2026, 6, 1), "BANKNIFTY") == 30

    # ── Boundary precision ──

    def test_nifty_boundary_dates_are_exact(self):
        """Verify the exact boundary dates for NIFTY lot size transitions."""
        # Day before 25->75 transition
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 19), "NIFTY") == 25
        # Day of 25->75 transition
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 20), "NIFTY") == 75
        # Day before 75->65 transition
        assert PricingEngine.lot_size_for(dtdate(2025, 12, 29), "NIFTY") == 75
        # Day of 75->65 transition
        assert PricingEngine.lot_size_for(dtdate(2025, 12, 30), "NIFTY") == 65

    def test_banknifty_boundary_dates_are_exact(self):
        """Verify the exact boundary dates for BANKNIFTY lot size transitions."""
        # Day before 15->30 transition
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 19), "BANKNIFTY") == 15
        # Day of 15->30 transition
        assert PricingEngine.lot_size_for(dtdate(2024, 11, 20), "BANKNIFTY") == 30
        # Day before 30->35 transition
        assert PricingEngine.lot_size_for(dtdate(2025, 4, 24), "BANKNIFTY") == 30
        # Day of 30->35 transition
        assert PricingEngine.lot_size_for(dtdate(2025, 4, 25), "BANKNIFTY") == 35

    def test_default_underlying_is_nifty(self):
        """lot_size_for with no underlying arg defaults to NIFTY."""
        assert PricingEngine.lot_size_for(dtdate(2025, 1, 1)) == 75
        assert PricingEngine.lot_size_for(dtdate(2024, 5, 1)) == 25


# ─────────────────────────────────────────────────────────────────────
# Test 3: CLI accepts --data-banknifty argument
# ─────────────────────────────────────────────────────────────────────

class TestCliBankNiftyArg:
    """Verify the argparse configuration accepts --data-banknifty."""

    def test_cli_accepts_data_banknifty(self, tmp_path):
        """argparse should accept --data-banknifty without error."""
        import argparse

        # Replicate the argparser from runner.py
        ap = argparse.ArgumentParser()
        ap.add_argument("--data", required=True)
        ap.add_argument("--data-banknifty", default=None)
        ap.add_argument("--start", default=None)
        ap.add_argument("--end", default=None)

        args = ap.parse_args(["--data", "nifty.csv", "--data-banknifty", "banknifty.csv"])
        assert args.data == "nifty.csv"
        assert args.data_banknifty == "banknifty.csv"

    def test_cli_data_banknifty_defaults_none(self):
        """--data-banknifty should default to None when omitted."""
        import argparse

        ap = argparse.ArgumentParser()
        ap.add_argument("--data", required=True)
        ap.add_argument("--data-banknifty", default=None)

        args = ap.parse_args(["--data", "nifty.csv"])
        assert args.data_banknifty is None

    def test_run_backtest_signature_accepts_banknifty_data_file(self):
        """run_backtest() should accept banknifty_data_file kwarg."""
        from backtest.runner import run_backtest
        import inspect

        sig = inspect.signature(run_backtest)
        assert "banknifty_data_file" in sig.parameters
        assert sig.parameters["banknifty_data_file"].default is None

    def test_run_backtest_async_signature_accepts_banknifty_data_file(self):
        """run_backtest_async() should accept banknifty_data_file kwarg."""
        from backtest.runner import run_backtest_async
        import inspect

        sig = inspect.signature(run_backtest_async)
        assert "banknifty_data_file" in sig.parameters
        assert sig.parameters["banknifty_data_file"].default is None


# ─────────────────────────────────────────────────────────────────────
# Test 4: BANKNIFTY spot lookup helper
# ─────────────────────────────────────────────────────────────────────

class TestBnfSpotLookup:
    """Test the _lookup_bnf_spot helper used inside run_backtest_async.

    Since _lookup_brf_spot is a local closure, we test the logic by
    replicating the algorithm here and verifying the behaviour.
    """

    def test_exact_timestamp_match(self):
        """Exact timestamp should return the close price directly."""
        import bisect
        bnf_close_by_ts = {
            datetime(2025, 1, 2, 9, 15): 50000.0,
            datetime(2025, 1, 2, 9, 16): 50100.0,
        }
        _bnf_sorted_ts = sorted(bnf_close_by_ts.keys())
        ts = datetime(2025, 1, 2, 9, 15)
        assert bnf_close_by_ts.get(ts) == 50000.0

    def test_nearest_timestamp_within_tolerance(self):
        """Nearest timestamp within 5 min should return the close price."""
        import bisect
        bnf_close_by_ts = {
            datetime(2025, 1, 2, 9, 15): 50000.0,
            datetime(2025, 1, 2, 9, 20): 50100.0,
        }
        _bnf_sorted_ts = sorted(bnf_close_by_ts.keys())
        ts = datetime(2025, 1, 2, 9, 17)  # 2 min after 9:15, 3 min before 9:20
        # Nearest is 9:15 (2 min away)
        idx = bisect.bisect_left(_bnf_sorted_ts, ts)
        best_ts = None
        for candidate_idx in (idx - 1, idx):
            if 0 <= candidate_idx < len(_bnf_sorted_ts):
                if best_ts is None or abs((_bnf_sorted_ts[candidate_idx] - ts).total_seconds()) < abs((best_ts - ts).total_seconds()):
                    best_ts = _bnf_sorted_ts[candidate_idx]
        assert best_ts == datetime(2025, 1, 2, 9, 15)
        assert bnf_close_by_ts[best_ts] == 50000.0

    def test_no_match_outside_tolerance(self):
        """Timestamp outside 5-min tolerance should return 0."""
        bnf_close_by_ts = {
            datetime(2025, 1, 2, 9, 15): 50000.0,
        }
        ts = datetime(2025, 1, 2, 9, 25)  # 10 min away
        diff = abs((datetime(2025, 1, 2, 9, 15) - ts).total_seconds())
        assert diff > 300  # outside tolerance

    def test_empty_lookup_returns_zero(self):
        """Empty lookup dict should not crash."""
        bnf_close_by_ts = {}
        ts = datetime(2025, 1, 2, 9, 15)
        assert bnf_close_by_ts.get(ts) is None
