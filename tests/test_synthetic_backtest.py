"""Unit tests for the synthetic backtesting harness.

Covers: Pricing Engine, Matching Engine, MockGrowwAPI surface,
and integration (end-to-end against a tiny CSV).
"""

import sys, os, math, csv, tempfile
from datetime import datetime, timedelta as td, timezone as tz

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

IST = tz(td(hours=5, minutes=30))


# ── helpers ──

def _make_csv(bars: list[dict], path: str):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["timestamp", "open", "high", "low", "close", "volume"])
        w.writeheader()
        w.writerows(bars)


# ── Pricing Engine Tests ──

class TestPricingEngine:

    def test_black_scholes_atm(self):
        from backtest.runner import _black_scholes_price as bs
        S, K, T, r, sigma = 23000, 23000, 30 / 365.0, 0.065, 0.20
        call = bs(S, K, T, r, sigma, "CE")
        put = bs(S, K, T, r, sigma, "PE")
        parity_lhs = call - put
        q = 0.012
        parity_rhs = S * math.exp(-q * T) - K * math.exp(-r * T)
        assert abs(parity_lhs - parity_rhs) < 1.0, \
            f"Put-call parity violated: C-P={parity_lhs:.4f} vs S*e-qT - K*e-rT={parity_rhs:.4f}"
        assert call > 0
        assert put > 0
        assert abs(call - put) < 150, f"ATM call/put too far apart: {call:.2f} vs {put:.2f}"

    def test_black_scholes_deep_itm(self):
        from backtest.runner import _black_scholes_price as bs
        S, K, T, r, sigma = 23000, 20000, 30 / 365.0, 0.065, 0.20
        call = bs(S, K, T, r, sigma, "CE")
        intrinsic = S - K
        assert call > intrinsic * 0.9, f"Deep ITM call too cheap: {call:.2f} vs intrinsic {intrinsic:.2f}"

    def test_black_scholes_zero_vol(self):
        from backtest.runner import _black_scholes_price as bs
        S, K, T, r = 23000, 22500, 30 / 365.0, 0.065
        call = bs(S, K, T, r, 0.0, "CE")
        assert call == max(0, S - K), f"Zero-vol CE: {call}"
        put = bs(S, K, T, r, 0.0, "PE")
        assert put == 0.0, f"Zero-vol PE (ITM for call, OTM for put): {put}"

    def test_pricing_engine_generates_chain(self):
        from backtest.runner import PricingEngine
        engine = PricingEngine(strike_step=100, strike_range=500)
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        chain = engine.generate_chain(23000.0, ts)
        assert "strikes" in chain
        strikes = chain["strikes"]
        assert len(strikes) >= 10
        ks = sorted(int(k) for k in strikes.keys())
        assert ks[0] <= 22500
        assert ks[-1] >= 23500
        for sk, sdata in strikes.items():
            assert "CE" in sdata
            assert "PE" in sdata
            for ot in ("CE", "PE"):
                row = sdata[ot]
                assert row["bid"] > 0
                assert row["ask"] > 0
                assert row["ltp"] > 0
                assert row["bid"] <= row["ask"]

    def test_intraday_decay(self):
        from backtest.runner import PricingEngine
        engine = PricingEngine()
        ts_open = datetime(2026, 5, 27, 9, 15, 0, tzinfo=IST)
        ts_close = datetime(2026, 5, 27, 15, 30, 0, tzinfo=IST)
        ts_noon = datetime(2026, 5, 27, 12, 0, 0, tzinfo=IST)
        assert abs(engine._intraday_decay(ts_open) - 1.0) < 0.01
        assert abs(engine._intraday_decay(ts_close) - 0.85) < 0.01
        noon_decay = engine._intraday_decay(ts_noon)
        assert 0.90 < noon_decay < 0.98, f"Noon decay: {noon_decay}"

    def test_realized_vol_initial(self):
        from backtest.runner import PricingEngine
        engine = PricingEngine(base_vol=0.22)
        rv = engine.realized_vol()
        assert rv == 0.22

    def test_skew(self):
        from backtest.runner import PricingEngine
        engine = PricingEngine()
        base = 0.20
        spot = 23000.0
        iv_otm_put = engine._skew_iv(base, spot, spot - 500, "PE")
        iv_atm = engine._skew_iv(base, spot, spot, "PE")
        iv_otm_call = engine._skew_iv(base, spot, spot + 500, "CE")
        assert iv_otm_put > iv_atm, f"OTM put IV {iv_otm_put} <= ATM {iv_atm}"
        assert iv_otm_call < iv_atm or abs(iv_otm_call - iv_atm) < 0.02


