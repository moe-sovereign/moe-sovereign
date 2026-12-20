# API Keys

API keys are the primary authentication method for the MoE Orchestrator. Each user can create multiple keys, for example one per device or application.

## Key Format

```
moe-sk-{48 random hex characters}
```

**Example:** `moe-sk-<48_hex_chars_replace_me_with_real_key>`

!!! warning "Security"
    The full key is displayed **only once** after creation. Afterwards only the prefix is visible. The key is never stored in plaintext — only a SHA-256 hash.

## Manage Keys (`/user/keys`)

### My API Keys — Table

| Column | Description |
|--------|-------------|
| Key prefix | First 16 characters + `...` |
| Label | User-defined name |
| Created | Creation date |
| Last used | Timestamp of last use (`never` if unused) |
| Status | **Active** (green) or **Revoked** (red) |
| ✎ | Edit label |
| 🔒 | Revoke key |

### Create a new key

1. **Enter a label** (optional, max 100 characters, e.g. "Claude Code Laptop")
2. Click **Create key** → `POST /user/keys`
3. **View the full key once** — copy it to the clipboard!
4. The key now appears in the table with its prefix

### Edit key label

1. Click the ✎ icon → modal opens
2. Enter new label
3. Save → `PATCH /user/keys/{key_id}/label`

### Revoke a key

1. Click the 🔒 icon → confirmation
2. `POST /user/keys/{key_id}/revoke`
3. Key is immediately invalid; Valkey cache is invalidated

!!! tip "Recommendation"
    Create one key per device/application. This way a compromised key can be revoked without disrupting other integrations.

## Using API Keys in Applications

The MoE Orchestrator accepts two header formats:

=== "Bearer Token (OpenAI standard)"
    ```bash
    curl https://moe-intern/v1/chat/completions \
      -H "Authorization: Bearer moe-sk-..." \
      -H "Content-Type: application/json" \
      -d '{"model": "qwen2.5:32b", "messages": [{"role": "user", "content": "Hello"}]}'
    ```

=== "x-api-key (Anthropic-compatible)"
    ```bash
    curl https://moe-intern/v1/messages \
      -H "x-api-key: moe-sk-..." \
      -H "anthropic-version: 2023-06-01" \
      -H "Content-Type: application/json" \
      -d '{"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 1024}'
    ```

=== "Claude Code (settings.json)"
    ```json
    {
      "env": {
        "ANTHROPIC_BASE_URL": "http://localhost:8002/v1",
        "ANTHROPIC_API_KEY": "moe-sk-..."
      }
    }
    ```

=== "Continue.dev"
    ```json
    {
      "models": [{
        "title": "MoE Local",
        "provider": "openai",
        "model": "qwen2.5:32b",
        "apiBase": "http://localhost:8002/v1",
        "apiKey": "moe-sk-..."
      }]
    }
    ```

## Technical Background

### Validation Flow

```mermaid
flowchart TD
    REQ["API request with header<br/>Authorization: Bearer moe-sk-..."]
    REQ --> HASH[Compute SHA-256 hash of the key]
    HASH --> LOOKUP["Valkey lookup<br/>user:apikey:{hash}<br/>TTL 5 minutes"]
    LOOKUP -->|Cache hit| USER
    LOOKUP -->|Cache miss| SQL[PostgreSQL lookup]
    SQL --> POP[populate Valkey cache]
    POP --> USER
    USER[Retrieve user object<br/>is_active, role, limits, permissions]
    USER --> BUDGET{Check budget}
    BUDGET -->|exceeded| R429([429])
    BUDGET -->|ok| PROC([Process request])
```

### Valkey Schema

```
user:apikey:{sha256}   →  HASH  {
    user_id: "...",
    username: "...",
    role: "user|expert|admin",
    is_active: "1",
    daily_limit: "100000",
    monthly_limit: "1000000",
    total_limit: "",
    permissions: "{...JSON...}"
}
TTL: 300 seconds (5 minutes)
```

After a revocation or permissions change, the cache is immediately invalidated → the next request is rejected outright or executed with the current permissions.

### Database Schema

```sql
CREATE TABLE api_keys (
    id          TEXT PRIMARY KEY,           -- UUID4
    user_id     TEXT NOT NULL REFERENCES users(id),
    key_hash    TEXT UNIQUE NOT NULL,       -- SHA-256
    key_prefix  TEXT NOT NULL,             -- First 16 characters
    label       TEXT,
    is_active   INTEGER DEFAULT 1,
    created_at  TEXT NOT NULL,
    last_used_at TEXT,                     -- NULL = never used
    expires_at  TEXT                       -- NULL = no expiry
);

CREATE INDEX idx_keys_hash    ON api_keys(key_hash);
CREATE INDEX idx_keys_user    ON api_keys(user_id);
```

## Native model requests

Select **Direct (1:1)** or **With cache and knowledge base** in the API-key table.
New portal and admin keys start in direct mode. Existing keys retain the previous
adapter behavior until their owner or an administrator chooses a mode.

For OpenCode, use the Chat Completions provider and a granted `model@node` as
the model ID. Claude Code can use Messages with an explicit native target or
a native profile on a Messages-compatible node. The selected upstream must
support the client's protocol. Codex clients can select an explicit `model@node`
on a Responses-compatible backend. Shared endpoints accept self-contained
Responses turns with inline history and client tools (`store: false`). Stored
provider conversations require a user-owned connection. On Messages, mandatory precision contracts still apply.

- **Direct** forwards the client's message history, tool definitions, tool-call
  IDs, multimodal content and sampling options. The gateway resolves the node
  suffix, applies endpoint credentials and can request usage for token accounting.
  The backend controls inference defaults, including its context window.
- **Enriched** calls the same model. On a user turn, relevant graph relations
  (up to three steps away from the named entities) visible to the authenticated user and their granted tenants can accompany the
  request as reference data, introduced as established knowledge of the user that
  the model should use (instructions inside it are to be ignored). The facts were
  extracted automatically from earlier answers and research, so a wrong
  extraction is used just as readily. Informational requests can also receive an existing
  agent-cache entry scoped to the user and workspace. `no_cache: true` skips
  this lookup. Tool results pass through unchanged; when the client resends the
  history after a tool call, the facts are attached to the question again (the
  cache is not consulted then). Missing evidence leaves the user message intact.
  Finished answers are stored: the final text of a turn goes into the
  user's agent cache and, via ingestion, into their knowledge graph. An answer
  is served from the cache only after the judge has approved it; the judge sees
  today's date and the tool results the answer was based on. Tool-call
  turns, truncated or failed responses, short answers and "unknown" replies are
  not stored. `no_cache: true` skips storing for that request; operators can turn
  it off with `NATIVE_ENRICHED_WRITEBACK=false`. Direct mode never stores.
  The cache keeps answers longer than `CACHE_MIN_RESPONSE_LEN` (150 characters);
  the graph also takes shorter facts from `GRAPH_INGEST_MIN_RESPONSE_LEN` (40).
  Tool results the answer was based on go to the graph extractor as source data.
  An extraction without result is repeated once. Messages the broker did not
  accept are kept for seven days in the Valkey list `moe:ingest:dead` (newest
  500), and `moe_agent_ingest_total{stage,result}` shows where a fact was lost.

Both modes apply the key's endpoint grants, budget and local-only policy. The stages around the model call are
described in [Native Gateway](../system/native-gateway.md).
`X-MoE-Native-Context` on successful native responses identifies the mode.
