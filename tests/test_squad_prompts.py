from services.squad.contracts import SquadTaskSpec, SquadWorkerResult
from services.squad.prompts import (
    PLANNER_SQUAD_ADDENDUM,
    build_judge_prompt,
    build_worker_system_prompt,
    build_worker_task_text,
)


def _spec(task_id: str = "a") -> SquadTaskSpec:
    return SquadTaskSpec(
        id=task_id,
        task="Explain TCP slow start.",
        role="Network engineer",
        focus="congestion control",
        output_format="max 5 sentences",
        acceptance=["names slow start", "max 5 sentences"],
    )


def test_addendum_formats_with_max_workers():
    text = PLANNER_SQUAD_ADDENDUM.format(max_workers=8)
    assert "up to 8 independent work orders" in text
    assert '"acceptance"' in text


def test_worker_prompt_carries_role_format_and_protocol():
    prompt = build_worker_system_prompt(_spec())
    assert "Network engineer" in prompt
    assert "max 5 sentences" in prompt
    assert "STATUS: done | blocked" in prompt
    assert "EVIDENCE:" in prompt
    assert "own general knowledge" in prompt  # missing context must not force a block
    assert "only if the work order itself cannot be done" in prompt


def test_worker_task_text_lists_every_criterion_and_context():
    text = build_worker_task_text(_spec(), "[K1] slow start doubles the window")
    assert "1. names slow start" in text
    assert "2. max 5 sentences" in text
    assert "[K1] slow start doubles the window" in text


def test_worker_task_text_without_context_says_so():
    assert "none retrieved" in build_worker_task_text(_spec(), "")


def test_judge_prompt_is_review_only():
    spec = _spec()
    result = SquadWorkerResult(task_id="a", body="Slow start doubles cwnd.", evidence=["[K1] x"])
    prompt = build_judge_prompt("How does TCP work?", [spec], [result], {"a": ["no evidence"]})
    assert "Do not solve the tasks" in prompt
    assert "Do not rewrite" in prompt
    assert "names slow start" in prompt
    assert "no evidence" in prompt
    assert "Synthesize" not in prompt
    assert "complete answer" not in prompt


def test_judge_prompt_truncates_long_bodies():
    spec = _spec()
    result = SquadWorkerResult(task_id="a", body="x" * 20000)
    prompt = build_judge_prompt("q", [spec], [result], {})
    assert prompt.count("x") <= 6000 + 50


def test_judge_prompt_marks_blocked_and_missing_workers():
    specs = [_spec("a"), _spec("b")]
    blocked = SquadWorkerResult(task_id="a", status="blocked", blocked_reason="no schema")
    prompt = build_judge_prompt("q", specs, [blocked], {})
    assert "worker blocked: no schema" in prompt
    assert "(no result)" in prompt


def test_judge_prompt_keeps_internal_process_out_of_the_user_visible_texts():
    spec = _spec()
    result = SquadWorkerResult(task_id="a", body="Slow start doubles cwnd.")
    prompt = build_judge_prompt("q", [spec], [result], {})
    assert "empty string when the verdict is ok" in prompt
    assert '"intro": ""' in prompt
    assert "never mention work orders" in prompt


def test_worker_prompt_demands_the_language_of_the_work_order():
    prompt = build_worker_system_prompt(_spec())
    assert "language of the work order" in prompt
    assert "never mix writing systems" in prompt


def test_worker_task_text_repeats_the_no_block_rule_for_small_models():
    for context in ("", "[K1] unrelated fact"):
        text = build_worker_task_text(_spec(), context)
        assert text.rstrip().endswith("only if the work order cannot be done at all.")
        assert "answer from your general knowledge anyway" in text


def test_worker_text_names_the_language_but_never_quotes_the_request():
    question = "Erkläre bitte in acht Abschnitten, wie Scheduling funktioniert: (1) Prozesse, (2) FIFO."
    text = build_worker_task_text(_spec(), "", question)
    assert "[ANSWER LANGUAGE]\nGerman" in text
    assert "acht Abschnitten" not in text and "(2) FIFO" not in text  # other work orders must stay hidden
    assert "[ANSWER LANGUAGE]" not in build_worker_task_text(_spec(), "", "Explain how scheduling works.")
    assert "[ANSWER LANGUAGE]" not in build_worker_task_text(_spec(), "", "")


def test_planner_addendum_requires_the_language_of_the_request():
    text = PLANNER_SQUAD_ADDENDUM.format(max_workers=4)
    assert "in the language of the user's request" in text
    assert '"German, max 5 sentences"' in text


def test_worker_prompt_keeps_workers_inside_their_own_work_order():
    prompt = build_worker_system_prompt(_spec())
    assert "Do only that work order" in prompt
    assert "never write about their topics" in prompt


def test_addendum_keeps_the_planner_off_tool_categories():
    text = PLANNER_SQUAD_ADDENDUM
    assert 'ONLY category "general"' in text
    assert "rules above stay valid" not in text


def test_workers_and_planner_are_told_to_apply_knowledge_not_recite_it():
    from services.squad.contracts import SquadTaskSpec
    from services.squad.prompts import build_worker_system_prompt, build_worker_task_text

    spec = SquadTaskSpec(id="a", task="compute the due hours", acceptance=["c"])
    assert "APPLY it" in build_worker_system_prompt(spec)
    assert "tutorial" in build_worker_system_prompt(spec)
    assert "Apply the knowledge context" in build_worker_task_text(spec, "[K1] x")
    assert "DELIVERABLE" in PLANNER_SQUAD_ADDENDUM and "look-up orders" in PLANNER_SQUAD_ADDENDUM
