"""Metadata of MCP model calls: validation, headers, wire format and the Claude/Codex quota parsers."""
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for sub in ("services/harness_bridge",):
    if str(ROOT / sub) not in sys.path:
        sys.path.append(str(ROOT / sub))

import harnesses  # noqa: E402
from services import mcp_meta  # noqa: E402
from services.pipeline import mcp_native  # noqa: E402


def test_clean_meta_keeps_valid_fields_and_drops_the_rest():
    raw = {"cost_usd": 0.0109244, "premium_requests": 1, "evil": "x",
           "quota": [{"window": "five_hour", "used_pct": 28.04, "resets_at": 1797996000, "status": "allowed", "x": 1},
                     {"window": "bad", "used_pct": "n/a"}, "junk"]}
    out = mcp_meta.clean_meta(raw)
    assert out == {"cost_usd": 0.010924, "premium_requests": 1,
                   "quota": [{"window": "five_hour", "used_pct": 28.0, "resets_at": 1797996000, "status": "allowed"}]}


def test_clean_meta_clamps_and_rejects_nonsense():
    assert mcp_meta.clean_meta(None) == {} and mcp_meta.clean_meta("x") == {}
    assert mcp_meta.clean_meta({"cost_usd": -1, "premium_requests": True}) == {}
    assert mcp_meta.clean_meta({"quota": [{"window": "w", "used_pct": 250}]})["quota"][0]["used_pct"] == 100.0


def test_header_values_are_compact():
    h = mcp_meta.header_values({"cost_usd": 0.5, "premium_requests": 2,
                                "quota": [{"window": "five_hour", "used_pct": 28.0, "resets_at": 5},
                                          {"window": "seven_day", "used_pct": 43.0}]})
    assert h == {"X-MoE-Cost-USD": "0.500000", "X-MoE-Premium-Requests": "2",
                 "X-MoE-Quota": "five_hour=28.0%@5;seven_day=43.0%"}
    assert mcp_meta.header_values({}) == {}


def test_openai_body_and_final_stream_chunk_carry_the_meta():
    meta = {"cost_usd": 0.01}
    assert mcp_native.build_response("openai", "r", "m", "hi", 1, 2, meta)["moe"] == meta
    assert "moe" not in mcp_native.build_response("openai", "r", "m", "hi", 1, 2)
    events = mcp_native.stream_events("openai", "r", "m", "hi", 1, 2, True, meta)
    usage = [json.loads(e[6:]) for e in events if e.startswith("data: {") and '"usage"' in e][-1]
    assert usage["moe"] == meta and usage["usage"]["total_tokens"] == 3
    assert not any('"moe"' in e for e in mcp_native.stream_events("openai", "r", "m", "hi", 1, 2, False, meta))


def test_claude_stream_json_yields_result_and_quota_windows():
    out = "\n".join([
        '{"type":"system","subtype":"init","session_id":"s1"}',
        '{"type":"rate_limit_event","rate_limit_info":{"unifiedWindows":{"five_hour":{"utilization":0.28,"resetsAt":1797996000,"status":"allowed"},'
        '"seven_day":{"utilization":0.43,"resetsAt":1798218000,"status":"allowed"}}}}',
        '{"type":"result","result":"bereit","session_id":"s1","total_cost_usd":0.002,"usage":{"input_tokens":2},"num_turns":1}',
    ])
    parsed = harnesses._parse_claude(out, {})
    assert parsed["result"] == "bereit" and parsed["cost_usd"] == 0.002
    assert [w["window"] for w in parsed["meta"]["quota"]] == ["five_hour", "seven_day"]
    assert parsed["meta"]["quota"][0]["used_pct"] == 28.0


def test_claude_single_json_document_still_parses():
    parsed = harnesses._parse_claude('{"type":"result","result":"ok","session_id":"s","usage":{}}', {})
    assert parsed["result"] == "ok" and parsed["meta"] == {}


