"""Semantic lookup of graph entities, for questions that do not name them literally.

The vectors live in ChromaDB, keyed by entity name; a periodic sync follows the graph, so every
writer (ingestion, imports, curation) is covered. Exact identifiers never go through here:
embeddings tell the topic apart, not "Korvath-7497" from "Korvath-6FF5".
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import List

import httpx

from config import (ENTITY_INDEX_EMBED_MODEL, ENTITY_INDEX_EMBED_URL, ENTITY_INDEX_MAX_DISTANCE,
                    ENTITY_INDEX_SYNC_SECONDS)

logger = logging.getLogger("MOE-SOVEREIGN")

COLLECTION = "moe_entity_index"
BATCH = 32
QUERY_TIMEOUT_S = 1.5  # a slow embedding service must not delay the request
QUERY_CHARS = 1000


async def _embed(texts: List[str], timeout: float) -> List[List[float]]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(f"{ENTITY_INDEX_EMBED_URL}/api/embed",
                                     json={"model": ENTITY_INDEX_EMBED_MODEL, "input": texts, "keep_alive": -1})
        response.raise_for_status()
        return response.json()["embeddings"]


def _key(name: str, tenant: str) -> str:
    return hashlib.sha256(f"{tenant}\0{name}".encode()).hexdigest()[:32]


async def sync(driver, collection) -> tuple[int, int]:
    """Embed entities that are missing and drop the ones that are gone. Returns (added, removed)."""
    async with driver.session() as session:
        result = await session.run("MATCH (e:Entity) WHERE e.name IS NOT NULL "
                                   "RETURN e.name AS name, coalesce(e.tenant_id, '') AS tenant")
        wanted = {_key(r["name"], r["tenant"]): (r["name"], r["tenant"]) async for r in result}
    present = set((await asyncio.to_thread(collection.get, include=[]))["ids"])
    missing = [k for k in wanted if k not in present]
    for start in range(0, len(missing), BATCH):
        keys = missing[start:start + BATCH]
        names = [wanted[k][0] for k in keys]
        vectors = await _embed(names, timeout=120)
        await asyncio.to_thread(collection.upsert, ids=keys, embeddings=vectors, documents=names,
                                metadatas=[{"tenant_id": wanted[k][1]} for k in keys])
        await asyncio.sleep(0.2)  # the embedding service also serves live requests
    # an empty graph is far more likely a failed read than a deleted one
    gone = list(present - set(wanted)) if wanted else []
    if gone:
        await asyncio.to_thread(collection.delete, ids=gone)
    return len(missing), len(gone)


async def sync_forever(driver, collection) -> None:
    while True:
        try:
            added, removed = await sync(driver, collection)
            if added or removed:
                logger.info("entity index: %d added, %d removed", added, removed)
        except Exception as exc:  # noqa: BLE001 - the index is optional, try again later
            logger.warning("entity index sync failed: %s", type(exc).__name__)
        await asyncio.sleep(ENTITY_INDEX_SYNC_SECONDS)


async def similar_entities(collection, question: str, tenants: List[str], limit: int = 5) -> List[str] | None:
    """Names of the entities closest to the question; [] when nothing is close, None when the
    index cannot answer (the caller may then search by words)."""
    if collection is None or not question.strip():
        return None
    try:
        async with asyncio.timeout(QUERY_TIMEOUT_S):
            vector = (await _embed([question[:QUERY_CHARS]], timeout=QUERY_TIMEOUT_S))[0]
            found = await asyncio.to_thread(collection.query, query_embeddings=[vector], n_results=limit,
                                            where={"tenant_id": {"$in": ["", *tenants]}},
                                            include=["documents", "distances"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("entity index lookup skipped: %s", type(exc).__name__)
        return None
    return [name for name, distance in zip(found["documents"][0], found["distances"][0])
            if distance <= ENTITY_INDEX_MAX_DISTANCE]
