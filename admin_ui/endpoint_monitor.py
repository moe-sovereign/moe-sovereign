"""admin_ui/endpoint_monitor.py — API endpoint monitoring and free-model probes.

Self-contained probe engine for the MoE-Admin endpoint monitoring page
(/endpoint-monitoring). The admin image has an isolated Docker build context
and cannot import the orchestrator's ``services`` package, so the outbound
pacing semantics of services/rate_limiter.py / config.rate_limit_to_rps are
mirrored here for *verification* purposes only — the runtime limiter stays
authoritative for production traffic. Contract-parity tests in tests/ verify
the mirror against config.py.

Three probe kinds:

1. Health check — GET the provider's model list. No tokens, no cost.
2. Free-model prompt probe — one tiny chat prompt per free model; measures
   total latency, time-to-first-token (TTFT) and completion tokens/second.
3. Rate-limit test — verifies a connection's ``rate_limit_config`` against
   the provider's actual behaviour:
   * paced phase: requests at the configured pace must succeed without
     provider 429s and without timeouts ("correctly configured" baseline);
   * burst phase (optional, quota-safe): exceeding the configured short-period
     limit must produce a 429 near the expected position. Bursts never exceed
     any configured long-period (daily) quota and are capped.

Security: API keys are used only in request headers — never logged, never
returned, never persisted. Error strings are redacted and truncated before
they leave this module. Model output is treated as untrusted data and is not
persisted at all (metrics only).
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlparse
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

# ─── Probe constants ─────────────────────────────────────────────────────────

PROBE_PROMPT = "Reply with exactly one word: OK"
PROBE_MAX_TOKENS = 8          # free-model latency/throughput probe
RATE_LIMIT_MAX_TOKENS = 1     # rate-limit probe: smallest possible generation
DEFAULT_PROMPT_TIMEOUT_S = 30.0
DEFAULT_HEALTH_TIMEOUT_S = 8.0
DEFAULT_BURST_CAP = 12        # hard cap on burst requests per rate-limit test
MAX_BURST_CAP = 60
DEFAULT_SWEEP_CONCURRENCY = 2  # gentle: some free tiers guarantee 1 concurrency
DEFAULT_SWEEP_DEADLINE_S = 600.0
DEFAULT_SWEEP_RETRY_429 = 2   # bounded retries for transient (upstream) 429s
RATE_LIMIT_RETRY_BACKOFF_S = 3.0
MAX_PACED_INTERVAL_S = 20.0   # keep paced phases short; longer gaps are capped
LONG_PERIOD_THRESHOLD_S = 3600  # limits above 1h are "daily" — never burst them

# Substrings that mark a model as non-chat (embeddings, moderation, TTS, ASR,
# safety classifiers, rerankers). A chat completion against those fails with
# 400/404 and would waste quota, so they are skipped and reported separately.
_NON_CHAT_HINTS = (
    "embed", "moderation", "tts", "transcribe", "whisper",
    "rerank", "safety", "guard", "reward",
)

def is_chat_model(model_id: str) -> bool:
    """False for embeddings, moderation, TTS/ASR, rerankers and safety models: a chat call would only fail."""
    lowered = (model_id or "").lower()
    return not any(hint in lowered for hint in _NON_CHAT_HINTS)


RATE_LIMIT_UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600}

# Error classes (persisted; UI maps them to badges/translations)
ERR_OK = "ok"
ERR_AUTH = "auth"
ERR_PAYMENT = "payment_required"
ERR_RATE_LIMITED = "rate_limited"
ERR_NOT_FOUND = "not_found"
ERR_BAD_REQUEST = "bad_request"
ERR_SERVER = "server_error"
ERR_TIMEOUT = "timeout"
ERR_CONNECT = "connect_error"
ERR_OTHER = "error"


def _redact(text: str, api_key: str = "", limit: int = 300) -> str:
    """Remove the API key (if it leaked into an error message) and truncate."""
    text = str(text or "")
    if api_key and len(api_key) >= 8:
        text = text.replace(api_key, "***")
    return text[:limit]


def classify_status(status_code: int) -> str:
    if 200 <= status_code < 300:
        return ERR_OK
    if status_code in (401, 403):
        return ERR_AUTH
    if status_code == 402:
        return ERR_PAYMENT
    if status_code == 404:
        return ERR_NOT_FOUND
    if status_code == 429:
        return ERR_RATE_LIMITED
    if status_code in (400, 422):
        return ERR_BAD_REQUEST
    if status_code >= 500:
        return ERR_SERVER
    return ERR_OTHER


def classify_exception(exc: Exception, api_key: str = "") -> Tuple[str, str]:
    """(error_class, redacted message) for a transport-level failure."""
    if isinstance(exc, httpx.TimeoutException):
        return ERR_TIMEOUT, _redact(f"{type(exc).__name__}: {exc}", api_key)
    if isinstance(exc, httpx.HTTPError):
        return ERR_CONNECT, _redact(f"{type(exc).__name__}: {exc}", api_key)
    return ERR_OTHER, _redact(f"{type(exc).__name__}: {exc}", api_key)


def _auth_headers(conn: dict, api_key: str) -> dict:
    """Mirror admin_ui.app._probe_connection's auth header logic."""
    if conn.get("api_type", "openai") == "anthropic":
        headers = {"anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
            if not api_key.startswith("sk-ant-"):
                headers["Authorization"] = f"Bearer {api_key}"
        return headers
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _models_url(conn: dict) -> str:
    base = (conn.get("url") or "").rstrip("/")
    api_type = conn.get("api_type", "openai")
    if api_type == "ollama":
        return base.removesuffix("/v1") + "/api/tags"
    if api_type == "anthropic":
        return base.removesuffix("/v1") + "/v1/models"
    return base + "/models"


def _chat_url(conn: dict) -> str:
    base = (conn.get("url") or "").rstrip("/")
    if conn.get("api_type", "openai") == "anthropic":
        return base.removesuffix("/v1") + "/v1/messages"
    # openai and ollama connections both expose OpenAI-compatible chat under /v1
    return base + "/chat/completions"


# ─── 1. Health check ─────────────────────────────────────────────────────────


def models_cache_needs_refresh(conn: dict, health: dict, now: float, max_age_s: int) -> bool:
    """True when a healthy connection's cached model list is probably outdated.

    A different model count is a certain change; the age limit catches swaps that
    leave the count unchanged (max_age_s <= 0 disables it). An unreachable provider
    keeps its old list: an outage never empties the cache.
    """
    if not health.get("ok"):
        return False
    raw = conn.get("models_cache") or "[]"
    try:
        cached = json.loads(raw) if isinstance(raw, str) else list(raw)
    except (ValueError, TypeError):
        cached = []
    count = health.get("model_count")
    if isinstance(count, int) and count != len(cached):
        return True
    if max_age_s <= 0:
        return False
    updated = conn.get("updated_at")
    try:
        if isinstance(updated, (int, float)):
            ts = float(updated)
        elif hasattr(updated, "timestamp"):
            ts = updated.timestamp()
        else:
            ts = datetime.fromisoformat(str(updated)).timestamp()
    except Exception:
        return True
    return now - ts >= max_age_s


async def probe_health(
    conn: dict,
    api_key: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
    timeout_s: float = DEFAULT_HEALTH_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """GET the provider's model list. Returns status/latency/model_count.

    Never raises; transport failures are classified (timeout/connect_error).
    MCP model connections are checked with initialize + tools/list (no CLI run).
    """
    if conn.get("api_type") == "mcp":
        return await _probe_mcp_health(conn, api_key, timeout_s=timeout_s, clock=clock)
    url = _models_url(conn)
    headers = _auth_headers(conn, api_key)
    started = clock()
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=timeout_s)
    try:
        resp = await client.get(url, headers=headers, timeout=timeout_s)
        latency_ms = int((clock() - started) * 1000)
        model_count = None
        if resp.status_code == 200:
            try:
                payload = resp.json()
                if conn.get("api_type", "openai") == "ollama":
                    model_count = len(payload.get("models", []))
                else:
                    data = payload.get("data", payload) if isinstance(payload, dict) else payload
                    model_count = len(data) if isinstance(data, list) else None
            except (ValueError, AttributeError):
                model_count = None
        return {
            "ok": resp.status_code == 200,
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "model_count": model_count,
            "error_class": classify_status(resp.status_code),
            "error": "" if resp.status_code == 200 else _redact(resp.text, api_key),
        }
    except Exception as exc:  # noqa: BLE001 — classified, never propagated
        error_class, message = classify_exception(exc, api_key)
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": int((clock() - started) * 1000),
            "model_count": None,
            "error_class": error_class,
            "error": message,
        }
    finally:
        if own_client:
            await client.aclose()


