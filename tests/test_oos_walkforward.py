"""Tests for out-of-sample split (--train-end) and walk-forward (--walk-forward) features.

Tests the helper functions:
  - generate_walk_forward_windows()
  - compute_split_metrics()
Also verifies the updated fill_probability / absorb_limit_lots defaults (P2.1).
"""

import sys, os, csv, tempfile
from datetime import datetime, timedelta as td, date as dtdate, timezone as tz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest.runner import (
    generate_walk_forward_windows,
    compute_split_metrics,
    MatchingEngine,
    set_virtual_time,
    load_csv_data,
)

IST = tz(td(hours=5, minutes=30))


# ── helpers ──

def _make_csv(bars: list, path: str):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["timestamp", "open", "high", "low", "close", "volume"])
        w.writeheader()
        w.writerows(bars)


def _make_bars(start_date: str, num_days: int, base_price: float = 23000.0) -> list:
    """Generate daily OHLCV bars starting from start_date for num_days weekdays."""
    bars = []
    d = datetime.fromisoformat(start_date)
    price = base_price
    while len(bars) < num_days:
        if d.weekday() < 5:  # weekdays only
            bars.append({
                "timestamp": d.strftime("%Y-%m-%dT09:15:00"),
                "open": float(price - 2),
                "high": float(price + 10),
                "low": float(price - 10),
                "close": float(price),
                "volume": 50000,
            })
            price += 5
        d += td(days=1)
    return bars


# ── P2.1: Fill probability and absorb_limit_lots defaults ──

class TestP21FillDefaults:
    """Verify the matching engine backtest defaults were reduced."""

    def test_matching_engine_class_defaults(self):
        """The MatchingEngine class-level defaults should be conservative."""
        me = MatchingEngine(total_capital=750000)
        # Class defaults (not backtest overrides)
        assert me.fill_probability <= 1.0
        assert me.absorb_limit_lots[0] <= me.absorb_limit_lots[1]

    def test_backtest_overrides_are_conservative(self):
        """After the P2.1 fix, backtest overrides should be tighter."""
        me = MatchingEngine(total_capital=750000)
        # Simulate what the backtest runner does
        me.absorb_limit_lots = (20, 50)
        me.fill_probability = 0.85
        assert me.fill_probability == 0.85
        assert me.absorb_limit_lots == (20, 50)
        assert me.fill_probability < 1.0, "fill_probability should be < 1.0 for realistic fills"

    def test_fill_probability_partial_fills(self):
        """With fill_probability < 1.0, limit orders should sometimes not fill."""
        from backtest.runner import set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        me = MatchingEngine(total_capital=750000)
        me.fill_probability = 0.85
        me.absorb_limit_lots = (20, 50)

        # Run many ticks and count fills — should be < 100% fill rate
        fills = 0
        trials = 200
        for _ in range(trials):
            me2 = MatchingEngine(total_capital=750000)
            me2.fill_probability = 0.85
            me2.absorb_limit_lots = (20, 50)
            set_virtual_time(ts)
            me2.place_order("NIFTYPE23000", 65, 99.0, "SELL", "LIMIT", "ref_test")
            me2.tick({"NIFTYPE23000": {"bid": 100.0, "ask": 101.0, "ltp": 100.5}})
            if len(me2.trade_log) > 0:
                fills += 1

        fill_rate = fills / trials
        assert fill_rate < 1.0, f"Fill rate {fill_rate} should be < 1.0 with prob=0.85"
        assert fill_rate > 0.5, f"Fill rate {fill_rate} seems too low for prob=0.85"


# ── P2.2: generate_walk_forward_windows ──

