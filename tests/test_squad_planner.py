import json
from types import SimpleNamespace

import pytest

import graph.planner as planner_module
import state as runtime_state
from graph.planner import planner_node

LONG_QUERY = (
    "Vergleiche TCP und QUIC im Detail: Verbindungsaufbau, Staukontrolle, "
    "Verlustbehandlung und Sicherheit. Analysiere die Unterschiede Schritt für Schritt."
)


def _squad_state(**extra):
    base = {
        "input": LONG_QUERY,
        "response_id": "squad-planner-test",
        "complexity_level": "complex",
        "squad_mode": True,
        "squad_pool": ["w1", "w2", "w3"],
        "squad_max_workers": 3,
        "squad_ctx": 180224,
        "user_experts": {"general": [{"model": "m", "endpoint": "w1", "enabled": True}]},
    }
    base.update(extra)
    return base


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    monkeypatch.setattr(runtime_state, "redis_client", None, raising=False)


@pytest.mark.asyncio
async def test_direct_route_attaches_squad_work_orders_and_keeps_category():
    plan = [
        {"task": "TCP slow start", "category": "general", "acceptance": ["names slow start"]},
        {"task": "QUIC handshake", "category": "general"},
    ]
    out = await planner_node(_squad_state(direct_expert="general", plan=plan))
    tasks = out["plan"]
    assert [t["category"] for t in tasks] == ["general", "general"]
    assert all("_squad" in t for t in tasks)
    assert tasks[0]["_squad"]["acceptance"] == ["names slow start"]


@pytest.mark.asyncio
async def test_direct_route_caps_work_orders_at_max_workers():
    plan = [{"task": f"part {i}", "category": "general"} for i in range(6)]
    out = await planner_node(_squad_state(direct_expert="general", plan=plan, squad_max_workers=2))
    assert len([t for t in out["plan"] if "_squad" in t]) == 2


@pytest.mark.asyncio
async def test_no_squad_mode_leaves_plan_untouched():
    plan = [{"task": "TCP slow start", "category": "general"}]
    state = _squad_state(direct_expert="general", plan=plan, squad_mode=False)
    out = await planner_node(state)
    assert all("_squad" not in t for t in out["plan"])


@pytest.mark.asyncio
async def test_trivial_request_skips_squad_even_when_enabled():
    plan = [{"task": "What is 2+2?", "category": "general"}]
    state = _squad_state(
        input="What is 2+2? Answer in one word.",
        direct_expert="general", plan=plan, complexity_level="trivial",
    )
    out = await planner_node(state)
    assert all("_squad" not in t for t in out["plan"])


@pytest.mark.asyncio
async def test_planner_prompt_carries_addendum_before_the_request(monkeypatch):
    seen: dict = {}

    async def fake_invoke(state_, prompt, temperature=None, attempt=0):
        seen["prompt"] = prompt
        content = json.dumps([
            {"id": "a", "task": "TCP part", "category": "general", "role": "Network engineer",
             "acceptance": ["names slow start"]},
            {"id": "b", "task": "QUIC part", "category": "general"},
        ])
        return SimpleNamespace(content=content, usage_metadata=None, response_metadata={}), False

    monkeypatch.setattr(planner_module, "_invoke_planner_with_retry", fake_invoke)
    out = await planner_node(_squad_state())
    prompt = seen["prompt"]
    assert "SQUAD MODE" in prompt
    assert "up to 3 independent work orders" in prompt
    assert prompt.index("SQUAD MODE") < prompt.rindex("Request: " + LONG_QUERY)
    assert prompt.rstrip().endswith("JSON array:")
    assert [t["category"] for t in out["plan"]] == ["general", "general"]
    assert all("_squad" in t for t in out["plan"])


@pytest.mark.asyncio
async def test_prompt_without_squad_mode_has_no_addendum(monkeypatch):
    seen: dict = {}

    async def fake_invoke(state_, prompt, temperature=None, attempt=0):
        seen["prompt"] = prompt
        content = json.dumps([{"id": "a", "task": "TCP part", "category": "general"}])
        return SimpleNamespace(content=content, usage_metadata=None, response_metadata={}), False

    monkeypatch.setattr(planner_module, "_invoke_planner_with_retry", fake_invoke)
    await planner_node(_squad_state(squad_mode=False))
    assert "SQUAD MODE" not in seen["prompt"]
