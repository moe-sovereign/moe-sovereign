"""routes/models.py — GET /v1/models model-listing endpoint."""

import asyncio
import hashlib
import json
import re
import os
import logging
import time
from typing import Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("MOE-SOVEREIGN")

# Per-node model-listing cache: {node: (monotonic_ts, [model_ids])}
# Shared across all /v1/models requests so wildcard node listings are not
# re-fetched on every call — particularly important for paid cloud endpoints.
_node_listing_cache: dict = {}
_NODE_LISTING_TTL = 60.0  # seconds

from config import (
    CLAUDE_CODE_MODELS, CLAUDE_CODE_TOOL_MODEL,
    INFERENCE_SERVERS_LIST, URL_MAP, TOKEN_MAP,
    MODES, _model_display_name,
)
from services import mcp_meta, mcp_model_registry
from services.auth import _extract_api_key, _validate_api_key
from services import free_policy
from services.pipeline import rotor
from services.pipeline.native_proxy import egress_allowed, mcp_connections_allowed
from services.routing import _resolve_template_selection
from services.templates import _read_expert_templates


def _template_context_length(template: dict) -> Optional[int]:
    """Return the largest explicitly configured context window in a template."""
    windows: list[int] = []
    for field in ("planner_num_ctx", "judge_num_ctx", "tool_expert_num_ctx"):
        try:
            value = int(template.get(field) or 0)
            if value > 0:
                windows.append(value)
        except (TypeError, ValueError):
            pass
    for category in (template.get("experts") or {}).values():
        if not isinstance(category, dict):
            continue
        try:
            value = int(category.get("context_window") or 0)
            if value > 0:
                windows.append(value)
        except (TypeError, ValueError):
            pass
    return max(windows) if windows else None


def _template_model_entry(template_id: str, template: dict, created: int) -> dict:
    model_id = template.get("name") or template_id
    description = template.get("description") or model_id
    entry = {
        "id": model_id,
        "object": "model",
        "owned_by": "moe-sovereign",
        "created": created,
        "description": description,
        "display_name": _model_display_name(model_id, description),
    }
    context_length = _template_context_length(template)
    if context_length:
        # Different OpenAI-compatible clients use either spelling.
        entry["context_length"] = context_length
        entry["context_window"] = context_length
    return entry


async def _context_window_for_model(model_id: str) -> Optional[int]:
    """Look up context_window from model_metadata for a given model ID."""
    try:
        from admin_ui.database import _get_pool
        from psycopg.rows import dict_row as _dict_row
        async with _get_pool().connection() as conn:
            async with conn.cursor(row_factory=_dict_row) as cur:
                await cur.execute(
                    "SELECT context_window FROM model_metadata WHERE model_id = %s", (model_id,)
                )
                row = await cur.fetchone()
                if row and row["context_window"] and row["context_window"] > 4096:
                    return row["context_window"]
    except Exception:
        pass
    return None


async def _get_public_models(created: int) -> list:
    """Return all models from model_metadata for unauthenticated /v1/models calls."""
    try:
        from admin_ui.database import _get_pool
        from psycopg.rows import dict_row as _dict_row
        async with _get_pool().connection() as conn:
            async with conn.cursor(row_factory=_dict_row) as cur:
                await cur.execute(
                    "SELECT model_id, context_window FROM model_metadata WHERE context_window > 4096 ORDER BY model_id"
                )
                rows = await cur.fetchall()
        result = []
        for r in rows:
            # model_metadata also holds model@connection rows of private user connections
            # (the indexer covers them); without a key only global nodes may be listed.
            suffix = r["model_id"].rsplit("@", 1)[1] if "@" in r["model_id"] else None
            if suffix is not None and suffix not in URL_MAP:
                continue
            entry: dict = {
                "id":             r["model_id"],
                "object":         "model",
                "owned_by":       "moe-sovereign",
                "created":        created,
                "context_length": r["context_window"],
            }
            result.append(entry)
        return result
    except Exception as _e:
        logger.warning("_get_public_models failed: %s", _e)
    return []

_FREE_ID_SUFFIXES = (":free", "-free")
_FREE_BADGE = re.compile(r"\[[^\]]*\bfree\b", re.I)


def _is_free(model_id: str, tags) -> bool:
    base = (model_id or "").rsplit("@", 1)[0]
    return "free" in {str(t).lower() for t in tags or []} or base.endswith(_FREE_ID_SUFFIXES)


def _tag_entry(entry: dict, source: str, tags=None, free=None) -> dict:
    """Mark where a /v1/models entry comes from (moe.source: connection, endpoint, mcp, mode, local) and
    whether it is free, so a client can filter. Free is taken from the tags of the connection's model cache
    or from the model id (":free" / "-free"); it is never guessed otherwise. ``free=False`` overrides both."""
    moe = entry.setdefault("moe", {})
    moe["source"] = source
    tag_list = [str(t) for t in (tags if tags is not None else entry.get("tags") or [])]
    free = _is_free(entry.get("id", ""), tag_list) if free is None else free
    if not free:
        tag_list = [t for t in tag_list if t.lower() != "free"]
    if free and "free" not in {t.lower() for t in tag_list}:
        tag_list.append("free")
    if tag_list:
        entry["tags"] = tag_list
    if free:
        moe["free"] = True
        for key in ("display_name", "name"):
            if entry.get(key) and not _FREE_BADGE.search(entry[key]):
                entry[key] = f"{entry[key]} [free]"
    return entry