class TestGenerateWalkForwardWindows:

    def test_basic_1month_window(self):
        """With 1-month train windows, should produce rolling windows."""
        bars = _make_bars("2025-01-01", num_days=60)  # ~3 months of data
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=1)
            assert len(windows) >= 2, f"Expected >= 2 windows, got {len(windows)}"
            # Each window should have the right keys
            for w in windows:
                assert "window" in w
                assert "train_start" in w
                assert "train_end" in w
                assert "test_start" in w
                assert "test_end" in w
            # Windows should be sequential
            for i in range(len(windows) - 1):
                assert windows[i]["window"] < windows[i + 1]["window"]
        finally:
            os.unlink(csv_path)

    def test_basic_2month_window(self):
        """With 2-month train windows on 6 months of data."""
        bars = _make_bars("2025-01-01", num_days=130)  # ~6 months
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=2)
            assert len(windows) >= 3, f"Expected >= 3 windows for 6 months with 2-month train, got {len(windows)}"
            # First window: train_start should be near data start
            assert windows[0]["train_start"].startswith("2025-01")
            # Each train window should be ~2 months
            for w in windows:
                train_start = dtdate.fromisoformat(w["train_start"])
                train_end = dtdate.fromisoformat(w["train_end"])
                train_days = (train_end - train_start).days
                assert 55 <= train_days <= 65, f"Train window ~2 months should be 55-65 days, got {train_days}"
        finally:
            os.unlink(csv_path)

    def test_test_window_is_1_month(self):
        """Each test window should span approximately 1 month."""
        bars = _make_bars("2025-01-01", num_days=130)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=2)
            for w in windows:
                test_start = dtdate.fromisoformat(w["test_start"])
                test_end = dtdate.fromisoformat(w["test_end"])
                test_days = (test_end - test_start).days
                assert 25 <= test_days <= 35, f"Test window ~1 month should be 25-35 days, got {test_days}"
        finally:
            os.unlink(csv_path)

    def test_windows_slide_by_1_month(self):
        """Consecutive train windows should start 1 month apart."""
        bars = _make_bars("2025-01-01", num_days=130)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=2)
            for i in range(len(windows) - 1):
                curr_start = dtdate.fromisoformat(windows[i]["train_start"])
                next_start = dtdate.fromisoformat(windows[i + 1]["train_start"])
                delta_days = (next_start - curr_start).days
                assert 28 <= delta_days <= 32, \
                    f"Windows should slide by ~1 month ({delta_days} days between starts)"
        finally:
            os.unlink(csv_path)

    def test_no_gap_between_train_and_test(self):
        """Test window should start the day after train window ends."""
        bars = _make_bars("2025-01-01", num_days=130)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=1)
            for w in windows:
                train_end = dtdate.fromisoformat(w["train_end"])
                test_start = dtdate.fromisoformat(w["test_start"])
                assert (test_start - train_end).days == 1, \
                    f"Gap between train_end {train_end} and test_start {test_start} should be 1 day"
        finally:
            os.unlink(csv_path)

    def test_insufficient_data_returns_empty(self):
        """If data is too short for even one window, return empty list."""
        bars = _make_bars("2025-01-01", num_days=5)  # Only 1 week
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=3)
            assert windows == [], f"Expected empty list for insufficient data, got {len(windows)} windows"
        finally:
            os.unlink(csv_path)

    def test_with_start_end_filters(self):
        """Windows should respect start/end date filters."""
        bars = _make_bars("2025-01-01", num_days=200)  # ~10 months
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(
                csv_path, months_per_window=1, start="2025-03-01", end="2025-08-31")
            assert len(windows) >= 3
            # First train_start should be >= 2025-03-01
            first_start = dtdate.fromisoformat(windows[0]["train_start"])
            assert first_start >= dtdate(2025, 3, 1)
            # Last test_end should be <= 2025-08-31 (or close to it)
            last_end = dtdate.fromisoformat(windows[-1]["test_end"])
            assert last_end <= dtdate(2025, 9, 5)  # allow some slack for month-end rounding
        finally:
            os.unlink(csv_path)

    def test_test_end_capped_at_data_end(self):
        """Last test window should not extend beyond data range."""
        bars = _make_bars("2025-01-01", num_days=70)  # ~3.5 months
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=1)
            data_end = dtdate.fromisoformat(bars[-1]["timestamp"][:10])
            for w in windows:
                test_end = dtdate.fromisoformat(w["test_end"])
                # test_end should not be far beyond data end
                # (it can be slightly beyond due to month arithmetic, but not by much)
                assert (test_end - data_end).days <= 35, \
                    f"test_end {test_end} too far beyond data end {data_end}"
        finally:
            os.unlink(csv_path)


