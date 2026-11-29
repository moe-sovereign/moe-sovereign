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
from services.squad.template import SQUAD_DEFAULT_CTX, squad_keep_alive, squad_rework_timeout

logger = logging.getLogger("MOE-SOVEREIGN")


CORRECTION_ROUND_RULE = (
    "\n\nCORRECTION ROUND: A reviewer found a defect in an earlier answer to this work order. "
    "You must deliver a corrected result now. 'STATUS: blocked' is not allowed in this round: if the "
    "knowledge context is insufficient, answer from your general knowledge and do not cite."
)


def build_rework_task_text(
    spec: SquadTaskSpec,
    kb_context: str,
    feedback: str,
    previous_body: str,
    question: str = "",
) -> str:
    """Work order text plus reviewer feedback (and the previous answer for a fix)."""
    text = build_worker_task_text(spec, kb_context, question)
    if previous_body.strip():
        text += f"\n\n[YOUR PREVIOUS ANSWER]\n{previous_body.strip()[:6000]}"
    text += f"\n\n[REVIEWER FEEDBACK - fix exactly this]\n{feedback.strip()}"
    text += (
        "\n\nNow write the corrected result for the work order above, in the required format "
        "(STATUS: done, RESULT, EVIDENCE). Answer the work order itself, not the feedback."
    )
    return text


def _worker_model(state_: Mapping[str, Any]) -> str:
    experts = state_.get("user_experts") or {}
    models = experts.get("general") or []
    for entry in models:
        if isinstance(entry, Mapping) and entry.get("model"):
            return str(entry["model"])
    return ""


async def warm_context(
    ollama_base: str, token: str, model: str, requested: int
) -> int:
    """Context size to request: a loaded, larger window of the same model is reused.

    Ollama reloads a model whenever the requested ``num_ctx`` differs from the loaded one; on a
    legacy GPU that costs a minute or more. The regular expert path applies the same rule.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(
                f"{ollama_base}/api/ps", headers={"Authorization": f"Bearer {token}"}
            )
        for loaded in response.json().get("models", []):
            same = loaded.get("name", "").split(":")[0] == model.split(":")[0]
            if same and int(loaded.get("context_length", 0) or 0) >= requested:
                return int(loaded["context_length"])
    except (httpx.HTTPError, ValueError, KeyError):
        pass  # non-fatal: fall back to the configured window
    return requested


async def rework_worker(
    spec: SquadTaskSpec,
    kb_context: str,
    feedback: str,
    previous_body: str,
    state_: Mapping[str, Any],
    preferred_endpoint: str | None = None,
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
    async with get_pool(pool_names).slot(prefer=preferred_endpoint) as endpoint:
        base_url = URL_MAP.get(endpoint, "")
        if not base_url:
            logger.warning("squad rework: endpoint %s has no URL", endpoint)
            return None, {}
        assert_egress_allowed(base_url, bool(state_.get("local_only_routing")))
        ollama_base = base_url.rstrip("/").removesuffix("/v1")
        token = TOKEN_MAP.get(endpoint, "ollama")
        ctx = await warm_context(ollama_base, token, model, ctx)
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": build_worker_system_prompt(spec) + CORRECTION_ROUND_RULE},
                {
                    "role": "user",
                    "content": build_rework_task_text(
                        spec, kb_context, feedback, previous_body, str(state_.get("input", ""))
                    ),
                },
            ],
            "stream": False,
            "think": False,
            "keep_alive": squad_keep_alive(),
            "options": {"num_ctx": ctx, "num_predict": num_predict},
        }
        timeout = remaining_timeout(state_, squad_rework_timeout(), stage="squad_rework")
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    f"{ollama_base}/api/chat",
                    json=payload,
                    headers={"Authorization": f"Bearer {token}"},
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
