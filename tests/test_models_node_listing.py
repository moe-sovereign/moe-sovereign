"""/v1/models must not pay one timeout per unreachable node and request."""
import asyncio

import pytest

from routes import models as models_route


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for cache in ("_node_listing_cache", "_node_listing_failed", "_node_loaded_ctx_cache"):
        monkeypatch.setattr(models_route, cache, {})
    monkeypatch.setattr(models_route, "URL_MAP", {"a": "http://a/v1", "b": "http://b/v1"})


def _client(calls):
    class _Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url, **_):
            calls.append(url)
            raise ConnectionError("down")

    return _Client


def _asleep(value):
    async def asleep(_node):
        return value

    return asleep


def test_sleeping_host_is_not_contacted(monkeypatch):
    calls = []
    monkeypatch.setattr(models_route.httpx, "AsyncClient", _client(calls))
    monkeypatch.setattr(models_route, "_node_asleep", _asleep(True))
    with pytest.raises(ConnectionError):
        asyncio.run(models_route._node_model_ids("a"))
    assert asyncio.run(models_route._node_loaded_ctx("a")) == {}
    assert calls == []


def test_failed_listing_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(models_route.httpx, "AsyncClient", _client(calls))
    monkeypatch.setattr(models_route, "_node_asleep", _asleep(False))
    for _ in range(3):
        with pytest.raises(ConnectionError):
            asyncio.run(models_route._node_model_ids("a"))
    assert len(calls) == 1


def test_nodes_are_warmed_concurrently(monkeypatch):
    running = []
    peak = []

    async def listing(node):
        running.append(node)
        peak.append(len(running))
        await asyncio.sleep(0.01)
        running.remove(node)
        return []

    async def nothing(_node):
        return {}

    async def visible(_node):
        return False

    monkeypatch.setattr(models_route, "_node_model_ids", listing)
    monkeypatch.setattr(models_route, "_node_loaded_ctx", nothing)
    monkeypatch.setattr(models_route, "_node_hidden", visible)
    asyncio.run(models_route._warm_node_caches(["*@a", "*@b"], {}))
    assert max(peak) == 2
