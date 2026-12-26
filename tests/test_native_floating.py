"""Floating selection for a model reachable through several endpoints, and model-list refresh gating."""
import asyncio
import json
import time

import pytest

import state
from admin_ui import endpoint_monitor as em
from services.pipeline import native_proxy as np_


class FakeRedis:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get(self, key):
        return self.data.get(key)

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    async def expire(self, key, ttl):
        return True


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(np_, "URL_MAP", {"A": "http://a.local:11434", "B": "http://b.local:11434"})
    monkeypatch.setattr(np_, "TOKEN_MAP", {})
    monkeypatch.setattr(np_, "API_TYPE_MAP", {})
    monkeypatch.setattr(np_, "TIMEOUT_MAP", {})
    monkeypatch.setattr(state, "redis_client", FakeRedis(), raising=False)
    return monkeypatch


def conns(**kw):
    return json.dumps({n: {"url": f"https://{n}.example/v1", "api_key": "k", "models_cache": [{"id": "m"}]} for n in kw})


def run(coro):
    return asyncio.run(coro)


def patch_inference(monkeypatch, listed=None, pick=None):
    import services.inference as inf
    async def avail(node):
        return None if listed is None else listed.get(node)
    async def select(model, names, user_id="", priority="normal", request_state=None):
        return {"name": pick if pick in names else names[0]}
    monkeypatch.setattr(inf, "_get_available_models", avail)
    monkeypatch.setattr(inf, "_select_node", select)


def test_pinned_request_unchanged(env):
    patch_inference(env)
    perms = {"model_endpoint": ["m@A", "m@B"]}
    assert run(np_.resolve_native_floating("m", "B", {}, perms))["node"] == "B"


def test_floating_uses_select_node_among_admin_hosts(env):
    patch_inference(env, pick="B")
    perms = {"model_endpoint": ["m@A", "m@B"]}
    assert run(np_.resolve_native_floating("m", None, {}, perms, user_id="u"))["node"] == "B"


def test_floating_drops_host_without_the_model(env):
    patch_inference(env, listed={"A": frozenset({"other"}), "B": frozenset({"m"})}, pick="A")
    perms = {"model_endpoint": ["m@A", "m@B"]}
    assert run(np_.resolve_native_floating("m", None, {}, perms))["node"] == "B"


def test_unreachable_host_list_is_not_a_veto(env):
    patch_inference(env, listed=None, pick="A")
    perms = {"model_endpoint": ["m@A", "m@B"]}
    assert run(np_.resolve_native_floating("m", None, {}, perms))["node"] == "A"


def test_admin_host_preferred_over_private_connection(env):
    patch_inference(env, pick="A")
    ctx = {"user_connections_json": conns(prov=1)}
    perms = {"model_endpoint": ["m@A"]}
    assert run(np_.resolve_native_floating("m", None, ctx, perms))["node"] == "A"


def test_private_connection_marked_down_is_skipped(env):
    patch_inference(env)
    state.redis_client.data["moe:conn_health:u:p1"] = "0"
    ctx = {"user_connections_json": conns(p1=1, p2=1)}
    got = run(np_.resolve_native_floating("m", None, ctx, {}, user_id="u"))
    assert got["node"] == "p2" and got["_user_conn"]


def test_private_connections_rotate(env):
    patch_inference(env)
    ctx = {"user_connections_json": conns(p1=1, p2=1)}
    seen = {run(np_.resolve_native_floating("m", None, ctx, {}, user_id="u"))["node"] for _ in range(4)}
    assert seen == {"p1", "p2"}


def test_all_down_falls_back_to_first_candidate(env):
    patch_inference(env)
    state.redis_client.data.update({"moe:conn_health:u:p1": "0", "moe:conn_health:u:p2": "0"})
    ctx = {"user_connections_json": conns(p1=1, p2=1)}
    assert run(np_.resolve_native_floating("m", None, ctx, {}, user_id="u"))["node"] == "p1"


def test_local_only_excludes_external_connections(env):
    patch_inference(env, pick="A")
    ctx = {"user_connections_json": conns(p1=1), "local_only_routing": "1"}
    perms = {"model_endpoint": ["m@A"], "local_only": True}
    got = run(np_.resolve_native_floating("m", None, ctx, perms))
    assert got["node"] == "A"


def test_single_candidate_and_none(env):
    patch_inference(env)
    assert run(np_.resolve_native_floating("m", None, {}, {"model_endpoint": ["m@A"]}))["node"] == "A"
    assert run(np_.resolve_native_floating("nope", None, {}, {})) is None


def test_resolve_native_endpoint_keeps_static_precedence(env):
    perms = {"model_endpoint": ["m@B", "m@A"]}
    assert np_.resolve_native_endpoint("m", None, {}, perms)["node"] == "B"


NOW = time.time()


def cn(n, age=0):
    return {"models_cache": json.dumps([{"id": str(i)} for i in range(n)]), "updated_at": NOW - age}


def test_refresh_when_count_differs():
    assert em.models_cache_needs_refresh(cn(3), {"ok": True, "model_count": 5}, NOW, 21600)


def test_no_refresh_when_equal_and_fresh():
    assert not em.models_cache_needs_refresh(cn(3), {"ok": True, "model_count": 3}, NOW, 21600)


def test_refresh_when_equal_but_old():
    assert em.models_cache_needs_refresh(cn(3, age=30000), {"ok": True, "model_count": 3}, NOW, 21600)


def test_age_check_can_be_disabled():
    assert not em.models_cache_needs_refresh(cn(3, age=10**6), {"ok": True, "model_count": 3}, NOW, 0)


def test_outage_never_triggers_refresh():
    assert not em.models_cache_needs_refresh(cn(3), {"ok": False, "model_count": None}, NOW, 21600)


def test_iso_string_timestamp_is_understood():
    from datetime import datetime, timezone
    c = {"models_cache": "[]", "updated_at": datetime.fromtimestamp(NOW - 100, timezone.utc).isoformat()}
    assert not em.models_cache_needs_refresh(c, {"ok": True, "model_count": 0}, NOW, 21600)
