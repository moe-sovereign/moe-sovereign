"""Authenticated native inference with a client-owned conversation and tool loop."""
from __future__ import annotations

import json
import time
from contextlib import AsyncExitStack

import anyio
import httpx
from starlette.responses import JSONResponse, Response, StreamingResponse

from config import API_TYPE_MAP, INFERENCE_DEFAULT_TIMEOUT, TIMEOUT_MAP, TOKEN_MAP, URL_MAP, rate_limits_to_list
from services import mcp_model_registry
from services.routing import _resolve_template_selection
from services.rate_limiter import throttle
from services.inference import _audit_create, _audit_complete
from metrics import PROM_NATIVE_UNKNOWN
from services.pipeline.native_context import enrich_native_messages, has_reference, looks_unknown, recheck_payload
from services.pipeline.native_writeback import NativeWriteback
from services.pipeline.upstream_errors import map_native_upstream_error
from services.sovereignty import EgressDenied, assert_egress_allowed, resolve_local_only
from services.tracking import (
    _register_active_request, _deregister_active_request, _log_usage_to_db, _increment_user_budget,
    _record_stage,
)

def _native_candidates(model: str, node: str | None, user_ctx: dict, permissions: dict) -> list[dict]:
    """Every endpoint that may serve ``model`` for this principal, in precedence order.

    Exact grants precede wildcard grants; private connections belong to this principal and
    follow the grants. With ``node`` set only that host can match (pinned address).
    """
    found: list[dict] = []
    grants = permissions.get("model_endpoint") or []
    mcp_servers = mcp_model_registry.snapshot()
    for candidate in (model, "*"):
        for grant in grants:
            allowed, _, host = grant.partition("@")
            if allowed != candidate or (node is not None and node != host):
                continue
            if host in URL_MAP:
                found.append({"model": model, "node": host, "url": URL_MAP[host], "token": TOKEN_MAP.get(host, "ollama"),
                              "api_type": API_TYPE_MAP.get(host, "ollama"), "timeout": TIMEOUT_MAP.get(host, INFERENCE_DEFAULT_TIMEOUT)})
            elif host in mcp_servers:
                # A wildcard grant only covers models the server lists (floating requests);
                # a pinned model@server address may name any model the harness accepts.
                if candidate == "*" and node is None and model not in mcp_servers[host]["models"]:
                    continue
                found.append(mcp_model_registry.endpoint_for(host, model))
    try:
        connections = json.loads(user_ctx.get("user_connections_json") or "{}")
    except (ValueError, TypeError):
        return found
    for host, connection in connections.items():
        if node is not None:
            if node != host:
                continue
        elif model not in [m.get("id") if isinstance(m, dict) else m for m in connection.get("models_cache", [])]:
            continue
        api_type = connection.get("api_type", "openai")
        if api_type == "mcp":
            # Fail closed: the feature grant is re-checked per request, not only when the
            # connection was created (moe-admin also drops such entries from the projection).
            if not mcp_connections_allowed(user_ctx, permissions):
                continue
            found.append({"model": model, "node": host, "url": connection["url"], "token": connection.get("api_key") or "",
                          "api_type": "mcp", "timeout": float(connection.get("timeout") or 600),
                          "mcp": connection.get("mcp_config") or {},
                          "rate_limit_config": connection.get("rate_limit_config") or {}, "_user_conn": True})
            continue
        found.append({"model": model, "node": host, "url": connection["url"], "token": connection.get("api_key") or "ollama",
                      "api_type": api_type, "timeout": connection.get("timeout", INFERENCE_DEFAULT_TIMEOUT),
                      "rate_limit_config": connection.get("rate_limit_config") or {}, "_user_conn": True})
    return found


MCP_CONNECTIONS_FEATURE = "mcp_connections"


def _is_mcp_node(node: str, user_ctx: dict) -> bool:
    """True when ``node`` names an admin MCP model server or a private MCP connection."""
    if node in mcp_model_registry.snapshot():
        return True
    try:
        connections = json.loads(user_ctx.get("user_connections_json") or "{}")
    except (ValueError, TypeError):
        return False
    return (connections.get(node) or {}).get("api_type") == "mcp"


