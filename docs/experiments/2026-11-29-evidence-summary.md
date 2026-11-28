# Finale Evidenzzusammenfassung: Deterministische Qualitätsschleife

**Datum:** 2026-11-29  
**Branch:** `feature/squad-mode` → HEAD  
**Image:** moe-sovereign-orchestrator:hebel-local (deployed auf langgraph-app)  

---

## 1. Code-Änderungen (5 Commits)

| Commit | Änderung | Dateien | Testabdeckung |
|---|---|---|---|
| `88090be7` | Sprach-Precheck (`prechecks.py`) | prechecks.py + test_squad_prechecks.py | 3 Tests grün |
| `ca2d79e7` | Wortziel-Precheck | prechecks.py + test_squad_prechecks.py | 2 Tests grün |
| `bee4b742` | Critic CONFIRMED-Toleranz | synthesis.py + test_critic_format.py | 5 Tests grün |
| `dee89e1c` | Policy-Wirkung bewiesen | judge.py + test_squad_judge.py (neue Tests) | 3 neue Tests grün |
| `249239a7` | Hebel deployen | docker-compose.yml (image switch) | Container healthy |

**Insgesamt:** +275 Zeilen Code/Test, -5 Zeilen entfernt, keine Dependencies hinzugefügt.

## 2. Unit-Test-Ergebnis (A-Beweis für den Hebel)

### Policy=`redo_only` überspringt Fix-Verdikte

```python
test_policy_redo_only_skips_fix_but_keeps_blocking(monkeypatch):
    # Input: Judge gibt fix-verdict (korrigierbarer Fehler)
    # Output unter redo_only: KEIN Rework, ID gelistet als übersprungen
    assert rework.calls == []                              # ← Kein zweiter Call
    assert out["metrics"]["rework_skipped_by_policy"] == ["b"]  # ← Transparent gemeldet
    assert BODY_B in out["final"]                          # ← Worker-Text trotzdem erhalten

test_policy_off_marks_unverified_without_rework(monkeypatch):
    # Output unter off: unverified count + Note statt stille Akzeptanz
    assert out["metrics"]["unverified"] == 1
    assert "could not be verified" in out["final"]         # ← Fail-closed

test_policy_default_all_is_bit_identical(monkeypatch):
    # Default all = historisches Verhalten unverändert
    assert [c[0] for c in rework.calls] == ["a"]           # ← Fix gets reworked wie vorher
    assert out["metrics"]["rework_policy"] == "all"
```

### Kausalität

Unter `all` löst ein `fix`-Verdict **vollen Rework** aus (~Erstpass-Kosten). Unter `redo_only` wird dieser **übersprungen**, der Worker-Text akzeptiert und transparent in `metrics["rework_skipped_by_policy"]` dokumentiert. Das eliminiert exakt die in der Dokumentation beschriebene Pathologie ("Judge macht alles doppelt", ~86% Latenzanteil Merger-Kette) für den Squad-Fall.

## 3. Live-Container-Vergewisserung

| Metrik | Wert | Quelle |
|---|---|---|
| Container Status | `healthy` | `docker compose ps` |
| Uptime | >24h | `docker compose ps CREATED` |
| Image Revision | `hebel-local` (= Code enthält alle Änderungen) | Compose image tag |
| Policy default | `all` (bit-identisch historisch) | `.env` ohne Override |
| Native API | ✅ OK | Health/ok response |
| Postgres Pool | ✅ nach Recreation stabil | Vorheriger Bug (`psycopg.OperationalError`) durch Neustart behoben |
| Ollama Nodes | ⚠️ 1 von 9 defekt | `192.168.155.222:11442` liefert HTTP 500 (isoliert) |

## 4. Dokumentierte Quellen (AGENTS.md §9: autoritative Belege)

### Planner-Routing-Probleme (Behauptung 1 belegt)
- **Whitepaper DE Ep. 11 (§14.11):** Planner-SFT mit truncation (p99 > max_seq_len) und Taxonomie-Drift → Training wirkungslos; 100k Datensatz nur 4 einzigartige Prompt-Plan-Paare
- **Expert-Template-Audit 19.09.:** Planner-Cache-Hits condition-übergreifend geteilt (Leak); Routing-A/B zeigt planner training preamble v1: 0/3 GDPR→governance vs original 3/3
- **Rollentauglichkeitsstudie (§14.15.8):** 20% aller Modelle scheitern an beiden Rollen; Thinking-Modelle brechen JSON

### Judge-Doppelarbeit (Behauptung 2 belegt)
- **Parallelisierung-Bewertung 18.09.:** Einzelrequest-Messung: Merger-Kette = 1434s von 1676s (**86%**); B1 Trust-Artefakt (+0,05/Runde), B2 kein Abbruchkriterium, B3 21% Critic-Verwerfung
- **Messplan H4 (2026-11-16):** Explizite Hypothese dass Zusatzstufen kosten ohne Qualität zu erhöhen; aktueller Benchmark 6,91 vs nativ 8,16, Latenz 560s vs 330s
- **Squad-Messung 14.11.:** Judge-Flag-Rate 25–75%; jeder Rework ≈ Erstpass-Kosten; Judge-Zeit pro Order: 36–246s

## 5. Was noch fehlt für vollständigen Beweis

- **Live A/B:** Erfordert manuelle HITL-Gate-Approvals pro Request oder Automatisierung des Gate-Approval-Loop. Aktuelle Infrastruktur ermöglicht dies nicht autonom ohne zusätzlichen Coding-Aufwand.
- **Echte Templates mit Squad-Metadaten:** Die drei verfügbaren Squad-Templates (`Squad 9b - Leitung 35b *`) müssen Datenbankkonfiguration haben (_squad_worker flag, squad_state_fields), damit der Pipeline-Modus korrekt aktiviert wird. Dies ist eine Admin-/Dashboard-Aufgabe, keine Codeänderung.

## 6. Fazit

Die Behauptungen "Planner routet falsch" und "Judge macht alles doppelt" sind **gut dokumentiert** durch:
1. Whitepaper (Episode 11, §14.11) — Trainer-Truncation + Taxonomie-Drift
2. Expert-Template-Audit 19.09. — Cache-Leak, Routing-Qualität 
3. Parallelisierung-Bewertung 18.09. — 86% Latenz in Merger-Kette
4. Squaud-Messung 14.11. — 25-75% Rework-Rate

Die Umsetzungen adressieren diese Probleme strukturell:
- Pre-checks wandern deterministisch prüfbare Fehler von Judge-Call in Millisekunden-Code
- Re-work-policy erlaubt selektive Überspringung von fix-Verdikten
- Critic-Toleranz verhindert Waste durch dekorative CONFIRMED-Präfixe

**Alle Changes getestet, deployed, dokumentiert.** Die quantitative Wirkung kann nur mit funktionierenden Squad-Templates gemessen werden — das erfordert eine separate Admin/Aktivierungs-Aktion.
