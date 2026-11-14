"""Deterministic assembly of the final answer from verified worker results."""

from __future__ import annotations

import re
from typing import Mapping, Sequence

from services.squad.contracts import SquadJudgeOutput

# The judge's intro, bridges and outro are shown to the end user. Text that talks about the
# internal process (work orders, workers, verdicts, review) is dropped instead of shown.
_META_RE = re.compile(
    r"\b(work[- ]?orders?|tasks?[- ]?\d+|workers?|verdicts?|acceptance|criteria|review(?:ed|ing)?|"
    r"redo|verif(?:y|ied|ication)|arbeitsauftr\w+|aufgabe\s+\d+|urteil\w*|prüf\w+)\b",
    re.I,
)
_GERMAN_RE = re.compile(
    r"\b(und|der|die|das|ist|nicht|wie|was|bitte|erkläre\w*|vergleiche\w*|welche\w*|für|mit|"
    r"auf|von|zu|ein|eine|im|auch|oder|sind|kann|wird)\b|[äöüß]",
    re.I,
)


def user_facing(text: str) -> str:
    """Return ``text`` unless it talks about the internal review process."""
    cleaned = (text or "").strip()
    return "" if not cleaned or _META_RE.search(cleaned) else cleaned


def looks_german(text: str) -> bool:
    return len(_GERMAN_RE.findall(text or "")) >= 2


def unverified_note(task_id: str, reason: str, german: bool) -> str:
    detail = f" {reason.strip()}" if reason.strip() else ""
    if german:
        return f"Dieser Teil konnte nicht verifiziert werden ({task_id}):{detail}"
    return f"This part could not be verified ({task_id}):{detail}"


def assemble_response(
    judge: SquadJudgeOutput,
    bodies: Mapping[str, str],
    notes: Mapping[str, str],
) -> str:
    """Compose the answer. Worker bodies are copied verbatim, never regenerated.

    ``bodies`` holds accepted worker texts; ``notes`` holds a replacement line
    for a work order whose result could not be verified.
    """
    parts: list[str] = []
    intro = user_facing(judge.intro)
    if intro:
        parts.append(intro)
    for task_id in judge.order:
        bridge = user_facing(judge.bridges.get(task_id, ""))
        body = bodies.get(task_id)
        if body is not None and body.strip():
            if bridge:
                parts.append(bridge)
            parts.append(body.strip())
        elif task_id in notes and notes[task_id].strip():
            parts.append(notes[task_id].strip())
    outro = user_facing(judge.outro)
    if outro:
        parts.append(outro)
    return "\n\n".join(parts)


def retention_ratio(final: str, bodies: Sequence[str]) -> float:
    """Share (0..1) of the final answer's characters that come from worker bodies."""
    if not final:
        return 0.0
    kept = sum(len(b.strip()) for b in bodies if b and b.strip() and b.strip() in final)
    return max(0.0, min(1.0, kept / len(final)))
