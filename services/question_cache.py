"""Find a cached answer for a re-worded question.

The agent cache stores *answers*, so a new question is compared with an answer text and a
paraphrase never matches.  This index keeps the *questions* (bge-m3 vectors) and points at the
cache entry of the answer.  An embedding says "same topic", not "same question" (another plant
scored 0.93, a real paraphrase 0.82), so a candidate must also pass a lexical guard: identical
identifiers and numbers, and no contrast word such as "oldest".
The lookup path is time-boxed to a few hundred milliseconds, too short for a model call, so a candidate is
confirmed by the judge in the background; once confirmed, the new wording is stored as an exact-match alias
and served instantly.  The cache entry itself still has to pass the usual gate (confidence, freshness, not flagged).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Optional

from config import ENTITY_INDEX_EMBED_MODEL, ENTITY_INDEX_EMBED_URL, QUESTION_CACHE_ENABLED, QUESTION_CACHE_MAX_DISTANCE
from graph_rag.chains import identifiers

logger = logging.getLogger("MOE-SOVEREIGN")

COLLECTION = "moe_agent_questions"
EMBED_TIMEOUT_S = 1.5

_WORD = re.compile(r"[^\W_]+(?:[-.:/][^\W_]+)*", re.UNICODE)
_STOP = frozenset((
    "the a an of is are was were be what whats which who how do does did can could please tell me about to in on for "
    "and or with by at from this that it its i you we there their give show find "
    "der die das ein eine einer ist sind war was wie wer welche welcher welches wann wo und oder mit von zu im in "
    "auf fuer für bei aus ueber über mir mal bitte gib nenne sag sage").split())
# Words that turn a question into a different one although the topic stays the same.
_CONTRAST = frozenset((
    "oldest old older first earliest previous prior deprecated eol "
    "älteste alte älter erste früheste vorherige vorherigen veraltete").split())


def _tokens(text: str) -> set:
    out = set()
    for w in _WORD.findall(text.lower()):
        w = re.sub(r"('s|s')$", "", w)
        if w not in _STOP and len(w) > 1:
            out.add(w)
    return out


def compatible(a: str, b: str) -> bool:
    """Hard rejects only: nothing here proves two questions are the same, it rules out the obvious differences.

    Identical identifiers, no differing number or version, no contrast word on only one side.
    Whether the remaining pair really asks the same thing is decided by the judge (confirm_alias)."""
    if set(identifiers(a)) != set(identifiers(b)):
        return False
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    diff = ta ^ tb
    return not any(any(c.isdigit() for c in w) or w in _CONTRAST for w in diff)


def _key(scope: str, query: str) -> str:
    return hashlib.sha256(f"{scope}\0{' '.join(query.lower().split())}".encode()).hexdigest()[:32]


async def _embed(text: str) -> list:
    import httpx
    async with httpx.AsyncClient(timeout=EMBED_TIMEOUT_S) as client:
        r = await client.post(f"{ENTITY_INDEX_EMBED_URL}/api/embed",
                              json={"model": ENTITY_INDEX_EMBED_MODEL, "input": [text[:1000]], "keep_alive": -1})
        r.raise_for_status()
        return r.json()["embeddings"][0]


async def remember(questions, scope: str, query: str, doc_id: str) -> None:
    """Index the question of a cache entry. Never raises."""
    if not QUESTION_CACHE_ENABLED or questions is None or not query or not doc_id:
        return
    try:
        vector = await _embed(query)
        await asyncio.to_thread(questions.upsert, ids=[_key(scope, query)], embeddings=[vector],
                                documents=[query[:500]], metadatas=[{"scope": scope, "doc_id": doc_id}])
    except Exception as exc:  # noqa: BLE001 - the index is an optimisation
        logger.debug("question index write failed: %s", type(exc).__name__)


async def find(questions, answers, scope: str, query: str, *, min_confidence: float, fresh) -> Optional[dict]:
    """Nearest cached question that may be a re-wording of ``query``: {"question", "answer"}, or None.

    The result is only a candidate; confirm_alias() must approve it before it is ever served.
    ``fresh`` is the cache's own freshness predicate (ts string -> bool)."""
    if not QUESTION_CACHE_ENABLED or questions is None or answers is None or not query:
        return None
    try:
        vector = await _embed(query)
        res = await asyncio.to_thread(questions.query, query_embeddings=[vector], n_results=3,
                                      where={"scope": scope})
    except Exception as exc:  # noqa: BLE001
        logger.debug("question index lookup failed: %s", type(exc).__name__)
        return None
    docs = (res.get("documents") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    for doc, dist, meta in zip(docs, dists, metas):
        if dist > QUESTION_CACHE_MAX_DISTANCE or not compatible(query, doc) or doc.strip().lower() == query.strip().lower():
            continue
        entry = await asyncio.to_thread(answers.get, ids=[meta.get("doc_id", "")], include=["documents", "metadatas"])
        if not entry.get("ids"):
            continue
        m = (entry["metadatas"] or [{}])[0]
        if (not m.get("flagged") and float(m.get("confidence", 0.0) or 0.0) >= min_confidence
                and fresh(m.get("ts", ""))):
            return {"question": doc, "answer": entry["documents"][0]}
    return None


def same_prompt(a: str, b: str) -> str:
    return (
        "Do these two questions ask for exactly the same information, so that one answer is correct for both?\n"
        "Different names, versions, numbers, time frames (latest vs. oldest) or scopes mean DIFFERENT.\n"
        f"A: {a[:400]}\nB: {b[:400]}\n"
        "Reply with exactly one word: SAME or DIFFERENT.")


def parse_verdict(text: str) -> Optional[bool]:
    """True = same, False = different, None = unusable reply (never treated as 'same')."""
    m = re.search(r"\b(SAME|DIFFERENT)\b", (text or "").upper())
    return None if not m else m.group(1) == "SAME"
