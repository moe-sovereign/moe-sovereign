"""One-value relations (HAS_VERSION): newer closes older, older becomes history, old facts are flagged."""
import time

import pytest

from graph_rag.chains import chain_facts
from graph_rag.manager import GraphRAGManager, SINGLE_VALUED_RELATIONS, version_tuple


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def __aiter__(self):
        async def gen():
            for r in self.rows:
                yield r
        return gen()


class _Session:
    def __init__(self, current):
        self.current, self.writes = current, []

    async def run(self, query, params=None, **kw):
        if query.lstrip().startswith("MATCH") and "RETURN x.name" in query:
            return _Rows([{"name": n} for n in self.current])
        self.writes.append((query, params))
        return _Rows([])


def _mgr():
    return GraphRAGManager.__new__(GraphRAGManager)


@pytest.mark.parametrize("text,expected", [("v3.7.11", (3, 7, 11)), ("1.5.9", (1, 5, 9)), ("latest", ())])
def test_version_tuple(text, expected):
    assert version_tuple(text) == expected


def test_has_version_is_single_valued():
    assert "HAS_VERSION" in SINGLE_VALUED_RELATIONS


@pytest.mark.asyncio
async def test_newer_version_closes_the_older_edge():
    s = _Session(["v3.7.10"])
    closed = await _mgr()._supersede_single_valued(s, "Loki", "HAS_VERSION", "v3.7.11")
    assert closed == 1 and "valid_to" in s.writes[0][0] and s.writes[0][1]["o"] == "v3.7.11"


@pytest.mark.asyncio
async def test_older_version_is_stored_as_history_only():
    s = _Session(["v3.7.11"])
    closed = await _mgr()._supersede_single_valued(s, "Loki", "HAS_VERSION", "v3.6.0")
    assert closed == 0
    q, p = s.writes[0]
    assert "valid_to" in q and p["o"] == "v3.6.0" and p["by"] == "v3.7.11"   # the new edge is closed, not the current one


@pytest.mark.asyncio
async def test_nothing_to_close_without_current_value():
    s = _Session([])
    assert await _mgr()._supersede_single_valued(s, "Loki", "HAS_VERSION", "v1") == 0 and not s.writes


@pytest.mark.asyncio
async def test_unparseable_value_is_treated_as_newer():
    s = _Session(["v3.7.10"])
    assert await _mgr()._supersede_single_valued(s, "Loki", "HAS_VERSION", "latest") == 1


@pytest.mark.parametrize("text,expected", [
    ("v4.0.0-rc.7", True), ("2.0.0-beta1", True), ("1.2.3-alpha.2", True), ("nightly", True), ("v3.7.11-preview", True),
    ("v3.7.11", False), ("1.13.1", False), ("v1.2.3-production", False), ("v0.167.0", False),
])
def test_is_prerelease(text, expected):
    from graph_rag.manager import is_prerelease
    assert is_prerelease(text) is expected


@pytest.mark.asyncio
async def test_prerelease_never_displaces_a_stable_version():
    s = _Session(["v3.7.11"])
    closed = await _mgr()._supersede_single_valued(s, "Loki", "HAS_VERSION", "v4.0.0-rc.7")
    assert closed == 0
    q, p = s.writes[0]
    assert "valid_to" in q and p["o"] == "v4.0.0-rc.7" and p["by"] == "v3.7.11"   # only the pre-release edge is closed


@pytest.mark.asyncio
async def test_stable_release_closes_an_older_prerelease_of_its_line_only():
    s = _Session(["v3.7.0-rc.1", "v4.0.0-rc.7"])
    closed = await _mgr()._supersede_single_valued(s, "Loki", "HAS_VERSION", "v3.7.11")
    assert closed == 1 and s.writes[0][1]["closable"] == ["v3.7.0-rc.1"]          # the rc of the newer line stays


@pytest.mark.asyncio
async def test_prerelease_replaces_an_older_prerelease():
    s = _Session(["v4.0.0-rc.6"])
    assert await _mgr()._supersede_single_valued(s, "Loki", "HAS_VERSION", "v4.0.0-rc.7") == 1


class _Graph:
    def __init__(self, days_old):
        self.ms = (time.time() - days_old * 86400) * 1000

    def session(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, query, **params):
        if "terms" in params:
            return _Rows([{"name": "Loki"}])
        return _Rows([{"subject": "Loki", "relation": "HAS_VERSION", "object": "v3.7.11", "source": "extracted",
                       "valid_from": self.ms, "source_ref": "tool-result", "next": "v3.7.11"}])


@pytest.mark.asyncio
async def test_old_version_fact_is_flagged_outdated_and_fresh_one_is_not():
    old = await chain_facts(_Graph(90), ["loki"], ["user:u"])
    fresh = await chain_facts(_Graph(2), ["loki"], ["user:u"])
    assert old[0].get("may_be_outdated") is True and "may_be_outdated" not in fresh[0]


# ── tenant-qualified entity names ──

from graph_rag.names import plain_entity_name, tenant_entity_name


def test_tenant_qualifier_round_trip():
    q = tenant_entity_name("caddy", "user:alice")
    assert q != "caddy" and plain_entity_name(q) == "caddy" and plain_entity_name("caddy") == "caddy"


@pytest.mark.asyncio
async def test_facts_show_the_plain_name_of_a_tenant_qualified_entity():
    class G(_Graph):
        async def run(self, query, **params):
            res = await super().run(query, **params)
            if "terms" in params:
                return res
            return _Rows([{**r, "subject": tenant_entity_name("Loki", "user:u")} for r in res.rows])
    facts = await chain_facts(G(2), ["loki"], ["user:u"])
    assert facts[0]["subject"] == "Loki"