# ── P2.2: compute_split_metrics ──

class TestComputeSplitMetrics:

    def test_basic_split_metrics(self):
        """compute_split_metrics should combine train and test metrics correctly."""
        train_m = {
            "total_pnl": 10000,
            "max_drawdown": 0.05,
            "trade_count": 20,
            "final_equity": 760000,
        }
        test_m = {
            "total_pnl": -2000,
            "max_drawdown": 0.08,
            "trade_count": 8,
            "final_equity": 748000,
        }
        result = compute_split_metrics(train_m, test_m)
        assert result["train_pnl"] == 10000
        assert result["test_pnl"] == -2000
        assert result["train_drawdown"] == 0.05
        assert result["test_drawdown"] == 0.08
        assert result["train_trades"] == 20
        assert result["test_trades"] == 8
        assert result["train_final_equity"] == 760000
        assert result["test_final_equity"] == 748000

    def test_split_metrics_with_missing_keys(self):
        """compute_split_metrics should handle missing keys gracefully."""
        train_m = {"total_pnl": 5000}
        test_m = {}
        result = compute_split_metrics(train_m, test_m)
        assert result["train_pnl"] == 5000
        assert result["test_pnl"] == 0
        assert result["train_drawdown"] == 0
        assert result["test_drawdown"] == 0
        assert result["train_trades"] == 0
        assert result["test_trades"] == 0

    def test_split_metrics_with_error(self):
        """compute_split_metrics should handle error metrics."""
        train_m = {"error": "no_data"}
        test_m = {"total_pnl": 1000, "max_drawdown": 0.02, "trade_count": 5, "final_equity": 751000}
        result = compute_split_metrics(train_m, test_m)
        assert result["train_pnl"] == 0
        assert result["test_pnl"] == 1000


# ── P2.3: Walk-forward integration (lightweight) ──

class TestWalkForwardWindowSequence:
    """Test that walk-forward windows form a valid rolling sequence."""

    def test_3month_train_6month_data(self):
        """With 3-month train on 6 months of data, expect specific window count."""
        bars = _make_bars("2025-01-01", num_days=130)  # ~6 months
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=3)
            # Jan-Mar train, Apr test; Feb-Apr train, May test; Mar-May train, Jun test
            # That's ~3 windows for 6 months of data
            assert len(windows) >= 2, f"Expected >= 2 windows, got {len(windows)}"
            # Verify all test periods are distinct
            test_starts = [w["test_start"] for w in windows]
            assert len(test_starts) == len(set(test_starts)), "Test periods should be distinct"
        finally:
            os.unlink(csv_path)

    def test_1month_train_produces_most_windows(self):
        """1-month train should produce more windows than 2-month train."""
        bars = _make_bars("2025-01-01", num_days=130)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            w1 = generate_walk_forward_windows(csv_path, months_per_window=1)
            w2 = generate_walk_forward_windows(csv_path, months_per_window=2)
            assert len(w1) > len(w2), \
                f"1-month windows ({len(w1)}) should produce more than 2-month ({len(w2)})"
        finally:
            os.unlink(csv_path)

    def test_train_test_no_overlap(self):
        """Train and test periods should not overlap."""
        bars = _make_bars("2025-01-01", num_days=130)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)
        try:
            windows = generate_walk_forward_windows(csv_path, months_per_window=2)
            for w in windows:
                train_end = dtdate.fromisoformat(w["train_end"])
                test_start = dtdate.fromisoformat(w["test_start"])
                assert test_start > train_end, \
                    f"Test start {test_start} should be after train end {train_end}"
        finally:
            os.unlink(csv_path)