# ── Matching Engine Tests ──

class TestMatchingEngine:

    def test_place_and_cancel(self):
        from backtest.runner import MatchingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        me = MatchingEngine(total_capital=750000)
        resp = me.place_order("NIFTYPE23000", 65, 100.0, "SELL", "LIMIT", "ref1")
        oid = resp["groww_order_id"]
        assert oid.startswith("mock_ord_")
        assert resp["order_status"] == "OPEN"
        cresp = me.cancel_order(oid)
        assert cresp["order_status"] == "CANCELLED"

    def test_fill_on_cross(self):
        from backtest.runner import MatchingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        me = MatchingEngine(total_capital=750000)
        me.place_order("NIFTYPE23000", 65, 98.0, "SELL", "LIMIT", "ref_sell")
        me.place_order("NIFTYPE23000", 65, 101.0, "BUY", "LIMIT", "ref_buy")
        me.fill_probability = 1.0
        me.tick({"NIFTYPE23000": {"bid": 99.0, "ask": 100.0, "ltp": 99.5}})
        assert len(me.trade_log) == 2, f"Expected 2 fills, got {len(me.trade_log)}"

    def test_market_order_fill(self):
        from backtest.runner import MatchingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        me = MatchingEngine(total_capital=750000)
        me.place_order("NIFTYPE23000", 65, 0, "SELL", "MARKET", "ref_mkt")
        me.tick({"NIFTYPE23000": {"bid": 98.0, "ask": 100.0, "ltp": 99.0}})
        assert len(me.trade_log) == 1, f"Market order should fill: {me.trade_log}"

    def test_margin_update(self):
        from backtest.runner import MatchingEngine
        me = MatchingEngine(total_capital=750000)
        m = me.get_margin()
        assert m["clear_cash"] == 750000

    def test_positions_after_fill(self):
        from backtest.runner import MatchingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        me = MatchingEngine(total_capital=750000)
        me.place_order("NIFTYPE23000", 65, 100.0, "SELL", "LIMIT", "ref1")
        me.fill_probability = 1.0
        me.absorb_limit_lots = (200, 600)  # deterministic full fills
        me.tick({"NIFTYPE23000": {"bid": 101.0, "ask": 102.0, "ltp": 101.5}})
        positions = me.get_positions("FNO")["positions"]
        assert len(positions) == 1
        assert positions[0]["credit_quantity"] == 65

    def test_cash_after_fill(self):
        from backtest.runner import MatchingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        me = MatchingEngine(total_capital=750000)
        me.place_order("NIFTYCE23000", 65, 100.0, "BUY", "LIMIT", "ref1")
        me.fill_probability = 1.0
        me.tick({"NIFTYCE23000": {"bid": 99.0, "ask": 99.5, "ltp": 99.0}})
        expected = 750000 - 99.5 * 65
        # Fill price may vary slightly due to slippage; just check cash decreased
        assert me.get_cash() < 750000
        assert me.get_cash() > 750000 - 101 * 65


# ── Mock API Surface Tests ──

