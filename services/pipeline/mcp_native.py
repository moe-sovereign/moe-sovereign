"""Native ``model@server`` requests served by an MCP model endpoint (agent harness bridge).

The MCP tools of an agent harness (``claude_ask``, ``codex_ask`` ...) take one
text prompt and return one text answer. This module adapts the three client
facades (OpenAI Chat Completions, Anthropic Messages, OpenAI Responses) to
that contract:

1. the client conversation is flattened into one bounded prompt;
2. in ``enriched`` mode, knowledge is attached first (same
   ``enrich_native_messages`` as HTTP native nodes) and the finished answer is
   written back through ``NativeWriteback``;
3. the answer is returned in the client's wire format, streamed as SSE when
   requested (emitted after the harness turn, with keep-alives meanwhile).

Phase 1 limits (documented, not silent): client tool schemas are not relayed
(``X-MoE-MCP-Tools: ignored``); images and files are replaced by placeholders.
The harness always runs read-only in the bridge sandbox.
"""
from __future__ import annotations

import asyncio
import json
import time

from starlette.responses import JSONResponse, StreamingResponse

import state
from config import (
    MCP_MAX_CALLS_PER_HOUR, MCP_MAX_CONCURRENT, MCP_NATIVE_ARGV_MAX_PROMPT_CHARS, MCP_NATIVE_MAX_PROMPT_CHARS, MCP_RATE_LIMIT_BURST,
    MCP_RATE_LIMIT_RPS, MCP_WRITEBACK_MODE, rate_limits_to_list,
)
from services import mcp_model_client
from services.inference import _audit_complete, _audit_create
from services.pipeline.native_context import enrich_native_messages
from services.pipeline.native_writeback import NativeWriteback
from services import mcp_meta
from services.rate_limiter import throttle
from services.tracking import (
    _deregister_active_request, _increment_user_budget, _log_usage_to_db, _record_stage, _register_active_request,
)

KEEPALIVE_S = 10.0
PROMPT_INSTRUCTION = (
    "You are answering as a plain text model inside an API conversation. Answer the last user "
    "message directly. Do not use tools and do not modify files."
)
_ERROR_STATUS = {
    "mcp_unreachable": 502, "mcp_unauthorized": 502, "mcp_http_error": 502, "mcp_protocol_error": 502,
    "mcp_contract_error": 502, "mcp_rpc_error": 502, "mcp_tool_error": 502, "mcp_model_error": 502,
    "mcp_timeout": 504, "prompt_too_large": 413,
}


class PromptTooLarge(Exception):
    pass


# ── Conversation → prompt ────────────────────────────────────────────────────

def _block_text(block) -> str:
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    kind = block.get("type")
    if kind in ("text", "input_text", "output_text"):
        return block.get("text") or ""
    if kind in ("image", "image_url", "input_image"):
        return "[image omitted]"
    if kind in ("document", "file", "input_file"):
        return "[file omitted]"
    if kind == "tool_use":
        return f"[tool call {block.get('name', '')}: {json.dumps(block.get('input'), ensure_ascii=False)}]"
    if kind == "tool_result":
        return "[tool result] " + _content_text(block.get("content"))
    if kind in ("thinking", "redacted_thinking", "reasoning"):
        return ""
    return ""


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(t for t in (_block_text(b) for b in content) if t)
    return ""


def _turns(body: dict, api: str) -> tuple[str, list[tuple[str, str]]]:
    """(system text, [(role, text)]) in conversation order."""
    system_parts: list[str] = []
    turns: list[tuple[str, str]] = []
    if api == "anthropic":
        system_parts.append(_content_text(body.get("system")))
        items = body.get("messages") or []
    elif api == "responses":
        system_parts.append(body.get("instructions") or "")
        items = body.get("input")
        if isinstance(items, str):
            items = [{"role": "user", "content": items}]
    else:
        items = body.get("messages") or []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        role = item.get("role") or ""
        if kind == "function_call":
            turns.append(("assistant", f"[tool call {item.get('name', '')}: {item.get('arguments', '')}]"))
            continue
        if kind == "function_call_output":
            turns.append(("tool", "[tool result] " + _content_text(item.get("output"))))
            continue
        if role in ("system", "developer"):
            system_parts.append(_content_text(item.get("content")))
            continue
        text = _content_text(item.get("content"))
        for call in item.get("tool_calls") or []:
            fn = (call or {}).get("function") or {}
            text += f"\n[tool call {fn.get('name', '')}: {fn.get('arguments', '')}]"
        if role == "tool":
            text = "[tool result] " + text
        if text.strip():
            turns.append((role or "user", text.strip()))
    return "\n\n".join(p for p in system_parts if p and p.strip()), turns


