"""Semantic entity lookup: follows the graph, keeps tenants apart, never blocks a request."""
import asyncio

import pytest

from graph_rag import entity_index
from graph_rag.chains import chain_facts


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    async def __aiter__(self):
        for row in self.rows:
            yield row


class _Driver:
    def __init__(self, rows):
        self.rows, self.queries = rows, []

    def session(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, query, **params):
        self.queries.append(params)
        return _Rows(self.rows)


class _Collection:
    def __init__(self, ids=(), result=None):
        self.ids, self.result, self.upserted, self.deleted, self.where = list(ids), result, [], [], None

    def get(self, include):
        return {"ids": self.ids}

    def upsert(self, ids, embeddings, documents, metadatas):
        self.upserted += list(zip(documents, [m["tenant_id"] for m in metadatas]))

    def delete(self, ids):
        self.deleted += ids

    def query(self, where, **kwargs):
        self.where = where
        return self.result


async def _vectors(texts, timeout):
    return [[1.0, 0.0] for _ in texts]


@pytest.mark.asyncio
async def test_sync_adds_missing_and_removes_vanished(monkeypatch):
    monkeypatch.setattr(entity_index, "_embed", _vectors)
    driver = _Driver([{"name": "Known", "tenant": ""}, {"name": "New", "tenant": "user:u"}])
    collection = _Collection(ids=[entity_index._key("Known", ""), "stale"])
    assert await entity_index.sync(driver, collection) == (1, 1)
    assert collection.upserted == [("New", "user:u")] and collection.deleted == ["stale"]


@pytest.mark.asyncio
async def test_empty_graph_answer_does_not_wipe_the_index(monkeypatch):
    collection = _Collection(ids=["a"])
    await entity_index.sync(_Driver([]), collection)
    assert collection.deleted == []


@pytest.mark.asyncio
async def test_lookup_filters_tenant_and_distance(monkeypatch):
    monkeypatch.setattr(entity_index, "_embed", _vectors)
    monkeypatch.setattr(entity_index, "ENTITY_INDEX_MAX_DISTANCE", 0.4)
    collection = _Collection(result={"documents": [["near", "far"]], "distances": [[0.2, 0.9]]})
    assert await entity_index.similar_entities(collection, "q", ["user:u"]) == ["near"]
    assert collection.where == {"tenant_id": {"$in": ["", "user:u"]}}


@pytest.mark.asyncio
async def test_slow_embedding_service_is_skipped(monkeypatch):
    async def slow(texts, timeout):
        await asyncio.sleep(1)

    monkeypatch.setattr(entity_index, "_embed", slow)
    monkeypatch.setattr(entity_index, "QUERY_TIMEOUT_S", 0.01)
    assert await entity_index.similar_entities(_Collection(), "q", ["user:u"]) is None


@pytest.mark.asyncio
async def test_chain_starts_at_given_entities_without_term_search():
    driver = _Driver([])
    await chain_facts(driver, [], ["user:u"], seeds=["Grafana"])
    assert driver.queries == [{"frontier": ["Grafana"], "tenants": ["user:u"], "start": True,
                               "hub": 25, "limit": 20}]
