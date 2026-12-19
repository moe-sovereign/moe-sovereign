"""Follow facts over several steps: plant -> coolant -> manufacturer -> contact.

A question names the start of such a chain and asks for its end, so the facts in between
have to be retrieved although they share no word with the question.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import List

from graph_rag.names import plain_entity_name

MAX_HOPS = 3
MAX_SEEDS = 10
FACTS_PER_HOP = 20
HUB_DEGREE = 25  # beyond the start, do not expand entities like "GitHub" that connect everything

_IDENTIFIER = re.compile(r"[^\W_]+(?:[-.:/_][^\W_]+)*")

_SEEDS = """
MATCH (a:Entity)
WHERE (a.tenant_id IS NULL OR a.tenant_id IN $tenants)
WITH a, toLower(a.name) AS name, toLower(coalesce(a.aliases_str, '')) AS aliases
UNWIND $terms AS t
WITH a, t WHERE name CONTAINS t OR aliases CONTAINS t
WITH t, collect(a) AS hits
UNWIND hits AS a
// a term that fits few entities says more than one that fits hundreds ("version")
WITH a, sum(1.0 / size(hits)) AS weight
RETURN a.name AS name ORDER BY weight DESC, name LIMIT $limit
"""

_STEP = """
MATCH (a:Entity)-[r]-(b:Entity)
WHERE a.name IN $frontier
  AND (a.tenant_id IS NULL OR a.tenant_id IN $tenants)
  AND (b.tenant_id IS NULL OR b.tenant_id IN $tenants)
  AND (r.tenant_id IS NULL OR r.tenant_id IN $tenants)
  AND NOT 'valid_to' IN keys(r)
  AND ($start OR COUNT { (a)--() } <= $hub)
RETURN startNode(r).name AS subject, type(r) AS relation, endNode(r).name AS object,
       r.source AS source, r.valid_from AS valid_from, r.source_ref AS source_ref, b.name AS next
ORDER BY coalesce(r.verified, false) DESC, coalesce(r.confidence, 0) DESC, subject, object
LIMIT $limit
"""


TIME_CRITICAL_RELATIONS = frozenset({"HAS_VERSION"})
OUTDATED_AFTER_DAYS = 30


def _age_days(day: str) -> int:
    try:
        return (datetime.now(timezone.utc).date() - datetime.fromisoformat(day).date()).days
    except ValueError:
        return 0


def _recorded_on(valid_from) -> str:
    """Day a relation was recorded (valid_from is epoch milliseconds), or ''."""
    try:
        return datetime.fromtimestamp(float(valid_from) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def identifiers(text: str) -> List[str]:
    """Names with a digit or a path, e.g. "Korvath-7497", "192.168.1.10" or "ollama/ollama"."""
    found = [t for t in _IDENTIFIER.findall(text) if len(t) >= 4 and any(not c.isdigit() for c in t)
             and (any(c.isdigit() for c in t)
                  or ("/" in t and all(len(part) >= 3 for part in t.split("/"))))]
    return list(dict.fromkeys(found))


def project_names(ids: List[str]) -> List[str]:
    """The project part of owner/repo paths ("caddyserver/caddy" -> "caddy").

    Extracted facts usually name the project, not the path a question uses for it."""
    names = [i.rsplit("/", 1)[1] for i in ids if "/" in i]
    return list(dict.fromkeys(n for n in names if len(n) >= 4))


async def chain_facts(driver, terms: List[str], tenants: List[str], max_facts: int = 40,
                      seeds: List[str] | None = None) -> List[dict]:
    """Facts within MAX_HOPS of the start entities, nearest first, direction preserved.

    The start is `seeds` (entity names) if given, else the entities matching `terms`."""
    terms = [t.lower() for t in terms]
    if driver is None or not (terms or seeds) or not tenants:
        return []
    facts: List[dict] = []
    seen_facts: set = set()
    async with driver.session() as session:
        if seeds:
            frontier = list(seeds)
        else:
            result = await session.run(_SEEDS, terms=terms, tenants=tenants, limit=MAX_SEEDS)
            frontier = [row["name"] async for row in result]
        visited = set(frontier)
        for hop in range(MAX_HOPS):
            if not frontier or len(facts) >= max_facts:
                break
            result = await session.run(_STEP, frontier=frontier, tenants=tenants, start=hop == 0,
                                       hub=HUB_DEGREE, limit=FACTS_PER_HOP)
            frontier = []
            async for row in result:
                fact = {k: row[k] for k in ("subject", "relation", "object", "source")}
                fact["subject"], fact["object"] = plain_entity_name(fact["subject"]), plain_entity_name(fact["object"])
                recorded = _recorded_on(row.get("valid_from"))
                if recorded:  # "latest" is only true as of the day the fact was recorded
                    fact["recorded"] = recorded
                    if row["relation"] in TIME_CRITICAL_RELATIONS and _age_days(recorded) > OUTDATED_AFTER_DAYS:
                        fact["may_be_outdated"] = True
                if row.get("source_ref"):
                    fact["from"] = row["source_ref"]
                key = (fact["subject"], fact["relation"], fact["object"])
                if key not in seen_facts:
                    seen_facts.add(key)
                    facts.append(fact)
                if row["next"] not in visited:
                    visited.add(row["next"])
                    frontier.append(row["next"])
    return facts[:max_facts]