async def _probe_mcp_health(conn: dict, api_key: str, *, timeout_s: float,
                            clock: Callable[[], float]) -> dict:
    try:
        import mcp_model_client  # admin image: flat module layout
    except ImportError:  # repository layout (tests)
        from admin_ui import mcp_model_client
    started = clock()
    try:
        async with mcp_model_client.McpSession(conn["url"], api_key, timeout=timeout_s) as session:
            mcp_model_client.resolve_contract(await session.list_tools())
        return {"ok": True, "status_code": 200, "latency_ms": int((clock() - started) * 1000),
                "model_count": None, "error_class": "ok", "error": ""}
    except mcp_model_client.McpModelError as exc:
        error_class = {"mcp_unauthorized": ERR_AUTH, "mcp_timeout": ERR_TIMEOUT,
                       "mcp_unreachable": ERR_CONNECT}.get(exc.code) or (
            classify_status(exc.status) if exc.status else ERR_OTHER)
        return {"ok": False, "status_code": exc.status, "latency_ms": int((clock() - started) * 1000),
                "model_count": None, "error_class": error_class, "error": _redact(str(exc), api_key)}


# ─── 2. Free-model selection and prompt probe ────────────────────────────────


def select_free_models(models_cache: list) -> Tuple[List[str], List[str]]:
    """Split a connection's models_cache into (free_chat_models, skipped_non_chat).

    A model counts as free when it carries the user/auto tag ``free`` or its id
    ends with ``:free`` (OpenRouter convention). Non-chat models (embeddings,
    moderation, TTS/ASR, safety classifiers) are skipped — a chat probe against
    them would only burn quota on a guaranteed 400/404.
    """
    free: List[str] = []
    skipped: List[str] = []
    seen = set()
    for entry in models_cache or []:
        info = {}
        if isinstance(entry, str):
            model_id, tags = entry, []
        elif isinstance(entry, dict):
            model_id, tags = entry.get("id") or "", entry.get("tags") or []
            info = entry.get("free_info") if isinstance(entry.get("free_info"), dict) else {}
        else:
            continue
        if not model_id or model_id in seen:
            continue
        tagged = "free" in tags
        is_free = tagged or model_id.endswith(":free")
        if is_free and not tagged and info.get("confidence") == "high" and info.get("value") is False:
            continue    # only the id says free but the price list says paid: a chat probe could cost money.
                        # An explicit tag is the user's decision (free tiers are not in price lists) and stays.
        if not is_free:
            continue
        seen.add(model_id)
        lowered = model_id.lower()
        if any(hint in lowered for hint in _NON_CHAT_HINTS):
            skipped.append(model_id)
        else:
            free.append(model_id)
    return free, skipped


