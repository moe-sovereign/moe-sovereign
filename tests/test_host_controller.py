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
    assert [e[1] for e in r.db.events] == ["drain", "shutdown", "off"]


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
    hold = (await r.ctl.get_state("n11")).get("hold")
    assert hold == ("protected" if over.get("power_protected") else "disabled")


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
    ready = [e for e in r.db.events if e[1] == "ready"]
    assert len(ready) == 1 and "after wake command" in ready[0][2]["detail"]
    off = [e for e in r.db.events if e[1] == "off"]
    assert off and "after shutdown command" in off[0][2]["detail"]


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
async def test_loaded_but_idle_model_does_not_block_shutdown():
    r = Rig()
    r.loaded = 1                            # resident only because of Ollama's own keep_alive
    await r.ctl.tick()
    await r.advance(3000)                   # far beyond keepalive, no traffic
    assert await r.state() == hp.DRAINING


# ─── Switched socket (Home Assistant, mocked: no real switching) ─────────────

class FakePlug:
    PlugError = hc.ha_plug.PlugError

    def __init__(self, rig):
        self.rig, self.fail = rig, False

    async def turn_off(self, url, token, entity):
        self.rig.calls.append(("plug_off", entity, token))
        if self.fail:
            raise hc.ha_plug.PlugError("Home Assistant not reachable (ConnectError)")

    async def turn_on(self, url, token, entity):
        self.rig.calls.append(("plug_on", entity, token))
        if self.fail:
            raise hc.ha_plug.PlugError("Home Assistant not reachable (ConnectError)")


def _plug_rig(**over):
    r = Rig(plug_enabled=True, plug_ha_url="http://ha.local:8123", plug_entity_id="switch.buro_n11_m10",
            plug_token_enc="enc:HA-TOKEN", plug_off_delay_s=180, plug_on_delay_s=30,
            power_protected=False, **over)
    r.plug = FakePlug(r)
    r.ctl.plug = r.plug
    return r


async def _idle_until_stopping(r):
    await r.ctl.tick()
    await r.advance(700)          # draining
    await r.advance(11)           # recheck -> shutdown command
    assert r.calls[-1][0] == "shutdown" and await r.state() == hp.STOPPING


def _actions(r): return [e[1] for e in r.db.events]


@pytest.mark.asyncio
async def test_socket_is_cut_only_after_silence_plus_buffer():
    r = _plug_rig()
    await _idle_until_stopping(r)
    await r.advance(30)                                  # host stops answering -> buffer starts
    assert await r.state() == hp.SLEEPING
    await r.advance(120)                                 # 120 s < 180 s buffer
    assert not any(c[0] == "plug_off" for c in r.calls)
    await r.advance(70)                                  # buffer over
    off = [c for c in r.calls if c[0] == "plug_off"]
    assert len(off) == 1 and off[0][1] == "switch.buro_n11_m10" and off[0][2] == "HA-TOKEN"
    assert r.calls.index(off[0]) > [c[0] for c in r.calls].index("shutdown")
    await r.advance(60)
    assert len([c for c in r.calls if c[0] == "plug_off"]) == 1       # only once
    results = [e[2]["result"] for e in r.db.events if e[1] == "plug_off"]
    assert results == ["scheduled", "ok"]


@pytest.mark.asyncio
async def test_host_answering_again_discards_the_buffer_and_keeps_power():
    r = _plug_rig()
    await _idle_until_stopping(r)
    await r.advance(30)
    assert await r.state() == hp.SLEEPING
    r.up = True                                          # answers again inside the buffer
    await r.advance(60)
    await r.advance(400)
    assert not any(c[0] == "plug_off" for c in r.calls)
    assert any(e[1] == "plug_off" and e[2]["result"] == "aborted:host_answers" for e in r.db.events)