def prompt_limit_chars(node: str = "") -> int:
    """Prompt budget of an MCP model endpoint: stdin harnesses get the full budget, argv harnesses (Copilot, OpenCode) less."""
    name = (node or "").lower()
    if "copilot" in name or "opencode" in name:
        return min(MCP_NATIVE_MAX_PROMPT_CHARS, MCP_NATIVE_ARGV_MAX_PROMPT_CHARS)
    return MCP_NATIVE_MAX_PROMPT_CHARS


def conversation_to_prompt(body: dict, api: str, max_chars: int = MCP_NATIVE_MAX_PROMPT_CHARS) -> str:
    """Flatten a client conversation into one prompt of at most ``max_chars``.

    The last turn is always kept whole; older turns are dropped oldest-first and
    the system text is shortened before the last turn would be cut.
    """
    system, turns = _turns(body, api)
    if not turns:
        raise PromptTooLarge("conversation contains no text")
    rendered = [f"[{role}]\n{text}" for role, text in turns]
    last = rendered.pop()
    head = PROMPT_INSTRUCTION + "\n\n"
    budget = max_chars - len(head) - len(last) - 64
    if budget < 0:
        raise PromptTooLarge("the last message exceeds the prompt limit of this MCP model endpoint")
    system_block = f"<system>\n{system}\n</system>\n\n" if system else ""
    if len(system_block) > budget // 2 and system_block:
        system_block = system_block[: budget // 2] + "\n…[system text shortened]\n</system>\n\n"
    budget -= len(system_block)
    kept: list[str] = []
    for turn in reversed(rendered):
        if len(turn) + 2 > budget:
            kept.append("[earlier turns omitted]")
            break
        kept.append(turn)
        budget -= len(turn) + 2
    history = "\n\n".join(reversed(kept))
    parts = [head + system_block]
    if history:
        parts.append("Conversation so far:\n\n" + history + "\n\n")
    parts.append(last)
    return "".join(parts)


# ── Usage ────────────────────────────────────────────────────────────────────

def normalize_usage(usage: dict, prompt: str, answer: str) -> tuple[int, int]:
    """(prompt_tokens, completion_tokens); estimated (chars/4) when the harness reports none."""
    def num(*keys) -> int:
        return sum(int(usage.get(k) or 0) for k in keys if isinstance(usage.get(k), (int, float)))
    prompt_tokens = num("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens") or num("prompt_tokens")
    completion = num("output_tokens") or num("completion_tokens")
    if not prompt_tokens and not completion:
        return max(1, len(prompt) // 4), max(1, len(answer) // 4) if answer else 0
    return prompt_tokens, completion


# ── Wire formats ─────────────────────────────────────────────────────────────

def build_response(api: str, request_id: str, model: str, text: str, pt: int, ct: int, meta: dict | None = None) -> dict:
    now = int(time.time())
    if api == "anthropic":
        return {"id": f"msg_{request_id}", "type": "message", "role": "assistant", "model": model,
                "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": pt, "output_tokens": ct}}
    if api == "responses":
        return {"id": f"resp_{request_id}", "object": "response", "created_at": now, "status": "completed",
                "model": model, "output": [_responses_message(request_id, text)],
                "usage": {"input_tokens": pt, "output_tokens": ct, "total_tokens": pt + ct}}
    body = {"id": f"chatcmpl-{request_id}", "object": "chat.completion", "created": now, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}}
    if meta:
        body["moe"] = meta
    return body