class TestMockGrowwAPI:

    def test_get_access_token(self):
        from backtest.runner import MockGrowwAPI
        tok = MockGrowwAPI.get_access_token(api_key="test", totp="123456")
        assert tok == "mock_access_token_eyJhbGciOiJIUzI1NiJ9.dummy"

    def test_place_order_shape(self):
        from backtest.runner import MockGrowwAPI, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        api = MockGrowwAPI("test_token")
        resp = api.place_order(
            trading_symbol="NIFTYPE23000", quantity=65, price=100.0,
            transaction_type="SELL", order_type="LIMIT", validity="DAY",
            exchange="NSE", segment="FNO", product="NRML",
            order_reference_id="ref_test")
        assert resp["groww_order_id"].startswith("mock_ord_")
        assert resp["order_status"] == "OPEN"

    def test_get_positions_shape(self):
        from backtest.runner import MockGrowwAPI
        api = MockGrowwAPI("token")
        resp = api.get_positions_for_user("FNO")
        assert "positions" in resp

    def test_get_margin_shape(self):
        from backtest.runner import MockGrowwAPI
        api = MockGrowwAPI("token")
        from backtest.runner import MatchingEngine
        api._matching = MatchingEngine(750000)
        resp = api.get_available_margin_details()
        assert resp["clear_cash"] == 750000
        assert "fno_margin_details" in resp

    def test_get_expiries(self):
        from backtest.runner import MockGrowwAPI, PricingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        api = MockGrowwAPI("token")
        api._pricing = PricingEngine()
        api._current_bar_idx = 0
        api._csv_bars = [{"timestamp": "2026-05-27T10:00:00", "close": 23000}]
        resp = api.get_expiries("NSE", "NIFTY")
        assert "expiries" in resp
        assert len(resp["expiries"]) >= 2
        assert resp[0] == resp["expiries"][0]

    def test_get_quote_index(self):
        from backtest.runner import MockGrowwAPI, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        api = MockGrowwAPI("token")
        api._current_bar_idx = 0
        api._csv_bars = [{"timestamp": "2026-05-27T10:00:00",
                          "open": 23000, "high": 23050, "low": 22950,
                          "close": 23010, "volume": 50000}]
        q = api.get_quote("NIFTY", "NSE", "CASH")
        assert q["last_price"] == 23010
        assert q["open"] == 23000

    def test_get_option_chain(self):
        from backtest.runner import MockGrowwAPI, PricingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        api = MockGrowwAPI("token")
        api._pricing = PricingEngine()
        api._current_bar_idx = 0
        api._csv_bars = [{"timestamp": "2026-05-27T10:00:00", "close": 23000}]
        chain = api.get_option_chain("NSE", "NIFTY", "2026-06-04")
        assert len(chain["strikes"]) > 0

    def test_get_all_instruments(self):
        from backtest.runner import MockGrowwAPI, PricingEngine, set_virtual_time
        ts = datetime(2026, 5, 27, 10, 0, 0, tzinfo=IST)
        set_virtual_time(ts)
        api = MockGrowwAPI("token")
        api._pricing = PricingEngine()
        api._current_bar_idx = 0
        api._csv_bars = [{"timestamp": "2026-05-27T10:00:00", "close": 23000}]
        instruments = api.get_all_instruments()
        assert len(instruments) > 0
        nifty_rows = instruments[instruments["trading_symbol"] == "NIFTY"]
        assert len(nifty_rows) == 1


# ── Mock Feed Tests ──

class TestMockGrowwFeed:

    def test_subscribe_returns_true(self):
        from backtest.runner import MockGrowwFeed
        feed = MockGrowwFeed()
        assert feed.subscribe_fno_order_updates() is True
        assert feed.subscribe_fno_position_updates() is True

    def test_push_tick_triggers_callback(self):
        from backtest.runner import MockGrowwFeed
        feed = MockGrowwFeed()
        received = []
        def cb(meta):
            received.append(feed.get_index_value())
        feed.subscribe_index_value([], on_data_received=cb)
        feed.push_tick({"NSE": {"CASH": {"26009": {"value": 23000}}}})
        assert len(received) > 0
        assert received[0]["NSE"]["CASH"]["26009"]["value"] == 23000


# ── Integration Test ──

class TestIntegration:

    def test_small_csv_run(self):
        from backtest.runner import run_backtest

        bars = []
        for i in range(5):
            ts = datetime(2025, 5, 15, 9, 15 + i, 0, tzinfo=IST)
            spot = 23000 + i * 10
            bars.append({
                "timestamp": ts.isoformat(),
                "open": float(spot - 2), "high": float(spot + 5),
                "low": float(spot - 5), "close": float(spot),
                "volume": 50000,
            })

        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            csv_path = f.name
            _make_csv(bars, csv_path)

        try:
            metrics = run_backtest(csv_path)
            assert "error" not in metrics, f"Got error: {metrics.get('error')}"
            assert metrics["start_equity"] == 150000
            assert metrics["final_equity"] > 0
        finally:
            os.unlink(csv_path)

