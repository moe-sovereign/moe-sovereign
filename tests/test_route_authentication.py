"""Anonymous callers must not reach knowledge-graph routes.

Regression: /graph/* (including an unrestricted Cypher reader and a full export),
/v1/memory/ingest (writes shared, tenant-less knowledge) and the /v1/admin/*
statistics had no authentication, while the core port is published on all
interfaces and reachable through the public API host.
"""
import asyncio
import types

import pytest

# tests/conftest.py replaces fastapi with a stub so the rest of the suite runs on a
# bare host. These tests need the real framework: run them inside the orchestrator
# image, e.g.
#   docker run --rm -v "$PWD":/app -w /app -e PYTHONPATH=/app --entrypoint python \
#     <orchestrator-image> -m pytest --noconftest -q tests/test_route_authentication.py
try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ImportError:  # stubbed fastapi
    pytest.skip("needs the real fastapi (see module comment)", allow_module_level=True)

import routes.admin_stats as admin_stats
import routes.feedback as feedback
import routes.graph as graph
import services.auth as auth

SYSTEM = "system-key-for-tests"
USER = "user-key-for-tests"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SYSTEM_API_KEY", SYSTEM)

    async def fake_validate(raw_key):
        if raw_key == USER:
            return {"user_id": "u1", "is_admin": False}
        return {"error": "Invalid API key"}

    monkeypatch.setattr(auth, "_validate_api_key", fake_validate)
    app = FastAPI()
    for mod in (graph, admin_stats, feedback):
        app.include_router(mod.router)
    return TestClient(app, raise_server_exceptions=False)


def _h(key):
    return {"Authorization": f"Bearer {key}"}


GRAPH = [
    ("GET", "/graph/stats"), ("GET", "/graph/search?q=x"), ("GET", "/graph/domains"),
    ("GET", "/graph/knowledge/export"), ("POST", "/graph/knowledge/import"),
    ("POST", "/graph/knowledge/import/validate"), ("POST", "/graph/cypher/read"),
]
ADMIN = [
    ("GET", "/v1/admin/knowledge-stats"), ("GET", "/v1/admin/ontology-gaps"),
    ("GET", "/v1/admin/planner-patterns"), ("GET", "/v1/admin/tool-eval"),
    ("GET", "/v1/admin/token-timeline"),
]
INGEST = {"session_summary": "hello"}


@pytest.mark.parametrize("method,path", GRAPH + ADMIN)
def test_anonymous_is_rejected(client, method, path):
    r = client.request(method, path, json={} if method == "POST" else None)
    assert r.status_code == 401, (path, r.text)


@pytest.mark.parametrize("method,path", GRAPH + ADMIN)
def test_invalid_key_is_rejected(client, method, path):
    r = client.request(method, path, headers=_h("moe-sk-wrong"), json={} if method == "POST" else None)
    assert r.status_code == 401, (path, r.text)


@pytest.mark.parametrize("method,path", GRAPH + ADMIN)
def test_plain_user_key_is_not_admin(client, method, path):
    r = client.request(method, path, headers=_h(USER), json={} if method == "POST" else None)
    assert r.status_code == 403, (path, r.text)


def test_system_key_passes_the_gate_on_the_cypher_route(client):
    r = client.post("/graph/cypher/read", headers=_h(SYSTEM), json={})
    assert r.status_code in (400, 503)  # reaches the handler's own validation


def test_memory_ingest_requires_a_key(client):
    assert client.post("/v1/memory/ingest", json=INGEST).status_code == 401
    r = client.post("/v1/memory/ingest", json=INGEST, headers=_h("moe-sk-wrong"))
    assert r.status_code == 401


def _capture(monkeypatch):
    sent, coros = [], []

    async def fake_publish(topic, payload):
        sent.append(payload)

    monkeypatch.setattr(feedback, "_kafka_publish", fake_publish)
    monkeypatch.setattr(feedback, "asyncio", types.SimpleNamespace(create_task=coros.append))
    return sent, coros


def test_memory_ingest_is_stored_for_the_callers_tenant(client, monkeypatch):
    sent, coros = _capture(monkeypatch)
    r = client.post("/v1/memory/ingest", json=INGEST, headers=_h(USER))
    assert r.status_code == 200, r.text
    asyncio.run(coros[0])
    assert sent[0]["tenant_id"] == "user:u1"


def test_memory_ingest_with_system_key_keeps_no_tenant(client, monkeypatch):
    sent, coros = _capture(monkeypatch)
    r = client.post("/v1/memory/ingest", json=INGEST, headers=_h(SYSTEM))
    assert r.status_code == 200, r.text
    asyncio.run(coros[0])
    assert sent[0]["tenant_id"] is None
