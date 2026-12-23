"""Admin-side MCP model connections: health probe, projection rules, UI contract."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from admin_ui import endpoint_monitor as em
from admin_ui import mcp_model_client as client

ROOT = Path(__file__).resolve().parents[1]
REAL_CLIENT = httpx.AsyncClient


def _mcp_server(status: int = 200, tools=None):
    tools = tools if tools is not None else [{"name": "codex_ask", "inputSchema": {"properties": {"prompt": {}}}}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200)
        if status != 200:
            return httpx.Response(status)
        msg = json.loads(request.content)
        if "id" not in msg:
            return httpx.Response(202)
        result = {"protocolVersion": "2025-06-18"} if msg["method"] == "initialize" else {"tools": tools}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})
    return handler


@pytest.fixture
def fake(monkeypatch):
    def install(**kw):
        monkeypatch.setattr(client.httpx, "AsyncClient",
                            lambda **a: REAL_CLIENT(transport=httpx.MockTransport(_mcp_server(**kw)), **a))
    return install


@pytest.mark.asyncio
async def test_mcp_health_uses_tools_list_without_running_a_model(fake):
    fake()
    result = await em.probe_health({"api_type": "mcp", "url": "http://bridge/codex/mcp"}, "tok", timeout_s=5)
    assert result["ok"] is True and result["error_class"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("kw,error_class", [
    ({"status": 401}, em.ERR_AUTH),
    ({"status": 500}, em.ERR_SERVER),
    ({"tools": [{"name": "codex_ask"}, {"name": "claude_ask"}]}, em.ERR_OTHER),
])
async def test_mcp_health_failures_are_classified(fake, kw, error_class):
    fake(**kw)
    result = await em.probe_health({"api_type": "mcp", "url": "http://bridge/mcp"}, "secret-token", timeout_s=5)
    assert result["ok"] is False and result["error_class"] == error_class
    assert "secret-token" not in result["error"]


def _source(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_private_mcp_connections_are_gated_by_feature_in_projection_and_routes():
    db_src, app_src = _source("admin_ui/database.py"), _source("admin_ui/app.py")
    # Projection drops MCP connections without the right (orchestrator re-checks per request).
    assert 'if c.get("api_type") == "mcp" and not mcp_allowed:' in db_src
    # Create and update both validate the type through the same gate.
    assert app_src.count("await _validate_connection_type(user_id,") >= 3
    assert '"mcp_connections"' in app_src or "MCP_CONNECTIONS_FEATURE" in app_src


def test_stale_permission_cleanup_keeps_mcp_server_grants():
    app_src = _source("admin_ui/app.py")
    assert "cleanup_stale_model_endpoint_permissions(active_names" in app_src
    assert app_src.count("active_names = await _active_endpoint_names()") == 3
    assert "db.list_mcp_model_servers()" in app_src.split("async def _active_endpoint_names")[1][:600]


def test_mcp_lang_keys_present_in_all_locales():
    keys = None
    for path in sorted((ROOT / "admin_ui" / "lang").glob("*.lang")):
        data = json.loads(path.read_text(encoding="utf-8"))
        found = {k for k in data if k.startswith("mcp.") or k.startswith("portal.conn_type_mcp")}
        keys = found if keys is None else keys
        assert found == keys and len(found) == 17, path.name
