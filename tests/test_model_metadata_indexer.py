"""model_metadata indexer: connection models, tag merge, context from connection, lock."""
import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "index_models_metadata.py"


def _load(monkeypatch, tmp_path, *, as_container):
    """Load the script with a fake database module.

    as_container=True: only a top-level ``database`` module exists (moe-admin
    container, no ``admin_ui`` package) – the import fallback must kick in.
    """
    calls = {"upserts": []}

    async def noop():
        return None

    async def upsert(**kw):
        calls["upserts"].append(kw)

    db = types.ModuleType("database")
    db.init_db = noop
    db.close_db = noop
    db.upsert_model_metadata = upsert
    db.list_connection_models = lambda: _coro(calls["conn"])
    db.get_all_model_tags = lambda: _coro(calls["existing"])
    calls["conn"], calls["existing"] = {}, {}

    for name in ("admin_ui", "admin_ui.database", "database"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    if as_container:
        monkeypatch.setitem(sys.modules, "admin_ui", None)  # import raises, like in the container
        monkeypatch.setitem(sys.modules, "admin_ui.database", None)
        monkeypatch.setitem(sys.modules, "database", db)
    else:
        pkg = types.ModuleType("admin_ui")
        pkg.__path__ = []
        monkeypatch.setitem(sys.modules, "admin_ui", pkg)
        monkeypatch.setitem(sys.modules, "admin_ui.database", db)
    monkeypatch.setenv("MOE_INDEXER_LOCK", str(tmp_path / "idx.lock"))
    spec = importlib.util.spec_from_file_location("idx_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    async def empty_dict(*a, **k):
        return {}

    async def empty_set(*a, **k):
        return set()

    mod.fetch_local_models_with_metadata = empty_dict
    mod.fetch_cloud_models = empty_set
    mod.fetch_openrouter_models = empty_dict
    mod.research_model_metadata_online = empty_dict
    return mod, calls


async def _coro(v):
    return v


@pytest.mark.parametrize("as_container", [True, False])
def test_import_works_with_and_without_admin_ui_package(monkeypatch, tmp_path, as_container):
    mod, _ = _load(monkeypatch, tmp_path, as_container=as_container)
    assert callable(mod.main)


def test_connection_models_are_indexed_with_context_and_tags(monkeypatch, tmp_path):
    mod, calls = _load(monkeypatch, tmp_path, as_container=True)
    calls["conn"] = {
        "anthropic/claude-opus-5.6@openrouter": {"context_window": 1000000, "tags": ["free"]},
        "m-small@ConnA": {"context_window": None, "tags": []},
    }
    # tags set by hand / by "sync tags" must survive the re-index
    calls["existing"] = {"anthropic/claude-opus-5.6@openrouter": ["handmade"]}
    asyncio.run(mod.main())
    by_id = {u["model_id"]: u for u in calls["upserts"]}
    assert set(by_id) == {"anthropic/claude-opus-5.6@openrouter", "m-small@ConnA"}
    big = by_id["anthropic/claude-opus-5.6@openrouter"]
    assert big["context_window"] == 1000000          # connection value beats the name heuristic
    assert {"free", "handmade"} <= set(big["tags"])  # merged, nothing lost
    assert big["base_model"] == "anthropic/claude-opus-5.6"
    # without a reported window the heuristic stays in charge
    assert by_id["m-small@ConnA"]["context_window"] > 0


def test_second_run_is_rejected_by_lock(monkeypatch, tmp_path):
    mod, calls = _load(monkeypatch, tmp_path, as_container=True)
    first = mod.acquire_lock()
    assert first is not None
    assert mod.acquire_lock() is None
    calls["conn"] = {"x@ConnA": {"context_window": 5000, "tags": []}}
    asyncio.run(mod.main())                 # lock held -> returns without indexing
    assert calls["upserts"] == []
    first.close()
    assert mod.acquire_lock() is not None   # free again after release


def test_endpoint_and_template_contract():
    app = (ROOT / "admin_ui" / "app.py").read_text()
    start = app.index("async def api_refresh_model_metadata")
    body = app[start:start + 3500]
    assert "stdout=subprocess.DEVNULL" not in body       # output goes to the log file
    assert "model-metadata-indexer.log" in body
    assert "status_code=409" in body                     # parallel start rejected
    assert 'here / "scripts"' in body                    # container path first
    tpl = (ROOT / "admin_ui" / "templates" / "model_metadata.html").read_text()
    assert "!res.ok" in tpl
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "./scripts/index_models_metadata.py:/app/scripts/index_models_metadata.py" in compose


def test_list_connection_models_projection(monkeypatch):
    pytest.importorskip("psycopg")
    db_path = ROOT / "admin_ui" / "database.py"
    spec = importlib.util.spec_from_file_location("db_under_test", db_path)
    try:
        db = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(db)
    except Exception as exc:  # heavy imports unavailable in the test image
        pytest.skip(f"database module not importable: {exc}")

    rows = [
        {"name": "ConnA", "models_cache": json.dumps([
            {"id": "a", "context_window": 262144, "tags": ["free"]}, {"id": "b"}, "junk"])},
        {"name": "ConnA", "models_cache": json.dumps([{"id": "a", "context_window": 1, "tags": ["code"]}])},
        {"name": "Bad", "models_cache": "{not json"},
    ]

    class Cur:
        async def execute(self, *a, **k): pass
        async def fetchall(self): return rows
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class Conn:
        def cursor(self): return Cur()
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class Pool:
        def connection(self): return Conn()

    monkeypatch.setattr(db, "_get_pool", lambda: Pool())
    out = asyncio.run(db.list_connection_models())
    assert out["a@ConnA"] == {"context_window": 262144, "tags": ["free", "code"]}
    assert out["b@ConnA"] == {"context_window": None, "tags": []}
    assert set(out) == {"a@ConnA", "b@ConnA"}