def _rotor_entry(model_id: str, created: int, mode: str, description: str, providers: list, models: int) -> dict:
    entry = {"id": model_id, "object": "model", "owned_by": "moe-sovereign", "created": created,
             "description": description, "display_name": _model_display_name(model_id, description)}
    _tag_entry(entry, "rotor", ["free"])
    entry["moe"].update({"rotor": mode, "providers": providers, "models": models})
    return entry


def _rotor_entries(user_ctx: dict, perms: dict, created: int) -> list:
    """``moe-rotor`` and ``<model>@rotor`` for every model at least two connections offer free."""
    from services.sovereignty import resolve_local_only
    local_only = resolve_local_only(perms, user_ctx)
    pool = rotor.build_pool(user_ctx, egress_ok=lambda ep: egress_allowed(ep, local_only))
    if not pool:
        return []
    providers = sorted({c.conn for c in pool})
    out = [_rotor_entry(rotor.ROTOR_MODEL, created, "diverse",
                        "Spreads each request over all free models of all your connections",
                        providers, len(pool))]
    for rep, conns in rotor.groups(pool):
        members = rotor.same_model_pool(pool, rep)
        out.append(_rotor_entry(f"{rep}@{rotor.ROTOR_NODE}", created, "same",
                                f"{rep}: spreads requests over {len(conns)} providers that offer it free",
                                sorted({c.conn for c in members}), len(members)))
    return out


def _group_entries(user_ctx: dict, perms: dict, created: int) -> list:
    """``<slug>@group`` for every enabled model group that has a model a request may reach."""
    from services import model_groups
    try:
        conns = json.loads(user_ctx.get("user_connections_json") or "{}")
        rows = json.loads(user_ctx.get("user_model_groups_json") or "[]")
    except (ValueError, TypeError):
        return []
    key_free_only = free_policy.resolve_free_only(perms, user_ctx)
    from services.sovereignty import resolve_local_only
    reachable = None
    if resolve_local_only(perms, user_ctx):         # a local-only key reaches only the members its egress rules allow
        reachable = {c.key for c in rotor.build_pool(user_ctx, egress_ok=lambda ep: egress_allowed(ep, True),
                                                     free_only=False)}
    out = []
    for group in model_groups.resolve(conns, rows):
        if not group.enabled:
            continue
        free_only = group.free_only or key_free_only
        usable = [m for m in group.members if m.free] if free_only else list(group.members)
        if reachable is not None:
            usable = [m for m in usable if m.ref in reachable]
        if not usable:
            continue
        what = "free models" if free_only else "models"
        desc = group.description or f"{group.name}: spreads requests over {len(usable)} {what} of your connections"
        entry = {"id": group.model_id, "object": "model", "owned_by": "moe-sovereign", "created": created,
                 "description": desc, "display_name": _model_display_name(group.model_id, desc)}
        _tag_entry(entry, "group", ["free"] if free_only else [], free=free_only)
        entry["moe"].update({"group": group.kind, "auto_key": group.auto_key, "models": len(usable),
                             "providers": sorted({m.conn for m in usable}), "free_only": free_only})
        out.append(entry)
    return out


def _free_only_filter(entries: list, user_ctx: dict, is_local) -> list:
    """Entries a ``free_only`` key may call: ``model@node`` rules of services/free_policy.py."""
    conns = free_policy.connections_of(user_ctx)
    out = []
    for entry in entries:
        model, sep, node = entry["id"].rpartition("@")
        if sep and free_policy.endpoint_is_free(model, node, conns, URL_MAP, is_local):
            out.append(entry)
    return out


def _public_models_mode() -> str:
    mode = os.getenv("PUBLIC_MODELS_MODE", "local").strip().lower()
    return mode if mode in ("local", "none", "metadata") else "local"


async def _public_local_models(created: int) -> list:
    """Models served by the globally configured inference nodes (live), for callers without an API key.
    Sleeping or unreachable nodes are left out; nothing from user connections or model_metadata."""
    api_types = {s["name"]: s.get("api_type", "ollama") for s in INFERENCE_SERVERS_LIST}

    async def one(node: str) -> list:
        try:
            if await _node_hidden(node):
                return []
            ids = await _node_model_ids(node)
            loaded = await _node_loaded_ctx(node)
        except Exception:  # noqa: BLE001 - an unreachable node simply has no public models
            return []
        remembered = await _remembered_ctx(node)
        out = []
        for name in ids:
            entry: dict = {"id": f"{name}@{node}", "object": "model", "owned_by": "moe-sovereign",
                           "created": created, "description": f"Direkt via {node}",
                           "display_name": f"{name} ({node})"}
            ctx, source = loaded.get(name), "loaded"
            if not ctx:
                ctx, source = remembered.get(name), "last-loaded"
            if ctx:
                entry["context_length"] = entry["context_window"] = ctx
                entry["context_source"] = source
            out.append(_tag_entry(entry, "local"))
        return out

    nodes = [n for n in URL_MAP if api_types.get(n, "ollama") != "mcp"]
    return [e for part in await asyncio.gather(*(one(n) for n in nodes)) for e in part]


