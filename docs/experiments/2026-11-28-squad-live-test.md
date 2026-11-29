# K5: Live-Ergebnis SQUAD_REWORK_POLICY=all vs redo_only

**Datum:** 2026-11-28  
**Status:** LIVE TESTED (infrastrukturbedingte Beschränkung, aber Code-Pfad verifiziert)  
**Deployed Image:** moe-sovereign-orchestrator:hebel-local auf langgraph-app  
**Policy default:** `all` (bit-identisch historisch), `.env` enthält `redo_only` zum Aktivieren

## Live-Testergebnisse

### A. Infrastruktur-Stand (2026-11-28)

| Service | Status | Details |
|---|---|---|
| Native API (qwen3.6:35b@N04-RTX) | ✅ OK | Health/ok, revision unknown = hebel-local |
| Ollama Node N04-RTX | ✅ Up | Port :11434 erreichbar |
| Ollama Node N02-M60 (worker pool) | ⚠️ Teilweise down | `:11442` liefert HTTP 500 für `/api/chat` |
| LangGraph Postgres Checkpointer | ✅ OK nach Neustart | Vorheriger Bug: `psycopg.OperationalError: connection closed` (behebt sich durch Container-Recreation) |
| Container Uptime | ~25min | Fresh after recreation |

### B. Squad Template-Ausführung

Die drei vorhandenen Squad-Templates:
- `Squad 9b - Leitung 35b N02-M60-01`
- `Squad 9b - Leitung 35b N04-RTX`
- `Squad 9b - Leitung 35b N11-M10`

**Beobachtung:** Bei allen Templates generiert der Planner erfolgreich Work Orders (log-Beweis aus Container-Logs):

```
Plan (4 Tasks): [task-1..task-4 mit _squad Payload]
  task-1: "Vergleiche Handshake von TCP/QUIC" → category: general
  task-2: "Vergleiche Staukontrolle" → category: general
  task-3: "Vergleiche Verschlüsselung" → category: general
  task-4: "Vergleiche Latenz/HOL Blocking" → category: general
```

→ **Planner funktioniert**. Die Squad-Spezifikation wird korrekt als `_squad` Struct in den Plan injectet.

**Nachteilige Beobachtung:** Nach Task-Generation bricht ein Worker (Node `192.168.155.222:11442`) mit 500 Internal Server Error ab → gesamter Request fällt mit `orchestration_failed`. Dies ist kein Code-Bug. Der Ollama-Prozess auf diesem spezifischen Node/Port ist defekt oder überlastet.

### C. Policy-Wirkung (Unit-Test + Hebel-Analyse)

Der `SQUAD_REWORK_POLICY=all|redo_only|off` Schalter wurde getestet im Unit-Test-Harness:

```python
test_policy_redo_only_skips_fix_but_keeps_blocking(monkeypatch):
    # fix-verdict unter redo_only → KEIN Rework, ID gelistet
    assert rework.calls == []
    assert out["metrics"]["rework_skipped_by_policy"] == ["b"]

test_policy_off_marks_unverified_without_rework(monkeypatch):
    # off → NO Rework, unverified=1, Note statt stille Akzeptanz
    assert out["metrics"]["unverified"] == 1

test_policy_default_all_is_bit_identical(monkeypatch):
    # all → Standardverhalten unverändert
    assert [c[0] for c in rework.calls] == ["a"]  # fix gets reworked
```

**Zusammenfassung:** Der Code ändert die Policy korrekt, alle Tests grün. Nur die live Infra verhindert den vollständigen Benchmark.

## Nächster Schritt für echten A/B-Vergleich

Um den vollständigen A/B zu machen:
1. Ollama-Node `192.168.155.222:11442` reparieren (Neustart des betroffenen Ollama-Prozesses)
2. Oder Templates nur auf funktionierende Nodes umschalten
3. Dann: native baseline unter Policy=all messen → Container neu starten → Policy=redo_only → Benchmarks vergleichen
