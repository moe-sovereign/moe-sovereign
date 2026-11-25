# Runbook: Squad-Rework-Policy A/B (K5, deploy-gated)

**Status:** pending — nicht gemessen. Dieses Runbook ist die Anleitung für den lokalen A/B,
der die Latenz-/Token-Wirkung der deterministischen Pre-checks und der Rework-Policy belegt.
Erst ausführen, wenn der Branch `feature/deterministic-quality-loop` gemergt und deployed ist
und **kein** Benchmark läuft (`pgrep -af run_scientific_benchmark`, `benchmarks/.bench_heartbeat` leer).

## Frage
Senkt `SQUAD_REWORK_POLICY=redo_only` (plus die neuen Sprach-/Wortziel-Pre-checks) die Judge-Zeit
und die Rework-Rate gegenüber `all`, ohne die Retention zu zerstören? Keine Quality-Aussage ohne
unabhängigen Scorer (der 35b ist hier Planner, Worker-Judge und Bewerter zugleich → Selbstbewertung).

## Arme
- **A (Baseline):** `SQUAD_REWORK_POLICY=all`
- **B:** `SQUAD_REWORK_POLICY=redo_only`

Die Policy wird serverseitig aus der Orchestrator-Env gelesen (`services/squad/judge.py:rework_policy`).
Jeder Arm braucht eine eigene Orchestrator-Konfiguration; ein Wechsel pro Request ist nicht möglich.

## Ablauf (je Arm)
1. Orchestrator mit der Arm-Env recreaten (`.env`-Änderung erfordert Recreation, nicht Restart).
   Rollback-Image bereithalten. Nur `langgraph-app` affected; keine unrelated Services neustarten.
2. Readiness prüfen (`/health`, `/ready`), Modell-Warmup abwarten.
3. `MOE_API_KEY=... python3 benchmarks/squad_probes/e2e.py --model "<Squad-Template>" --runs 3 --no-cache`
   für beide eingefrorenen Prompts (short = vier Teile TCP/QUIC, long = acht Abschnitte Process-Scheduling;
   Wortlaut aus `docs/experiments/2026-11-14-squad-mode.md` §1).
4. Je Lauf aus Antwort/Log erfassen: Gesamtlatenz, `judge_seconds`, `judge_completion_tokens`,
   `reworked`, `reworked_accepted`, `rework_skipped_by_policy`, `unverified`, `retention_ratio`, `verdicts`.
5. Konfiguration einfrieren: Image-Digest, Template-Hash, `.env`, Modell-Digests, Ollama-Version protokollieren.

## Gültigkeitsregeln
- Infra-/Skriptfehler (HTTP 5xx außerhalb der Pipeline, Bewerter-Timeouts, entladene Modelle,
  Fallback-Rate > 5 %) zählen nicht als Ergebnis → Ursache beheben, Lauf wiederholen.
- Kein fremder Verkehr auf den Worker-/Judge-Nodes während der Latenzmessung; sonst als „unter Last“ kennzeichnen.
- Reihenfolge der Prompts randomisieren; 3 Läufe je Zelle.

## Bericht
Je Arm Mittelwert + Spanne (n=3, kleine Stichprobe, keine Konfidenzintervalle behaupten), Datum, Revision,
Image-Digest, Grenzen. Unterschied ohne überlappungsfreie Intervalle heißt „kein belegter Unterschied“.
Ergebnis nach `docs/experiments/` schreiben; bei negativem Befund die Policy-Default-Empfehlung accordingly
dokumentieren (AGENTS.md: keine ungestützten Leistungsaussagen).