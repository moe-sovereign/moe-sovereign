# MCP model endpoints (agent harness bridge)

Status: **implemented, Phase 1 (text only)**. Validated with unit and contract
tests on 2026-12-21. End-to-end validation against real subscription CLIs is
still pending.

## Purpose

Agent CLIs such as Claude Code, Codex, Grok Build and Google Antigravity use
their own subscription login. The *harness bridge* (`harness-mcp`, outside
this repository) exposes each CLI as an MCP server with one text tool
(`claude_ask`, `codex_ask`, `grok_ask`, `agy_ask`). MoE Sovereign can register
such an MCP server and offer its models as native `model@server` IDs, for
example `claude-sonnet-5-5@mcp-claude-agent`.

The value for MoE Sovereign is not the model call itself. It is that the
existing native context policy also applies to these models: with
`native_context_mode=enriched`, GraphRAG and cache evidence are attached to the
question and the finished answer is written back to the knowledge pipeline.
Knowledge therefore stays in MoE Sovereign when a client switches between
harness models.

## Request flow

1. A client (OpenCode, Open WebUI, Claude Code) calls Chat Completions,
   Messages or Responses with `model=<model>@<server>`.
2. `services/pipeline/native_proxy.py` resolves the endpoint. Admin MCP
   servers come from the Valkey projection `moe:mcp_model_servers`
   (`services/mcp_model_registry.py`); private MCP connections come from the
   key's `user_connections_json`.
3. `services/pipeline/mcp_native.py` optionally enriches the conversation,
   flattens it into one bounded prompt (`MCP_NATIVE_MAX_PROMPT_CHARS`, default
   100000 characters; oldest turns are dropped first), and calls the ask tool
   through `services/mcp_model_client.py` (MCP Streamable HTTP).
4. The answer is returned in the client's wire format (JSON or SSE with
   keep-alives), usage is logged (estimated when the harness reports none), and
   enriched answers are written back.

Keys without a native context policy use MCP model endpoints in `raw` mode,
because there is no legacy passthrough for them.

## Configuration

**Admin (MoE Admin → Inference Servers → MCP model servers).** Name, URL of one
harness endpoint (`http://host.docker.internal:8792/claude/mcp`), bearer token
and timeout. Saving probes `tools/list` and the model listing tool and stores
the model cache. PostgreSQL table `mcp_model_servers` is the authority.

**Access.** Grant `model_endpoint` permissions as for inference servers:
`*@mcp-claude-agent` lists the cached models and allows any model name on a
pinned `model@server` request; `sonnet@mcp-claude-agent` allows one model.

**Private connections (user portal → API connections, type `MCP`).** Need the
admin role or the feature permission `mcp_connections`. The right is checked
when the connection is created or changed, when the user's keys are projected
to Valkey, and again by the orchestrator on every request. Revoking the feature
disables existing MCP connections without deleting them.

## Security properties

- **local_only:** an MCP model endpoint never satisfies `local_only`, even when
  its URL is private, because the harness calls an external provider. Such
  requests fail with `local_only_violation` before any knowledge lookup or call.
- **Read-only:** the HTTP bridge ignores `mode`/`cwd` from callers and always
  runs read-only in its sandbox workspace. MoE also sends `mode=read-only` when
  the tool accepts it.
- **Authentication:** the bridge requires a bearer token (≥ 32 characters) and
  an allowlisted `Host` header. Tokens are encrypted at rest in PostgreSQL.
- **Untrusted output:** tool results are treated as data. Error messages to
  clients name only the server and model, never URLs or tokens.
- MCP model servers are not part of `INFERENCE_SERVERS`: no GPU health,
  warm-up, expert-template or dynamic-router use.

## Phase 1 limits

- Client tool schemas are not relayed; responses carry `X-MoE-MCP-Tools:
  ignored`. OpenCode can chat with the model but cannot let it edit files
  through MoE.
- Images and files are replaced by placeholders.
- Streaming is emitted after the harness turn (keep-alives meanwhile).
- No harness session reuse: each request is one stateless CLI turn, so long
  conversations cost a full prompt per turn.
- Subscription terms of the providers may restrict indirect use; the operator
  is responsible for checking them.

## Planned (not implemented)

- Tool relay (JSON envelope, as in the bridge's OpenAI proxy).
- Loop prevention metadata when harness CLIs themselves have MoE Sovereign
  configured as an MCP server.
