"""Endpoint monitoring probe engine (admin_ui/endpoint_monitor.py).

Covers the three probe kinds the MoE-Admin endpoint monitoring page relies on:

1. health checks (GET model list, error classification, no token cost),
2. free-model prompt probes (latency / TTFT / tokens-per-second, bounded
   retries for providers without streaming support, key redaction),
3. rate-limit verification (paced + burst phases, verdict logic, daily-quota
   protection) — plus contract parity of the admin-side limit conversion
   against config.rate_limit_to_rps / rate_limits_to_list, which feed the
   runtime limiter services/rate_limiter.py.

All provider traffic is mocked with respx; no real endpoint is contacted.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from admin_ui import endpoint_monitor as em
from config import rate_limits_to_list


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _conn(api_type: str = "openai", url: str = "https://provider.test/v1") -> dict:
    return {"id": "uconn-test", "user_id": "user-test", "name": "prov",
            "url": url, "api_type": api_type}


def _sse_openai(chunks: list[str], usage: dict | None = None) -> str:
    lines = ["data: " + json.dumps({"choices": [{"delta": {"content": c}}]}) for c in chunks]
    if usage is not None:
        lines.append("data: " + json.dumps({"choices": [], "usage": usage}))
    lines.append("data: [DONE]")
    return "\n\n".join(lines) + "\n\n"


def _sse_anthropic(chunks: list[str], output_tokens: int | None = None) -> str:
    lines = ["data: " + json.dumps({"type": "content_block_delta",
                                    "delta": {"type": "text_delta", "text": c}})
             for c in chunks]
    if output_tokens is not None:
        lines.append("data: " + json.dumps({"type": "message_delta",
                                            "usage": {"output_tokens": output_tokens}}))
    return "\n\n".join(lines) + "\n\n"


class FakeClock:
    """Deterministic monotonic clock; fake sleep advances it."""

    def __init__(self, start: float = 1000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


def _limits(max_requests: int, amount: int = 1, unit: str = "minute") -> dict:
    return {"max_requests": max_requests, "period_amount": amount, "period_unit": unit}


def _cfg(*limits: dict) -> dict:
    return {"limits": list(limits), "tagged": ["free"]}


# ─── Classification and redaction ────────────────────────────────────────────


@pytest.mark.parametrize("code,expected", [
    (200, "ok"), (201, "ok"), (401, "auth"), (403, "auth"),
    (402, "payment_required"), (404, "not_found"), (429, "rate_limited"),
    (400, "bad_request"), (422, "bad_request"), (500, "server_error"),
    (503, "server_error"), (302, "error"),
])
def test_classify_status(code, expected):
    assert em.classify_status(code) == expected


def test_classify_exception_timeout_and_connect():
    assert em.classify_exception(httpx.ReadTimeout("t"))[0] == em.ERR_TIMEOUT
    assert em.classify_exception(httpx.ConnectError("c"))[0] == em.ERR_CONNECT
    assert em.classify_exception(ValueError("v"))[0] == em.ERR_OTHER


def test_redact_removes_key_and_truncates():
    key = "sk-secret-key-1234567890"
    out = em._redact(f"error with {key} inside", key)
    assert key not in out
    assert "***" in out
    assert len(em._redact("x" * 1000)) == 300


# ─── Free-model selection ────────────────────────────────────────────────────


def test_select_free_models_tags_suffix_and_non_chat():
    cache = [
        {"id": "model-a", "tags": ["free"]},
        {"id": "vendor/model-b:free", "tags": []},
        {"id": "vendor/text-embed-3", "tags": ["free"]},      # non-chat → skipped
        {"id": "vendor/moderation-x", "tags": ["free"]},      # non-chat → skipped
        {"id": "vendor/safety-guard", "tags": ["free"]},      # non-chat → skipped
        {"id": "paid-model", "tags": ["code"]},               # not free
        {"id": "model-a", "tags": ["free"]},                  # duplicate
        "plain-string-model",                                  # no tags, not :free
    ]
    free, skipped = em.select_free_models(cache)
    assert free == ["model-a", "vendor/model-b:free"]
    assert skipped == ["vendor/text-embed-3", "vendor/moderation-x", "vendor/safety-guard"]


def test_select_free_models_empty_and_malformed():
    assert em.select_free_models([]) == ([], [])
    assert em.select_free_models(None) == ([], [])
    assert em.select_free_models([42, {}, {"id": ""}]) == ([], [])


# ─── Contract parity with the runtime limiter's config conversion ───────────


@pytest.mark.parametrize("config", [
    None,
    {},
    {"limits": []},
    _cfg(_limits(5)),
    _cfg(_limits(1, 1, "second")),
    _cfg(_limits(20), _limits(1000, 24, "hour")),          # OpenRouter free
    _cfg(_limits(125, 24, "hour")),                        # ModelScope Magicube
    _cfg(_limits(20), _limits(20, 24, "hour")),            # SambaNova free tier
    _cfg(_limits(0), _limits(-3), {"max_requests": "x"}, "not-a-dict", _limits(7)),
    {"limits": "not-a-list"},
    {"limits": [{"max_requests": 9, "period_amount": 0, "period_unit": "minute"}]},
    {"limits": [{"max_requests": 9, "period_unit": "bogus"}]},
])
def test_limit_conversion_matches_runtime_config(config):
    """admin_ui mirror must produce the exact (rps, burst) tuples the runtime
    limiter (services/rate_limiter.throttle(limit=...)) receives from config.py."""
    runtime = rate_limits_to_list((config or {}).get("limits")) or []
    assert em.limits_to_tuples(config) == runtime


# ─── Health probes ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@respx.mock
async def test_probe_health_openai_ok():
    respx.get("https://provider.test/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "m1"}, {"id": "m2"}]}))
    r = await em.probe_health(_conn(), "key")
    assert r["ok"] and r["status_code"] == 200
    assert r["model_count"] == 2
    assert r["error_class"] == "ok"
    assert r["latency_ms"] >= 0


@pytest.mark.asyncio
@respx.mock
async def test_probe_health_ollama_uses_api_tags():
    route = respx.get("https://provider.test/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": "llama3"}]}))
    r = await em.probe_health(_conn("ollama"), "key")
    assert route.called and r["ok"] and r["model_count"] == 1


@pytest.mark.asyncio
@respx.mock
async def test_probe_health_anthropic_url_and_headers():
    route = respx.get("https://provider.test/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "claude"}]}))
    r = await em.probe_health(_conn("anthropic"), "sk-ant-test")
    assert route.called and r["ok"]
    req = route.calls[0].request
    assert req.headers["x-api-key"] == "sk-ant-test"
    assert req.headers["anthropic-version"] == "2023-06-01"


@pytest.mark.asyncio
@respx.mock
async def test_probe_health_auth_failure():
    respx.get("https://provider.test/v1/models").mock(
        return_value=httpx.Response(401, text="invalid key"))
    r = await em.probe_health(_conn(), "key")
    assert not r["ok"] and r["error_class"] == "auth"


@pytest.mark.asyncio
@respx.mock
async def test_probe_health_timeout_classified():
    respx.get("https://provider.test/v1/models").mock(
        side_effect=httpx.ReadTimeout("timed out"))
    r = await em.probe_health(_conn(), "key")
    assert not r["ok"] and r["error_class"] == "timeout"
    assert r["status_code"] is None


# ─── Prompt probes ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_streaming_with_usage():
    clock = FakeClock()
    body = _sse_openai(["O", "K"], usage={"completion_tokens": 2})

    def respond(request):
        clock.t += 0.4  # generation window between first and last token
        return httpx.Response(200, text=body)

    respx.post("https://provider.test/v1/chat/completions").mock(side_effect=respond)
    r = await em.probe_prompt(_conn(), "key", "m1", clock=clock)
    assert r["ok"] and r["status_code"] == 200
    assert r["completion_tokens"] == 2 and r["token_source"] == "usage"
    assert r["ttft_ms"] is not None and r["ttft_ms"] >= 0
    assert r["tokens_per_s"] and r["tokens_per_s"] > 0
    assert r["latency_ms"] >= r["ttft_ms"]


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_streaming_without_usage_estimates():
    respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=_sse_openai(["O", "K", "!"])))
    r = await em.probe_prompt(_conn(), "key", "m1")
    assert r["ok"]
    assert r["completion_tokens"] == 3 and r["token_source"] == "estimated"


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_anthropic_streaming():
    route = respx.post("https://provider.test/v1/messages").mock(
        return_value=httpx.Response(200, text=_sse_anthropic(["OK"], output_tokens=1)))
    r = await em.probe_prompt(_conn("anthropic"), "sk-ant-x", "claude")
    assert route.called and r["ok"]
    assert r["completion_tokens"] == 1 and r["token_source"] == "usage"
    payload = json.loads(route.calls[0].request.content)
    assert "stream_options" not in payload  # Anthropic has no stream_options


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_429_classified():
    respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(429, text="slow down"))
    r = await em.probe_prompt(_conn(), "key", "m1")
    assert not r["ok"] and r["error_class"] == "rate_limited"


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_timeout_classified():
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=httpx.ReadTimeout("timed out"))
    r = await em.probe_prompt(_conn(), "key", "m1")
    assert not r["ok"] and r["error_class"] == "timeout"


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_retries_without_stream_options():
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(400, text="stream_options is not supported"),
            httpx.Response(200, text=_sse_openai(["OK"], usage={"completion_tokens": 1})),
        ])
    r = await em.probe_prompt(_conn(), "key", "m1")
    assert r["ok"] and route.call_count == 2
    second_payload = json.loads(route.calls[1].request.content)
    assert "stream_options" not in second_payload


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_falls_back_to_non_streaming():
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(400, text="streaming is not supported for this model"),
            httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}],
                                      "usage": {"completion_tokens": 1}}),
        ])
    r = await em.probe_prompt(_conn(), "key", "m1")
    assert r["ok"] and route.call_count == 2
    second_payload = json.loads(route.calls[1].request.content)
    assert second_payload["stream"] is False
    assert r["completion_tokens"] == 1 and r["token_source"] == "usage"


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_redacts_key_from_errors():
    key = "sk-super-secret-key-abcdef"
    respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(401, text=f"bad key {key}"))
    r = await em.probe_prompt(_conn(), key, "m1")
    assert key not in r["error"] and "***" in r["error"]


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_sends_mini_prompt():
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=_sse_openai(["OK"])))
    await em.probe_prompt(_conn(), "key", "m1")
    payload = json.loads(route.calls[0].request.content)
    assert payload["messages"][0]["content"] == em.PROBE_PROMPT
    assert payload["max_tokens"] == em.PROBE_MAX_TOKENS
    assert payload["model"] == "m1"


def test_compute_throughput_single_token_uses_total_window():
    # One token → no measurable generation window; must not divide by ~0.
    tps = em._compute_throughput(1, 100.0, 100.0, 99.0, 100.0)
    assert tps == 1.0
    assert em._compute_throughput(0, None, None, 0.0, 1.0) is None


# ─── Rate-limit planning ─────────────────────────────────────────────────────


def test_plan_no_limit():
    assert em.plan_rate_limit_test({})["mode"] == "no_limit"
    assert em.plan_rate_limit_test(None)["mode"] == "no_limit"


def test_plan_daily_only():
    plan = em.plan_rate_limit_test(_cfg(_limits(125, 24, "hour")))
    assert plan["mode"] == "daily_only"


def test_plan_short_limit_burst_feasible():
    plan = em.plan_rate_limit_test(_cfg(_limits(5)))
    assert plan["mode"] == "short_limit"
    assert plan["paced_count"] == 3
    assert plan["paced_interval_s"] == 12.0
    assert plan["burst_n"] == 6 and plan["burst_feasible"]


def test_plan_burst_cap_below_limit():
    plan = em.plan_rate_limit_test(_cfg(_limits(40)), burst_cap=12)
    assert not plan["burst_feasible"]
    assert plan["burst_skipped_reason"] == "cap_below_limit"


def test_plan_daily_quota_protection():
    # SambaNova free tier: 20/min AND 20/24h — a 21-request burst would spend
    # the whole daily quota, so the burst must be refused even with a big cap.
    plan = em.plan_rate_limit_test(_cfg(_limits(20), _limits(20, 24, "hour")), burst_cap=30)
    assert not plan["burst_feasible"]
    assert plan["burst_skipped_reason"] == "daily_quota_protection"
    assert plan["burst_n"] <= 20


def test_plan_openrouter_dual_limit_uses_tightest_short():
    plan = em.plan_rate_limit_test(_cfg(_limits(20), _limits(1000, 24, "hour")), burst_cap=25)
    assert plan["tightest"]["max_requests"] == 20
    assert plan["burst_n"] == 21 and plan["burst_feasible"]


def test_plan_burst_cap_clamped():
    plan = em.plan_rate_limit_test(_cfg(_limits(5)), burst_cap=10_000)
    assert plan["burst_cap"] == em.MAX_BURST_CAP


# ─── Rate-limit execution verdicts ───────────────────────────────────────────


def _rl_responses(paced: int, burst_statuses: list[int]) -> list:
    """Side-effect list: paced 200s followed by the given burst status codes."""
    return [httpx.Response(200, text=_sse_openai(["OK"])) for _ in range(paced)] + [
        httpx.Response(code, text=_sse_openai(["OK"]) if code == 200 else "limit")
        for code in burst_statuses
    ]


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_confirmed():
    # 5/min: 3 paced OK (allowance left: 2) → burst 429 at index 3 == expected.
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=_rl_responses(3, [200, 200, 429, 429, 429, 429]))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_CONFIRMED and r["severity"] == "ok"
    assert r["expected_first_429"] == 3 and r["first_429_index"] == 3
    assert r["timeouts"] == 0
    assert len(r["requests"]) == 9


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_too_loose_burst_429_early():
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=_rl_responses(3, [429, 429, 429, 429, 429, 429]))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_TOO_LOOSE and r["severity"] == "fail"


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_too_loose_paced_429():
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[httpx.Response(200, text=_sse_openai(["OK"])),
                     httpx.Response(429, text="limit")])
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_TOO_LOOSE
    assert len(r["requests"]) == 2  # aborted after first paced 429


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_too_strict_no_429():
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=_rl_responses(3, [200] * 6))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_TOO_STRICT and r["severity"] == "warning"


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_timeouts_verdict():
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[httpx.Response(200, text=_sse_openai(["OK"]))] * 3
                    + [httpx.ReadTimeout("timed out")])
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_TIMEOUTS and r["severity"] == "fail"
    assert r["timeouts"] == 1


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_pace_ok_when_burst_not_feasible():
    clock = FakeClock()
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=_rl_responses(3, []))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(40)),
                                     burst_cap=12, sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_PACE_OK
    assert r["burst_skipped_reason"] == "cap_below_limit"
    assert route.call_count == 3


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_unusable_endpoint_is_inconclusive_not_too_strict():
    # Every paced request fails auth → endpoint unusable; must not spend burst
    # quota and must not misreport the limit as "too strict".
    clock = FakeClock()
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(401, text="bad key"))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_INCONCLUSIVE
    assert route.call_count == 3  # paced only, no burst


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_burst_all_errors_is_inconclusive():
    # Paced succeeds but every burst request 500s (no 429, no success) → the
    # limit cannot be judged; inconclusive rather than "too strict".
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=_rl_responses(3, [500] * 6))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["verdict"] == em.VERDICT_INCONCLUSIVE


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_daily_only_single_sanity_request():
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=_sse_openai(["OK"])))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(125, 24, "hour")))
    assert r["verdict"] == em.VERDICT_DAILY_ONLY
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_no_config_makes_no_requests():
    r = await em.run_rate_limit_test(_conn(), "key", "m1", {})
    assert r["verdict"] == em.VERDICT_NO_LIMIT
    assert len(respx.calls) == 0


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_allowance_accounts_for_failed_paced_requests():
    # 5/min: paced = OK, 500, OK → only 2 successful paced requests count
    # against the window → allowance 3 → expected 429 at burst index 4.
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(200, text=_sse_openai(["OK"])),
            httpx.Response(500, text="boom"),
            httpx.Response(200, text=_sse_openai(["OK"])),
        ] + _rl_responses(0, [200, 200, 200, 429, 429, 429]))
    r = await em.run_rate_limit_test(_conn(), "key", "m1", _cfg(_limits(5)),
                                     sleep=clock.sleep, clock=clock)
    assert r["expected_first_429"] == 4
    assert r["verdict"] == em.VERDICT_CONFIRMED


@pytest.mark.asyncio
@respx.mock
async def test_rate_limit_never_exceeds_daily_quota():
    # 20/min + 20/24h with a large cap: total requests must stay ≤ 20.
    clock = FakeClock()
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=_rl_responses(20, []))
    r = await em.run_rate_limit_test(_conn(), "key", "m1",
                                     _cfg(_limits(20), _limits(20, 24, "hour")),
                                     burst_cap=60, sleep=clock.sleep, clock=clock)
    assert route.call_count <= 20
    assert r["verdict"] == em.VERDICT_PACE_OK


# ─── Free-model sweep ────────────────────────────────────────────────────────


@pytest.mark.asyncio
@respx.mock
async def test_sweep_mixed_results_summary():
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(200, text=_sse_openai(["OK"], usage={"completion_tokens": 1})),
            httpx.Response(429, text="limit"),
            httpx.ReadTimeout("timed out"),
        ])
    r = await em.run_free_model_sweep(_conn(), "key", ["m1", "m2", "m3"], concurrency=1)
    assert r["total"] == 3 and r["ok"] == 1 and r["failed"] == 2
    assert r["avg_latency_ms"] is not None
    assert [x["model_id"] for x in r["results"]] == ["m1", "m2", "m3"]
    assert r["results"][1]["error_class"] == "rate_limited"
    assert r["results"][2]["error_class"] == "timeout"


@pytest.mark.asyncio
@respx.mock
async def test_sweep_deadline_skips_remaining_models():
    class JumpClock(FakeClock):
        def __call__(self):
            self.t += 1000  # every read jumps past the deadline
            return self.t

    r = await em.run_free_model_sweep(_conn(), "key", ["m1", "m2"],
                                    deadline_s=10, clock=JumpClock())
    assert all(x["error_class"] == "skipped_deadline" for x in r["results"])
    assert r["ok"] == 0
    assert len(respx.calls) == 0  # no provider request may fire past the deadline


@pytest.mark.asyncio
async def test_pacer_enforces_configured_limit():
    # 5/min, burst 5 → the 6th acquire must wait ~12s for a refill.
    clock = FakeClock()
    pacer = em._Pacer([(5 / 60, 5.0)], clock)
    for _ in range(5):
        await pacer.acquire(clock.sleep)
    assert clock.t == 1000.0  # burst consumed instantly
    await pacer.acquire(clock.sleep)
    assert clock.t - 1000.0 >= 11.9


@pytest.mark.asyncio
@respx.mock
async def test_sweep_paces_against_configured_limit():
    # 1/min, burst 1 → 3 models must be spaced ~60s apart, not fired at once.
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, text=_sse_openai(["OK"])))
    r = await em.run_free_model_sweep(_conn(), "key", ["m1", "m2", "m3"],
                                      rate_limit_config=_cfg(_limits(1)),
                                      sleep=clock.sleep, clock=clock)
    assert r["ok"] == 3
    assert clock.t - 1000.0 >= 119  # two 60s gaps


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_retry_429_opt_in():
    clock = FakeClock()
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[httpx.Response(429, text="upstream busy"),
                     httpx.Response(200, text=_sse_openai(["OK"]))])
    r = await em.probe_prompt(_conn(), "key", "m1", retry_429=1, sleep=clock.sleep)
    assert r["ok"] and route.call_count == 2
    assert clock.t - 1000.0 >= em.RATE_LIMIT_RETRY_BACKOFF_S


@pytest.mark.asyncio
@respx.mock
async def test_probe_prompt_no_429_retry_by_default():
    route = respx.post("https://provider.test/v1/chat/completions").mock(
        return_value=httpx.Response(429, text="limit"))
    r = await em.probe_prompt(_conn(), "key", "m1")
    assert r["error_class"] == "rate_limited" and route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_sweep_retries_transient_upstream_429():
    clock = FakeClock()
    respx.post("https://provider.test/v1/chat/completions").mock(
        side_effect=[httpx.Response(429, text="temporarily rate-limited upstream"),
                     httpx.Response(200, text=_sse_openai(["OK"]))])
    r = await em.run_free_model_sweep(_conn(), "key", ["m1"],
                                      retry_429=2, sleep=clock.sleep, clock=clock)
    assert r["ok"] == 1 and r["failed"] == 0


@pytest.mark.asyncio
@respx.mock
async def test_sweep_bounded_concurrency():
    active = 0
    max_active = 0

    async def respond(request):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return httpx.Response(200, text=_sse_openai(["OK"]))

    respx.post("https://provider.test/v1/chat/completions").mock(side_effect=respond)
    r = await em.run_free_model_sweep(_conn(), "key", [f"m{i}" for i in range(6)],
                                      concurrency=2)
    assert r["ok"] == 6
    assert max_active <= 2
