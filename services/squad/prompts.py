"""Prompt builders for squad mode. Pure string functions, no I/O."""

from __future__ import annotations

from typing import Mapping, Sequence

from services.squad.assemble import looks_german
from services.squad.contracts import SquadTaskSpec, SquadWorkerResult

WORKER_BODY_JUDGE_LIMIT = 6000

PLANNER_SQUAD_ADDENDUM = """

SQUAD MODE (this overrides the MULTI-DISCIPLINARY CO-EVALUATION rule above).
Split the request into up to {max_workers} independent work orders that small worker models execute in parallel.
- Use category "general" for every work order that needs a language model.
- Every work order MUST add these fields:
  "role" (the specialist perspective, e.g. "Network engineer"),
  "focus" (what to concentrate on, one sentence),
  "kb_query" (a short search phrase for the knowledge base),
  "output_format" (exact shape of the answer, e.g. "3 bullet points, German"),
  "acceptance" (1-5 short, checkable criteria a reviewer can verify without solving the task).
- Write every field of every work order in the language of the user's request and name the answer language
  in "output_format" (for example "German, max 5 sentences").
- A worker sees ONLY its own work order. Put every needed fact, constraint, name and interface into "task".
- If the request limits where values may come from (for example "only values from the knowledge base"), repeat that
  limit in every work order that needs such values.
- Workers must not write an introduction or a conclusion. A reviewer assembles the parts.
- Every work order must produce a DELIVERABLE of the final answer (a computed result, a plan step, a program, a
  decision). Never write look-up orders such as "research X" or "find out Y": the worker receives the knowledge
  itself and must APPLY it to the concrete case (inputs, numbers, constraints) named in the order.
- Do not split when the request has only one part. Never create overlapping work orders.
- Use ONLY category "general". Do not create precision_tools or research tasks: the workers have no tools, so a
  work order that needs a calculation states the numbers and lets the worker compute it step by step.
Example:
[{{"id": "a", "task": "Explain how TCP slow start works and name its two phases.", "category": "general", "role": "Network engineer", "focus": "congestion control basics", "kb_query": "TCP slow start congestion avoidance", "output_format": "max 5 sentences", "acceptance": ["names slow start and congestion avoidance", "max 5 sentences"]}},
 {{"id": "b", "task": "Explain how QUIC differs from TCP in connection setup.", "category": "general", "role": "Protocol specialist", "focus": "handshake differences", "kb_query": "QUIC handshake 0-RTT", "output_format": "max 5 sentences", "acceptance": ["mentions handshake round trips", "max 5 sentences"]}}]
"""


def build_worker_system_prompt(spec: SquadTaskSpec) -> str:
    """System prompt of one worker: role, focus, format and the answer protocol."""
    parts = [
        f"You are a {spec.role} working as one member of a team on a larger request.",
        "You receive exactly one work order. Do only that work order, nothing else. Other parts of the "
        "overall request are handled by other team members: never write about their topics.",
    ]
    if spec.focus:
        parts.append(f"Focus: {spec.focus}")
    if spec.output_format:
        parts.append(f"Required output format: {spec.output_format}")
    parts.append(
        "Write the RESULT in the language of the work order; an [ANSWER LANGUAGE] line overrides it. "
        "Never switch language and never mix writing systems."
    )
    parts.append(
        "Do not write an introduction, a conclusion or remarks about the team. "
        "A reviewer assembles all parts afterwards."
    )
    parts.append(
        "The KNOWLEDGE CONTEXT is reference material, not the answer. Interpret it and APPLY it to the concrete "
        "case of the work order: derive the result (calculate with the given numbers, write the requested "
        "program or plan, decide). Never restate, list or explain the context like a tutorial; use only the "
        "parts you need and state the outcome for this case."
    )
    parts.append(
        "Use the KNOWLEDGE CONTEXT of the work order first and cite the [K<n>] ids of the lines you "
        "rely on. Where the context is silent or irrelevant, answer from your own general knowledge "
        "and do not cite. If the work order limits you to the knowledge context, never fill a gap from general "
        "knowledge: say which value is missing. Never invent [K<n>] ids or sources."
    )
    parts.append(
        "Answer in exactly this format:\n"
        "STATUS: done | blocked\n"
        "RESULT:\n"
        "<your result>\n"
        "EVIDENCE:\n"
        "- [K<n>] <short quote from the knowledge context that supports a claim>\n"
        "Answer 'STATUS: blocked' followed by one line with the reason only if the work order itself "
        "cannot be done (for example it needs data that was not given). A missing or irrelevant "
        "knowledge context alone is no reason to block."
    )
    return "\n\n".join(parts)


