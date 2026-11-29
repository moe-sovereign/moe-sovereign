# Knowledge Base MCP Service (`mcp-knowledge`)

MoE Sovereign exposes its persistent knowledge infrastructure — the GraphRAG
knowledge graph, the Correction Memory and per-user episodic routing memory — as
a dedicated MCP (Model Context Protocol) service. External agents (OpenCode,
Claude Desktop, any MCP client) can therefore read the same sovereign knowledge
the orchestrated pipeline injects internally, without running the pipeline.

Status (2026-11-29): **V1, read-only, loopback.** Write tools
(`knowledge_assert_triples`, `knowledge_ingest_qa`) and LAN exposure are
validated-plan, not yet deployed (see Roadmap at the end).

## Service overview

| Property | Value |
|---|---|
| Container / Compose service | `mcp-knowledge` |
| Transport | MCP **Streamable HTTP** (stateless), endpoint `POST http://127.0.0.1:8004/mcp` |
| Health | `GET http://127.0.0.1:8004/health` |
| Auth | MoE API key as bearer token (`Authorization: Bearer moe-sk-…`), **fail-closed** |
| Tenant scope | every read is filtered to the key's user namespace + granted `graph_tenant`s |
| Source | `mcp_knowledge/` (server.py, auth.py, tenancy.py, Dockerfile) |
| Dependencies | Neo4j (`neo4j-knowledge`), Valkey (`terra_cache`) + Postgres (`moe_userdb`) for the auth fallback |

## Authentication and authorization

Requests must carry a valid MoE API key. Verification mirrors the orchestrator's
auth chain (`services/auth.py`):

1. `sha256(key)` → Valkey hash `user:apikey:<hash>` (30 s in-process cache).
2. On cache miss → Postgres fallback (`api_keys` + `permissions`).
3. Invalid/missing key → HTTP 401; the MCP layer is never reached unauthenticated.

A verified key yields an access token whose `subject` is the user id and whose
`claims.tenant_ids` is `[user:<uid>] + graph_tenant permissions` — the same
resolution the chat pipeline applies (`services/pipeline/chat.py`).

**Data isolation contract:** every read query filters
`(tenant_id IN $tenant_ids OR tenant_id IS NULL)`. Entities with `tenant_id =
NULL` are shared/public knowledge; entities stamped `user:<id>` are visible only
to that user. This is verified live with an isolation probe in the service's
test procedure (a foreign-tenant entity is invisible to `knowledge_search`).

`GET /v1` OpenAI-compatible endpoints are **not** part of this service; it speaks
MCP only.

## Tools (V1 — read-only)

| Tool | Arguments | Returns |
|---|---|---|
| `knowledge_query` | `query`, `categories?` | GraphRAG context (entities, relations, provenance) for a natural-language question — the same retrieval class the pipeline injects into experts. |
| `knowledge_search` | `term`, `limit≤50` | Entity list (name, type, source) matching a substring. |
| `knowledge_provenance` | `entity_name` | Versioned relation history (source model, confidence, validity) for one entity — contradiction and trust analysis. |
| `knowledge_corrections` | `category`, `limit≤20`, `min_confidence` | Correction Memory records (`wrong → correct`, confidence-weighted) for a category. |
| `knowledge_episode_hint` | `query`, `task_type` | The authenticated user's own past routing episodes (categories/tools/confidence). Private by construction; empty user fails closed. |
| `knowledge_stats` | — | Aggregate counts only (entities, relations, synthesis, flagged). No entity content. |

All tools return text payloads (JSON where structured) and never raise transport
errors for logical failures — they return `Error: …` strings instead, matching
the precision-tools convention.

## Client setup

### OpenCode (v2)

```jsonc
{
  "mcp": {
    "servers": {
      "moe-knowledge": {
        "type": "remote",
        "url": "http://127.0.0.1:8004/mcp",
        "oauth": false,
        "headers": { "Authorization": "Bearer {env:MOE_API_KEY}" },
        "codemode": false
      }
    }
  }
}
```

`codemode: false` exposes the six tools directly (recommended — the model picks
single retrieval tools; Code Mode adds an unnecessary scripting layer here).

### Generic Streamable-HTTP probe

```bash
curl -s -X POST http://127.0.0.1:8004/mcp \
  -H "Authorization: Bearer $MOE_API_KEY" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
```

Because the service is stateless, `tools/list` and `tools/call` work without a
prior `initialize` handshake or `Mcp-Session-Id`.

## Relationship to `mcp-precision`

`mcp-precision` (port 8003) remains the deterministic precision-tools server. Its
graph tools (`graph_query`, `graph_ingest`, `graph_provenance`) were fixed at the
same time this service was introduced: the container image now ships `config.py`
(the missing import that made all three return “Knowledge graph unavailable”), and
`graph_ingest` now reports honestly when no extraction LLM is configured.
Precision additionally serves Streamable HTTP at `/mcp-http/mcp` (next to the
legacy SSE mount), so OpenCode no longer needs an `mcp-remote` bridge for it.

**Division of labor:** precision tools are anonymous-safe (pure computation,
public data sources) and unauthenticated on loopback; the knowledge service holds
tenant-scoped, potentially private accumulated knowledge and therefore requires
API-key auth. Do not merge them.

## Roadmap (not yet implemented)

- **Write path (Phase 3):** `knowledge_assert_triples` (schema-validated,
  ontology-constrained, tenant-stamped, audit-logged) and `knowledge_ingest_qa`
  (extraction via `GRAPH_INGEST_MODEL` or the Kafka ingest topic). Requires
  per-tool permission gating and an explicit user decision.
- **LAN exposure:** currently loopback-only (`127.0.0.1:8004` binding in
  `docker-compose.yml`). Opening the binding is an explicit infrastructure
  decision (see repository `AGENTS.md` §3); auth is already fail-closed.
- **Semantic cache (ChromaDB L1) search** as an additional tool.
- **Rate limiting** per key on the knowledge service.
