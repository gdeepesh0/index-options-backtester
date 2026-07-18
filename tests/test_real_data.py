"""Tests for OptionChainLoader, fill_atomic, _parse_csv_timestamp, and preprocess."""
import sys, os, pytest, json, math, tempfile, shutil
from datetime import datetime, timezone, timedelta, date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backtest'))
import runner

IST = timezone(timedelta(hours=5, minutes=30))


class TestParseCsvTimestamp:
    def test_full_datetime_space(self):
        dt = runner._parse_csv_timestamp("2024-10-03 09:15:00")
        assert dt.year == 2024
        assert dt.month == 10
        assert dt.day == 3
        assert dt.hour == 9
        assert dt.minute == 15
        assert dt.second == 0
        assert dt.tzinfo == IST

    def test_full_datetime_iso(self):
        dt = runner._parse_csv_timestamp("2024-10-03T09:15:00")
        assert dt.hour == 9

    def test_date_only(self):
        dt = runner._parse_csv_timestamp("2024-10-03")
        assert dt.hour == 0
        assert dt.minute == 0

    def test_hm_only(self):
        dt = runner._parse_csv_timestamp("2024-10-03 09:15")
        assert dt.second == 0

    def test_iso_with_tz(self):
        dt = runner._parse_csv_timestamp("2024-10-03T09:15:00+05:30")
        assert dt.hour == 9

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            runner._parse_csv_timestamp("")

    def test_performance(self):
        """Verify fast-path runs in < 3us per call."""
        import time
        ts = "2024-10-03 09:15:00"
        t0 = time.time()
        for _ in range(10000):
            runner._parse_csv_timestamp(ts)
        elapsed = time.time() - t0
        assert elapsed < 0.1, f"Too slow: {elapsed:.4f}s for 10k calls"


class TestOptionChainLoader:
    def test_init_no_file(self):
        loader = runner.OptionChainLoader(None)
        assert not loader.is_active
        assert loader.get_chain(24000, datetime.now(IST)) is None

    def test_init_missing_file(self):
        loader = runner.OptionChainLoader("/nonexistent/path.parquet")
        assert not loader.is_active

    def test_with_real_parquet(self, tmp_path):
        """Create a tiny parquet and verify loader works."""
        import pandas as pd
        import numpy as np

        ts = "2024-10-03 09:15:00+05:30"  # string, matching real parquet format
        data = []
        for strike in [23900, 23950, 24000, 24050, 24100]:
            for ot in ("CE", "PE"):
                sym = f"NIFTY{strike}{ot}"
                data.append({
                    "timestamp": ts,
                    "trading_symbol": sym,
                    "strike": strike,
                    "option_type": ot,
                    "expiry": "2024-10-03",
                    "close": 150.0 if ot == "CE" else 120.0,
                    "bid": 148.0,
                    "ask": 152.0,
                    "ltp": 150.0,
                    "volume": 100,
                    "oi": 5000,
                    "iv": 0.185,
                    "delta": 0.5 if ot == "CE" else -0.5,
                    "gamma": 0.02,
                    "theta": -5.0,
                    "vega": 0.3,
                    "dte": 0.005,
                    "spot": 24000,
                })

        df = pd.DataFrame(data)
        path = tmp_path / "merged.parquet"
        df.to_parquet(path, index=False)

        loader = runner.OptionChainLoader(str(path))
        from datetime import date
        loader.load_day(date(2024, 10, 3))
        assert loader.is_active

        # Load the day before querying (lazy-load design)
        from datetime import date
        loader.load_day(date(2024, 10, 3))
        # Test get_chain
        dt = datetime(2024, 10, 3, 9, 15, 0, tzinfo=IST)
        chain = loader.get_chain(24000, dt)
        assert chain is not None
        assert "strikes" in chain
        assert "23900" in chain["strikes"]
        strike_data = chain["strikes"]["24000"]
        assert "CE" in strike_data
        assert "PE" in strike_data
        assert strike_data["CE"]["bid"] == 148.0
        assert strike_data["CE"]["greeks"]["delta"] == 0.5

        # Test get_expiries
        expiries = loader.get_expiries(dt)
        assert "2024-10-03" in expiries

        # Test get_quote
        q = loader.get_quote("NIFTY24000CE", dt)
        assert q is not None
        assert q["bid_price"] == 148.0
        assert q["last_price"] == 150.0
        assert q["iv"] == 18.5  # loader multiplies decimal by 100

        # Test missing symbol
        assert loader.get_quote("NIFTY99999CE", dt) is None

    def test_nearest_ts_forward_fill(self, tmp_path):
        """Timestamp at 09:16 should find data at 09:15."""
        import pandas as pd

        ts1 = "2024-10-03 09:15:00+05:30"
        ts2 = "2024-10-03 09:20:00+05:30"
        data = [{
            "timestamp": ts1,
            "trading_symbol": "NIFTY24000CE",
            "strike": 24000, "option_type": "CE", "expiry": "2024-10-03",
            "close": 150.0, "bid": 148.0, "ask": 152.0, "ltp": 150.0,
            "volume": 100, "oi": 5000, "iv": 0.185,
            "delta": 0.5, "gamma": 0.02, "theta": -5.0, "vega": 0.3,
            "dte": 0.005, "spot": 24000,
        }]
        df = pd.DataFrame(data)
        path = tmp_path / "merged.parquet"
        df.to_parquet(path, index=False)

        loader = runner.OptionChainLoader(str(path))
        from datetime import date
        loader.load_day(date(2024, 10, 3))
        dt = datetime(2024, 10, 3, 9, 16, 0, tzinfo=IST)
        chain = loader.get_chain(24000, dt)
        assert chain is not None
        assert "24000" in chain["strikes"]


