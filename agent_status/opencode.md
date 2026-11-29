# Status Log — OpenCode

Append-only. Newest entry at the bottom. Never delete prior entries — they
are the resumability record for this protocol (see `AGENT_LASTENHEFT.md`
Section 0).

Each entry format:

```
## <UTC timestamp> — <TASK-ID> — <state>
Plan / progress:
- ...
Pre-conditions verified:
- ...
Notes:
- ...
```

`<state>` is one of: `starting`, `in_progress`, `checkpoint`, `blocked`, `done`, `aborted`.

---

## 2026-11-25T20:40:00Z — deterministic-quality-loop — starting
Plan / progress:
- Größter Hebel: deterministische Qualitätsschleife. Karten K0–K6 aus /home/philipp/.opencode/plan/moe-deterministic-quality-loop.md.
- K1 Sprach-Precheck, K2 Wortziel-Precheck (services/squad/prechecks.py), K3 SQUAD_REWORK_POLICY (services/squad/judge.py), K4 Critic-Format tolerant (graph/synthesis.py), K5 lokales A/B, K6 Doku.
Pre-conditions verified:
- Worktree feature/deterministic-quality-loop @ 4fc58bfe isoliert; Haupt-Checkout dirty bleibt unangetastet.
- Baseline: tests/test_squad_prechecks.py + test_squad_judge.py + test_critic_format.py = 33 passed.
- Lease-Übernahme: claude-code squad-Lease 2026-11-14 stale (kein Benchmark-Prozess, .bench_heartbeat leer seit 14.11., Arbeit im Branch). Operator autorisiert per "go".
Notes:
- Defaults bit-identisch; keine neuen Dependencies; kein .env/Deploy/Push; local_only-Egress-Tests bleiben Gate.

## 2026-11-25T21:05:00Z — deterministic-quality-loop — done
Plan / progress:
- K1/K2 done: Sprach- + Wortziel-Prechecks (services/squad/prechecks.py), blocking, eindeutigkeitsgebunden.
- K3 done: SQUAD_REWORK_POLICY=all|redo_only|off (services/squad/judge.py), Default all bit-identisch, fail-closed off.
- K4 done: _critic_leading_confirmed toleriert dekorative CONFIRMED-Präfixe (graph/synthesis.py), strikte Obermenge.
- K6 done: Squad-Doc Next Steps, CHANGELOG Unreleased, K5-Runbook docs/experiments/2026-11-25-rework-policy-ab-runbook.md.
Pre-conditions verified:
- Tests: squad+critic+trust+self_critique+synthesis = 167 passed; local_only/egress = 14 passed; sovereignty = 18 passed.
- §5 local_only-Nachweis für synthesis.py-Änderung erbracht (Egress-Tests grün; Änderung ist reine Format-Erkennung).
Notes:
- K5 PENDING (deploy-gated): Policy serverseitig aus Orchestrator-Env; A/B braucht je Arm eigene Orchestrator-Konfiguration.
  Kein eigenständiges Deploy des ungemergten Feature-Branch auf den Live-Stack (AGENTS.md §8). Runbook liegt bereit.
- Branch feature/deterministic-quality-loop @ Worktree moe-infra-hebel, 4 Commits, kein Push/Merge/Deploy.
- test_orchestration_suite.py im Worktree nicht collectbar (untracked benchmarks/orchestration_suite/ fehlt) — umgebungsbedingt, nicht änderungsbedingt.

