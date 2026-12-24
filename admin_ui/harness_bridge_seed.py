"""Register the harness bridge's MCP model servers in the admin database.

The bridge is part of the stack (compose service ``harness-bridge``), so an installation should not need manual
steps to see its models. When ``HARNESS_BRIDGE_URL`` and ``HARNESS_MCP_TOKEN`` are set, one MCP model server per
harness is created if no server of that name exists yet. Existing servers are never modified, so an operator can
repoint or edit them; a server the operator deleted is created again at the next start unless
``HARNESS_BRIDGE_SEED=false``.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("harness_bridge_seed")

HARNESSES = (
    ("claude", "Claude Agent"),
    ("codex", "Codex Agent"),
    ("grok", "Grok Agent"),
    ("agy", "Antigravity Agent"),
    ("copilot", "Copilot Agent"),
    ("opencode", "OpenCode Free Agent"),
)


def server_name(harness: str) -> str:
    return f"mcp-{harness}-agent"


def planned_servers(base_url: str) -> list[tuple[str, dict]]:
    base = base_url.rstrip("/")
    return [
        (server_name(h), {
            "display_name": title, "url": f"{base}/{h}/mcp", "enabled": True,
            "mcp_harness": "", "mcp_ask_tool": "", "mcp_models_tool": "", "timeout_s": 600,
        })
        for h, title in HARNESSES
    ]


async def seed_harness_servers(db, env=None) -> list[str]:
    """Create missing servers; returns the names created. Never raises (startup must not depend on it)."""
    env = os.environ if env is None else env
    base, token = (env.get("HARNESS_BRIDGE_URL") or "").strip(), (env.get("HARNESS_MCP_TOKEN") or "").strip()
    if not base or env.get("HARNESS_BRIDGE_SEED", "true").strip().lower() in ("0", "false", "no"):
        return []
    if len(token) < 32:
        log.warning("harness bridge seed skipped: HARNESS_MCP_TOKEN missing or shorter than 32 characters")
        return []
    created: list[str] = []
    try:
        for name, fields in planned_servers(base):
            if await db.get_mcp_model_server(name):
                continue
            await db.create_mcp_model_server(name, fields, token)
            created.append(name)
        if created:
            await db.sync_mcp_model_servers_to_redis()
            log.info("harness bridge servers registered: %s", ", ".join(created))
    except Exception:  # noqa: BLE001
        log.exception("harness bridge seed failed")
    return created