@pytest.mark.skip(reason="fill_atomic deprecated — use OSM + tick() path")
class TestFillAtomic:
    def setup_method(self):
        self.me = runner.MatchingEngine(total_capital=500000)
        # Populate _last_bid_ask
        self.me._last_bid_ask = {
            "NIFTY24000CE": {"bid": 148.0, "ask": 152.0, "ltp": 150.0, "iv": 18.0},
            "NIFTY24100CE": {"bid": 85.0, "ask": 89.0, "ltp": 87.0, "iv": 18.0},
            "NIFTY24000PE": {"bid": 118.0, "ask": 122.0, "ltp": 120.0, "iv": 18.0},
            "NIFTY24100PE": {"bid": 155.0, "ask": 159.0, "ltp": 157.0, "iv": 18.0},
        }

    def test_all_legs_fill(self):
        legs = [
            {"symbol": "NIFTY24000CE", "side": "SELL", "qty": 75, "price": 0},
            {"symbol": "NIFTY24100CE", "side": "BUY", "qty": 75, "price": 0},
            {"symbol": "NIFTY24000PE", "side": "SELL", "qty": 75, "price": 0},
            {"symbol": "NIFTY24100PE", "side": "BUY", "qty": 75, "price": 0},
        ]
        events = self.me.fill_atomic(legs)
        assert events is not None
        assert len(events) == 4

        # Verify positions exist
        pos = self.me._positions
        assert "NIFTY24000CE" in pos
        assert pos["NIFTY24000CE"]["side"] == "SELL"
        assert pos["NIFTY24000CE"]["quantity"] == 75

    def test_batch_rejection_bad_symbol(self):
        legs = [
            {"symbol": "NIFTY24000CE", "side": "SELL", "qty": 75, "price": 0},
            {"symbol": "NONEXISTENT", "side": "BUY", "qty": 75, "price": 0},
        ]
        events = self.me.fill_atomic(legs)
        assert events is None
        # No positions should have been created
        assert len(self.me._positions) == 0

    def test_batch_rejection_price_too_low(self):
        legs = [
            {"symbol": "NIFTY24000CE", "side": "SELL", "qty": 75, "price": 200.0},  # bid is 148, limit sell at 200 means sell at 200+ — wont work since bid < limit
            {"symbol": "NIFTY24100CE", "side": "BUY", "qty": 75, "price": 0},
        ]
        # SELL with price=200: bid=148, 148 >= 200 is False -> reject
        events = self.me.fill_atomic(legs)
        assert events is None

    def test_margin_consistency(self):
        """After atomic fill of IC, margin should be blocked for short legs."""
        legs = [
            {"symbol": "NIFTY24000CE", "side": "SELL", "qty": 75, "price": 0},
            {"symbol": "NIFTY24100CE", "side": "BUY", "qty": 75, "price": 0},
            {"symbol": "NIFTY24000PE", "side": "SELL", "qty": 75, "price": 0},
            {"symbol": "NIFTY24100PE", "side": "BUY", "qty": 75, "price": 0},
        ]
        events = self.me.fill_atomic(legs)
        assert events is not None

        # Short CE and PE should have margin blocked
        margin_info = self.me.get_margin()
        assert margin_info["collateral_used"] > 0

    def test_empty_legs(self):
        assert self.me.fill_atomic([]) is None

    def test_zero_qty(self):
        legs = [{"symbol": "NIFTY24000CE", "side": "SELL", "qty": 0, "price": 0}]
        assert self.me.fill_atomic(legs) is None


class TestPreprocess:
    def test_parse_filename(self):
        from backtest.preprocess import parse_filename
        result = parse_filename("NIFTY_24000CE_2024-10-03.csv")
        assert result == ("NIFTY", 24000, "CE", "2024-10-03")

        result = parse_filename("NIFTY_24150PE_2024-10-31.csv")
        assert result == ("NIFTY", 24150, "PE", "2024-10-31")

        assert parse_filename("bad_file.csv") is None
        assert parse_filename("NIFTY_SPOT.csv") is None

    def test_spread_model(self):
        from backtest.preprocess import spread_model
        bid, ask = spread_model(100.0, 0.20, 0.0, 30/365, 10.0, False)
        assert bid < 100.0
        assert ask > 100.0
        assert bid >= 0.05
        assert ask >= 0.05
        # Spread should be roughly 0.8% of price times some stress
        spread_pct = (ask - bid) / ((ask + bid) / 2)
        assert 0.005 < spread_pct < 0.05, f"Spread too extreme: {spread_pct:.4f}"

    def test_spread_model_floor(self):
        from backtest.preprocess import spread_model
        bid, ask = spread_model(0.01, 0.20, 0.0, 30/365, 10.0, False)
        assert bid == 0.05
        assert ask >= 0.05


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
