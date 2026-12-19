"""Backend chain of web_search: cache, circuit breaker, direct APIs, order."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import web_search as ws


class FakeRedis:
    def __init__(self):
        self.d = {}

    async def get(self, k):
        return self.d.get(k)

    async def setex(self, k, ttl, v):
        self.d[k] = v

    async def exists(self, k):
        return int(k in self.d)

    async def incr(self, k):
        self.d[k] = int(self.d.get(k, 0)) + 1
        return self.d[k]

    async def expire(self, k, ttl):
        return True

    async def delete(self, k):
        self.d.pop(k, None)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture
def rig(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(ws, "_redis", lambda: r)
    monkeypatch.setattr(ws, "_DIRECT_ENABLED", True)
    return r


def _empty_searx():
    s = MagicMock()
    s.results.return_value = []
    s.run.return_value = ""
    return s


def _hit_searx():
    s = MagicMock()
    s.results.return_value = [{"snippet": "x", "title": "T", "link": "https://example.org/a"}]
    return s


def test_searxng_hit_is_cached_and_second_call_skips_backend(rig):
    s = _hit_searx()
    first = _run(ws._web_search_with_citations("some query", s))
    again = _run(ws._web_search_with_citations("  SOME   query ", s))
    assert first == again and s.results.call_count == 1


def test_direct_api_answers_when_searxng_is_empty(rig, monkeypatch):
    monkeypatch.setitem(ws._DIRECT, "wikipedia", AsyncMock(return_value=[
        {"title": "Canberra", "snippet": "Canberra is the capital", "link": "https://en.wikipedia.org/wiki/Canberra"}]))
    out = _run(ws._web_search_with_citations("capital of australia", _empty_searx(), ddg_fallback=False))
    assert out.startswith("[SEARCH-FALLBACK:wikipedia]") and "Canberra" in out


def test_ddg_is_last_resort_after_direct_apis(rig, monkeypatch):
    monkeypatch.setitem(ws._DIRECT, "wikipedia", AsyncMock(return_value=[]))
    monkeypatch.setattr(ws, "_ddg_search_with_citations", AsyncMock(return_value="[1] d\n\nSources:\n[1] s"))
    out = _run(ws._web_search_with_citations("zzz", _empty_searx()))
    assert out.startswith("[DDG-FALLBACK]")


def test_failing_backend_opens_breaker_and_is_skipped(rig, monkeypatch):
    failing = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setitem(ws._DIRECT, "wikipedia", failing)
    for i in range(5):
        _run(ws._web_search_with_citations(f"query {i}", None, ddg_fallback=False))
    assert failing.call_count == ws._BREAKER_FAILS   # breaker opened, later calls skipped


def test_searxng_breaker_skips_blocked_instance(rig, monkeypatch):
    monkeypatch.setitem(ws._DIRECT, "wikipedia", AsyncMock(return_value=[]))
    s = _empty_searx()
    for i in range(5):
        _run(ws._web_search_with_citations(f"q{i}", s, ddg_fallback=False))
    assert s.results.call_count == ws._BREAKER_FAILS


def test_direct_order_by_query_type():
    assert ws._direct_order("grafana loki latest release")[:1] == ["github"]
    assert ws._direct_order("attention paper")[0] == "arxiv"
    assert ws._direct_order("hauptstadt von australien") == ["wikipedia"]
    assert ws._direct_order("python asyncio gather error")[-1] == "wikipedia"


def test_fresh_queries_get_short_ttl(rig, monkeypatch):
    ttls = {}
    orig = rig.setex

    async def spy(k, ttl, v):
        ttls[k] = ttl
        await orig(k, ttl, v)
    rig.setex = spy
    s = _hit_searx()
    _run(ws._web_search_with_citations("nomad latest release", s))
    _run(ws._web_search_with_citations("history of rome", s))
    assert sorted(ttls.values()) == [ws._CACHE_TTL_FRESH_S, ws._CACHE_TTL_S]
