import asyncio

import pytest

from services.squad.contracts import apply_squad_plan_contract
from services.squad.dispatch import run_squad_task
from services.squad.slots import SlotPool

URLS = {f"w{i}": f"http://192.168.155.222:{11434 + i}/v1" for i in range(1, 4)}
TOKENS = {name: "ollama" for name in URLS}


def _tasks(n: int) -> list[dict]:
    plan = [
        {"id": f"t{i}", "task": f"part {i}", "category": "general", "role": f"Role{i}",
         "acceptance": [f"covers part {i}"]}
        for i in range(n)
    ]
    tasks, _ = apply_squad_plan_contract(plan, "q", n)
    return tasks


@pytest.mark.asyncio
async def test_eight_orders_on_three_slots_never_share_an_endpoint():
    pool = SlotPool(list(URLS))
    active: set[str] = set()
    peak = 0
    calls: list[dict] = []

    async def fake_run_single(cfg, item, t_idx, e_idx):
        nonlocal peak
        ep = cfg["endpoint"]
        assert ep not in active, "endpoint used by two workers at once"
        active.add(ep)
        peak = max(peak, len(active))
        calls.append({"cfg": cfg, "item": item})
        await asyncio.sleep(0.01)
        active.discard(ep)
        return {"res": f"[m / general]: STATUS: done\nRESULT:\nanswer {item['task'][:20]}", "completion_tokens": 7}

    state_ = {"squad_ctx": 180224}
    results = await asyncio.gather(*[
        run_squad_task(i, t, {"model": "qwen3.5:9b", "forced": True}, state_,
                       fake_run_single, pool, URLS, TOKENS)
        for i, t in enumerate(_tasks(8))
    ])
    assert peak == 3
    assert pool.free_count == 3
    for group in results:
        assert len(group) == 1
        block = group[0]["squad"]
        assert block["endpoint"] in URLS
        assert block["completion_tokens"] == 7
        assert block["raw"].startswith("[m / general]")
    for call in calls:
        cfg = call["cfg"]
        assert cfg["endpoints"] == [cfg["endpoint"]]
        assert cfg["url"] == URLS[cfg["endpoint"]]
        assert cfg["context_window"] == 180224
        assert cfg["_fixed_ctx"] is True
        assert cfg["_keep_alive"] == -1  # models stay loaded after use
        assert cfg["forced"] is False
        assert "WORK ORDER" in call["item"]["task"]


@pytest.mark.asyncio
async def test_worker_prompt_carries_the_role_and_context_window_default():
    seen = {}

    async def fake_run_single(cfg, item, t_idx, e_idx):
        seen.update(cfg=cfg, item=item)
        return {"res": "[m / general]: ok"}

    pool = SlotPool(["w1"])
    await run_squad_task(0, _tasks(1)[0], {"model": "m"}, {}, fake_run_single, pool, URLS, TOKENS)
    assert "Role0" in seen["cfg"]["_system_prompt"]
    assert seen["cfg"]["context_window"] == 180224


@pytest.mark.asyncio
async def test_knowledge_context_is_injected_and_ids_reported():
    seen = {}

    async def fetch(spec, state_):
        return "[K1] fact one\n[K2] fact two", ["K1", "K2"]

    async def fake_run_single(cfg, item, t_idx, e_idx):
        seen["item"] = item
        return {"res": "[m / general]: ok"}

    pool = SlotPool(["w1"])
    out = await run_squad_task(
        0, _tasks(1)[0], {"model": "m"}, {}, fake_run_single, pool, URLS, TOKENS, fetch_context=fetch
    )
    assert "[K1] fact one" in seen["item"]["task"]
    assert out[0]["squad"]["kb_ids"] == ["K1", "K2"]


@pytest.mark.asyncio
async def test_exception_in_worker_releases_the_slot():
    async def boom(cfg, item, t_idx, e_idx):
        raise RuntimeError("worker crashed")

    pool = SlotPool(["w1"])
    with pytest.raises(RuntimeError):
        await run_squad_task(0, _tasks(1)[0], {"model": "m"}, {}, boom, pool, URLS, TOKENS)
    assert pool.free_count == 1


@pytest.mark.asyncio
async def test_workers_are_marked_so_the_generic_expert_format_is_not_appended():
    seen = {}

    async def fake_run_single(cfg, item, t_idx, e_idx):
        seen.update(cfg)
        return {"res": "[m / general]: ok"}

    await run_squad_task(0, _tasks(1)[0], {"model": "m"}, {}, fake_run_single, SlotPool(["w1"]), URLS, TOKENS)
    assert seen["_squad_worker"] is True
