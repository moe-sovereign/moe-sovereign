"""Sequence tests for the idle/wake controller with in-memory fakes."""

import json

import pytest

from services import host_controller as hc
from services import host_power as hp
from services import host_registry as hr


class FakeRedis:
    def __init__(self): self.kv = {}
    async def get(self, k): return self.kv.get(k)
    async def set(self, k, v): self.kv[k] = v
    async def delete(self, k): self.kv.pop(k, None)


class FakeDb:
    def __init__(self, hosts, instances):
        self.hosts, self.instances, self.events, self.models = hosts, instances, [], {}
    @staticmethod
    def decrypt_api_key(v): return v.removeprefix("enc:")
    async def list_inference_hosts(self): return [dict(h) for h in self.hosts]
    async def list_inference_instances(self): return [dict(i) for i in self.instances]
    async def log_host_power_event(self, host_id, action, **kw): self.events.append((host_id, action, kw))
    async def upsert_instance_models(self, name, models): self.models[name] = models


class Rig:
    def __init__(self, **host_over):
        host = hr.new_host(id="n11", name="N11", os_ip="10.0.0.11", ssh_user="philipp",
                           shutdown_method="ssh", wake_method="wol", wol_mac="00:23:24:56:2b:68",
                           idle_keepalive_s=600, power_mgmt_enabled=True, min_uptime_s=60,
                           boot_timeout_s=900, bmc_password_enc="enc:pw")
        host.update(host_over)
        inst = {"name": "N11-M10", "host_id": "n11", "port": 11434, "scheme": "http",
                "path_suffix": "/v1", "url_override": "", "token": "ollama",
                "idle_keepalive_s": None, "sort_order": 0, "settings": {"api_type": "ollama"}}
        self.t = 1_000_000.0
        self.up = True
        self.loaded = 0
        self.expires = "e0"
        self.calls = []
        self.redis, self.db = FakeRedis(), FakeDb([host], [inst])

        async def tcp(addr, port): return self.up
        async def ps(url, token):
            if not self.up:
                return None
            return {f"m{i}": self.expires for i in range(self.loaded)}
        async def tags(url, token): return [{"name": "m:1"}]
        async def shutdown(h, pw, **kw): self.calls.append(("shutdown", pw)); self.up = False; return 0, "ok"
        async def wake(h, pw, **kw): self.calls.append(("wake", pw)); self.wake_kw = kw; return 0, "sent"

        self.ctl = hc.HostController(self.db, self.redis, key_path="/k", known_hosts="/kh",
                                     clock=lambda: self.t, probe_tcp=tcp, probe_ps=ps,
                                     fetch_models=tags, shutdown=shutdown, wake=wake)

    async def state(self): return (await self.ctl.get_state("n11"))["state"]
    async def advance(self, seconds): self.t += seconds; await self.ctl.tick()


@pytest.mark.asyncio
async def test_idle_host_drains_rechecks_then_shuts_down():
    r = Rig()
    await r.ctl.tick()                      # first observation -> UP (uptime starts now)
    assert await r.state() == hp.UP
    await r.advance(700)                    # idle > keepalive since boot, > min_uptime
    assert await r.state() == hp.DRAINING and not r.calls
    await r.advance(5)                      # recheck window not yet reached
    assert await r.state() == hp.DRAINING and not r.calls
    await r.advance(10)
    assert r.calls == [("shutdown", "pw")] and await r.state() == hp.STOPPING
    await r.advance(30)                     # host is gone
    assert await r.state() == hp.SLEEPING
    assert [e[1] for e in r.db.events] == ["drain", "shutdown"]


@pytest.mark.asyncio
async def test_request_during_drain_aborts_shutdown():
    r = Rig()
    await r.ctl.tick()
    await r.advance(700)
    assert await r.state() == hp.DRAINING
    await r.redis.set(hc.LAST_USED_KEY.format("N11-M10"), str(r.t + 5))   # fresh request
    await r.advance(11)
    assert await r.state() == hp.UP and not r.calls
    assert r.db.events[-1][2]["result"].startswith("aborted:within_keepalive")


@pytest.mark.asyncio
async def test_loaded_model_aborts_shutdown():
    r = Rig()
    await r.ctl.tick()
    await r.advance(700)
    r.loaded = 1
    await r.advance(11)
    assert await r.state() == hp.UP and not r.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("over", [dict(power_protected=True), dict(power_mgmt_enabled=False)])
