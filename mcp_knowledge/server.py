"""mcp-knowledge — MoE Sovereign knowledge base as MCP service (read-only V1).

Streamable HTTP on :8004/mcp, MoE API-key auth (fail-closed), tenant-scoped reads.
"""
from __future__ import annotations

import json
import logging
import os

from mcp.server.fastmcp import FastMCP
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from graph_rag.manager import GraphRAGManager
import episodic_memory
from mcp_knowledge.auth import MoeKeyVerifier
from mcp_knowledge.tenancy import (
    build_tenant_ids, CORRECTIONS_QUERY, SEARCH_QUERY, PROVENANCE_QUERY,
)

logger = logging.getLogger("moe-knowledge")

mcp = FastMCP(
    "moe-knowledge",
    instructions=(
        "MoE Sovereign knowledge base. Tenant-scoped reads: knowledge_query "
        "(GraphRAG context), knowledge_search (entities), knowledge_provenance "
        "(relation history), knowledge_corrections (Correction Memory), "
        "knowledge_episode_hint (past routing episodes), knowledge_stats."
    ),
    token_verifier=MoeKeyVerifier(),
    auth=AuthSettings(
        issuer_url="http://127.0.0.1:8004",
        resource_server_url="http://127.0.0.1:8004",
    ),
    stateless_http=True,
    streamable_http_path="/mcp",
)

_graph_manager = None


async def _get_mgr():
    global _graph_manager
    if _graph_manager is not None:
        return _graph_manager
    uri = os.getenv("NEO4J_URI", "bolt://neo4j-knowledge:7687")
    pw = os.getenv("NEO4J_PASS")
    if not uri or not pw:
        return None
    try:
        mgr = GraphRAGManager(uri, os.getenv("NEO4J_USER", "neo4j"), pw)
        await mgr.setup()
        _graph_manager = mgr
    except Exception as exc:
        logger.warning("GraphRAGManager init failed: %s", exc)
    return _graph_manager


def _auth_ctx():
    tok = get_access_token()
    if tok is None or not tok.subject:
        raise PermissionError("unauthenticated")
    claims = tok.claims or {}
    tenants = claims.get("tenant_ids") or build_tenant_ids(tok.subject, {})
    return tok.subject, tenants


@mcp.tool()
async def knowledge_query(query: str, categories: list[str] | None = None) -> str:
    """GraphRAG context for a query: entities, relations, provenance. Tenant-scoped."""
    try:
        _, tenants = _auth_ctx()
        mgr = await _get_mgr()
        if mgr is None:
            return "Error: knowledge graph unavailable"
        ctx = await mgr.query_context(query, categories=categories or [], tenant_ids=tenants)
        return ctx or "No relevant entries found in the knowledge graph."
    except PermissionError:
        return "Error: unauthenticated"
    except Exception as exc:
        logger.warning("knowledge_query error: %s", exc)
        return f"Error: {exc}"


@mcp.tool()
async def knowledge_search(term: str, limit: int = 10) -> str:
    """Search knowledge-graph entities by name/alias substring. Tenant-scoped."""
    try:
        _, tenants = _auth_ctx()
        mgr = await _get_mgr()
        if mgr is None:
            return "Error: knowledge graph unavailable"
        limit = max(1, min(int(limit), 50))
        async with mgr.driver.session() as session:
            result = await session.run(
                SEARCH_QUERY, {"term": term, "limit": limit, "tenant_ids": tenants})
            rows = [dict(r) async for r in result]
        return json.dumps(rows, ensure_ascii=False)
    except PermissionError:
        return "Error: unauthenticated"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool()
async def knowledge_provenance(entity_name: str) -> str:
    """Version history of all relations for an entity (sources, confidence). Tenant-scoped."""
    try:
        _, tenants = _auth_ctx()
        mgr = await _get_mgr()
        if mgr is None:
            return "Error: knowledge graph unavailable"
        async with mgr.driver.session() as session:
            result = await session.run(
                PROVENANCE_QUERY, {"name": entity_name, "tenant_ids": tenants})
            rows = [dict(r) async for r in result]
        return json.dumps(rows, ensure_ascii=False, default=str)
    except PermissionError:
        return "Error: unauthenticated"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool()
async def knowledge_corrections(category: str = "general", limit: int = 3,
                                min_confidence: float = 0.6) -> str:
    """Correction Memory: past wrong->correct pairs for a category. Tenant-scoped."""
    try:
        _, tenants = _auth_ctx()
        mgr = await _get_mgr()
        if mgr is None:
            return "Error: knowledge graph unavailable"
        limit = max(1, min(int(limit), 20))
        async with mgr.driver.session() as session:
            result = await session.run(
                CORRECTIONS_QUERY,
                {"category": category, "min_confidence": float(min_confidence),
                 "tenant_ids": tenants, "limit": limit})
            rows = [dict(r) async for r in result]
        return json.dumps(rows, ensure_ascii=False, default=str)
    except PermissionError:
        return "Error: unauthenticated"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool()
async def knowledge_episode_hint(query: str, task_type: str = "general") -> str:
    """Hint from similar past routing episodes of the authenticated user (private)."""
    try:
        uid, _ = _auth_ctx()
        mgr = await _get_mgr()
        if mgr is None:
            return "Error: knowledge graph unavailable"
        hint = await episodic_memory.get_episode_hint(mgr.driver, query, task_type, uid)
        return hint or "No relevant episodes."
    except PermissionError:
        return "Error: unauthenticated"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.tool()
async def knowledge_stats() -> str:
    """Aggregate knowledge-graph counts (no entity content)."""
    try:
        _auth_ctx()
        mgr = await _get_mgr()
        if mgr is None:
            return "Error: knowledge graph unavailable"
        return json.dumps(await mgr.get_stats())
    except PermissionError:
        return "Error: unauthenticated"
    except Exception as exc:
        return f"Error: {exc}"


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "moe-knowledge"})


# IMPORTANT: custom routes must be registered BEFORE streamable_http_app() is called.
app = mcp.streamable_http_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8004, log_level="info")
