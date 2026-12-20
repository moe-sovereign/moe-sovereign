"""Fresh-install gaps found while ingesting documents on a new host.

- install.sh never generated SYSTEM_API_KEY, so moe-admin sent "Bearer " (illegal header)
  and the orchestrator rejected the ingestion trigger.
- sync_user_to_redis never wrote is_admin, so no user key could pass require_admin_or_system.
- The "ChromaDB Documents" tile showed the fact cache, not the ingested knowledge chunks.
- Entities created by the document ingest carried no source.
"""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _system_headers(monkeypatch, key):
    tree = ast.parse(_text("admin_ui/app.py"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_system_headers")
    ns: dict = {}
    import os
    exec(compile(ast.Module([fn], []), "app.py", "exec"), {"os": os}, ns)
    if key is None:
        monkeypatch.delenv("SYSTEM_API_KEY", raising=False)
    else:
        monkeypatch.setenv("SYSTEM_API_KEY", key)
    return ns["_system_headers"]()


def test_no_header_when_key_is_unset_or_blank(monkeypatch):
    assert _system_headers(monkeypatch, None) == {}
    assert _system_headers(monkeypatch, "   ") == {}


def test_bearer_header_when_key_is_set(monkeypatch):
    assert _system_headers(monkeypatch, " moe-sys-abc ") == {"Authorization": "Bearer moe-sys-abc"}


def test_admin_ui_never_builds_the_empty_bearer_header():
    assert "Bearer {os.environ.get('SYSTEM_API_KEY', '')}" not in _text("admin_ui/app.py")


def test_trigger_cron_explains_a_missing_key():
    src = _text("admin_ui/app.py")
    body = src[src.index("async def api_trigger_cron_ingestion"):]
    body = body[: body.index("@app.delete")]
    assert "SYSTEM_API_KEY is not set" in body and "status_code=503" in body


def test_installer_generates_and_keeps_the_system_key():
    sh = _text("install.sh")
    assert 'EXISTING_SYSTEM_API_KEY=$(read_env SYSTEM_API_KEY)' in sh
    assert 'GEN_SYSTEM_API_KEY="${EXISTING_SYSTEM_API_KEY:-moe-sys-$(openssl rand -hex 32)}"' in sh
    assert "printf 'SYSTEM_API_KEY=%s" in sh and "${GEN_SYSTEM_API_KEY}" in sh


def test_env_example_documents_the_system_key():
    assert re.search(r"^SYSTEM_API_KEY=", _text(".env.example"), re.M)


def test_is_admin_is_written_only_for_admins():
    src = _text("admin_ui/database.py")
    m = re.search(r'"is_admin":\s*"1" if \(user\.get\("is_admin"\) or user\.get\("role"\) == "admin"\) else ""', src)
    assert m, "is_admin must be '1' for admins and empty otherwise (callers test truthiness)"
    assert '"is_admin": "0"' not in src


def test_knowledge_chunk_gauge_is_wired_end_to_end():
    assert "moe_chroma_knowledge_docs_total" in _text("metrics.py")
    assert "PROM_CHROMA_KNOWLEDGE_DOCS.set(" in _text("main.py")
    app = _text("admin_ui/app.py")
    assert "moe_chroma_knowledge_docs_total'),  # 29" in app
    assert re.search(r'"chroma_knowledge_docs":\s*_scalar\(results\[29\]\)', app)
    assert "chroma_knowledge_docs" in _text("admin_ui/templates/monitoring.html")
    for loc in ("en_EN", "de_DE", "fr_FR", "zh_CN"):
        assert '"metric.chromadb_knowledge_docs"' in _text(f"admin_ui/lang/{loc}.lang")


def test_document_ingest_marks_new_entities_with_a_source():
    assert "ON CREATE SET e.source = 'document'" in _text("scripts/ingest_corpora_batch.py")
