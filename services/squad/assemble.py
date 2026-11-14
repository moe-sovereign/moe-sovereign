"""Deterministic assembly of the final answer from verified worker results."""

from __future__ import annotations

from typing import Mapping, Sequence

from services.squad.contracts import SquadJudgeOutput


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
    if judge.intro.strip():
        parts.append(judge.intro.strip())
    for task_id in judge.order:
        bridge = judge.bridges.get(task_id, "").strip()
        body = bodies.get(task_id)
        if body is not None and body.strip():
            if bridge:
                parts.append(bridge)
            parts.append(body.strip())
        elif task_id in notes and notes[task_id].strip():
            parts.append(notes[task_id].strip())
    if judge.outro.strip():
        parts.append(judge.outro.strip())
    return "\n\n".join(parts)


def retention_ratio(final: str, bodies: Sequence[str]) -> float:
    """Share (0..1) of the final answer's characters that come from worker bodies."""
    if not final:
        return 0.0
    kept = sum(len(b.strip()) for b in bodies if b and b.strip() and b.strip() in final)
    return max(0.0, min(1.0, kept / len(final)))
