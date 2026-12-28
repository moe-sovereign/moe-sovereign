"""Ollama's ``options`` field must not reach OpenAI-compatible cloud APIs.

Regression: NVIDIA NIM rejects unknown request fields with HTTP 400
("Unsupported parameter(s): options"). The tool-call passthrough sent
``options.num_ctx`` to every endpoint, and the Claude-Code pre-analysis sent a
literal ``extra_body`` field in its raw JSON body.
"""
import httpx
import pytest

from services.pipeline import anthropic as anthropic_mod
from services.pipeline import chat as chat_mod

_NVIDIA = "https://integrate.api.nvidia.com/v1"
_OLLAMA = "http://ollama:11434/v1"


def _fake_client(sent: list, response: dict):
    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kwargs):
            raise httpx.ConnectError("no /api/ps", request=httpx.Request("GET", url))

        async def post(self, url, json=None, **kwargs):
            sent.append((url, json))
            return httpx.Response(200, json=response, request=httpx.Request("POST", url))

    return _Client


async def _tool_call_payload(monkeypatch, url: str, token: str, model: str = "m") -> dict:
    sent: list = []
    completion = {"choices": [{"index": 0, "finish_reason": "stop",
                               "message": {"role": "assistant", "content": "ok"}}]}
    monkeypatch.setattr(chat_mod.httpx, "AsyncClient", _fake_client(sent, completion))
    monkeypatch.setattr(chat_mod, "_log_tool_eval", lambda record: None)
    request = chat_mod.ChatCompletionRequest(
        model=model, messages=[{"role": "user", "content": "hi"}], stream=False,
    )
    await chat_mod._handle_tool_calls(request, "chatcmpl-1", model, url, token, num_ctx=32768)
    assert len(sent) == 1
    return sent[0][1]


@pytest.mark.asyncio
async def test_tool_call_passthrough_sends_no_options_to_cloud_apis(monkeypatch):
    payload = await _tool_call_payload(monkeypatch, _NVIDIA, "nvapi-x")
    assert "options" not in payload


@pytest.mark.asyncio
async def test_tool_call_passthrough_keeps_num_ctx_for_ollama(monkeypatch):
    payload = await _tool_call_payload(monkeypatch, _OLLAMA, "ollama")
    assert payload["options"] == {"num_ctx": 32768}


@pytest.mark.asyncio
async def test_cc_preanalysis_sends_only_openai_fields(monkeypatch):
    sent: list = []
    completion = {"choices": [{"message": {"content": "plan"}}]}
    monkeypatch.setattr(anthropic_mod.httpx, "AsyncClient", _fake_client(sent, completion))

    class _Redis:
        async def get(self, key):
            return None

        async def set(self, *args, **kwargs):
            return True

    await anthropic_mod._cc_expert_preanalysis(
        session_id="s1", user_query="task", planner_model="m",
        planner_url=_NVIDIA, planner_token="nvapi-x", planner_prompt="",
        redis_client=_Redis(), delay_s=0,
    )
    assert len(sent) == 1
    assert "extra_body" not in sent[0][1]
    assert "options" not in sent[0][1]
