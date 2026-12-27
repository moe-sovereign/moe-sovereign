# Metadata of MCP model calls and real context windows

MoE Sovereign hands quota, rate-limit and cost information to the client **where the backend reports it**, and it
reports the context window a model really runs with. A field that a backend does not provide is absent; nothing is
estimated, except the prompt limit explained below.

## What each backend reports

| Backend | Quota windows | Cost | Other |
|---|---|---|---|
| Claude Code | 5-hour and 7-day utilisation with reset time (from the CLI's rate-limit event) | `total_cost_usd` (API-equivalent) | tokens |
| Codex | primary and secondary window with reset time (from the CLI's session log) | not reported | tokens |
| Grok Build | not reported | `total_cost_usd` | tokens |
| Antigravity | not reported | not reported | tokens |
| Copilot | not reported | not reported | premium requests used by the call |
| OpenCode free models | not reported | `0` | the free tier answers HTTP 429 with a waiting time when it is used up |
| Ollama nodes | not applicable | not applicable | loaded context window |

The cost of a subscription call is what the vendor CLI computes for the call at API prices. It is not an invoice.

## Where the client finds it

- **Response headers** (also on streams, from the last observation): `X-MoE-Cost-USD`, `X-MoE-Premium-Requests`,
  `X-MoE-Quota: five_hour=31.0%@<reset epoch>;seven_day=43.0%@<reset epoch>`.
- **Chat Completions body**: a top-level `moe` object (`cost_usd`, `premium_requests`, `quota`); on streams it is part of the
  final usage chunk (`stream_options.include_usage`).
- **`GET /v1/moe/meta?model=<model>@<server>`** with the usual API key. For an MCP model: `quota`, `limits`
  (`hourly_calls` with `limit`, `used`, `remaining`, `resets_at`; request rate; concurrency) and `last_call` of the calling
  user. For an Ollama node: `context` with `length` and `source`. The key needs the grant for the model.

The quota belongs to the subscription and is shared by everyone who uses that MCP server; `last_call` is per user.

## Context window

`GET /v1/models` reports `context_length` together with `context_source`:

| `context_source` | Meaning |
|---|---|
| `loaded` | the allocation the model has in Ollama right now (`/api/ps`) |
| `last-loaded` | the allocation MoE last saw this model loaded with (kept 30 days) |
| `modelfile` | an explicit `num_ctx` of the Modelfile |
| `prompt-limit` | MCP models: MoE flattens the conversation into one prompt of at most `MCP_NATIVE_MAX_PROMPT_CHARS` (default 800000, about 200000 tokens; Copilot and OpenCode: `MCP_NATIVE_ARGV_MAX_PROMPT_CHARS`, 100000) characters and drops the oldest turns beyond it, so a client has to compact at about a quarter of that many tokens |

The GGUF training maximum is **not** reported as the context window. A model MoE has never seen loaded has no
`context_length`; clients should then assume a small window.

## OpenCode

`integrations/opencode/moe-meta-tui.js` is a TUI plugin that shows quota, cost and the hourly call count after every
answer of an MoE model. Register it in `~/.config/opencode/tui.jsonc`:

```jsonc
{ "plugin": ["./moe-meta-tui.js"] }
```

Copy the file next to that config. `MOE_META_TOAST=0` turns the notice off. The model discovery plugin that registers
the MoE models uses `context_length` as the model's context limit and the default 262144 (`MOE_DEFAULT_CTX`) when it is missing
(see the plugin below), so that OpenCode compacts relative to the real limit.

### Model discovery plugin

`integrations/opencode/moe-models.js` is an OpenCode plugin that lists all models of `/v1/models` in the model
picker. Copy it to `~/.config/opencode/plugins/` and set `"options": { "discoverModels": true }` on the MoE provider
in `opencode.json`. It groups the models by the `@suffix` of their id into one provider per connection, node or MCP
server, takes the context window from the entry (default 262144 without a value, `MOE_DEFAULT_CTX` overrides it) and
reads the API key from the provider headers, `options.apiKey` or `auth.json`.

Filters per start (comma separated): `MOE_MODELS_INCLUDE` and `MOE_MODELS_EXCLUDE` by suffix, `MOE_MODEL_SOURCES` by
`moe.source` (`connection`, `endpoint`, `mcp`, `mode`, `local`), for example `MOE_MODEL_SOURCES=connection` to see
only the own connections. OpenCode requires `time.released`, so every model gets its own family (the id) and a fixed
date while MoE reports neither. Whether OpenCode Desktop shows all models was not checked; the CLI does.

## Model catalog: sources and free models

`GET /v1/models` marks where each entry comes from in `moe.source`:

| `moe.source` | Entries |
|---|---|
| `connection` | models of the caller's active API connections (`model@connection`) |
| `endpoint` | `model@node` grants of the key |
| `mcp` | models of MCP model servers (subscription agents) |
| `mode` | MoE modes and expert templates |
| `local` | key-less list: models of the configured inference nodes |

Free models carry `tags: ["free"]` and `moe.free: true`. The flag comes from the tags in the connection's model list, from a `:free` or `-free` model id, or from the OpenCode bridge, which only offers free models. Nothing else is guessed.

Without an API key only the local inference nodes are listed (`PUBLIC_MODELS_MODE`, default `local`); an invalid key returns 401. The OpenCode plugin can show a subset with `MOE_MODEL_SOURCES=connection,mcp` (comma separated, default all).

### Free models from the providers' price lists

Whether a model is free is decided from data the provider already returns from `GET /models` when MoE refreshes a
connection's model list. No chat call is made, so no tokens are spent and a paid account cannot incur cost.

| Evidence | Verdict | Confidence |
|---|---|---|
| Listing prices: input and output are 0 and no other price (per request, second, image, cache) is above 0 | free | `high` |
| Listing prices: any price above 0 | paid | `high` |
| No prices in the listing, id ends with `:free` or `-free` | free | `medium` |
| No prices, the user tagged the model `free` | free | `medium` |
| Nothing of the above | unknown | none |

A token price of 0 alone is not enough: OpenRouter lists `request: 0.1` next to token prices of 0 for some models, and
DeepInfra prices audio and image models per second or image. Providers whose list carries no prices (for example
Mistral, ModelScope, Cerebras, DeepSeek, NVIDIA) stay unknown unless the id or a tag says free.

The result is stored per model in the connection's `models_cache` (`pricing` in USD per 1M tokens, `free_info` with
value, confidence, source, optional `conflict` and the check time) and shown in `/v1/models` as `moe.pricing` and
`moe.free_info`:

- On `high` confidence the `free` tag is added automatically. It is withdrawn again only if MoE added it itself and the
  price list later turns the model into a paid one.
- A `free` tag set by the user always stays (free tiers do not appear in price lists); a contradiction is reported as
  `conflict`. Removing or adding the tag against a `high` verdict is remembered and never overridden.
- An id that only looks free (`:free`) but is priced as paid loses the free flag. The endpoint monitor no longer sends
  chat probes to such a model.

#### Viewing, scanning and editing the list

Every connection has a **Free models** list, in the user portal (connection card, button *Free models*) and in MoE Admin
(*Endpoint monitoring*, button *Free detection*, for every connection). It shows each model with its free flag, the
verdict and what it is based on (price list, chat probe, model name, tag), the price in USD per 1M tokens, the last
chat probe and a note on contradictions. Free models are listed first; the list can be searched and filtered
(free, paid, unknown, conflicts, changed by me).

- **Refresh price list** re-reads `GET /models` and re-evaluates the prices. It costs no tokens.
- **Billing of this connection** is declared per connection: `unknown` (default), `free_account`, `prepaid`, `postpaid`.
  Only `free_account` allows chat probes, because an account without credit cannot be charged. Every other mode
  rejects probes on the server side (HTTP 400), not just in the interface.
- **Price list + chat probe** (free accounts only) sends one tiny chat request per chat model (embeddings,
  moderation, speech and reranking models are skipped; at most `FREE_SCAN_PROBE_CAP`, default 200, per run). Models whose
  price list already proves them free are skipped. A success means free, "payment required" means paid;
  a timeout, rate limit, server error or "not found" proves nothing and leaves the verdict unchanged. The run is a
  background job with status polling; only one runs per connection.
- **Editing:** *Mark as free*, *Not free* and *Automatic* act on the selection (or one model through the flag button).
  A choice survives every later refresh; *Automatic* hands the flag back to the evidence.
- A model flagged free whose chat probe finds no such model on the account is marked in the *Note* column.

API (portal: `/user/api/connections/{id}/...`, admin: `/api/endpoint-monitoring/connections/{id}/...`; the portal
only reaches the user's own connections, admin reaches all):
`GET free-models`, `POST free-scan` (`{probe, model_ids?}`), `GET free-scan/runs/{run}`,
`POST free-models/choice` (`{model_ids, action: free|not_free|auto}`), `PATCH billing-mode` (`{billing_mode}`).
