"""The knowledge write path keeps what it can and explains what it drops."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from graph_rag.manager import GraphRAGManager, parse_triples
from services import agent_enrichment
from services.agent_enrichment import agent_writeback

TRIPLE = {"s": "open-webui/open-webui", "s_type": "Tool", "r": "HAS_VERSION", "o": "v0.14.1", "o_type": "Concept"}


@pytest.mark.parametrize("text,status,count", [
    (json.dumps([TRIPLE]), "ok", 1),
    ("Here is the result [see below]:\n```json\n" + json.dumps([TRIPLE]) + "\n```", "ok", 1),
    (json.dumps([{**TRIPLE, "s": "Name [alpha] beta"}]), "ok", 1),
    ("<think>maybe [] or [1]</think>" + json.dumps([TRIPLE, {"s": "x"}]), "ok", 1),
    ("[]", "empty", 0),
    ('["just", "words"]', "empty", 0),
    ("[{broken", "bad_json", 0),
    ("nothing structured here", "no_json", 0),
    ("", "no_json", 0),
])
def test_parse_triples(text, status, count):
    triples, got = parse_triples(text)
    assert (got, len(triples)) == (status, count)


class _Result:
    async def __aiter__(self):
        return
        yield

    async def data(self):
        return [{"v": 1}]


class _Session:
    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, query, params=None, **kw):
        self.log.append(params or kw)
        return _Result()


def _manager():
    log = []
    manager = object.__new__(GraphRAGManager)
    manager.driver = MagicMock()
    manager.driver.session = lambda: _Session(log)
    manager._check_conflict = AsyncMock(return_value=None)
    manager._estimate_blast_radius = AsyncMock(return_value=0)
    return manager, log


class _Llm:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    async def ainvoke(self, prompt):
        self.prompts.append(prompt)
        return MagicMock(content=self.replies.pop(0))


@pytest.mark.asyncio
async def test_empty_first_reply_is_retried_and_saved():
    manager, log = _manager()
    llm = _Llm("sorry, no facts", json.dumps([TRIPLE]))
    await manager.extract_and_ingest("q", "a" * 80, llm, tenant_id="user:u")
    assert len(llm.prompts) == 2
    assert any(p.get("o_name") == "v0.14.1" for p in log if isinstance(p, dict))


@pytest.mark.asyncio
async def test_two_empty_replies_return_the_knowledge_type_and_save_nothing():
    manager, log = _manager()
    llm = _Llm("[]", "no json")
    result = await manager.extract_and_ingest("q", "a" * 80, llm, knowledge_type="factual")
    assert result == "factual" and len(llm.prompts) == 2
    assert not any(p.get("o_name") for p in log if isinstance(p, dict))


@pytest.mark.asyncio
async def test_missing_entity_types_do_not_drop_the_fact():
    manager, log = _manager()
    llm = _Llm(json.dumps([{"s": "Plant-7", "r": "USES", "o": "Coolant-9"}]))
    await manager.extract_and_ingest("q", "a" * 80, llm)
    assert any(p.get("s_name") == "Plant-7" and p.get("s_type") == "Concept" for p in log if isinstance(p, dict))


@pytest.mark.asyncio
async def test_tool_results_reach_the_extractor_and_are_marked_as_source():
    manager, log = _manager()
    llm = _Llm(json.dumps([TRIPLE]))
    await manager.extract_and_ingest("q", "a" * 80, llm, evidence='{"tag_name": "v0.14.1"}')
    assert "tag_name" in llm.prompts[0] and "authoritative" in llm.prompts[0]
    assert any(p.get("source_ref") == "tool-result" for p in log if isinstance(p, dict))


# ── agent_writeback ───────────────────────────────────────────────────────────

SHORT = "Die neueste Version ist v0.14.1, veröffentlicht am 17. Dezember."  # 66 chars: graph yes, cache no


@pytest.mark.asyncio
async def test_short_fact_with_a_name_goes_to_the_graph_and_the_cache():
    collection, kafka = MagicMock(), AsyncMock(return_value=True)
    with patch.object(agent_enrichment, "_kafka_publish", kafka), patch.object(agent_enrichment, "AGENT_INGEST_JUDGE", True):
        await agent_writeback("Welche Version?", SHORT, "s", "user:u", "u", "m", "sess", None, collection,
                              evidence="tag_name: v0.14.1")
    collection.upsert.assert_called_once()   # the answer names something: worth serving again
    sent = kafka.await_args.args[1]
    assert sent["answer"] == SHORT and sent["evidence"] == "tag_name: v0.14.1"


@pytest.mark.asyncio
async def test_tiny_answer_and_refusal_are_not_stored_anywhere():
    collection, kafka = MagicMock(), AsyncMock(return_value=True)
    with patch.object(agent_enrichment, "_kafka_publish", kafka):
        await agent_writeback("q", "ok, erledigt", "s", "user:u", "u", "m", "sess", None, collection)
        await agent_writeback("q", "Ich weiß nicht, welche Version das ist, tut mir leid.", "s", "user:u", "u", "m", "sess",
                              None, collection)
    kafka.assert_not_awaited()
    collection.upsert.assert_not_called()


@pytest.mark.asyncio
async def test_failed_publish_keeps_the_message_in_the_dead_letter_list():
    redis = MagicMock(lpush=AsyncMock(), ltrim=AsyncMock(), expire=AsyncMock())
    with patch.object(agent_enrichment, "_kafka_publish", AsyncMock(return_value=False)), \
         patch.object(agent_enrichment, "AGENT_INGEST_JUDGE", False):
        await agent_writeback("q", "x" * 200, "s", "user:u", "u", "m", "sess", redis, MagicMock())
    entry = json.loads(redis.lpush.await_args.args[1])
    assert entry["reason"] == "kafka_publish_failed" and entry["payload"]["tenant_id"] == "user:u"
    redis.ltrim.assert_awaited_once_with("moe:ingest:dead", 0, 499)


@pytest.mark.asyncio
async def test_judge_without_rating_is_retried_then_left_unpromoted():
    collection = MagicMock()
    judge = AsyncMock(side_effect=[MagicMock(content="Looks fine to me"), MagicMock(content="I'd say good")])
    with patch("services.inference.ainvoke_judge_llm", judge), \
         patch.object(agent_enrichment, "_register_active_request", new=AsyncMock()), \
         patch.object(agent_enrichment, "_deregister_active_request", new=AsyncMock()):
        await agent_enrichment._agent_judge_promote("q", "x" * 200, "id", {"confidence": 0.6}, "s", None, collection)
    assert judge.await_count == 2
    collection.upsert.assert_not_called()


@pytest.mark.asyncio
async def test_judge_second_try_with_rating_promotes():
    collection = MagicMock()
    judge = AsyncMock(side_effect=[MagicMock(content="hmm"), MagicMock(content="SELF_RATING: 5")])
    with patch("services.inference.ainvoke_judge_llm", judge), \
         patch.object(agent_enrichment, "_register_active_request", new=AsyncMock()), \
         patch.object(agent_enrichment, "_deregister_active_request", new=AsyncMock()):
        await agent_enrichment._agent_judge_promote("q", "x" * 200, "id", {"confidence": 0.6}, "s", None, collection)
    assert collection.upsert.call_args.kwargs["metadatas"][0]["confidence"] == 0.9


# ── names that a later question will use ──────────────────────────────────────

@pytest.mark.asyncio
async def test_extractor_is_told_to_keep_the_names_of_question_and_answer():
    manager, _ = _manager()
    llm = _Llm(json.dumps([TRIPLE]))
    await manager.extract_and_ingest("Welche Version von caddyserver/caddy ist neu?",
                                     "Die neueste Version von caddyserver/caddy ist v2.11.9.", llm)
    prompt = llm.prompts[0]
    assert "exactly as written" in prompt and "caddyserver/caddy" in prompt and "v2.11.9" in prompt
    assert prompt.index("exactly as written") < prompt.index("Format: [")


def test_project_names_come_from_paths_only():
    from graph_rag.chains import project_names
    assert project_names(["caddyserver/caddy", "Korvath-7497", "ollama/ollama", "ollama/ollama"]) == ["caddy", "ollama"]
    assert project_names(["a/bc"]) == []


@pytest.mark.asyncio
async def test_short_chat_reply_without_names_is_not_extracted(monkeypatch):
    from services import agent_enrichment as ae
    published = []

    async def pub(topic, payload):
        published.append(payload)
        return True
    monkeypatch.setattr(ae, "_kafka_publish", pub)

    class Coll:
        def upsert(self, **kw):
            pass
    await ae.agent_writeback("hallo wie gehts", "Gut, danke der Nachfrage, und dir so, mein Freund?", "s", "user:u", "u", "m", "sid", None, Coll())
    await ae.agent_writeback("latest etcd", "etcd v3.7.5 is the latest release, noted today.", "s", "user:u", "u", "m", "sid", None, Coll())
    assert len(published) == 1 and "etcd" in published[0]["input"]


@pytest.mark.asyncio
async def test_short_fact_answer_with_a_name_is_cached_but_plain_chat_is_not(monkeypatch):
    from services import agent_enrichment as ae

    async def pub(topic, payload):
        return True
    monkeypatch.setattr(ae, "_kafka_publish", pub)
    monkeypatch.setattr(ae, "AGENT_INGEST_JUDGE", False)
    stored = []

    class Coll:
        def upsert(self, **kw):
            stored.append(kw["documents"][0])
    fact = "Die neueste Release-Version von grafana/loki ist v3.7.11, veröffentlicht am 27. November."
    assert len(fact) < 150
    await ae.agent_writeback("latest grafana/loki release", fact, "s", "user:u", "u", "m", "sid", None, Coll())
    await ae.agent_writeback("wie gehts", "Gut, danke der Nachfrage, und dir so, mein Freund?", "s", "user:u", "u", "m", "sid", None, Coll())
    assert stored == [fact]


# --- version fallback after an empty extraction -------------------------------------------------

_VQ = "Welche ist die neueste stabile Release-Version des GitHub-Projekts prometheus/node_exporter?"


def test_version_fallback_builds_one_fact_from_a_plain_version_answer():
    from graph_rag.manager import version_fact_fallback
    triples = version_fact_fallback(
        _VQ, "Die neueste Version von prometheus/node_exporter ist v1.13.1, veröffentlicht am 19. November 2026.")
    assert triples == [{"s": "prometheus/node_exporter", "s_type": "Tool", "r": "HAS_VERSION",
                        "o": "v1.13.1", "o_type": "Concept"}]


def test_version_fallback_refuses_ambiguous_answers():
    from graph_rag.manager import version_fact_fallback
    assert version_fact_fallback(_VQ, "Entweder v1.13.1 oder v1.12.0.") == []          # two versions
    assert version_fact_fallback("Vergleiche a/bcd mit e/fgh", "Es ist v2.0.1") == []  # two projects
    assert version_fact_fallback(_VQ, "Das weiß ich nicht.") == []                      # no version
    assert version_fact_fallback(_VQ, "Veröffentlicht am 2026-11-19.") == []            # a date is no version