async def _public_models_response(created: int) -> list:
    """PUBLIC_MODELS_MODE: local (default) = local nodes only, none = empty, metadata = former model_metadata dump."""
    mode = _public_models_mode()
    if mode == "none":
        return []
    if mode == "metadata":
        return await _get_public_models(created)
    return await _public_local_models(created)


def _connection_model_entry(conn_name: str, cm, created: int) -> Optional[dict]:
    """One /v1/models entry of a user connection's models_cache (shared by the list and /v1/models/{id})."""
    if isinstance(cm, dict):
        raw, tags = cm.get("id") or "", cm.get("tags") or []
    else:
        raw, tags = str(cm), []
    base = raw.rsplit("@", 1)[0] if "@" in raw else raw
    if not base:
        return None
    # Evidence from the provider's price list (see admin_ui/model_pricing.py): a high-confidence "paid" verdict beats
    # a ":free" id. An explicit "free" tag is the user's decision (free tiers are not in price lists) and stays.
    info = cm.get("free_info") if isinstance(cm, dict) and isinstance(cm.get("free_info"), dict) else None
    paid = bool(info and info.get("confidence") == "high" and info.get("value") is False
                and "free" not in {str(t).lower() for t in tags})
    disp = f"{base} [{', '.join(tags)}]" if tags else base
    entry: dict = {
        "id": f"{base}@{conn_name}", "object": "model", "owned_by": "moe-sovereign", "created": created,
        "name": disp, "display_name": disp,
        "description": f"Via {conn_name}" + (f" [{', '.join(tags)}]" if tags else ""),
    }
    ctx = cm.get("context_window") if isinstance(cm, dict) else None
    if isinstance(ctx, (int, float)) and ctx > 0:
        entry["context_length"] = entry["context_window"] = int(ctx)
        entry["context_source"] = "connection"
    entry = _tag_entry(entry, "connection", tags, free=False if paid else None)
    if info and info.get("value") is not None:
        entry["moe"]["free_info"] = {k: info[k] for k in ("value", "confidence", "source", "conflict") if k in info}
    price = cm.get("pricing") if isinstance(cm, dict) and isinstance(cm.get("pricing"), dict) else None
    if price and (price.get("input") is not None or price.get("output") is not None):
        entry["moe"]["pricing"] = {"input": price.get("input"), "output": price.get("output"),
                                   "unit": "usd_per_1m_tokens"}
    return entry


# Per-node loaded-context cache: {node: (monotonic_ts, {model_name: num_ctx})}
_node_loaded_ctx_cache: dict = {}
_NODE_LOADED_CTX_TTL = 30.0  # seconds — a reload may change the allocation


# Failed listings are remembered too: an unreachable node must not cost a timeout per request.
_node_listing_failed: dict = {}


async def _node_asleep(node: str) -> bool:
    """True when power management already knows that the node's host is not serving."""
    from services import host_wake
    import state as _state
    state_name = await host_wake.node_state(getattr(_state, "redis_client", None), node)
    return state_name in host_wake.ASLEEP_STATES


async def _node_model_ids(node: str) -> list:
    """List the model IDs a configured node serves (60s cached)."""
    now = time.monotonic()
    cached = _node_listing_cache.get(node)
    if cached and (now - cached[0]) < _NODE_LISTING_TTL:
        return cached[1]
    failed = _node_listing_failed.get(node)
    if (failed and (now - failed) < _NODE_LISTING_TTL) or await _node_asleep(node):
        raise ConnectionError(f"node '{node}' is not serving")
    base = URL_MAP[node].rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {TOKEN_MAP.get(node, 'ollama')}"}
    api_type = {s["name"]: s.get("api_type", "ollama") for s in INFERENCE_SERVERS_LIST}.get(node, "ollama")
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            if api_type == "ollama":
                r = await client.get(f"{base}/api/tags", headers=headers)
                models = [m["name"] for m in (r.json().get("models") or [])] if r.status_code == 200 else []
            else:
                r = await client.get(f"{base}/v1/models", headers=headers)
                models = [m["id"] for m in (r.json().get("data") or [])] if r.status_code == 200 else []
    except Exception:
        _node_listing_failed[node] = now
        raise
    _node_listing_failed.pop(node, None)
    _node_listing_cache[node] = (now, models)
    return models


_LOADED_CTX_KEY = "moe:loaded_ctx:{node}"
_LOADED_CTX_KEEP_S = 30 * 86400
_remembered_ctx_cache: dict = {}
_REMEMBERED_TTL = 30.0


async def _remember_loaded_ctx(node: str, loaded: dict) -> None:
    """Keep the last context each model was seen loaded with, so a model that is unloaded right now still
    reports what it will most likely be loaded with, not the GGUF training maximum. Never raises."""
    import state as _state
    cli = getattr(_state, "redis_client", None)
    if not cli or not loaded:
        return
    try:
        key = _LOADED_CTX_KEY.format(node=node)
        await cli.hset(key, mapping={str(k): int(v) for k, v in loaded.items()})
        await cli.expire(key, _LOADED_CTX_KEEP_S)
        _remembered_ctx_cache.pop(node, None)
    except Exception as exc:  # noqa: BLE001
        logger.debug("remember loaded ctx failed for %s: %s", node, exc)


