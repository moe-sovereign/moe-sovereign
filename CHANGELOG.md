# Changelog

Alle wesentlichen Änderungen am Sovereign MoE Orchestrator werden hier dokumentiert.
Format basiert auf [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased] - 2026-12-23

### Added

- **Forced chat probe** (free-model scan in the portal and in MoE Admin): a manual "Preisliste + Chat-Probe" / "Auswahl proben" run that the billing gate refuses (credit, debt, unreadable balance, undeclared account) can be forced by ticking a checkbox that acknowledges costs may arise. Models the price list proves paid are skipped, a success on such an account is stored but does not flag a model free (a refusal for payment still marks it paid), and the run summary carries `forced`. The daily scan never forces. Request field: `acknowledge_cost: true` on `POST .../free-scan`.
- **Model groups** (MoE User Portal, new section *Models*): filter the models of your connections and bundle them into groups. Groups are derived automatically (model family, capability, size and context, provider) and can be edited (rename, switch off, add or remove models, allow paid models; "reset" restores the automatic form), and you can create your own. Every group is offered through the API as `<slug>@group` in `/v1/models` and routed like the Rotor (least recently used member, failover with cooldowns). A group uses free models only unless you allow paid ones; a free-only API key never reaches a paid model. New table `user_model_groups`; `group` and `rotor` are now reserved connection names. See `docs/system/model-groups.md`.
- **Deliberation guidance options for `moe-auto`** (operator-only, off by default): `MOE_AUTO_GUIDANCE_PROFILE` (`guided`/`lean` participant prompt), `MOE_AUTO_RESOURCE_METER` (one-line host status on participant turns) and `MOE_AUTO_CONTEXT_SELECTION` (host-validated omission of redundant older passages from participant views). The policy snapshot, the admin policy contract and the completed-request telemetry carry the new fields; stored policies without them keep parsing as `guided`.
- **Monitoring with time windows** (MoE Admin, `/monitoring`): the page shows 1 h, 6 h, 24 h, 7 d, 30 d and 90 d (default 24 h, remembered per browser) instead of a fixed 90 days; short windows refresh every 10-20 s. New usage row (requests, tokens, errors, p50/p95), a time series with 12-30 bars per window and a per-mode table, all from `usage_log`, so they cover every path including native enriched/raw and tool passthrough. New block for the native/agent paths: agent cache hits, misses and timeouts, knowledge-base lookups (delivered, from cache, empty, error), what was attached to each native turn, write-back and judge outcomes.
- Prometheus metrics `moe_usage_requests_total`, `moe_usage_tokens_total`, `moe_usage_duration_seconds` (fed from every `usage_log` row), `moe_agent_graph_context_total`, `moe_agent_graph_context_chars` and `moe_agent_enrichment_total`. Label series are created at start so a dashboard shows 0 instead of "no data" after a restart.

- **Rotor** (`moe-rotor`, `<model>@rotor`): one model id for a whole session that spreads every request over the free models of all your connections, with failover and per-cause cooldowns. `<model>@rotor` restricts it to the same model at different providers, recognised by architecture and size first, then by name and context window (`services/model_identity.py`). See `docs/system/rotor-and-free-only.md`.
- **Free-only API keys** (`api_keys.free_only`, switch in the portal): the key may use only models flagged free and private-network hosts. Enforced for direct `model@connection` calls on all APIs, fixed templates, the dynamic router and the model list; `FREE_ONLY_COMPLIANCE=true` applies it to every key.
- **Daily update of the free lists** (MoE Admin): refreshes every connection, checks availability with an empty chat request (no tokens), folds payment refusals seen by the Rotor into the flags. Chat probes run only where the provider reports a balance of exactly zero. `POST /api/endpoint-monitoring/free-scan-all` runs it on demand. A refusal for payment now withdraws a free tag that came from metadata; tags set by hand stay.
- **Account balance** per connection and in total (USD) in the portal; read-only queries for OpenRouter, DeepSeek and ollama.com (`POST /user/api/connections/{id}/balance`). A chat probe is sent only if the balance is exactly zero, or, where the provider reports none, if the owner declared the connection a free account (confirmation, own responsibility).
- Failed upstream calls of native requests now pass `Retry-After` through.

- **Free-model list per connection** in the user portal and in MoE Admin: view the evidence, refresh the price list, run an optional chat probe (only for connections declared `free_account`), and mark models free / not free / automatic. New per-connection `billing_mode`; chat probes are refused on the server for every other mode. Probe results are evidence next to the price list and survive list refreshes.

- **Free models are detected from the providers' price lists** (`admin_ui/model_pricing.py`, `_probe_connection`,
  `_store_refreshed_models`): the prices in `GET /models` (OpenRouter, DeepInfra, Hugging Face router) decide with `high`
  confidence whether a model is free or paid, without any chat call or token. A token price of 0 next to another price
  (request, second, image) is not free. The `free` tag is added automatically on `high` confidence, a tag set by the
  user always stays, and `/v1/models` shows `moe.pricing` and `moe.free_info`. The endpoint monitor no longer chat-probes
  a model whose id says free but whose price list says paid. Providers without prices in their list stay unknown.
- **OpenCode model discovery plugin** (`integrations/opencode/moe-models.js`): lists all models of `/v1/models` in the
  OpenCode model picker, one provider per connection, node or MCP server, with the reported context window and
  filters by suffix and `moe.source`. Documented in `docs/system/mcp-model-metadata.md`.
- **Client tools for MCP model endpoints** (`services/pipeline/mcp_tools.py`, `services/pipeline/mcp_native.py`):
  agent clients such as OpenCode build mode can now use `model@mcp-<server>` models with tools. The tool definitions
  (Chat Completions, Responses, Anthropic) go into the prompt with a fixed call protocol, `<tool_call>` blocks in the
  answer come back as real tool calls (streaming included), and the client runs them and returns the results. Before,
  the tools were ignored (`X-MoE-MCP-Tools: ignored`), so the model answered it had no shell access. Nothing runs on the
  server; the bridge stays read-only. One corrective retry for unusable calls, `tool_choice` and
  `parallel_tool_calls` honoured, tool answers are not written back to the graph. Verified with Claude, Codex,
  Grok and Antigravity models and with OpenCode.

### Fixed

- Monitoring showed almost static numbers although the system was in heavy use: the request, token, cache and response-time panels were fed only by the classic pipeline, while about 97 % of the requests (native enriched/raw) never reached those counters (162 requests in 30 days against about 1300 in 7 days in `usage_log`). The panels now read requests, tokens, errors, modes and latency from `usage_log`, cache hits include the agent cache, and counters that did not exist after a restart until the first request are created at start.

### Changed

- **BREAKING: `GET /v1/models` without an API key** lists only the models of the globally configured inference nodes (live, sleeping nodes left out) instead of every row of `model_metadata`. `PUBLIC_MODELS_MODE` selects the behaviour: `local` (default), `none` (empty list) or `metadata` (former behaviour). Clients that read context windows from the key-less list need a key or `PUBLIC_MODELS_MODE=metadata`.
- **An invalid API key on `GET /v1/models` returns 401** instead of silently falling back to the key-less list.
- Every entry carries `moe.source` (`connection`, `endpoint`, `mcp`, `mode`, `local`), and models flagged free carry `tags: ["free"]` and `moe.free: true` (from the connection's tags, a `:free` / `-free` model id, or the OpenCode bridge), so clients can filter. `GET /v1/models/{id}` now also answers for models of the user's connections, the same set the list shows.

- **Harness bridge: prompts go over stdin** (Claude, Codex, Grok, Antigravity) instead of one command-line argument, which Linux caps at 128 KiB. `MCP_NATIVE_MAX_PROMPT_CHARS` defaults to 800000 characters (about 200000 tokens, reported as the context window of these models); Copilot and OpenCode keep the argument and the 100000 limit (`MCP_NATIVE_ARGV_MAX_PROMPT_CHARS`). `HARNESS_MCP_MAX_PROMPT` defaults to 1000000.
- Grok API errors (for example a 403 refusal) are returned as errors instead of an empty answer.

### Added

- **MCP model endpoints (agent harness bridge).** Admin-managed MCP model servers (PostgreSQL `mcp_model_servers`,
  Valkey projection `moe:mcp_model_servers`) and private MCP user connections (feature `mcp_connections`) expose the models of
  a harness CLI as native `model@server` IDs, for example `claude-sonnet-5-5@mcp-claude-agent`. Requests are flattened
  into one bounded prompt, optionally enriched with knowledge and written back, and answered in OpenAI, Anthropic or
  Responses format. MCP endpoints never satisfy `local_only`. Phase 1: text only, client tools are not relayed.
  Documented in `docs/system/mcp-harness-models.md`.
- **MCP model calls appear in Live Monitoring.** They are registered like API requests: active in MoE Admin and in the
  user portal, then in the process history (`moe_mode` `native_raw` / `native_enriched`, `backend_host` = server name).
- **Disclaimer for subscription models.** README and `docs/system/mcp-harness-models.md` now state that routing
  requests through subscriptions (Anthropic, Google, OpenAI, xAI, GitHub Copilot, Z.ai, Kimi, Qwen, Cursor / Grok Build)
  can violate the vendors' terms, summarise what the terms say (read on 2026-12-23, with sources; xAI and the Alibaba
  Coding Plan could not be verified), point out that cache and knowledge-base write-back stores and re-serves vendor
  output, and list recommended practice. Not legal advice.
