"""Read side of the uploaded-document corpus (Chroma collection ``moe_knowledge_corpora``).

``scripts/ingest_corpora_batch.py`` writes chunks with Chroma's *default* embedding function (384-dim MiniLM). Querying
must therefore use the same function (``query_texts``); bge-m3 vectors (1024-dim) live in a different space and would
return noise. Results are admin-curated global knowledge (the ingest path stores no tenant).
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger("MOE-SOVEREIGN")

COLLECTION_NAME = "moe_knowledge_corpora"
_collection: Optional[Any] = None
_warm = False  # True after the first successful query (collection open, embedding model loaded)


def corpus_enabled() -> bool:
    return os.getenv("CORPUS_SEARCH_ENABLED", "1").strip().lower() in ("1", "true", "yes")


def _get_collection():
    """Lazily open the collection; None if Chroma or the collection is unavailable."""
    global _collection
    if _collection is not None:
        return _collection
    try:
        import chromadb
        from chromadb.utils import embedding_functions
        client = chromadb.HttpClient(host=os.getenv("CHROMA_HOST", "chromadb-vector"),
                                     port=int(os.getenv("CHROMA_PORT", "8000")))
        _collection = client.get_collection(name=COLLECTION_NAME,
                                            embedding_function=embedding_functions.DefaultEmbeddingFunction())
    except Exception as exc:  # noqa: BLE001 - collection is created on first ingest
        logger.debug("corpus search: collection unavailable: %s", exc)
        return None
    return _collection


def _where_filter() -> Optional[Dict[str, Any]]:
    """Exclude record types that are training data, not documents (CORPUS_SEARCH_EXCLUDE_TYPES, default jsonl_record).

    The filter also matters technically: on a large collection an unfiltered nearest-neighbour query did not return freshly
    ingested chunks (observed with 19k chunks on Chroma 1.5.9, not with a 1.5k-chunk collection), while the filtered query did.
    """
    types = [t.strip() for t in os.getenv("CORPUS_SEARCH_EXCLUDE_TYPES", "jsonl_record").split(",") if t.strip()]
    return {"type": {"$nin": types}} if types else None


def _query_sync(query: str, n_results: int, max_distance: float) -> List[Dict[str, Any]]:
    col = _get_collection()
    if col is None or not query.strip():
        return []
    try:
        where = _where_filter()
        kwargs = {"where": where} if where else {}
        res = col.query(query_texts=[query[:2000]], n_results=n_results, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.debug("corpus search failed: %s", exc)
        return []
    global _warm
    _warm = True
    docs = (res.get("documents") or [[]])[0]
    metas = (res.get("metadatas") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]
    hits = []
    for doc, meta, dist in zip(docs, metas, dists):
        if dist is not None and dist > max_distance:
            continue
        hits.append({"text": doc, "source_file": (meta or {}).get("source_file", ""),
                     "topic": (meta or {}).get("topic", ""), "distance": dist})
    return hits


async def search_corpus(query: str, n_results: int = 0, max_distance: float = 0.0, timeout_s: float = 0.0) -> List[Dict[str, Any]]:
    """Top chunks for ``query`` within ``max_distance`` (L2 on normalised MiniLM vectors; smaller is closer)."""
    if not corpus_enabled():
        return []
    n = n_results or int(os.getenv("CORPUS_SEARCH_TOP_K", "5"))
    dist = max_distance or float(os.getenv("CORPUS_SEARCH_MAX_DISTANCE", "1.1"))
    cap = timeout_s or float(os.getenv("CORPUS_SEARCH_TIMEOUT_S", "4"))
    if not _warm:  # first call opens the collection and loads the ONNX model (~3 s on CPU)
        cap += float(os.getenv("CORPUS_SEARCH_COLD_START_S", "10"))
    try:
        return await asyncio.wait_for(asyncio.to_thread(_query_sync, query, n, dist), cap)
    except asyncio.TimeoutError:
        logger.warning("corpus search: timeout after %.1fs", cap)
        return []


def render_corpus_block(hits: List[Dict[str, Any]], max_chars: int = 0) -> str:
    """Prompt block with source attribution; empty string when there are no hits."""
    if not hits:
        return ""
    budget = max_chars or int(os.getenv("CORPUS_SEARCH_MAX_CHARS", "6000"))
    parts, used = [], 0
    for i, h in enumerate(hits, 1):
        part = f"[KB {i}: {h['source_file'] or h['topic']}]\n{h['text'].strip()}"
        if used + len(part) > budget and parts:
            break
        parts.append(part[:budget])
        used += len(part)
    return "[Local knowledge base (uploaded documents)]:\n" + "\n\n".join(parts)


async def warm_up() -> None:
    """Open the collection and load the embedding model once at startup so the first request is not slow."""
    if corpus_enabled():
        await asyncio.to_thread(_query_sync, "warm up", 1, 0.0)