def build_worker_task_text(spec: SquadTaskSpec, kb_context: str, question: str = "") -> str:
    """User message of one worker: the order, numbered criteria and KB context."""
    criteria = "\n".join(f"{i}. {c}" for i, c in enumerate(spec.acceptance, start=1))
    text = (
        f"[WORK ORDER {spec.id}]\n{spec.task}\n\n"
        f"[ACCEPTANCE CRITERIA - the reviewer checks exactly these]\n{criteria}"
    )
    # Only a language label, never the request text: the request lists the other work orders,
    # and workers that see it write about all of them.
    if looks_german(question):
        text += "\n\n[ANSWER LANGUAGE]\nGerman"
    context = (kb_context or "").strip()
    if context:
        text += f"\n\n[KNOWLEDGE CONTEXT]\n{context}"
    else:
        text += "\n\n[KNOWLEDGE CONTEXT]\n(none retrieved - state in EVIDENCE that nothing was cited)"
    # Small models weigh the user message more than the system prompt, so the rule is repeated here.
    text += (
        "\n\n[REMINDER] Apply the knowledge context to this concrete work order instead of repeating it. "
        "If it does not cover the order, answer from your general knowledge anyway (unless the order limits "
        "you to the context). Write 'STATUS: blocked' only if the work order cannot be done at all."
    )
    return text


def build_judge_prompt(
    question: str,
    specs: Sequence[SquadTaskSpec],
    results: Sequence[SquadWorkerResult],
    precheck_notes: Mapping[str, Sequence[str]],
) -> str:
    """Review-only judge prompt. The judge returns verdicts, never a solution."""
    by_id = {r.task_id: r for r in results}
    blocks: list[str] = []
    for spec in specs:
        res = by_id.get(spec.id)
        criteria = "\n".join(f"  {i}. {c}" for i, c in enumerate(spec.acceptance, start=1))
        if res is None:
            body = "(no result)"
        elif res.status == "blocked":
            body = f"(worker blocked: {res.blocked_reason})"
        else:
            body = res.body[:WORKER_BODY_JUDGE_LIMIT]
        evidence = "\n".join(f"  - {e}" for e in (res.evidence if res else [])) or "  (none)"
        notes = "; ".join(precheck_notes.get(spec.id, ())) or "none"
        blocks.append(
            f"### WORK ORDER {spec.id} (role: {spec.role})\n"
            f"Task: {spec.task}\n"
            f"Acceptance criteria:\n{criteria}\n"
            f"Automatic pre-check findings: {notes}\n"
            f"Worker result:\n{body}\n"
            f"Worker evidence:\n{evidence}"
        )
    ids = ", ".join(spec.id for spec in specs)
    return (
        "You are an acceptance reviewer, not an author.\n"
        "Do not solve the tasks. Do not rewrite or improve results. "
        "Check each worker result only against its numbered acceptance criteria and its evidence, "
        "and check that the result is plausible for the original question.\n\n"
        f"ORIGINAL QUESTION:\n{question}\n\n"
        + "\n\n".join(blocks)
        + "\n\nAnswer with ONE JSON object and nothing else:\n"
        '{"verdicts": [{"id": "<work order id>", "verdict": "ok" | "fix" | "redo", '
        '"failed": [<numbers of violated criteria>], '
        '"reason": "<max 20 words; empty string when the verdict is ok>"}],\n'
        ' "order": [<work order ids in the best reading order>],\n'
        ' "intro": "",\n'
        ' "bridges": {},\n'
        ' "outro": ""}\n'
        f"There must be exactly one verdict for each of: {ids}.\n"
        "Use 'ok' when the criteria are met and the content is plausible. "
        "Use 'fix' for a small defect a worker can repair when told about it. "
        "Use 'redo' when the result is unusable or contradicts the question. "
        "Never put result text of a work order into the JSON. Leave intro, bridges and outro empty "
        "unless a transition is truly needed; they are shown to the end user as part of the answer, "
        "so they must never mention work orders, tasks, workers, reviewing, verdicts or verification."
    )