def _parse_sse_line(line: str) -> Optional[dict]:
    line = line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _openai_delta_text(chunk: dict) -> str:
    choices = chunk.get("choices") or []
    if not choices:
        return ""
    delta = choices[0].get("delta") or {}
    return delta.get("content") or ""


def _anthropic_delta_text(chunk: dict) -> str:
    if chunk.get("type") == "content_block_delta":
        delta = chunk.get("delta") or {}
        if delta.get("type") == "text_delta":
            return delta.get("text") or ""
    return ""


def _chat_payload(conn: dict, model_id: str, max_tokens: int, stream: bool,
                  include_usage: bool) -> dict:
    if conn.get("api_type", "openai") == "anthropic":
        return {
            "model": model_id,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": PROBE_PROMPT}],
            "stream": stream,
        }
    payload: Dict[str, Any] = {
        "model": model_id,
        "messages": [{"role": "user", "content": PROBE_PROMPT}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": stream,
    }
    if stream and include_usage:
        payload["stream_options"] = {"include_usage": True}
    return payload


def _compute_throughput(
    completion_tokens: int,
    first_token_at: Optional[float],
    last_token_at: Optional[float],
    started: float,
    finished: float,
) -> Optional[float]:
    """Completion tokens per second over the generation window.

    Uses first→last token window when it is measurable (≥50 ms); otherwise
    falls back to total request latency so single-token replies do not produce
    absurd spikes. Returns None when no tokens were observed.
    """
    if completion_tokens <= 0:
        return None
    window = None
    if first_token_at is not None and last_token_at is not None:
        window = last_token_at - first_token_at
    if window is None or window < 0.05:
        window = finished - started
    if window <= 0:
        return None
    return round(completion_tokens / window, 1)


async def probe_prompt(
    conn: dict,
    api_key: str,
    model_id: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
    timeout_s: float = DEFAULT_PROMPT_TIMEOUT_S,
    max_tokens: int = PROBE_MAX_TOKENS,
    clock: Callable[[], float] = time.monotonic,
    retry_429: int = 0,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> dict:
    """Send one tiny chat prompt and measure latency / TTFT / tokens per second.

    Streaming is preferred (TTFT + generation window). Providers that reject
    ``stream_options`` get one bounded retry without it; providers that reject
    streaming altogether get one non-streaming retry. Never raises.

    ``retry_429`` (default 0) enables bounded backoff-retries on 429 for callers
    that want to ride out *transient upstream* rate limits (free-model sweeps).
    The rate-limit verification deliberately keeps it 0 so it can observe the
    provider's 429 boundary instead of retrying past it.
    """
    url = _chat_url(conn)
    headers = _auth_headers(conn, api_key)
    is_anthropic = conn.get("api_type", "openai") == "anthropic"
    delta_text = _anthropic_delta_text if is_anthropic else _openai_delta_text
    started = clock()
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=timeout_s)

    def _result(ok: bool, status_code: Optional[int], error_class: str, error: str,
                *, ttft_ms: Optional[int] = None, completion_tokens: int = 0,
                token_source: str = "none", tokens_per_s: Optional[float] = None) -> dict:
        return {
            "model_id": model_id,
            "ok": ok,
            "status_code": status_code,
            "latency_ms": int((clock() - started) * 1000),
            "ttft_ms": ttft_ms,
            "completion_tokens": completion_tokens,
            "token_source": token_source,
            "tokens_per_s": tokens_per_s,
            "error_class": error_class,
            "error": _redact(error, api_key),
        }

    async def _attempt(stream: bool, include_usage: bool) -> dict:
        payload = _chat_payload(conn, model_id, max_tokens, stream, include_usage)
        if not stream:
            resp = await client.post(url, json=payload, headers=headers, timeout=timeout_s)
            if resp.status_code != 200:
                return _result(False, resp.status_code, classify_status(resp.status_code), resp.text)
            try:
                data = resp.json()
            except ValueError:
                return _result(False, resp.status_code, ERR_OTHER, "invalid JSON response")
            usage = data.get("usage") or {}
            tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            finished = clock()
            ttft = int((finished - started) * 1000)  # non-streaming: TTFT == total
            return _result(
                True, resp.status_code, ERR_OK, "",
                ttft_ms=ttft, completion_tokens=tokens,
                token_source="usage" if tokens else "none",
                tokens_per_s=_compute_throughput(tokens, None, None, started, finished),
            )
        # Streaming path
        async with client.stream("POST", url, json=payload, headers=headers,
                                 timeout=timeout_s) as resp:
            if resp.status_code != 200:
                body = (await resp.aread()).decode("utf-8", "replace")
                return _result(False, resp.status_code, classify_status(resp.status_code), body)
            chunk_count = 0
            usage_tokens: Optional[int] = None
            first_token_at: Optional[float] = None
            last_token_at: Optional[float] = None
            async for line in resp.aiter_lines():
                chunk = _parse_sse_line(line)
                if chunk is None:
                    continue
                usage = chunk.get("usage") or (chunk.get("message") or {}).get("usage") or {}
                if usage:
                    ct = usage.get("completion_tokens") or usage.get("output_tokens")
                    if ct:
                        usage_tokens = int(ct)
                text = delta_text(chunk)
                if text:
                    now = clock()
                    if first_token_at is None:
                        first_token_at = now
                    last_token_at = now
                    chunk_count += 1
            finished = clock()
            tokens = usage_tokens if usage_tokens is not None else chunk_count
            source = "usage" if usage_tokens is not None else ("estimated" if chunk_count else "none")
            ttft = int((first_token_at - started) * 1000) if first_token_at is not None else None
            return _result(
                True, resp.status_code, ERR_OK, "",
                ttft_ms=ttft, completion_tokens=tokens, token_source=source,
                tokens_per_s=_compute_throughput(tokens, first_token_at, last_token_at,
                                                 started, finished),
            )

    retries_left = max(0, int(retry_429))
    try:
        while True:
            try:
                result = await _attempt(stream=True, include_usage=not is_anthropic)
            except httpx.HTTPStatusError as exc:
                result = _result(False, exc.response.status_code,
                                 classify_status(exc.response.status_code), str(exc))
            # Bounded, idempotent retries for providers with limited streaming support
            if (not result["ok"] and result["error_class"] == ERR_BAD_REQUEST
                    and result["status_code"] in (400, 422)):
                err_lower = (result["error"] or "").lower()
                if "stream_options" in err_lower or "include_usage" in err_lower:
                    result = await _attempt(stream=True, include_usage=False)
                elif "stream" in err_lower:
                    result = await _attempt(stream=False, include_usage=False)
            # Bounded backoff-retry for transient (upstream) 429s, opt-in only.
            if (not result["ok"] and result["error_class"] == ERR_RATE_LIMITED
                    and retries_left > 0):
                retries_left -= 1
                await sleep(RATE_LIMIT_RETRY_BACKOFF_S)
                continue
            return result
    except Exception as exc:  # noqa: BLE001 — classified, never propagated
        error_class, message = classify_exception(exc, api_key)
        return _result(False, None, error_class, message)
    finally:
        if own_client:
            await client.aclose()


class _Pacer:
    """Async token-bucket group mirroring services/rate_limiter._TokenBucketGroup.

    Lets a diagnostic sweep honour a connection's configured limits so the test
    itself never exceeds them (the admin image cannot import the runtime
    limiter). Multiple limits apply simultaneously (AND); a slot is consumed
    from every bucket atomically under one lock.
    """

    def __init__(self, limits: List[Tuple[float, float]],
                 clock: Callable[[], float]) -> None:
        self._clock = clock
        # each bucket: [rps, capacity, tokens, updated_at]
        self._buckets = [[rps, cap, cap, clock()] for rps, cap in limits]
        self._lock = asyncio.Lock()

    async def acquire(self, sleep: Callable[[float], Any]) -> None:
        if not self._buckets:
            return
        while True:
            async with self._lock:
                now = self._clock()
                for b in self._buckets:
                    elapsed = now - b[3]
                    if elapsed > 0:
                        b[2] = min(b[1], b[2] + elapsed * b[0])
                        b[3] = now
                if all(b[2] >= 1.0 for b in self._buckets):
                    for b in self._buckets:
                        b[2] -= 1.0
                    return
                wait = max((1.0 - b[2]) / b[0] for b in self._buckets if b[2] < 1.0)
            await sleep(wait)


async def run_free_model_sweep(
    conn: dict,
    api_key: str,
    model_ids: List[str],
    *,
    client: Optional[httpx.AsyncClient] = None,
    timeout_s: float = DEFAULT_PROMPT_TIMEOUT_S,
    concurrency: int = DEFAULT_SWEEP_CONCURRENCY,
    deadline_s: float = DEFAULT_SWEEP_DEADLINE_S,
    clock: Callable[[], float] = time.monotonic,
    rate_limit_config: Optional[dict] = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
    retry_429: int = 0,
) -> dict:
    """Probe every given model with one tiny prompt, bounded concurrency/deadline.

    When ``rate_limit_config`` is given, request starts are paced against the
    configured limits (token bucket) so the sweep never exceeds them, and
    transient upstream 429s get bounded backoff-retries (``retry_429``).

    Models not started before the overall deadline are reported as
    ``skipped_deadline`` instead of hanging the run.
    """
    started = clock()
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=timeout_s)
    sem = asyncio.Semaphore(max(1, concurrency))
    pacer = _Pacer(limits_to_tuples(rate_limit_config), clock)
    results: List[dict] = []

    async def _one(model_id: str) -> dict:
        if clock() - started > deadline_s:
            return {
                "model_id": model_id, "ok": False, "status_code": None,
                "latency_ms": None, "ttft_ms": None, "completion_tokens": 0,
                "token_source": "none", "tokens_per_s": None,
                "error_class": "skipped_deadline", "error": "run deadline exceeded",
            }
        async with sem:
            await pacer.acquire(sleep)
            return await probe_prompt(conn, api_key, model_id, client=client,
                                      timeout_s=timeout_s, clock=clock,
                                      retry_429=retry_429, sleep=sleep)

    try:
        results = list(await asyncio.gather(*(_one(m) for m in model_ids)))
    finally:
        if own_client:
            await client.aclose()
    ok_count = sum(1 for r in results if r["ok"])
    latencies = [r["latency_ms"] for r in results if r["ok"] and r["latency_ms"] is not None]
    throughputs = [r["tokens_per_s"] for r in results if r["ok"] and r["tokens_per_s"]]
    return {
        "total": len(results),
        "ok": ok_count,
        "failed": len(results) - ok_count,
        "avg_latency_ms": int(sum(latencies) / len(latencies)) if latencies else None,
        "avg_tokens_per_s": round(sum(throughputs) / len(throughputs), 1) if throughputs else None,
        "results": results,
    }


