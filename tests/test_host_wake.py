"""Orchestrator-side wake/prefer-awake policy tests with an in-memory Valkey fake."""

import json

import pytest

from services import host_wake as hw


class Redis:
    def __init__(self):
        self.kv, self.h = {}, {}
        self.sets = []

    async def get(self, k): return self.kv.get(k)
    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        self.sets.append(k)
        return True
    async def hget(self, key, field): return self.h.get(key, {}).get(field)


def _redis(states, models=None):
    r = Redis()
    r.h[hw.INSTANCE_HOST_KEY] = {"a1": "ha", "a2": "ha", "b1": "hb"}
    for host, st in states.items():
        r.kv[hw.HOST_STATE_KEY.format(host)] = json.dumps({"state": st})
    for node, ms in (models or {}).items():
        r.kv[hw.INSTANCE_MODELS_KEY.format(node)] = json.dumps(ms)
    return r


@pytest.mark.asyncio
async def test_awake_node_is_preferred_and_nothing_is_woken():
    r = _redis({"ha": "sleeping", "hb": "up"}, {"a1": ["m"], "b1": ["m"]})
    assert await hw.prefer_awake(r, ["a1", "b1"], "m") == ["b1"]
    assert not any(k.startswith("moe:host_wake_request") for k in r.sets)


@pytest.mark.asyncio
async def test_model_only_on_sleeping_host_keeps_sleeping_candidate():
    r = _redis({"ha": "sleeping", "hb": "up"}, {"a1": ["big"], "b1": ["small"]})
    assert await hw.prefer_awake(r, ["a1", "b1"], "big") == ["a1"]


@pytest.mark.asyncio
async def test_unknown_state_or_missing_cache_counts_as_awake():
    r = _redis({"hb": "up"})                      # ha unknown to Valkey
    assert await hw.prefer_awake(r, ["a1", "b1"], "m") == ["a1", "b1"]
    r = _redis({"ha": "sleeping", "hb": "up"})    # no model cache at all -> assume b1 can serve
    assert await hw.prefer_awake(r, ["a1", "b1"], "m") == ["b1"]


@pytest.mark.asyncio
async def test_single_node_is_never_filtered():
    r = _redis({"ha": "sleeping"})
    assert await hw.prefer_awake(r, ["a1"], "m") == ["a1"]
    assert await hw.prefer_awake(None, ["a1", "b1"], "m") == ["a1", "b1"]


class Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t
    async def sleep(self, s): self.t += s


@pytest.mark.asyncio
async def test_ensure_awake_requests_wake_once_and_returns_when_up():
    r = _redis({"ha": "sleeping"})
    clk = Clock()
    orig_sleep = clk.sleep

    async def sleep(s):
        await orig_sleep(s)
        if clk.t >= 6:                      # controller finished waking
            r.kv[hw.HOST_STATE_KEY.format("ha")] = json.dumps({"state": "up"})

    await hw.ensure_awake(r, "a1", timeout_s=60, sleep=sleep, clock=clk)
    assert r.sets.count(hw.WAKE_REQUEST_KEY.format("ha")) == 1


@pytest.mark.asyncio
async def test_ensure_awake_times_out_with_typed_error():
    r = _redis({"ha": "waking"})
    clk = Clock()
    with pytest.raises(hw.HostAsleepError) as exc:
        await hw.ensure_awake(r, "a1", timeout_s=10, sleep=clk.sleep, clock=clk)
    assert exc.value.state == "waking" and clk.t <= 10 + 2
    # a waking host already has a wake in flight: no new request is stored
    assert hw.WAKE_REQUEST_KEY.format("ha") not in r.kv


@pytest.mark.asyncio
async def test_ensure_awake_is_noop_for_up_unknown_and_unmanaged():
    for states in ({"ha": "up"}, {}, {"ha": "draining"}):
        r = _redis(states)
        await hw.ensure_awake(r, "a1", timeout_s=0)
        await hw.ensure_awake(r, "unmanaged", timeout_s=0)
        assert not r.sets


@pytest.mark.asyncio
async def test_wake_budget_respects_request_deadline(monkeypatch):
    import time
    r = _redis({"ha": "sleeping"})
    r.h["moe:hosts"] = {"ha": json.dumps({"boot_timeout_s": 900})}
    assert await hw.wake_budget_s(r, "a1", None) == 900
    state = {"request_deadline_monotonic": time.monotonic() + 30}
    assert 25 < await hw.wake_budget_s(r, "a1", state) <= 30


def _managed(r, host, enabled):
    r.h.setdefault("moe:hosts", {})[host] = json.dumps({"id": host, "power_mgmt_enabled": enabled})


@pytest.mark.asyncio
async def test_only_managed_sleeping_hosts_are_wakeable_and_listable():
    r = _redis({"ha": "sleeping", "hb": "sleeping"})
    _managed(r, "ha", True)
    _managed(r, "hb", False)
    assert await hw.is_wakeable(r, "a1") is True
    assert await hw.is_wakeable(r, "b1") is False      # offline, power management off -> hidden
    r.kv[hw.HOST_STATE_KEY.format("ha")] = json.dumps({"state": "up"})
    assert await hw.is_wakeable(r, "a1") is False      # awake hosts are simply listed live
    assert await hw.node_power_managed(r, "a1") is True
    assert await hw.node_power_managed(r, "unknown-node") is False
