"""Per-work-order knowledge retrieval for squad workers.

Every worker gets context for its own ``kb_query`` instead of one global
context. Retrieval goes through the tenant-scoped GraphRAG manager; the
tenant ids are taken from the request state exactly like ``graph_rag_node``
does. The ChromaDB answer cache is deliberately not queried here: it is a
projection, not an authority, and is not tenant-filtered.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Mapping

import state
from services.deadline import RequestDeadlineExceeded, wait_for_budget
from services.squad.contracts import SquadTaskSpec
from services.squad.dispatch import ContextFetcher
from services.squad.template import squad_kb_timeout

logger = logging.getLogger("MOE-SOVEREIGN")

DEFAULT_MAX_CHARS = 6000  # about 9 s of prefill on a Tesla M60 at ~166 tok/s


def _max_chars() -> int:
    try:
        value = int(os.getenv("SQUAD_KB_MAX_CHARS", str(DEFAULT_MAX_CHARS)))
    except ValueError:
        return DEFAULT_MAX_CHARS
    return value if value > 0 else DEFAULT_MAX_CHARS


_ENTITY_TOKEN = re.compile(r"\b[A-ZÄÖÜ][\wäöüß]*(?:-[\wäöüß]+)+\b")
_QUERIES_MAX = 3
_TOKENS_PER_QUERY = 3


def query_variants(spec: SquadTaskSpec) -> list[str]:
    """Search phrases for one work order.

    The graph matches at most six terms per call, so a long sentence loses the names that matter
    (it is cut after the first six words). Hyphenated proper names ("Kessel-Rotor", "KR-12") are the
    strongest anchors; they are searched in groups of three. Without such names the planner's
    ``kb_query`` (or the task text) is used as before.
    """
    base = (spec.kb_query or spec.task).strip()
    tokens: list[str] = []
    for token in _ENTITY_TOKEN.findall(f"{spec.kb_query} {spec.task}"):
        if token not in tokens:
            tokens.append(token)
    if not tokens:
        return [base] if base else []
    groups = [
        " ".join(tokens[i:i + _TOKENS_PER_QUERY])
        for i in range(0, _TOKENS_PER_QUERY * _QUERIES_MAX, _TOKENS_PER_QUERY)
        if tokens[i:i + _TOKENS_PER_QUERY]
    ]
    return groups


def number_context(raw: str, max_chars: int) -> tuple[str, list[str]]:
    """Number the non-empty lines as [K1], [K2], ... and cut at ``max_chars``."""
    lines: list[str] = []
    ids: list[str] = []
    used = 0
    for line in (raw or "").splitlines():
        text = line.strip()
        if not text:
            continue
        label = f"K{len(ids) + 1}"
        numbered = f"[{label}] {text}"
        if used + len(numbered) + 1 > max_chars:
            break
        lines.append(numbered)
        ids.append(label)
        used += len(numbered) + 1
    return "\n".join(lines), ids


async def fetch_task_context(
    spec: SquadTaskSpec,
    state_: Mapping[str, Any],
    max_chars: int,
) -> tuple[str, list[str]]:
    """Return ``(numbered_context, evidence_ids)``; empty on any retrieval failure."""
    manager = getattr(state, "graph_manager", None)
    if manager is None:
        return "", []
    queries = query_variants(spec)
    if not queries:
        return "", []
    tenant_ids = list(state_.get("tenant_ids") or []) or None
    seen: set[str] = set()
    lines: list[str] = []
    for query in queries:
        try:
            raw = await wait_for_budget(
                manager.query_context(query, [], tenant_ids=tenant_ids),
                state_,
                squad_kb_timeout(),
                stage="squad_kb",
            )
        except RequestDeadlineExceeded:
            logger.warning("squad: knowledge retrieval for %s hit the deadline", spec.id)
            break
        except Exception as exc:  # optional dependency: a failing graph must not fail the worker
            logger.warning("squad: knowledge retrieval for %s failed: %s", spec.id, exc)
            break
        for line in (raw or "").splitlines():
            text = line.strip()
            if text and text not in seen:
                seen.add(text)
                lines.append(text)
    raw = "\n".join(lines)
    return number_context(raw or "", max_chars)


def make_context_fetcher(max_chars: int | None = None) -> ContextFetcher:
    """Build the ``fetch_context`` callable used by ``run_squad_task``."""
    limit = max_chars if max_chars and max_chars > 0 else _max_chars()

    async def _fetch(spec: SquadTaskSpec, state_: Mapping[str, Any]) -> tuple[str, list[str]]:
        return await fetch_task_context(spec, state_, limit)

    return _fetch