# ─── 3. Rate-limit verification ──────────────────────────────────────────────


def parse_limits(rate_limit_config: Optional[dict]) -> List[dict]:
    """Normalize ``user_api_connections.rate_limit_config`` into limit entries.

    Mirrors config.rate_limit_to_rps / config.rate_limits_to_list semantics:
    rps = max_requests / (period_amount * unit_seconds); invalid entries are
    skipped; multiple entries apply simultaneously (AND).
    """
    if not isinstance(rate_limit_config, dict):
        return []
    limits = rate_limit_config.get("limits")
    if not isinstance(limits, list):
        return []
    entries: List[dict] = []
    for raw in limits:
        if not isinstance(raw, dict):
            continue
        try:
            max_requests = float(raw.get("max_requests", 0))
        except (TypeError, ValueError):
            continue
        if max_requests <= 0:
            continue
        try:
            amount = float(raw.get("period_amount", 1) or 1)
        except (TypeError, ValueError):
            amount = 1.0
        if amount <= 0:
            amount = 1.0
        unit = raw.get("period_unit", "second")
        unit_seconds = RATE_LIMIT_UNIT_SECONDS.get(unit, 1)
        period_seconds = amount * unit_seconds
        entries.append({
            "max_requests": int(max_requests),
            "period_amount": int(amount),
            "period_unit": unit if unit in RATE_LIMIT_UNIT_SECONDS else "second",
            "period_seconds": period_seconds,
            "rps": max_requests / period_seconds,
            "burst": max(1.0, max_requests),
        })
    return entries


