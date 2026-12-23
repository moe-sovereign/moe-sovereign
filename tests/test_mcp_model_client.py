"""Contract tests for the minimal MCP Streamable-HTTP client (services/mcp_model_client.py)."""
import json
from pathlib import Path

import httpx
import pytest

from services import mcp_model_client as client

ROOT = Path(__file__).resolve().parents[1]
REAL_CLIENT = httpx.AsyncClient
TOOLS = [
    {"name": "claude_ask", "inputSchema": {"properties": {"prompt": {}, "model": {}, "timeout_s": {}}}},
    {"name": "harness_models", "inputSchema": {"properties": {"harness": {}}}},
]


def test_admin_copy_is_identical():
    """The admin image cannot import services/, so it ships a byte-identical copy."""
    assert (ROOT / "admin_ui" / "mcp_model_client.py").read_bytes() == \
        (ROOT / "services" / "mcp_model_client.py").read_bytes()


def test_contract_discovers_single_ask_tool_and_harness():
    contract = client.resolve_contract(TOOLS)
    assert contract.ask_tool == "claude_ask"
    assert contract.harness == "claude"
    assert contract.models_tool == "harness_models"
    assert "timeout_s" in contract.ask_params and "mode" not in contract.ask_params


def test_contract_rejects_ambiguous_and_missing_ask_tools():
    with pytest.raises(client.McpModelError) as exc:
        client.resolve_contract(TOOLS + [{"name": "codex_ask"}])
    assert exc.value.code == "mcp_contract_error"
    with pytest.raises(client.McpModelError):
        client.resolve_contract([{"name": "harness_status"}])
    explicit = client.resolve_contract(TOOLS + [{"name": "codex_ask"}], ask_tool="codex_ask")
    assert explicit.ask_tool == "codex_ask" and explicit.harness == "codex"
    with pytest.raises(client.McpModelError):
        client.resolve_contract(TOOLS, ask_tool="missing_ask")


def test_parse_models_accepts_bridge_and_plain_lists():
    assert client.parse_models(json.dumps({"models": [{"id": "sonnet", "name": "S"}, {"id": ""}, 3]})) == [
        {"id": "sonnet", "name": "S"}]
    assert client.parse_models(json.dumps(["a", "b"])) == [{"id": "a", "name": None}, {"id": "b", "name": None}]
    assert client.parse_models("not json") == []


def test_parse_ask_result_maps_errors_and_plain_text():
    assert client.parse_ask_result("plain answer") == {"result": "plain answer", "usage": {}}  # no meta without JSON
    ok = client.parse_ask_result(json.dumps({"result": "hi", "usage": {"input_tokens": 3}, "session_id": "s"}))
    assert ok == {"result": "hi", "usage": {"input_tokens": 3}, "session_id": "s", "meta": {}}
    withmeta = client.parse_ask_result(json.dumps({"result": "hi", "meta": {"cost_usd": 0.5}}))
    assert withmeta["meta"] == {"cost_usd": 0.5}
    assert client.parse_ask_result(json.dumps({"result": "hi", "cost_usd": 0.25}))["meta"] == {"cost_usd": 0.25}
    with pytest.raises(client.McpModelError) as exc:
        client.parse_ask_result(json.dumps({"error": "timeout nach 30s"}))
    assert exc.value.code == "mcp_model_error"
    with pytest.raises(client.McpModelError) as exc:
        client.parse_ask_result(json.dumps({"error": "too big", "code": "prompt_too_large"}))
    assert exc.value.code == "prompt_too_large"


def _server(calls, *, sse=False, status=200, tool_error=False, answer=None):
    """A fake MCP server; records (method, headers, params)."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            calls.append(("DELETE", dict(request.headers), None))
            return httpx.Response(200)
        msg = json.loads(request.content)
        calls.append((msg.get("method"), dict(request.headers), msg.get("params")))
        if status != 200:
            return httpx.Response(status)
        if "id" not in msg:
            return httpx.Response(202)
        method = msg["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {}}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call" and msg["params"]["name"] == "harness_models":
            result = {"content": [{"type": "text", "text": json.dumps({"models": [{"id": "sonnet"}]})}]}
        else:
            text = answer if answer is not None else json.dumps({"result": "pong", "usage": {"output_tokens": 1}})
            result = {"content": [{"type": "text", "text": text}], "isError": tool_error}
        body = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        headers = {"mcp-session-id": "sess-1"} if method == "initialize" else {}
        if sse:
            return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                                  text=f"event: message\ndata: {json.dumps(body)}\n\n")
        return httpx.Response(200, headers=headers, json=body)
    return handler


@pytest.fixture
def fake(monkeypatch):
    def install(**kw):
        calls = []
        monkeypatch.setattr(client.httpx, "AsyncClient",
                            lambda **a: REAL_CLIENT(transport=httpx.MockTransport(_server(calls, **kw)), **a))
        return calls
    return install


@pytest.mark.asyncio
@pytest.mark.parametrize("sse", [False, True])
async def test_ask_runs_full_handshake_and_forces_read_only_contract(fake, sse):
    calls = fake(sse=sse)
    out = await client.ask("http://bridge/claude/mcp", "tok", model="claude-sonnet-5-5", prompt="ping", timeout=60)
    assert out["result"] == "pong"
    methods = [c[0] for c in calls]
    assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/call", "DELETE"]
    call_headers, call_params = calls[3][1], calls[3][2]
    assert call_headers["authorization"] == "Bearer tok"
    assert call_headers["mcp-session-id"] == "sess-1"
    assert call_headers["mcp-protocol-version"] == "2025-06-18"
    assert call_params == {"name": "claude_ask",
                           "arguments": {"prompt": "ping", "model": "claude-sonnet-5-5", "timeout_s": 55}}


@pytest.mark.asyncio
async def test_default_model_is_left_to_the_cli(fake):
    calls = fake()
    await client.ask("http://bridge/claude/mcp", "", model="default", prompt="p", timeout=60)
    assert "model" not in calls[3][2]["arguments"]
    assert "authorization" not in calls[3][1]


@pytest.mark.asyncio
async def test_discover_lists_models_with_harness_argument(fake):
    calls = fake()
    contract, models = await client.discover("http://bridge/claude/mcp", "tok")
    assert contract.ask_tool == "claude_ask" and models == [{"id": "sonnet", "name": None}]
    assert calls[3][2] == {"name": "harness_models", "arguments": {"harness": "claude"}}


@pytest.mark.asyncio
async def test_unauthorized_and_tool_errors_are_typed(fake):
    fake(status=401)
    with pytest.raises(client.McpModelError) as exc:
        await client.ask("http://bridge/claude/mcp", "bad", model="m", prompt="p", timeout=60)
    assert exc.value.code == "mcp_unauthorized"
    fake(tool_error=True, answer="boom")
    with pytest.raises(client.McpModelError) as exc:
        await client.ask("http://bridge/claude/mcp", "t", model="m", prompt="p", timeout=60)
    assert exc.value.code == "mcp_tool_error"


@pytest.mark.asyncio
async def test_unreachable_endpoint_is_typed(monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)
    monkeypatch.setattr(client.httpx, "AsyncClient", lambda **a: REAL_CLIENT(transport=httpx.MockTransport(refuse), **a))
    with pytest.raises(client.McpModelError) as exc:
        await client.ask("http://bridge/claude/mcp", "t", model="m", prompt="p", timeout=60)
    assert exc.value.code == "mcp_unreachable"
