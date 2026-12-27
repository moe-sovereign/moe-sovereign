# MCP model endpoints (agent harness bridge)

Status: **implemented, Phase 1 (text only)**. Validated with unit and contract
tests on 2026-12-21. On 2026-12-23 one end-to-end call (Claude model,
Chat Completions, API key with the `mcp_connections` feature) and the model
listing of four harness servers (47 models) were checked against a live
installation. Only that one call was exercised; Codex, Grok and Antigravity
models have been probed (`tools/list`, model listing) but not chatted with
through MoE Sovereign.

> **Read [Subscription terms and operator responsibility](#subscription-terms-and-operator-responsibility)
> before enabling this feature.** Routing requests through consumer
> subscriptions can violate the provider's terms and can get the subscription
> suspended.

## Purpose

Agent CLIs such as Claude Code, Codex, Grok Build, Google Antigravity, GitHub Copilot and OpenCode use
their own subscription login. The *harness bridge* (`harness-mcp`, outside
this repository) exposes each CLI as an MCP server with one text tool
(`claude_ask`, `codex_ask`, `grok_ask`, `agy_ask`, `copilot_ask`, `opencode_ask`). MoE Sovereign can register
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
   800000 characters, about 200000 tokens; Copilot and OpenCode take the prompt as a
   command-line argument and stay at `MCP_NATIVE_ARGV_MAX_PROMPT_CHARS`, 100000;
   oldest turns are dropped first), and calls the ask tool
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

## Visibility and monitoring

An MCP model call is registered exactly like an API request. It appears as an
active request in Live Monitoring (admin) and in "my requests" (user portal)
while it runs, then in the process history. `moe_mode` is `native_raw` or
`native_enriched`, `backend_host` is the MCP server name (for example
`mcp-claude-agent`), and usage is written to the usage log under the calling
key. Requests that a client sends straight to a local harness proxy (for
example an OpenCode provider that points at `127.0.0.1:8791`) never reach MoE
Sovereign and therefore are not shown. Point the client at MoE Sovereign and
select a `model@mcp-<server>` model to make the call visible.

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

## Client tools (function calling)

Agent clients such as OpenCode build mode send tool definitions (shell, read, edit ...). The harness itself only
answers text, so MoE bridges the tools:

1. The tool definitions of the request (Chat Completions, Responses or Anthropic format) are put into the prompt as a
   compact list together with a fixed call protocol.
2. The model answers with `<tool_call>{"name": ..., "arguments": {...}}</tool_call>` blocks (one per call, at most 8,
   or 1 with `parallel_tool_calls: false`).
3. MoE parses them and returns real tool calls (`tool_calls` / `tool_use` / `function_call`, finish reason
   `tool_calls` / `tool_use`). The **client** runs the command on its own machine with its own credentials and sends
   the result back; earlier calls and results are shown to the model as `<tool_call>` and `<tool_result>` blocks.

Nothing is executed on the server and the bridge stays read-only. The response carries `X-MoE-MCP-Tools: bridged`
(`ignored` only when the client sends `tool_choice: none` or no usable tool).

Properties to know:

- Every tool step is one call against the subscription (one premium request for Copilot) and counts towards
  `MCP_MAX_CALLS_PER_HOUR`; an agent session of many steps uses the budget quickly.
- An answer with a started but unusable `<tool_call>` block, or no call although `tool_choice` demands one, is retried
  once (a second harness call, usage is summed). Unknown tool names are never turned into calls.
- The tool list is shortened step by step (parameter texts, then descriptions) to fit about a third of the prompt limit.
- Answers that contain tool calls are not written back to the knowledge graph.
- Verified with Claude, Codex, Grok and Antigravity models and with OpenCode (the shell tool ran on the client).
  Whether a model keeps to the format depends on the model; weak models may answer in plain text instead.

## Phase 1 limits

- Images and files are replaced by placeholders.
- Streaming is emitted after the harness turn (keep-alives meanwhile).
- No harness session reuse: each request is one stateless CLI turn, so long
  conversations cost a full prompt per turn.
- Subscription terms of the providers may restrict indirect use; see the
  next section.

## Subscription terms and operator responsibility

> A detailed, dated reading of the vendors' terms is in [Subscription terms for MCP model endpoints: AI-assisted research](mcp-subscription-terms-research.md) (captured 2026-12-23).

