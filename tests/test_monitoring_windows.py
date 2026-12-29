"""Monitoring windows, usage accounting and the native knowledge-base counters."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "admin_ui"))


def _mocks(monkeypatch, module, *names):
    """The suite replaces prometheus_client by mocks, so check the calls on the metric objects."""
    from unittest.mock import MagicMock
    out = {}
    for name in names:
        m = MagicMock()
        monkeypatch.setattr(module, name, m)
        out[name] = m
    return out


def _labelled(mock):
    return [c.kwargs for c in mock.labels.call_args_list]


# ── windows ───────────────────────────────────────────────────────────────────

def test_window_defaults_and_validation():
    import database as db
    assert db.monitoring_window("") == db.DEFAULT_MONITORING_WINDOW == "24h"
    assert db.monitoring_window(None) == "24h"
    assert db.monitoring_window("1H") == "1h"
    assert db.monitoring_window("90d") == "90d"
    assert db.monitoring_window("5y; drop table") == "24h"


def test_windows_start_at_one_hour_and_step_up():
    import database as db
    seconds = [w["seconds"] for w in db.MONITORING_WINDOWS.values()]
    assert list(db.MONITORING_WINDOWS)[0] == "1h" and seconds == sorted(seconds)
    assert set(db.MONITORING_WINDOWS) == {"1h", "6h", "24h", "7d", "30d", "90d"}


def test_every_window_draws_a_readable_number_of_bars():
    import database as db
    for name, cfg in db.MONITORING_WINDOWS.items():
        bars = cfg["seconds"] // cfg["step"]
        assert 12 <= bars <= 30, (name, bars)


def test_series_has_a_bucket_for_every_step_and_zero_when_empty():
    import database as db
    step, end = 300, 1_000_000
    start = end - 3600
    rows = [{"t": (end // step) * step, "requests": 4, "tokens": 99, "errors": 1}]
    series = db._fill_buckets(rows, start, end, step)
    assert len(series) in (12, 13)
    assert all(b["t"] % step == 0 for b in series)
    assert series[-1] == {"t": (end // step) * step, "requests": 4, "tokens": 99, "errors": 1}
    assert sum(b["requests"] for b in series) == 4
    assert all(b["requests"] == 0 for b in series[:-1])


# ── usage accounting ──────────────────────────────────────────────────────────

def test_usage_row_is_counted_for_every_mode(monkeypatch):
    from services import tracking
    m = _mocks(monkeypatch, tracking, "PROM_USAGE_REQUESTS", "PROM_USAGE_TOKENS", "PROM_USAGE_DURATION")
    tracking._count_usage("m@n", "native_enriched", 100, 40, "ok", False, 2500)
    assert _labelled(m["PROM_USAGE_REQUESTS"]) == [{"mode": "native_enriched", "status": "ok", "cache_hit": "false"}]
    m["PROM_USAGE_REQUESTS"].labels.return_value.inc.assert_called_once_with()
    assert {c["token_type"] for c in _labelled(m["PROM_USAGE_TOKENS"])} == {"prompt", "completion"}
    m["PROM_USAGE_DURATION"].labels.return_value.observe.assert_called_once_with(2.5)


def test_usage_without_tokens_or_latency_counts_only_the_request(monkeypatch):
    from services import tracking
    m = _mocks(monkeypatch, tracking, "PROM_USAGE_REQUESTS", "PROM_USAGE_TOKENS", "PROM_USAGE_DURATION")
    tracking._count_usage("m", "tool_passthrough", 0, 0, "error", True, None)
    assert _labelled(m["PROM_USAGE_REQUESTS"]) == [{"mode": "tool_passthrough", "status": "error", "cache_hit": "true"}]
    m["PROM_USAGE_TOKENS"].labels.assert_not_called()
    m["PROM_USAGE_DURATION"].labels.assert_not_called()


def test_usage_accounting_never_raises(monkeypatch):
    from services import tracking
    tracking._count_usage(None, None, None, None, None, False, None)   # missing values
    tracking._count_usage("m", "x" * 500, 1, 1, "y" * 500, True, -5)   # oversize labels, bad latency
    boom = _mocks(monkeypatch, tracking, "PROM_USAGE_REQUESTS")["PROM_USAGE_REQUESTS"]
    boom.labels.side_effect = RuntimeError("registry broken")
    tracking._count_usage("m", "auto", 1, 1, "ok", False, 10)          # must not propagate


def test_label_series_are_created_at_import(monkeypatch):
    import metrics
    m = _mocks(monkeypatch, metrics, "PROM_AGENT_CACHE", "PROM_AGENT_WRITEBACK", "PROM_AGENT_KB", "PROM_USAGE_REQUESTS")
    metrics._init_series()
    assert {"path": "openai", "result": "hit"} in _labelled(m["PROM_AGENT_CACHE"])
    assert {"path": "anthropic", "result": "timeout"} in _labelled(m["PROM_AGENT_CACHE"])
    assert {"path": "native", "result": "delivered"} in _labelled(m["PROM_AGENT_KB"])
    assert {"path": "tool", "result": "timeout"} in _labelled(m["PROM_AGENT_KB"])
    assert any(c["mode"] == "native_enriched" for c in _labelled(m["PROM_USAGE_REQUESTS"]))


# ── knowledge base counters ───────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("graph,exc,expected,attached", [
    ('{"subject": "a"}', None, "delivered", "kb"),
    ("", None, "empty", "none"),
    (None, RuntimeError("neo4j down"), "error", "none"),
    (None, asyncio.TimeoutError(), "timeout", "none"),
])
async def test_native_knowledge_lookup_is_counted(monkeypatch, graph, exc, expected, attached):
    from services.pipeline import native_context

    async def fake_cache(*a, **kw):
        return ""

    async def fake_graph(query, tenants):
        if exc:
            raise exc
        return graph

    async def noop(*a, **kw):
        return None

    m = _mocks(monkeypatch, native_context, "PROM_AGENT_KB", "PROM_AGENT_KB_CHARS", "PROM_AGENT_ATTACHED")
    monkeypatch.setattr(native_context, "agent_cache_lookup", fake_cache)
    monkeypatch.setattr(native_context, "_graph_evidence", fake_graph)
    monkeypatch.setattr(native_context, "_record_stage", noop)
    monkeypatch.setattr(native_context, "request_tenant_ids", lambda u, p: [f"user:{u}"])
    monkeypatch.setattr(native_context.state, "redis_client", None, raising=False)
    monkeypatch.setattr(native_context.state, "agent_cache_collection", None, raising=False)
    body = {"messages": [{"role": "user", "content": "Welche Version von Caddy ist die neueste?"}]}
    await native_context.enrich_native_messages(body, model="m", user_id="u1", permissions={}, api="openai", trace_id="t")
    assert _labelled(m["PROM_AGENT_KB"]) == [{"path": "native", "result": expected}]
    assert _labelled(m["PROM_AGENT_ATTACHED"]) == [{"api": "openai", "attached": attached}]
    assert bool(m["PROM_AGENT_KB_CHARS"].labels.called) is (expected == "delivered")


@pytest.mark.asyncio
async def test_tool_path_knowledge_lookup_is_counted(monkeypatch):
    from services import agent_enrichment
    m = _mocks(monkeypatch, agent_enrichment, "PROM_AGENT_KB", "PROM_AGENT_KB_CHARS")

    class FakeGraph:
        driver = None

        async def query_context(self, q, domains, tenant_ids=None):
            return "fact one\nfact two"

    class FakeRedis:
        def __init__(self): self.store = {}
        async def get(self, k): return self.store.get(k)
        async def setex(self, k, ttl, v): self.store[k] = v; return True

    redis = FakeRedis()
    ctx = await agent_enrichment.agent_graph_context("caddy version", ["user:u"], "s", redis, FakeGraph(), 5000, 2.0, "u")
    assert "fact one" in ctx
    assert _labelled(m["PROM_AGENT_KB"]) == [{"path": "tool", "result": "delivered"}]
    assert _labelled(m["PROM_AGENT_KB_CHARS"]) == [{"path": "tool"}]
    # the second identical question is served from the L2 cache
    await agent_enrichment.agent_graph_context("caddy version", ["user:u"], "s", redis, FakeGraph(), 5000, 2.0, "u")
    assert _labelled(m["PROM_AGENT_KB"])[-1] == {"path": "tool", "result": "cached"}

    class SlowGraph(FakeGraph):
        async def query_context(self, *a, **kw):
            await asyncio.sleep(1)

    assert await agent_enrichment.agent_graph_context("other", [], "s", FakeRedis(), SlowGraph(), 5000, 0.05, "u") == ""
    assert _labelled(m["PROM_AGENT_KB"])[-1] == {"path": "tool", "result": "timeout"}