def mcp_connections_allowed(user_ctx: dict, permissions: dict) -> bool:
    """Private MCP model connections need the admin role or the ``mcp_connections`` feature."""
    return bool(user_ctx.get("is_admin")) or MCP_CONNECTIONS_FEATURE in (permissions.get("feature") or [])


def egress_allowed(endpoint: dict, local_only: bool) -> bool:
    """local_only check for one endpoint.

    An MCP model endpoint is local only as a URL: the harness behind it calls a
    cloud subscription model, so it can never satisfy local_only (fail closed).
    """
    if local_only and endpoint.get("api_type") == "mcp":
        return False
    try:
        assert_egress_allowed(endpoint["url"], local_only)
    except EgressDenied:
        return False
    return True


def resolve_native_endpoint(model: str, node: str | None, user_ctx: dict, permissions: dict) -> dict | None:
    """First matching endpoint (static precedence). Floating requests use resolve_native_floating."""
    candidates = _native_candidates(model, node, user_ctx, permissions)
    return candidates[0] if candidates else None


async def _conn_marked_down(user_id: str, name: str) -> bool:
    """True when the admin health loop last saw this private connection fail.

    Unknown state (no key, no Valkey) counts as healthy: a missing signal must not
    remove the only endpoint.
    """
    import state
    cli = getattr(state, "redis_client", None)
    if cli is None or not user_id:
        return False
    try:
        val = await cli.get(f"moe:conn_health:{user_id}:{name}")
    except Exception:
        return False
    if isinstance(val, bytes):
        val = val.decode()
    return val == "0"


async def resolve_native_floating(model: str, node: str | None, user_ctx: dict, permissions: dict,
                                  user_id: str = "") -> dict | None:
    """Pick the endpoint for a model that is reachable through several APIs.

    A pinned ``model@node`` request, or a model with a single candidate, resolves exactly
    like resolve_native_endpoint. With several candidates (``model`` without ``@node``):

    1. drop candidates that are not allowed under local_only, whose live model list lacks
       the model, or whose private connection the health loop marked down;
    2. prefer admin inference hosts, chosen by _select_node (blocked/floating-disabled
       hosts, warm model, lowest load, sticky session, sleeping hosts last);
    3. otherwise rotate over the remaining private connections (Valkey round-robin);
    4. if nothing survives, fall back to the static first candidate (liveness over strictness).
    """
    await mcp_model_registry.refresh()
    candidates = _native_candidates(model, node, user_ctx, permissions)
    if node is not None or len(candidates) < 2:
        return candidates[0] if candidates else None
    from services.inference import _get_available_models, _select_node
    import state
    local_only = resolve_local_only(permissions, user_ctx)
    usable: list[dict] = []
    for cand in candidates:
        if not egress_allowed(cand, local_only):
            continue
        if cand.get("api_type") == "mcp" and not cand.get("_user_conn"):
            pass  # listed models were already checked in _native_candidates
        elif cand.get("_user_conn"):
            if await _conn_marked_down(user_id, cand["node"]):
                continue
        else:
            listed = await _get_available_models(cand["node"])
            if listed is not None and model not in listed:
                continue
        usable.append(cand)
    if not usable:
        return candidates[0]
    admin = [c for c in usable if not c.get("_user_conn")]
    if admin:
        picked = await _select_node(model, [c["node"] for c in admin], user_id=user_id)
        name = picked.get("name") if isinstance(picked, dict) else ""
        for cand in admin:
            if cand["node"] == name:
                return cand
        return admin[0]
    if len(usable) == 1:
        return usable[0]
    index = 0
    cli = getattr(state, "redis_client", None)
    if cli is not None:
        try:
            index = int(await cli.incr(f"moe:float_rr:{user_id}:{model}")) % len(usable)
            await cli.expire(f"moe:float_rr:{user_id}:{model}", 86400)
        except Exception:
            index = 0
    return usable[index]