**This is not legal advice, and it is not an endorsement of any particular use.**
MoE Sovereign does not obtain, store or share subscription credentials; the
harness bridge runs each vendor's own, unmodified CLI in its headless mode
(`claude -p`, `codex exec`, `agy -p`, `grok -p`) under the login of the host
user. The MCP layer is the bridge's own wrapper, not an MCP server offered by
the vendors.
But the feature turns a consumer or prosumer subscription into a model that
other clients (and, on an admin-registered server, other MoE users) can call
through an API. Subscription terms are written for people using the vendor's
own apps, and several vendors have restricted exactly this pattern. The
operator alone decides whether a given setup is permitted, and carries the
consequences, which can include suspension of the subscription or account.
Vendors change these terms; the table reflects what could be read on
**2026-12-23**, not a guarantee of what applies today.

| Vendor / product | What the terms say (short quotes, see source) | Consequence for this feature |
|---|---|---|
| **Anthropic**: Claude Free, Pro, Max, Ultra | The [Claude Code legal page](https://code.claude.com/docs/en/legal-and-compliance) limits OAuth login to "ordinary use of Claude Code and other native Anthropic applications". Third-party developers may not "route requests through Free, Pro, Max, or Ultra plan credentials on behalf of their users", and products should use API-key authentication. An end user signing in to the *unmodified* Claude Code binary with their own plan is not prevented. The [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) (effective 2025-10-08, section 3) forbid access "through automated or non-human means, whether through a bot, script, or otherwise" unless via an API key or where Anthropic explicitly permits it; section 2 forbids sharing account credentials. Headless mode (`claude -p`) is not addressed on either page. | The credential clauses (OAuth only for Anthropic's own apps, no routing through plan credentials) target tools that obtain or hold subscription tokens; the harness bridge does not, it runs the unmodified Claude Code binary under the operator's own login. What remains open is whether headless use of that binary as a model backend for other programs counts as ordinary individual use or as automated access under the Consumer Terms. No explicit permission found. Risk rises sharply when several users or applications share one plan; use an API key (Commercial Terms) for products, teams and unattended automation. Team and Enterprise plans are under the Commercial Terms; check your agreement. |
| **Google**: Antigravity | The [Antigravity Additional Terms](https://antigravity.google/terms), section 6 (page shows no date), prohibit using "entitlements or credentials (such as OAuth tokens)" in third-party software outside the official runtime, modifying the runtime, "repurposing the Antigravity harness to act as a raw model proxy for an external agent loop", and "sharing, pooling, or reselling individual entitlements across multiple users". Permitted: running the unmodified harness through supported interfaces, "calling it as a tool or subagent from another harness", and using the CLI "in headless mode". Violations "may result in suspension of your Antigravity access with an appeal path". The terms say this has no impact on the broader Google account. The [Gemini API terms](https://aistudio.google.com/docs/terms) (effective 2026-03-23) have no clause on consumer subscriptions. | Calling the CLI headless as a tool is permitted in principle. Offering it as a general model to clients whose own agent loop drives it, which is what `model@mcp-agy-agent` does, comes close to the "raw model proxy" prohibition. Google forum replies (not binding) read it more strictly. Never share one entitlement across users. For direct Gemini access use a Gemini API key. |
| **OpenAI**: ChatGPT Plus/Pro, Codex | The [Terms of Use](https://openai.com/policies/eu-terms-of-use/) (EU, updated 2026-01-16) prohibit "Automatically or programmatically extracting data or Output" and sharing account credentials. The [Sign in with ChatGPT terms](https://openai.com/policies/sign-in-with-chatgpt-terms/) (effective 2026-11-04) apply to third-party apps that use that login. They prohibit "Pooling, transferring, reselling, gifting, or sharing ChatGPT plan usage or Authentication Tokens" and "Using one user's subscription to fulfill another user's requests", and require that requests "originate from the user's local runtime or a remote runtime only that user controls". The Codex authentication page (read as a summary only) names API keys as the recommended default for automation and CI. | A single user running Codex under their own login for their own requests is closest to what OpenAI describes. Serving several users from one plan is prohibited. Whether a bridge counts as "programmatic extraction" is not settled by the text; get written confirmation from OpenAI before relying on it. The Sign in with ChatGPT terms (§3.1) add: "Do not provide general-purpose API access for other tools or unrelated requests"; they address developers of apps with that sign-in and do not mention the Codex CLI, so their reach here is open (see the [research page](mcp-subscription-terms-research.md)). |
| **xAI**: Grok, SuperGrok, Grok Build | **Not verified.** The consumer terms could not be retrieved (HTTP 403). A search excerpt of the [SpaceXSI Acceptable Use Policy](https://x.ai/legal/acceptable-use-policy) lists access "through unauthorized automated or non-human means, whether through a bot, script, or otherwise" as a violation that can lead to suspension. No terms specific to a Grok CLI or coding-agent subscription were found. The Grok Build documentation (the product that replaced Cursor's name, see below) describes headless scripting and ACP use. | Treat as restrictive until you have read the current terms at [x.ai/legal](https://x.ai/legal). |
| **GitHub Copilot** (Copilot CLI) | No Copilot-specific restriction on automated or scripted use was found. The [Copilot CLI documentation](https://docs.github.com/en/copilot/concepts/agents/copilot-cli/about-copilot-cli) supports `-p` / piped prompts and an ACP server that "allows you to use Copilot CLI as an agent in any third-party tools, IDEs, or automation systems" (public preview). General terms still apply: "Your login may only be used by one person" and "You may not share API tokens to exceed GitHub's rate limitations" ([Terms of Service](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service), 2026-04-27); the [Acceptable Use Policies](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies) allow suspension for "significantly excessive" use. | Lowest risk of the vendors reviewed, because the vendor itself documents headless and third-party use of its CLI. Still one person per login, and a bridge that fans one plan out to several clients or users is not covered. No bridge for Copilot ships with MoE Sovereign. |
| **Z.ai**: GLM Coding Plan | The [FAQ](https://docs.z.ai/devpack/faq) says plan quota works only in supported tools and that "The subscriber shall not use the subscription benefits in any unsupported tools or scenarios". The [subscription terms](https://docs.z.ai/legal-agreement/subscription-terms) (section 4.2) bar "directly invoking model APIs from your own applications, bots, websites, SaaS products or other systems" and reselling, repackaging or proxying the plan to third parties; the plan is licensed to one natural person (4.3). The [usage policy](https://docs.z.ai/devpack/usage-policy): "Account sharing or multi-user access is prohibited"; consequences include rate limiting, freezing and bans. Terms of Use (2026-12-05) forbid using the service to train competing models. | A gateway such as MoE Sovereign is not a listed tool. Calls "from your own applications ... or other systems" are named as prohibited. High risk. |
| **Kimi Code** (Moonshot AI) | The [documentation](https://www.kimi.com/code/docs/) (Chinese; translated here) says members may use the benefits in official clients and third-party platforms through an API key, and names Claude Code, OpenCode, Codex and Hermes Agent. Altering the client identifier (User-Agent) counts as a violation and may suspend membership benefits. All devices and API keys share one quota. The [Open Platform terms](https://platform.kimi.ai/docs/agreement/modeluse) (2026-07-30; may not govern the membership) forbid sharing credentials and transferring API keys. The membership agreement itself could not be read. | Using the API key from a listed third-party tool is supported. A gateway that presents its own client identity, or serves several users from one key, would not be. Unverified for gateways. |
| **Qwen Code / Alibaba Cloud Coding Plan** | The legacy free Qwen OAuth allowance ended 2026-04-15. The [Qwen Code README](https://github.com/QwenLM/qwen-code) documents headless use (`qwen -p` "in scripts, CI/CD, or batch jobs") and its [privacy document](https://github.com/QwenLM/qwen-code/blob/main/docs/users/support/tos-privacy.md) refers to Alibaba Cloud's own terms for the Coding Plan. Those terms could not be found. | Not verified. No statement on gateways, sharing or automation of the subscription. |
| **Cursor / Grok Build** | The Cursor site now reads "Cursor is now Grok Build", and its CLI documentation moved to [docs.grok.com/build](https://docs.grok.com/build/overview). The documentation supports headless use "in scripts or bots", ACP, and names an API key for "CI and scripts". The [Terms of Service](https://cursor.com/terms-of-service) (Anysphere, 2026-09-03, section 1.5) forbid to "harvest, scrape, or extract data from the Service", to reverse engineer it and to "rent, lease, lend, or sell the Service"; the account holder is responsible for all activity. The Acceptable Use Policy was not read, and it is unclear which terms govern a Grok Build plan that is "sold as part of The X Subscription". | Scripted use of the vendor's own CLI is documented. Exposing it to other clients as a model is not addressed and may collide with the scraping and resale clauses. Not verified. |

**Not reviewed.** Other subscription clients with a vendor binding (for example JetBrains AI, Windsurf, Mistral Vibe, Amp) were not looked at, and no harness bridge for them ships with MoE Sovereign. Assume comparable limits until you have read their terms.

**Knowledge base and cache make this more than a pass-through.** In `enriched`
mode the finished answer is written back: the question and answer go to the
agent cache (`moe_agent_cache`, scoped to the calling user), the facts are sent
through the Kafka ingestion topic to the knowledge base, and a judge may promote
the cached answer so that it is served to later requests **without calling the
vendor again**. Vendor terms were written for interactive use of a service, and
several of them restrict "programmatic" extraction of output (OpenAI), automated
extraction of data (Cursor / Grok Build, Anthropic) or training of competing
models on output (OpenAI, Z.ai). Storing and re-serving vendor output, building
a persistent knowledge graph from it, or feeding it into fine-tuning datasets
goes further than a single relayed answer, and none of the terms read above
addresses it explicitly. Three measures keep this under control:

- **Provenance.** Every cache entry written from an MCP answer carries
  `origin=mcp:<server>` in its metadata, and the knowledge-graph edges carry
  `source_model=<model>@<server>`, so such records can be found, excluded or
  deleted.
- **Write-back mode** `MCP_WRITEBACK_MODE`: `full` (default: store, and a judge
  may release the entry for serving), `no-serve` (store and mark, never serve
  from the cache) or `off` (store nothing). An unknown value means `no-serve`.
- **Exports.** `export_knowledge_bundle` (federation and the community bundle)
  leaves out relations and syntheses whose `source_model` names an MCP endpoint
  (`exclude_mcp=True`, the default; the full-state backup script passes
  `False`), and `export_distillation_dataset.py` skips conversation-log records
  of MCP models. The MCP path itself does not write `conversation_log`. Other
  dataset generators do not read the cache or graph, but check that again before
  adding one that does.

**Recommended practice**

- Use only subscriptions you hold yourself, only for your own work, and never
  to serve other people. Do not grant `*@mcp-<server>` on an admin-registered
  server to other users: they would share one subscription, which the Anthropic,
  Google and OpenAI terms quoted above prohibit in some form (xAI not verified).
- Prefer private MCP connections (feature `mcp_connections`, one connection
  per person with that person's own login) over a shared admin server.
- For teams, products or unattended automation use API keys or a commercial
  agreement. They are billed per use. Anthropic and OpenAI name API keys as the
  route for automation; Google points to a Gemini API key for direct access.
- Expect usage limits sized for individual use: every MoE request is a full CLI
  turn, long conversations resend the whole prompt, and enriched requests add
  context. A burst can exhaust a plan quickly.
- Prompts and enriched knowledge leave MoE Sovereign for the vendor. An MCP
  endpoint never satisfies `local_only`; assess data protection separately.
- Keep the pace of an individual user. Per MCP server the gateway smooths calls
  (`MCP_RATE_LIMIT_RPS`, default 0.5/s with `MCP_RATE_LIMIT_BURST` 4), runs at
  most `MCP_MAX_CONCURRENT` (default 2) CLI turns at once, and answers with HTTP
  429 and `Retry-After` after `MCP_MAX_CALLS_PER_HOUR` (default 300) calls in a
  clock hour; `0` switches a limit off. The hourly counter lives in Valkey and
  fails open if Valkey is down. A per-connection `rate_limit_config` still
  applies on top. The values are conservative defaults, not vendor-published
  limits.
- Grant a subscription endpoint only to the person who owns it. The admin
  server page and the grant dialogs for `*@mcp-…` now say so.
- Where a vendor offers API-key access for automation, run the unattended or
  multi-user workloads on that key and keep the subscription for your own
  interactive work.
- Set `MCP_WRITEBACK_MODE=no-serve` or `off` if you cannot accept the storage and
  re-serving of vendor output (or use `native_context_mode=raw`, which
  also drops the enrichment), and keep records with an MCP origin out of any
  training or distillation data.
- Keep the feature disabled (do not register the server, or revoke
  `mcp_connections`) where you cannot accept the risk.

## Planned (not implemented)

- Loop prevention metadata when harness CLIs themselves have MoE Sovereign
  configured as an MCP server.