async def test_protected_or_disabled_host_never_shuts_down(over):
    r = Rig(**over)
    await r.ctl.tick()
    for _ in range(5):
        await r.advance(700)
    assert await r.state() == hp.UP and not r.calls


@pytest.mark.asyncio
async def test_wake_request_on_sleeping_host_then_up():
    r = Rig()
    await r.ctl.tick(); await r.advance(700); await r.advance(11); await r.advance(30)
    assert await r.state() == hp.SLEEPING
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(5)
    assert r.calls[-1] == ("wake", "pw") and await r.state() == hp.WAKING
    assert await r.redis.get(hc.WAKE_REQUEST_KEY.format("n11")) is None
    r.up = True
    await r.advance(60)
    assert await r.state() == hp.UP


@pytest.mark.asyncio
async def test_wake_request_ignored_when_host_is_up_or_unmanaged():
    r = Rig()
    await r.ctl.tick()
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(5)
    assert not [c for c in r.calls if c[0] == "wake"]
    assert await r.redis.get(hc.WAKE_REQUEST_KEY.format("n11")) is None


@pytest.mark.asyncio
async def test_wake_timeout_marks_failed_and_retries_after_cooldown():
    r = Rig()
    await r.ctl.tick(); await r.advance(700); await r.advance(11); await r.advance(30)
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(5)
    await r.advance(901)
    assert await r.state() == hp.WAKE_FAILED
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(10)                      # inside cooldown: no second attempt
    assert [c[0] for c in r.calls].count("wake") == 1
    await r.advance(130)
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(5)
    assert [c[0] for c in r.calls].count("wake") == 2


@pytest.mark.asyncio
async def test_disabled_instance_does_not_keep_host_awake():
    r = Rig()
    r.db.instances.append(dict(r.db.instances[0], name="N11-OLD", port=11435,
                               settings={"api_type": "ollama", "enabled": False}))
    await r.ctl.tick()
    await r.redis.set(hc.LAST_USED_KEY.format("N11-OLD"), str(r.t + 600))
    await r.advance(700)
    assert await r.state() == hp.DRAINING


@pytest.mark.asyncio
async def test_models_are_cached_while_up_and_survive_sleep():
    r = Rig()
    await r.ctl.tick()
    assert r.db.models["N11-M10"] == [{"name": "m:1"}]
    assert json.loads(r.redis.kv[hc.INSTANCE_MODELS_KEY.format("N11-M10")]) == ["m:1"]
    r.up = False
    await r.advance(10)
    assert "N11-M10" in r.db.models        # never cleared when the host disappears


@pytest.mark.asyncio
async def test_manual_actions_audit_and_state():
    r = Rig(power_protected=True)           # protection only blocks *automatic* shutdown
    await r.ctl.tick()
    assert (await r.ctl.manual_shutdown("n11"))[0] == 0
    assert await r.state() == hp.STOPPING and r.db.events[-1][2]["trigger"] == "manual"
    assert (await r.ctl.manual_wake("n11"))[0] == 0
    assert await r.state() == hp.WAKING


@pytest.mark.asyncio
async def test_expires_at_change_counts_as_request_and_aborts_drain():
    r = Rig()
    r.loaded = 1                            # a model is resident (keep_alive of the server)
    await r.ctl.tick()                      # baseline sample, no activity yet
    assert await r.redis.get(hc.LAST_USED_KEY.format("N11-M10")) is None
    await r.advance(30)
    assert await r.redis.get(hc.LAST_USED_KEY.format("N11-M10")) is None   # unchanged => idle
    r.expires = "e1"                        # Ollama bumped expires_at: someone used the model
    await r.advance(15)
    assert float(await r.redis.get(hc.LAST_USED_KEY.format("N11-M10"))) == r.t


@pytest.mark.asyncio
async def test_loaded_but_idle_model_still_blocks_until_ollama_unloads_it():
    r = Rig()
    r.loaded = 1
    await r.ctl.tick()
    await r.advance(3000)                   # far beyond keepalive, but the model is still loaded
    assert await r.state() == hp.UP and not r.calls
    r.loaded = 0                            # Ollama's own keep_alive expired
    await r.advance(15)
    assert await r.state() == hp.DRAINING
