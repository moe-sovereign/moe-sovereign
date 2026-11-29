"""Unit tests for mcp_knowledge.tenancy (stdlib-only module, no live deps)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mcp_knowledge.tenancy import (
    build_tenant_ids, SEARCH_QUERY, CORRECTIONS_QUERY, PROVENANCE_QUERY,
)


def test_personal_namespace_first():
    assert build_tenant_ids("u1", {}) == ["user:u1"]


def test_graph_tenant_added_and_dedup():
    perms = {"graph_tenant": ["team:a", "user:u1", "team:b"]}
    assert build_tenant_ids("u1", perms) == ["user:u1", "team:a", "team:b"]


def test_empty_user_fails_closed():
    assert build_tenant_ids("", {"graph_tenant": ["team:a"]}) == []


def test_queries_contain_tenant_filter():
    for q in (SEARCH_QUERY, CORRECTIONS_QUERY, PROVENANCE_QUERY):
        assert "tenant_id IN $tenant_ids" in q
        assert "tenant_id IS NULL" in q