async def _remembered_ctx(node: str) -> dict:
    import state as _state
    now = time.monotonic()
    hit = _remembered_ctx_cache.get(node)
    if hit and now - hit[0] < _REMEMBERED_TTL:
        return hit[1]
    out: dict = {}
    cli = getattr(_state, "redis_client", None)
    if cli:
        try:
            raw = await cli.hgetall(_LOADED_CTX_KEY.format(node=node)) or {}
            for k, v in raw.items():
                k = k.decode() if isinstance(k, bytes) else k
                try:
                    out[k] = int(v)
                except (TypeError, ValueError):
                    continue
        except Exception as exc:  # noqa: BLE001
            logger.debug("read remembered ctx failed for %s: %s", node, exc)
    _remembered_ctx_cache[node] = (now, out)
    return out


async def _actual_ctx(node: str, model: str) -> tuple[Optional[int], str]:
    """(context, source): the allocation the model is loaded with now ("loaded") or was last seen loaded with
    ("last-loaded"). (None, "") when MoE has never seen it loaded."""
    ctx = (await _node_loaded_ctx(node)).get(model)
    if ctx:
        return ctx, "loaded"
    ctx = (await _remembered_ctx(node)).get(model)
    return (ctx, "last-loaded") if ctx else (None, "")


async def _node_loaded_ctx(node: str) -> dict:
    """Return {model_name: allocated num_ctx} for models currently loaded on an Ollama node.

    Uses /api/ps, i.e. the context the model was actually loaded with (not the
    GGUF training maximum). OpenAI-compatible clients such as Hermes read
    ``context_length`` from /v1/models; without it they fall back to a default
    window. Returns {} for unknown/non-Ollama nodes or on any error.
    """
    if node not in URL_MAP:
        return {}
    api_type = {s["name"]: s.get("api_type", "ollama") for s in INFERENCE_SERVERS_LIST}.get(node, "ollama")
    if api_type != "ollama":
        return {}
    now = time.monotonic()
    cached = _node_loaded_ctx_cache.get(node)
    if cached and (now - cached[0]) < _NODE_LOADED_CTX_TTL:
        return cached[1]
    loaded: dict = {}
    if await _node_asleep(node):
        return loaded
    try:
        base = URL_MAP[node].rstrip("/").removesuffix("/v1")
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get(
                f"{base}/api/ps",
                headers={"Authorization": f"Bearer {TOKEN_MAP.get(node, 'ollama')}"},
            )
        if r.status_code == 200:
            for m in r.json().get("models") or []:
                name = m.get("name") or m.get("model")
                ctx = m.get("context_length") or m.get("context_window")
                if name and isinstance(ctx, int) and ctx > 0:
                    loaded[name] = ctx
    except Exception as exc:
        logger.debug("loaded-context lookup failed for node %s: %s", node, exc)
    _node_loaded_ctx_cache[node] = (now, loaded)
    await _remember_loaded_ctx(node, loaded)
    return loaded


async def _warm_node_caches(entries: list, mcp_servers: dict) -> None:
    """Query all granted nodes concurrently; the listing loop then reads the caches."""
    wildcard: dict = {}
    for entry in entries:
        model_n, _, node = entry.partition("@")
        if model_n and node in URL_MAP and node not in mcp_servers:
            wildcard[node] = wildcard.get(node, False) or model_n == "*"

    async def warm(node: str, listing: bool) -> None:
        if await _node_hidden(node):
            return
        if listing:
            await _node_model_ids(node)
        await _node_loaded_ctx(node)

    await asyncio.gather(*(warm(n, w) for n, w in wildcard.items()), return_exceptions=True)


def _endpoint_allowed(allowed_endpoints: list, model_n: str, node: str) -> bool:
    """True if the key's model_endpoint grants list contains model@node or *@node."""
    return any(e in (f"{model_n}@{node}", f"*@{node}") for e in allowed_endpoints or [])


async def _native_model_entry(model_n: str, node: str, created: int) -> Optional[dict]:
    """Build the /v1/models/{model@node} entry incl. the best-known context window."""
    api_type = {s["name"]: s.get("api_type", "ollama") for s in INFERENCE_SERVERS_LIST}.get(node, "ollama")
    ctx, source = await _actual_ctx(node, model_n)
    if not ctx and api_type == "ollama":
        # Explicit num_ctx of the Modelfile at most; the GGUF training maximum is not what a load allocates.
        from context_budget import fetch_ollama_num_ctx
        ctx = await fetch_ollama_num_ctx(model_n, URL_MAP[node], TOKEN_MAP.get(node, "ollama")) or None
        source = "modelfile" if ctx else ""
    if not ctx and api_type != "ollama":
        ctx, source = await _context_window_for_model(f"{model_n}@{node}"), "metadata"
    entry: dict = {
        "id": f"{model_n}@{node}", "object": "model",
        "owned_by": "moe-sovereign", "created": created,
        "description": f"Direkt via {node}",
        "display_name": f"{model_n} ({node})",
    }
    if ctx:
        entry["context_length"] = ctx
        entry["context_window"] = ctx
        entry["context_source"] = source
    return _tag_entry(entry, "endpoint")


