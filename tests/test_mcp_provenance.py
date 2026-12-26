"""MCP model endpoints: provenance of stored answers, write-back mode, federation export filter."""
import asyncio
import importlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services import agent_enrichment as ae
from services.pipeline import native_writeback
from services.pipeline.native_writeback import NativeWriteback

ANSWER = "The coolant of the plant is Velanit, changed every 24 months by the maintenance team. " * 4


async def write(**kw):
    collection = MagicMock()
    with patch("services.agent_enrichment._kafka_publish", new=AsyncMock(return_value=True)), \
         patch("services.agent_enrichment.AGENT_INGEST_JUDGE", True), \
         patch("services.agent_enrichment._agent_judge_promote", new=AsyncMock()) as judge:
        await ae.agent_writeback("Which coolant does the plant use?", ANSWER, "scope", "user:u1", "u1",
                                 "claude-haiku-5-5@mcp-claude-agent", "s1", None, collection, **kw)
        await asyncio.sleep(0)
    return collection, judge


@pytest.mark.asyncio
async def test_origin_is_stored_in_cache_metadata():
    collection, _ = await write(origin="mcp:mcp-claude-agent")
    assert collection.upsert.call_args.kwargs["metadatas"][0]["origin"] == "mcp:mcp-claude-agent"


@pytest.mark.asyncio
async def test_no_origin_key_for_ordinary_answers():
    collection, _ = await write()
    assert "origin" not in collection.upsert.call_args.kwargs["metadatas"][0]


@pytest.mark.asyncio
async def test_promote_false_never_starts_the_judge():
    _, judge = await write(origin="mcp:x", promote=False)
    judge.assert_not_called()


@pytest.mark.asyncio
async def test_promote_default_starts_the_judge():
    _, judge = await write()
    judge.assert_called_once()


@pytest.mark.asyncio
async def test_native_writeback_passes_origin_and_promote():
    body = {"messages": [{"role": "user", "content": "Which coolant does the plant use?"}]}
    collector = NativeWriteback.for_request(body, "openai", "u")
    collector.feed_event({"choices": [{"delta": {"content": ANSWER}, "finish_reason": "stop"}]})
    fake = AsyncMock()
    with patch.object(native_writeback, "agent_writeback", fake), \
         patch.object(native_writeback, "_record_stage", new=AsyncMock()):
        collector.store(chat_id="c", model="m@mcp-x", session_id="s", api_key_id="k", origin="mcp:mcp-x", promote=False)
        await asyncio.gather(*list(native_writeback._pending))
    kw = fake.call_args.kwargs
    assert kw["origin"] == "mcp:mcp-x" and kw["promote"] is False
    assert fake.call_args.args[5] == "m@mcp-x"  # source_model carries the server name into the graph


@pytest.mark.parametrize("env,expected", [(None, "full"), ("no-serve", "no-serve"), ("OFF", "off"), ("bogus", "no-serve")])
def test_write_back_mode_values(monkeypatch, env, expected):
    import config
    if env is None:
        monkeypatch.delenv("MCP_WRITEBACK_MODE", raising=False)
    else:
        monkeypatch.setenv("MCP_WRITEBACK_MODE", env)
    try:
        assert importlib.reload(config).MCP_WRITEBACK_MODE == expected
    finally:
        monkeypatch.delenv("MCP_WRITEBACK_MODE", raising=False)
        importlib.reload(config)


class FakeSession:
    def __init__(self, queries):
        self.queries = queries

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, query, params=None):
        self.queries.append(query)
        result = MagicMock()
        result.data = AsyncMock(return_value=[])
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("exclude", [True, False])
async def test_bundle_export_filters_mcp_origin(exclude):
    from graph_rag.manager import GraphRAGManager
    queries: list[str] = []
    mgr = GraphRAGManager.__new__(GraphRAGManager)
    mgr.driver = MagicMock()
    mgr.driver.session = lambda: FakeSession(queries)
    bundle = await mgr.export_knowledge_bundle(exclude_mcp=exclude)
    relations = next(q for q in queries if "type(r)" in q)
    syntheses = next(q for q in queries if "Synthesis)" in q and "RETURN s.id" in q)
    assert ("'@mcp-'" in relations) is exclude
    assert ("'@mcp-'" in syntheses) is exclude
    assert bundle["filters"]["exclude_mcp"] is exclude
