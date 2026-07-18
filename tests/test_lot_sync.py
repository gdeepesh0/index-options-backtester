"""Lot-size self-heal (future-proofing): every broker refreshes lot/freeze from its instrument
master at boot via the get_instrument_info() contract, or LOUDLY warns -- never silently wrong.
Fail-safe: a bad/missing broker value keeps the config lot (can't corrupt sizing)."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import strategy  # noqa: F401  (import first to resolve the broker_adapters<->strategy circular order)
from broker_adapters import BrokerAdapter


class _MockAdapter(BrokerAdapter):
    def __init__(self, cfg, info):
        self.cfg = cfg
        self._info = info

    def get_instrument_info(self, underlying):
        return self._info


def _cfg():
    return {"INDICES": {"NIFTY": {"enabled": True, "lot": 65, "freeze_quantity": 1800}}}


def test_lot_sync_updates_from_broker():
    c = _cfg()
    _MockAdapter(c, {"lot": 75, "freeze_quantity": 1900}).sync_lots_from_broker()
    assert c["INDICES"]["NIFTY"]["lot"] == 75
    assert c["INDICES"]["NIFTY"]["freeze_quantity"] == 1900


def test_lot_sync_keeps_config_when_broker_silent():
    c = _cfg()
    _MockAdapter(c, None).sync_lots_from_broker()
    assert c["INDICES"]["NIFTY"]["lot"] == 65  # kept, not silently zeroed


def test_lot_sync_failsafe_on_bad_lot():
    for bad in ({"lot": 0}, {"lot": -5}, {"lot": 99999999}, {}, {"lot": "x"}):
        c = _cfg()
        _MockAdapter(c, bad).sync_lots_from_broker()
        assert c["INDICES"]["NIFTY"]["lot"] == 65  # fail-safe: bad broker value never corrupts lot


def test_lot_sync_skips_disabled_index():
    c = {"INDICES": {"NIFTY": {"enabled": False, "lot": 65}}}
    _MockAdapter(c, {"lot": 75}).sync_lots_from_broker()
    assert c["INDICES"]["NIFTY"]["lot"] == 65


def test_base_adapter_has_sync_for_all_brokers():
    # every adapter inherits the universal sync (so no broker is silently stale)
    from broker_adapters import UpstoxAdapter, GrowwAdapter, DhanAdapter
    for A in (UpstoxAdapter, GrowwAdapter, DhanAdapter):
        assert hasattr(A, "sync_lots_from_broker")
