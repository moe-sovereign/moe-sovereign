"""Harness bridge as part of the stack: command building, home handling, HTTP surface, auto-registration."""
import asyncio
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for sub in ("services/harness_bridge", "admin_ui"):
    path = str(ROOT / sub)
    if path not in sys.path:
        # Append, never prepend: admin_ui/statistics.py would otherwise shadow the standard library for every
        # test module collected afterwards.
        sys.path.append(path)

import harnesses  # noqa: E402
import harness_bridge_seed as seed  # noqa: E402

TOKEN = "t" * 40


# ── CLI adapters ─────────────────────────────────────────────────────────────

def test_codex_scratch_file_is_not_written_next_to_the_code(tmp_path, monkeypatch):
    """The container's code directory is not writable for the unprivileged user."""
    monkeypatch.setattr(harnesses.tempfile, "tempdir", str(tmp_path))
    builder, _ = harnesses._BUILDERS["codex"]
    extra = builder("hi", "", "read-only", "", 0, "/workspace", "", {})[1]
    try:
        assert Path(extra["last_file"]).parent == tmp_path
    finally:
        os.unlink(extra["last_file"])


@pytest.mark.parametrize("harness,expected", [
    ("claude", ["-p", "--output-format", "stream-json", "--verbose", "--allowedTools", "Read,Grep,Glob,LS,WebFetch"]),
    ("agy", ["--output-format", "json", "--mode", "plan"]),
])
def test_read_only_commands_use_the_official_headless_flags(harness, expected):
    builder, _ = harnesses._BUILDERS[harness]
    cmd, _ = builder("hi", "", "read-only", "", 0, "/workspace", "", {})
    assert cmd[1:] == expected


@pytest.mark.parametrize("harness", ["claude", "agy", "grok", "codex"])
def test_prompt_goes_over_stdin_not_argv(harness):
    """A single argv string is capped at 128 KiB on Linux; stdin is not."""
    builder, _ = harnesses._BUILDERS[harness]
    big = "x" * 300_000
    cmd, extra = builder(big, "", "read-only", "", 0, "/workspace", "", {})
    assert extra["stdin"] == big
    assert all(len(a) < 1000 for a in cmd)
    if extra.get("last_file") and os.path.exists(extra["last_file"]):
        os.unlink(extra["last_file"])


def test_argv_harnesses_refuse_oversized_prompts():
    for harness in harnesses.ARGV_PROMPT_HARNESSES:
        out = harnesses.run_harness(harness, "x" * (harnesses.ARGV_PROMPT_MAX_CHARS + 1), model="muse-ember-1.1-free")
        assert out["code"] == "prompt_too_large"


def test_run_harness_hands_the_prompt_to_stdin(tmp_path, monkeypatch):
    seen = {}

    def fake_spawn(cmd, timeout_s, cwd, input_text=None):
        seen["cmd"], seen["input"] = cmd, input_text
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"result","result":"ok","is_error":false}', stderr="")

    monkeypatch.setattr(harnesses, "_spawn", fake_spawn)
    monkeypatch.setattr(harnesses, "_find_bin", lambda name: "/bin/" + name)
    harnesses.run_harness("claude", "hello " * 50000, cwd=str(tmp_path))
    assert seen["input"].startswith("hello ") and len(seen["input"]) == 300000
    assert not any("hello" in a for a in seen["cmd"])


def test_grok_and_codex_read_only_do_not_grant_write_access():
    for harness in ("grok", "codex"):
        builder, _ = harnesses._BUILDERS[harness]
        cmd, _ = builder("hi", "", "read-only", "", 0, "/workspace", "", {})
        joined = " ".join(cmd)
        assert "bypassPermissions" not in joined and "workspace-write" not in joined
        assert "dangerously" not in joined and "--always-approve" not in joined


def test_home_and_workspace_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("HARNESS_HOME", "/data/home")
    monkeypatch.setenv("HARNESS_CLI_BIN", "/opt/x/bin")
    module = importlib.reload(harnesses)
    try:
        env = module._env()
        assert env["HOME"] == "/data/home"
        assert env["PATH"].split(os.pathsep)[0] == "/opt/x/bin"
        assert "/home/philipp" not in module.PROFILE_HOME
    finally:
        monkeypatch.undo()
        importlib.reload(harnesses)