def test_codex_quota_is_read_from_the_session_log(tmp_path, monkeypatch):
    monkeypatch.setattr(harnesses, "PROFILE_HOME", str(tmp_path))
    tid = "01a2a089-fef7-7010-b425-14844a9909f1"
    d = tmp_path / ".codex" / "sessions" / "2026" / "12" / "23"
    d.mkdir(parents=True)
    ev = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": 14.0, "window_minutes": 300, "resets_at": 1798004936},
        "secondary": {"used_percent": 42.0, "window_minutes": 10080, "resets_at": 1798325935}}}}
    (d / f"rollout-2026-12-23T01-35-28-{tid}.jsonl").write_text(json.dumps(ev) + "\n")
    q = harnesses._codex_quota(tid)
    assert q == [{"window": "five_hour", "used_pct": 14.0, "resets_at": 1798004936},
                 {"window": "seven_day", "used_pct": 42.0, "resets_at": 1798325935}]
    assert harnesses._codex_quota("../../etc/passwd") == [] and harnesses._codex_quota("") == []


def test_run_harness_folds_cost_into_meta(monkeypatch, tmp_path):
    class P:
        returncode, stdout, stderr = 0, '{"text":"ok","sessionId":"s","total_cost_usd":0.5}', ""
    monkeypatch.setattr(harnesses, "_spawn", lambda *a, **k: P())
    monkeypatch.setattr(harnesses, "_grok_cmd", lambda *a, **k: (["grok"], {}))
    monkeypatch.setitem(harnesses._BUILDERS, "grok", (harnesses._grok_cmd, lambda out, extra: {"result": "ok", "cost_usd": 0.5}))
    assert harnesses.run_harness("grok", "hi", cwd=str(tmp_path))["meta"] == {"cost_usd": 0.5}


def test_record_and_describe_roundtrip(monkeypatch):
    store = {}

    class R:
        async def set(self, k, v, ex=None): store[k] = v
        async def get(self, k): return store.get(k)

    monkeypatch.setattr(mcp_meta.state, "redis_client", R(), raising=False)
    meta = {"cost_usd": 0.01, "quota": [{"window": "five_hour", "used_pct": 10.0}]}
    asyncio.run(mcp_meta.record("u1", "mcp-x", "m@mcp-x", meta, 5, 6))
    info = asyncio.run(mcp_meta.describe("u1", "mcp-x"))
    assert info["quota"] == meta["quota"] and info["last_call"]["prompt_tokens"] == 5
    assert asyncio.run(mcp_meta.describe("other", "mcp-x"))["last_call"] is None
    assert info["limits"]["hourly_calls"]["used"] == 0


def test_mcp_models_report_the_prompt_limit_as_their_context():
    from routes import models as routes_models
    entry = routes_models._mcp_entry("m", "mcp-x", 1)
    assert entry["context_length"] == entry["context_window"] == routes_models._mcp_context_tokens()
    assert entry["context_source"] == "prompt-limit" and entry["context_length"] > 1000


def test_unloaded_model_reports_the_context_it_was_last_loaded_with(monkeypatch):
    import state
    from routes import models as rm
    store = {}

    class R:
        async def hset(self, key, mapping=None): store.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
        async def expire(self, key, s): return True
        async def hgetall(self, key): return dict(store.get(key, {}))

    monkeypatch.setattr(state, "redis_client", R(), raising=False)
    rm._remembered_ctx_cache.clear()
    asyncio.run(rm._remember_loaded_ctx("N1", {"qwen4:35b-a3b": 262144}))

    async def nothing_loaded(node):
        return {}
    monkeypatch.setattr(rm, "_node_loaded_ctx", nothing_loaded)
    assert asyncio.run(rm._actual_ctx("N1", "qwen4:35b-a3b")) == (262144, "last-loaded")
    assert asyncio.run(rm._actual_ctx("N1", "never-seen:1b")) == (None, "")

    async def loaded(node):
        return {"qwen4:35b-a3b": 65536}
    monkeypatch.setattr(rm, "_node_loaded_ctx", loaded)
    assert asyncio.run(rm._actual_ctx("N1", "qwen4:35b-a3b")) == (65536, "loaded")


def test_mcp_prompt_limit_differs_for_argv_harnesses():
    from services.pipeline import mcp_native
    assert mcp_native.prompt_limit_chars("mcp-claude-agent") == mcp_native.MCP_NATIVE_MAX_PROMPT_CHARS
    assert mcp_native.prompt_limit_chars("mcp-copilot-agent") == mcp_native.MCP_NATIVE_ARGV_MAX_PROMPT_CHARS
    assert mcp_native.prompt_limit_chars("mcp-opencode-agent") <= mcp_native.MCP_NATIVE_ARGV_MAX_PROMPT_CHARS
