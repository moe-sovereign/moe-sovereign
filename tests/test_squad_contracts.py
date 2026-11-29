import json

import pytest

from services.squad.contracts import (
    DEFAULT_ACCEPTANCE,
    DEFAULT_ROLE,
    SquadContractError,
    apply_squad_plan_contract,
    parse_judge_output,
    parse_worker_result,
)


def _plan(n: int, category: str = "general") -> list[dict]:
    return [{"id": f"t{i}", "task": f"do part {i}", "category": category} for i in range(n)]


def test_defaults_are_filled():
    tasks, events = apply_squad_plan_contract(_plan(1), "question", 4)
    spec = tasks[0]["_squad"]
    assert spec["role"] == DEFAULT_ROLE
    assert spec["acceptance"] == [DEFAULT_ACCEPTANCE]
    assert spec["kb_query"] == "do part 0"
    assert events == []


def test_planner_fields_are_kept():
    plan = [{
        "id": "a", "task": "explain x", "category": "general", "role": "Physicist",
        "focus": "thermo", "kb_query": "entropy", "output_format": "3 bullets",
        "acceptance": ["mentions entropy", "max 3 bullets"], "depends_on": ["z"],
    }]
    tasks, _ = apply_squad_plan_contract(plan, "q", 4)
    spec = tasks[0]["_squad"]
    assert spec["role"] == "Physicist"
    assert spec["acceptance"] == ["mentions entropy", "max 3 bullets"]
    assert spec["depends_on"] == ["z"]


def test_six_criteria_are_truncated_to_five():
    plan = [{"task": "x", "category": "general", "acceptance": [f"c{i}" for i in range(6)]}]
    tasks, _ = apply_squad_plan_contract(plan, "q", 4)
    assert len(tasks[0]["_squad"]["acceptance"]) == 5


def test_surplus_tasks_are_dropped_and_reported():
    tasks, events = apply_squad_plan_contract(_plan(5), "q", 3)
    assert len([t for t in tasks if t.get("_squad")]) == 3
    assert [e["task_id"] for e in events] == ["t3", "t4"]
    assert all(e["event"] == "squad_task_dropped" for e in events)


def test_other_categories_are_untouched():
    plan = _plan(2) + [{"id": "p", "task": "calc", "category": "precision_tools", "mcp_tool": "calculate"}]
    tasks, _ = apply_squad_plan_contract(plan, "q", 1)
    precision = [t for t in tasks if t["category"] == "precision_tools"][0]
    assert "_squad" not in precision
    assert len([t for t in tasks if t.get("_squad")]) == 1


def test_overlong_criterion_is_cut_not_fatal():
    plan = [{"task": "x", "category": "general", "acceptance": ["y" * 500]}]
    tasks, _ = apply_squad_plan_contract(plan, "q", 2)
    assert len(tasks[0]["_squad"]["acceptance"][0]) == 200


def test_worker_without_status_is_done_with_full_text():
    res = parse_worker_result("t0", "[qwen3.5:9b / general]: plain answer")
    assert res.status == "done"
    assert res.body == "plain answer"


def test_worker_structured_answer():
    raw = ("[m / general]: STATUS: done\nRESULT:\nThe answer.\nEVIDENCE:\n"
           "- [K1] quote one\n- [K2] quote two")
    res = parse_worker_result("t0", raw)
    assert res.status == "done"
    assert res.body == "The answer."
    assert res.evidence == ["[K1] quote one", "[K2] quote two"]


def test_worker_blocked():
    res = parse_worker_result("t0", "STATUS: blocked\nneeds the missing schema")
    assert res.status == "blocked"
    assert res.body == ""
    assert "missing schema" in res.blocked_reason


def _judge(verdicts, **extra) -> str:
    return json.dumps({"verdicts": verdicts, **extra})


def test_judge_json_in_code_fence():
    raw = "```json\n" + _judge([{"id": "a", "verdict": "ok"}]) + "\n```"
    out = parse_judge_output(raw, ["a"])
    assert out.verdicts[0].verdict == "ok"
    assert out.order == ["a"]


def test_judge_missing_verdict_is_an_error():
    with pytest.raises(SquadContractError):
        parse_judge_output(_judge([{"id": "a", "verdict": "ok"}]), ["a", "b"])


def test_judge_unknown_id_is_an_error():
    with pytest.raises(SquadContractError):
        parse_judge_output(_judge([{"id": "zzz", "verdict": "ok"}]), ["a"])


def test_judge_no_json_is_an_error():
    with pytest.raises(SquadContractError):
        parse_judge_output("I think everything is fine.", ["a"])


def test_judge_order_is_filtered_and_completed():
    raw = _judge(
        [{"id": "a", "verdict": "ok"}, {"id": "b", "verdict": "fix", "reason": "r"}],
        order=["b", "ghost", "b"],
    )
    out = parse_judge_output(raw, ["a", "b"])
    assert out.order == ["b", "a"]


def test_judge_cannot_carry_a_full_answer():
    raw = _judge([{"id": "a", "verdict": "ok"}], answer="my own solution")
    with pytest.raises(SquadContractError):
        parse_judge_output(raw, ["a"])


def test_worker_error_marker_is_a_blocked_result():
    res = parse_worker_result("t0", "[qwen3.5:9b ERROR]: VRAM/HTTP")
    assert res.status == "blocked"
    assert "VRAM/HTTP" in res.blocked_reason


def test_tool_tasks_become_general_orders_and_keep_their_text():
    from services.squad.contracts import demote_tool_tasks

    tasks = [
        {"id": "a", "task": "compute 1730-1650", "category": "precision_tools", "mcp_tool": ""},
        {"id": "b", "task": "explain", "category": "general"},
        {"id": "c", "task": "look up", "category": "research"},
        {"id": "d", "task": "other", "category": "code_reviewer"},
    ]
    out, events = demote_tool_tasks(tasks)
    assert [t["category"] for t in out] == ["general", "general", "general", "code_reviewer"]
    assert out[0]["task"] == "compute 1730-1650" and "mcp_tool" not in out[0]
    assert [e["task_id"] for e in events] == ["a", "c"]
    assert tasks[0]["category"] == "precision_tools"  # input is not mutated