- **Provenance and write-back mode for MCP answers.** Cache entries written from an MCP model answer carry
  `origin=mcp:<server>`, graph edges `source_model=<model>@<server>`. New setting `MCP_WRITEBACK_MODE`
  (`full` default, `no-serve`, `off`) controls whether such answers are stored and whether they may be served from the
  cache later. `export_knowledge_bundle` (federation, community bundle) leaves MCP-derived relations and syntheses out
  (`exclude_mcp`, default on; `scripts/moe_knowledge_bundle.py` backups keep them), and
  `export_distillation_dataset.py` skips records of MCP models. Existing entries written before this change carry no
  marker.
- **Limits per MCP model server.** `MCP_RATE_LIMIT_RPS` (0.5), `MCP_RATE_LIMIT_BURST` (4), `MCP_MAX_CONCURRENT` (2) and
  `MCP_MAX_CALLS_PER_HOUR` (300, HTTP 429 with `Retry-After`) keep subscription CLIs at the pace of one person; `0`
  disables a limit. The admin server page shows a notice about vendor terms, and granting `*@mcp-…` to a user asks for
  confirmation.
- **AI research on subscription terms.** New page `docs/system/mcp-subscription-terms-research.md` (captured 2026-12-23,
  not legal advice): findings per vendor, limits of the research, dated sources. Linked from the README disclaimer, the
  MCP model endpoints page and the notice on the admin server page.