def test_status_reports_profile_presence_without_reading_credentials(tmp_path, monkeypatch):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / ".credentials.json").write_text('{"secret": "do-not-leak"}')
    monkeypatch.setattr(harnesses, "PROFILE_HOME", str(tmp_path))
    monkeypatch.setattr(harnesses, "_find_bin", lambda name: "/nonexistent/" + name)
    result = harnesses.status()
    assert result["claude"]["profile_present"] is True
    assert result["codex"]["profile_present"] is False
    assert "do-not-leak" not in str(result)


def test_antigravity_login_is_detected_at_its_current_location(tmp_path, monkeypatch):
    token = tmp_path / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified"
    token.parent.mkdir(parents=True)
    monkeypatch.setattr(harnesses, "PROFILE_HOME", str(tmp_path))
    monkeypatch.setattr(harnesses, "_find_bin", lambda name: "/nonexistent/" + name)
    assert harnesses.status()["agy"]["profile_present"] is False
    token.write_text("secret-token")
    result = harnesses.status()
    assert result["agy"]["profile_present"] is True and "secret-token" not in str(result)


@pytest.mark.parametrize("bad", ["", "   "])
def test_empty_prompt_is_rejected_without_spawning(bad, monkeypatch):
    monkeypatch.setattr(harnesses, "_spawn", lambda *a, **k: pytest.fail("spawned"))
    assert "error" in harnesses.run_harness("claude", bad)


# ── Auto-registration ────────────────────────────────────────────────────────

class FakeDB:
    def __init__(self, existing=()):
        self.servers = {n: {"name": n} for n in existing}
        self.created, self.synced = [], 0

    async def get_mcp_model_server(self, name):
        return self.servers.get(name)

    async def create_mcp_model_server(self, name, fields, token):
        self.servers[name] = fields
        self.created.append((name, fields["url"], token))

    async def sync_mcp_model_servers_to_redis(self):
        self.synced += 1


ENV = {"HARNESS_BRIDGE_URL": "http://harness-bridge:8792/", "HARNESS_MCP_TOKEN": TOKEN}


def run(coro):
    return asyncio.run(coro)


def test_all_servers_are_created_with_the_bridge_url():
    db = FakeDB()
    created = run(seed.seed_harness_servers(db, ENV))
    assert created == ["mcp-claude-agent", "mcp-codex-agent", "mcp-grok-agent", "mcp-agy-agent",
                       "mcp-copilot-agent", "mcp-opencode-agent"]
    assert db.created[0] == ("mcp-claude-agent", "http://harness-bridge:8792/claude/mcp", TOKEN)
    assert db.synced == 1


def test_existing_servers_are_never_modified():
    db = FakeDB(existing=["mcp-claude-agent", "mcp-grok-agent"])
    assert run(seed.seed_harness_servers(db, ENV)) == [
        "mcp-codex-agent", "mcp-agy-agent", "mcp-copilot-agent", "mcp-opencode-agent"]
    assert {c[0] for c in db.created} == {"mcp-codex-agent", "mcp-agy-agent", "mcp-copilot-agent", "mcp-opencode-agent"}


@pytest.mark.parametrize("env", [
    {}, {"HARNESS_BRIDGE_URL": "http://harness-bridge:8792"},
    {**ENV, "HARNESS_MCP_TOKEN": "short"}, {**ENV, "HARNESS_BRIDGE_SEED": "false"},
])
def test_nothing_is_created_without_url_token_or_when_disabled(env):
    db = FakeDB()
    assert run(seed.seed_harness_servers(db, env)) == [] and db.created == []


def test_a_database_failure_does_not_break_startup():
    class Broken(FakeDB):
        async def create_mcp_model_server(self, *a):
            raise RuntimeError("db down")
    assert run(seed.seed_harness_servers(Broken(), ENV)) == []


