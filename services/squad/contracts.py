"""Squad-mode contracts: work orders, worker results and judge verdicts.

Squad mode splits a request into small, self-contained work orders that a
large planner model writes and many small worker models execute in parallel.
The judge then only *reviews* each result against the acceptance criteria of
its work order; it never rewrites a worker result. All model output that
crosses these boundaries is parsed and validated here before use.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

logger = logging.getLogger("MOE-SOVEREIGN")

SQUAD_CATEGORY = "general"
DEFAULT_ROLE = "Subject-matter specialist"
DEFAULT_ACCEPTANCE = "Answers the assigned task completely and only that task."
MAX_ACCEPTANCE = 5
MAX_CRITERION_CHARS = 200
VERDICT_REASON_MAX = 300
JUDGE_TEXT_MAX = 600


class SquadContractError(ValueError):
    """Raised when planner/worker/judge output violates the squad contract."""


class SquadTaskSpec(BaseModel):
    """One self-contained work order for a single worker."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    task: str = Field(min_length=1)
    role: str = Field(default=DEFAULT_ROLE, min_length=1, max_length=200)
    focus: str = Field(default="", max_length=600)
    kb_query: str = Field(default="", max_length=600)
    output_format: str = Field(default="", max_length=400)
    acceptance: list[str] = Field(min_length=1, max_length=MAX_ACCEPTANCE)
    depends_on: list[str] = Field(default_factory=list)

    @field_validator("acceptance")
    @classmethod
    def _criteria_bounded(cls, value: list[str]) -> list[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            raise ValueError("acceptance must contain at least one criterion")
        for item in cleaned:
            if len(item) > MAX_CRITERION_CHARS:
                raise ValueError(
                    f"acceptance criterion longer than {MAX_CRITERION_CHARS} chars"
                )
        return cleaned


class SquadWorkerResult(BaseModel):
    """Parsed answer of one worker."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    status: Literal["done", "blocked"] = "done"
    body: str = ""
    evidence: list[str] = Field(default_factory=list)
    blocked_reason: str = ""


class SquadVerdict(BaseModel):
    """Judge verdict for exactly one work order."""

    model_config = ConfigDict(extra="forbid")

    id: str
    verdict: Literal["ok", "fix", "redo"]
    failed: list[int] = Field(default_factory=list)
    reason: str = Field(default="", max_length=VERDICT_REASON_MAX)


class SquadJudgeOutput(BaseModel):
    """Structured judge output. It deliberately has no field for a full answer."""

    model_config = ConfigDict(extra="forbid")

    verdicts: list[SquadVerdict]
    order: list[str] = Field(default_factory=list)
    intro: str = Field(default="", max_length=JUDGE_TEXT_MAX)
    bridges: dict[str, str] = Field(default_factory=dict)
    outro: str = Field(default="", max_length=JUDGE_TEXT_MAX)


# ── Planner side ──────────────────────────────────────────────────────────────

def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


TOOL_CATEGORIES = frozenset({"precision_tools", "research"})
_TOOL_TASK_FIELDS = ("mcp_tool", "mcp_args", "tool", "tool_args", "arguments")


def demote_tool_tasks(tasks: list[dict]) -> tuple[list[dict], list[dict]]:
    """Turn tool tasks into ``general`` work orders (squad workers have no tools).

    The planner's base rules route numbers to ``precision_tools`` even when the squad
    addendum says otherwise, and such a task without a concrete ``mcp_tool`` makes the
    whole plan invalid. The task text is kept, so the worker computes it. Returns
    ``(tasks, events)``.
    """
    events: list[dict] = []
    out: list[dict] = []
    for index, task in enumerate(tasks):
        if isinstance(task, dict) and task.get("category") in TOOL_CATEGORIES:
            fixed = {k: v for k, v in task.items() if k not in _TOOL_TASK_FIELDS}
            fixed["category"] = SQUAD_CATEGORY
            events.append({
                "event": "squad_tool_task_demoted",
                "task_id": str(task.get("id") or f"task{index}"),
                "from": task.get("category"),
            })
            out.append(fixed)
        else:
            out.append(task)
    return out, events


def apply_squad_plan_contract(
    tasks: list[dict],
    input_query: str,
    max_workers: int,
) -> tuple[list[dict], list[dict]]:
    """Attach a validated ``_squad`` work order to every ``general`` task.

    Tasks of any other category (precision_tools, research, ...) are left
    untouched. Missing fields get safe defaults; surplus work orders beyond
    ``max_workers`` are dropped and reported. Returns ``(tasks, events)``.
    """
    events: list[dict] = []
    out: list[dict] = []
    kept = 0
    for index, task in enumerate(tasks):
        if not isinstance(task, dict) or task.get("category") != SQUAD_CATEGORY:
            out.append(task)
            continue
        task_id = str(task.get("id") or f"task{index}")
        if kept >= max(int(max_workers), 1):
            events.append(
                {"event": "squad_task_dropped", "task_id": task_id, "reason": "over_max_workers"}
            )
            continue
        task_text = str(task.get("task") or input_query).strip() or input_query
        acceptance = [
            c[:MAX_CRITERION_CHARS] for c in _as_str_list(task.get("acceptance"))
        ][:MAX_ACCEPTANCE] or [DEFAULT_ACCEPTANCE]
        raw_spec = {
            "id": task_id,
            "task": task_text,
            "role": str(task.get("role") or "").strip() or DEFAULT_ROLE,
            "focus": str(task.get("focus") or "").strip(),
            "kb_query": str(task.get("kb_query") or "").strip() or task_text[:600],
            "output_format": str(task.get("output_format") or "").strip(),
            "acceptance": acceptance,
            "depends_on": _as_str_list(task.get("depends_on")),
        }
        try:
            spec = SquadTaskSpec.model_validate(raw_spec)
        except ValidationError as exc:
            events.append(
                {"event": "squad_task_invalid", "task_id": task_id, "error": str(exc)[:200]}
            )
            raw_spec["role"] = DEFAULT_ROLE
            raw_spec["focus"] = raw_spec["focus"][:600]
            raw_spec["kb_query"] = task_text[:600]
            raw_spec["output_format"] = raw_spec["output_format"][:400]
            raw_spec["acceptance"] = [DEFAULT_ACCEPTANCE]
            spec = SquadTaskSpec.model_validate(raw_spec)
        patched = dict(task)
        patched["id"] = task_id
        patched["_squad"] = spec.model_dump()
        out.append(patched)
        kept += 1
    return out, events


# ── Worker side ───────────────────────────────────────────────────────────────

_HEADER_RE = re.compile(r"^\s*\[[^\]]+\]:\s*", re.S)
_ERROR_RE = re.compile(r"^\s*\[[^\]]*\bERROR\]:\s*(.*)", re.S)
_STATUS_RE = re.compile(r"^\s*STATUS:\s*(done|blocked)\b[^\n]*\n?", re.I | re.M)
_RESULT_RE = re.compile(r"^\s*RESULT:\s*\n?", re.I | re.M)
_EVIDENCE_RE = re.compile(r"^\s*EVIDENCE:\s*\n?", re.I | re.M)
_CONF_LINE_RE = re.compile(r"^\s*(CONFIDENCE|GAPS?|DETAILS):.*$", re.I | re.M)
EVIDENCE_ID_RE = re.compile(r"\[(K\d+)\]")


def parse_worker_result(task_id: str, raw: str) -> SquadWorkerResult:
    """Parse the worker answer format (STATUS / RESULT / EVIDENCE).

    A missing ``STATUS`` line is treated as ``done`` with the whole text as the
    body, so a worker that ignores the format still produces a usable result.
    """
    m_err = _ERROR_RE.match(raw or "")
    if m_err:
        return SquadWorkerResult(
            task_id=task_id,
            status="blocked",
            blocked_reason=f"worker error: {m_err.group(1).strip()[:250]}",
        )
    text = _HEADER_RE.sub("", raw or "", count=1).strip()
    status = "done"
    m_status = _STATUS_RE.search(text)
    if m_status:
        status = m_status.group(1).lower()
        text = (text[: m_status.start()] + text[m_status.end():]).strip()
    evidence: list[str] = []
    m_ev = _EVIDENCE_RE.search(text)
    if m_ev:
        ev_block = text[m_ev.end():]
        text = text[: m_ev.start()].strip()
        evidence = [
            line.strip().lstrip("-* ").strip()
            for line in ev_block.splitlines()
            if line.strip().lstrip("-* ").strip()
        ]
    m_res = _RESULT_RE.search(text)
    if m_res:
        text = text[m_res.end():].strip()
    body = text.strip()
    if status == "blocked":
        return SquadWorkerResult(
            task_id=task_id,
            status="blocked",
            body="",
            evidence=evidence,
            blocked_reason=(body or "no reason given")[:300],
        )
    return SquadWorkerResult(task_id=task_id, status="done", body=body, evidence=evidence)


# ── Judge side ────────────────────────────────────────────────────────────────

def _load_json_object(raw: str) -> dict:
    from parsing import _extract_json

    data = _extract_json(raw or "")
    if not isinstance(data, dict):
        raise SquadContractError("judge output contains no JSON object")
    return data


def parse_judge_output(raw: str, task_ids: list[str]) -> SquadJudgeOutput:
    """Validate the judge output against the known work-order ids.

    Raises ``SquadContractError`` when JSON is missing, a verdict is missing
    for a work order, or an unknown id appears. ``order`` is filtered to known
    ids and completed in plan order.
    """
    data = _load_json_object(raw)
    try:
        parsed = SquadJudgeOutput.model_validate(data)
    except ValidationError as exc:
        raise SquadContractError(f"judge output violates schema: {str(exc)[:300]}") from exc
    known = list(task_ids)
    seen = {v.id for v in parsed.verdicts}
    unknown = sorted(seen - set(known))
    if unknown:
        raise SquadContractError(f"verdict for unknown task id(s): {', '.join(unknown)}")
    missing = [tid for tid in known if tid not in seen]
    if missing:
        raise SquadContractError(f"missing verdict for task id(s): {', '.join(missing)}")
    order = [tid for tid in parsed.order if tid in set(known)]
    order = list(dict.fromkeys(order))
    order += [tid for tid in known if tid not in order]
    parsed.order = order
    parsed.bridges = {k: v for k, v in parsed.bridges.items() if k in set(known)}
    return parsed