async def explicit_native_request(request, body: dict, user_ctx: dict, request_id: str, session_id, *, api: str):
    """Only explicit native addresses opt the Messages and Responses facades out of template routing."""
    model = body.get("model", "")
    if not isinstance(model, str) or "@" not in model:
        return None
    policy_set = user_ctx.get("native_context_mode") in ("raw", "enriched")
    model_name, _, node = model.rpartition("@")
    await mcp_model_registry.refresh()
    if not policy_set and not _is_mcp_node(node, user_ctx):
        return None
    if _resolve_template_selection(user_ctx.get("permissions_json", "{}"), model,
                                   user_ctx.get("user_templates_json", "{}")).get("template"):
        return None
    permissions = json.loads(user_ctx.get("permissions_json") or "{}")
    endpoint = resolve_native_endpoint(model_name, node, user_ctx, permissions)
    if not endpoint:
        return JSONResponse({"error": {"code": "model_not_authorized",
                                      "message": "Native model or node is not granted"}}, status_code=403)
    if api == "anthropic":
        from services.cc_fastpath import requires_precision_pipeline
        if requires_precision_pipeline(body):
            return JSONResponse({"error": {"code": "precision_pipeline_required",
                                          "message": "This request requires the MoE precision pipeline."}}, status_code=422)
    return await forward_native(request, body, endpoint, user_ctx, permissions, request_id, session_id, api=api)


def _shared_responses_state(body: dict) -> bool:
    """Shared backend credentials may carry self-contained turns, never provider-owned state."""
    if any(body.get(k) for k in ("store", "background", "conversation", "previous_response_id", "prompt")):
        return True

    def client_tool(tool):
        if not isinstance(tool, dict):
            return False
        if tool.get("type") == "namespace":
            return all(client_tool(child) for child in tool.get("tools") or [])
        return tool.get("type") in ("function", "custom") or (
            tool.get("type") == "tool_search" and tool.get("execution") == "client"
        )

    if not all(client_tool(t) for t in (body.get("tools") or [])):
        return True
    items = body.get("input")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or item.get("type") == "item_reference":
                return True
            blocks = item.get("content") or item.get("output")
            if isinstance(blocks, list) and any(isinstance(b, dict) and b.get("file_id") for b in blocks):
                return True
    return False


