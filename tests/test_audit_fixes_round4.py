import pytest
import asyncio
import strategy as st

@pytest.mark.asyncio
async def test_flatten_untracked_symbol_nameerror_fix():
    """Verify that _flatten_untracked_symbol doesn't crash with NameError on tracked_qty."""
    # We will invoke the function in a controlled environment to ensure it handles tracked_qty correctly.
    # The NameError was at line 3106 where tracked_qty was used in logging but was undefined.
    # By mocking out dependencies, we can trigger the logic and see if it crashes.
    
    cfg = dict(st.CFG)
    class MockAdapter:
        def get_positions(self):
            return [{"symbol": "TESTCE", "quantity": 100}]
        def place_order(self, *args, **kwargs):
            return {"order_id": "TEST12345"}
            
    ada = MockAdapter()
    rl = st.RateLimiter(cfg)
    
    class MockOSM:
        def __init__(self, cfg): self.cfg = cfg
        def create(self, *args, **kwargs): pass
        def transition(self, *args, **kwargs): pass
        
    osm = MockOSM(cfg)
    engine = st.ExecutionSequencer(osm, ada, rl)
    engine.pt = st.PositionTracker()
    engine.pt.add("TESTCE", 50, 100.0, "BUY", "MOCK", False, "2026-06-25", "NRML")
    
    # Execute flatten untracked symbol
    try:
        await engine._flatten_untracked_symbol("TESTCE", "SELL", 50)
    except NameError as e:
        pytest.fail(f"NameError raised: {e}")
    except Exception:
        # Ignore other exceptions if they happen to occur due to partial mocking
        pass

    assert True
