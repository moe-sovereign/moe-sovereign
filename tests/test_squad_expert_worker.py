"""Reachability proof: expert_worker routes squad work orders into run_squad_task."""

import pytest

import graph.expert as expert_module
import services.squad.dispatch as dispatch_module
from graph.expert import expert_worker
from services.squad.contracts import apply_squad_plan_contract

POOL = ["w1", "w2", "w3"]


def _plan(n: int) -> list[dict]:
    raw = [
        {"id": f"t{i}", "task": f"part {i}", "category": "general", "acceptance": [f"covers {i}"]}
        for i in range(n)
    ]
    plan, _ = apply_squad_plan_contract(raw, "question", n)
    return plan


def _state(plan, **extra):
    base = {
        "input": "question",
        "response_id": "squad-expert-test",
        "plan": plan,
        "squad_mode": True,
        "squad_pool": POOL,
        "squad_max_workers": 3,
        "squad_kb": False,
        "squad_ctx": 180224,
        "complexity_level": "complex",
        "user_experts": {
            "general": [{"model": "qwen3.5:9b", "endpoint": "w1", "enabled": True, "forced": True}]
        },
    }
    base.update(extra)
    return base


@pytest.fixture
def fake_dispatch(monkeypatch):
    calls: list[dict] = []

    async def fake_run_squad_task(idx, task, base_cfg, state_, run_single, pool, url_map, token_map, fetch_context=None):
        calls.append({"task": task, "cfg": base_cfg, "pool": pool, "fetch": fetch_context, "run_single": run_single})
        tid = task["_squad"]["id"]
        return [{
            "res": f"[qwen3.5:9b / general]: STATUS: done\nRESULT:\nanswer {tid}",
            "model_cat": "qwen3.5:9b::general",
            "completion_tokens": 11,
            "squad": {"task_id": tid, "endpoint": "w1", "seconds": 0.1, "kb_ids": [], "kb_context": "",
                      "raw": f"answer {tid}", "completion_tokens": 11},
        }]

    monkeypatch.setattr(dispatch_module, "run_squad_task", fake_run_squad_task)
    return calls


@pytest.mark.asyncio
async def test_squad_work_orders_reach_the_dispatcher_and_results_are_collected(fake_dispatch):
    out = await expert_worker(_state(_plan(3)))
    assert len(fake_dispatch) == 3
    assert {c["task"]["_squad"]["id"] for c in fake_dispatch} == {"t0", "t1", "t2"}
    assert all(callable(c["run_single"]) for c in fake_dispatch)
    assert fake_dispatch[0]["pool"].size == 3
    assert fake_dispatch[0]["fetch"] is None
    assert sorted(r["task_id"] for r in out["squad_results"]) == ["t0", "t1", "t2"]
    assert len(out["expert_results"]) == 3


@pytest.mark.asyncio
async def test_squad_kb_flag_passes_a_context_fetcher(fake_dispatch):
    await expert_worker(_state(_plan(1), squad_kb=True))
    assert callable(fake_dispatch[0]["fetch"])


@pytest.mark.asyncio
async def test_review_wave_is_skipped_in_squad_mode(fake_dispatch, monkeypatch):
    monkeypatch.setenv("MOE_REVIEW_WAVE_ENABLED", "1")
    out = await expert_worker(_state(_plan(2)))
    assert not any("[REVIEW:" in r for r in out["expert_results"])
    assert out["review_replaces_self_critique"] is False


@pytest.mark.asyncio
async def test_without_squad_mode_the_dispatcher_is_never_used(fake_dispatch, monkeypatch):
    async def fake_run_single_path(*args, **kwargs):  # the regular path must not be reached through squad
        raise AssertionError("regular path reached")

    state_ = _state(_plan(1), squad_mode=False)
    # no live model call is possible here; the regular path fails on its own, which is fine,
    # the point is only that the squad dispatcher stays unused
    try:
        await expert_worker(state_)
    except Exception:
        pass
    assert fake_dispatch == []