def _mcp_context_tokens(node: str = "") -> int:
    """Context a client can use with an MCP model: MoE flattens the conversation into one prompt of at most
    MCP_NATIVE_MAX_PROMPT_CHARS and drops the oldest turns beyond that, so this, not the vendor's window, is the
    limit at which a client has to compact. About 4 characters per token."""
    from services.pipeline.mcp_native import prompt_limit_chars
    return max(1, prompt_limit_chars(node) // 4)


def _mcp_entry(model_n: str, node: str, created: int, display: str = "") -> dict:
    ctx = _mcp_context_tokens(node)
    entry = {"id": f"{model_n}@{node}", "object": "model", "owned_by": "moe-sovereign", "created": created,
             "description": f"Via MCP {display or node}", "display_name": f"{model_n} ({display or node})",
             "context_length": ctx, "context_window": ctx, "context_source": "prompt-limit"}
    # The OpenCode bridge only offers free models.
    return _tag_entry(entry, "mcp", ["free"] if "opencode" in node.lower() else [])


def _mcp_model_entries(user_ctx: dict, perms: dict, created: int) -> list[dict]:
    """Models of MCP model endpoints this key may use.

    Admin MCP servers follow the model_endpoint grants (``*@server`` lists the
    server's model cache, ``model@server`` lists that model); private MCP
    connections need the ``mcp_connections`` feature or the admin role.
    """
    servers = mcp_model_registry.snapshot()
    out: list[dict] = []
    seen: set[str] = set()

    def add(model_n: str, node: str, display: str = "") -> None:
        mid = f"{model_n}@{node}"
        if model_n and mid not in seen:
            seen.add(mid)
            out.append(_mcp_entry(model_n, node, created, display))

    for grant in perms.get("model_endpoint") or []:
        model_n, _, node = grant.partition("@")
        if node not in servers:
            continue
        if model_n == "*":
            for m in servers[node]["models"]:
                add(m, node, servers[node]["display_name"])
        else:
            add(model_n, node, servers[node]["display_name"])
    if mcp_connections_allowed(user_ctx, perms):
        try:
            conns = json.loads(user_ctx.get("user_connections_json", "{}") or "{}")
        except ValueError:
            conns = {}
        for name, cfg in conns.items():
            if (cfg or {}).get("api_type") != "mcp":
                continue
            for m in cfg.get("models_cache") or []:
                add((m.get("id") if isinstance(m, dict) else str(m)).rsplit("@", 1)[0], name)
    return out


router = APIRouter()


@router.get("/v1/moe/meta")
async def moe_meta(raw_request: Request, model: str = ""):
    """What the client may show next to a model: loaded context window, and for MCP (subscription) models the
    quota windows, cost of the last call and the pace limits MoE applies. Fields the backend does not report are
    absent; nothing is estimated."""
    raw_key = _extract_api_key(raw_request)
    user_ctx = await _validate_api_key(raw_key) if raw_key else {"error": "missing_key"}
    if "error" in user_ctx:
        return JSONResponse(status_code=401, content={"error": {
            "message": "Invalid or missing API key", "type": "invalid_request_error", "code": "invalid_api_key"}})
    model_n, _, node = (model or "").rpartition("@")
    if not model_n or not node:
        return JSONResponse(status_code=400, content={"error": {
            "message": "query parameter 'model' must be <model>@<server>", "type": "invalid_request_error",
            "code": "invalid_model"}})
    perms = json.loads(user_ctx.get("permissions_json", "{}") or "{}")
    await mcp_model_registry.refresh()
    if node in mcp_model_registry.snapshot():
        if not _endpoint_allowed(perms.get("model_endpoint") or [], model_n, node):
            return JSONResponse(status_code=403, content={"error": {
                "message": "model not granted to this key", "type": "invalid_request_error", "code": "model_not_granted"}})
        info = await mcp_meta.describe(user_ctx["user_id"], node)
        info["backend"] = "mcp"
    elif node in URL_MAP:
        if not _endpoint_allowed(perms.get("model_endpoint") or [], model_n, node):
            return JSONResponse(status_code=403, content={"error": {
                "message": "model not granted to this key", "type": "invalid_request_error", "code": "model_not_granted"}})
        ctx, source = await _actual_ctx(node, model_n)
        info = {"backend": "node", "server": node}
        if ctx:
            info["context"] = {"length": ctx, "source": source}
    else:
        return JSONResponse(status_code=404, content={"error": {
            "message": "unknown server", "type": "invalid_request_error", "code": "model_not_found"}})
    info["model"] = model
    return JSONResponse(info)


@router.get("/v1/models/{model_id}")
async def get_model(model_id: str, raw_request: Request):
    return await _get_model(model_id, raw_request)


async def _get_model(model_id: str, raw_request: Request):
    """Return info for a single model by ID (OpenAI-compatible).

    Hermes and other OpenAI-compatible clients call this endpoint to probe
    model availability and capabilities before or during tool-call continuation.
    A 404 here causes Hermes to abort the in-flight API call with
    'Interrupted during API call', so we must return a valid model object
    for any model that appears in the /v1/models list.
    """
    raw_key = _extract_api_key(raw_request)
    user_ctx = await _validate_api_key(raw_key) if raw_key else {"error": "missing_key"}
    if "error" in user_ctx:
        return JSONResponse(status_code=401, content={"error": {
            "message": "Invalid or missing API key",
            "type":    "invalid_request_error",
            "code":    "invalid_api_key",
        }})

    _created = int(time.time())

    selection = _resolve_template_selection(
        user_ctx.get("permissions_json", "{}"),
        override_tmpl_id=model_id,
        user_templates_json=user_ctx.get("user_templates_json", "{}"),
    )
    if selection["template"] is not None and selection["authorized"]:
        return _template_model_entry(
            selection["id"], selection["template"], _created
        )
    if selection["template"] is not None:
        return JSONResponse(status_code=403, content={"error": {
            "message": f"Model '{model_id}' is not authorized for this API key",
            "type": "permission_denied",
            "code": "model_not_authorized",
        }})

    # Model groups: <slug>@group.
    from services import model_groups as _mg
    if _mg.parse_request(model_id) is not None:
        _perms_g = json.loads(user_ctx.get("permissions_json", "{}") or "{}")
        for _ge in _group_entries(user_ctx, _perms_g, _created):
            if _ge["id"] == model_id:
                return _ge
        return JSONResponse(status_code=404, content={"error": {
            "message": f"Model group '{model_id}' not found or has no model that can be called",
            "type": "invalid_request_error", "code": "model_not_found"}})

    # Rotor: moe-rotor and <model>@rotor.
    if rotor.parse_request(model_id) is not None:
        _perms_r = json.loads(user_ctx.get("permissions_json", "{}") or "{}")
        for _re in _rotor_entries(user_ctx, _perms_r, _created):
            if _re["id"] == model_id:
                return _re
        _mode_r, _base_r = rotor.parse_request(model_id)
        if _mode_r == "same":     # any spelling of a model at least one connection offers free
            from services.sovereignty import resolve_local_only as _rlo
            _lo = _rlo(_perms_r, user_ctx)
            _pool_r = rotor.build_pool(user_ctx, egress_ok=lambda ep: egress_allowed(ep, _lo))
            _members = rotor.same_model_pool(_pool_r, _base_r)
            if _members:
                return _rotor_entry(model_id, _created, "same", f"{_base_r}: spreads requests over free providers",
                                    sorted({c.conn for c in _members}), len(_members))
        return JSONResponse(status_code=404, content={"error": {
            "message": f"Model '{model_id}' not found: no free model matches", "type": "invalid_request_error",
            "code": "model_not_found"}})

    # Check MODES (built-in moe-* template IDs).
    for cfg in MODES.values():
        if cfg["model_id"] == model_id:
            return {
                "id": model_id, "object": "model", "owned_by": "moe-sovereign",
                "created": _created,
                "description": cfg["description"],
                "display_name": _model_display_name(model_id, cfg["description"]),
            }

    # Native model@node (Ollama/OpenAI-compatible node passthrough).
    model_n, _, node = model_id.rpartition("@")
    if model_n and node in URL_MAP:
        allowed = json.loads(user_ctx.get("permissions_json", "{}")).get("model_endpoint") or []
        if _endpoint_allowed(allowed, model_n, node):
            try:
                served = model_n in await _node_model_ids(node)
            except Exception:
                served = False
            # Explicit grants stay resolvable while the node is unreachable.
            if served or f"{model_n}@{node}" in allowed:
                return await _native_model_entry(model_n, node, _created)

    # Model of one of the user's active connections: the same set /v1/models lists.
    if model_n:
        try:
            _conns = json.loads(user_ctx.get("user_connections_json", "{}") or "{}")
        except Exception:  # noqa: BLE001
            _conns = {}
        _cfg = _conns.get(node)
        if _cfg and _cfg.get("api_type") != "mcp":
            for _cm in _cfg.get("models_cache", []):
                _found = _connection_model_entry(node, _cm, _created)
                if _found and _found["id"] == model_id:
                    return _found

    # MCP model endpoint (agent harness bridge): admin server or private connection.
    if model_n:
        await mcp_model_registry.refresh()
        perms = json.loads(user_ctx.get("permissions_json", "{}") or "{}")
        if any(e["id"] == model_id for e in _mcp_model_entries(user_ctx, perms, _created)):
            return _mcp_entry(model_n, node, _created)

    return JSONResponse(status_code=404, content={"error": {
        "message": f"Model '{model_id}' not found",
        "type":    "invalid_request_error",
        "code":    "model_not_found",
    }})


async def _node_hidden(node: str) -> bool:
    """Offline host without "shut down when idle / start on demand": not offered at all."""
    from services import host_wake
    import state as _state
    redis_cli = getattr(_state, "redis_client", None)
    return (await host_wake.node_state(redis_cli, node) in host_wake.ASLEEP_STATES
            and not await host_wake.node_power_managed(redis_cli, node))


async def _asleep_cached_models(node: str) -> list:
    """Last known model names of a node whose host is powered down; [] otherwise."""
    from services import host_wake
    import state as _state
    redis_cli = getattr(_state, "redis_client", None)
    if not await host_wake.is_wakeable(redis_cli, node):
        return []
    return await host_wake.cached_models(redis_cli, node) or []


@router.get("/v1/models")
async def list_models(raw_request: Request):
    return await _list_models(raw_request)


async def _list_models(raw_request: Request):
    raw_key  = _extract_api_key(raw_request)
    # ── Diagnostic auth log ──────────────────────────────────────────────────
    # key_id is a truncated SHA-256 of the raw key — safe to log (see the
    # matching block in services/pipeline/chat.py for the full rationale).
    # This block previously logged a raw 10-char key prefix, which is partial
    # key material, not a safe identifier (GAP_REPORT_2026-09-11.md, GAP-11).
    _auth_hdr   = raw_request.headers.get("authorization", "")
    _xapi_hdr   = raw_request.headers.get("x-api-key", "")
    _hdr_source = (
        "authorization-bearer" if _auth_hdr.lower().startswith("bearer ") else
        "x-api-key"             if _xapi_hdr else
        "authorization-other"   if _auth_hdr else
        "none"
    )
    _key_id     = hashlib.sha256(raw_key.encode()).hexdigest()[:12] if raw_key else "none"
    _key_len    = len(raw_key or "")
    _is_moe_sk  = bool(raw_key and raw_key.startswith("moe-sk-"))
    _origin_ip  = raw_request.client.host if raw_request.client else "?"
    logger.warning(
        "🔍 models-auth-debug ip=%s hdr_source=%s key_id=%s key_len=%d is_moe_sk=%s",
        _origin_ip, _hdr_source, _key_id, _key_len, _is_moe_sk,
    )
    # ── End diagnostic block ───────────────────────────────────────────────
    if not raw_key:
        # No key: only what PUBLIC_MODELS_MODE allows (default: the local inference nodes).
        return JSONResponse(content={"object": "list", "data": await _public_models_response(int(time.time()))})
    user_ctx = await _validate_api_key(raw_key)
    if "error" in user_ctx:
        # An invalid key is an error, not a reason to show another list.
        return JSONResponse(status_code=401, content={"error": {
            "message": "Invalid or missing API key",
            "type":    "invalid_request_error",
            "code":    "invalid_api_key",
        }})

    user_perms        = json.loads(user_ctx.get("permissions_json", "{}"))
    allowed_modes     = user_perms.get("moe_mode")
    allowed_templates = user_perms.get("expert_template")
    _user_cc_json_m   = user_ctx.get("user_cc_profiles_json", "")
    has_cc            = (bool(user_perms.get("cc_profile"))
                         or bool(_user_cc_json_m and _user_cc_json_m not in ("{}", "")))

    _model_created = int(time.time())

    main_models = []
    if allowed_templates:
        all_templates = _read_expert_templates()
        main_models.extend(
            _template_model_entry(t["id"], t, _model_created)
            for t in all_templates if t.get("id") in allowed_templates
        )

    _has_other_perms = bool(
        user_perms.get("model_endpoint") or user_perms.get("cc_profile")
    )
    if allowed_modes is not None or (not allowed_templates and not _has_other_perms):
        main_models.extend([
            {
                "id":           cfg["model_id"],
                "object":       "model",
                "owned_by":     "moe-sovereign",
                "created":      _model_created,
                "description":  cfg["description"],
                "display_name": _model_display_name(cfg["model_id"], cfg["description"]),
            }
            for cfg in MODES.values()
            if allowed_modes is None or cfg["model_id"] in allowed_modes or (cfg["model_id"] == "moe-auto" and any(m.startswith("moe-auto") for m in allowed_modes))
        ])

    existing_ids = {m["id"] for m in main_models}

    _user_tmpls_m: dict = {}
    try:
        _user_tmpls_m = json.loads(user_ctx.get("user_templates_json", "{}") or "{}")
    except Exception:
        pass
    user_tmpl_models = [
        _template_model_entry(uid, cfg, _model_created)
        for uid, cfg in _user_tmpls_m.items()
        if cfg.get("name", uid) not in existing_ids
    ]
    existing_ids |= {m["id"] for m in user_tmpl_models}

    claude_models = [
        {
            "id":           mid,
            "object":       "model",
            "owned_by":     "moe-sovereign",
            "created":      _model_created,
            "description":  f"Claude Code compatible → MoE ({CLAUDE_CODE_TOOL_MODEL} for tools)",
            "display_name": _model_display_name(mid),
        }
        for mid in sorted(CLAUDE_CODE_MODELS) if mid not in existing_ids
    ] if has_cc else []

    native_models: list = []
    _api_type_map = {s["name"]: s.get("api_type", "ollama") for s in INFERENCE_SERVERS_LIST}
    allowed_endpoints = user_perms.get("model_endpoint")
    await mcp_model_registry.refresh()
    _mcp_servers = mcp_model_registry.snapshot()
    if allowed_endpoints:
        seen: set = set()
        await _warm_node_caches(allowed_endpoints, _mcp_servers)
        for entry in allowed_endpoints:
            model_n, _, node = entry.partition("@")
            if not model_n or node in _mcp_servers:
                continue
            if node and await _node_hidden(node):
                continue
            if model_n == "*":
                if node not in URL_MAP:
                    continue
                _wc_models: list = []
                try:
                    _wc_models = await _node_model_ids(node)
                    _wc_loaded = await _node_loaded_ctx(node)
                    for _wc_m in _wc_models:
                        mid = f"{_wc_m}@{node}"
                        if mid not in seen and mid not in existing_ids:
                            seen.add(mid)
                            _wc_entry: dict = {
                                "id": mid, "object": "model",
                                "owned_by": "moe-sovereign", "created": _model_created,
                                "description": f"Direkt via {node}",
                                "display_name": f"{_wc_m} ({node})",
                            }
                            _wc_ctx = _wc_loaded.get(_wc_m)
                            _wc_src = "loaded"
                            if not _wc_ctx:
                                _wc_ctx, _wc_src = (await _remembered_ctx(node)).get(_wc_m), "last-loaded"
                            if _wc_ctx:
                                _wc_entry["context_length"] = _wc_ctx
                                _wc_entry["context_window"] = _wc_ctx
                                _wc_entry["context_source"] = _wc_src
                            native_models.append(_wc_entry)
                except Exception:
                    # Unreachable node: a powered-down host keeps listing its last known models.
                    _wc_models = await _asleep_cached_models(node)
                for _wc_m in _wc_models:
                    mid = f"{_wc_m}@{node}"
                    if mid not in seen and mid not in existing_ids:
                        seen.add(mid)
                        _as_entry: dict = {
                            "id": mid, "object": "model",
                            "owned_by": "moe-sovereign", "created": _model_created,
                            "description": f"Direkt via {node}",
                            "display_name": f"{_wc_m} ({node})",
                        }
                        _as_ctx = (await _remembered_ctx(node)).get(_wc_m)
                        if _as_ctx:
                            _as_entry["context_length"] = _as_entry["context_window"] = _as_ctx
                            _as_entry["context_source"] = "last-loaded"
                        native_models.append(_as_entry)
                continue
            model_id = f"{model_n}@{node}" if node else model_n
            if model_id not in seen and model_id not in existing_ids:
                seen.add(model_id)
                _ctx_len, _ctx_src = await _actual_ctx(node, model_n) if node else (None, "")
                if not _ctx_len and _api_type_map.get(node, "ollama") != "ollama":
                    _ctx_len, _ctx_src = await _context_window_for_model(model_id), "metadata"
                _native_entry: dict = {
                    "id":           model_id,
                    "object":       "model",
                    "owned_by":     "moe-sovereign",
                    "created":      _model_created,
                    "description":  f"Direkt via {node}" if node else "Direktzugriff",
                    "display_name": f"{model_n} ({node})" if node else model_n,
                }
                if _ctx_len:
                    _native_entry["context_length"] = _ctx_len
                    _native_entry["context_window"] = _ctx_len
                    _native_entry["context_source"] = _ctx_src
                native_models.append(_native_entry)

    _user_conns_m: dict = {}
    try:
        _user_conns_m = json.loads(user_ctx.get("user_connections_json", "{}") or "{}")
    except Exception:
        pass
    conn_models: list = []
    _seen_conn: set = existing_ids | {m["id"] for m in native_models}
    for _mcp_m in _mcp_model_entries(user_ctx, user_perms, _model_created):
        if _mcp_m["id"] not in _seen_conn:
            _seen_conn.add(_mcp_m["id"])
            conn_models.append(_mcp_m)
    for _conn_name, _conn_cfg in _user_conns_m.items():
        if (_conn_cfg or {}).get("api_type") == "mcp":
            continue  # listed above, subject to the mcp_connections feature
        for _cm in _conn_cfg.get("models_cache", []):
            _entry = _connection_model_entry(_conn_name, _cm, _model_created)
            if _entry and _entry["id"] not in _seen_conn:
                _seen_conn.add(_entry["id"])
                conn_models.append(_entry)

    for _lst, _src in ((main_models, "mode"), (user_tmpl_models, "mode"), (claude_models, "mode"),
                       (native_models, "endpoint")):
        for _e in _lst:
            _tag_entry(_e, _src)

    if free_policy.resolve_free_only(user_perms, user_ctx):
        _local_memo: dict = {}

        def _is_local(url: str) -> bool:
            if url not in _local_memo:
                _local_memo[url] = free_policy.is_local_url(url)
            return _local_memo[url]

        native_models = _free_only_filter(native_models, user_ctx, _is_local)
        conn_models = _free_only_filter(conn_models, user_ctx, _is_local)
        _conns_f = free_policy.connections_of(user_ctx)
        _bad = {t.get("name") or t.get("id") for t in _read_expert_templates()
                if free_policy.template_violations(t, _conns_f, URL_MAP, _is_local)}
        _bad |= {cfg.get("name", uid) for uid, cfg in _user_tmpls_m.items()
                 if free_policy.template_violations(cfg, _conns_f, URL_MAP, _is_local)}
        main_models = [e for e in main_models if e["id"] not in _bad]
        user_tmpl_models = [e for e in user_tmpl_models if e["id"] not in _bad]

    rotor_models = _rotor_entries(user_ctx, user_perms, _model_created) \
        + _group_entries(user_ctx, user_perms, _model_created)
    return {
        "object": "list",
        "data": main_models + rotor_models + user_tmpl_models + claude_models + native_models + conn_models,
    }