- **Quota, rate limit and cost of MCP model calls.** The harness bridge returns `meta` (cost, premium requests, quota
  windows: Claude 5 h / 7 d from the CLI's rate-limit event, Codex from its session log). MoE passes it on as
  `X-MoE-Cost-USD`, `X-MoE-Premium-Requests`, `X-MoE-Quota`, a `moe` object in the Chat Completions body and the final
  usage chunk, and `GET /v1/moe/meta?model=<model>@<server>` (quota, hourly call limit, last call, loaded context).
  Only what the backend reports is returned. OpenCode shows it after each answer with
  `integrations/opencode/moe-meta-tui.js`. Documented in `docs/system/mcp-model-metadata.md`.
- **Real context windows in `/v1/models`.** Ollama models report the allocation they are loaded with, or were last seen
  loaded with (`context_source`), not the GGUF maximum; MCP models report their prompt limit
  (`MCP_NATIVE_MAX_PROMPT_CHARS` / 4 tokens), because MoE drops older turns beyond it. Clients can compact in time.
- **Copilot and OpenCode free models in the harness bridge.** `/copilot/mcp` and `/opencode/mcp`, registered as
  `mcp-copilot-agent` and `mcp-opencode-agent`. OpenCode accepts only free models and by default only those whose provider
  documents "not used for training" (`HARNESS_OPENCODE_MODELS` widens that, with `data_handling` reported per model);
  Copilot calls use one premium request each and offer the model no tools in read-only mode.
- **Harness bridge as part of the stack.** New compose service `harness-bridge` (profile `harness`, `services/harness_bridge/`):
  the official agent CLIs (Claude Code, Codex, Grok Build, Antigravity) headless behind an MCP HTTP server, as a container
  without credentials in the image and without a host port. Log in once per CLI with `scripts/harness-login.sh`; the logins
  live in the `harness-home` volume. The admin service registers `mcp-{claude,codex,grok,agy}-agent` at start when
  `HARNESS_BRIDGE_URL` is set. `GET /health` is open, `GET /status` needs the token.
- **README positioning.** The first sentence no longer claims that no data ever leaves the network; optional external
  providers are named and off by default. The research page now quotes the Sign in with ChatGPT §3.1 sentence on
  general-purpose API access and states why its scope for the Codex CLI is open.
- **Power management starts collapsed.** The section under Configuration in MoE Admin is closed by default.

### Fixed

- **GraphRAG stayed off after a failed start.** If Neo4j was unreachable when the orchestrator started, GraphRAG was
  disabled until the next restart. A background task now retries every 60 s and closes the driver of each failed
  attempt. New gauge `moe_graphrag_enabled`; the monitoring tiles show "–" instead of zero while it is off.
- **`/v1/models` took about 35 s.** Nodes were queried one after another and failures were not remembered, so each
  call waited for about 15 unreachable or sleeping nodes. Listings are now fetched in parallel, failed or sleeping
  nodes are skipped and remembered for 60 s. Measured on the same installation afterwards: 0.2 to 0.4 s.
- **Live Monitoring history table.** One history entry with a 20 000-character model name stretched the model column
  to about 150 000 px. The cell is now limited to 17 rem with the full value as tooltip, dates may wrap and the action
  column stays visible. The backend host is also shown for `native_raw` / `native_enriched` requests (before only for
  the exact mode `native`), without repeating a host that is already part of the model name.
  Not fixed: the orchestrator still accepts model names of any length.

## [Unreleased] - 2026-12-20

### Added

- **Statute questions are never classified "trivial".** `estimate_complexity` raises a question that cites a norm ("Art. 1 GG", "§ 242 StGB") to at least "moderate", so research stays on and the planner may use the `legal_*` tools. Before, a short GG question got a one-expert, no-research template, chose a research task without source and ended in a trust block (benchmark 20.12., one run).

- **Model lists of private API connections refresh themselves.** The 5-minute health pass now re-probes a connection when its
  model count differs from `models_cache` or the cache is older than `MODELS_CACHE_MAX_AGE_S` (default 21600, 0 = count
  check only), keeps user-set tags, and syncs the user context. An unreachable provider keeps its old list. Before, the list
  changed only through the manual "refresh models" action.
- **Floating routing for a model offered through several endpoints.** A request for `model` (no `@node`) is no longer sent to
  the first grant: candidates are filtered by `local_only`, the live model list and the connection health flag
  (`moe:conn_health:<user>:<name>`, written by the health pass), admin hosts are chosen by the existing warm/load/sticky
  selection, and private connections rotate. If nothing qualifies the old first-match behaviour applies. A pinned
  `model@node` is unchanged. Not included: retry on another endpoint after a failed upstream call.
- **`install.sh` installs only CI-built images.** Fresh install and update now pull from GHCR via `docker-compose.prebuilt.yml`
  and never compile; a failed pull aborts without changes. `MOE_IMAGE_TAG` pins a release, `MOE_LOCAL_BUILD=1` keeps the
  old local build for developers. The `build-images` workflow now also builds `moe-embed`, `moe-docs-sync`,
  `moe-verifier` and both Rust sandboxes, so every Compose service has a published image. `MOE_PREBUILT_IMAGES` is obsolete.
- **Architecture documentation shows the Native Gateway.** README diagram and a new page `docs/system/native-gateway.md`
  describe the layer between the API facade and a native model (endpoint resolution, guards, enrichment, re-check,
  judge-approved write-back, accounting) and how it differs from the LangGraph pipeline.

- **Uploaded documents are now read at request time.** `moe_knowledge_corpora` was write-only: `research_node` now queries
  it first (`services/corpus_search.py`, same default embedding function the ingest uses, so 384-dim vectors are
  compared with 384-dim vectors) and puts matching chunks with their source file in front of the web results.
  Settings: `CORPUS_SEARCH_ENABLED` (1), `CORPUS_SEARCH_TOP_K` (5), `CORPUS_SEARCH_MAX_DISTANCE` (1.1),
  `CORPUS_SEARCH_TIMEOUT_S` (4), `CORPUS_SEARCH_COLD_START_S` (10, extra allowance until the first query succeeded; a
  background warm-up at startup loads the collection and the embedding model), `CORPUS_SEARCH_MAX_CHARS` (6000), `CORPUS_SEARCH_EXCLUDE_TYPES` (`jsonl_record`: training data stays out of the
  results). On a 19k-chunk collection an unfiltered query did not return freshly ingested chunks (a 1.5k-chunk collection did);
  the filtered query does. Root cause in Chroma not found; a restart did not help. Limits: the lookup runs inside the research node (not
  as a separate MCP tool), chunks are global (the ingest stores no tenant), and the distance threshold is a first value
  that has not been tuned on a benchmark.
- `docs/reference/api-clients.md`: the HTTP 202 hold of a non-streaming chat request and how to approve it,
  that `/v1/context/search` searches a session and not the knowledge base, and the roles of user keys and `SYSTEM_API_KEY`.
- Monitoring tile **Knowledge chunks** (`moe_chroma_knowledge_docs_total`, collection `moe_knowledge_corpora`).
- **Optional bundled SearXNG** (compose profile `searxng`, `searxng/settings.yml`): service `moe-searxng` on the
  compose network (`SEARXNG_URL=http://moe-searxng:8080`) plus a loopback port (`SEARXNG_HOST_PORT`, default 8090).
  Bing, Mojeek and Mwmbl are enabled because the default general engines block data-centre IPs; availability depends on
  the host's egress IP. Off by default; without it the search chain uses the direct APIs and DuckDuckGo. Smoke-tested
  by starting the service alone and querying `/search?format=json` (63 results from bing and mwmbl); not tested inside
  the full stack.
- **Prebuilt container images**: workflow `build-images` builds the orchestrator, admin UI, `mcp-precision` and
  `mcp-knowledge` images (linux/amd64) and pushes them to GHCR on every push to `main` and on `v*` tags; pull requests
  that touch a build context build without pushing. `docker-compose.prebuilt.yml` points the services at those images
  and `MOE_PREBUILT_IMAGES=1 ./install.sh` pulls them instead of compiling (falls back to a local build if the pull
  fails). Details and limits: `docs/admin/prebuilt-images.md`.
- **Joint v1 answer verifier endpoint** (`routes/verify.py`, `services/verifier_contract.py`, JSON schemas in
  `schemas/joint_v1/`): `POST /v1/verify` returns a verification envelope for a question and an answer; it needs an
  API key like every other `/v1` route. `scripts/verifier_server.py` serves the scoring model and reports a model
  digest in `/health`. Optional service `moe-verifier` (compose profile `verifier`); its port is bound to
  `127.0.0.1` and the orchestrator reaches it over the compose network. Optional `VERIFIER_INTERNAL_TOKEN` adds a
  Bearer check (constant-time); without it the verifier accepts any caller on its network. Settings: `VERIFIER_*`
  in `.env.example`. Default `VERIFIER_MODE=off`.
- `benchmarks/common/state_manifest.py` and `zero_leak_harness.py`: run manifest over ten state surfaces with
  secret redaction, used to detect state drift between benchmark runs. Calibration helper:
  `benchmarks/orchestration_suite/prm/calibrate_verifier.py`.
- The installer checks `VERIFIER_HOST_PORT` like the other host ports.

### Fixed

- **Document upload never ingested on a fresh install.** `install.sh` did not create `SYSTEM_API_KEY`, so `moe-admin`
  sent the header `Bearer ` (illegal) and the trigger answered 500, while the orchestrator rejects the ingestion route
  without the key. The installer now generates `moe-sys-…` (kept on re-runs), `.env.example` documents it, and
  moe-admin sends no header when it is unset and answers 503 with an explanation. Found on a new Ubuntu 24.04 host.
- **Admin user keys were never admin.** `is_admin` was not written to the key cache, so only `SYSTEM_API_KEY` passed
  `require_admin_or_system`. It is now written for admins (`"1"`, empty otherwise, because callers test truthiness).
- **"ChromaDB Documents" tile showed the fact cache.** The tile now reads "Fact cache entries"; the ingested chunks have
  their own tile. Entities created by the document ingest now carry `source: document`, so `knowledge-stats` attributes them.
- **Security: anonymous access to the knowledge graph.** The core port is published on all interfaces and several
  routes had no authentication. All `/graph/*` routes (including the Cypher reader and the full export, neither of
  which applies a tenant filter, and `/graph/knowledge/import`) and the `/v1/admin/*` statistics
  (`knowledge-stats`, `ontology-gaps`, `planner-patterns`, `tool-eval`, `token-timeline`) now require
  `SYSTEM_API_KEY` or an admin key. `POST /v1/memory/ingest` needs any valid API key and stores what it learns under
  the caller's tenant `user:<id>`; before, it queued tenant-less facts that every user could read. Anonymous callers
  get 401. Clients that called these routes without a key must send one. Regression tests:
  `tests/test_route_authentication.py` (needs the real FastAPI, see its header).
- **`mcp` pinned back to 1.30.0** (`mcp_knowledge/requirements.txt`, `mcp_server/requirements.lock.txt`; direct range
  `>=1.30.0,<2.0.0`). Dependabot commit `5f7188ff` (a `filelock` group update) had raised `mcp` to 2.4.0, where
  `mcp.server.fastmcp` no longer exists; `mcp-knowledge` and `mcp-precision` crash-looped on a fresh install. Both
  Dockerfiles now import `FastMCP` at build time, and `lockfile-check` also installs `mcp_knowledge/requirements.txt` and
  runs that import, so such a bump fails in the pull request. This also fixes the long-failing
  `test_mcp_lock_is_exact_and_covers_direct_requirements`.
- **`install.sh` without a terminal** no longer hangs at the admin password. `ADMIN_PASSWORD` (min 10 characters) and
  `ADMIN_USER` from the environment are now honoured; they were reset before they were read. Without a terminal an
  update keeps the existing password and a fresh install stops with a clear message instead of looping forever.
- **Monitoring stack missing after a fresh install.** The installer passed only `--profile neo4j|caddy|authentik`;
  an explicit `--profile` makes compose ignore `COMPOSE_PROFILES` from `.env`, so `monitoring` and `ollama` never
  started. The flags now come from the `COMPOSE_PROFILES` value written to `.env`, as in the update path.
- `services/quality_gate.py` called `run_dspy_teleprompter_gate`, which no longer exists, so a trace with assertion
  tiers raised `NameError`. It now uses `check_trace_assertion_tiers`.

## [Unreleased] - 2026-12-19

### Added

- **Web search chain** (`web_search.py`, `docs/reference/web-search.md`). Result cache, then SearXNG, then keyless
  direct APIs (GitHub incl. latest release, arXiv, StackExchange, Wikipedia), then DuckDuckGo as the last resort,
  with a per-backend circuit breaker in Valkey and the metric `moe_web_search_total{backend,result}`. Reason: all
  general SearXNG engines were refused from a data-centre IP (0 of 30 test questions answered). After the change
  30 of 30 were answered (2026-12-19, one instance, loose relevance check). Settings: `WEB_SEARCH_*`,
  optional `GITHUB_TOKEN`. `langgraph-app` and `mcp-precision` map `host.docker.internal` to the host gateway.
  Measurement script: `benchmarks/web_search_quality.py`.
- **Native model requests per API key**: "Direct (1:1)" or "With cache and knowledge base" in the API-key table
  (`docs/portal/keys.md`). The second mode attaches known facts as a reference and writes verified answers back.
- **Fact expiry for one-value relations.** A newer `HAS_VERSION` value closes older extracted, unverified edges
  (`valid_to`, `superseded_by`); an older value is stored as history. A pre-release (rc, alpha, beta, nightly)
  never replaces a stable version. Facts of time-critical relations older than 30 days are marked
  `may_be_outdated` and the reference text says so.
- **Question index** (`services/question_cache.py`, collection `moe_agent_questions`). A re-worded question finds the
  earlier one by embedding distance (`QUESTION_CACHE_MAX_DISTANCE`, default 0.30) and identifier checks; the judge
  confirms the match in the background, after which the new wording is answered from the exact-match cache.
  Switch: `QUESTION_CACHE_ENABLED`. Limit: a re-worded question hits from its second occurrence on.
- **One re-ask on a give-up answer.** If facts were attached and the model still answers "unknown", the request is
  repeated once with a pointer to the facts. Not-streamed responses only; streamed ones are counted in
  `moe_native_unknown_answer_total`.
- **Tenant-qualified entity names.** When another tenant owns a plain entity name, the new entity is stored as
  `name @tenant` and shown without the suffix. No schema migration; a composite constraint is still open.
- `benchmarks/opencode_knowledge`: benchmark of the knowledge loop (research, cache, graph, recall) through OpenCode.

### Fixed

- Short fact answers that name something ("loki is v3.7.11") are cached and extracted; a short reply without a
  name, number or tool evidence skips the extraction call.
- When the extraction model returns nothing twice for a plain "project X is at version Y" answer, one `HAS_VERSION`
  fact is built from that answer. Ambiguous answers produce no fact.
- `pg_dump` is streamed to disk, so backups no longer exhaust memory.
- The MoE Admin startup log no longer contains the database password.

## [Unreleased] - 2026-12-15

### Added

- **Host-centric inference inventory with power management** (`services/host_registry.py`,
  `host_power.py`, `host_controller.py`, `host_inventory.py`, `host_wake.py`; MoE Admin → Configuration).
  Hosts (OS IP, optional BMC via Redfish/IPMI, Wake-on-LAN, SSH shutdown) own instances; the instance URL is
  derived from the host. PostgreSQL (`inference_hosts`, `inference_instances`, `instance_model_cache`,
  `host_power_events`) is the source of truth and `INFERENCE_SERVERS` in `.env` is regenerated from it, so the
  orchestrator reads the same flat list as before. Existing lists are migrated by IP; migrated hosts start with
  power management off and protected.
- **Idle shutdown and wake on demand.** A host powers off only when every enabled instance exceeded
  `max(host keepalive, instance keepalive)`; a probe failure blocks the shutdown. A loaded but idle model does not
  block it (see Fixed below).
  Instance keepalive overrides must be greater than the host value. Requests prefer awake nodes and wake a sleeping host
  only if the model is served nowhere else, within the request deadline (`HostAsleepError` otherwise).
- **Cached model lists** keep models of sleeping hosts visible in `/servers`, `/v1/models` and routing (`cached`/asleep flag).
- **Per-host SSH alias and key path** (`ssh_host_alias`, `ssh_key_path`): HostName/User/Port from the container's ssh config
  (`HOST_POWER_SSH_CONFIG`), key overriding the global one. WoL can be sent through a relay host over SSH because
  container broadcasts do not reach the LAN. The connection test never powers a host off.
- Documentation: `docs/admin/inference-hosts.md`.
- **Switched socket (Home Assistant)** per host: after a shutdown the socket is cut, at wake it is switched on
  first (`services/ha_plug.py`, `docs/admin/inference-hosts.md`). The token is entered in MoE Admin only and stored
  encrypted.
- **Reason for a held-back shutdown** on the host card; it is written to the power log only when it changes.
- **Background work wakes its host.** The judge and the graph extraction call their configured host; a sleeping host
  is woken instead of the call failing with "All connection attempts failed".

### Fixed

- **Hosts no longer stay up because a model is loaded.** Ollama keeps a model for about 24 h by default, and the
  former `model_loaded` rule held the shutdown back for that long (seen on two hosts). Activity now comes from
  `last_used` and from `expires_at` changing. Limit: one generation longer than the keepalive is not detected.
- Offline hosts without "shut down when idle / start on demand" are hidden from `/v1/models`.

### Changed

- **Power timeouts from measurements.** N07-M10 (Redfish, 2026-12-15, single idle run): shutdown to BMC `Off` ≤ 30 s,
  `On` to reachable SSH ≈ 122 s. Stop grace reduced from 300 s to 180 s; boot timeout of N07 set to 420 s; the default
  for not yet measured hosts stays 900 s.
- Admin image installs `ipmitool`; the instance table has 15 columns (host select, port, keepalive override).

### Notes

- A BMC can report a stale `PowerState: Off` for a running host; host state is derived from instance port probes, not the BMC.
## [Unreleased] - 2026-11-25

### Fixed

- **Model metadata indexer of the admin UI never ran** (`admin_ui/app.py`,
  `scripts/index_models_metadata.py`, `admin_ui/templates/model_metadata.html`,
  `docker-compose.yml`): the "Refresh" button on `/model-metadata` answered HTTP 404 because the
  script was not inside the `moe-admin` container (it was looked up in `/scripts`), and the script
  imported `admin_ui.database`, which does not exist there (the module is `/app/database.py`). The
  button still showed "running", the output went to `/dev/null`, and `model_metadata` stayed stale
  (last update 2026-11-29). Now: the script is mounted at `/app/scripts`, the import falls back to
  `database`, output goes to `model-metadata-indexer.log` in the log directory, the button shows
  the error, a second start while a run is active is rejected (HTTP 409, file lock), the models of
  all active user connections are indexed as `model@connection` (the context window from the
  connection's `models_cache` wins over the name heuristic), and tags set by hand or synced from
  connections are merged instead of overwritten. Reported by a beta tester.
  Note: `model_metadata` is global, so connection names of different users share rows.

- **`mcp-precision` knowledge-graph tools were dead in the deployed image**
  (`mcp_server/Dockerfile`): `graph_rag/manager.py` imports eight constants from the
  root `config.py`, which the image never copied — `ModuleNotFoundError` made
  `_get_graph_manager()` return `None`, so `graph_query`, `graph_provenance` and
  `graph_ingest` always answered "Knowledge graph unavailable (Neo4j not configured)".
  Confirmed live 2026-11-29 via REST, MCP SSE and an OpenCode agent session. Fix:
  `COPY config.py .` (module is stdlib-only).
- **`graph_ingest` reported "Ingest started" while being a guaranteed no-op**
  (`mcp_server/server.py`): the external-ingest path passed a stub LLM returning `"[]"`,
  so `extract_and_ingest` always aborted silently. It now runs real extraction through
  `GRAPH_INGEST_MODEL`/`GRAPH_INGEST_URL` when configured and returns an explicit
  "not configured; nothing was ingested" error otherwise (fail-honest).
- **Critic misclassified decoratively-wrapped CONFIRMED verdicts.** A genuine confirmation wrapped in
  markdown bold/quotes/backticks (`**CONFIRMED**`, `"CONFIRMED"`) fell into the non-compliant branch and
  was logged as wasted judge work. `_critic_leading_confirmed` (`graph/synthesis.py`) tolerates decorative
  prefixes only (strict superset of the former `startswith` acceptance); trailing-CONFIRMED deliberations
  and `CONFIRMED errors ...` diagnoses stay non-compliant. Tests: `tests/test_critic_format.py`.
- **Native inference calls (`model@node`) ran into `ReadTimeout` after 300 s.** Six call sites
  (`services/pipeline/chat.py`: global endpoints, user connections, both non-streaming httpx
  calls; `main.py`: `_stream_native_llm` read timeout) used a hardcoded `300` fallback, and
  slow-prefill nodes (N11 Tesla M10) had no `timeout` in `INFERENCE_SERVERS`. Large agentic
  prompts (OpenCode, ~10k+ tokens) then timed out during prefill. All sites now use the single
  setting `INFERENCE_DEFAULT_TIMEOUT` (`config.py`); a per-server `timeout` still wins.
  Code: commit `7c021c21`; tests: `tests/test_native_timeout_map.py`.

### Added

- **Knowledge Base MCP Service (`mcp-knowledge`)** (`mcp_knowledge/`, compose service,
  docs: `docs/reference/mcp-knowledge.md`): tenant-scoped, API-key-authenticated (fail-closed,
  Valkey → Postgres fallback mirroring `services/auth.py`) Streamable-HTTP MCP on
  `127.0.0.1:8004/mcp` (stateless). Six read-only tools expose the persistent knowledge
  infrastructure to external harnesses: `knowledge_query` (GraphRAG context),
  `knowledge_search`, `knowledge_provenance`, `knowledge_corrections` (Correction Memory),
  `knowledge_episode_hint` (user-private episodic routing memory), `knowledge_stats`.
  Every read filters `(tenant_id IN $tenant_ids OR tenant_id IS NULL)`; foreign-tenant
  isolation verified live with a probe entity. Tests: `tests/test_mcp_knowledge_tenancy.py`.
- **Streamable HTTP transport for `mcp-precision`** (`/mcp-http/mcp`, stateless; legacy
  SSE stays mounted at `/mcp`): OpenCode and other `type: "remote"` MCP clients connect
  natively without an `mcp-remote` stdio bridge. The StreamableHTTP session manager runs
  via the FastAPI lifespan (`_precision_lifespan`), since Starlette does not propagate
  lifespan events into mounted sub-apps.
- **Endpoint Monitoring for user API connections** (`/endpoint-monitoring`,
  `admin_ui/endpoint_monitor.py`): admin-side health checks (GET model list, no token cost)
  for every connection across all users on a configurable interval (`ENDPOINT_HEALTH_INTERVAL_S`,
  default 300 s), with 24 h uptime and latency persisted to `endpoint_health_log`. On-demand
  free-model prompt probes (tiny streaming prompt: latency, TTFT, completion tokens/s; non-chat
  models skipped) and rate-limit verification (paced + quota-safe burst phases against
  `rate_limit_config`, verdicts `confirmed`/`too_loose`/`too_strict_or_unenforced`/`timeouts`/…)
  run as background jobs (`endpoint_probe_runs`) so HTTP never blocks on slow providers. Bursts
  never exceed configured daily quotas. Keys are header-only, redacted from errors, never
  persisted. Self-contained mirror of `config.rate_limit_to_rps` semantics with contract-parity
  tests. UI in DE/EN/FR/ZH; docs: `docs/admin/monitoring.md`. Tests: `tests/test_endpoint_monitor.py`.
- **Squad deterministic pre-checks for language and word target** (`services/squad/prechecks.py`): two
  judge-flagged rework reasons moved into cheap code. Answer-language mismatch (reuses `looks_german`,
  fires only on ≥8 words with unambiguous disagreement) and missed word target (first numeric
  `words`/`Wörter` acceptance criterion, fires below half the target). Both blocking; defaults unchanged.
  Tests: `tests/test_squad_prechecks.py`.
- **`SQUAD_REWORK_POLICY`** (`all` | `redo_only` | `off`, default `all` bit-identical;
  `services/squad/judge.py`): bounds the largest avoidable stage. `redo_only` reworks only `redo` verdicts
  or blocking pre-check findings and reports skipped `fix` verdicts in `metrics["rework_skipped_by_policy"]`;
  `off` skips rework and marks would-be reworks unverified (fail-closed). Adds `metrics["rework_policy"]`.
  Tests: `tests/test_squad_judge.py`. A/B measurement runbook (deploy-gated, pending):
  `docs/experiments/2026-11-25-rework-policy-ab-runbook.md`.
- **`INFERENCE_DEFAULT_TIMEOUT`** (seconds, env, code default `300`, `.env.example` suggests
  `1800`): fallback read timeout for servers and user connections without an explicit `timeout`.
- Documentation of the `INFERENCE_SERVERS` fields `timeout`, `vram_gb` and `gpu_count` and of the
  `model@node` routing rules in `docs/system/toolstack/ollama_cluster.md`.
- **Knowledge Base MCP Service (`mcp-knowledge`)** (`mcp_knowledge/`, compose service,
  docs: `docs/reference/mcp-knowledge.md`): tenant-scoped, API-key-authenticated (fail-closed,
  Valkey → Postgres fallback mirroring `services/auth.py`) Streamable-HTTP MCP on
  `127.0.0.1:8004/mcp` (stateless). Six read-only tools expose the persistent knowledge
  infrastructure to external harnesses: `knowledge_query` (GraphRAG context),
  `knowledge_search`, `knowledge_provenance`, `knowledge_corrections` (Correction Memory),
  `knowledge_episode_hint` (user-private episodic routing memory), `knowledge_stats`.
  Every read filters `(tenant_id IN $tenant_ids OR tenant_id IS NULL)`; foreign-tenant
  isolation verified live with a probe entity. Tests: `tests/test_mcp_knowledge_tenancy.py`.
- **Streamable HTTP transport for `mcp-precision`** (`/mcp-http/mcp`, stateless; legacy
  SSE stays mounted at `/mcp`): OpenCode and other `type: "remote"` MCP clients connect
  natively without an `mcp-remote` stdio bridge. The StreamableHTTP session manager runs
  via the FastAPI lifespan (`_precision_lifespan`), since Starlette does not propagate
  lifespan events into mounted sub-apps.
- **Documentation**: measured per-node performance for `qwen3.6:35b` (prefill/decode,
  direct vs. gateway) and an open N11 cooling note in `docs/system/toolstack/ollama_cluster.md`;
  `model@node` silent-fallback example.

---

## [2.9.0] - 2026-07-10

### Added

- **Augmented Tool Path for Agentic Clients** (`services/agent_enrichment.py`): opt-in enrichment
  layer sitting between the tool-calling fast path (`_anthropic_tool_handler` in
  `services/pipeline/anthropic.py`, `_handle_tool_calls` in `services/pipeline/chat.py`) and the
  tool model, fully transparent to the client (streaming events, `stop_reason` semantics, and
  tool-use blocks preserved byte-for-byte). Adds three independently gated capabilities for
  Claude Code CLI / OpenCode / comparable function-calling clients, which previously bypassed the
  entire cache and GraphRAG infrastructure on every request:
  - **Agent cache** (`AGENT_CACHE_ENABLED`): dedicated L0 Valkey + L1 ChromaDB
    (`moe_agent_cache`) cache, scoped per `sha256(user_id|workspace)`. Only informational queries
    on a session's first turn are served, at confidence ≥ 0.85 and freshness ≤ 14 days. Tool-use
    decisions are never cached.
  - **Agent GraphRAG injection** (`AGENT_GRAPHRAG_ENABLED`): tenant-scoped Neo4j context injected
    into the tool model's system prompt once per session (cached in Redis for subsequent turns),
    fixing three pre-existing bugs in the former inline Tier-4 block (`tenant_ids=None`, no
    budget cap, cross-tenant cache-key leak).
  - **Agent write-back / ingestion** (`AGENT_INGEST_ENABLED`): clean-ending agentic sessions
    publish their Q/A pair to the same Kafka ingestion topic the interactive pipeline uses.
    Fresh answers start at confidence 0.6 (below the serve threshold) and are promoted to 0.9 by
    an async judge call, mirroring the trust-building pattern of the interactive L1 cache.
  - All three flags default `false` (opt-in per CC profile / Expert Template); with everything
    disabled, behaviour is bit-identical to the plain tool-calling fast path. Latency is
    hard-bounded (300 ms cache lookup, 2 s GraphRAG query) and fails open. New test profile
    `configs/cc_profiles/cc-agent-augmented.json`. Capability **#50**. See
    `docs/reference/expert-template-guide.md#augmented-tool-path-agentic-clients`.

### Fixed

- **Missing request deregistration in tool-calling passthrough** (`services/pipeline/chat.py`,
  `services/pipeline/anthropic.py`): streaming tool-call responses never called
  `_deregister_active_request` on stream end, leaving stale entries in the admin "Laufende
  API-Anfragen" table after the client had already disconnected. Fixed with a
  `_wrap_deregister_on_stream_end()` `try/finally` generator wrapper around both streaming paths.
- **Missing template name in Claude Code session monitoring**: `_register_active_request()` calls
  in the Anthropic tool handler did not pass `template_name`/`resolved_tmpl_id`, leaving the
  "Template" column blank for CC sessions in the admin monitoring table.

### User Portal

- **Selective template export**: checkbox-based multi-select export for own Expert Templates
  (previously all-or-nothing), mirroring the existing Admin-panel export pattern.
- **Copy/duplicate own template**: one-click duplication of an existing user template into a new
  editable draft.
- Cleaned up orphaned "ghost template" permission grants pointing at deleted admin templates.

## [2.8.0] - 2026-06-23

### Added

- **HABE 2.0 (Tensor Product Representations)** (`services/vsa_background.py`): support for **hierarchical graph structures** recursively bundled in 2048-dimensional Vector Symbolic Architecture (VSA). Enables **recursive unbinding** of parent/relation keys to query sub-subsystems and **Virtual Prefix Attention Modulation** via `habe_prefix_embedding` options in OpenAI-compatible and native Ollama endpoints.
- **Eurisko Heuristic Breeder** (`scripts/eurisko_template_optimizer.py`): self-referential evolutionary template optimizer. Features **Roulette-Wheel selection** for mutators, **crossover breeding** of top-performing heuristics (weights > 1.5), and automatic **weight adaptation** (+15% reward / -15% penalty) based on PostgreSQL ratings.
- **Advice-Taker Rule-Engine** (`services/advice_store.py`): John McCarthy-inspired rule-engine. Intercepts planning to inject priority tasks. Features **3-gram character Jaccard similarity semantic matching** (threshold &ge; 0.3) and **declarative regex parameter extraction** for dynamic MCP tool argument binding.
- **Dynamic System Prompts** (`services/dynamic_router.py`, `scripts/dataset_generator.py`): Meta-prompter LLM pathway and zero-latency keyword interpolation to dynamically generate prompt-specific system prompts for the planner, judge, and active experts.

### Fixed

- **ChromaDB Semantic Cache Query Mismatch** (`services/dynamic_router.py`): query and document formats aligned to raw prompts to enable ChromaDB L2 cache hits.
- **PostgreSQL Feedback Log Wiring** (`services/dynamic_router.py`): wired `log_dynamic_template_feedback` into the compile pathway, enabling user ratings to update logs (rowcount > 0).
- **Context Window Budget Priority** (`context_budget.py`, `services/inference.py`): resolved priority mismatch by introducing `resolve_requested_ctx()` helper as single source of truth for context clamping.

## [2.7.1] - 2026-06-13

### Research & Funding

- **EuroHPC LUMI-G Grant Awarded**: Proposal `EHPC-DEV-2026D06-XXX` approved under the
  EuroHPC Development Access programme (award notice received 2026-06-05). Grants
  **4,500 node-hours (18,000 GPU-hours)** on the **LUMI-G** partition (AMD MI250X,
  128GB HBM2e/node, ROCm stack, 2TB storage) over a 6-month period.
- Funds a 5-target SLM distillation programme: `planner_node` (primary lever,
  targeting Qwen2.5-1.5B / SmolLM2-1.7B as GGUF Q4_K_M, ≥90% of the 35B-teacher
  GAIA plan quality at ~1/20 cost), `complexity_estimator` (DeBERTa-v3-small, ONNX
  INT8), semantic router (multilingual MiniLM-L12-v2 + FAISS), RL routing policy
  (offline-RL MLP), and node ranker (XGBoost, ONNX).
- Rollout gated behind a new `PLANNER_MODE` flag (`llm` / `slm_local` / `hybrid`)
  with confidence-based fallback to the cloud teacher — same fail-open principle as
  expert routing. 18,000 GPU-h budgeted across synthetic data generation, encoder/
  reward-model training, planner SFT+DPO, offline RL, and a final RLHF pass.
- See whitepaper section "Funded SLM distillation programme (EuroHPC LUMI-G)" for
  the full phase plan.

## [2.7.0] - 2026-06-02

### Added

- **OpenAI Tool-Calling Passthrough** (`services/pipeline/chat.py` `_handle_tool_calls()`): when a
  request carries a `tools` array or messages with `role: "tool"`, the gateway skips the
  planner/experts/merger pipeline and forwards directly to the template's judge model. Supports
  streaming (SSE) and non-streaming responses; normalises `content: null` and strips the
  non-standard `reasoning` field for strict OpenAI-compatible clients (Hermes, Open-WebUI).
  Follow-up `role: "tool"` turns omit `tools` in the upstream payload to prevent model tool-call
  loops. Capability **#44**. (PR #226)

- **Two-Tier Escalation Telemetry** (`metrics.py`):
  - `moe_tier_escalation_total{category, decision}` — per-category counter for four outcomes:
    `t1_high_skip` (T2 saved), `t1_cost_kept` (deliberate saving on trivial tasks), `t1_only`
    (no T2 configured), `t2_escalated` (T1 insufficient).
  - `moe_cache_query_distance` histogram — nearest cosine distance per cache lookup with dense
    buckets around the decision boundaries (0.08 / 0.25 / 0.50) for threshold calibration.
  - Structured per-call expert log line: `📊 expert_call model=… node=… tier=… cat=… conf=…`
    in `graph/expert.py`. Capability **#45**. (PR #222)

- **`t1_cost_kept` Telemetry Label** — splits the former `t1_only` bucket into two distinct
  outcomes: `t1_cost_kept` (T2 was available but a good-enough medium T1 answer kept the cost
  saving) vs `t1_only` (no T2 tier configured at all). Pure function `_tier2_escalation_decision()`
  with deterministic unit-test coverage. (PR #224)

- **Constellation Benchmark Suite** (`benchmarks/datasets/quality_constellation_v1.json`,
  `run_overnight_constellation.sh`): curated 11-question quality dataset across math, code,
  reasoning, science, and four new expert categories (data_analysis, creative_writing, devops_sre,
  security_analysis). Overnight runner covers all three constellation templates with LLM-judge
  scoring (mistral-small:24b) + GAIA Level 1/2 sanity run.

- **Expert Templates**: `moe-quality-optimal` (best-per-category allrounder: qwen2.5-coder:32b code,
  solar-pro:22b creative, qwen3-coder:30b devops, deepseek-r1:32b security) and `hermes-sovereign`
  (hermes3:8b for tool-calling / MCP, qwen3.6:35b for content analysis). Both on N04-RTX.

- **`moe-mail-classify` Template** — lightweight single-expert classifier (qwen2.5:7b, no
  pipeline overhead) for batch email categorisation. Used by the Hermes mail-sort MCP tool.

### Fixed

- **`moe_requests_total` + `moe_response_duration_seconds` not incremented for `stream=false`
  clients**: the non-streaming path in `services/pipeline/chat.py` was missing the Prometheus
  counter increments that the streaming path had. Affected all load tests, Open-WebUI, and
  any client using `"stream": false`. (PR #222)

- **`_sanitize_plan()` silently dropped user-template expert categories**: categories defined
  only in a user template (e.g. `mail_classify`, `devops_sre`, `creative_writing`, `tool_agent`)
  were not in the global `EXPERTS` registry and were silently rewritten to `"general"`, bypassing
  the intended specialist model. The active template's category set is now passed as an additional
  valid set. (PR #225)

- **`CACHE_HIT_THRESHOLD=0.0` in `.env` disabled L1 semantic cache**: a misconfigured `.env`
  entry (`dist < 0.0` is never true) killed all L1 cache hits while the comment claimed it
  "raised for better hit rate". Corrected default in `.env.example` to `0.08` (near-verbatim
  matches only; broader semantic reuse remains quality-gated via bypass threshold 0.25).

### Changed

- **`_tier2_escalation_decision()` extracted as pure, unit-tested function** (`graph/expert.py`):
  the inline decision logic is now a module-level function with 14 deterministic test cases
  (`tests/pipeline/test_tier_escalation.py`), covering normal vs cost-tier paths, mixed ensembles,
  and the absence of a T2 tier. (PR #223/#224)

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `TRIVIAL_LOW_CONF_RESCUE_ENABLED` | `true` | Allow a single T2 rescue on trivial queries that return low-confidence T1 answers |
| `CACHE_HIT_THRESHOLD` | `0.08` | L1 semantic cache hit threshold (cosine distance); previously defaulted to 0.15 in config.py but was overridden to 0.0 in .env |

---

## [2.6.0] - 2026-05-22

### Added

- **User Conversation Audit Log** (`services/conversation_log.py`, `admin_ui/conversation_log.py`): every authenticated API request is appended as a JSONL entry to `${MOE_DATA_ROOT}/user-audit-logs/{user_id}.jsonl`. Stores full prompt text, full response, routing metadata (model, mode, expert domains, cache hit, latency, agentic rounds). Fire-and-forget async write with per-user `asyncio.Lock` to prevent line interleaving under concurrent requests.

- **User Portal Audit Log page** (`/user/audit-log`): users can browse their own conversation history with date-range filter, full-text search (prompt + response), click-to-expand modal with copy button, CSV/JSON export, and configurable retention setting.

- **Per-user retention** (`users.conversation_log_retention_days`): users set their own retention in days (0 = no retention, max configurable by admin). Admin sets global default (`CONVERSATION_LOG_RETENTION_DAYS_DEFAULT=90`) and ceiling (`CONVERSATION_LOG_RETENTION_MAX=365`). Daily cleanup loop in `moe-admin` deletes rotated files beyond each user's retention.

- **Logrotate integration** (`/etc/logrotate.d/moe-user-audit`): daily rotation with `dateext`, `copytruncate`, `compress`, `rotate 365`. Host path: `${MOE_DATA_ROOT}/user-audit-logs/`.

- **Shared volume** (`docker-compose.yml`): `${MOE_DATA_ROOT}/user-audit-logs` mounted as `/app/logs/users` in both `langgraph-app` (writer) and `moe-admin` (reader/cleanup).

- New environment variables: `CONVERSATION_LOG_ENABLED` (default `true`), `CONVERSATION_LOG_DIR`, `CONVERSATION_LOG_RETENTION_DAYS_DEFAULT`, `CONVERSATION_LOG_RETENTION_MAX`.

- New DB column: `users.conversation_log_retention_days` (nullable INTEGER, auto-migrated).

- New API routes: `GET /user/audit-log`, `GET /user/api/audit-log`, `GET /user/api/audit-log/{request_id}`, `PATCH /user/api/settings/log-retention`.

---

## [2.5.3] - 2026-05-20

### Added

- **Query Reformulation for Agentic RAG** (`graph_rag/manager.py`): implements the iterative retrieval pattern from Agentic RAG (`1757817150496.jpeg`). When term-matching returns nothing, a lightweight LLM (GRAPH_INGEST_MODEL) generates up to 2 alternative query phrasings (shorter terms, English equivalents, known abbreviations). Each alternative is retried through the full term-matching pipeline before falling back to Text-to-Cypher. Adds at most one LLM call (5s timeout) when term-matching fails.

  Refactored `query_context()` into 3 clear stages: term-matching → reformulation retry → T2C fallback.
  New private method `_match_terms_to_entities()` eliminates the previously duplicated Neo4j Cypher loop.

  New env vars: `GRAPHRAG_REFORMULATE_ENABLED` (default `1`), `GRAPHRAG_REFORMULATE_TIMEOUT` (default `5.0`s).

---

## [2.5.2] - 2026-05-20

### Changed

- **Confidence-Weighted Expert Synthesis** (`graph/synthesis.py`): the merger prompt now receives an explicit weight table before the expert content. Experts are sorted high → low confidence (primacy bias) and labelled `PRIMARY` / `SUPPORTING` / `BACKGROUND`. The judge's synthesis instruction anchors on PRIMARY findings, uses SUPPORTING to refine, and draws on BACKGROUND only for gaps. No extra LLM call — relies on the `CONFIDENCE: high/medium/low` fields already present in expert output.

---

## [2.5.1] - 2026-05-20

### Added

- **Text-to-Cypher GraphRAG Fallback** (`graph_rag/manager.py`): when term-matching returns no entities, a lightweight LLM (configured via `GRAPH_INGEST_ENDPOINT`/`GRAPH_INGEST_MODEL`) generates a targeted Cypher MATCH query from natural language. Validation enforces read-only access (write operations rejected by regex whitelist before execution). Result formatted as `[Knowledge Graph — Text-to-Cypher]` block appended to the same `graph_context` field. Zero latency impact when term-matching succeeds.

  New env vars: `GRAPHRAG_T2C_ENABLED` (default `1`), `GRAPHRAG_T2C_TIMEOUT` (default `8.0`s), `GRAPHRAG_T2C_MAX_NODES` (default `8`).

---

## [2.5.0] - 2026-05-20

### Added

- **Corrective RAG Gate** (`graph_rag/manager.py` — `_corrective_relevance_score`): retrieved Neo4j entities are now scored for query relevance before being injected into the judge prompt. Score = weighted term-overlap (entity-name hit counts 2×, relation-target hit counts 1×) + average relation confidence. Entities scoring below `GRAPHRAG_CORRECTIVE_THRESHOLD` (env var, default `0.15`) are discarded. Prevents context pollution from tangentially matched graph nodes that degrade judge output quality. Scientific basis: Yan et al. 2024, *Corrective Retrieval Augmented Generation* (arXiv:2401.15884).

- **CAG Compliance Layer** (`compliance_cag.py`, integrated into `graph/tool_nodes.py`): static regulatory knowledge domains (BAIT, VAIT, DORA, KRITIS, MaRisk) now bypass Neo4j retrieval entirely. Admin drops JSON files (`{"name", "keywords", "context"}`) into `$MOE_DATA_ROOT/cag/`; at query time the orchestrator detects keyword matches and injects the pre-loaded authoritative text directly — more reliable and lower latency than retrieval for stable regulatory content. Hot-reloaded every `CAG_RELOAD_INTERVAL_S` seconds (default 300). Opt-out via `GRAPHRAG_CAG_ENABLED=0`. Scientific basis: Chan et al. 2024, *Don't Do RAG: When Cache-Augmented Generation is All You Need* (arXiv:2412.15605). Ships with `bait.json` and `dora.json` example domain files.

- **Episodic Memory** (`episodic_memory.py`, integrated into `graph/synthesis.py` and `graph/tool_nodes.py`): every completed pipeline run is logged as a `:Episode` node in Neo4j (task type, routing path, tools used, confidence estimate, token cost, user, TTL 90 days, indexed by `hash`). On similar queries, `get_episode_hint()` retrieves relevant past episodes via Sørensen–Dice similarity (APOC, with recency fallback) and appends a `[Episode Hint]` block to `graph_context` — the judge can take proven routing strategies into account. Logging is fire-and-forget (zero latency overhead). Scientific basis: Tulving (1972) episodic/semantic memory distinction; Park et al. 2023, *Generative Agents* (Stanford); Packer et al. 2023, *MemGPT*. Opt-out via `EPISODIC_MEMORY_ENABLED=0`.

### Environment Variables Added

| Variable | Default | Description |
|---|---|---|
| `GRAPHRAG_CORRECTIVE_THRESHOLD` | `0.15` | Minimum relevance score for Neo4j entities before injection (0 = disabled) |
| `GRAPHRAG_CAG_ENABLED` | `1` | Set to `0` to disable the CAG compliance layer |
| `CAG_COMPLIANCE_DIR` | `$MOE_DATA_ROOT/cag` | Directory containing compliance domain JSON files |
| `CAG_RELOAD_INTERVAL_S` | `300` | Seconds between live-reloads of CAG domain files |
| `EPISODIC_MEMORY_ENABLED` | `1` | Set to `0` to disable episodic memory logging and recall |
| `EPISODIC_MAX_HINTS` | `2` | Maximum past episodes injected as routing hints per request |
| `EPISODIC_MIN_CONFIDENCE` | `0.6` | Minimum episode confidence required for recall |
| `EPISODIC_TTL_DAYS` | `90` | Days before Episode nodes expire in Neo4j |

---

## [2.4.0] - 2026-05-08

### Changed
- **Monolith decomposition (14 phases)**: `main.py` split from 11 190 → ~1 500 lines (−86 %). Every domain concern now lives in a focused module:
  - `config.py`, `state.py`, `prompts.py`, `metrics.py` for cross-cutting state and constants
  - `routes/` (11 modules) for FastAPI endpoints — all decorated handlers extracted from `main.py`
  - `services/` (12 modules incl. `services/pipeline/`) for business logic — auth, tracking, routing, healer, inference, helpers, skills, kafka, llm_instances, plus a 4-file pipeline subpackage (chat / anthropic / ollama / responses)
  - `graph/` (6 modules) for LangGraph nodes — router, tools, planner, expert, research, synthesis
- **Generic infrastructure naming**: removed setup-specific identifiers (`AIHUB_*`, `N04_*`) from variable names. Hardcoded retry constants moved to env vars (`ENDPOINT_RETRY_COUNT`, `ENDPOINT_RETRY_DELAY`, `ENDPOINT_DEGRADED_TTL`); URL-pattern matching now driven by `EXTERNAL_ENDPOINT_PATTERNS`. Legacy env var names (`AIHUB_FALLBACK_*`) kept as backward-compat aliases.
- All 195 tests remain green throughout the decomposition — no behavioural change.

### Removed
- ~600 lines of dead route handler duplicates that survived from the original monolith (`benchmark_unlock`, `get_knowledge_stats`, `get_planner_patterns`, `pipeline_log`, all 9 `ollama_*` handlers — already implemented in `routes/`).

### Fixed
- Variable shadowing bug in regex parsing: `for _m in re.finditer(...)` shadowed the `import main as _m` alias. Renamed loop variable to `_match`.
- Several lifespan-task references (`_auto_resume_dedicated_healer`, `_watchdog_dedicated_healer`) and pipeline references (`stream_response`, `_is_openwebui_internal`, `_handle_internal_direct`, `_stream_native_llm`) were called as bare names without imports — would have raised `NameError` at runtime. Added explicit imports / lazy imports.

---

## [2.3.0] - 2026-05-05

### Added
- **Claude Desktop & Cowork Gateway compatibility** (Anthropic Third-Party Inference spec):
  - `display_name` field in all `/v1/models` entries — Claude Desktop displays human-readable names (e.g. "Claude Sonnet 4.6 → MoE (Gateway)") in the model picker
  - `POST /v1/messages/count_tokens` endpoint — satisfies the Anthropic Gateway spec requirement; returns a character-based token estimate (chars / 3.5) used by Claude Code for context-budget warnings
  - `X-Claude-Code-Session-Id` header now recognised in `_extract_session_id` (highest priority) for accurate session tracking from Claude Desktop
  - `_model_display_name()` helper with curated pretty-names for all current Claude model IDs
  - `scripts/setup-claude-desktop.sh` — interactive setup wizard that auto-configures `claude_desktop_config.json` on macOS, Linux, and WSL; checks connectivity, creates backup, merges gateway block

### Changed
- `/v1/models` response: all model objects now include the `display_name` field (templates, MoE modes, CC aliases, native node models, user connections)

---

## [2.2.0] - 2026-04-25

### Added
- **8 new MCP tools** (51 total): `wikidata_sparql`, `pubmed_search`, `crossref_lookup`, `openalex_search`, `duckduckgo_search`, `web_browser` (Splash JS rendering), `wayback_fetch`, `openalex_search`
- **`github_search_issues` fuzzy label resolution**: auto-resolves `Regression` → `05/06 - Regression` by fetching repo labels; OR-semantics across all matching variants
- **`openalex_search` year_max parameter** for precise publication year filtering
- **`wayback_fetch` dual-strategy**: primary availability API + direct URL fallback for reliable archive.org access
- **Pre-run smoke test** (`benchmarks/pre_run_check.py`): 8-point health check before benchmark runs — container health, MCP tools, prompt length, Redis, AST syntax, E2E question
- **HEALTHCHECK for mcp-precision**: Docker healthcheck via `calculate('2+2')` in compose.yml
- **Domain-filtered tool descriptions**: `_TOOL_GROUP_CORE` and `_TOOL_GROUP_RESEARCH` control which tools the planner sees per query type
- **Level-adaptive benchmark timeouts**: L1=300s, L2=480s, L3=900s via `GAIA_TIMEOUT_L{1,2,3}` env vars
- **Security hardening**: SSRF guard, SQL identifier validation, container `cap_drop: ALL` + `no-new-privileges`

### Changed
- **GAIA Benchmark**: Best score 14/30 = 46.7% (exceeds GPT-4o Mini 44.8% reference)
- **Expert-leak detection** (`_EXPERT_LEAK_RE`): broader patterns — `attempt tool call`, `attempt to search/browse`, capability disclaimers in merger fallback
- **Planner prompt** compressed from 15K → 12K chars to prevent context overflow; consolidated deterministic source rules
- **Benchmark normalization**: slugline stripping (`INT. X – DAY` → `X`), `grave accent` → `backtick`, leak phrases in NO_ANSWER retry

### Fixed
- `wayback_fetch`: HTTP 200 `archived_snapshots: {}` no longer silently fails — falls back to direct `web.archive.org/web/2024/{url}` with `follow_redirects=True`
- `github_search_issues`: label name prefixes like `06 - Regression` resolved automatically
- Expert-leak `Attempt web search.` / `Attempt tool call.` now triggers runner retry
- Merger fallback excludes expert-leak answers from fallback pool

## [2.1.0] - 2026-03-29

### Added
- **Two-Tier Expert System**
  - `_infer_tier(model_name)`: extrahiert Modellgröße aus Name (`:14b`, `:32b`) → T1 ≤20B, T2 >20B
  - T1-Experten laufen zuerst (schnell); T2 nur wenn kein T1-Ergebnis `KONFIDENZ: hoch` liefert
  - Spart VRAM bei einfachen Anfragen, eskaliert zu Premiumberechnung bei Bedarf
- **Chat-History-Injection**
  - `_truncate_history()`: letzte 4 Gesprächsrunden, max. 3000 Zeichen
  - Alle Expert-LLMs erhalten den Gesprächskontext vor ihrer Aufgabe
  - `chat_history`-Feld im `AgentState` und API-Layer (extrahiert aus `request.messages`)
- **Citation Tracking**
  - `_web_search_with_citations()`: nutzt `search.results()` statt `search.run()`
  - Strukturierte Quellenangaben (Titel + URL) werden nummeriert an Web-Recherche-Ergebnis angehängt
  - Gilt für `research_node` und `research_fallback_node`
- **`thinking_node`** — neue Node zwischen `research_fallback` und `merger`
  - Aktiviert bei komplexen Plänen (>1 Task) oder wenn Experten `KONFIDENZ: niedrig` melden
  - Magistral:24b führt expliziten 4-Schritt Chain-of-Thought durch:
    Problemzerlegung → Quellenauswertung → Wissenslücken → Schlussfolgerung
  - Ausgabe als `reasoning_trace` fließt priorisiert in den Merger-Prompt
  - Erscheint im `<think>`-Panel von Open WebUI
- **Expert-Deduplication**
  - `_dedup_by_category()`: behält pro Kategorie nur das Ergebnis mit höchster Konfidenz
  - Verhindert Echo-Chamber wenn mehrere Experten derselben Kategorie widersprüchliche Antworten liefern
- **`critic_node`** — neue Node nach `merger`, vor `END`
  - Aktiv ausschließlich für `medical_consult` und `legal_advisor` (safety-critical)
  - Judge-LLM prüft Merger-Antwort auf faktische Fehler und gefährliche Aussagen
  - Bei `BESTÄTIGT`: Antwort unverändert; bei Fehler: korrigierte Version wird zurückgegeben
- **Neue Helper-Funktionen:** `_infer_tier`, `_dedup_by_category`, `_truncate_history`, `_web_search_with_citations`
- **`AgentState`** um `chat_history: List[Dict]` und `reasoning_trace: str` erweitert

### Changed
- **Graph-Topologie:** `research_fallback → thinking → merger → critic → END`
  (vorher: `research_fallback → merger → END`)
- **`expert_worker`:** Two-Tier-Logik ersetzt einfaches paralleles Fan-out; Chat-History in Experten-Messages
- **`merger_node`:** ruft `_dedup_by_category()` vor Prompt-Aufbau; `reasoning_trace` als priorisierter Abschnitt
- **`research_node` / `research_fallback_node`:** Citation-Tracking via `search.results()`
- **Judge-LLM:** `magistral:24b` (vorher: `gpt-oss:20b`) — Reasoning-fokussiert, 24B

### Expert-Modell-Upgrades

| Kategorie | Alt | Neu | Begründung |
|---|---|---|---|
| `general` [2] | `qwen3.5:27b` | `qwen3.5:35b` | +8B, tieferes Reasoning |
| `math` [2] | `mathstral:7b` | `qwq:32b` | T2-Eskalation mit echtem Math-Reasoning |
| `code_reviewer` [2] | `codestral:22b` | `qwen3-coder:30b` | Neuer, größer, stärkere Security-Analyse |
| `medical_consult` [2] | `gemma3:12b` | `gemma3:27b` | T2-Eskalation ergänzt (safety-critical) |
| `legal_advisor` [2] | `mistral-small:24b` | `command-r:35b` | Citation-aware RAG, §§-Zitierung |
| `translation` | solo | + `qwen3.5:35b` | Zweite Meinung, multilinguales Training |
| `reasoning` [1] | `magistral:24b` | `deepseek-r1:32b` | Kein Echo-Chamber mit Judge; echtes CoT |

- `deepseek-r1:32b` (19.9 GB) und `qwq:32b` (19.9 GB) via Ollama API gepullt

---

## [2.0.0] - 2026-03-29

### Added
- **Kafka-Integration** (`confluentinc/cp-kafka:7.7.0`, KRaft-Mode, kein Zookeeper)
  - Topic `moe.ingest`: GraphRAG-Ingest aus Fire-and-Forget zu persistentem Kafka-Event
  - Topic `moe.requests`: Vollständiger Audit-Log aller Anfragen und Cache-Hits
  - Topic `moe.feedback`: Feedback-Events für externe Consumer
  - `AIOKafkaProducer` mit 12-facher Retry-Logik (Backoff 5–60s)
  - `AIOKafkaConsumer` als permanenter asyncio-Background-Task (Group `moe-worker`)
  - Graceful Degradation: System funktioniert vollständig ohne Kafka
- **GraphRAG / Neo4j Knowledge Graph**
  - `GraphRAGManager`: async Neo4j-Client, 2-Hop-Traversal, Kontext-Abfrage
  - Basis-Ontologie: 104 Entitäten, 100 Relationen über 4 Domänen (Medical, Legal, Technical, Math)
  - Hintergrund-Ingest: Tripel-Extraktion aus Merger-Antworten via Judge-LLM
  - Konflikt-Detektion via `_CONTRADICTORY_PAIRS` (TREATS/CAUSES/CONTRAINDICATES)
  - `graph_rag_node`: paralleler LangGraph-Node, 2-Hop-Traversal je Anfrage
  - Domain-Filter: `AND e.type IN $allowed_types` in Cypher (verhindert Cross-Domain-Kontamination)
  - API-Endpunkte: `GET /graph/stats`, `GET /graph/search`
- **MCP Precision Tools Server** (`mcp_server/server.py`, Port 8003)
  - 16 deterministische Tools: calculate, solve_equation, date_diff, date_add, day_of_week,
    unit_convert, statistics_calc, hash_text, base64_codec, regex_extract, subnet_calc,
    text_analyze, prime_factorize, gcd_lcm, json_query, roman_numeral
  - Safe-AST-Evaluator für `calculate` (kein `eval()`)
  - REST-Shim (`POST /invoke`) für internen LangGraph-Zugriff
  - FastMCP SSE-Endpoint (`/mcp/sse`) für externe MCP-Clients
- **Selbstlern-Infrastruktur**
  - `POST /v1/feedback`: Rating 1–5, aktualisiert Expert-Scores, flaggt Cache-Einträge, verifiziert Neo4j-Tripel
  - Expert-Performance-Tracking in Redis (`moe:perf:{model}:{category}`, Laplace-Glättung)
  - Response-Metadaten in Redis (`moe:response:{id}`, TTL 7 Tage)
  - Cache-Lookup: 3 Kandidaten, überspringt `flagged=True`-Einträge
  - Expert-Sortierung nach Performance-Score (beste zuerst); Score < 0.3 → übersprungen
- **LangGraph Pipeline erweitert**
  - Neu: `mcp_node`, `graph_rag_node` (beide parallel im Fan-out)
  - Cache-Short-Circuit: Cosine-Distance < 0.15 → direkte Merger-Rückgabe
  - Expert-Output-Cap: `MAX_EXPERT_OUTPUT_CHARS=2400` (≈ 600 Tokens)
  - Stagger-Delay entfernt; VRAM-Semaphore reicht
  - `math_node`: aktiv nur wenn kein `precision_tools`-Task im Plan
  - `AgentState` um `response_id` und `expert_models_used` erweitert
- **Konfidenz-Scoring** (`KERNAUSSAGE / KONFIDENZ / DETAILS`-Format)
  - Experten strukturieren Output mit `KONFIDENZ: hoch | mittel | niedrig`
  - Merger berücksichtigt Konfidenz bei Quellpriorisierung
- **Research Fallback Node** — automatische Web-Recherche bei `KONFIDENZ: niedrig`
  - Für `medical_consult` und `legal_advisor` bei niedriger Konfidenz erzwungen
- **Output-Modi** — drei separate Modell-IDs für Open WebUI:
  - `moe-orchestrator`: vollständige Antworten (Standard)
  - `moe-orchestrator-code`: nur Quellcode, kein Fließtext
  - `moe-orchestrator-concise`: max. 120 Wörter
- **Token-Tracking** — akkumulierte `prompt_tokens` + `completion_tokens` über alle LLM-Calls
  - `_extract_usage()` aus `usage_metadata` (Ollama) oder `response_metadata`
  - Vollständige `usage`-Felder in Streaming- und Non-Streaming-Responses
- **`<think>`-Panel** für Open WebUI
  - `_progress_queue` via `contextvars.ContextVar` in alle Nodes vererbt
  - Fortschrittsberichte aus jedem Node erscheinen im „Denke nach"-Panel
  - SSE Keep-alive (`": keep-alive"`) verhindert Proxy-Timeouts
- **Open WebUI Internal-Request-Detection**
  - `_is_openwebui_internal()`: erkennt Follow-up/Title/Autocomplete-Prompts
  - `_handle_internal_direct()`: Fast-Path direkt zum Judge ohne MoE-Pipeline
  - Verhindert dass Open WebUI-interne Requests den Spinner nicht stoppen
- **Expert System-Prompts**: Rollenidentität pro Kategorie
- **`AsyncRedisSaver`**: LangGraph-Checkpoints persistent in Redis (`terra_cache`)
- **Streaming-Fix**: OpenAI-kompatibler Abschluss-Chunk mit `finish_reason: "stop"`
- **Experten-Modelle aktualisiert**: meditron/medllama2 (Llama-2-Basis) durch phi4:14b + gemma3:12b ersetzt; magistral:24b und devstral:24b für legal/code hinzugefügt; Kategorien `translation` und `reasoning` neu
- **GraphRAG Domain-Filter**: verhindert Cross-Domain-Kontamination (z.B. medizinische Entitäten bei technischen Anfragen)

### Changed
- `planner_node`: Prompt verschärft (strikteres Format), `_sanitize_plan()` validiert alle Task-Einträge
- `stream_response`: vollständig OpenAI-kompatibles Chunk-Format
- `chat_completions` (non-stream): vollständige Antwort mit allen OpenAI-Pflichtfeldern
- GraphRAG-Ingest: Von `asyncio.create_task` zu Kafka-Publish — persistenter, entkoppelt

### Fixed
- **Planner lieferte Strings statt Task-Dicts** → `_sanitize_plan()` fängt alle ungültigen Einträge ab
- **Neo4j `DEPRECATED_BY` + `UNRELATED_TO` Warnings** → aus `_CONTRADICTORY_PAIRS` entfernt
- **docker-compose doppelter `environment`-Block** → zusammengeführt

---

## [1.2.0] - 2026-02-12

### Added
- SymPy-Mathematik-Modul (`math_node.py`): Gleichungslösung, Vereinfachung, Ableitung, Integration

### Changed
- Expert Worker: verbesserter Stagger-Algorithmus `(t_idx * 3) + (e_idx * 1.5)` Sekunden
- GPU-Count dynamisch via Umgebungsvariable konfigurierbar
- Verbessertes Error-Handling mit spezifischer CUDA-OOM-Erkennung

### Fixed
- Checkpointer-Initialisierungsfehler (`_GeneratorContextManager`)
- Memory-Leak im Semaphore-Management des Expert Workers
- Mathematische Ausdrucks-Erkennung verbessert

---

## [1.1.0] - 2026-02-11

### Added
- LangGraph Multi-Model LLM-Orchestrierung (initiale Pipeline)
- Multi-Node GPU-Cluster-Support via Ollama
- Redis-Checkpoint-Persistenz für Graph-State
- ChromaDB Vektorspeicher für Knowledge-Caching
- SearXNG Web-Recherche-Integration
- Docker Compose Deployment
- OpenAI-kompatibler API-Endpunkt (`/v1/chat/completions`)
- Streaming-Response (SSE)

---

## [1.0.0] - 2026-02-10

### Added
- Projekt-Initialisierung mit LangGraph-Grundstruktur
- Kern-Nodes: cache_lookup, planner, expert_workers, merger
- Docker-Konfiguration
- Basis-Fehlerbehandlung und Logging