def limits_to_tuples(rate_limit_config: Optional[dict]) -> List[Tuple[float, float]]:
    """[(rps, burst), ...] — the exact shape services/rate_limiter.throttle(limit=...)
    expects. Used by contract-parity tests against config.rate_limits_to_list."""
    return [(e["rps"], e["burst"]) for e in parse_limits(rate_limit_config)]


def plan_rate_limit_test(rate_limit_config: Optional[dict], *,
                         burst_cap: int = DEFAULT_BURST_CAP) -> dict:
    """Decide how a connection's configured limits can be verified safely.

    * The tightest short-period (≤1h) limit drives the paced phase.
    * The burst phase must exceed that limit to provoke a 429 — but it must
      never exceed any long-period (daily) quota, nor the operator burst cap.
    * Daily-only configs get a single sanity request instead of a burst.
    """
    burst_cap = max(1, min(int(burst_cap), MAX_BURST_CAP))
    entries = parse_limits(rate_limit_config)
    if not entries:
        return {"mode": "no_limit", "entries": entries, "burst_cap": burst_cap}
    short = [e for e in entries if e["period_seconds"] <= LONG_PERIOD_THRESHOLD_S]
    long = [e for e in entries if e["period_seconds"] > LONG_PERIOD_THRESHOLD_S]
    if not short:
        return {"mode": "daily_only", "entries": entries, "long": long,
                "burst_cap": burst_cap}
    tightest = min(short, key=lambda e: e["rps"])
    paced_count = min(3, tightest["max_requests"])
    paced_interval_s = tightest["period_seconds"] / tightest["max_requests"]
    burst_target = tightest["max_requests"] + 1
    daily_quota = min((e["max_requests"] for e in long), default=None)
    if daily_quota is not None:
        burst_target = min(burst_target, daily_quota)
    burst_n = min(burst_target, burst_cap)
    if burst_n > tightest["max_requests"]:
        burst_feasible, burst_skipped_reason = True, ""
    elif daily_quota is not None and burst_target <= daily_quota and burst_cap > burst_target:
        burst_feasible, burst_skipped_reason = False, "daily_quota_protection"
    else:
        burst_feasible, burst_skipped_reason = False, "cap_below_limit"
    return {
        "mode": "short_limit",
        "entries": entries,
        "tightest": tightest,
        "long": long,
        "paced_count": paced_count,
        "paced_interval_s": paced_interval_s,
        "burst_n": burst_n,
        "burst_feasible": burst_feasible,
        "burst_skipped_reason": burst_skipped_reason,
        "burst_cap": burst_cap,
    }


