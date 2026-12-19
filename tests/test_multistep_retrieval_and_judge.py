"""Facts are followed over several steps, and the judge sees what the answer was based on."""
import pytest

from graph_rag.chains import chain_facts, identifiers
from services.agent_enrichment import _judge_prompt, classify_turn, collect_evidence


def test_repository_names_are_identifiers_but_word_pairs_are_not():
    assert identifiers("Neueste Version von ollama/ollama, ja/nein?") == ["ollama/ollama"]


def test_identifiers_keep_the_whole_name():
    text = "Wer betreut die Anlage Korvath-7497 (qwen3.8, 192.168.1.10) seit 2026?"
    assert identifiers(text) == ["Korvath-7497", "qwen3.8", "192.168.1.10"]


class _Result:
    def __init__(self, rows):
        self.rows = rows

    async def __aiter__(self):
        for row in self.rows:
            yield row


class _Graph:
    """Three facts in a row; the second one points towards the already visited entity."""
    EDGES = [("Plant-1", "USES", "Coolant-2"), ("Maker-3", "MAKES", "Coolant-2"), ("Kim", "WORKS_AT", "Maker-3")]

    def session(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, query, **params):
        if "terms" in params:
            return _Result([{"name": "Plant-1"}])
        rows = [{"subject": s, "relation": r, "object": o, "source": "x", "next": b}
                for s, r, o in self.EDGES for a, b in ((s, o), (o, s)) if a in params["frontier"]]
        return _Result(rows)


@pytest.mark.asyncio
async def test_chain_is_followed_in_both_directions_without_duplicates():
    facts = await chain_facts(_Graph(), ["plant-1"], ["user:u"])
    assert [(f["subject"], f["object"]) for f in facts] == [
        ("Plant-1", "Coolant-2"), ("Maker-3", "Coolant-2"), ("Kim", "Maker-3")]


@pytest.mark.asyncio
async def test_no_lookup_without_terms_or_tenant():
    assert await chain_facts(_Graph(), [], ["user:u"]) == []
    assert await chain_facts(_Graph(), ["plant-1"], []) == []


@pytest.mark.parametrize("messages", [
    [{"role": "user", "content": "q"}, {"role": "tool", "content": "tag v9"}],
    [{"role": "user", "content": "q"},
     {"role": "user", "content": [{"type": "tool_result", "content": [{"type": "text", "text": "tag v9"}]}]}],
    [{"role": "user", "content": "q"}, {"type": "function_call_output", "output": "tag v9"}],
])
def test_evidence_in_all_wire_formats(messages):
    assert collect_evidence(messages) == "tag v9"


def test_evidence_of_an_earlier_question_is_dropped():
    messages = [{"role": "user", "content": "a"}, {"role": "tool", "content": "old"},
                {"role": "user", "content": "b"}]
    assert collect_evidence(messages) == ""
    assert classify_turn(messages[:2], None, "openai", "u").evidence == "old"


def test_judge_sees_date_evidence_and_the_whole_answer():
    prompt = _judge_prompt("q?", "a" * 2000 + " END", "tag v9")
    assert "Today is " in prompt and "<evidence>\ntag v9\n</evidence>" in prompt and " END" in prompt
    assert "<evidence>" not in _judge_prompt("q?", "a", "")


class _DatedGraph(_Graph):
    """Same chain, but the relations carry the day they were recorded and where they came from."""
    async def run(self, query, **params):
        result = await super().run(query, **params)
        if "terms" in params:
            return result
        return _Result([{**row, "valid_from": 1_797_465_600_000, "source_ref": "tool-result"} for row in result.rows])


@pytest.mark.asyncio
async def test_facts_say_when_they_were_recorded():
    facts = await chain_facts(_DatedGraph(), ["plant-1"], ["user:u"])
    assert facts[0]["recorded"] == "2026-12-17" and facts[0]["from"] == "tool-result"


@pytest.mark.asyncio
@pytest.mark.parametrize("stamp", [None, "x", 10 ** 30])
async def test_unusable_timestamp_leaves_the_fact_without_a_date(stamp):
    class Graph(_DatedGraph):
        async def run(self, query, **params):
            result = await super().run(query, **params)
            if "terms" in params:
                return result
            return _Result([{**row, "valid_from": stamp} for row in result.rows])
    facts = await chain_facts(Graph(), ["plant-1"], ["user:u"])
    assert facts and "recorded" not in facts[0]
