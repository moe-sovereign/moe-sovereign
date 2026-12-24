# Harness bridge

Part of the MoE Sovereign stack (compose profile `harness`). It runs the **official, unmodified** agent CLIs
headless and exposes each as an MCP endpoint. MoE Sovereign lists their models as `model@mcp-<server>`.

| Endpoint | CLI | Login stored in the volume |
|---|---|---|
| `/claude/mcp` | Claude Code | `~/.claude/.credentials.json` |
| `/codex/mcp` | OpenAI Codex CLI | `~/.codex/auth.json` |
| `/grok/mcp` | xAI Grok Build | `~/.grok/auth.json` |
| `/agy/mcp` | Google Antigravity CLI | `~/.gemini/antigravity-cli` |
| `/copilot/mcp` | GitHub Copilot CLI | `~/.copilot` (token stored in the volume as plain text, see below) |
| `/opencode/mcp` | OpenCode, free Zen models only | none (no login) |

`GET /health` (no auth) and `GET /status` (bearer token) report liveness and which CLIs have a login. Nothing
is published on the host: only the other containers of the stack reach `harness-bridge:8792`.

**Read the [subscription-terms notice](../../docs/system/mcp-subscription-terms-research.md) before logging in.**
Use only your own subscriptions, for your own work.

## Start

```bash
# .env: HARNESS_MCP_TOKEN=<random, at least 32 characters>   e.g. openssl rand -hex 32
#       HARNESS_BRIDGE_URL=http://harness-bridge:8792
docker compose --profile harness up -d --build harness-bridge
scripts/harness-login.sh claude     # once per CLI: claude | codex | grok | agy | copilot (OpenCode needs none)
scripts/harness-login.sh status     # which CLIs are logged in
```

With `HARNESS_BRIDGE_URL=http://harness-bridge:8792` and `HARNESS_MCP_TOKEN` in `.env`, the admin service registers
`mcp-claude-agent`, `mcp-codex-agent`, `mcp-grok-agent`, `mcp-agy-agent`, `mcp-copilot-agent` and `mcp-opencode-agent` at its start. Servers with these names
that already exist are left alone; set `HARNESS_BRIDGE_SEED=false` to stop the registration.
Grant access per user with `model_endpoint` permissions such as `*@mcp-claude-agent`.

## Safety

Runs are always read-only in a sandbox working directory; callers cannot choose mode or directory. Prompts are
capped, every request needs the bearer token, and Host headers are allow-listed. The container runs as an
unprivileged user without extra capabilities and keeps the logins in its own volume, never in the image.

## Copilot and OpenCode specifics

- **Copilot.** The container has no credential store, so `copilot login --device-code` stores its token as plain text in
  `~/.copilot/config.json` of the `harness-home` volume (`storeTokenPlaintext`), like the other CLIs keep their
  `auth.json`. Treat the volume as a secret. The CLI cannot list models non-interactively; `harness_models` returns the
  list in `HARNESS_COPILOT_MODELS` (default `auto,claude-sonnet-5.5`). Every call uses one premium request of the plan.
  Read-only calls offer the model no tools.
- **OpenCode.** Only the vendor's free models are accepted; paid models are refused whatever the configuration says.
  By default only free models whose provider documents "not used for training" are offered (`muse-ember-1.1-free`,
  `subq-savant-1.4-free`, state 2026-12-23). `HARNESS_OPENCODE_MODELS` takes a comma-separated list or `all-free`,
  which also enables models whose data may be used for training (`big-pickle`, `iceman-free`, `flint-v1.1-free`, the
  NVIDIA trial endpoints) or whose handling is not documented. `harness_models` reports `data_handling` per model. The free tier has
  a usage limit; when it is reached the call fails with "free usage limit reached (retry in about N min)".
