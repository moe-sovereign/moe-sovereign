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


# ── give-up answers despite attached facts ──

import httpx
import pytest

from services.pipeline import native_proxy
from services.pipeline.native_context import REFERENCE_HEADING, has_reference, looks_unknown, recheck_payload


@pytest.mark.parametrize("text,expected", [
    ("Die neueste Version ist unbekannt.", True),
    ("I don't know the latest release.", True),
    ("Loki 3.7.11, notiert am 2026-12-18.", False),
    ("", False),
    ("x" * 600 + " unknown", False),   # a long answer may hedge legitimately
])
def test_looks_unknown(text, expected):
    assert looks_unknown(text) is expected


def test_has_reference_detects_attached_facts():
    assert has_reference({"messages": [{"role": "user", "content": "q\n\n" + REFERENCE_HEADING}]})
    assert not has_reference({"messages": [{"role": "user", "content": "q"}]})


def test_recheck_payload_keeps_conversation_and_disables_streaming():
    p = recheck_payload({"model": "m", "stream": True, "messages": [{"role": "user", "content": "q"}]}, "unknown")
    assert p["stream"] is False and [m["role"] for m in p["messages"]] == ["user", "assistant", "user"]


class _Client:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    async def post(self, url, headers=None, json=None):
        self.calls += 1
        body = {"choices": [{"message": {"content": self.answers.pop(0)}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 5}}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))


def _first(text, **message):
    return {"choices": [{"message": {"content": text, **message}, "finish_reason": "stop"}]}


@pytest.mark.asyncio
async def test_recheck_replaces_a_give_up_answer():
    usage = {"prompt_tokens": 10}
    c = _Client(["Loki 3.7.11, notiert am 2026-12-18."])
    out = await native_proxy._recheck_unknown(c, "http://x", {}, {"messages": []}, _first("Unbekannt."), usage)
    assert out is not None and "3.7.11" in out[1]["choices"][0]["message"]["content"] and usage["prompt_tokens"] == 15


@pytest.mark.asyncio
async def test_recheck_is_skipped_for_real_answers_and_tool_calls():
    c = _Client(["never"])
    assert await native_proxy._recheck_unknown(c, "http://x", {}, {"messages": []}, _first("v3.7.11"), {}) is None
    assert await native_proxy._recheck_unknown(c, "http://x", {}, {"messages": []},
                                               _first("unknown", tool_calls=[{"id": "1"}]), {}) is None
    assert c.calls == 0


@pytest.mark.asyncio
async def test_recheck_keeps_first_answer_when_second_also_gives_up():
    c = _Client(["still unknown"])
    assert await native_proxy._recheck_unknown(c, "http://x", {}, {"messages": []}, _first("unknown"), {}) is None
    assert c.calls == 1
