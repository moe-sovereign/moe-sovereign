"""Re-worded questions: hard rejects, candidate lookup and background alias confirmation."""
import types

import pytest

from services import agent_enrichment as ae
from services import question_cache as qc


@pytest.mark.parametrize("a,b,ok", [
    ("What is the latest release of grafana/loki?", "Which version of grafana/loki is the newest?", True),
    ("Wann wurde Kubernetes 1.30 veröffentlicht?", "Wann wurde Kubernetes 1.29 veröffentlicht?", False),
    ("Tell me about Korvath-7497", "Tell me about Korvath-6FF5", False),
    ("latest etcd release", "oldest etcd release", False),
    ("What is the latest release of grafana/loki?", "What is the latest release of grafana/tempo?", False),
    ("capital of Australia", "Australia's capital city?", True),
])
def test_compatible_rejects_the_obvious_differences(a, b, ok):
    assert qc.compatible(a, b) is ok


@pytest.mark.parametrize("text,expected", [("SAME", True), ("different.", False), ("Same question", True),
                                           ("maybe", None), ("", None)])
def test_verdict(text, expected):
    assert qc.parse_verdict(text) is expected


class _Redis:
    def __init__(self):
        self.d, self.ttl = {}, {}

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.d:
            return None
        self.d[k] = v
        return True

    async def setex(self, k, ttl, v):
        self.d[k], self.ttl[k] = v, ttl


def _judge(monkeypatch, reply):
    calls = []

    async def fake(prompt):
        calls.append(prompt)
        return types.SimpleNamespace(content=reply)
    import services.inference as inf
    monkeypatch.setattr(inf, "ainvoke_judge_llm", fake)
    return calls


CAND = {"question": "newest release of etcd", "answer": "etcd 3.7.5 (recorded 2026-12-18)"}


@pytest.mark.asyncio
async def test_confirmed_alias_is_stored_as_exact_match(monkeypatch):
    r = _Redis()
    _judge(monkeypatch, "SAME")
    await ae._confirm_alias("scope", "latest etcd release", CAND, r)
    assert r.d[ae._l0_key("scope", "latest etcd release")] == CAND["answer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["DIFFERENT", "no idea", ""])
async def test_anything_but_same_stores_nothing(monkeypatch, reply):
    r = _Redis()
    _judge(monkeypatch, reply)
    await ae._confirm_alias("scope", "latest etcd release", CAND, r)
    assert not [k for k in r.d if k.startswith("moe:agent:qcache")]


@pytest.mark.asyncio
async def test_a_wording_is_judged_only_once_per_hour(monkeypatch):
    r = _Redis()
    calls = _judge(monkeypatch, "DIFFERENT")
    for _ in range(3):
        await ae._confirm_alias("scope", "latest etcd release", CAND, r)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_judge_failure_is_swallowed(monkeypatch):
    import services.inference as inf

    async def boom(prompt):
        raise RuntimeError("down")
    monkeypatch.setattr(inf, "ainvoke_judge_llm", boom)
    await ae._confirm_alias("scope", "q", CAND, _Redis())   # must not raise


class _Questions:
    def __init__(self, doc, dist):
        self.doc, self.dist = doc, dist

    def query(self, **kw):
        return {"documents": [[self.doc]], "distances": [[self.dist]], "metadatas": [[{"doc_id": "d1"}]]}


class _Answers:
    def __init__(self, conf=0.9, flagged=False):
        self.meta = {"confidence": conf, "flagged": flagged, "ts": "now"}

    def get(self, ids, include):
        return {"ids": ids, "documents": ["the answer"], "metadatas": [self.meta]}


async def _find(monkeypatch, q, a, query="latest etcd release"):
    async def emb(text):
        return [0.1]
    monkeypatch.setattr(qc, "_embed", emb)
    return await qc.find(q, a, "s", query, min_confidence=0.85, fresh=lambda ts: True)


@pytest.mark.asyncio
async def test_find_returns_a_compatible_close_candidate(monkeypatch):
    assert (await _find(monkeypatch, _Questions("newest etcd release", 0.1), _Answers()))["answer"] == "the answer"


@pytest.mark.asyncio
async def test_find_respects_distance_flag_and_confidence(monkeypatch):
    assert await _find(monkeypatch, _Questions("newest etcd release", 0.9), _Answers()) is None
    assert await _find(monkeypatch, _Questions("newest etcd release", 0.1), _Answers(flagged=True)) is None
    assert await _find(monkeypatch, _Questions("newest etcd release", 0.1), _Answers(conf=0.6)) is None
    assert await _find(monkeypatch, _Questions("oldest etcd release", 0.1), _Answers()) is None
    assert await _find(monkeypatch, _Questions("latest etcd release", 0.0), _Answers()) is None   # same wording: L0's job


@pytest.mark.asyncio
async def test_find_survives_an_unreachable_embedding_service(monkeypatch):
    async def down(text):
        raise OSError("down")
    monkeypatch.setattr(qc, "_embed", down)
    assert await qc.find(_Questions("x", 0.1), _Answers(), "s", "q", min_confidence=0.85, fresh=lambda t: True) is None
