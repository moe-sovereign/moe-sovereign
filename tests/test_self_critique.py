"""Tests for TASK-11: Self-Critique Iteration Loop routing logic."""
import pytest
from unittest.mock import MagicMock, patch


def _state(**kwargs):
    base = {
        "trust_verdict": "",
        "trust_score": 0.5,
        "self_critique_round": 0,
        "self_critique_max": 2,
        "max_agentic_rounds": 0,
        "agentic_iteration": 0,
        "agentic_gap": "",
    }
    base.update(kwargs)
    return base


def test_replan_has_priority_over_self_critique():
    from graph.synthesis import _should_replan
    state = _state(
        max_agentic_rounds=3,
        agentic_iteration=1,
        agentic_gap="Need more data",
        trust_verdict="PROCEED_WITH_ASSUMPTION",
        self_critique_round=0,
        self_critique_max=2,
    )
    assert _should_replan(state) == "planner"


def test_self_critique_triggers_on_assumption():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED_WITH_ASSUMPTION", self_critique_round=0, self_critique_max=2)
    assert _should_replan(state) == "self_critique"


def test_no_self_critique_when_rounds_exhausted():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED_WITH_ASSUMPTION", self_critique_round=2, self_critique_max=2)
    assert _should_replan(state) == "critic"


def test_no_self_critique_on_proceed():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED", self_critique_round=0, self_critique_max=2)
    assert _should_replan(state) == "critic"


def test_self_critique_also_triggers_on_block():
    # BLOCK does not suppress or alter the response anywhere in the pipeline
    # today (services/trust_score.py's BLOCK verdict is logged only) — if it
    # skipped self-critique too, the worst-scoring responses would get LESS
    # scrutiny than the PROCEED_WITH_ASSUMPTION middle bucket. Changed
    # 2026-07-16 alongside the hallucination-risk critic check for the same
    # reason (graph/synthesis.py::critic_node).
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="BLOCK", self_critique_round=0, self_critique_max=2)
    assert _should_replan(state) == "self_critique"


def test_no_self_critique_on_block_when_rounds_exhausted():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="BLOCK", self_critique_round=2, self_critique_max=2)
    assert _should_replan(state) == "critic"


def test_self_critique_round_1_still_triggers():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED_WITH_ASSUMPTION", self_critique_round=1, self_critique_max=2)
    assert _should_replan(state) == "self_critique"


def test_second_round_skipped_without_trust_gain():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED_WITH_ASSUMPTION", self_critique_round=1,
                   self_critique_max=2, trust_score=0.52, self_critique_prev_score=0.52)
    assert _should_replan(state) == "critic"


def test_second_round_runs_with_trust_gain():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED_WITH_ASSUMPTION", self_critique_round=1,
                   self_critique_max=2, trust_score=0.60, self_critique_prev_score=0.52)
    assert _should_replan(state) == "self_critique"


def test_review_wave_flag_skips_self_critique():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED_WITH_ASSUMPTION", self_critique_round=0,
                   self_critique_max=2, review_replaces_self_critique=True)
    assert _should_replan(state) == "critic"


def test_first_round_unaffected():
    from graph.synthesis import _should_replan
    state = _state(trust_verdict="PROCEED_WITH_ASSUMPTION", self_critique_round=0, self_critique_max=2)
    assert _should_replan(state) == "self_critique"


_FAILED_EXPERTS = [
    "[provider-model-a ERROR]: Error code: 402 - {'error': {'message': 'Add usage credits'}}",
    "[provider-model-b ERROR]: Error code: 429 - {'error': {'message': 'Rate limit exceeded'}}",
]


def _failed_plan_state(**kwargs):
    return _state(
        trust_verdict="BLOCK",
        trust_score=0.0,
        plan=[{"id": "task-1", "task": "Reply with: TEST OK", "category": "general"}],
        expert_results=list(_FAILED_EXPERTS),
        task_events=[{"task_id": "task-1", "category": "general", "status": "failed",
                      "iteration": 0, "reason": "no_expert_result", "models": []}],
        **kwargs,
    )


def _merger_state(**kwargs):
    return _failed_plan_state(
        input="TEST OK", response_id="t-no-evidence", mode="default",
        complexity_level="trivial", chat_history=[], conflict_registry=[],
        graph_context="", web_research="", mcp_result="", cached_facts="",
        prompt_tokens=0, completion_tokens=0,
        **kwargs,
    )


@pytest.mark.parametrize(
    "result, expected",
    [
        ("[provider-model-a ERROR]: Error code: 402", True),
        ("  [model ERROR]: VRAM/HTTP", True),
        ("[model / general]: The log line read [worker ERROR]: disk full.", False),
        ("[model / general]: TEST OK", False),
        ("", False),
    ],
)
def test_is_expert_failure(result, expected):
    from parsing import _is_expert_failure
    assert _is_expert_failure(result) is expected


def test_expert_failure_model_omits_provider_error_text():
    from parsing import _expert_failure_model
    assert _expert_failure_model(_FAILED_EXPERTS[0]) == "provider-model-a"
    assert _expert_failure_model("[model / general]: TEST OK") == ""


def test_no_self_critique_when_no_expert_answered_and_nothing_was_retrieved():
    from graph.synthesis import _should_replan
    assert _should_replan(_failed_plan_state()) == "critic"


def test_self_critique_still_runs_when_retrieval_context_exists():
    from graph.synthesis import _should_replan
    state = _failed_plan_state(web_research="Source: https://example.org/test-ok")
    assert _should_replan(state) == "self_critique"


def test_no_evidence_check_inactive_while_agentic_rounds_remain():
    from graph.synthesis import _open_tasks_without_evidence
    state = _failed_plan_state(max_agentic_rounds=2, agentic_iteration=0)
    assert _open_tasks_without_evidence(state) == []
    state = _failed_plan_state(max_agentic_rounds=2, agentic_iteration=2)
    assert [t["task_id"] for t in _open_tasks_without_evidence(state)] == ["task-1"]


@pytest.mark.asyncio
async def test_merger_skips_synthesis_without_expert_result_or_context(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    import graph.synthesis as synthesis
    import services.boundary_check as boundary_check

    judge = AsyncMock()
    boundary = MagicMock(return_value=[])
    monkeypatch.setattr(synthesis, "_invoke_judge_with_retry", judge)
    monkeypatch.setattr(synthesis, "_record_stage", AsyncMock())
    monkeypatch.setattr(boundary_check, "check_boundary", boundary)

    result = await asyncio.wait_for(synthesis.merger_node(_merger_state()), timeout=5.0)

    assert result["final_response"] == ""
    assert result["trust_verdict"] == "BLOCK"
    judge.assert_not_awaited()
    boundary.assert_not_called()


class _StopAfterBoundary(Exception):
    pass


@pytest.mark.asyncio
async def test_merger_passes_only_successful_experts_to_boundary_check(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    import graph.synthesis as synthesis
    import services.boundary_check as boundary_check

    answer = "[provider-model-c / general]: TEST OK\nCONFIDENCE: high"
    checked = []

    def _boundary(stage, payload, request_id=""):
        checked.append(payload["content"])
        raise _StopAfterBoundary

    monkeypatch.setattr(synthesis, "_record_stage", AsyncMock())
    monkeypatch.setattr(boundary_check, "check_boundary", _boundary)
    state = _merger_state()
    state["expert_results"] = [_FAILED_EXPERTS[0], answer]

    with pytest.raises(_StopAfterBoundary):
        await asyncio.wait_for(synthesis.merger_node(state), timeout=5.0)

    assert checked == [answer]
