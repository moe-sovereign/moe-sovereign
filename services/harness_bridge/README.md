# Harness bridge

Part of the MoE Sovereign stack (compose profile `harness`). It runs the **official, unmodified** agent CLIs
headless and exposes each as an MCP endpoint. MoE Sovereign lists their models as `model@mcp-<server>`.

| Endpoint | CLI | Login stored in the volume |
|---|---|---|
| `/claude/mcp` | Claude Code | `~/.claude/.credentials.json` |
| `/codex/mcp` | OpenAI Codex CLI | `~/.codex/auth.json` |
| `/grok/mcp` | xAI Grok Build | `~/.grok/auth.json` |
| `/agy/mcp` | Google Antigravity CLI | `~/.antigravitycli`, `~/.gemini` |

`GET /health` (no auth) and `GET /status` (bearer token) report liveness and which CLIs have a login. Nothing
is published on the host: only the other containers of the stack reach `harness-bridge:8792`.

**Read the [subscription-terms notice](../../docs/system/mcp-subscription-terms-research.md) before logging in.**
Use only your own subscriptions, for your own work.

## Start

```bash
# .env: HARNESS_MCP_TOKEN=<random, at least 32 characters>   e.g. openssl rand -hex 32
#       HARNESS_BRIDGE_URL=http://harness-bridge:8792
docker compose --profile harness up -d --build harness-bridge
scripts/harness-login.sh claude     # once per CLI: claude | codex | grok | agy
scripts/harness-login.sh status     # which CLIs are logged in
```

With `HARNESS_BRIDGE_URL=http://harness-bridge:8792` and `HARNESS_MCP_TOKEN` in `.env`, the admin service registers
`mcp-claude-agent`, `mcp-codex-agent`, `mcp-grok-agent` and `mcp-agy-agent` at its start. Servers with these names
that already exist are left alone; set `HARNESS_BRIDGE_SEED=false` to stop the registration.
Grant access per user with `model_endpoint` permissions such as `*@mcp-claude-agent`.

## Safety

Runs are always read-only in a sandbox working directory; callers cannot choose mode or directory. Prompts are
capped, every request needs the bearer token, and Host headers are allow-listed. The container runs as an
unprivileged user without extra capabilities and keeps the logins in its own volume, never in the image.
