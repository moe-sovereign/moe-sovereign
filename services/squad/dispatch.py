"""Dispatch of one squad work order to one free worker endpoint."""

from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Mapping

from services.squad.contracts import SquadTaskSpec
from services.squad.prompts import build_worker_system_prompt, build_worker_task_text
from services.squad.slots import SlotPool
from services.squad.template import SQUAD_DEFAULT_CTX, squad_keep_alive

logger = logging.getLogger("MOE-SOVEREIGN")

ContextFetcher = Callable[[SquadTaskSpec, Mapping[str, Any]], Awaitable[tuple[str, list[str]]]]
RunSingle = Callable[[dict, dict, int, int], Awaitable[dict]]


async def run_squad_task(
    idx: int,
    task: dict,
    base_cfg: Mapping[str, Any],
    state_: Mapping[str, Any],
    run_single: RunSingle,
    pool: SlotPool,
    url_map: Mapping[str, str],
    token_map: Mapping[str, str],
    fetch_context: ContextFetcher | None = None,
) -> list[dict]:
    """Run one work order on its own endpoint from the slot pool.

    The worker gets its own system prompt (role, format, answer protocol) and
    its own knowledge context. ``context_window`` is set to the constant
    ``squad_ctx`` and marked ``_fixed_ctx`` so every request to a single-GPU
    instance uses the same ``num_ctx`` and Ollama never reloads the model.
    """
    spec = SquadTaskSpec.model_validate(task["_squad"])
    kb_context, kb_ids = "", []
    if fetch_context is not None:
        kb_context, kb_ids = await fetch_context(spec, state_)
    ctx = int(state_.get("squad_ctx") or 0) or SQUAD_DEFAULT_CTX
    async with pool.slot() as endpoint:
        cfg = dict(base_cfg)
        cfg.update(
            endpoint=endpoint,
            endpoints=[endpoint],
            url=url_map.get(endpoint, ""),
            token=token_map.get(endpoint, "ollama"),
            _system_prompt=build_worker_system_prompt(spec),
            forced=False,
            context_window=ctx,
            _fixed_ctx=True,
            _keep_alive=squad_keep_alive(),
            _squad_worker=True,
        )
        item = dict(task)
        item["task"] = build_worker_task_text(spec, kb_context, str(state_.get("input", "")))
        started = time.monotonic()
        result = await run_single(cfg, item, idx, 0)
        seconds = round(time.monotonic() - started, 2)
    result = dict(result)
    result["squad"] = {
        "task_id": spec.id,
        "endpoint": endpoint,
        "seconds": seconds,
        "kb_ids": list(kb_ids),
        "kb_context": kb_context,
        "raw": str(result.get("res", "")),
        "completion_tokens": int(result.get("completion_tokens", 0) or 0),
    }
    logger.info(
        "squad: work order %s done on %s in %.1fs (kb=%d ids)",
        spec.id, endpoint, seconds, len(kb_ids),
    )
    return [result]
