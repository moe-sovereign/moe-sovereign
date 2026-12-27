import asyncio

import httpx
import pytest
import respx

from admin_ui import endpoint_monitor as em


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@respx.mock
def test_openrouter_balance_is_credits_minus_usage():
    respx.get("https://openrouter.ai/api/v1/credits").mock(
        return_value=httpx.Response(200, json={"data": {"total_credits": 90, "total_usage": 85.02}}))
    b = run(em.fetch_balance("https://openrouter.ai/api/v1", "k"))
    assert b["ok"] and b["amounts"] == {"USD": 4.98} and not em.balance_is_zero(b) and em.balance_usd(b) == 4.98


@respx.mock
def test_deepseek_and_ollama_zero():
    respx.get("https://api.deepseek.com/user/balance").mock(return_value=httpx.Response(200, json={
        "is_available": False, "balance_infos": [{"currency": "USD", "total_balance": "0.00"}]}))
    respx.get("https://ollama.com/api/balance").mock(return_value=httpx.Response(200, json={
        "included": {"balance_usd": 0, "allowance_usd": 0}, "purchased": {"balance_usd": 0}}))
    assert em.balance_is_zero(run(em.fetch_balance("https://api.deepseek.com/v1", "k")))
    assert em.balance_is_zero(run(em.fetch_balance("https://ollama.com/v1", "k")))


def test_zero_means_exactly_zero():
    ok = lambda **a: {"supported": True, "ok": True, "amounts": a}
    assert em.balance_is_zero(ok(USD=0.0)) and em.balance_is_zero(ok(USD=0.0, CNY=0.0))
    assert not em.balance_is_zero(ok(USD=-0.01))            # debt: a call could be billed
    assert not em.balance_is_zero(ok(USD=0.0, CNY=1.0))     # money in another currency
    assert not em.balance_is_zero(ok(USD=0.01))
    assert not em.balance_is_zero({"supported": True, "ok": False, "error": "HTTP 500"})
    assert not em.balance_is_zero({"supported": False}) and not em.balance_is_zero(None)


@respx.mock
def test_failures_are_not_zero_and_never_carry_the_key():
    respx.get("https://openrouter.ai/api/v1/credits").mock(return_value=httpx.Response(401, json={"error": "bad"}))
    b = run(em.fetch_balance("https://openrouter.ai/api/v1", "SECRET-KEY-VALUE"))
    assert not b["ok"] and not em.balance_is_zero(b) and "SECRET" not in str(b)
    respx.get("https://api.deepseek.com/user/balance").mock(side_effect=httpx.ConnectError("boom"))
    assert not em.balance_is_zero(run(em.fetch_balance("https://api.deepseek.com/v1", "k")))


def test_plan_without_money_balance_and_unknown_providers():
    with respx.mock:
        respx.get("https://ollama.com/api/balance").mock(return_value=httpx.Response(200, json={
            "included": {"session": {"remaining_percent": 75}}}))
        b = run(em.fetch_balance("https://ollama.com/v1", "k"))
    assert not b["ok"] and not em.balance_is_zero(b)
    assert run(em.fetch_balance("https://api.mistral.ai/v1", "k")) == {"supported": False}
    assert em.balance_supported("https://openrouter.ai/api/v1") and not em.balance_supported("https://x.example/v1")
