# Web Search Chain

The orchestrator's web search (`web_search.py`, also used by `mcp-precision`) keeps working when general search
engines block the server's IP address. Data-centre addresses are often refused by Brave, Google, DuckDuckGo and
Startpage, so a single SearXNG instance can return no results although it is healthy.

## Order of backends

1. **Result cache** (Valkey). Key: the normalised query. Lifetime `WEB_SEARCH_CACHE_TTL_S` (default 6 h), and
   `WEB_SEARCH_CACHE_TTL_FRESH_S` (default 30 min) for queries that ask for something current
   ("latest", "current", "release").
2. **SearXNG** (`SEARXNG_URL`).
3. **Keyless direct APIs** (`WEB_SEARCH_DIRECT_APIS=true`): GitHub (repository and latest release), arXiv,
   StackExchange and Wikipedia. They answer questions that name a project, paper, programming problem or topic.
4. **DuckDuckGo** as the last resort. Its answers are noticeably worse than the others; a fallback result is
   prefixed with `[SEARCH-FALLBACK:<backend>]` so the caller can see which backend answered.

## Circuit breaker

A backend that fails `WEB_SEARCH_BREAKER_FAILS` times in a row (default 3) is skipped for
`WEB_SEARCH_BREAKER_OPEN_S` seconds (default 300). The state lives in Valkey, so all workers share it.

## Observability

`moe_web_search_total{backend, result}` counts every attempt. Compare backends with
`benchmarks/web_search_quality.py` (30 fixed questions; result count, latency and a loose relevance check).

## Configuring SearXNG

Enable engines that accept data-centre traffic (Bing, Mojeek, Mwmbl) next to the topic engines (GitHub,
StackOverflow, PyPI, arXiv, Wikipedia, MDN, Docker Hub) and raise `request_timeout` to about 6 s. Scraper engines
can be blocked at any time; the breaker and the direct APIs then take over. A SearXNG that runs on the Docker host
is reached from the containers with `SEARXNG_URL=http://host.docker.internal:8080` (the compose file maps
`host.docker.internal` to the host gateway).

## Limits

- The direct APIs only find what their own index holds; they do not replace a general web search.
- GitHub's unauthenticated rate limit is low. Set `GITHUB_TOKEN` to raise it.
- Measured 2026-12-19 on one instance with 30 questions: SearXNG 0/30 and DuckDuckGo 0/30 results before the
  configuration change, 30/30 afterwards. The relevance check is loose, so this shows availability, not answer quality.
