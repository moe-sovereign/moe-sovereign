"""The uploaded-document corpus must be readable at request time (it used to be write-only)."""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import corpus_search as cs


class _Col:
    def __init__(self):
        self.kw = None

    def query(self, **kw):
        self.kw = kw
        return {"documents": [["near chunk", "far chunk"]],
                "metadatas": [[{"source_file": "a.md", "topic": "a"}, {"source_file": "b.md"}]],
                "distances": [[0.4, 1.9]]}


def test_query_uses_query_texts_not_foreign_embeddings():
    col = _Col()
    with patch.object(cs, "_get_collection", return_value=col):
        hits = asyncio.run(cs.search_corpus("how to set up a binary cache"))
    assert "query_texts" in col.kw and "query_embeddings" not in col.kw
    assert [h["source_file"] for h in hits] == ["a.md"]  # far chunk filtered by distance


def test_missing_collection_yields_no_hits():
    with patch.object(cs, "_get_collection", return_value=None):
        assert asyncio.run(cs.search_corpus("x")) == []


def test_disabled_switch(monkeypatch):
    monkeypatch.setenv("CORPUS_SEARCH_ENABLED", "0")
    assert asyncio.run(cs.search_corpus("x")) == []


def test_block_has_source_attribution_and_budget():
    hits = [{"text": "t" * 50, "source_file": "a.md", "topic": "", "distance": 0.1}] * 5
    block = cs.render_corpus_block(hits, max_chars=130)
    assert "a.md" in block and block.count("[KB ") < 5
    assert cs.render_corpus_block([]) == ""


def test_research_node_prepends_corpus_block():
    import graph.research as r
    web = AsyncMock(return_value={"web_research": "WEB"})
    hit = [{"text": "chunk body", "source_file": "nix.md", "topic": "", "distance": 0.2}]
    with patch.object(r, "_research_web", web), \
         patch.object(r, "_report", AsyncMock()), \
         patch("services.corpus_search.search_corpus", AsyncMock(return_value=hit)):
        out = asyncio.run(r.research_node({"input": "q"}))
    assert out["web_research"].startswith("[Local knowledge base") and out["web_research"].endswith("WEB")


def test_research_node_unchanged_without_hits_or_on_cache_hit():
    import graph.research as r
    web = AsyncMock(return_value={"web_research": "WEB"})
    with patch.object(r, "_research_web", web), \
         patch("services.corpus_search.search_corpus", AsyncMock(return_value=[])):
        assert asyncio.run(r.research_node({"input": "q"}))["web_research"] == "WEB"
        assert asyncio.run(r.research_node({"input": "q", "cache_hit": True}))["web_research"] == "WEB"


def test_first_call_gets_cold_start_allowance(monkeypatch):
    monkeypatch.setattr(cs, "_warm", False)
    seen = {}

    async def fake_wait_for(coro, timeout):
        seen["t"] = timeout
        return await coro

    with patch.object(cs, "_get_collection", return_value=_Col()), patch.object(cs.asyncio, "wait_for", fake_wait_for):
        asyncio.run(cs.search_corpus("x"))
        first = seen["t"]
        asyncio.run(cs.search_corpus("x"))
    assert first > seen["t"] and cs._warm is True


def test_warm_up_queries_once():
    col = _Col()
    with patch.object(cs, "_get_collection", return_value=col):
        asyncio.run(cs.warm_up())
    assert col.kw is not None


def test_training_records_are_excluded_by_filter(monkeypatch):
    col = _Col()
    with patch.object(cs, "_get_collection", return_value=col):
        asyncio.run(cs.search_corpus("x"))
        assert col.kw["where"] == {"type": {"$nin": ["jsonl_record"]}}
        monkeypatch.setenv("CORPUS_SEARCH_EXCLUDE_TYPES", "")
        asyncio.run(cs.search_corpus("x"))
        assert "where" not in col.kw
