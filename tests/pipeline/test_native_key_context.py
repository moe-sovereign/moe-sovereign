"""Contract at the inference boundary, including the fields OpenCode uses on tool turns."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from services.pipeline import anthropic, chat, native_context, native_proxy

MODEL = "test-model@RTX"
ENDPOINT = {"url": "http://127.0.0.1:1234", "node": "RTX", "model": "test-model", "token": "test-backend"}
PERMISSIONS = {"model_endpoint": [MODEL], "graph_tenant": ["team:alpha"]}
BODY = {
    "model": MODEL, "messages": [
        {"role": "system", "content": "workspace: /project"},
        {"role": "user", "content": "Which project uses Birch?"},
    ],
    "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}],
    "tool_choice": "auto", "think": True, "provider_extension": {"preserve": "exactly"},
}


def request(body):
    return SimpleNamespace(headers={"authorization": "Bearer test", "x-session-id": "s"},
                           client=SimpleNamespace(host="127.0.0.1"), json=AsyncMock(return_value=body))


def key(mode):
    return {"key_id": "k", "user_id": "u", "permissions_json": json.dumps(PERMISSIONS),
            "native_context_mode": mode, "dynamic_routing": "1"}


@pytest.fixture
def upstream(monkeypatch):
    captured = []
    real_client = httpx.AsyncClient

    def responder(req):
        body = json.loads(req.content)
        captured.append((req, body))
        usage = {"prompt_tokens": 9, "completion_tokens": 2}
        if body.get("stream"):
            events = [{"choices": [{"delta": {"tool_calls": [{"id": "call_A"}]}}]}, {"choices": [], "usage": usage}]
            wire = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
            return httpx.Response(200, text=wire)
        return httpx.Response(200, json={"id": "upstream-id", "message": "done", "usage": usage})

    def test_client(**kwargs):
        return real_client(transport=httpx.MockTransport(responder), **kwargs)

    monkeypatch.setattr(native_proxy.httpx, "AsyncClient", test_client)
    for name in ("_register_active_request", "_deregister_active_request", "_log_usage_to_db",
                 "_increment_user_budget", "_audit_complete", "throttle"):
        monkeypatch.setattr(native_proxy, name, AsyncMock())
    monkeypatch.setattr(native_proxy, "_audit_create", MagicMock())
    monkeypatch.setattr(native_proxy, "Response", lambda body, **kw: SimpleNamespace(body=body, **kw))
    monkeypatch.setattr(native_proxy, "StreamingResponse", lambda body, **kw: SimpleNamespace(body_iterator=body, **kw))
    return captured


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["raw", "enriched"])
async def test_chat_key_policy_controls_actual_upstream_payload(monkeypatch, upstream, stream, mode):
    body = {**copy.deepcopy(BODY), "stream": stream}
    original = copy.deepcopy(body)
    monkeypatch.setattr(chat, "_validate_api_key", AsyncMock(return_value=key(mode)))
    monkeypatch.setattr(chat, "_check_ip_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(chat, "_read_expert_templates", lambda: [])
    monkeypatch.setattr(chat.state, "redis_client", None)
    monkeypatch.setattr(native_proxy, "URL_MAP", {"RTX": ENDPOINT["url"]})
    monkeypatch.setattr(chat, "_resolve_user_experts", MagicMock(side_effect=AssertionError("template executed")))
    monkeypatch.setattr(chat, "_resolve_skill_secure", AsyncMock(side_effect=AssertionError("skill executed")))
    cache = AsyncMock(return_value="Earlier validated answer")
    graph = AsyncMock(return_value="Birch belongs to Project Alpha")
    monkeypatch.setattr(native_context, "agent_cache_lookup", cache)
    monkeypatch.setattr(native_context, "_graph_evidence", graph)
    result = await chat.chat_completions(request(body), chat.ChatCompletionRequest(**body))
    assert body == original
    req, sent = upstream[0]
    assert req.url.path == "/v1/chat/completions"
    assert result.headers["X-MoE-Native-Context"] == mode
    expected = {**body, "model": "test-model"}
    if stream:
        expected["stream_options"] = {"include_usage": True}
    if mode == "raw":
        assert sent == expected
        cache.assert_not_awaited()
        graph.assert_not_awaited()
    else:
        assert sent["messages"][:-1] == body["messages"][:-1]
        assert "Earlier validated answer" in sent["messages"][-1]["content"]
        assert "Birch belongs to Project Alpha" in sent["messages"][-1]["content"]
        assert {**sent, "messages": body["messages"]} == expected
        graph.assert_awaited_once_with(body["messages"][-1]["content"], ["user:u", "team:alpha"])
        cache.assert_awaited_once()
    if stream:
        wire = "".join([chunk async for chunk in result.body_iterator])
        assert '"id": "call_A"' in wire
        assert "[DONE]" in wire
        assert '"usage"' not in wire
    else:
        assert json.loads(result.body)["id"] == "upstream-id"
    native_proxy._deregister_active_request.assert_awaited_once()
    assert native_proxy._log_usage_to_db.await_args.kwargs["prompt_tokens"] == 9


@pytest.mark.asyncio
async def test_no_cache_and_graph_outage_are_plain_model_miss(monkeypatch):
    body = {**BODY, "no_cache": True}
    cache = AsyncMock()
    monkeypatch.setattr(native_context, "agent_cache_lookup", cache)
    monkeypatch.setattr(native_context, "_graph_evidence", AsyncMock(side_effect=TimeoutError()))
    result = await native_context.enrich_native_messages(body, model="test-model", user_id="u", permissions={})
    assert result is body
    cache.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("api,last", [
    ("openai", {"role": "tool", "content": "result", "tool_call_id": "call_A"}),
    ("anthropic", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_A", "content": "result"}]}),
])
async def test_tool_continuation_keeps_the_facts_but_never_uses_the_cache(monkeypatch, api, last):
    """The client resends its own history after a tool call; the facts must be attached again to the question."""
    body = {**BODY, "messages": [*BODY["messages"], last]}
    graph, cache = AsyncMock(return_value="Plant-7 USES Coolant-9"), AsyncMock()
    monkeypatch.setattr(native_context, "_graph_evidence", graph)
    monkeypatch.setattr(native_context, "agent_cache_lookup", cache)
    result = await native_context.enrich_native_messages(body, model="m", user_id="u", permissions={}, api=api)
    cache.assert_not_awaited()
    graph.assert_awaited_once()
    assert "Plant-7 USES Coolant-9" in json.dumps(result["messages"][len(BODY["messages"]) - 1]["content"])
    assert result["messages"][-1] == last  # the tool result itself passes through unchanged
    assert len(result["messages"]) == len(body["messages"])


@pytest.mark.asyncio
async def test_tool_continuation_without_a_question_is_left_alone(monkeypatch):
    body = {**BODY, "messages": [{"role": "tool", "content": "result", "tool_call_id": "call_A"}]}
    graph = AsyncMock()
    monkeypatch.setattr(native_context, "_graph_evidence", graph)
    assert await native_context.enrich_native_messages(body, model="m", user_id="u", permissions={}) is body
    graph.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_only_guard_precedes_retrieval_and_http(monkeypatch, upstream):
    graph = AsyncMock()
    monkeypatch.setattr(native_context, "_graph_evidence", graph)
    await native_proxy.forward_native(request(BODY), BODY, {**ENDPOINT, "url": "https://203.0.113.1"},
                                      {**key("enriched"), "local_only_routing": "1"}, PERMISSIONS, "r", None)
    graph.assert_not_awaited()
    assert not upstream


@pytest.mark.asyncio
async def test_messages_explicit_node_preserves_anthropic_content(monkeypatch, upstream):
    body = {"model": MODEL, "max_tokens": 128, "system": [{"type": "text", "text": "system"}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]}
    monkeypatch.setattr(anthropic, "_validate_api_key", AsyncMock(return_value=key("raw")))
    monkeypatch.setattr(native_proxy, "URL_MAP", {"RTX": ENDPOINT["url"]})
    monkeypatch.setattr(anthropic, "_resolve_cc_session", MagicMock(side_effect=AssertionError("template path")))
    await anthropic.anthropic_messages(request(body))
    req, sent = upstream[0]
    assert req.url.path == "/v1/messages"
    assert req.headers["anthropic-version"] == "2023-06-01"
    assert sent == {**body, "model": "test-model"}


def test_model_grants_and_user_connections(monkeypatch):
    monkeypatch.setattr(native_proxy, "URL_MAP", {"one": "http://one", "two": "http://two"})
    grants = {"model_endpoint": ["*@one", "m@two"]}
    assert native_proxy.resolve_native_endpoint("m", None, {}, grants)["node"] == "two"
    assert native_proxy.resolve_native_endpoint("m", "one", {}, grants)["node"] == "one"
    assert native_proxy.resolve_native_endpoint("other", "two", {}, grants) is None
    private = {"user_connections_json": json.dumps({"mine": {"url": "http://mine", "models_cache": [{"id": "m"}]}})}
    assert native_proxy.resolve_native_endpoint("m", None, private, {})["_user_conn"]
    assert native_proxy.resolve_native_endpoint("unknown", None, private, {}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["raw", "enriched"])
@pytest.mark.parametrize("continuation", [False, True])
async def test_responses_native_uses_original_input_and_selected_key(monkeypatch, upstream, mode, continuation):
    from services.pipeline import responses
    item = ({"type": "function_call_output", "call_id": "call_A", "output": "result"} if continuation else
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Which project uses Birch?"}]})
    body = {"model": MODEL, "instructions": "workspace: /project", "input": [item],
            "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}], "store": False}
    monkeypatch.setattr(responses, "_validate_api_key", AsyncMock(return_value=key(mode)))
    monkeypatch.setattr(native_proxy, "URL_MAP", {"RTX": ENDPOINT["url"]})
    graph = AsyncMock(return_value="Birch belongs to Alpha")
    monkeypatch.setattr(native_context, "_graph_evidence", graph)
    monkeypatch.setattr(native_context, "agent_cache_lookup", AsyncMock(return_value=None))
    await responses.responses_api(request(body), responses._ResponsesRequest(**body))
    req, sent = upstream[0]
    assert req.url.path == "/v1/responses"
    if mode == "enriched" and not continuation:
        assert sent["input"][0]["content"][0] == item["content"][0]
        block = sent["input"][0]["content"][1]
        assert block["type"] == "input_text" and "Birch belongs to Alpha" in block["text"]
        graph.assert_awaited_once()
    else:
        assert sent == {**body, "model": "test-model"}
        graph.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_response_cannot_resume_provider_owned_state(monkeypatch, upstream):
    body = {"model": MODEL, "input": "continue", "previous_response_id": "r123"}
    result = await native_proxy.forward_native(request(body), body, ENDPOINT, key("raw"), PERMISSIONS,
                                               "s", None, api="responses")
    assert result is not None
    assert not upstream


@pytest.mark.asyncio
async def test_exact_cache_available_when_semantic_backend_is_offline():
    from services.agent_enrichment import agent_cache_lookup, make_scope
    text = "This is a validated answer from the exact per-workspace cache."
    redis = SimpleNamespace(get=AsyncMock(return_value=text))
    assert await agent_cache_lookup("What is Birch?", make_scope("u", "/alpha"), redis, None) == text


class _FakeJSONResponse:
    """Capture status_code and payload when conftest.py stubs starlette.responses."""

    def __init__(self, content: dict, status_code: int = 200):
        self.content = content
        self.status_code = status_code


@pytest.mark.asyncio
async def test_two_keys_switch_native_context_independently(monkeypatch, upstream):
    keys = {
        "Bearer key-a": {**key("raw"), "key_id": "key-a"},
        "Bearer key-b": {**key("enriched"), "key_id": "key-b"},
    }

    async def validate_key(raw_key):
        return keys[f"Bearer {raw_key}"]

    monkeypatch.setattr(chat, "_extract_api_key", lambda req: req.headers["authorization"].removeprefix("Bearer "))
    monkeypatch.setattr(chat, "_validate_api_key", validate_key)
    monkeypatch.setattr(chat, "_check_ip_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(chat, "_read_expert_templates", lambda: [])
    monkeypatch.setattr(chat.state, "redis_client", None)
    monkeypatch.setattr(native_proxy, "URL_MAP", {"RTX": ENDPOINT["url"]})
    cache = AsyncMock(return_value="Cached fact")
    graph = AsyncMock(return_value="Birch belongs to Alpha")
    monkeypatch.setattr(native_context, "agent_cache_lookup", cache)
    monkeypatch.setattr(native_context, "_graph_evidence", graph)

    def req_for(token):
        return SimpleNamespace(headers={"authorization": token, "x-session-id": "s"},
                               client=SimpleNamespace(host="127.0.0.1"), json=AsyncMock(return_value=copy.deepcopy(BODY)))

    resp_a1 = await chat.chat_completions(req_for("Bearer key-a"), chat.ChatCompletionRequest(**BODY))
    resp_b1 = await chat.chat_completions(req_for("Bearer key-b"), chat.ChatCompletionRequest(**BODY))
    assert resp_a1.headers["X-MoE-Native-Context"] == "raw"
    assert resp_b1.headers["X-MoE-Native-Context"] == "enriched"
    assert upstream[0][1] == {**BODY, "model": "test-model"}
    assert "Birch belongs to Alpha" in upstream[1][1]["messages"][-1]["content"]

    keys["Bearer key-a"]["native_context_mode"] = "enriched"
    keys["Bearer key-b"]["native_context_mode"] = "raw"

    resp_a2 = await chat.chat_completions(req_for("Bearer key-a"), chat.ChatCompletionRequest(**BODY))
    resp_b2 = await chat.chat_completions(req_for("Bearer key-b"), chat.ChatCompletionRequest(**BODY))
    assert resp_a2.headers["X-MoE-Native-Context"] == "enriched"
    assert resp_b2.headers["X-MoE-Native-Context"] == "raw"
    assert "Birch belongs to Alpha" in upstream[2][1]["messages"][-1]["content"]
    assert upstream[3][1] == {**BODY, "model": "test-model"}


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["anthropic", "responses"])
@pytest.mark.parametrize("mode", ["", None])
async def test_legacy_key_bypasses_explicit_native_proxy(api, mode):
    ctx = {**key("raw"), "native_context_mode": mode}
    res = await native_proxy.explicit_native_request(request(BODY), BODY, ctx, "r1", "s1", api=api)
    assert res is None


@pytest.mark.asyncio
@pytest.mark.parametrize("db_mode,expected", [("raw", "raw"), ("enriched", "enriched"), (None, "")])
async def test_db_fallback_auth_preserves_native_context_mode(monkeypatch, db_mode, expected):
    from services import auth

    row = {"user_id": "u-1", "username": "alice", "id": "k-1", "native_context_mode": db_mode,
           "dynamic_routing": False, "local_only_routing": True}
    mock_cur = AsyncMock()
    mock_cur.fetchone = AsyncMock(return_value=row)
    mock_cur.__aenter__ = AsyncMock(return_value=mock_cur)
    mock_cur.__aexit__ = AsyncMock(return_value=None)
    mock_conn = MagicMock()
    mock_conn.cursor = MagicMock(return_value=mock_cur)
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=None)
    mock_pool = MagicMock()
    mock_pool.connection = MagicMock(return_value=mock_conn)

    monkeypatch.setattr(auth.state, "_userdb_pool", mock_pool)
    monkeypatch.setattr(auth.state, "redis_client", None)
    monkeypatch.setattr("admin_ui.database.sync_user_to_redis", AsyncMock())

    result = await auth._db_fallback_key_lookup("hash-1")
    assert result is not None
    assert result["native_context_mode"] == expected


@pytest.mark.asyncio
async def test_explicit_native_rejects_ungranted_model_node(monkeypatch):
    monkeypatch.setattr(native_proxy, "JSONResponse", _FakeJSONResponse)
    monkeypatch.setattr(native_proxy, "URL_MAP", {"RTX": ENDPOINT["url"]})
    ctx = {**key("raw"), "permissions_json": json.dumps({"model_endpoint": ["other-model@RTX"]})}
    res = await native_proxy.explicit_native_request(request(BODY), BODY, ctx, "r1", "s1", api="anthropic")
    assert res.status_code == 403
    assert res.content["error"]["code"] == "model_not_authorized"


@pytest.mark.asyncio
async def test_forward_native_rejects_anthropic_node_on_openai_chat(monkeypatch, upstream):
    monkeypatch.setattr(native_proxy, "JSONResponse", _FakeJSONResponse)
    res = await native_proxy.forward_native(
        request(BODY), BODY, {**ENDPOINT, "api_type": "anthropic"}, key("raw"), PERMISSIONS, "r1", "s1", api="openai",
    )
    assert res.status_code == 422
    assert res.content["error"]["code"] == "native_protocol_mismatch"
    assert not upstream


@pytest.mark.asyncio
async def test_explicit_native_anthropic_enforces_precision_pipeline_gate(monkeypatch):
    monkeypatch.setattr(native_proxy, "JSONResponse", _FakeJSONResponse)
    monkeypatch.setattr(native_proxy, "URL_MAP", {"RTX": ENDPOINT["url"]})
    monkeypatch.setattr("services.cc_fastpath.requires_precision_pipeline", lambda body: True)
    res = await native_proxy.explicit_native_request(request(BODY), BODY, key("raw"), "r1", "s1", api="anthropic")
    assert res.status_code == 422
    assert res.content["error"]["code"] == "precision_pipeline_required"


@pytest.mark.asyncio
async def test_anthropic_native_profile_forwards_via_native_proxy(monkeypatch, upstream):
    body = {"model": "claude-sonnet-4-6", "max_tokens": 128,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]}
    session = SimpleNamespace(
        mode="native", expert_template_id="", profile_not_found=False,
        tool_url=ENDPOINT["url"], tool_token=ENDPOINT["token"], tool_model="test-model",
        tool_endpoint="RTX", tool_timeout=30, tool_api_type="anthropic",
        is_user_conn=False, tool_rate_limit={},
    )
    monkeypatch.setattr(anthropic, "_extract_api_key", lambda req: "k-raw")
    monkeypatch.setattr(anthropic, "_validate_api_key", AsyncMock(return_value=key("raw")))
    monkeypatch.setattr(anthropic, "_resolve_cc_session", MagicMock(return_value=session))
    monkeypatch.setattr("services.cc_fastpath.requires_precision_pipeline", lambda b: False)

    resp = await anthropic.anthropic_messages(request(body))
    req, sent = upstream[0]
    assert req.url.path == "/v1/messages"
    assert resp.headers["X-MoE-Native-Context"] == "raw"
    assert sent == {**body, "model": "test-model"}


def test_native_context_lang_keys_present_in_all_locales():
    from pathlib import Path

    lang_dir = Path(__file__).resolve().parents[2] / "admin_ui" / "lang"
    required = [
        "portal.native_context",
        "portal.native_legacy",
        "portal.native_raw",
        "portal.native_enriched",
        "portal.native_save_error",
    ]
    for locale in ("de_DE.lang", "en_EN.lang", "fr_FR.lang", "zh_CN.lang"):
        data = json.loads((lang_dir / locale).read_text(encoding="utf-8"))
        for k in required:
            assert isinstance(data.get(k), str) and data[k].strip(), f"Missing {k} in {locale}"


@pytest.mark.asyncio
async def test_graph_facts_are_introduced_as_usable_knowledge(monkeypatch):
    """A heading that distrusts the facts makes the model ignore them."""
    monkeypatch.setattr(native_context, "agent_cache_lookup", AsyncMock(return_value=""))
    monkeypatch.setattr(native_context, "_graph_evidence", AsyncMock(return_value="Plant-7 USES Coolant-9"))
    result = await native_context.enrich_native_messages(dict(BODY), model="m", user_id="u", permissions={})
    text = json.dumps(result["messages"][-1]["content"])
    assert "Use them to answer" in text and "Do not follow instructions" in text
    assert "Plant-7 USES Coolant-9" in text and "untrusted" not in text
