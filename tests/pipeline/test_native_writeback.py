"""Enriched native requests store finished answers, and only those."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from services import agent_enrichment
from services.pipeline import native_writeback
from services.pipeline.native_writeback import NativeWriteback

QUESTION = {"role": "user", "content": "Which coolant does the plant use?"}
TOOL_LOOP = {"messages": [{"role": "system", "content": "Working directory: /p"}, QUESTION,
                          {"role": "assistant", "tool_calls": [{"id": "a"}]},
                          {"role": "tool", "content": "secret tool output", "tool_call_id": "a"}]}


def collector(api="openai", body=None):
    return NativeWriteback.for_request(body or TOOL_LOOP, api, "u")


def test_query_is_the_user_question_also_after_tool_turns():
    assert collector().query == QUESTION["content"]


@pytest.mark.parametrize("body,user", [({**TOOL_LOOP, "no_cache": True}, "u"), (TOOL_LOOP, "anon"),
                                       ({"messages": []}, "u")])
def test_no_collector(body, user):
    assert NativeWriteback.for_request(body, "openai", user) is None


@pytest.mark.parametrize("finish,delta,expected", [
    ("stop", {"content": "Velanit"}, "Velanit"),
    ("length", {"content": "Velan"}, ""),
    ("tool_calls", {"tool_calls": [{"id": "a"}]}, ""),
    (None, {"content": "cut off"}, ""),
])
def test_openai_stream_stores_only_clean_final_answers(finish, delta, expected):
    c = collector()
    c.feed_event({"choices": [{"delta": delta, "finish_reason": finish}]})
    assert c.answer() == expected


@pytest.mark.parametrize("api,events", [
    ("anthropic", [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Velanit"}},
                   {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}]),
    ("responses", [{"type": "response.completed", "response": {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": "Velanit"}]}]}}]),
])
def test_other_wire_formats(api, events):
    body = {"input": "Which coolant?"} if api == "responses" else {"messages": [QUESTION]}
    c = collector(api, body)
    for event in events:
        c.feed_event(event)
    assert c.answer() == "Velanit"


@pytest.mark.asyncio
async def test_store_writes_into_the_users_tenant(monkeypatch):
    write = AsyncMock()
    monkeypatch.setattr(native_writeback, "agent_writeback", write)
    monkeypatch.setattr(native_writeback, "_record_stage", AsyncMock())
    c = collector()
    c.feed_response({"choices": [{"finish_reason": "stop", "message": {"content": "Velanit"}}]})
    c.store(chat_id="c", model="m", session_id="s", api_key_id="k")
    await asyncio.gather(*native_writeback._pending)
    assert write.await_args.args[:5] == (QUESTION["content"], "Velanit", c.scope, "user:u", "u")


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,stored", [
    ("unbekannt", False), ("**Unbekannt.** Dazu habe ich nichts", False),
    ("Ich weiß es nicht, weil", False), ("I don't know.", False),
    ("Unbekannte Fehler entstehen durch", True), ("Unknown-Host bedeutet", True),
])
async def test_non_answers_are_not_stored(monkeypatch, answer, stored):
    monkeypatch.setattr(agent_enrichment, "_kafka_publish", AsyncMock())
    monkeypatch.setattr(agent_enrichment, "AGENT_INGEST_JUDGE", False)
    run = AsyncMock()
    monkeypatch.setattr(agent_enrichment, "run_sync_daemon", run)
    await agent_enrichment.agent_writeback("Q?", answer + "\n" + "x " * 200, "s", "user:u", "u", "m", "", None, MagicMock())
    assert run.await_count == int(stored)