def test_copilot_parser_takes_the_final_message_and_reports_usage():
    out = "\n".join([
        '{"type":"session.start","data":{}}',
        '{"type":"assistant.message","data":{"content":"","toolRequests":[{"name":"x"}],"model":"m"}}',
        '{"type":"assistant.message","data":{"content":"bereit","toolRequests":[],"model":"claude-sonnet-5.5"}}',
        '{"type":"result","sessionId":"s-1","exitCode":0,"usage":{"premiumRequests":1}}',
    ])
    parsed = harnesses._parse_copilot(out, {})
    assert parsed["result"] == "bereit" and parsed["session_id"] == "s-1"
    assert parsed["usage"]["premiumRequests"] == 1 and parsed["resolved_model"] == "claude-sonnet-5.5"


def test_copilot_read_only_offers_no_tools_and_write_mode_allows_them():
    cmd, _ = harnesses._copilot_cmd("hi", "auto", "read-only", "", 0, "/w", "", {})
    assert cmd[cmd.index("--available-tools") + 1] == "" and "--allow-all-tools" not in cmd
    cmd, _ = harnesses._copilot_cmd("hi", "", "workspace-write", "", 0, "/w", "", {})
    assert "--allow-all-tools" in cmd


def test_opencode_parser_joins_text_and_reads_cost():
    out = "\n".join([
        '{"type":"step_start","sessionID":"ses_1","part":{}}',
        '{"type":"text","sessionID":"ses_1","part":{"text":"be"}}',
        '{"type":"text","sessionID":"ses_1","part":{"text":"reit"}}',
        '{"type":"step_finish","sessionID":"ses_1","part":{"cost":0,"tokens":{"input":5}}}',
    ])
    parsed = harnesses._parse_opencode(out, {})
    assert parsed["result"] == "bereit" and parsed["session_id"] == "ses_1" and parsed["cost_usd"] == 0


def test_opencode_prompt_cannot_be_taken_for_an_option():
    cmd, _ = harnesses._opencode_cmd("--help", "muse-ember-1.1-free", "read-only", "", 0, "/w", "", {})
    assert cmd[-2:] == ["--", "--help"] and "opencode/muse-ember-1.1-free" in cmd


def test_opencode_default_offers_only_free_models_documented_as_not_trained_on(monkeypatch):
    monkeypatch.delenv("HARNESS_OPENCODE_MODELS", raising=False)
    assert harnesses.opencode_allowed("muse-ember-1.1-free")[0]
    assert harnesses.opencode_allowed("opencode/subq-savant-1.4-free")[0]
    for blocked in ("big-pickle", "iceman-free", "nemotron-3.5-lightning-free", "claude-opus-4-1", "", "gpt-5.2-codex"):
        assert not harnesses.opencode_allowed(blocked)[0], blocked


def test_opencode_never_accepts_a_paid_model_even_when_listed(monkeypatch):
    monkeypatch.setenv("HARNESS_OPENCODE_MODELS", "claude-opus-4-1,big-pickle")
    assert not harnesses.opencode_allowed("claude-opus-4-1")[0]
    assert harnesses.opencode_allowed("big-pickle")[0]
    monkeypatch.setenv("HARNESS_OPENCODE_MODELS", "all-free")
    assert harnesses.opencode_allowed("hy4-flash-free")[0] and not harnesses.opencode_allowed("gpt-5.2-codex")[0]


def test_run_harness_refuses_an_opencode_model_that_is_not_enabled(monkeypatch):
    monkeypatch.delenv("HARNESS_OPENCODE_MODELS", raising=False)
    out = harnesses.run_harness("opencode", "hi", model="big-pickle")
    assert out["code"] == "model_not_allowed" and "error" in out


def test_opencode_free_limit_is_reported_with_the_waiting_time():
    out = '{"type":"error","error":{"type":"provider.free-limit","message":"x","status":429,"retryAfterMs":4047000}}'
    with pytest.raises(ValueError, match=r"free usage limit reached \(retry in about 67 min\)"):
        harnesses._parse_opencode(out, {})


def test_grok_api_error_is_not_an_empty_answer():
    out = harnesses._parse_grok('{"type":"error","message":"API error (status 403 Forbidden): permission-denied","cwd":"/w"}', {})
    assert out["is_error"] is True and "403" in out["result"]
