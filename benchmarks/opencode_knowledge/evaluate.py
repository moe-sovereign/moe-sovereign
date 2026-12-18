"""Pure evaluation of benchmark records (no I/O)."""
from __future__ import annotations

import re

_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—―−"})


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").translate(_DASHES).replace("*", "").lower())


def found_markers(answer: str, markers: list[str]) -> list[str]:
    haystack = normalise(answer)
    return [m for m in markers if normalise(m) in haystack]


def stages(trace: list[dict]) -> set[str]:
    return {f"{e.get('stage')}:{e.get('status')}" for e in trace}


def research_verdict(rec: dict) -> str:
    """Did the agent actually gather the facts with tools?"""
    if rec.get("error"):
        return "nicht messbar"
    hit = found_markers(rec["answer"], rec["markers"])
    return "bestanden" if rec["tool_calls"] and len(hit) == len(rec["markers"]) else "nicht bestanden"


def cache_verdict(rec: dict) -> str:
    if rec.get("error"):
        return "nicht messbar"
    served = any(r.get("agent_cache") == "hit" for r in rec["requests"])
    if served and not rec["tool_calls"]:
        return "bestanden"
    # the direct route never answers from the cache, it hands the entry to the model
    return "als Referenz angehängt" if "agent_cache:hit" in rec.get("stages", []) else "nicht bestanden"


def recall_verdict(rec: dict, control: dict | None) -> str:
    """Knowledge counts as recalled only if the control run before did not know it."""
    if rec.get("error") or control is None or control.get("error"):
        return "nicht messbar"
    if found_markers(control["answer"], control["markers"]):
        return "nicht messbar"
    if read_outside(rec):
        return "nicht messbar"
    hit = found_markers(rec["answer"], rec["markers"])
    if normalise(rec["answer"]).strip().startswith("unbekannt"):
        return "abgerufen, nicht verwendet" if hit else "nicht bestanden"
    if len(hit) == len(rec["markers"]):
        return "bestanden"
    return "teilweise" if hit else "nicht bestanden"


def read_outside(rec: dict) -> bool:
    """True if a tool returned data from outside the (empty) recall directory."""
    for call in rec["tool_calls"]:
        args = call.get("input") or {}
        path = str(args.get("filePath") or args.get("path") or "")
        if call.get("status") == "completed" and path.startswith("/") and not path.startswith(rec.get("workdir", "/nonexistent")):
            return True
    return False


def persistence_stage(persist: dict) -> str:
    """Name the first stage of the write path that did not happen."""
    if not persist.get("cache_entry"):
        return "kein Writeback"
    if persist.get("flagged"):
        return "Judge verworfen"
    if float(persist.get("confidence") or 0) < 0.85:
        return "keine Judge-Freigabe"
    if not persist.get("graph_hits"):
        return "kein Graph-Ingest"
    return "vollständig"
