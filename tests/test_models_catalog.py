"""/v1/models: where an entry comes from (moe.source), free tags, the key-less list and invalid keys."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from routes import models as m


class _Resp:
    def __init__(self, content=None, status_code=200, **_):
        self.content, self.status_code = content, status_code


@pytest.fixture(autouse=True)
def _plain_response(monkeypatch):
    """The test environment stubs the web framework; a minimal response object is enough here."""
    monkeypatch.setattr(m, "JSONResponse", _Resp)


def _request():
    return SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))


def test_free_comes_from_tags_or_the_model_id_only():
    a = m._tag_entry({"id": "x/y:free@OpenRouter", "display_name": "x/y"}, "connection")
    assert a["moe"] == {"source": "connection", "free": True} and a["tags"] == ["free"]
    assert a["display_name"].endswith("[free]")
    b = m._tag_entry({"id": "model@C", "display_name": "model [vision]"}, "connection", ["vision"])
    assert "free" not in b["moe"] and b["tags"] == ["vision"] and b["display_name"] == "model [vision]"
    c = m._tag_entry({"id": "m@C", "name": "m [free, vision]", "display_name": "m [free, vision]"}, "connection", ["free", "vision"])
    assert c["name"] == "m [free, vision]" and c["moe"]["free"] is True


def test_connection_entry_carries_context_tags_and_source():
    e = m._connection_model_entry("ConnA", {"id": "q@x", "context_window": 500000, "tags": ["free"]}, 1)
    assert e["id"] == "q@ConnA" and e["context_length"] == 500000
    assert e["moe"] == {"source": "connection", "free": True}
    assert m._connection_model_entry("ConnA", "plain-model", 1)["id"] == "plain-model@ConnA"
    assert m._connection_model_entry("ConnA", {"id": ""}, 1) is None


def test_opencode_mcp_models_are_free_and_other_mcp_models_are_not():
    assert m._mcp_entry("muse", "mcp-opencode-agent", 1)["moe"] == {"source": "mcp", "free": True}
    assert "free" not in m._mcp_entry("claude", "mcp-claude-agent", 1)["moe"]


@pytest.mark.parametrize("mode,expected", [("local", "local"), ("none", "none"), ("metadata", "metadata"), ("bogus", "local"), ("", "local")])
def test_public_mode_falls_back_to_local(monkeypatch, mode, expected):
    monkeypatch.setenv("PUBLIC_MODELS_MODE", mode)
    assert m._public_models_mode() == expected


def test_keyless_list_follows_public_mode(monkeypatch):
    async def local(created):
        return [{"id": "a@N1"}]

    async def meta(created):
        return [{"id": "from-metadata"}]

    monkeypatch.setattr(m, "_public_local_models", local)
    monkeypatch.setattr(m, "_get_public_models", meta)
    for mode, ids in (("local", ["a@N1"]), ("none", []), ("metadata", ["from-metadata"])):
        monkeypatch.setenv("PUBLIC_MODELS_MODE", mode)
        assert [e["id"] for e in asyncio.run(m._public_models_response(1))] == ids


def test_public_local_models_skip_sleeping_nodes_and_user_data(monkeypatch):
    monkeypatch.setattr(m, "URL_MAP", {"up": "http://up/v1", "down": "http://down/v1", "asleep": "http://s/v1"})
    monkeypatch.setattr(m, "INFERENCE_SERVERS_LIST", [{"name": "up"}, {"name": "down"}, {"name": "asleep"}])

    async def hidden(node):
        return node == "asleep"

    async def ids(node):
        if node == "down":
            raise ConnectionError("down")
        return ["qwen:7b"]

    async def loaded(node):
        return {"qwen:7b": 32768}

    async def remembered(node):
        return {}

    monkeypatch.setattr(m, "_node_hidden", hidden)
    monkeypatch.setattr(m, "_node_model_ids", ids)
    monkeypatch.setattr(m, "_node_loaded_ctx", loaded)
    monkeypatch.setattr(m, "_remembered_ctx", remembered)
    out = asyncio.run(m._public_local_models(5))
    assert [e["id"] for e in out] == ["qwen:7b@up"]
    assert out[0]["context_length"] == 32768 and out[0]["moe"]["source"] == "local"


def test_invalid_key_is_401_not_the_public_list(monkeypatch):
    async def invalid(key):
        return {"error": "invalid"}

    monkeypatch.setattr(m, "_extract_api_key", lambda r: "test-key-not-real")
    monkeypatch.setattr(m, "_validate_api_key", invalid)
    resp = asyncio.run(m._list_models(_request()))
    assert resp.status_code == 401


def test_get_model_serves_exactly_the_connection_models_of_the_list(monkeypatch):
    conns = {"ConnA": {"api_type": "openai", "models_cache": [{"id": "qwen-4", "context_window": 500000, "tags": ["free"]}]}}
    ctx = {"user_connections_json": json.dumps(conns), "permissions_json": "{}", "user_templates_json": "{}"}

    async def valid(key):
        return ctx

    monkeypatch.setattr(m, "_extract_api_key", lambda r: "test-key-x")
    monkeypatch.setattr(m, "_validate_api_key", valid)
    monkeypatch.setattr(m.mcp_model_registry, "refresh", lambda *a, **k: asyncio.sleep(0))
    got = asyncio.run(m._get_model("qwen-4@ConnA", _request()))
    assert got["id"] == "qwen-4@ConnA" and got["context_length"] == 500000 and got["moe"]["free"] is True
    missing = asyncio.run(m._get_model("other@ConnA", _request()))
    assert missing.status_code == 404


def test_metadata_mode_hides_private_connection_rows(monkeypatch):
    import sys, types
    import routes.models as m

    rows = [
        {"model_id": "llama3:8b@N04-RTX", "context_window": 8192},
        {"model_id": "plain-model", "context_window": 8192},
        {"model_id": "secret-model@ConnA", "context_window": 262144},
    ]

    class Cur:
        async def execute(self, *a, **k): pass
        async def fetchall(self): return rows
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class Conn:
        def cursor(self, **k): return Cur()
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class Pool:
        def connection(self): return Conn()

    fake_db = types.ModuleType("admin_ui.database")
    fake_db._get_pool = lambda: Pool()
    monkeypatch.setitem(sys.modules, "admin_ui.database", fake_db)
    fake_rows = types.ModuleType("psycopg.rows")
    fake_rows.dict_row = object()
    monkeypatch.setitem(sys.modules, "psycopg.rows", fake_rows)
    monkeypatch.setattr(m, "URL_MAP", {"N04-RTX": "http://x"})
    out = asyncio.run(m._get_public_models(1))
    assert [e["id"] for e in out] == ["llama3:8b@N04-RTX", "plain-model"]


# ── price evidence from the provider's model list ───────────────────────────

def test_paid_verdict_removes_the_free_flag_of_an_id_that_only_looks_free():
    cm = {"id": "m:free", "tags": [], "context_window": 8192,
          "free_info": {"value": False, "confidence": "high", "source": "listing_price", "conflict": "id says free, listing price says paid"},
          "pricing": {"input": 0.3, "output": 1.2}}
    entry = m._connection_model_entry("ConnA", cm, 1)
    assert "free" not in entry.get("tags", []) and "free" not in entry["moe"]
    assert "[free]" not in entry["display_name"]
    assert entry["moe"]["free_info"]["value"] is False and "conflict" in entry["moe"]["free_info"]
    assert entry["moe"]["pricing"] == {"input": 0.3, "output": 1.2, "unit": "usd_per_1m_tokens"}


def test_a_users_explicit_free_tag_beats_the_paid_verdict():
    cm = {"id": "m", "tags": ["free"], "free_info": {"value": False, "confidence": "high", "source": "listing_price", "conflict": "tag says free, listing price says paid"}}
    entry = m._connection_model_entry("ConnA", cm, 1)
    assert entry["moe"]["free"] is True and "free" in entry["tags"]


def test_free_verdict_from_prices_is_shown_with_its_evidence():
    cm = {"id": "m", "tags": ["free"], "free_info": {"value": True, "confidence": "high", "source": "listing_price"},
          "pricing": {"input": 0.0, "output": 0.0}}
    entry = m._connection_model_entry("ConnA", cm, 1)
    assert entry["moe"]["free"] is True and entry["moe"]["free_info"] == {"value": True, "confidence": "high", "source": "listing_price"}
    assert entry["moe"]["pricing"]["input"] == 0.0


def test_entries_without_evidence_behave_as_before():
    plain = m._connection_model_entry("ConnA", {"id": "m", "tags": []}, 1)
    assert "free_info" not in plain["moe"] and "pricing" not in plain["moe"] and "free" not in plain["moe"]
    named = m._connection_model_entry("ConnA", {"id": "m:free", "tags": []}, 1)
    assert named["moe"]["free"] is True