@pytest.mark.asyncio
async def test_failed_shutdown_never_touches_the_socket():
    r = _plug_rig()
    async def failing(h, pw, **kw): r.calls.append(("shutdown", pw)); return 255, "ssh failed"
    r.ctl.shutdown = failing
    await r.ctl.tick(); await r.advance(700); await r.advance(11)
    await r.advance(900)
    assert not any(c[0] == "plug_off" for c in r.calls)
    assert any(e[1] == "shutdown" and e[2]["result"].startswith("failed") for e in r.db.events)


@pytest.mark.asyncio
async def test_host_still_answering_after_shutdown_is_audited_and_socket_stays_on():
    r = _plug_rig()
    async def ineffective(h, pw, **kw): r.calls.append(("shutdown", pw)); return 0, "ok"   # host keeps running
    r.ctl.shutdown = ineffective
    await r.ctl.tick(); await r.advance(700); await r.advance(11)
    assert await r.state() == hp.STOPPING
    await r.advance(hp.STOP_GRACE_S + 20)
    assert not any(c[0] == "plug_off" for c in r.calls)
    assert any(e[1] == "plug_off" and e[2]["result"] == "skipped:host_still_answers" for e in r.db.events)


@pytest.mark.asyncio
async def test_socket_off_failure_is_retried_then_audited_without_token():
    r = _plug_rig()
    r.plug.fail = True
    await _idle_until_stopping(r)
    await r.advance(30)
    for _ in range(12):
        await r.advance(100)
    tries = [c for c in r.calls if c[0] == "plug_off"]
    assert len(tries) == hc.PLUG_MAX_TRIES
    results = [e[2]["result"] for e in r.db.events if e[1] == "plug_off"]
    assert results[-1] == "failed:giving_up"
    assert all("HA-TOKEN" not in json.dumps(e[2]) for e in r.db.events)


@pytest.mark.asyncio
async def test_wake_switches_socket_on_first_then_wakes_then_boot_counts_from_power():
    r = _plug_rig()
    await r.ctl.tick(); await r.advance(700); await r.advance(11); await r.advance(30)
    await r.advance(200)                                  # socket cut, host asleep
    assert await r.state() == hp.SLEEPING
    r.calls.clear()
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(5)
    assert [c[0] for c in r.calls] == ["plug_on"]         # power first, no wake command yet
    assert await r.state() == hp.WAKING
    await r.advance(10)
    assert [c[0] for c in r.calls] == ["plug_on"]         # NIC delay (30 s) not over
    await r.advance(30)
    assert [c[0] for c in r.calls] == ["plug_on", "wake"]
    r.up = True
    await r.advance(30)
    assert await r.state() == hp.UP


@pytest.mark.asyncio
async def test_wake_is_skipped_when_the_host_boots_by_itself_after_power_returns():
    r = _plug_rig()
    await r.ctl.tick(); await r.advance(700); await r.advance(11); await r.advance(30); await r.advance(200)
    r.calls.clear()
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(5)
    r.up = True                                           # AC-restore booted it
    await r.advance(40)
    assert [c[0] for c in r.calls] == ["plug_on"]
    assert await r.state() == hp.UP


@pytest.mark.asyncio
async def test_socket_failure_on_wake_sends_no_wake_command():
    r = _plug_rig()
    await r.ctl.tick(); await r.advance(700); await r.advance(11); await r.advance(30); await r.advance(200)
    r.calls.clear(); r.plug.fail = True
    await r.redis.set(hc.WAKE_REQUEST_KEY.format("n11"), "1")
    await r.advance(5); await r.advance(60)
    assert [c[0] for c in r.calls] == ["plug_on"]
    assert any(e[1] == "plug_on" and e[2]["result"] == "failed" for e in r.db.events)


@pytest.mark.asyncio
async def test_host_without_socket_behaves_as_before():
    r = Rig()
    await r.ctl.tick(); await r.advance(700); await r.advance(11); await r.advance(30)
    assert not any(c[0].startswith("plug") for c in r.calls)
