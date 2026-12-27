"""Native model@server requests served by MCP model endpoints (agent harness bridge)."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from routes import models as models_route
from services import mcp_model_client, mcp_model_registry
from services.pipeline import chat, mcp_native, native_context, native_proxy

SERVERS = {"mcp-claude-agent": {
    "url": "http://host.docker.internal:8792/claude/mcp", "token": "bridge-token", "display_name": "Claude Agent",
    "mcp_harness": "", "mcp_ask_tool": "", "mcp_models_tool": "", "timeout": 600.0,
    "models": ["claude-sonnet-5-5", "sonnet"],
}}
MODEL = "claude-sonnet-5-5@mcp-claude-agent"
BODY = {"model": MODEL, "messages": [
    {"role": "system", "content": "Be brief."},
    {"role": "user", "content": "Which project uses Birch?"},
], "tools": [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]}


def request(body):
    return SimpleNamespace(headers={"authorization": "Bearer test"}, client=SimpleNamespace(host="127.0.0.1"),
                           json=AsyncMock(return_value=body))


def key(mode=None, perms=None, conns=None, **extra):
    ctx = {"key_id": "k", "user_id": "u", "permissions_json": json.dumps(perms or {"model_endpoint": ["*@mcp-claude-agent"]}),
           "user_connections_json": json.dumps(conns or {}), **extra}
    if mode:
        ctx["native_context_mode"] = mode
    return ctx


class FakeJSON:
    """starlette is stubbed in the test environment; keep status, body and headers inspectable."""

    def __init__(self, content, status_code=200, headers=None):
        self.status_code = status_code
        self.body = json.dumps(content).encode()
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}


class FakeStream:
    def __init__(self, body_iterator, media_type=None, headers=None):
        self.body_iterator = body_iterator
        self.status_code = 200
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(mcp_model_registry, "_snapshot", copy.deepcopy(SERVERS))
    monkeypatch.setattr(mcp_model_registry, "refresh", AsyncMock(return_value=SERVERS))
    for module in (mcp_native, native_proxy):
        monkeypatch.setattr(module, "JSONResponse", FakeJSON)
    monkeypatch.setattr(mcp_native, "StreamingResponse", FakeStream)


@pytest.fixture
def harness(monkeypatch, registry):
    """Fake bridge: records prompts, answers from a queue (str or exception)."""
    calls = []
    answers = []

    async def ask(url, token, *, model, prompt, timeout, cfg=None):
        calls.append({"url": url, "token": token, "model": model, "prompt": prompt, "timeout": timeout})
        answer = answers.pop(0) if answers else "Birch belongs to Project Alpha."
        if isinstance(answer, Exception):
            raise answer
        return {"result": answer, "usage": {"input_tokens": 40, "output_tokens": 7}}

    monkeypatch.setattr(mcp_native.mcp_model_client, "ask", ask)
    for name in ("_register_active_request", "_deregister_active_request", "_log_usage_to_db",
                 "_increment_user_budget", "_audit_complete", "throttle", "_record_stage"):
        monkeypatch.setattr(mcp_native, name, AsyncMock())
    monkeypatch.setattr(mcp_native, "_audit_create", MagicMock())
    return SimpleNamespace(calls=calls, answers=answers)


async def drain(response):
    return [chunk async for chunk in response.body_iterator]


# ── prompt flattening ───────────────────────────────────────────────────────

def test_openai_conversation_becomes_one_prompt_with_last_turn_last():
    body = {"messages": [
        {"role": "system", "content": "S"}, {"role": "user", "content": "first"},
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "grep", "arguments": "{}"}}]},
        {"role": "tool", "content": "found"}, {"role": "user", "content": [
            {"type": "text", "text": "second"}, {"type": "image_url", "image_url": {"url": "data:..."}}]},
    ]}
    prompt = mcp_native.conversation_to_prompt(body, "openai")
    assert prompt.startswith(mcp_native.PROMPT_INSTRUCTION)
    assert "<system>\nS\n</system>" in prompt
    assert '<tool_call>{"name": "grep", "arguments": {}}</tool_call>' in prompt
    assert "<tool_result>\nfound\n</tool_result>" in prompt
    assert prompt.endswith("[user]\nsecond\n[image omitted]")


def test_anthropic_and_responses_conversations():
    anthropic = {"system": [{"type": "text", "text": "Sys"}], "messages": [
        {"role": "user", "content": [{"type": "text", "text": "q1"}]},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hidden"},
                                          {"type": "tool_use", "name": "ls", "input": {"p": "."}}]},
        {"role": "user", "content": [{"type": "tool_result", "content": [{"type": "text", "text": "a.txt"}]}]},
    ]}
    prompt = mcp_native.conversation_to_prompt(anthropic, "anthropic")
    assert "hidden" not in prompt
    assert '<tool_call>{"name": "ls", "arguments": {"p": "."}}</tool_call>' in prompt
    assert prompt.endswith("<tool_result>\na.txt\n</tool_result>")
    responses = {"instructions": "I", "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        {"type": "function_call", "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "output": "42"},
    ]}
    prompt = mcp_native.conversation_to_prompt(responses, "responses")
    assert "<system>\nI\n</system>" in prompt and prompt.endswith("<tool_result>\n42\n</tool_result>")
    assert mcp_native.conversation_to_prompt({"input": "just text"}, "responses").endswith("[user]\njust text")


def test_prompt_limit_drops_oldest_turns_and_never_cuts_the_question():
    old = [{"role": "user", "content": f"old-{i} " + "x" * 400} for i in range(10)]
    body = {"messages": [*old, {"role": "user", "content": "the question"}]}
    prompt = mcp_native.conversation_to_prompt(body, "openai", max_chars=1500)
    assert len(prompt) <= 1500
    assert "[earlier turns omitted]" in prompt and "old-0" not in prompt and "old-9" in prompt
    assert prompt.endswith("the question")
    with pytest.raises(mcp_native.PromptTooLarge):
        mcp_native.conversation_to_prompt({"messages": [{"role": "user", "content": "y" * 2000}]}, "openai",
                                          max_chars=1000)


def test_usage_normalisation_and_estimate():
    assert mcp_native.normalize_usage({"input_tokens": 5, "cache_read_input_tokens": 100, "output_tokens": 3},
                                      "p", "a") == (105, 3)
    assert mcp_native.normalize_usage({"prompt_tokens": 9, "completion_tokens": 2}, "p", "a") == (9, 2)
    assert mcp_native.normalize_usage({}, "p" * 400, "a" * 40) == (100, 10)


# ── endpoint resolution, permissions, local_only ────────────────────────────

def test_admin_server_grants(registry):
    perms = {"model_endpoint": ["*@mcp-claude-agent"]}
    pinned = native_proxy.resolve_native_endpoint("opus", "mcp-claude-agent", key(), perms)
    assert pinned["api_type"] == "mcp" and pinned["model"] == "opus" and pinned["token"] == "bridge-token"
    # A floating request only matches models the server lists.
    assert native_proxy.resolve_native_endpoint("opus", None, key(), perms) is None
    assert native_proxy.resolve_native_endpoint("sonnet", None, key(), perms)["node"] == "mcp-claude-agent"
    assert native_proxy.resolve_native_endpoint("opus", "mcp-claude-agent", key(),
                                                {"model_endpoint": ["sonnet@mcp-claude-agent"]}) is None


def test_private_mcp_connection_requires_feature_or_admin(registry):
    conns = {"my-codex": {"url": "http://host.docker.internal:8792/codex/mcp", "api_type": "mcp", "api_key": "t",
                          "models_cache": [{"id": "gpt-6"}]}}
    no_feature = {"model_endpoint": []}
    assert native_proxy.resolve_native_endpoint("gpt-6", "my-codex", key(conns=conns), no_feature) is None
    with_feature = {"feature": ["mcp_connections"]}
    endpoint = native_proxy.resolve_native_endpoint("gpt-6", "my-codex", key(conns=conns), with_feature)
    assert endpoint["api_type"] == "mcp" and endpoint["_user_conn"] is True
    admin = native_proxy.resolve_native_endpoint("gpt-6", "my-codex", key(conns=conns, is_admin="1"), no_feature)
    assert admin is not None


def test_mcp_endpoint_never_satisfies_local_only(registry):
    endpoint = native_proxy.resolve_native_endpoint("sonnet", "mcp-claude-agent", key(),
                                                    {"model_endpoint": ["*@mcp-claude-agent"]})
    assert native_proxy.egress_allowed(endpoint, local_only=False)
    assert not native_proxy.egress_allowed(endpoint, local_only=True)


@pytest.mark.asyncio
async def test_local_only_key_is_rejected_before_any_harness_call(harness):
    perms = {"model_endpoint": ["*@mcp-claude-agent"], "moe_mode": ["moe-auto:local-only"]}
    endpoint = native_proxy.resolve_native_endpoint("sonnet", "mcp-claude-agent", key(), perms)
    result = await native_proxy.forward_native(request(BODY), copy.deepcopy(BODY), endpoint, key("enriched", perms),
                                               perms, "rid", None)
    assert result.status_code == 403 and b"local_only_violation" in result.body
    assert harness.calls == []


# ── dispatch and wire formats ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_chat_route_reaches_mcp_without_native_policy_and_returns_openai_json(monkeypatch, harness):
    body = copy.deepcopy(BODY)
    monkeypatch.setattr(chat, "_validate_api_key", AsyncMock(return_value=key()))
    monkeypatch.setattr(chat, "_check_ip_rate_limit", AsyncMock(return_value=True))
    monkeypatch.setattr(chat, "_read_expert_templates", lambda: [])
    monkeypatch.setattr(chat.state, "redis_client", None)
    monkeypatch.setattr(chat, "_resolve_user_experts", MagicMock(side_effect=AssertionError("template executed")))
    result = await chat.chat_completions(request(body), chat.ChatCompletionRequest(**body))
    data = json.loads(result.body)
    assert data["object"] == "chat.completion" and data["model"] == MODEL
    assert data["choices"][0]["message"]["content"] == "Birch belongs to Project Alpha."
    assert data["usage"] == {"prompt_tokens": 40, "completion_tokens": 7, "total_tokens": 47}
    assert result.headers["x-moe-native-context"] == "raw"
    assert result.headers["x-moe-mcp-tools"] == "bridged"
    call = harness.calls[0]
    assert call["model"] == "claude-sonnet-5-5" and call["token"] == "bridge-token"
    assert call["prompt"].endswith("[user]\nWhich project uses Birch?")


@pytest.mark.asyncio
async def test_enriched_mode_attaches_knowledge_and_writes_back(monkeypatch, harness):
    monkeypatch.setattr(native_context, "_graph_evidence", AsyncMock(return_value="Birch belongs to Project Alpha"))
    monkeypatch.setattr(native_context, "agent_cache_lookup", AsyncMock(return_value=""))
    stored = []
    monkeypatch.setattr("services.pipeline.native_writeback.NATIVE_ENRICHED_WRITEBACK", True)
    monkeypatch.setattr(mcp_native.NativeWriteback, "store",
                        lambda self, **kw: stored.append((self.query, self.answer())))
    perms = {"model_endpoint": ["*@mcp-claude-agent"], "graph_tenant": ["team:alpha"]}
    endpoint = native_proxy.resolve_native_endpoint("sonnet", "mcp-claude-agent", key(), perms)
    result = await native_proxy.forward_native(request(BODY), copy.deepcopy(BODY), endpoint,
                                               key("enriched", perms), perms, "rid", None)
    assert result.status_code == 200
    assert native_context.REFERENCE_HEADING in harness.calls[0]["prompt"]
    assert "Birch belongs to Project Alpha" in harness.calls[0]["prompt"]
    # The question is stored without the attached evidence; the answer is the harness text.
    assert stored == [("Which project uses Birch?", "Birch belongs to Project Alpha.")]


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["openai", "anthropic", "responses"])
async def test_streaming_wire_formats_with_keepalive(monkeypatch, harness, api):
    monkeypatch.setattr(mcp_native, "KEEPALIVE_S", 0.01)
    slow = mcp_native.mcp_model_client.ask

    async def delayed(*a, **kw):
        import asyncio
        await asyncio.sleep(0.05)
        return await slow(*a, **kw)
    monkeypatch.setattr(mcp_native.mcp_model_client, "ask", delayed)
    body = {"model": MODEL, "stream": True, "stream_options": {"include_usage": True}}
    if api == "responses":
        body["input"] = "Which project uses Birch?"
    else:
        body["messages"] = [{"role": "user", "content": "Which project uses Birch?"}]
    endpoint = mcp_model_registry.endpoint_for("mcp-claude-agent", "sonnet")
    result = await native_proxy.forward_native(request(body), body, endpoint, key("raw"), {}, "rid", None, api=api)
    chunks = await drain(result)
    wire = "".join(chunks)
    assert any(c.startswith(": keep-alive") or c.startswith("event: ping") for c in chunks)
    assert "Birch belongs to Project Alpha." in wire
    if api == "openai":
        assert wire.rstrip().endswith("data: [DONE]") and '"total_tokens": 47' in wire
    elif api == "anthropic":
        assert "event: message_start" in wire and wire.rstrip().endswith('{"type": "message_stop"}')
    else:
        assert "event: response.completed" in wire and '"output_text"' in wire


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_harness_failures_become_structured_errors(harness, stream):
    harness.answers.append(mcp_model_client.McpModelError("mcp_timeout", "slow"))
    body = {**copy.deepcopy(BODY), "stream": stream}
    endpoint = mcp_model_registry.endpoint_for("mcp-claude-agent", "sonnet")
    result = await native_proxy.forward_native(request(body), body, endpoint, key("raw"), {}, "rid", None)
    if stream:
        wire = "".join(await drain(result))
        assert '"code": "mcp_timeout"' in wire and "data: [DONE]" in wire
    else:
        assert result.status_code == 504
        error = json.loads(result.body)["error"]
        assert error["code"] == "mcp_timeout" and "bridge-token" not in result.body.decode()
    mcp_native._log_usage_to_db.assert_awaited()
    assert mcp_native._log_usage_to_db.await_args.kwargs["status"] == "timeout"


@pytest.mark.asyncio
async def test_oversized_question_is_rejected_without_harness_call(monkeypatch, harness):
    monkeypatch.setattr(mcp_native, "MCP_NATIVE_MAX_PROMPT_CHARS", 500)
    monkeypatch.setattr(mcp_native.conversation_to_prompt, "__defaults__", (500,))
    body = {"model": MODEL, "messages": [{"role": "user", "content": "z" * 1000}]}
    endpoint = mcp_model_registry.endpoint_for("mcp-claude-agent", "sonnet")
    result = await native_proxy.forward_native(request(body), body, endpoint, key("raw"), {}, "rid", None)
    assert result.status_code == 413 and harness.calls == []


@pytest.mark.asyncio
async def test_messages_and_responses_facades_reach_mcp_for_legacy_keys(harness):
    body = {"model": MODEL, "max_tokens": 100, "messages": [{"role": "user", "content": "Hi"}]}
    result = await native_proxy.explicit_native_request(request(body), body, key(), "rid", None, api="anthropic")
    assert json.loads(result.body)["type"] == "message"
    # A non-MCP node keeps the old behaviour: legacy keys are not intercepted.
    other = {**body, "model": "qwen@RTX"}
    assert await native_proxy.explicit_native_request(request(other), other, key(), "rid", None, api="anthropic") is None


# ── model listing ───────────────────────────────────────────────────────────

def test_model_listing_follows_grants_and_feature(registry):
    conns = {"my-codex": {"api_type": "mcp", "models_cache": [{"id": "gpt-6"}]}}
    ids = lambda ctx, perms: [m["id"] for m in models_route._mcp_model_entries(ctx, perms, 1)]
    assert ids(key(conns=conns), {"model_endpoint": ["*@mcp-claude-agent"]}) == [
        "claude-sonnet-5-5@mcp-claude-agent", "sonnet@mcp-claude-agent"]
    assert ids(key(conns=conns), {"model_endpoint": ["opus@mcp-claude-agent"]}) == ["opus@mcp-claude-agent"]
    assert ids(key(conns=conns), {"feature": ["mcp_connections"]}) == ["gpt-6@my-codex"]
    assert ids(key(conns=conns), {}) == []


# ── limits that keep a subscription CLI in individual-use territory ──────────

class FakeRedis:
    def __init__(self, fail=False):
        self.counts, self.fail = {}, fail

    async def incr(self, key):
        if self.fail:
            raise RuntimeError("valkey down")
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key, seconds):
        return True


@pytest.mark.asyncio
async def test_hourly_cap_blocks_after_the_limit_and_names_the_wait(monkeypatch):
    monkeypatch.setattr(mcp_native, "MCP_MAX_CALLS_PER_HOUR", 3)
    monkeypatch.setattr(mcp_native.state, "redis_client", FakeRedis(), raising=False)
    waits = [await mcp_native.hourly_cap_wait("mcp-a") for _ in range(4)]
    assert waits[:3] == [0, 0, 0] and 0 < waits[3] <= 3601
    assert await mcp_native.hourly_cap_wait("mcp-b") == 0  # separate counter per server


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,redis", [(0, FakeRedis()), (3, None), (3, FakeRedis(fail=True))])
async def test_hourly_cap_is_off_without_limit_or_valkey(monkeypatch, cap, redis):
    monkeypatch.setattr(mcp_native, "MCP_MAX_CALLS_PER_HOUR", cap)
    monkeypatch.setattr(mcp_native.state, "redis_client", redis, raising=False)
    assert [await mcp_native.hourly_cap_wait("mcp-a") for _ in range(5)] == [0] * 5


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,expected_peak", [(2, 2), (0, 5)])
async def test_concurrent_turns_per_server_are_limited(monkeypatch, limit, expected_peak):
    import asyncio
    monkeypatch.setattr(mcp_native, "MCP_MAX_CONCURRENT", limit)
    monkeypatch.setattr(mcp_native, "_slots", {})
    running = peak = 0

    async def ask(*args, **kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return {"result": "ok"}

    monkeypatch.setattr(mcp_native.mcp_model_client, "ask", ask)
    await asyncio.gather(*(mcp_native.ask_limited("mcp-a", "url", "tok", model="m", prompt="p", timeout=5)
                           for _ in range(5)))
    assert peak == expected_peak


@pytest.mark.asyncio
async def test_over_the_hourly_cap_returns_429_without_calling_the_harness(monkeypatch, harness):
    monkeypatch.setattr(mcp_native, "MCP_MAX_CALLS_PER_HOUR", 1)
    monkeypatch.setattr(mcp_native.state, "redis_client", FakeRedis(), raising=False)
    perms = {"model_endpoint": ["*@mcp-claude-agent"]}
    endpoint = native_proxy.resolve_native_endpoint("sonnet", "mcp-claude-agent", key(), perms)
    first = await native_proxy.forward_native(request(BODY), copy.deepcopy(BODY), endpoint, key(), perms, "r1", None)
    second = await native_proxy.forward_native(request(BODY), copy.deepcopy(BODY), endpoint, key(), perms, "r2", None)
    assert first.status_code == 200 and second.status_code == 429
    assert int(second.headers["retry-after"]) > 0
    assert json.loads(second.body)["error"]["code"] == "mcp_rate_cap"
    assert len(harness.calls) == 1


@pytest.mark.asyncio
async def test_every_call_is_paced_per_server(monkeypatch, harness):
    monkeypatch.setattr(mcp_native, "MCP_RATE_LIMIT_RPS", 0.5)
    monkeypatch.setattr(mcp_native, "MCP_RATE_LIMIT_BURST", 4.0)
    monkeypatch.setattr(mcp_native.state, "redis_client", None, raising=False)
    perms = {"model_endpoint": ["*@mcp-claude-agent"]}
    endpoint = native_proxy.resolve_native_endpoint("sonnet", "mcp-claude-agent", key(), perms)
    await native_proxy.forward_native(request(BODY), copy.deepcopy(BODY), endpoint, key(), perms, "r1", None)
    mcp_native.throttle.assert_any_call("mcp-claude-agent", stage="native_dispatch", limit=[(0.5, 4.0)],
                                        key="mcp-server:mcp-claude-agent")


# ── client tool bridge ──────────────────────────────────────────────────────

BASH_TOOL = {"type": "function", "function": {"name": "bash", "description": "Run a shell command.", "parameters": {
    "type": "object", "required": ["command"], "properties": {"command": {"type": "string"}}}}}
CALL = '<tool_call>{"name": "bash", "arguments": {"command": "ls /srv"}}</tool_call>'


async def dispatch(body, api="openai"):
    endpoint = mcp_model_registry.endpoint_for("mcp-claude-agent", "sonnet")
    return await native_proxy.forward_native(request(body), body, endpoint, key("raw"), {}, "rid", None, api=api)


def chat_body(**extra):
    return {"model": MODEL, "messages": [{"role": "user", "content": "List /srv"}], "tools": [BASH_TOOL], **extra}


@pytest.mark.asyncio
async def test_tool_call_in_the_answer_is_returned_as_openai_tool_call(harness):
    harness.answers.append("I will look.\n" + CALL)
    result = await dispatch(chat_body())
    data = json.loads(result.body)
    choice = data["choices"][0]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] == "I will look."
    call = choice["message"]["tool_calls"][0]
    assert call["type"] == "function" and call["id"].startswith("call_") and call["function"]["name"] == "bash"
    assert json.loads(call["function"]["arguments"]) == {"command": "ls /srv"}
    assert result.headers["x-moe-mcp-tools"] == "bridged"
    prompt = harness.calls[0]["prompt"]
    assert "<tool_call>" in prompt and "- bash: Run a shell command." in prompt and prompt.endswith("[user]\nList /srv")
    assert "Do not use tools" not in prompt


@pytest.mark.asyncio
async def test_tool_result_turn_reaches_the_model_labelled_with_the_tool_name(harness):
    body = chat_body(messages=[
        {"role": "user", "content": "List /srv"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "ls /srv"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a.txt\nb.txt"},
    ])
    harness.answers.append("Two files: a.txt and b.txt.")
    data = json.loads((await dispatch(body)).body)
    assert data["choices"][0]["finish_reason"] == "stop"
    assert data["choices"][0]["message"]["content"] == "Two files: a.txt and b.txt."
    prompt = harness.calls[0]["prompt"]
    assert '<tool_call>{"name": "bash", "arguments": {"command": "ls /srv"}}</tool_call>' in prompt
    assert prompt.endswith('<tool_result name="bash">\na.txt\nb.txt\n</tool_result>')


@pytest.mark.asyncio
async def test_unusable_tool_call_is_retried_once_and_usage_is_summed(harness):
    harness.answers.extend(['<tool_call>{"name": "bash", "arguments": {"command": ', CALL])
    data = json.loads((await dispatch(chat_body())).body)
    assert len(harness.calls) == 2 and "not a usable tool call" in harness.calls[1]["prompt"]
    assert data["choices"][0]["finish_reason"] == "tool_calls"
    assert data["usage"] == {"prompt_tokens": 80, "completion_tokens": 14, "total_tokens": 94}


@pytest.mark.asyncio
async def test_retry_happens_at_most_once(harness):
    harness.answers.extend(["<tool_call>{broken", "<tool_call>{still broken"])
    data = json.loads((await dispatch(chat_body())).body)
    assert len(harness.calls) == 2
    assert data["choices"][0]["finish_reason"] == "stop" and "still broken" in data["choices"][0]["message"]["content"]


@pytest.mark.asyncio
async def test_required_tool_choice_retries_a_plain_answer(harness):
    harness.answers.extend(["I cannot do that.", CALL])
    data = json.loads((await dispatch(chat_body(tool_choice="required"))).body)
    assert len(harness.calls) == 2 and "You must call a tool" in harness.calls[0]["prompt"]
    assert data["choices"][0]["finish_reason"] == "tool_calls"


@pytest.mark.asyncio
async def test_tool_choice_none_keeps_the_plain_text_path(harness):
    data = json.loads((await dispatch(chat_body(tool_choice="none"))).body)
    assert len(harness.calls) == 1 and "<tool_call>" not in harness.calls[0]["prompt"]
    assert data["choices"][0]["finish_reason"] == "stop"


@pytest.mark.asyncio
async def test_parallel_tool_calls_false_keeps_one_call(harness):
    harness.answers.append(CALL + CALL)
    data = json.loads((await dispatch(chat_body(parallel_tool_calls=False))).body)
    assert len(data["choices"][0]["message"]["tool_calls"]) == 1


@pytest.mark.asyncio
async def test_tool_answers_are_not_written_back_to_the_knowledge_graph(monkeypatch, harness):
    harness.answers.append(CALL)
    writeback = MagicMock()
    monkeypatch.setattr(mcp_native, "MCP_WRITEBACK_MODE", "full")
    monkeypatch.setattr(mcp_native.NativeWriteback, "for_request", MagicMock(return_value=writeback))
    monkeypatch.setattr(native_proxy, "enrich_native_messages", AsyncMock(side_effect=lambda b, **k: b), raising=False)
    monkeypatch.setattr(mcp_native, "enrich_native_messages", AsyncMock(side_effect=lambda b, **k: b))
    endpoint = mcp_model_registry.endpoint_for("mcp-claude-agent", "sonnet")
    body = chat_body()
    await native_proxy.forward_native(request(body), body, endpoint, key("enriched"), {}, "rid", None, api="openai")
    writeback.store.assert_not_called()


@pytest.mark.asyncio
async def test_anthropic_and_responses_tool_calls_non_streaming(harness):
    harness.answers.extend([CALL, CALL])
    anthropic = {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "go"}],
                 "tools": [{"name": "bash", "description": "Run", "input_schema": {"type": "object"}}]}
    data = json.loads((await dispatch(anthropic, "anthropic")).body)
    assert data["stop_reason"] == "tool_use"
    block = data["content"][0]
    assert block["type"] == "tool_use" and block["id"].startswith("toolu_") and block["input"] == {"command": "ls /srv"}
    responses = {"model": MODEL, "input": "go", "tools": [{"type": "function", "name": "bash", "parameters": {}}]}
    data = json.loads((await dispatch(responses, "responses")).body)
    item = data["output"][0]
    assert item["type"] == "function_call" and item["name"] == "bash" and item["call_id"].startswith("call_")
    assert json.loads(item["arguments"]) == {"command": "ls /srv"}


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["openai", "anthropic", "responses"])
async def test_tool_calls_stream_in_each_wire_format(harness, api):
    harness.answers.append("Looking.\n" + CALL)
    if api == "openai":
        body = chat_body(stream=True)
    elif api == "anthropic":
        body = {"model": MODEL, "stream": True, "messages": [{"role": "user", "content": "go"}],
                "tools": [{"name": "bash", "input_schema": {"type": "object"}}]}
    else:
        body = {"model": MODEL, "stream": True, "input": "go",
                "tools": [{"type": "function", "name": "bash", "parameters": {}}]}
    wire = "".join(await drain(await dispatch(body, api)))
    assert "Looking." in wire and "ls /srv" in wire
    if api == "openai":
        assert '"finish_reason": "tool_calls"' in wire and '"tool_calls"' in wire and wire.rstrip().endswith("data: [DONE]")
    elif api == "anthropic":
        assert '"type": "tool_use"' in wire and "input_json_delta" in wire and '"stop_reason": "tool_use"' in wire
    else:
        assert "response.function_call_arguments.done" in wire and '"type": "function_call"' in wire
        assert wire.rstrip().endswith("}") and "response.completed" in wire
