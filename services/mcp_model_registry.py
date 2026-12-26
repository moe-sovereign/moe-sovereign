"""Admin-managed MCP model servers, as projected into Valkey by moe-admin.

PostgreSQL (``mcp_model_servers``) is the authority; moe-admin writes the
active entries to the Valkey key ``moe:mcp_model_servers`` whenever they
change. The orchestrator keeps a short-lived in-process snapshot so the
synchronous endpoint resolution in ``native_proxy`` can read it.

MCP model servers are deliberately *not* part of ``INFERENCE_SERVERS``: they
are not GPU hosts, must not be polled by health/warm-up loops, and are not
available to expert templates or the dynamic router (Phase 1: explicit
``model@server`` native requests only).
"""
from __future__ import annotations

import json
import logging
import time

import state

logger = logging.getLogger("MOE-SOVEREIGN")

REDIS_KEY = "moe:mcp_model_servers"
_TTL_S = 15.0
_snapshot: dict[str, dict] = {}
_loaded_at = 0.0


def _validate(raw: object) -> dict[str, dict]:
    if not isinstance(raw, dict):
        return {}
    servers: dict[str, dict] = {}
    for name, cfg in raw.items():
        if not isinstance(name, str) or not isinstance(cfg, dict):
            continue
        url = cfg.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")) or not cfg.get("enabled", True):
            continue
        models = [m for m in cfg.get("models") or [] if isinstance(m, str)]
        servers[name] = {
            "url": url,
            "token": cfg.get("token") or "",
            "display_name": cfg.get("display_name") or name,
            "mcp_harness": cfg.get("mcp_harness") or "",
            "mcp_ask_tool": cfg.get("mcp_ask_tool") or "",
            "mcp_models_tool": cfg.get("mcp_models_tool") or "",
            "timeout": float(cfg.get("timeout") or 600),
            "models": models,
        }
    return servers


async def refresh(force: bool = False) -> dict[str, dict]:
    """Reload the snapshot from Valkey when stale. Keeps the last snapshot on errors."""
    global _snapshot, _loaded_at
    now = time.monotonic()
    if not force and now - _loaded_at < _TTL_S:
        return _snapshot
    cli = getattr(state, "redis_client", None)
    if cli is None:
        return _snapshot
    try:
        raw = await cli.get(REDIS_KEY)
    except Exception as exc:  # Valkey outage: keep serving the last known projection
        logger.warning("mcp model registry refresh failed: %s", type(exc).__name__)
        return _snapshot
    if isinstance(raw, bytes):
        raw = raw.decode()
    try:
        _snapshot = _validate(json.loads(raw)) if raw else {}
    except ValueError:
        logger.warning("mcp model registry: invalid JSON in %s", REDIS_KEY)
        _snapshot = {}
    _loaded_at = now
    return _snapshot


def snapshot() -> dict[str, dict]:
    """Last loaded servers (call ``refresh`` on async paths first)."""
    return _snapshot


def endpoint_for(name: str, model: str) -> dict | None:
    """Native endpoint dict for ``model@name`` or None when the server is unknown."""
    cfg = _snapshot.get(name)
    if not cfg:
        return None
    return {"model": model, "node": name, "url": cfg["url"], "token": cfg["token"], "api_type": "mcp",
            "timeout": cfg["timeout"], "mcp": {k: cfg[k] for k in ("mcp_harness", "mcp_ask_tool", "mcp_models_tool")}}
