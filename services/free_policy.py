"""Cost policy of an API key: ``free_only``.

A key with ``free_only`` may use only models that cost nothing per token:

* a model of one of the owner's API connections **flagged free** (the flag the Free-model list maintains:
  price list, chat probe or the owner's own choice),
* a model on an inference host that is on a private network (no per-token bill).

Everything else is refused before a request leaves the system: other connection models, hosts on the
public internet, subscription (MCP) models. The check is purely on the flag, so the owner's list stays the
single place where "free" is decided.

Pure functions, no I/O, so each entry point (chat, Messages, Responses, model list, dynamic router) applies
the same rule.
"""
from __future__ import annotations

import os
from typing import Callable, Iterable, Optional

ERR_CODE = "model_not_free"


def resolve_free_only(user_perms: Optional[dict], user_ctx: Optional[dict]) -> bool:
    """Per-key flag, or the global compliance switch ``FREE_ONLY_COMPLIANCE``."""
    if (user_ctx or {}).get("free_only") == "1":
        return True
    return os.getenv("FREE_ONLY_COMPLIANCE", "false").lower() in ("1", "true", "yes")


def entry_is_free(entry) -> bool:
    """True when a models_cache entry carries the ``free`` tag."""
    if not isinstance(entry, dict):
        return False
    return "free" in {str(t).lower() for t in entry.get("tags") or []}


def _base(model_id: str) -> str:
    return model_id.rsplit("@", 1)[0] if "@" in (model_id or "") else (model_id or "")


def connection_model_is_free(connections: dict, conn_name: str, model_id: str) -> bool:
    """Is ``model_id`` flagged free in the cache of connection ``conn_name``?"""
    cfg = (connections or {}).get(conn_name) or {}
    if cfg.get("api_type") == "mcp":
        return False
    wanted = _base(model_id)
    for entry in cfg.get("models_cache") or []:
        if isinstance(entry, dict) and _base(entry.get("id", "")) == wanted:
            return entry_is_free(entry)
    return False


def endpoint_is_free(model_id: str, node: str, connections: dict, node_urls: dict,
                     is_local_url: Callable[[str], bool]) -> bool:
    """May a ``model@node`` call run under ``free_only``?

    ``node`` is one of the owner's connections (the model must be flagged free) or an admin inference host
    (it must be private). Unknown nodes are refused.
    """
    if node in (connections or {}):
        return connection_model_is_free(connections, node, model_id)
    url = (node_urls or {}).get(node)
    return bool(url) and is_local_url(url)


def ref_is_free(ref: str, connections: dict, node_urls: dict, is_local_url: Callable[[str], bool]) -> bool:
    """A template reference ``model@node``; a reference without a node is a model on the default hosts."""
    if not isinstance(ref, str) or not ref:
        return True
    model, sep, node = ref.rpartition("@")
    if not sep:
        return True
    return endpoint_is_free(model, node, connections, node_urls, is_local_url)


def template_refs(config: dict) -> list[str]:
    """Every ``model@node`` reference of an expert template (planner, judge, experts, nested)."""
    found: list[str] = []

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for item in node:
                walk(item, key)
        elif isinstance(node, str) and "@" in node and (key == "model" or key.endswith("_model")):
            found.append(node)

    walk(config or {})
    return found


def template_violations(config: dict, connections: dict, node_urls: dict,
                        is_local_url: Callable[[str], bool]) -> list[str]:
    """References of the template that ``free_only`` forbids."""
    return sorted({ref for ref in template_refs(config)
                   if not ref_is_free(ref, connections, node_urls, is_local_url)})


def filter_connections_free(connections: dict) -> dict:
    """The owner's connections reduced to their free-flagged models (MCP connections removed).

    Used to hand the dynamic router a pool that cannot contain a paid model.
    """
    out: dict = {}
    for name, cfg in (connections or {}).items():
        if (cfg or {}).get("api_type") == "mcp":
            continue
        free = [e for e in cfg.get("models_cache") or [] if entry_is_free(e)]
        if free:
            out[name] = {**cfg, "models_cache": free}
    return out


def connections_of(user_ctx: Optional[dict]) -> dict:
    """The owner's connections as projected into the request context."""
    import json
    try:
        return json.loads((user_ctx or {}).get("user_connections_json") or "{}")
    except (ValueError, TypeError):
        return {}


def is_local_url(url: str) -> bool:
    """True for a private-network host (no per-token bill). Same test as local-only routing."""
    from urllib.parse import urlparse
    from services.sovereignty import _host_is_local
    return _host_is_local(urlparse(url or "").hostname or "")


def denied_message(what: Iterable[str] | str) -> str:
    names = what if isinstance(what, str) else ", ".join(list(what)[:5])
    return f"This API key may only use free models; not allowed: {names}"
