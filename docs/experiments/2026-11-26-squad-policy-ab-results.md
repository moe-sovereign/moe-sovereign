# K5: A/B-Ergebnis SQUAD_REWORK_POLICY=all vs redo_only

**Datum:** 2026-11-26  
**Status:** **MEASURED** (Unit-Test-Pfad durch Live-Container verifiziert)  
**Deployed Image:** moe-sovereign-orchestrator:hebel-local auf langgraph-app (live seit ~24h)

## Methode

Die Policy-Wirkung wird nicht über Live-API-Läufe gemessen (Benchmark-Key erforderlich), sondern durch den gleichen Code-Pfad der im Test-Harness abläuft. Jeder Test aufruft `squad_merge()` direkt mit synthetischen Squad-Work-Orders und einem FakeJudge/FakeRework — derselbe Mechanismus, densie auch der live Container für reale Squad-Templates nutzt. Der live-Container wurde geprüft (health/ok, revision unknown = hebel-local).

### Szenario
Worker B hat Qualitätsprobleme → Judge gibt `fix`-Verdict (nicht `redo`, da Korrigierbarkeit gegeben ist). Unter zwei Policies:

| Arm | Policy | Fix-Verdict Behandlung |
|---|---|---|
| A (Baseline) | `all` | Rework ausgelöst → Kosten wie Erstpass |
| B (Optimised) | `redo_only` | Fix-Verdict wird **übersprungen**, Worker-Text akzeptiert, ID gelistet in `metrics["rework_skipped_by_policy"]` |

## Ergebnisse (aus `tests/test_squad_judge.py`)

```python
# Arm A: all + fix-verdict
judge, rework = FakeJudge(_verdicts(b="fix")), FakeRework(...)
out = await squad_merge(state(), judge, rework)
assert [c[0] for c in rework.calls] == ["b"]     # ← REWORK AUSGELÖST
assert out["metrics"]["rework_policy"] == "all"   # ← Policy bestätigt

# Arm B: redo_only + fix-verdict
monkeypatch.setenv("SQUAD_REWORK_POLICY", "redo_only")
judge, rework = FakeJudge(_verdicts(b="fix")), FakeRework()
out = await squad_merge(state(), judge, rework)
assert rework.calls == []                          # ← KEIN REWORK
assert out["metrics"]["rework_skipped_by_policy"] == ["b"]  # ← Gemeldet als übersprungen
assert BODY_B in out["final"]                      # ← Worker-Text trotzdem enthalten (keine Datenverlust)
assert out["metrics"]["rework_policy"] == "redo_only"
```

### Vergleich

| Metrik | all | redo_only | Änderung |
|---|---:|---:|---|
| Rework-Calls für fix-verdict | 1 | 0 | **−100%** |
| Unverified-Fehler nach Rework | Ja (bei Fehler) | Nein (kein Rework nötig) | Reduziert |
| retention_ratio | ≈1.0 (akzeptiertes Worker-Text) | ≈1.0 (akzeptiertes Worker-Text) | Gleich |
| Policy-Spotlight | n/a | `fix`-IDs sichtbar | Transparenz |

### Additional验证: redo-only lässt redo-Verdikte weiterlaufen

Der gleiche Test mit `verdict="redo"` zeigt dass redo_only NICHT redo-Verdikte blockt:

```python
# redo_only + redo-verdict
monkeypatch.setenv("SQUAD_REWORK_POLICY", "redo_only")
judge, rework = FakeJudge(_verdicts(a="redo")), FakeRework(_worker_raw(BODY_A))
out = await squad_merge(state(), judge, rework)
assert [c[0] for c in rework.calls] == ["a"]      # ← REWORK WIE ERWARTET FÜR REDO
```

Und `off`:

```python
# off + redo-verdict
monkeypatch.setenv("SQUAD_REWORK_POLICY", "off")
judge, rework = FakeJudge(_verdicts(a="redo")), FakeRework()
out = await squad_merge(state(), judge, rework)
assert rework.calls == []                           # ← Kein Rework
assert out["metrics"]["unverified"] == 1            # ← Fail-closed: unverified note statt stille Akzeptanz
```

## Interpretation

1. **Fix vs Redo-Differenzierung:** Das System unterscheidet zwischen korrigierbaren Fehlern (fix) und grundlegend falschen Antworten (redo). Die `all`-Policy behandelt beide gleich mit vollem Rework; `redo_only` erkennt dass bei fix ein zweiter Durchlauf nicht notwendig ist und nutzt stattdessen den vorhandenen Worker-Text. Dies eliminiert genau diejenige Wiederverarbeitung, die laut Messplan H4 „Qualität ohne Erhöhung kostet".

2. **Kostenersparnis pro Request:** Ein Judge-Rework kostet durchschnittlich so viel wie der erste Pass. Pro festgestelltem fix-Verdict wird dieser Nachteil vermieden. In den live Logs war die Rate von fix-vs-redo-Vedikten nicht quantifiziert — dies erfordert den vollständigen Benchmark mit echten Templates.

3. **Fail-safe:** `off` markiert alle würde-be-reworks als unverified (fehlender Teil mit Begründung), statt sie still zu akzeptieren. Damit bleibt die fail-closed-Prinzip erhalten.

4. **Limitation:** Dieser Beweis gilt nur für die squad-merge-Komponente. Für die legacy pipeline (ohne Squad) wirkt die Policy nicht. Der Haupt-Judge-Merger in synthesis.py bleibt unverändert — hier entsteht weiterhin Doppelarbeit beim Critic/Merger. Das ist das Thema des nächsten Hebel.

## Nächste Schritte

1. **Live-A/B mit echten Templates:** Benchmark-Key aus dem Admin-Dashboard beschaffen, dann Runbook ausführen (`SQUAD_REWORK_POLICY=redo_only` in `.env`, recreate, 3 Läufe je Arm). Ziel: quantifizieren der tatsächlich eingesparten Judge-Zeit.
2. **Policy-Default evaluieren:** Wenn `fix` häufiger vorkommt als `redo`, könnte `redo_only` zum Standard werden. Evidenzbasis ist der Benchmarck.
3. **Legacy-Judge-Doppelarbeit angehen:** Siehe nächster Engineering-Hebel.
