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


def entity_tokens(spec: SquadTaskSpec) -> list[str]:
    """Hyphenated proper names of a work order, in order of appearance, without duplicates."""
    tokens: list[str] = []
    for token in _ENTITY_TOKEN.findall(f"{spec.kb_query} {spec.task}"):
        if token not in tokens:
            tokens.append(token)
    return tokens


def query_variants(spec: SquadTaskSpec) -> list[str]:
    """Search phrases for one work order.

    The graph matches at most six terms per call, so a long sentence loses the names that matter
    (it is cut after the first six words). Hyphenated proper names ("Kessel-Rotor", "KR-12") are the
    strongest anchors; they are searched in groups of three. Without such names the planner's
    ``kb_query`` (or the task text) is used as before.
    """
    base = (spec.kb_query or spec.task).strip()
    tokens = entity_tokens(spec)
    if not tokens:
        return [base] if base else []
    return [
        " ".join(tokens[i:i + _TOKENS_PER_QUERY])
        for i in range(0, _TOKENS_PER_QUERY * _QUERIES_MAX, _TOKENS_PER_QUERY)
        if tokens[i:i + _TOKENS_PER_QUERY]
    ]


_EXPAND_MAX_NAMES = 24
_EXPAND_ROUNDS = 2
_EXPAND_MAX_RELATIONS = 8


def neighbour_names(lines: list[str]) -> list[str]:
    """Entity names mentioned as targets or via-nodes in rendered graph lines.

    The graph renders only two lines of second-hop facts per entity, so the values that hang one
    step behind a hub (a procedure's torque, a material's allowed lubricant) are not shown. Their
    owners appear as targets in the first-hop lines and are loaded by exact name afterwards.
    """
    names: list[str] = []
    for line in lines:
        text = line.strip()
        if text.startswith("•") and ": " in text:
            for part in text.split(": ", 1)[1].split(" | "):
                pieces = part.strip().split(" ", 1)
                target = pieces[1].split(" [", 1)[0].strip() if len(pieces) == 2 else ""
                if target and target not in names:
                    names.append(target)
        elif text.startswith("↳"):
            for part in text.lstrip("↳ ").split(" | "):
                segments = [seg.strip() for seg in part.split("→")]
                for name in (segments[0], segments[-1]):
                    if len(segments) == 3 and name and name not in names:
                        names.append(name)
    return names[:_EXPAND_MAX_NAMES]


async def expand_neighbours(manager: Any, names: list[str], tenant_ids: list[str] | None) -> list[str]:
    """Direct facts of the given entities, matched by exact name inside the caller's tenant scope."""
    driver = getattr(manager, "driver", None)
    if driver is None or not names:
        return []
    tenant_filter = "AND (e.tenant_id IN $tenant_ids OR e.tenant_id IS NULL)" if tenant_ids else ""
    out: list[str] = []
    async with driver.session() as session:
        result = await session.run(
            f"""
            MATCH (e:Entity) WHERE e.name IN $names {tenant_filter}
            MATCH (e)-[r]->(n:Entity)
            WITH e, type(r) AS rel, n.name AS target
            WITH e, collect(rel + ' ' + target)[..{_EXPAND_MAX_RELATIONS}] AS facts
            RETURN e.name AS name, e.type AS etype, facts
            """,
            {"names": names, "tenant_ids": tenant_ids or []},
        )
        async for record in result:
            out.append(f"• {record['name']} ({record['etype']}): {' | '.join(record['facts'])}")
    return out


async def resolve_entity_names(manager: Any, tokens: list[str], tenant_ids: list[str] | None) -> list[str]:
    """Entity names that contain one of the tokens (case-insensitive), inside the caller's tenant scope.

    The graph's own term extraction drops short names such as "KR-12" (no word of four letters), so
    entities named by such a token would never be found through ``query_context``.
    """
    driver = getattr(manager, "driver", None)
    if driver is None or not tokens:
        return []
    tenant_filter = "AND (e.tenant_id IN $tenant_ids OR e.tenant_id IS NULL)" if tenant_ids else ""
    names: list[str] = []
    async with driver.session() as session:
        result = await session.run(
            f"""
            MATCH (e:Entity)
            WHERE any(t IN $tokens WHERE toLower(e.name) CONTAINS toLower(t)) {tenant_filter}
            RETURN e.name AS name LIMIT {_EXPAND_MAX_NAMES}
            """,
            {"tokens": tokens, "tenant_ids": tenant_ids or []},
        )
        async for record in result:
            names.append(record["name"])
    return names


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
    try:
        seeds = await resolve_entity_names(manager, entity_tokens(spec), tenant_ids)
        expanded: set[str] = set()
        names = list(dict.fromkeys(seeds + neighbour_names(lines)))
        for _ in range(_EXPAND_ROUNDS):
            names = [n for n in names if n not in expanded][:_EXPAND_MAX_NAMES]
            if not names:
                break
            expanded.update(names)
            fresh = [
                line for line in await expand_neighbours(manager, names, tenant_ids) if line not in seen
            ]
            seen.update(fresh)
            lines.extend(fresh)
            names = neighbour_names(fresh)
    except Exception as exc:  # expansion is an optional refinement of the first-hop context
        logger.warning("squad: neighbour expansion for %s failed: %s", spec.id, exc)
    raw = "\n".join(lines)
    return number_context(raw or "", max_chars)


def make_context_fetcher(max_chars: int | None = None) -> ContextFetcher:
    """Build the ``fetch_context`` callable used by ``run_squad_task``."""
    limit = max_chars if max_chars and max_chars > 0 else _max_chars()

    async def _fetch(spec: SquadTaskSpec, state_: Mapping[str, Any]) -> tuple[str, list[str]]:
        return await fetch_task_context(spec, state_, limit)

    return _fetch
