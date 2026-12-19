"""
web_search.py — SearXNG integration with DuckDuckGo fallback and source reliability ranking.

Domain scores determine citation tags ([HIGH]/[MEDIUM]/[LOW]) prepended
to each result so the merger can weight evidence appropriately. Higher-scoring
domains appear first in the returned text, putting the most credible sources
at the top of the context window.

Fallback behaviour:
  When SearXNG returns an empty result or raises an exception, and
  ddg_fallback=True, the query is automatically retried via the public
  DuckDuckGo API (duckduckgo-search / ddgs library, no API key required).
  This prevents silent search failures when the self-hosted SearXNG instance
  is overloaded or temporarily unreachable.

Backend chain (first non-empty wins):
  cache -> SearXNG -> keyless direct APIs picked by query type (GitHub, arXiv,
  StackExchange, Wikipedia) -> DuckDuckGo.  Every backend sits behind a small
  circuit breaker in Valkey so a blocked backend is skipped instead of paying
  its timeout on every request, and non-empty results are cached.

Public API: _web_search_with_citations()
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import xml.etree.ElementTree as ET
from typing import Awaitable, Callable, List, Optional

from services.async_utils import run_sync_daemon

logger = logging.getLogger("moe.web_search")

# Neither SearxSearchWrapper nor the DDG client take an explicit timeout, and
# both run in a worker thread via asyncio.to_thread — a degraded/unreachable
# backend can otherwise block the calling pipeline indefinitely (confirmed
# live: a 502-ing SearXNG instance hung an entire request for 6+ minutes
# instead of falling through to the DDG fallback below).
_SEARCH_TIMEOUT_S = float(os.getenv("WEB_SEARCH_TIMEOUT_S", "12"))

# Domain reliability scores for source ranking (higher = more trustworthy).
# Suffix-style entries like '.gov' match any sub-domain of that TLD.
_DOMAIN_SCORES: dict[str, float] = {
    "wikipedia.org":             0.95,
    "arxiv.org":                 0.92,
    "pubmed.ncbi.nlm.nih.gov":   0.92,
    "ncbi.nlm.nih.gov":          0.90,
    "nature.com":                0.90,
    "springer.com":              0.88,
    ".gov":                      0.85,
    ".edu":                      0.85,
    "github.com":                0.75,
    "stackoverflow.com":         0.72,
    "docs.python.org":           0.88,
    "developer.mozilla.org":     0.88,
    "reddit.com":                0.38,
    "quora.com":                 0.35,
}


def _domain_score(url: str) -> float:
    """Return reliability score for a URL based on its domain."""
    url_lower = url.lower()
    for domain, score in _DOMAIN_SCORES.items():
        if domain in url_lower:
            return score
    return 0.50


def _reliability_label(score: float) -> str:
    """Map a domain score to a human-readable reliability tag."""
    if score >= 0.85:
        return "HIGH"
    if score >= 0.65:
        return "MEDIUM"
    return "LOW"


def _format_results(raw_results: list) -> str:
    """Format a list of result dicts (SearXNG or DDG) into a cited text block."""
    parts: List[str] = []
    citations: List[str] = []
    from context_budget import prune_filler_words
    for i, r in enumerate(raw_results, 1):
        snippet = r.get("snippet", r.get("content", r.get("body", ""))).strip()
        title   = r.get("title", "").strip()
        link    = r.get("link",  r.get("url", r.get("href", ""))).strip()
        label   = _reliability_label(_domain_score(link))
        if snippet:
            snippet = prune_filler_words(snippet)
            parts.append(f"[{i}] {snippet}")
        if link:
            citations.append(f"[{i}] [{label}] {title or link}: {link}")
    text = "\n".join(parts)
    if citations:
        text += "\n\nSources:\n" + "\n".join(citations)
    return text


async def _ddg_search_with_citations(query: str) -> str:
    """Search via the public DuckDuckGo API (no API key, no rate-limit key).

    Used as automatic fallback when SearXNG is unavailable or returns an empty
    result. Requires the 'duckduckgo-search' (ddgs) package.

    Args:
        query: Search query string.

    Returns:
        Formatted string with numbered snippets and source citations,
        or empty string on any failure.
    """
    def _sync_ddg(q: str) -> list:
        try:
            from duckduckgo_search import DDGS  # type: ignore
        except ImportError:
            from ddgs import DDGS  # type: ignore[no-redef]
        with DDGS() as ddgs:
            return list(ddgs.text(q, max_results=5))

    try:
        raw = await run_sync_daemon(
            _sync_ddg, query, timeout=_SEARCH_TIMEOUT_S
        )
        if not raw:
            return ""
        raw = sorted(raw, key=lambda r: _domain_score(r.get("href", "")), reverse=True)
        result = _format_results(raw)
        if result:
            logger.info("DDG fallback succeeded for query '%s'", query[:60])
        return result
    except ImportError:
        logger.warning("DuckDuckGo fallback unavailable — install: pip install duckduckgo-search")
        return ""
    except asyncio.TimeoutError:
        logger.warning("DDG fallback timed out after %.0fs for query '%s'", _SEARCH_TIMEOUT_S, query[:60])
        return ""
    except Exception as e:
        logger.warning("DDG fallback failed (%s)", e)
        return ""


# ─── Cache, circuit breaker, metrics ─────────────────────────────────────────

_DIRECT_ENABLED = os.getenv("WEB_SEARCH_DIRECT_APIS", "true").strip().lower() not in ("0", "false", "no")
_CACHE_TTL_S = int(os.getenv("WEB_SEARCH_CACHE_TTL_S", "21600"))
_CACHE_TTL_FRESH_S = int(os.getenv("WEB_SEARCH_CACHE_TTL_FRESH_S", "1800"))
_BREAKER_FAILS = int(os.getenv("WEB_SEARCH_BREAKER_FAILS", "3"))
_BREAKER_OPEN_S = int(os.getenv("WEB_SEARCH_BREAKER_OPEN_S", "300"))
_FRESH_RE = re.compile(
    r"\b(latest|current|newest|today|release|version|price|aktuell\w*|neueste\w*|heute|preis|tabelle)\b", re.I)
_DE_RE = re.compile(r"[äöüß]|\b(wer|wie|was|wann|wo|welche\w*|hauptstadt|aktuell\w*|und|der|die|das)\b", re.I)
_CACHE_PREFIX = "moe:websearch:cache:"
_BREAKER_PREFIX = "moe:websearch:breaker:"


def _redis():
    try:
        import state
        return state.redis_client
    except Exception:  # noqa: BLE001
        return None


def _count(backend: str, result: str) -> None:
    try:
        from metrics import PROM_WEB_SEARCH
        PROM_WEB_SEARCH.labels(backend=backend, result=result).inc()
    except Exception:  # noqa: BLE001 - metrics must never break a search
        pass


def _cache_key(query: str) -> str:
    return _CACHE_PREFIX + hashlib.sha1(" ".join(query.lower().split()).encode()).hexdigest()


async def _cache_get(query: str) -> str:
    r = _redis()
    if r is None:
        return ""
    try:
        v = await r.get(_cache_key(query))
        return v.decode() if isinstance(v, bytes) else (v or "")
    except Exception:  # noqa: BLE001
        return ""


async def _cache_set(query: str, text: str) -> None:
    r = _redis()
    if r is None or not text:
        return
    ttl = _CACHE_TTL_FRESH_S if _FRESH_RE.search(query) else _CACHE_TTL_S
    try:
        await r.setex(_cache_key(query), ttl, text)
    except Exception:  # noqa: BLE001
        pass


async def _breaker_open(backend: str) -> bool:
    r = _redis()
    if r is None:
        return False
    try:
        return bool(await r.exists(_BREAKER_PREFIX + backend))
    except Exception:  # noqa: BLE001
        return False


async def _breaker_record(backend: str, ok: bool) -> None:
    """Open the breaker after ``_BREAKER_FAILS`` consecutive failures within 2 minutes."""
    r = _redis()
    if r is None:
        return
    fail_key = f"{_BREAKER_PREFIX}fails:{backend}"
    try:
        if ok:
            await r.delete(fail_key)
            return
        n = await r.incr(fail_key)
        await r.expire(fail_key, 120)
        if n >= _BREAKER_FAILS:
            await r.setex(_BREAKER_PREFIX + backend, _BREAKER_OPEN_S, "1")
            await r.delete(fail_key)
            logger.warning("web search backend %s skipped for %ds after %d failures", backend, _BREAKER_OPEN_S, n)
    except Exception:  # noqa: BLE001
        pass


# ─── Keyless direct APIs ─────────────────────────────────────────────────────

_HTTP_HEADERS = {"User-Agent": "moe-sovereign-websearch/1.0 (https://github.com/moe-sovereign)"}


async def _get_json(url: str, params: dict, headers: Optional[dict] = None):
    import httpx
    async with httpx.AsyncClient(timeout=_SEARCH_TIMEOUT_S, headers={**_HTTP_HEADERS, **(headers or {})}) as c:
        r = await c.get(url, params=params)
        r.raise_for_status()
        return r


async def _api_wikipedia(query: str) -> list:
    lang = "de" if _DE_RE.search(query) else "en"
    r = await _get_json(f"https://{lang}.wikipedia.org/w/api.php", {
        "action": "query", "format": "json", "generator": "search", "gsrsearch": query, "gsrlimit": 4,
        "prop": "extracts", "exintro": 1, "explaintext": 1, "exlimit": 4, "exchars": 600})
    pages = (r.json().get("query") or {}).get("pages") or {}
    ranked = sorted(pages.values(), key=lambda p: p.get("index", 99))
    return [{"title": p.get("title", ""), "snippet": (p.get("extract") or "").strip(),
             "link": f"https://{lang}.wikipedia.org/wiki/" + p.get("title", "").replace(" ", "_")}
            for p in ranked if p.get("extract")]


async def _api_arxiv(query: str) -> list:
    cleaned = " ".join(re.sub(r"\b(paper|papers|arxiv|preprint|survey)\b", " ", query, flags=re.I).split()) or query
    r = await _get_json("https://export.arxiv.org/api/query", {"search_query": f"all:{cleaned}", "max_results": 5})
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in ET.fromstring(r.text).findall("a:entry", ns):
        out.append({"title": " ".join((e.findtext("a:title", "", ns) or "").split()),
                    "snippet": " ".join((e.findtext("a:summary", "", ns) or "").split())[:600],
                    "link": (e.findtext("a:id", "", ns) or "").strip()})
    return out


async def _api_stackexchange(query: str) -> list:
    r = await _get_json("https://api.stackexchange.com/2.3/search/advanced", {
        "site": "stackoverflow", "order": "desc", "sort": "relevance", "pagesize": 5, "q": query})
    return [{"title": i.get("title", ""), "snippet": f"{i.get('title','')} (tags: {', '.join(i.get('tags', []))}; "
             f"score {i.get('score', 0)}, answered: {i.get('is_answered')})", "link": i.get("link", "")}
            for i in r.json().get("items", [])]


async def _api_github(query: str) -> list:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    stop = {"latest", "current", "release", "releases", "version", "changelog", "notes", "neueste", "aktuelle", "the", "of", "for", "github"}
    words = [w for w in re.findall(r"[a-z0-9_.-]+", query.lower()) if w not in stop]
    repos: list = []
    # "grafana loki" -> try grafana/loki, loki/grafana and a bare "name/name" before falling back to fuzzy search.
    for a_, b_ in zip(words, words[1:]):
        for owner, name in ((a_, b_), (b_, a_)):
            try:
                repos.append((await _get_json(f"https://api.github.com/repos/{owner}/{name}", {}, headers)).json())
                break
            except Exception:  # noqa: BLE001 - candidate does not exist
                continue
        if repos:
            break
    if not repos:
        r = await _get_json("https://api.github.com/search/repositories",
                            {"q": " ".join(words) or query, "sort": "stars", "order": "desc", "per_page": 3}, headers)
        repos = r.json().get("items", [])
    out = []
    for i, repo in enumerate(repos[:3]):
        text = f"{repo.get('full_name')}: {repo.get('description') or ''} (stars {repo.get('stargazers_count', 0)})"
        if i == 0:
            try:
                rel = (await _get_json(f"https://api.github.com/repos/{repo['full_name']}/releases/latest", {}, headers)).json()
                text += f"\nLatest release: {rel.get('tag_name')} published {str(rel.get('published_at', ''))[:10]}"
            except Exception:  # noqa: BLE001 - repo may have no releases
                pass
        out.append({"title": repo.get("full_name", ""), "snippet": text, "link": repo.get("html_url", "")})
    return out


_DIRECT: dict = {"github": _api_github, "arxiv": _api_arxiv, "stackexchange": _api_stackexchange, "wikipedia": _api_wikipedia}
_GH_RE = re.compile(r"\b(release|releases|version|changelog|github|repo|repository|library|package|latest)\b", re.I)
_ARXIV_RE = re.compile(r"\b(paper|arxiv|survey|preprint|study|studie)\b", re.I)
_SE_RE = re.compile(r"\b(error|exception|traceback|how (do|to|can)|stackoverflow|python|javascript|docker|kubernetes|sql|bash)\b", re.I)


def _direct_order(query: str) -> List[str]:
    """Keyless APIs worth trying for this query, most specific first; Wikipedia is the general last resort."""
    order: List[str] = []
    if _ARXIV_RE.search(query):
        order.append("arxiv")
    if _GH_RE.search(query):
        order.append("github")
    if _SE_RE.search(query):
        order.append("stackexchange")
    order.append("wikipedia")
    return order


async def _direct_search(query: str) -> tuple[str, str]:
    """Return (backend, formatted text) of the first direct API that answers."""
    if not _DIRECT_ENABLED:
        return "", ""
    for name in _direct_order(query):
        if await _breaker_open(name):
            _count(name, "skipped")
            continue
        try:
            raw = await asyncio.wait_for(_DIRECT[name](query), timeout=_SEARCH_TIMEOUT_S + 3)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - one failing API must not stop the chain
            logger.info("direct search %s failed: %s", name, type(e).__name__)
            _count(name, "error")
            await _breaker_record(name, False)
            continue
        if raw:
            _count(name, "ok")
            await _breaker_record(name, True)
            return name, _format_results(raw)
        _count(name, "empty")
    return "", ""


async def _web_search_with_citations(
    query: str,
    search: object,
    ddg_fallback: bool = True,
) -> str:
    """Search with cache, SearXNG, keyless direct APIs and DuckDuckGo (in that order).

    Args:
        query:        Search query string.
        search:       SearxSearchWrapper instance; None disables SearXNG.
        ddg_fallback: When True, DuckDuckGo is the last resort.

    Returns:
        Formatted string with numbered snippets and source citations,
        or empty string when all backends fail.
    """
    cached = await _cache_get(query)
    if cached:
        _count("cache", "hit")
        return cached

    searxng_result = ""
    if search is not None and not await _breaker_open("searxng"):
        try:
            raw_results = await run_sync_daemon(
                search.results,
                query,
                num_results=5,
                timeout=_SEARCH_TIMEOUT_S,
            )
            if raw_results:
                raw_results = sorted(
                    raw_results[:5],
                    key=lambda r: _domain_score(r.get("link", r.get("url", ""))),
                    reverse=True,
                )
                searxng_result = _format_results(raw_results)
            if not searxng_result:
                # Last-resort: use search.run() which returns plain text
                fallback_text = await run_sync_daemon(
                    search.run,
                    query,
                    timeout=_SEARCH_TIMEOUT_S,
                )
                if fallback_text:
                    searxng_result = fallback_text
        except asyncio.TimeoutError:
            logger.warning("SearXNG search timed out after %.0fs", _SEARCH_TIMEOUT_S)
        except Exception as e:
            logger.warning("SearXNG search failed (%s)", e)
        _count("searxng", "ok" if searxng_result else "empty")
        await _breaker_record("searxng", bool(searxng_result))
    elif search is not None:
        _count("searxng", "skipped")

    if searxng_result:
        await _cache_set(query, searxng_result)
        return searxng_result

    backend, direct = await _direct_search(query)
    if direct:
        logger.info("web search answered by %s for '%s'", backend, query[:60])
        result = f"[SEARCH-FALLBACK:{backend}]\n{direct}"
        await _cache_set(query, result)
        return result

    if ddg_fallback and not await _breaker_open("ddg"):
        logger.info("no SearXNG/direct result - activating DuckDuckGo fallback")
        ddg_result = await _ddg_search_with_citations(query)
        _count("ddg", "ok" if ddg_result else "empty")
        await _breaker_record("ddg", bool(ddg_result))
        if ddg_result:
            return f"[DDG-FALLBACK]\n{ddg_result}"

    return ""
