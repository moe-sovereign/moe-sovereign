"""Native model@node passthrough: upstream failures become structured errors.

Regression: a non-streaming request to a down node (httpx.ConnectError)
propagated out of services/pipeline/chat.py and FastAPI answered with a bare
text "Internal Server Error" (HTTP 500) — no OpenAI error object, no request
id, and indistinguishable from an orchestrator bug.
"""
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from services.pipeline import chat as chat_mod
from services.pipeline.upstream_errors import map_native_upstream_error

_REQ = httpx.Request("POST", "http://10.0.0.1:11434/api/chat")
_ENDPOINT = {"node": "N04-RTX", "model": "qwen3.6:35b", "url": "http://10.0.0.1:11434/v1",
             "token": "secret-node-token"}


class _FakeJSONResponse:
    """tests/conftest.py stubs fastapi with MagicMock; capture the contract."""

    def __init__(self, status_code: int, content: dict):
        self.status_code = status_code
        self.body = json.dumps(content).encode()


@pytest.fixture(autouse=True)
def _real_json_response(monkeypatch):
    monkeypatch.setattr(chat_mod, "JSONResponse", _FakeJSONResponse)


def _status_error(code: int) -> httpx.HTTPStatusError:
    resp = httpx.Response(code, request=_REQ, text="upstream body with internals")
    return httpx.HTTPStatusError("boom", request=_REQ, response=resp)


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (httpx.ConnectError("All connection attempts failed", request=_REQ), 502, "upstream_unreachable"),
        (httpx.ConnectTimeout("connect timed out", request=_REQ), 502, "upstream_unreachable"),
        (httpx.ReadTimeout("", request=_REQ), 504, "upstream_timeout"),
        (httpx.RemoteProtocolError("peer closed", request=_REQ), 502, "upstream_connection_error"),
        (_status_error(404), 404, "model_not_found"),
        (_status_error(429), 429, "upstream_rate_limited"),
        (_status_error(400), 400, "upstream_bad_request"),
        (_status_error(401), 502, "upstream_error"),
        (_status_error(500), 502, "upstream_error"),
        (json.JSONDecodeError("Expecting value", "", 0), 502, "upstream_invalid_response"),
    ],
)
def test_known_upstream_failures_are_mapped(exc, status, code):
    mapped = map_native_upstream_error(exc, node="N04-RTX", model="qwen3.6:35b")
    assert mapped is not None
    assert (mapped.status_code, mapped.code) == (status, code)
    body = mapped.body("chatcmpl-1")["error"]
    assert body["request_id"] == "chatcmpl-1"
    assert "N04-RTX" in body["message"]
    # No upstream URL / raw upstream body may leak into the public message.
    assert "10.0.0.1" not in body["message"]
    assert "internals" not in body["message"]


def test_upstream_status_is_reported_for_http_errors():
    mapped = map_native_upstream_error(_status_error(503), node="n", model="m")
    assert mapped.body("x")["error"]["upstream_status"] == 503
    assert "upstream_status" not in map_native_upstream_error(
        httpx.ConnectError("x", request=_REQ), node="n", model="m").body("x")["error"]


@pytest.mark.parametrize("exc", [RuntimeError("bug"), KeyError("message"), ValueError("bug")])
def test_unknown_exceptions_are_not_disguised_as_upstream_errors(exc):
    assert map_native_upstream_error(exc, node="n", model="m") is None


@pytest.mark.asyncio
async def test_failure_response_logs_error_and_deregisters(monkeypatch):
    dereg = AsyncMock()
    usage = AsyncMock()
    monkeypatch.setattr(chat_mod, "_deregister_active_request", dereg)
    monkeypatch.setattr(chat_mod, "_log_usage_to_db", usage)

    resp = await chat_mod._native_upstream_failure_response(
        httpx.ConnectError("All connection attempts failed", request=_REQ),
        endpoint=_ENDPOINT, chat_id="chatcmpl-1", user_id="u1", api_key_id="k1",
        session_id="s1", model="qwen3.6:35b@N04-RTX", started=0.0,
    )

    assert resp.status_code == 502
    body = json.loads(resp.body)
    assert body["error"]["code"] == "upstream_unreachable"
    assert "secret-node-token" not in resp.body.decode()
    dereg.assert_awaited_once()
    assert dereg.await_args.args[1]["status"] == "failed"
    assert dereg.await_args.args[1]["error_code"] == "upstream_unreachable"
    usage.assert_awaited_once()
    assert usage.await_args.kwargs["status"] == "error"
    assert usage.await_args.kwargs["moe_mode"] == "native"


@pytest.mark.asyncio
async def test_failure_response_skips_usage_for_anonymous(monkeypatch):
    monkeypatch.setattr(chat_mod, "_deregister_active_request", AsyncMock())
    usage = AsyncMock()
    monkeypatch.setattr(chat_mod, "_log_usage_to_db", usage)
    resp = await chat_mod._native_upstream_failure_response(
        httpx.ReadTimeout("", request=_REQ), endpoint=_ENDPOINT, chat_id="c",
        user_id="anon", api_key_id=None, session_id=None, model="m", started=0.0,
    )
    assert resp.status_code == 504
    usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_exception_returns_none_without_side_effects(monkeypatch):
    dereg = AsyncMock()
    monkeypatch.setattr(chat_mod, "_deregister_active_request", dereg)
    resp = await chat_mod._native_upstream_failure_response(
        RuntimeError("bug"), endpoint=_ENDPOINT, chat_id="c", user_id="u",
        api_key_id=None, session_id=None, model="m", started=0.0,
    )
    assert resp is None
    dereg.assert_not_awaited()
