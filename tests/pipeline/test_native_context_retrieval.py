"""Retrieval for enriched native requests: which graph lookups run, in which order."""
from unittest.mock import MagicMock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("seeds,word_search", [(None, True), ([], False), (["Grafana"], False)])
async def test_words_are_searched_only_without_an_index(monkeypatch, seeds, word_search):
    from types import SimpleNamespace

    from services.pipeline import native_context

    calls = []

    async def fake_chain(driver, terms, tenants, seeds=None):
        calls.append(list(terms))
        return []

    async def fake_similar(collection, query, tenants):
        return seeds

    manager = SimpleNamespace(driver=None, _extract_terms=lambda q: ["Herbst"])
    monkeypatch.setattr(native_context.state, "graph_manager", manager)
    monkeypatch.setattr(native_context, "chain_facts", fake_chain)
    monkeypatch.setattr(native_context, "similar_entities", fake_similar)
    await native_context._graph_evidence("Gedicht über den Herbst", ["user:u"])
    assert (["Herbst"] in calls) is word_search


@pytest.mark.asyncio
async def test_question_with_repo_path_falls_back_to_the_project_name(monkeypatch):
    from services.pipeline import native_context
    calls = []

    async def fake_chain(driver, terms, tenants, **kw):
        calls.append(list(terms))
        return [{"subject": "Caddy", "relation": "HAS_VERSION", "object": "v2.11.9", "source": "extracted"}] \
            if terms == ["caddy"] else []

    monkeypatch.setattr(native_context, "chain_facts", fake_chain)
    monkeypatch.setattr(native_context.state, "graph_manager", MagicMock(driver=object()))
    out = await native_context._graph_evidence("Welche Version von caddyserver/caddy ist die neueste?", ["user:u"])
    assert calls == [["caddyserver/caddy"], ["caddy"]] and "v2.11.9" in out
