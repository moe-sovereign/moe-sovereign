"""Evaluation rules of the OpenCode knowledge-loop benchmark."""
import sys
from pathlib import Path

import yaml

BENCH = Path(__file__).resolve().parent.parent / "benchmarks" / "opencode_knowledge"
sys.path.insert(0, str(BENCH))
import evaluate  # noqa: E402

from services.agent_enrichment import is_informational  # noqa: E402


def _rec(answer="", tools=(), cache="", markers=("Velanit-AB12",)):
    return {"answer": answer, "tool_calls": list(tools), "requests": [{"agent_cache": cache}],
            "markers": list(markers), "error": ""}


def test_markers_survive_typography():
    assert evaluate.found_markers("Das ist **Velanit‑AB12**.", ["velanit-ab12"]) == ["velanit-ab12"]


def test_research_needs_tools_and_all_markers():
    assert evaluate.research_verdict(_rec("Velanit-AB12", tools=[{}])) == "bestanden"
    assert evaluate.research_verdict(_rec("Velanit-AB12")) == "nicht bestanden"


def test_cache_needs_header_and_no_tools():
    assert evaluate.cache_verdict(_rec(cache="hit")) == "bestanden"
    assert evaluate.cache_verdict(_rec(cache="hit", tools=[{}])) == "nicht bestanden"
    assert evaluate.cache_verdict(_rec()) == "nicht bestanden"


def test_recall_only_counts_after_an_ignorant_control():
    assert evaluate.recall_verdict(_rec("Velanit-AB12"), _rec("unbekannt")) == "bestanden"
    assert evaluate.recall_verdict(_rec("Velanit-AB12"), _rec("Velanit-AB12")) == "nicht messbar"
    assert evaluate.recall_verdict(_rec("Velanit-AB12"), None) == "nicht messbar"


def test_persistence_names_the_first_missing_stage():
    assert evaluate.persistence_stage({}) == "kein Writeback"
    assert evaluate.persistence_stage({"cache_entry": True, "confidence": 0.6}) == "keine Judge-Freigabe"
    assert evaluate.persistence_stage({"cache_entry": True, "confidence": 0.9}) == "kein Graph-Ingest"


def test_research_questions_are_cacheable():
    prompts = yaml.safe_load((BENCH / "prompts.yaml").read_text())
    for group in ("research", "paraphrase"):
        for text in prompts[group].values():
            question = text.format(plant="Korvath-AB12", plant2="Zelmora-CD34", repo="ollama/ollama").strip()
            assert is_informational(question), question


def test_recall_rejects_only_reads_outside_the_empty_directory():
    inside = {"status": "completed", "input": {"filePath": "/b/recall/x"}}
    outside = {"status": "completed", "input": {"filePath": "/b/research/x"}}
    for call, expected in ((inside, "bestanden"), (outside, "nicht messbar")):
        rec = {**_rec("Velanit-AB12", tools=[call]), "workdir": "/b/recall"}
        assert evaluate.recall_verdict(rec, _rec("unbekannt")) == expected


def test_a_hedged_refusal_is_not_a_recall():
    rec = _rec("unbekannt. Es gibt einen Eintrag zu Velanit-AB12, den ich nicht prüfen kann.")
    assert evaluate.recall_verdict(rec, _rec("unbekannt")) == "abgerufen, nicht verwendet"
