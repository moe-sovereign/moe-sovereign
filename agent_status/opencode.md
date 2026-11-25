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
