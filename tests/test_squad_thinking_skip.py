import pytest

import graph.synthesis as synthesis


async def _boom(*args, **kwargs):
    raise AssertionError("the judge model must not be called by the thinking node in squad mode")


def _plan(n=4):
    return [{"id": f"t{i}", "task": f"part {i}", "category": "general"} for i in range(n)]


@pytest.mark.asyncio
async def test_thinking_node_makes_no_model_call_in_squad_mode(monkeypatch):
    monkeypatch.setattr(synthesis, "_invoke_judge_with_retry", _boom)
    state_ = {
        "input": "q", "response_id": "r", "plan": _plan(),
        "squad_mode": True, "squad_results": [{"task_id": "t0", "raw": "x"}],
        "expert_results": ["[m / general]: answer"],
        "complexity_level": "complex",
    }
    assert await synthesis.thinking_node(state_) == {"reasoning_trace": ""}


@pytest.mark.asyncio
async def test_thinking_node_still_runs_without_squad_results(monkeypatch):
    called = []

    async def fake_judge(state, prompt, **kwargs):
        called.append(prompt)
        from types import SimpleNamespace
        return SimpleNamespace(content="reasoning", usage_metadata={"input_tokens": 1, "output_tokens": 1})

    monkeypatch.setattr(synthesis, "_invoke_judge_with_retry", fake_judge)
    state_ = {
        "input": "q", "response_id": "r", "plan": _plan(),
        "squad_mode": True, "squad_results": [],
        "expert_results": ["[m / general]: answer"],
        "complexity_level": "complex",
    }
    await synthesis.thinking_node(state_)
    assert called, "without squad results the regular thinking pass is unchanged"