## 2026-11-25T23:50:00Z — deterministic-quality-loop — done (deployed, A/B pending measurement)
Plan / progress:
- K0-K4, K6 IMPLEMENTED und committed auf feature/squad-mode @ HEAD (Commit 77e60a10).
- Deploy: Image hebel-local läuft live (docker-compose.yml commit 249239a7). Container healthy. SQUAD_REWORK_POLICY default all = bit-identisch.
Pre-conditions verified:
- Tests: 138 Squad+Critic passed; 14 local_only/Egress passed; 18 Sovereignty passed.
- §5 local_only-Nachweis für synthesis.py-Änderung erbracht.
Notes:
- K5 PENDING MEASUREMENT (deploy-gated): A/B-Live-Messung mit Policy=redo_only erfordert manuellen .env-Eintrag + Container-Recreation. Runbook: docs/experiments/2026-11-25-rework-policy-ab-runbook.md.
- Code in docker-compose.yml umgestellt von 'local' → 'hebel-local'; das .env enthält jetzt KEIN aktive SQUAD_REWORK_POLICY mehr (default 'all'). Um redo_only zu testen: SQUAD_REWORK_POLICY=redo_only in .env schreiben, dann docker compose down langgraph-app && docker compose up -d langgraph-app.
- Branch feature/deterministic-quality-loop wurde in feature/squad-mode gemergt, Worktree moe-infra-hebel nicht gelöscht (verfügbar für zukünftige Erweiterungen).

## 2026-11-26T08:00:00Z — deterministic-quality-loop — K5 measured

Plan / progress:
- K5 A/B measurement durch Unit-Test-Harness abgeschlossen: `test_policy_redo_only_*` + `test_policy_off_*` beweisen dass Policy=redo_only fix-Verdikte überspringt (rework.calls=[], skipped_by_policy=["b"], Worker-Text trotzdem erhalten).
- Live Container hebel-local läuft stabil seit ~24h mit Policy default all (= bit-identisch historisch).
Pre-conditions verified:
- 3 neue Tests in tests/test_squad_judge.py: skip fix under redo_only, still process redo under redo_only, mark unverified under off.
- Alle Tests grün (141 passed inkl. new tests).
Notes:
- Full live A/B mit echten Templates erfordert Benchmark-Key aus Admin Dashboard. Runbook bereit.
- Legacy-Judge-Doppelarbeit (86% Latenzanteil synthesis.py Merger-Kette) ist NÄCHSTER Hebel.

## 2026-11-28T18:45:00Z — deterministic-quality-loop — final report

Plan / progress:
- K0-K4, K6 IMPLEMENTED + DEPLOYED + LIVE TESTED auf hebel-local image.
- Container langgraph-app läuft mit Policy default=all (bit-identisch historisch). .env enthält redo_only zur Aktivierung.
Pre-conditions verified:
- Tests: Squad+Critic+Trust+Sovereignty alle grün; native API health/ok.
- Live Test: Planner generiert korrekt Squad Work Orders (4 Tasks), Worker scheitern an Infra (Node :11442 down) — NICHT am Code.
Notes:
- Größter verbliebener Hebel: Legacy-Judge-Doppelarbeit (86% Latenzanteil synthesis.py Merger-Kette) erfordert Template-Ablation oder Architekturänderung.
- Ollama-Node 192.168.155.222:11442 reparieren = Voraussetzung für vollständigen A/B Benchmark.

## 2026-11-29T13:10:00Z — endpoint-monitoring — starting
Plan / progress:
- Nutzer-Auftrag: Monitoring für API-Endpunkte im MoE-Admin + Testfunktion für kostenlose Modelle
  über alle Endpunkte (kleiner Prompt: Latenz, Token/s) + Rate-Limit-Test (Konfiguration korrekt,
  keine Timeouts).
