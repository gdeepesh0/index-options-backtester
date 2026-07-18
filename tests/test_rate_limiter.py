import pytest
"""RateLimiter + TWAP tests."""
import sys,os,time,threading
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy as st
# Save real time functions before e2e monkey-patches them
_real_monotonic=time.monotonic;_real_time=time.time

class TestRateLimiter:
    def setup_method(self):
        time.monotonic=_real_monotonic;time.time=_real_time
        cfg=dict(st.CFG);cfg["RATE_LIMITS"]=dict(st.CFG["RATE_LIMITS"]);cfg["RATE_LIMITS"]["throttle_duration_sec"]=1
        self.rl=st.RateLimiter(cfg)

    def test_consume_orders_bucket(self):
        for _ in range(10): assert self.rl.consume("orders") is True
        assert self.rl.consume("orders") is False

    def test_consume_nontrade_bucket(self):
        for _ in range(20): assert self.rl.consume("nontrade") is True
        assert self.rl.consume("nontrade") is False

    def test_throttle_blocks_consumption(self):
        self.rl.throttle();assert self.rl.consume("orders") is False
        # Expire the throttle window deterministically. We can't rely on a real
        # time.sleep here: other suites (e2e/backtest) install patches that
        # monkeypatch time.sleep into a no-op for the rest of the session, so a
        # wall-clock sleep would never actually cross the throttle window.
        self.rl._tu = time.monotonic() - 1
        assert self.rl.consume("orders") is True

    def test_available_returns_min_tokens(self):
        n=self.rl.available("orders");assert 0<n<=10

    def test_refill_after_long_pause(self):
        for _ in range(10): self.rl.consume("orders")
        assert self.rl.available("orders")==0
        self.rl._ls-=15;self.rl._refill()
        assert self.rl.available("orders")>0

    def test_livedata_bucket_refills(self):
        for _ in range(10): self.rl.consume("livedata")
        assert self.rl.available("livedata")==0
        self.rl._ls-=2;self.rl._refill()
        assert self.rl.available("livedata")>0

class TestTWAP:
    def setup_method(self): self.tw=st.TWAP(st.CFG)

    def test_slice_qty_exact_division(self):
        assert self.tw.slice_qty(195)==[39,39,39,39,39]

    def test_slice_qty_remainder(self):
        q=self.tw.slice_qty(67);assert sum(q)==67;assert len(q)==5
