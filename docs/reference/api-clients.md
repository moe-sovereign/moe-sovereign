# Notes for API clients

Status: **current** (verified against `services/pipeline/chat.py` and `routes/gates.py`, 2026-12-20).

## Held answers: HTTP 202 instead of a completion

When the trust or Cynefin check requires a human decision, a non-streaming request to `/v1/chat/completions`
returns **HTTP 202** and no completion:

```json
{"id": "chatcmpl-…", "object": "moe.hitl_gate", "status": "pending_human_approval",
 "gate_id": "…", "reason": "…"}
```

An SDK that expects `object: "chat.completion"` fails to parse this. The answer is released by an approval:

```bash
curl -X POST -H "Authorization: Bearer $KEY" http://localhost:8002/gates/<gate_id>/approve
```

The response contains `response_draft`. `GET /gates` lists pending gates and `POST /gates/<id>/reject` rejects one.
Who may decide is checked per gate; the system key and admin keys always may.

## Session context search is not knowledge-base search

`POST /v1/context/search` searches the indexed context of one conversation session (Valkey). For an unknown session it
returns `{"chunks": "", "indexed": false}`. It does not query the uploaded documents or the knowledge graph. Use the
`knowledge_*` tools of the MCP knowledge service (`:8004/mcp`) or a normal chat request with the knowledge base enabled.

## Keys

- User keys (`moe-sk-…`) call the `/v1` API and the MCP services. What a user learns is stored under that user's tenant.
- `SYSTEM_API_KEY` (`moe-sys-…`) is for service-to-service calls: `moe-admin` uses it for the ingestion trigger and the
  maintenance proxies, and `/graph/*` and the `/v1/admin/*` statistics accept it. `install.sh` generates it; with a
  manual setup, set it in `.env` and recreate `moe-admin` and `langgraph-app`. Without it the upload-then-ingest button
  answers 503 with this hint.
- Admin users' keys also pass the admin routes (`is_admin` is written to the key cache when the user is synced; a key
  cached earlier gains it when its cache entry is rewritten, at the latest after 24 hours).
