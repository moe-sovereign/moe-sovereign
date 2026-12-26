"""Background work (judge, graph extraction) wakes a sleeping host instead of failing with a connection error."""
import json

import pytest

from services import host_wake as hw


class Redis:
    def __init__(self, state, managed=True):
        self.kv = {hw.HOST_STATE_KEY.format("ha"): json.dumps({"state": state})}
        self.h = {hw.INSTANCE_HOST_KEY: {"n1": "ha"},
                  "moe:hosts": {"ha": json.dumps({"power_mgmt_enabled": managed, "boot_timeout_s": 600})}}

    async def get(self, k): return self.kv.get(k)
    async def hget(self, key, field): return self.h.get(key, {}).get(field)


@pytest.fixture
def woken(monkeypatch):
    calls = []

    async def fake_ensure(redis_cli, node, *, timeout_s, **kw):
        calls.append((node, timeout_s))

    monkeypatch.setattr(hw, "ensure_awake", fake_ensure)
    return calls


@pytest.mark.asyncio
async def test_sleeping_managed_host_is_woken_within_its_boot_timeout(woken):
    await hw.wake_for_background(Redis("sleeping"), "n1", what="the judge")
    assert woken == [("n1", 600.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("state,managed", [("up", True), ("sleeping", False)])
async def test_running_or_unmanaged_host_is_left_alone(woken, state, managed):
    await hw.wake_for_background(Redis(state, managed), "n1", what="the judge")
    assert woken == []


@pytest.mark.asyncio
async def test_missing_node_or_valkey_does_nothing(woken):
    await hw.wake_for_background(Redis("sleeping"), "", what="the judge")
    await hw.wake_for_background(None, "n1", what="the judge")
    await hw.wake_for_background(Redis("sleeping"), "unknown-node", what="the judge")
    assert woken == []


@pytest.mark.asyncio
async def test_host_that_stays_down_raises_a_typed_error(monkeypatch):
    async def never_up(redis_cli, node, *, timeout_s, **kw):
        raise hw.HostAsleepError(node, "sleeping")

    monkeypatch.setattr(hw, "ensure_awake", never_up)
    with pytest.raises(hw.HostAsleepError):
        await hw.wake_for_background(Redis("sleeping"), "n1", what="graph extraction")
