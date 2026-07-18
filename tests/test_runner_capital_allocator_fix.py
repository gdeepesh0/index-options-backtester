import pytest
from strategy import CapitalAllocator

def test_capital_allocator_release_with_base_id():
    """
    Regression test to ensure CapitalAllocator properly handles capital release
    using the base strategy ID instead of instantiated IDs.
    This prevents the permanent margin leak bug discovered during the Optuna tuning run.
    """
    cfg = {"TOTAL_CAPITAL": 1000000, "MAX_DEPLOYMENT_PCT": 0.5}
    ca = CapitalAllocator(cfg)
    
    # Simulate allocating capital to the base ID "CS"
    approved = ca.request("CS", 400000, 100)
    assert approved == 400000
    assert "CS" in ca._al
    assert ca._al["CS"] == 400000
    assert ca.get_available() == 100000
    
    # Simulate a runner bug where it tries to release the instantiated ID "CS_1" instead of "CS"
    # This should fail to release the actual capital allocated to "CS"
    ca.release("CS_1")
    assert "CS" in ca._al  # Still allocated!
    assert ca.get_available() == 100000
    
    # Now simulate the patched runner.py logic which splits the instantiated ID
    instantiated_id = "CS_1"
    base_id = instantiated_id.split("_")[0]
    
    ca.release(base_id)
    assert "CS" not in ca._al
    assert ca.get_available() == 500000  # Capital fully restored!
