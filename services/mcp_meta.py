"""Metadata of MCP model calls: cost, subscription quota windows and the pace limits MoE applies.

The harness bridge reports what the vendor CLI exposes (cost, premium requests, quota windows such as the 5-hour and
7-day utilisation). Nothing is invented: a field is absent when the CLI does not provide it. The quota belongs to
the subscription (one entry per MCP server), the last call to the user.
"""
from __future__ import annotations

import json
import logging
import time

import state
from config import MCP_MAX_CALLS_PER_HOUR, MCP_MAX_CONCURRENT, MCP_RATE_LIMIT_BURST, MCP_RATE_LIMIT_RPS

log = logging.getLogger("MOE-SOVEREIGN")

QUOTA_KEY = "moe:mcp:quota:{node}"
LAST_KEY = "moe:mcp:last:{user}:{node}"
KEEP_S = 7 * 86400
_MAX_WINDOWS = 6


def clean_meta(raw) -> dict:
    """Validate what a bridge reported; unknown or malformed fields are dropped."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    cost = raw.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 1e6:
        out["cost_usd"] = round(float(cost), 6)
    prem = raw.get("premium_requests")
    if isinstance(prem, int) and not isinstance(prem, bool) and 0 <= prem < 10**6:
        out["premium_requests"] = prem
    windows = []
    for w in (raw.get("quota") or [])[:_MAX_WINDOWS]:
        if not isinstance(w, dict) or not isinstance(w.get("used_pct"), (int, float)):
            continue
        entry = {"window": str(w.get("window", ""))[:24], "used_pct": round(max(0.0, min(float(w["used_pct"]), 100.0)), 1)}
        if isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] > 0:
            entry["resets_at"] = int(w["resets_at"])
        if w.get("status"):
            entry["status"] = str(w["status"])[:16]
        windows.append(entry)
    if windows:
        out["quota"] = windows
    return out


def header_values(meta: dict, quota: list | None = None) -> dict:
    """Compact response headers: X-MoE-Cost-USD, X-MoE-Premium-Requests, X-MoE-Quota (window=pct%@reset;...)."""
    headers: dict = {}
    if meta.get("cost_usd") is not None:
        headers["X-MoE-Cost-USD"] = f"{meta['cost_usd']:.6f}"
    if meta.get("premium_requests") is not None:
        headers["X-MoE-Premium-Requests"] = str(meta["premium_requests"])
    windows = quota if quota is not None else meta.get("quota") or []
    if windows:
        headers["X-MoE-Quota"] = ";".join(
            f"{w['window']}={w['used_pct']}%" + (f"@{w['resets_at']}" if w.get("resets_at") else "") for w in windows)
    return headers


async def record(user_id: str, node: str, model: str, meta: dict, pt: int, ct: int) -> None:
    """Remember the subscription quota (per server) and this user's last call. Never raises."""
    redis = getattr(state, "redis_client", None)
    if redis is None:
        return
    now = int(time.time())
    try:
        if meta.get("quota"):
            await redis.set(QUOTA_KEY.format(node=node), json.dumps({"windows": meta["quota"], "at": now}), ex=KEEP_S)
        last = {k: meta[k] for k in ("cost_usd", "premium_requests") if k in meta}
        last.update({"model": model, "prompt_tokens": pt, "completion_tokens": ct, "at": now})
        await redis.set(LAST_KEY.format(user=user_id, node=node), json.dumps(last), ex=KEEP_S)
    except Exception as exc:  # noqa: BLE001
        log.debug("mcp meta record failed for %s: %s", node, exc)


async def _get_json(key: str) -> dict:
    redis = getattr(state, "redis_client", None)
    if redis is None:
        return {}
    try:
        raw = await redis.get(key)
        return json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        return {}


async def stored_quota(node: str) -> list:
    return (await _get_json(QUOTA_KEY.format(node=node))).get("windows") or []


async def hourly_state(node: str) -> dict:
    """Calls used in the current clock hour against MCP_MAX_CALLS_PER_HOUR."""
    now = time.time()
    used = 0
    redis = getattr(state, "redis_client", None)
    if redis is not None:
        try:
            used = int(await redis.get(f"moe:mcp:calls:{node}:{int(now // 3600)}") or 0)
        except Exception:  # noqa: BLE001
            used = 0
    out = {"limit": MCP_MAX_CALLS_PER_HOUR, "used": used, "resets_at": int(now // 3600 * 3600 + 3600)}
    if MCP_MAX_CALLS_PER_HOUR > 0:
        out["remaining"] = max(0, MCP_MAX_CALLS_PER_HOUR - used)
    return out


async def describe(user_id: str, node: str) -> dict:
    """Everything the client may show for one MCP server."""
    quota = await _get_json(QUOTA_KEY.format(node=node))
    return {
        "server": node,
        "quota": quota.get("windows") or [],
        "quota_observed_at": quota.get("at"),
        "limits": {"hourly_calls": await hourly_state(node), "requests_per_second": MCP_RATE_LIMIT_RPS,
                   "burst": MCP_RATE_LIMIT_BURST, "max_concurrent": MCP_MAX_CONCURRENT},
        "last_call": await _get_json(LAST_KEY.format(user=user_id, node=node)) or None,
    }
