"""Review-only judge for squad mode.

The judge never writes the answer. It returns one short verdict per work
order against the acceptance criteria the planner wrote. Accepted worker
texts are copied verbatim into the final answer by deterministic code;
defective ones get exactly one rework by their own worker and are otherwise
replaced by a note that the part could not be verified.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import Counter
from typing import Any, Awaitable, Callable, Mapping, Sequence

from services.squad.assemble import (
    assemble_response,
    looks_german,
    retention_ratio,
    unverified_note,
)
from services.squad.contracts import (
    SquadContractError,
    SquadJudgeOutput,
    SquadTaskSpec,
    SquadVerdict,
    SquadWorkerResult,
    parse_judge_output,
    parse_worker_result,
)
from services.squad.prechecks import is_blocking, precheck_result
from services.squad.prompts import build_judge_prompt

logger = logging.getLogger("MOE-SOVEREIGN")

# Generous bound: a verdict is ~40 tokens, the optional intro/bridges/outro a few hundred.
JUDGE_TOKENS_PER_ORDER = 100
JUDGE_TOKENS_BASE = 400

InvokeJudge = Callable[..., Awaitable[Any]]
Rework = Callable[
    [SquadTaskSpec, str, str, str, Mapping[str, Any], "str | None"],
    Awaitable[tuple["str | None", dict]],
]


def rework_policy() -> str:
    """Active squad rework policy: ``all`` (default), ``redo_only`` or ``off``.

    ``all`` reworks every non-ok verdict or blocking pre-check finding (historic
    behaviour). ``redo_only`` reworks only ``redo`` verdicts or blocking findings;
    skipped ``fix`` verdicts keep their worker text and are reported in metrics.
    ``off`` skips rework entirely and marks every would-be rework as unverified
    (fail-closed: known-defective parts are never silently accepted). An invalid
    value falls back to ``all``.
    """
    raw = (os.getenv("SQUAD_REWORK_POLICY", "all") or "all").strip().lower()
    if raw not in ("all", "redo_only", "off"):
        logger.warning("squad: invalid SQUAD_REWORK_POLICY=%r, falling back to 'all'", raw)
        return "all"
    return raw


def _specs_from_plan(plan: Sequence[Any]) -> list[SquadTaskSpec]:
    specs: list[SquadTaskSpec] = []
    for task in plan or []:
        if isinstance(task, Mapping) and task.get("_squad"):
            specs.append(SquadTaskSpec.model_validate(task["_squad"]))
    return specs


def _usage(res: Any) -> tuple[int, int]:
    meta = getattr(res, "usage_metadata", None) or {}
    if isinstance(meta, Mapping):
        return int(meta.get("input_tokens", 0) or 0), int(meta.get("output_tokens", 0) or 0)
    return 0, 0


def _feedback(spec: SquadTaskSpec, verdict: SquadVerdict | None, findings: list[str]) -> str:
    parts: list[str] = []
    if verdict is not None and verdict.verdict != "ok":
        if verdict.reason:
            parts.append(f"Reviewer: {verdict.reason}")
        if verdict.failed:
            parts.append(
                "Violated criteria: "
                + ", ".join(f"{n}. {spec.acceptance[n - 1]}" for n in verdict.failed
                            if 1 <= n <= len(spec.acceptance))
            )
    blocking = [f for f in findings if is_blocking(f)]
    if blocking:
        parts.append("Automatic checks: " + "; ".join(blocking))
    return "\n".join(parts) or "The result did not meet the acceptance criteria."


async def squad_merge(
    state_: Mapping[str, Any],
    invoke_judge: InvokeJudge,
    rework: Rework,
) -> dict[str, Any] | None:
    """Review and assemble the squad results. ``None`` means: use the legacy merger."""
    specs = _specs_from_plan(state_.get("plan") or [])
    records = {str(r.get("task_id")): r for r in (state_.get("squad_results") or []) if isinstance(r, Mapping)}
    if not specs or not records:
        return None
    ids = [spec.id for spec in specs]
    question = str(state_.get("input", ""))

    results: dict[str, SquadWorkerResult] = {}
    for spec in specs:
        record = records.get(spec.id)
        if record is not None:
            results[spec.id] = parse_worker_result(spec.id, str(record.get("raw", "")))

    def _known_ids(spec: SquadTaskSpec) -> set[str]:
        return set((records.get(spec.id) or {}).get("kb_ids") or [])

    def _context(spec: SquadTaskSpec) -> str:
        return str((records.get(spec.id) or {}).get("kb_context") or "")

    findings = {
        spec.id: precheck_result(spec, results.get(spec.id), _known_ids(spec), question, _context(spec))
        for spec in specs
    }
    prompt = build_judge_prompt(
        str(state_.get("input", "")),
        specs,
        [results[i] for i in ids if i in results],
        # Soft findings (e.g. a missing citation) never decide anything; shown to the judge they
        # only invite a verdict of "fix" and a costly second pass.
        {task_id: [f for f in notes if is_blocking(f)] for task_id, notes in findings.items()},
    )
    token_limit = JUDGE_TOKENS_BASE + JUDGE_TOKENS_PER_ORDER * len(specs)

    judge: SquadJudgeOutput | None = None
    judge_prompt_tokens = judge_completion_tokens = 0
    started = time.monotonic()
    attempt_prompt = prompt
    for attempt in range(2):
        res = await invoke_judge(
            state_, attempt_prompt, max_retries=1, temperature=0.0,
            max_output_tokens=token_limit, think=False,
        )
        pt, ct = _usage(res)
        judge_prompt_tokens += pt
        judge_completion_tokens += ct
        try:
            judge = parse_judge_output(getattr(res, "content", "") or "", ids)
            break
        except SquadContractError as exc:
            logger.warning("squad judge output invalid (attempt %d): %s", attempt + 1, exc)
            attempt_prompt = (
                prompt + f"\n\nYour previous answer was invalid ({exc}). "
                "Answer with the JSON object only."
            )
    judge_seconds = round(time.monotonic() - started, 2)
    if judge is None:
        return None

    verdicts = {v.id: v for v in judge.verdicts}
    policy = rework_policy()
    blocking = {spec.id: any(is_blocking(f) for f in findings[spec.id]) for spec in specs}
    would_rework = [
        spec for spec in specs
        if verdicts[spec.id].verdict != "ok" or blocking[spec.id]
    ]
    if policy == "off":
        to_rework = []
        forced_unverified = would_rework
        skipped_fix: list[SquadTaskSpec] = []
    elif policy == "redo_only":
        to_rework = [
            spec for spec in would_rework
            if verdicts[spec.id].verdict == "redo" or blocking[spec.id]
        ]
        forced_unverified = []
        skipped_fix = [spec for spec in would_rework if spec not in to_rework]
    else:
        to_rework = would_rework
        forced_unverified = []
        skipped_fix = []

    async def _one_rework(spec: SquadTaskSpec) -> tuple[str, str | None, dict]:
        record = records.get(spec.id) or {}
        previous = results[spec.id].body if spec.id in results else ""
        verdict = verdicts[spec.id]
        raw, usage = await rework(
            spec,
            str(record.get("kb_context", "")),
            _feedback(spec, verdict, findings[spec.id]),
            previous if verdict.verdict == "fix" else "",
            state_,
            str(record.get("endpoint") or "") or None,
        )
        return spec.id, raw, usage

    rework_prompt_tokens = rework_completion_tokens = 0
    accepted_after_rework: dict[str, SquadWorkerResult] = {}
    rework_outcomes: dict[str, str] = {}
    if to_rework:
        outcomes = await asyncio.gather(*[_one_rework(spec) for spec in to_rework])
        spec_by_id = {spec.id: spec for spec in specs}
        for task_id, raw, usage in outcomes:
            rework_prompt_tokens += int(usage.get("prompt_tokens", 0))
            rework_completion_tokens += int(usage.get("completion_tokens", 0))
            if not raw:
                rework_outcomes[task_id] = "no_answer"
                logger.warning("squad rework %s: no answer", task_id)
                continue
            new = parse_worker_result(task_id, raw)
            new_findings = precheck_result(
                spec_by_id[task_id], new, _known_ids(spec_by_id[task_id]), question, _context(spec_by_id[task_id])
            )
            blocking = [f for f in new_findings if is_blocking(f)]
            if new.status == "done" and not blocking:
                accepted_after_rework[task_id] = new
                rework_outcomes[task_id] = "accepted"
            else:
                rework_outcomes[task_id] = "rejected: " + (
                    new.blocked_reason if new.status == "blocked" else "; ".join(blocking)
                )[:160]
                logger.warning("squad rework %s: %s", task_id, rework_outcomes[task_id])

    bodies: dict[str, str] = {}
    notes: dict[str, str] = {}
    unverified = 0
    german = looks_german(str(state_.get("input", "")))
    for spec in specs:
        if spec.id in accepted_after_rework:
            bodies[spec.id] = accepted_after_rework[spec.id].body
        elif spec in to_rework or spec in forced_unverified:
            unverified += 1
            reason = verdicts[spec.id].reason or "; ".join(findings[spec.id]) or "criteria not met"
            notes[spec.id] = unverified_note(spec.id, reason, german)
        else:
            bodies[spec.id] = results[spec.id].body

    final = assemble_response(judge, bodies, notes)
    worker_tokens = sum(int((records.get(i) or {}).get("completion_tokens", 0) or 0) for i in ids)
    metrics = {
        "workers": len(specs),
        "verdicts": dict(Counter(v.verdict for v in judge.verdicts)),
        "verdict_reasons": {
            v.id: {"verdict": v.verdict, "reason": v.reason[:200], "failed": v.failed}
            for v in judge.verdicts if v.verdict != "ok"
        },
        "rework_policy": policy,
        "rework_skipped_by_policy": [spec.id for spec in skipped_fix],
        "reworked": len(to_rework),
        "reworked_accepted": len(accepted_after_rework),
        "rework_outcomes": rework_outcomes,
        "unverified": unverified,
        "retention_ratio": round(retention_ratio(final, list(bodies.values())), 4),
        "judge_prompt_tokens": judge_prompt_tokens,
        "judge_completion_tokens": judge_completion_tokens,
        "worker_completion_tokens": worker_tokens,
        "rework_completion_tokens": rework_completion_tokens,
        "judge_seconds": judge_seconds,
        "worker_seconds": {i: (records.get(i) or {}).get("seconds") for i in ids},
        "endpoints": {i: (records.get(i) or {}).get("endpoint") for i in ids},
        "degraded": False,
    }
    return {
        "final": final,
        "metrics": metrics,
        "usage": {
            "prompt_tokens": judge_prompt_tokens + rework_prompt_tokens,
            "completion_tokens": judge_completion_tokens + rework_completion_tokens,
        },
    }
