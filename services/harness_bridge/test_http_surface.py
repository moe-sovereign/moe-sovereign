"""HTTP surface of the harness bridge. Needs the real ``mcp`` and ``starlette`` packages, which the repository's
shared test setup replaces with stubs, so these tests live next to the service and run in its own image:

    docker run --rm -v "$PWD":/repo:ro -w /repo/services/harness_bridge --entrypoint sh moe-harness-bridge:local \\
      -c "pip install -q --target /tmp/pt pytest httpx && PYTHONPATH=/tmp/pt python -m pytest -q test_http_surface.py"
"""
import importlib

import pytest

TOKEN = "t" * 40


@pytest.fixture
def client(monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    testclient = pytest.importorskip("starlette.testclient")
    http_server = importlib.import_module("http_server")
    monkeypatch.setenv("HARNESS_MCP_HARNESSES", "claude")
    app = http_server.build_app(TOKEN, "127.0.0.1", 8792)
    return testclient.TestClient(app, base_url="http://127.0.0.1:8792")


def test_health_needs_no_token_and_reveals_nothing(client):
    response = client.get("/health")
    assert response.status_code == 200 and response.json() == {"status": "ok"}


def test_status_and_mcp_require_the_bearer_token(client):
    assert client.get("/status").status_code == 401
    assert client.post("/claude/mcp", json={}).status_code == 401
    assert client.get("/status", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/status", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200 and "claude" in ok.json()


def test_server_refuses_to_start_with_a_short_token(monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    http_server = importlib.import_module("http_server")
    monkeypatch.setenv("HARNESS_MCP_TOKEN", "short")
    with pytest.raises(SystemExit):
        http_server.main()