def _responses_message(request_id: str, text: str) -> dict:
    return {"type": "message", "id": f"msg_{request_id}", "status": "completed", "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def _sse(data: dict, event: str | None = None) -> str:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {json.dumps(data, ensure_ascii=False)}\n\n"


def stream_events(api: str, request_id: str, model: str, text: str, pt: int, ct: int,
                  include_usage: bool, meta: dict | None = None) -> list[str]:
    """Complete SSE event sequence for one finished answer."""
    if api == "anthropic":
        msg = build_response(api, request_id, model, "", pt, 0)
        msg["content"], msg["stop_reason"] = [], None
        return [
            _sse({"type": "message_start", "message": msg}, "message_start"),
            _sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                 "content_block_start"),
            _sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                 "content_block_delta"),
            _sse({"type": "content_block_stop", "index": 0}, "content_block_stop"),
            _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                  "usage": {"output_tokens": ct}}, "message_delta"),
            _sse({"type": "message_stop"}, "message_stop"),
        ]
    if api == "responses":
        final = build_response(api, request_id, model, text, pt, ct)
        started = {**final, "status": "in_progress", "output": [], "usage": None}
        item = _responses_message(request_id, text)
        empty_item = {**item, "status": "in_progress", "content": []}
        part = item["content"][0]
        events = [
            ("response.created", {"response": started}),
            ("response.in_progress", {"response": started}),
            ("response.output_item.added", {"output_index": 0, "item": empty_item}),
            ("response.content_part.added", {"item_id": item["id"], "output_index": 0, "content_index": 0,
                                             "part": {**part, "text": ""}}),
            ("response.output_text.delta", {"item_id": item["id"], "output_index": 0, "content_index": 0,
                                            "delta": text}),
            ("response.output_text.done", {"item_id": item["id"], "output_index": 0, "content_index": 0,
                                           "text": text}),
            ("response.content_part.done", {"item_id": item["id"], "output_index": 0, "content_index": 0,
                                            "part": part}),
            ("response.output_item.done", {"output_index": 0, "item": item}),
            ("response.completed", {"response": final}),
        ]
        return [_sse({"type": kind, "sequence_number": i, **payload}, kind) for i, (kind, payload) in enumerate(events)]
    base = {"id": f"chatcmpl-{request_id}", "object": "chat.completion.chunk", "created": int(time.time()),
            "model": model}
    out = [
        _sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}),
        _sse({**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}),
        _sse({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
    ]
    if include_usage:
        out.append(_sse({**base, "choices": [], "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                                                          "total_tokens": pt + ct}, **({"moe": meta} if meta else {})}))
    out.append("data: [DONE]\n\n")
    return out


def _keepalive(api: str) -> str:
    return _sse({"type": "ping"}, "ping") if api == "anthropic" else ": keep-alive\n\n"


def error_body(api: str, request_id: str, code: str, message: str) -> dict:
    if api == "anthropic":
        return {"type": "error", "error": {"type": "api_error", "message": message}, "request_id": request_id}
    return {"error": {"message": message, "type": "upstream_error", "code": code, "request_id": request_id}}


def _stream_error(api: str, request_id: str, code: str, message: str) -> str:
    if api == "anthropic":
        return _sse(error_body(api, request_id, code, message), "error")
    if api == "responses":
        return _sse({"type": "response.failed", "response": {"id": f"resp_{request_id}", "status": "failed",
                                                              "error": {"code": code, "message": message}}},
                    "response.failed")
    return _sse(error_body(api, request_id, code, message)) + "data: [DONE]\n\n"


# ── Dispatch ─────────────────────────────────────────────────────────────────

def _public_error(exc: Exception, node: str, model: str) -> tuple[str, str]:
    if isinstance(exc, PromptTooLarge):
        return "prompt_too_large", str(exc)
    code = getattr(exc, "code", "mcp_model_error")
    if code == "mcp_timeout":
        return code, f"MCP model endpoint '{node}' did not answer in time (model '{model}')."
    if code in ("mcp_unreachable", "mcp_unauthorized", "mcp_http_error"):
        return code, f"MCP model endpoint '{node}' is unavailable (model '{model}')."
    # Tool/model errors carry a short, already truncated reason from the harness.
    return code, f"MCP model endpoint '{node}' failed for model '{model}': {exc}"[:400]


_slots: dict[str, asyncio.Semaphore] = {}


async def hourly_cap_wait(node: str) -> int:
    """Seconds until the next clock hour if this server already served MCP_MAX_CALLS_PER_HOUR calls, else 0.

    A fixed window kept in Valkey. Fails open: without Valkey the cap does not apply, the pacing still does.
    """
    if MCP_MAX_CALLS_PER_HOUR <= 0:
        return 0
    redis = getattr(state, "redis_client", None)
    if redis is None:
        return 0
    now = time.time()
    key = f"moe:mcp:calls:{node}:{int(now // 3600)}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 3700)
    except Exception:
        return 0
    return int(3600 - now % 3600) + 1 if count > MCP_MAX_CALLS_PER_HOUR else 0


async def ask_limited(node: str, *args, **kwargs) -> dict:
    """mcp_model_client.ask, but at most MCP_MAX_CONCURRENT turns per server at the same time (others queue)."""
    if MCP_MAX_CONCURRENT <= 0:
        return await mcp_model_client.ask(*args, **kwargs)
    slot = _slots.get(node)
    if slot is None:
        slot = _slots.setdefault(node, asyncio.Semaphore(MCP_MAX_CONCURRENT))
    async with slot:
        return await mcp_model_client.ask(*args, **kwargs)


async def forward_mcp(request, body: dict, endpoint: dict, user_ctx: dict, permissions: dict,
                      request_id: str, session_id: str | None, *, api: str, mode: str):
    user_id = user_ctx["user_id"]
    key_id = user_ctx.get("key_id", "")
    public_model = body.get("model") or f"{endpoint['model']}@{endpoint['node']}"
    stage = "native_" + mode
    wait = await hourly_cap_wait(endpoint["node"])
    if wait:
        message = (f"{endpoint['node']} reached its limit of {MCP_MAX_CALLS_PER_HOUR} calls per hour "
                   "(MCP_MAX_CALLS_PER_HOUR). Subscription models are meant for interactive use by one person.")
        return JSONResponse(error_body(api, request_id, "mcp_rate_cap", message), status_code=429,
                            headers={"Retry-After": str(wait)})
    writeback = (NativeWriteback.for_request(body, api, user_id)
                 if mode == "enriched" and MCP_WRITEBACK_MODE != "off" else None)
    if mode == "enriched":
        await _record_stage(request_id, "tool_entry", "started", "native_enriched")
        body = await enrich_native_messages(body, model=endpoint["model"], user_id=user_id,
                                            permissions=permissions, api=api, trace_id=request_id)
    try:
        prompt = conversation_to_prompt(body, api, prompt_limit_chars(endpoint["node"]))
    except PromptTooLarge as exc:
        return JSONResponse(error_body(api, request_id, "prompt_too_large", str(exc)), status_code=413)

    limits = rate_limits_to_list((endpoint.get("rate_limit_config") or {}).get("limits", []))
    if limits:
        await throttle(endpoint["node"], stage="native_dispatch", limit=limits,
                       key=f"user-conn:{user_id}:{endpoint['node']}")
    if MCP_RATE_LIMIT_RPS > 0:
        await throttle(endpoint["node"], stage="native_dispatch",
                       limit=[(MCP_RATE_LIMIT_RPS, max(MCP_RATE_LIMIT_BURST, 1.0))],
                       key=f"mcp-server:{endpoint['node']}")
    started = time.monotonic()
    timeout = float(endpoint.get("timeout") or 600)
    await _register_active_request(chat_id=request_id, user_id=user_id, model=public_model, moe_mode=stage,
                                   req_type="native", backend_model=endpoint["model"], backend_host=endpoint["node"],
                                   api_key_id=key_id, client_ip=request.client.host if request.client else "")
    audit = _audit_create(session_id or "", request_id, endpoint["model"], f"mcp:{endpoint['node']}", stage,
                          {"model": endpoint["model"], "prompt_chars": len(prompt)})
    if mode == "enriched":
        await _record_stage(request_id, "tool_model_call", "started", endpoint["model"])
    headers = {"X-MoE-Native-Context": mode, "X-MoE-Backend": "mcp"}
    if body.get("tools"):
        headers["X-MoE-MCP-Tools"] = "ignored"
    outcome: dict = {"status": "error", "text": "", "pt": 0, "ct": 0, "meta": {}}
    # Known before the call: the subscription quota seen last and the hourly pace limit (streams cannot add headers later).
    headers.update(mcp_meta.header_values({}, await mcp_meta.stored_quota(endpoint["node"])))

    async def call() -> dict:
        return await ask_limited(endpoint["node"], endpoint["url"], endpoint.get("token") or "",
                                 model=endpoint["model"], prompt=prompt, timeout=timeout,
                                 cfg=endpoint.get("mcp") or {})

    async def account() -> None:
        if mode == "enriched":
            await _record_stage(request_id, "tool_model_call", "done")
        if writeback and outcome["status"] == "ok":
            writeback.feed_response(build_response(api, request_id, public_model, outcome["text"], 0, 0))
            # source_model names the server, so the graph edges and cache entries stay traceable and excludable.
            writeback.store(chat_id=request_id, model=f"{endpoint['model']}@{endpoint['node']}",
                            session_id=session_id or "", api_key_id=key_id,
                            origin=f"mcp:{endpoint['node']}", promote=MCP_WRITEBACK_MODE == "full")
        pt, ct = outcome["pt"], outcome["ct"]
        if outcome["status"] == "ok":
            await mcp_meta.record(user_id, endpoint["node"], public_model, outcome["meta"], pt, ct)
        await _audit_complete(audit, {"usage": {"prompt_tokens": pt, "completion_tokens": ct}}, pt, ct,
                              "completed" if outcome["status"] == "ok" else outcome["status"])
        await _deregister_active_request(request_id)
        await _log_usage_to_db(user_id=user_id, api_key_id=key_id, request_id=request_id, model=public_model,
                               moe_mode=stage, prompt_tokens=pt, completion_tokens=ct, status=outcome["status"],
                               session_id=session_id, latency_ms=round((time.monotonic() - started) * 1000))
        if (pt or ct) and not endpoint.get("_user_conn"):
            await _increment_user_budget(user_id, pt + ct, prompt_tokens=pt, completion_tokens=ct)

    def settle(result: dict) -> None:
        outcome["text"] = result["result"]
        outcome["pt"], outcome["ct"] = normalize_usage(result.get("usage") or {}, prompt, result["result"])
        outcome["meta"] = mcp_meta.clean_meta(result.get("meta"))
        outcome["status"] = "ok"

    if not body.get("stream"):
        try:
            settle(await call())
        except asyncio.CancelledError:
            outcome["status"] = "cancelled"
            raise
        except mcp_model_client.McpModelError as exc:
            code, message = _public_error(exc, endpoint["node"], endpoint["model"])
            outcome["status"] = "timeout" if code == "mcp_timeout" else "error"
            return JSONResponse(error_body(api, request_id, code, message),
                                status_code=_ERROR_STATUS.get(code, 502), headers=headers)
        finally:
            await asyncio.shield(account())
        headers.update(mcp_meta.header_values(outcome["meta"]))
        return JSONResponse(build_response(api, request_id, public_model, outcome["text"], outcome["pt"],
                                           outcome["ct"], outcome["meta"]), headers=headers)

    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

    async def stream():
        task = asyncio.create_task(call())
        try:
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=KEEPALIVE_S)
                if not done:
                    yield _keepalive(api)
            try:
                settle(task.result())
            except mcp_model_client.McpModelError as exc:
                code, message = _public_error(exc, endpoint["node"], endpoint["model"])
                outcome["status"] = "timeout" if code == "mcp_timeout" else "error"
                yield _stream_error(api, request_id, code, message)
                return
            for event in stream_events(api, request_id, public_model, outcome["text"], outcome["pt"],
                                       outcome["ct"], include_usage, outcome["meta"]):
                yield event
        except asyncio.CancelledError:
            outcome["status"] = "cancelled"
            raise
        finally:
            if not task.done():
                # Client went away: stop waiting for the harness. asyncio.wait never raises the
                # task's own exception, and an outer cancellation still propagates.
                task.cancel()
                task.add_done_callback(lambda t: t.cancelled() or t.exception())
                await asyncio.wait({task}, timeout=5)
            await asyncio.shield(account())

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={**headers, "X-Accel-Buffering": "no", "Cache-Control": "no-cache"})