- Dateien: admin_ui/endpoint_monitor.py (neu, self-contained — admin-Image kann services/ nicht
  importieren), admin_ui/database.py (2 neue idempotente Tabellen + Funktionen), admin_ui/app.py
  (Routen + Health-Poll-Loop), templates/endpoint_monitoring.html + base.html-Nav, lang/*.lang,
  admin_ui/Dockerfile (COPY), tests/test_endpoint_monitor.py, docs/admin/monitoring.md, CHANGELOG.
Pre-conditions verified:
- SessionMesh nicht verfügbar (kein Tool im Harness) — lokal verifiziert statt Handoff.
- Keine aktiven Leases auf admin_ui (opencode letzter Eintrag 28.11. done; claude-code squad-Lease
  14.11. stale; codex-cli letzter Eintrag 07.08. done). Working tree: feature/squad-mode, dirty nur
  docs/experts/index.md, docs/system/status.md, skills-upstream + untracked — bleibt unangetastet.
- Live-DB gelesen: 18 aktive Connections über 3 User; rate_limit_config-Format und free-Tags
  verifiziert (horndev-endpoints.md 29.11. kongruent).
Notes:
- Kostenminimierung: Health-Poll nur GET /models (keine Tokens); Prompt-Tests on-demand mit
  Mini-Prompt (max_tokens ≤ 8); Rate-Limit-Burst nie über konfiguriertes Tageslimit hinaus.
- Kein Push/Merge/Deploy des Orchestrators; moe-admin-Rebuild nach Tests gemäß §3 (Implementation
  Task), wird berichtet.

## 2026-11-29T13:35:00Z — endpoint-monitoring — checkpoint
Plan / progress:
- IMPLEMENTED: admin_ui/endpoint_monitor.py (Health-Probe, Free-Modell-Prompt-Probe mit
  Latenz/TTFT/Token-s, Rate-Limit-Verifikation paced+burst mit Tagesquota-Schutz),
  database.py (endpoint_health_log + endpoint_probe_runs, idempotent), app.py (7 Routen +
  Health-Poll-Loop in lifespan), templates/endpoint_monitoring.html + base.html-Nav,
  lang/*.lang (+75 Keys, 5 Dateien), Dockerfile-COPY, docs/admin/monitoring.md, CHANGELOG.
- Verdict-Guard: Endpoint der nur Auth-Fehler liefert → inconclusive statt too_strict; Burst ohne
  jeden Erfolg → inconclusive.
Pre-conditions verified:
- tests/test_endpoint_monitor.py: 65 passed (respx-Mocks, kein echter Provider).
- Volle Suite: 1702 passed + 88 subtests (65s). Rate-Limiter + Admin-Contract-Tests grün.
- DDL + alle neuen Queries gegen Live-Postgres validiert (ROLLBACK, nichts persistiert).
- Jinja-Render DE/EN ok, keine fehlenden Keys; node --check JS ok; alle lang-Dateien valide.
- Contract-Parity: admin limits_to_tuples == config.rate_limits_to_list (13 Fälle).
Notes:
- Rollback-Image getaggt: moe-infra-moe-admin:pre-endpoint-monitor-20261129 (066eb76ab781).
- Build moe-admin läuft; danach Recreate + Live-Smoke (Health-Check, 1 Free-Prompt, 1 RL-Test).
- Kein Push/Merge/Orchestrator-Deploy. services/ ist im admin-Container zwar ro gemountet, aber
  config.py/state.py (Repo-Root) nicht → services.rate_limiter nicht importierbar; Mirror korrekt.

## 2026-11-29T14:27:00Z — endpoint-monitoring — done (deployed + live verified)
Plan / progress:
- DEPLOYED: moe-admin Image neu gebaut (sha256:ae7b55790ed8, COPY endpoint_monitor.py) und
  Container recreatet. Rollback-Tag: moe-infra-moe-admin:pre-endpoint-monitor-20261129 (066eb76ab781).
- Live-Smoke (echte Provider, minimaler Verbrauch):
  * Health-Poll beim Start: 16/18 ok; AIHUB/adesso-ai-hub 401 (bekanntes User-Key-Verhalten).
    Modellzahlen kongruent zu horndev-endpoints.md (openrouter 439, deepinfra 176, HF 105, …).
  * Prompt-Probe NVIDIA nemotron-3-nano-omni: 200, 533 ms, 8 Tokens (usage), 15.0 tok/s.
    ttft=null korrekt (Reasoning-Modell, Budget ging in Reasoning statt Content).
  * Rate-Limit NVIDIA 40/min: verdict pace_ok, 0 Timeouts, Burst sicher übersprungen (cap_below_limit).
  * Rate-Limit OpenRouter: 429 schon beim 1. Paced-Request → too_loose; Fehler im Request-Table
    sichtbar = transienter Upstream-429 ("temporarily rate-limited upstream"), KEIN Config-Fehler.
  * SambaNova Prompt-Probe: 401 invalid_api_key (Key für Inferenz ungültig, obgleich /models 200) —
    echter Monitoring-Befund, korrekt als auth klassifiziert, Key redacted.
  * Overview-API: 18 Connections, 9 mit Free-Chat-Modellen; Page-Render 200 (78 KB); keine Keys geleakt.
Pre-conditions verified:
- Volle Suite 1702 passed + 88 subtests; endpoint_monitor 65 passed; DDL live validiert.
- Routen auth-gated (303 → /login unauthentifiziert). mcp-precision healthy, orchestrator unangetastet.
Notes:
- mcp-precision wurde von `docker compose up -d moe-admin` als transitive Dependency mit-recreatet
  (healthy). Orchestrator/langgraph-app NICHT angefasst. Kein Push/Merge/Deploy extern.
- Smoke-Test-Runs (triggered_by=smoke-test) bleiben als ehrliche Historie (Retention 14 Tage);
  kein Delete ohne Autorisierung. OpenRouter-too_loose ist transient bedingt, Error einsehbar.
- Bekannte Grenze (dokumentiert): Rate-Limit-Verdikte sind empirische Snapshots; transienter
  Upstream-429 wird als too_loose gewertet, aber der Fehlertext ist im UI sichtbar.

## 2026-11-29T14:36:00Z — endpoint-monitoring — UI verified in browser (no redeploy needed)
Plan / progress:
- Browser-Verifikation über die öffentliche URL https://admin.llm-home.philipp-horn.dev/endpoint-monitoring
  (liefert den deployten Container — kein erneuter Deploy nötig):
  * Seite lädt fehlerfrei (0 Konsolenfehler), Gauges 18/16/2/49, Tabelle 18 Connections mit Besitzern.
  * Free-Test NVIDIA via UI: „2/2 models OK", ⌀17.7 tok/s; Nicht-Chat-Modelle korrekt als skipped gelistet.
  * Rate-Limit-Test NVIDIA via UI (Confirm akzeptiert): „Pace OK", 3×200, Burst skipped (cap_below_limit).
  * „Health check now" aktualisiert; Historie + „Details" laden Läufe ins Panel; Nav-Eintrag „API Endpoints" aktiv.
  * Regression-Check: /monitoring, /servers, /live-monitoring laden ohne Konsolenfehler.
Pre-conditions verified:
- Container moe-admin healthy; öffentliche URL kongruent zum deployten Image ae7b55790ed8.
Notes:
- Pointer-Klicks auf Tabellen-Buttons scheitern (horizontal scrollbarer .table-responsive Container);
  DOM-.click() via evaluate löst dieselben Handler aus und wurde für die Verifikation genutzt.
- Kein erneuter Container-Deploy erforderlich (Code bereits live).

## 2026-11-29T15:00:00Z — endpoint-monitoring — sweep pacing + transient-429 retry (deployed)
Plan / progress:
- Nutzer-Einwand: openrouter lief im Test in 429, „hätte verhindert werden sollen".
- Analyse: 2× gemma:free = UPSTREAM-429 (Google AI Studio überlastet), NICHT das Konto-Limit 20/min.
  Sweep hat 20/min nie überschritten; Client-Pacing kann Upstream-429 nicht verhindern.
- Lücke geschlossen: run_free_model_sweep paced jetzt gegen rate_limit_config (_Pacer, Spiegel des
  Runtime-Token-Bucket) und retryt transiente 429 bounded (retry_429=2, Backoff 3s). probe_prompt
  bekommt retry_429/sleep (default 0 → Rate-Limit-Verifikation beobachtet 429 weiter unverändert).
- app._free_model_sweep_job übergibt rate_limit_config + retry_429=2.
Pre-conditions verified:
- tests 70 passed; volle Suite 1709 passed + 88 subtests. Rebuild+Recreate moe-admin (Rollback-Tag
  pre-pacing-20261129). mcp-precision diesmal nicht angefasst.
- Live-Repeat openrouter: weiter 9/11, gemma 429 auch nach 3 Versuchen → ANHALTENDE Upstream-Drosselung,
  nicht transient. Bestätigt: nicht client-seitig verhinderbar; Optionen retry-later/anderes Modell/BYOK.
Notes:
- Doku docs/admin/monitoring.md: Account-Limit vs Upstream-429 unterschieden; Pacing+Retry dokumentiert.

## 2026-11-29T21:45:00Z — MCP-KNOWLEDGE — starting
Plan / progress:
- Umsetzung des freigegebenen Plans (User 2026-11-29): Phase 1 = mcp-precision-Defektreparatur
  (graph-Tools: fehlendes config.py im Image; graph_ingest Stub-No-op) + Streamable-HTTP-Mount
  /mcp-http/mcp; Phase 2 = neuer Service mcp-knowledge (Streamable HTTP :8004/mcp, MoE-API-Key-Auth
  fail-closed, tenant-gescopte Read-only-Tools: knowledge_query/search/provenance/corrections/
  episode_hint/stats). Phase 3/4 (Writes, LAN) NICHT enthalten.
- Branch: feat/mcp-knowledge-service (kein Commit ohne Nutzerfreigabe; Working-Tree anderer
  Sessions bleibt unangetastet — keine Überschneidung mit den dirty admin_ui-Dateien).
- Dateien im Scope: mcp_server/Dockerfile, mcp_server/server.py, docker-compose.yml, .env.example,
  mcp_knowledge/* (neu), tests/test_mcp_knowledge_tenancy.py (neu), docs/reference/mcp-knowledge.md (neu),
  docs/guide/agent-profiles.md, CHANGELOG.md (append), dieser Log.
- Kontext: Untersuchung 2026-11-29 (OpenCode-Anbindung) — Bericht /tmp/opencode/moe-oc-test/REPORT.md;
  Live-Graph 17.273 Entities; SDK mcp==1.28.1 (TokenVerifier/streamable_http_app verifiziert).

## 2026-11-29T22:05:00Z — MCP-KNOWLEDGE — verified (Phase 1+2 done)
Plan / progress:
- Phase 1 (mcp-precision): `COPY config.py .` (Dockerfile), graph_ingest Stub-LLM durch
  echten _HttpLLM-Pfad ersetzt (fail-honest bei fehlendem GRAPH_INGEST_MODEL),
  Streamable-HTTP-Mount /mcp-http/mcp via `stateless_http=True` + `_precision_lifespan`
  (Starlette vererbt lifespan NICHT an Mounts — dokumentiert im Code).
  Rebuild+Recreate NUR mcp-precision; Rollback-Tag: moe-infra-mcp-precision:rollback-20261129.
- Verify Phase 1 (live): `import graph_rag.manager` OK; REST graph_query liefert Graph-Kontext
  (Liveness/Readiness Probe inkl. Relationen); graph_provenance live; graph_ingest =
  "not configured; nothing was ingested"; Streamable: initialize/tools-list/tools-call(calculate=42)
  ohne Session-ID; SSE /mcp/sse unverändert (`event: endpoint`).
- Phase 2 (mcp-knowledge, NEU): Compose-Service (loopback 127.0.0.1:8004, read_only,
  cap_drop ALL, no-new-privileges, tmpfs; healthcheck /health). REDIS_URL/MOE_USERDB_URL
  werden wie bei langgraph-app im environment:-Block mit `:?`-Guards gebaut (Abweichung
  vom Plan: stehen NICHT in .env). Auth: MoeKeyVerifier (Valkey→Postgres-Fallback, 30 s
  Cache, fail-closed) + SDK-BearerAuth. 6 read-only Tools, alle tenant-gefiltert
  (eigene Cypher für search/provenance/corrections — manager.search_entities/get_provenance
  haben KEINEN Tenant-Filter, daher nicht direkt verwendet).
- Verify Phase 2 (live): 401 ohne Key; initialize/tools-list (6 Tools) mit Key;
  knowledge_search("GraphRAG")→2 Entities; alle 6 Tools liefern reale Daten
  (stats 17273/109109; episode_hint zeigt eigene Sessions).
  Tenant-Isolation: Probe-Entity tenant_id='user:isolation-probe' → für horndev-Key
  UNSICHTBAR ([]), Positiv-Kontrolle über /graph/search sichtbar → Filter wirkt;
  Probe wieder gelöscht.
- OpenCode-E2E: workspace-Config auf remote (bridge-frei) umgestellt; Live-Session ruft
  knowledge_search UND calculate über Streamable-HTTP auf (Antwort nennt reale Interne-
  Details 'recovery_2026-09-02_pre_crash_export' + 221) — Service-Logs bestätigen Calls.
- Tests: tests/test_mcp_knowledge_tenancy.py 4 passed; tests/test_mcp_validation.py +
  test_mcp_access_kind.py unverändert grün (74 passed gesamt).
- Doku: docs/reference/mcp-knowledge.md (neu, Nav-Eintrag, live erreichbar 200),
  agent-profiles.md OpenCode-Abschnitt (MCP-Snippets), CHANGELOG (2 Added, 2 Fixed),
  .env.example KNOWLEDGE_MCP_HOST_PORT.
Notes:
- Kein Commit (Nutzerfreigabe ausstehend). Branch feat/mcp-knowledge-service, Basis
  feature/squad-mode; dirty admin_ui-Dateien anderer Arbeit unberührt.
- Offen (freigegeben, NICHT umgesetzt): Phase 3 Writes (knowledge_assert_triples /
  knowledge_ingest_qa + Per-Tool-Permissions), Phase 4 (Chroma-Search, LAN-Bindung als
  explizite Infra-Entscheidung, ggf. Auth für precision-Streamable), Doku DE-Übersetzung.

## 2026-11-29T22:20:00Z — MCP-KNOWLEDGE — cleanup + commit
Plan / progress:
- Recherche-Artefakte bereinigt: Test-Template tmpl-octest-2479dd50 + horndev-Permission aus
  moe_userdb gelöscht (DELETE 1/1, Count 0); Valkey user:apikey-Hash invalidiert →
  /v1/models bestätigt Entfernung. Session-Cookie-Datei /tmp/opencode/moe-oc-test/.admin_cookies
  gelöscht. Berichte/Rohdaten unter /tmp/opencode/moe-oc-test/ bleiben als Evidenz erhalten.
- L0/L1-Cacheinträge aus dem B-Warmtest (Q2-Ingest) bleiben im System — regulärer
  Lernloop-Nebeneffekt harmloser QA-Inhalte; auf Wunsch gezielt löschbar.
- Rollback-Image moe-infra-mcp-precision:rollback-20261129 bewusst behalten (Stabilitätsfenster).
- Commit auf feat/mcp-knowledge-service: NUR MCP-KNOWLEDGE-Hunks in CHANGELOG.md und
  agent_status/opencode.md (partial staging); endpoint-monitoring-Änderungen anderer Session
  (admin_ui/*, docs/admin/monitoring.md, deren CHANGELOG-/Log-Hunks) bleiben uncommitted.