# Verdicts (persisted; UI maps them to badges/translations)
VERDICT_CONFIRMED = "confirmed"              # provider 429 at the configured boundary
VERDICT_PACE_OK = "pace_ok"                  # configured pace works; burst not feasible
VERDICT_TOO_LOOSE = "too_loose"              # provider 429 BEFORE the configured limit
VERDICT_TOO_STRICT = "too_strict_or_unenforced"  # no 429 even above the configured limit
VERDICT_TIMEOUTS = "timeouts"                # at least one probe timed out
VERDICT_DAILY_ONLY = "daily_only"            # only daily limits — sanity request only
VERDICT_NO_LIMIT = "no_limit_configured"     # nothing configured to verify
VERDICT_INCONCLUSIVE = "inconclusive"        # e.g. capped pace hit a 429

_OK_VERDICTS = {VERDICT_CONFIRMED, VERDICT_PACE_OK, VERDICT_DAILY_ONLY, VERDICT_NO_LIMIT}
_WARN_VERDICTS = {VERDICT_TOO_STRICT, VERDICT_INCONCLUSIVE}


async def run_rate_limit_test(
    conn: dict,
    api_key: str,
    model_id: str,
    rate_limit_config: Optional[dict],
    *,
    client: Optional[httpx.AsyncClient] = None,
    timeout_s: float = DEFAULT_PROMPT_TIMEOUT_S,
    burst_cap: int = DEFAULT_BURST_CAP,
    sleep: Callable[[float], Any] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Verify the configured rate limit against the provider with tiny prompts.

    Phases:
      paced — ``paced_count`` requests at the configured interval. A 429 here
              means the config is too loose (provider is stricter); a timeout
              means the endpoint/config produces timeouts.
      burst — ``burst_n`` back-to-back requests (only when it can exceed the
              short limit without touching daily quota). The first 429's
              position is compared with the expected boundary (±1 tolerance
              for fixed-window providers).

    Returns a summary dict with verdict, severity and per-request records.
    Never raises; never exceeds a configured daily quota.
    """
    plan = plan_rate_limit_test(rate_limit_config, burst_cap=burst_cap)
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=timeout_s)
    requests: List[dict] = []
    started = clock()

    async def _probe(phase: str, index: int) -> dict:
        r = await probe_prompt(conn, api_key, model_id, client=client,
                               timeout_s=timeout_s, max_tokens=RATE_LIMIT_MAX_TOKENS,
                               clock=clock)
        record = {
            "phase": phase,
            "index": index,
            "ok": r["ok"],
            "status_code": r["status_code"],
            "latency_ms": r["latency_ms"],
            "error_class": r["error_class"],
            "error": r["error"],
        }
        requests.append(record)
        return record

    def _summary(verdict: str, **extra) -> dict:
        severity = "ok" if verdict in _OK_VERDICTS else (
            "warning" if verdict in _WARN_VERDICTS else "fail")
        timeouts = sum(1 for r in requests if r["error_class"] == ERR_TIMEOUT)
        return {
            "verdict": verdict,
            "severity": severity,
            "ok": severity != "fail",
            "model_id": model_id,
            "plan": {k: v for k, v in plan.items() if k != "entries"},
            "limits": plan["entries"],
            "timeouts": timeouts,
            "requests": requests,
            "duration_ms": int((clock() - started) * 1000),
            **extra,
        }

    try:
        if plan["mode"] == "no_limit":
            return _summary(VERDICT_NO_LIMIT)
        if plan["mode"] == "daily_only":
            await _probe("sanity", 1)
            timeouts = any(r["error_class"] == ERR_TIMEOUT for r in requests)
            return _summary(VERDICT_TIMEOUTS if timeouts else VERDICT_DAILY_ONLY,
                            note="daily limits are not burst-testable without spending quota")

        tightest = plan["tightest"]
        interval = plan["paced_interval_s"]
        interval_capped = interval > MAX_PACED_INTERVAL_S
        effective_interval = min(interval, MAX_PACED_INTERVAL_S)

        # ── Paced phase ──
        first_paced_at = clock()
        paced_ok = 0
        paced_429 = False
        for i in range(plan["paced_count"]):
            if i > 0:
                await sleep(effective_interval)
            rec = await _probe("paced", i + 1)
            if rec["ok"]:
                paced_ok += 1
            if rec["error_class"] == ERR_TIMEOUT:
                return _summary(VERDICT_TIMEOUTS, phase="paced")
            if rec["error_class"] == ERR_RATE_LIMITED:
                paced_429 = True
                break
        if paced_429:
            # At the configured pace the provider already rejects → config too
            # loose. A capped interval invalidates that conclusion.
            return _summary(VERDICT_INCONCLUSIVE if interval_capped else VERDICT_TOO_LOOSE,
                            phase="paced", interval_capped=interval_capped)

        if paced_ok == 0:
            # No request succeeded at the configured pace (auth/payment/server
            # error) — the endpoint is unusable, so the limit cannot be judged.
            # Stop here instead of spending burst quota on a dead endpoint.
            return _summary(VERDICT_INCONCLUSIVE, phase="paced",
                            note="no successful request at configured pace — check auth/quota/errors")

        if not plan["burst_feasible"]:
            return _summary(VERDICT_PACE_OK,
                            burst_skipped_reason=plan["burst_skipped_reason"],
                            interval_capped=interval_capped)

        # ── Burst phase ──
        # Paced requests may still sit inside the provider's current window.
        elapsed = clock() - first_paced_at
        allowance = tightest["max_requests"]
        if elapsed < tightest["period_seconds"]:
            allowance = max(0, allowance - paced_ok)
        expected_first_429 = allowance + 1
        first_429: Optional[int] = None
        burst_ok = 0
        for i in range(plan["burst_n"]):
            rec = await _probe("burst", i + 1)
            if rec["ok"]:
                burst_ok += 1
            if rec["error_class"] == ERR_TIMEOUT:
                return _summary(VERDICT_TIMEOUTS, phase="burst",
                                expected_first_429=expected_first_429)
            if rec["error_class"] == ERR_RATE_LIMITED and first_429 is None:
                first_429 = i + 1
        if first_429 is None:
            # No 429 above the limit. Only call the config "too strict" if the
            # burst actually got through; otherwise the result is inconclusive.
            verdict = VERDICT_TOO_STRICT if burst_ok else VERDICT_INCONCLUSIVE
        elif first_429 < expected_first_429 - 1:
            verdict = VERDICT_TOO_LOOSE
        elif first_429 <= expected_first_429 + 1:
            verdict = VERDICT_CONFIRMED
        else:
            verdict = VERDICT_TOO_STRICT
        return _summary(verdict, phase="burst", first_429_index=first_429,
                        expected_first_429=expected_first_429,
                        interval_capped=interval_capped)
    finally:
        if own_client:
            await client.aclose()


# ── Account balance (read-only; no model call, no tokens) ───────────────────────────────────────────────

class _BalanceError(Exception):
    pass


def _money(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


async def _get_json(client: httpx.AsyncClient, url: str, headers: dict) -> dict:
    resp = await client.get(url, headers=headers)
    if resp.status_code != 200:
        raise _BalanceError(f"HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise _BalanceError("answer is not JSON")
    return data if isinstance(data, dict) else {}


async def _balance_openrouter(client, origin: str, headers: dict) -> Dict[str, float]:
    data = (await _get_json(client, origin + "/api/v1/credits", headers)).get("data") or {}
    total, used = _money(data.get("total_credits")), _money(data.get("total_usage"))
    if total is None or used is None:
        raise _BalanceError("unexpected answer")
    return {"USD": round(total - used, 6)}


async def _balance_deepseek(client, origin: str, headers: dict) -> Dict[str, float]:
    amounts: Dict[str, float] = {}
    for info in (await _get_json(client, origin + "/user/balance", headers)).get("balance_infos") or []:
        cur, value = (info or {}).get("currency"), _money((info or {}).get("total_balance"))
        if cur and value is not None:
            amounts[cur] = round(amounts.get(cur, 0.0) + value, 6)
    if not amounts:
        raise _BalanceError("unexpected answer")
    return amounts


async def _balance_ollama(client, origin: str, headers: dict) -> Dict[str, float]:
    data = await _get_json(client, origin + "/api/balance", headers)
    included = _money((data.get("included") or {}).get("balance_usd"))
    purchased = _money((data.get("purchased") or {}).get("balance_usd"))
    if included is None and purchased is None:
        raise _BalanceError("plan without a money balance")
    return {"USD": round((included or 0.0) + (purchased or 0.0), 6)}


# Providers whose balance endpoint was tried against a real account. Anything else answers "not supported".
BALANCE_ADAPTERS = {
    "openrouter.ai": _balance_openrouter,
    "api.deepseek.com": _balance_deepseek,
    "ollama.com": _balance_ollama,
}


def balance_supported(url: str) -> bool:
    return (urlparse(url or "").hostname or "").lower() in BALANCE_ADAPTERS


async def fetch_balance(url: str, api_key: str, *, client: Optional[httpx.AsyncClient] = None,
                        timeout_s: float = 15.0) -> dict:
    """{supported, ok, amounts: {currency: value}, checked_at, error?} - the key only goes to the connection's own host."""
    parsed = urlparse(url or "")
    adapter = BALANCE_ADAPTERS.get((parsed.hostname or "").lower())
    if adapter is None:
        return {"supported": False}
    out: dict = {"supported": True, "ok": False, "checked_at": datetime.now(timezone.utc).isoformat()}
    origin = f"{parsed.scheme}://{parsed.netloc}"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    own = client is None
    client = client or httpx.AsyncClient(timeout=timeout_s)
    try:
        out["amounts"] = await adapter(client, origin, headers)
        out["ok"] = True
    except _BalanceError as exc:
        out["error"] = str(exc)
    except (httpx.HTTPError, ValueError) as exc:
        out["error"] = type(exc).__name__
    finally:
        if own:
            await client.aclose()
    return out


def balance_is_zero(balance: Optional[dict]) -> bool:
    """True only for a successfully read balance of exactly zero in every currency: a debt (negative) or any credit is not."""
    if not isinstance(balance, dict) or not balance.get("ok"):
        return False
    amounts = balance.get("amounts") or {}
    return bool(amounts) and all(-1e-9 <= v <= 1e-9 for v in amounts.values())


def balance_usd(balance: Optional[dict]) -> Optional[float]:
    if isinstance(balance, dict) and balance.get("ok"):
        return (balance.get("amounts") or {}).get("USD")
    return None
