"""Pure helpers for mcp-knowledge (stdlib only — host-testable)."""
from __future__ import annotations

CORRECTIONS_QUERY = """
MATCH (c:Correction)
WHERE c.category = $category
  AND c.confidence >= $min_confidence
  AND (c.tenant_id IN $tenant_ids OR c.tenant_id IS NULL)
RETURN c.wrong_summary AS wrong, c.correct_summary AS correct,
       c.source_model AS model, c.correction_source AS source,
       c.confidence AS confidence
ORDER BY c.confidence DESC, c.times_applied DESC
LIMIT $limit
"""

SEARCH_QUERY = """
MATCH (e:Entity)
WHERE (toLower(e.name) CONTAINS toLower($term)
       OR toLower(coalesce(e.aliases_str, '')) CONTAINS toLower($term))
  AND (e.tenant_id IN $tenant_ids OR e.tenant_id IS NULL)
RETURN e.name AS name, e.type AS type, e.source AS source
LIMIT $limit
"""

PROVENANCE_QUERY = """
MATCH (a:Entity {name: $name})-[r]->(b:Entity)
WHERE (a.tenant_id IN $tenant_ids OR a.tenant_id IS NULL)
  AND (b.tenant_id IN $tenant_ids OR b.tenant_id IS NULL)
RETURN type(r) AS relation, b.name AS target,
       r.source_model AS source_model, r.confidence AS confidence,
       r.version AS version, r.valid_from AS valid_from,
       r.superseded_version AS superseded_version
ORDER BY r.valid_from DESC
"""


def build_tenant_ids(user_id: str, permissions: dict) -> list[str]:
    """Mirror of services/pipeline/chat.py tenant resolution (personal first)."""
    if not user_id:
        return []
    personal = f"user:{user_id}"
    return [personal] + [
        t for t in (permissions.get("graph_tenant") or [])
        if isinstance(t, str) and t and t != personal
    ]
