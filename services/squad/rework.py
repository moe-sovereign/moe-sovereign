"""One bounded rework of a single work order on a free worker endpoint.

The generic expert refinement (``services.inference._refine_expert_response``)
cannot be used here: it sends the whole user question instead of the work
order and requests the judge context size, which would make a single-GPU
worker instance reload its model. This module keeps the work order, the same
knowledge context and the constant ``squad_ctx`` as ``num_ctx``.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Mapping

import httpx

from services.squad.contracts import SquadTaskSpec
from services.squad.prompts import build_worker_system_prompt, build_worker_task_text
from services.squad.slots import get_pool
from services.squad.template import SQUAD_DEFAULT_CTX

logger = logging.getLogger("MOE-SOVEREIGN")

REWORK_TIMEOUT_CAP_SECONDS = 900.0


def build_rework_task_text(
    spec: SquadTaskSpec,
    kb_context: str,
    feedback: str,
    previous_body: str,
) -> str:
    """Work order text plus reviewer feedback (and the previous answer for a fix)."""
    text = build_worker_task_text(spec, kb_context)
    text += f"\n\n[REVIEWER FEEDBACK - fix exactly this]\n{feedback.strip()}"
    if previous_body.strip():
        text += f"\n\n[YOUR PREVIOUS ANSWER]\n{previous_body.strip()[:6000]}"
    return text


def _worker_model(state_: Mapping[str, Any]) -> str:
    experts = state_.get("user_experts") or {}
    models = experts.get("general") or []
    for entry in models:
        if isinstance(entry, Mapping) and entry.get("model"):
            return str(entry["model"])
    return ""


async def rework_worker(
    spec: SquadTaskSpec,
    kb_context: str,
    feedback: str,
    previous_body: str,
    state_: Mapping[str, Any],
) -> tuple[str | None, dict[str, int]]:
    """Run the work order once more. Returns ``(raw_text_or_None, usage)``."""
    from config import TOKEN_MAP, URL_MAP
    from services.deadline import bounded_output_tokens, remaining_timeout
    from services.sovereignty import assert_egress_allowed

    model = _worker_model(state_)
    pool_names = list(state_.get("squad_pool") or [])
    if not model or not pool_names:
        return None, {}
    ctx = int(state_.get("squad_ctx") or 0) or SQUAD_DEFAULT_CTX
    num_predict = bounded_output_tokens(
        state_, int(os.getenv("MAX_EXPERT_TOKENS", "4096")), minimum_internal=128
    )
    async with get_pool(pool_names).slot() as endpoint:
        base_url = URL_MAP.get(endpoint, "")
        if not base_url:
            logger.warning("squad rework: endpoint %s has no URL", endpoint)
            return None, {}
        assert_egress_allowed(base_url, bool(state_.get("local_only_routing")))
        ollama_base = base_url.rstrip("/").removesuffix("/v1")
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": build_worker_system_prompt(spec)},
                {
                    "role": "user",
                    "content": build_rework_task_text(spec, kb_context, feedback, previous_body),
                },
            ],
            "stream": False,
            "think": False,
            "options": {"num_ctx": ctx, "num_predict": num_predict},
        }
        timeout = remaining_timeout(state_, REWORK_TIMEOUT_CAP_SECONDS, stage="squad_rework")
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    f"{ollama_base}/api/chat",
                    json=payload,
                    headers={"Authorization": f"Bearer {TOKEN_MAP.get(endpoint, 'ollama')}"},
                )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("squad rework for %s on %s failed: %s", spec.id, endpoint, exc)
            return None, {}
    message = body.get("message") if isinstance(body, dict) else None
    content = message.get("content", "") if isinstance(message, dict) else ""
    usage = {
        "prompt_tokens": int(body.get("prompt_eval_count", 0) or 0),
        "completion_tokens": int(body.get("eval_count", 0) or 0),
    }
    if not str(content).strip():
        return None, usage
    return f"[{model} / general]: {content}", usage