async def _recheck_unknown(client, url: str, headers: dict, payload: dict, parsed: dict, usage: dict):
    """Ask once more when a short non-streamed answer gives up although facts were attached.

    Returns (raw bytes, parsed response) of the second answer, or None to keep the first one.
    A streamed answer cannot be taken back once the client has seen it, so only the non-streaming
    path retries; the streaming path just counts the case.
    """
    choice = (parsed.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    answer = message.get("content") or ""
    if message.get("tool_calls") or choice.get("finish_reason") != "stop" or not looks_unknown(answer):
        return None
    PROM_NATIVE_UNKNOWN.labels(action="retried").inc()
    try:
        r = await client.post(url, headers=headers, json=recheck_payload(payload, answer))
        r.raise_for_status()
        second = r.json()
    except (httpx.HTTPError, ValueError):
        PROM_NATIVE_UNKNOWN.labels(action="unchanged").inc()
        return None
    new = ((second.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if not new.strip() or looks_unknown(new):
        PROM_NATIVE_UNKNOWN.labels(action="unchanged").inc()
        return None
    PROM_NATIVE_UNKNOWN.labels(action="improved").inc()
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        usage[key] = int(usage.get(key) or 0) + int((second.get("usage") or {}).get(key) or 0)
    return r.content, second


async def forward_native(request, body: dict, endpoint: dict, user_ctx: dict, permissions: dict,
                         request_id: str, session_id: str | None, *, api: str = "openai"):
    # MCP model endpoints have no legacy passthrough, so a key without a native
    # context policy uses them in "raw" mode.
    mode = user_ctx.get("native_context_mode") or "raw"
    if mode not in ("raw", "enriched"):
        mode = "raw"
    user_id = user_ctx["user_id"]
    key_id = user_ctx.get("key_id", "")
    public_model = body["model"]
    local_only = resolve_local_only(permissions, user_ctx)
    from services import free_policy
    if free_policy.resolve_free_only(permissions, user_ctx) and not free_policy.endpoint_is_free(
            endpoint["model"], endpoint["node"], free_policy.connections_of(user_ctx), URL_MAP,
            free_policy.is_local_url):
        return JSONResponse({"error": {"code": free_policy.ERR_CODE,
                                       "message": free_policy.denied_message(f"{endpoint['model']}@{endpoint['node']}")}},
                            status_code=403)
    if endpoint.get("api_type") == "mcp":
        if not egress_allowed(endpoint, local_only):
            return JSONResponse({"error": {"code": "local_only_violation",
                                           "message": "local_only routing: MCP model endpoints call external models"}},
                                status_code=403)
        from services.pipeline.mcp_native import forward_mcp
        return await forward_mcp(request, body, endpoint, user_ctx, permissions, request_id, session_id,
                                 api=api, mode=mode)
    try:
        assert_egress_allowed(endpoint["url"], local_only)
    except EgressDenied as exc:
        return JSONResponse({"error": {"code": "local_only_violation", "message": str(exc)}}, status_code=403)

    # Same-wire forwarding preserves provider extensions, content blocks and tool IDs.
    # An Anthropic-only node needs a Messages client for an unmodified conversation.
    if api != "anthropic" and endpoint.get("api_type") == "anthropic":
        return JSONResponse({"error": {"code": "native_protocol_mismatch",
                                      "message": "Use the Messages API for an Anthropic-only native node."}},
                            status_code=422)
    if api == "responses" and not endpoint.get("_user_conn") and _shared_responses_state(body):
        return JSONResponse({"error": {"code": "native_stateless_required",
                                      "message": "Shared inference nodes require self-contained Responses input and client tools."}},
                            status_code=422)
    writeback = None
    if mode == "enriched":
        writeback = NativeWriteback.for_request(body, api, user_id)
        # Stage trace feeds the live-monitoring diagram (agent branch); the
        # request id is the chat_id registered below.
        await _record_stage(request_id, "tool_entry", "started", "native_enriched")
        body = await enrich_native_messages(body, model=endpoint["model"], user_id=user_id,
                                            permissions=permissions, api=api, trace_id=request_id)
        await _record_stage(request_id, "tool_model_call", "started", endpoint["model"])
    facts_attached = mode == "enriched" and has_reference(body)
    payload = {**body, "model": endpoint["model"]}
    for field in ("no_cache", "max_agentic_rounds"):
        payload.pop(field, None)
    headers = {"Authorization": f"Bearer {endpoint['token']}"}
    if api == "anthropic":
        path = "/v1/messages"
        headers["x-api-key"] = endpoint["token"]
        headers["anthropic-version"] = request.headers.get("anthropic-version", "2023-06-01")
        if "anthropic-beta" in request.headers:
            headers["anthropic-beta"] = request.headers["anthropic-beta"]
    elif api == "responses":
        path = "/v1/responses"
        if not endpoint.get("_user_conn"):
            payload["store"] = False
    else:
        path = "/v1/chat/completions"
        if payload.get("stream"):
            # Request usage for key budgets. Suppress this extra event for clients
            # that did not ask for it; the conversation payload stays untouched.
            payload["stream_options"] = {**(payload.get("stream_options") or {}), "include_usage": True}
    url = endpoint["url"].rstrip("/").removesuffix("/v1") + path
    limits = rate_limits_to_list((endpoint.get("rate_limit_config") or {}).get("limits", []))
    await throttle(endpoint["node"], stage="native_dispatch", limit=limits or None,
                   key=f"user-conn:{user_id}:{endpoint['node']}" if limits else None)
    started = time.monotonic()
    stage = "native_" + mode
    await _register_active_request(chat_id=request_id, user_id=user_id, model=public_model, moe_mode=stage,
                                   req_type="native", backend_model=endpoint["model"], backend_host=endpoint["node"],
                                   api_key_id=key_id, client_ip=request.client.host if request.client else "")
    audit = _audit_create(session_id or "", request_id, endpoint["model"], url, stage, payload)
    stack = AsyncExitStack()
    usage = {}
    status = "error"

    finished = False

    async def finish():
        nonlocal finished
        if finished:
            return
        finished = True
        with anyio.CancelScope(shield=True):
            await close_and_account()

    async def close_and_account():
        await stack.aclose()
        if mode == "enriched":
            await _record_stage(request_id, "tool_model_call", "done")
        if facts_attached and payload.get("stream") and writeback and looks_unknown(writeback.answer()):
            PROM_NATIVE_UNKNOWN.labels(action="streaming").inc()
        if writeback:
            writeback.store(chat_id=request_id, model=endpoint["model"], session_id=session_id or "",
                            api_key_id=key_id)
        prompt = usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
        completion = usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
        await _audit_complete(audit, {"usage": usage}, prompt, completion, "completed" if status == "ok" else status)
        await _deregister_active_request(request_id)
        await _log_usage_to_db(user_id=user_id, api_key_id=key_id, request_id=request_id, model=public_model,
                               moe_mode=stage, prompt_tokens=prompt, completion_tokens=completion, status=status,
                               session_id=session_id, latency_ms=round((time.monotonic() - started) * 1000))
        if (prompt or completion) and not endpoint.get("_user_conn"):
            await _increment_user_budget(user_id, prompt + completion, prompt_tokens=prompt, completion_tokens=completion)

    async def stream(upstream):
        nonlocal status
        failed_event = False
        try:
            async for line in upstream.aiter_lines():
                if line.startswith("data:") and line[5:].strip() != "[DONE]":
                    try:
                        event = json.loads(line[5:])
                        if event.get("error") or event.get("type") in ("error", "response.failed"):
                            failed_event = True
                        elif writeback:
                            writeback.feed_event(event)
                        details = event.get("response") or event.get("message") or {}
                        usage.update(event.get("usage") or details.get("usage") or {})
                    except (ValueError, AttributeError, TypeError):
                        pass
                    else:
                        if (api == "openai" and event.get("choices") == [] and event.get("usage")
                                and not (body.get("stream_options") or {}).get("include_usage")):
                            continue
                yield line + "\n"
            status = "error" if failed_event else "ok"
        finally:
            await finish()

    stream_owns_cleanup = False
    try:
        client = await stack.enter_async_context(httpx.AsyncClient(
            timeout=float(endpoint.get("timeout", INFERENCE_DEFAULT_TIMEOUT)), follow_redirects=False,
        ))
        upstream = await stack.enter_async_context(client.stream("POST", url, headers=headers, json=payload))
        upstream.raise_for_status()
        response_headers = {"X-MoE-Native-Context": mode}
        if payload.get("stream"):
            response = StreamingResponse(stream(upstream), media_type="text/event-stream",
                                         headers={**response_headers, "X-Accel-Buffering": "no"}, background=finish)
            stream_owns_cleanup = True
            return response
        data = await upstream.aread()
        parsed = upstream.json()
        usage.update(parsed.get("usage") or {})
        if facts_attached and api == "openai":
            retry = await _recheck_unknown(client, url, headers, payload, parsed, usage)
            if retry is not None:
                data, parsed = retry
        if writeback:
            writeback.feed_response(parsed)
        status = "ok"
        return Response(data, status_code=upstream.status_code, media_type="application/json", headers=response_headers)
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        mapped = map_native_upstream_error(exc, node=endpoint["node"], model=endpoint["model"])
        if mapped is None:
            raise
        failed = JSONResponse(mapped.body(request_id), status_code=mapped.status_code)
        retry_after = exc.response.headers.get("retry-after") if isinstance(exc, httpx.HTTPStatusError) else None
        if retry_after:
            failed.headers["Retry-After"] = retry_after
        return failed
    finally:
        if not stream_owns_cleanup:
            await finish()
