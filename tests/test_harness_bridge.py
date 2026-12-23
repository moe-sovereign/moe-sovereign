"""Harness bridge as part of the stack: command building, home handling, HTTP surface, auto-registration."""
import asyncio
import importlib
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for sub in ("services/harness_bridge", "admin_ui"):
    path = str(ROOT / sub)
    if path not in sys.path:
        sys.path.insert(0, path)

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
    ("claude", ["-p", "hi", "--output-format", "json", "--allowedTools", "Read,Grep,Glob,LS,WebFetch"]),
    ("agy", ["-p", "hi", "--output-format", "json", "--mode", "plan"]),
])
def test_read_only_commands_use_the_official_headless_flags(harness, expected):
    builder, _ = harnesses._BUILDERS[harness]
    cmd, _ = builder("hi", "", "read-only", "", 0, "/workspace", "", {})
    assert cmd[1:] == expected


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


def test_all_four_servers_are_created_with_the_bridge_url():
    db = FakeDB()
    created = run(seed.seed_harness_servers(db, ENV))
    assert created == ["mcp-claude-agent", "mcp-codex-agent", "mcp-grok-agent", "mcp-agy-agent"]
    assert db.created[0] == ("mcp-claude-agent", "http://harness-bridge:8792/claude/mcp", TOKEN)
    assert db.synced == 1


def test_existing_servers_are_never_modified():
    db = FakeDB(existing=["mcp-claude-agent", "mcp-grok-agent"])
    assert run(seed.seed_harness_servers(db, ENV)) == ["mcp-codex-agent", "mcp-agy-agent"]
    assert {c[0] for c in db.created} == {"mcp-codex-agent", "mcp-agy-agent"}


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
