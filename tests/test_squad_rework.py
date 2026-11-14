import json

import httpx
import pytest

import services.squad.rework as rework_module
from services.squad.contracts import SquadTaskSpec
from services.squad.rework import build_rework_task_text, rework_worker, warm_context

BASE = "http://192.168.155.222:11436"


def _spec() -> SquadTaskSpec:
    return SquadTaskSpec(id="a", task="Explain TCP slow start.", acceptance=["names slow start"])


def _state(**extra):
    base = {
        "squad_pool": ["N02-M60-03"], "squad_ctx": 180224,
        "user_experts": {"general": [{"model": "qwen3.5:9b", "endpoint": "N02-M60-03"}]},
    }
    base.update(extra)
    return base


def _install(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(rework_module.httpx, "AsyncClient", factory)


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    import config

    monkeypatch.setitem(config.URL_MAP, "N02-M60-03", f"{BASE}/v1")
    monkeypatch.setitem(config.TOKEN_MAP, "N02-M60-03", "ollama")


def test_rework_text_has_feedback_and_previous_answer_only_for_a_fix():
    text = build_rework_task_text(_spec(), "[K1] x", "Reviewer: too vague", "old answer")
    assert "[REVIEWER FEEDBACK" in text and "too vague" in text
    assert "[YOUR PREVIOUS ANSWER]\nold answer" in text
    assert "[YOUR PREVIOUS ANSWER]" not in build_rework_task_text(_spec(), "", "f", "")


@pytest.mark.asyncio
async def test_warm_context_reuses_a_larger_loaded_window(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={"models": [{"name": "qwen3.5:9b", "context_length": 262144}]})

    _install(monkeypatch, handler)
    assert await warm_context(BASE, "ollama", "qwen3.5:9b", 180224) == 262144


@pytest.mark.asyncio
async def test_warm_context_requests_the_configured_window_when_smaller_or_other_model(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={"models": [
            {"name": "qwen3.5:9b", "context_length": 172032},
            {"name": "other:7b", "context_length": 999999},
        ]})

    _install(monkeypatch, handler)
    assert await warm_context(BASE, "ollama", "qwen3.5:9b", 180224) == 180224


@pytest.mark.asyncio
async def test_rework_payload_keeps_the_model_loaded_and_reuses_warm_ctx(monkeypatch):
    seen = {}

    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "qwen3.5:9b", "context_length": 180224}]})
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json={
            "message": {"content": "STATUS: done\nRESULT:\nfixed"},
            "prompt_eval_count": 700, "eval_count": 90,
        })

    _install(monkeypatch, handler)
    raw, usage = await rework_worker(_spec(), "[K1] fact", "fix it", "old", _state(), "N02-M60-03")
    payload = seen["payload"]
    assert payload["keep_alive"] == -1
    assert payload["think"] is False
    assert payload["options"]["num_ctx"] == 180224
    assert payload["model"] == "qwen3.5:9b"
    assert "fix it" in payload["messages"][1]["content"]
    assert raw.startswith("[qwen3.5:9b / general]:")
    assert usage == {"prompt_tokens": 700, "completion_tokens": 90}


@pytest.mark.asyncio
async def test_http_failure_returns_no_answer_and_releases_the_slot(monkeypatch):
    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(500, json={"error": "boom"})

    _install(monkeypatch, handler)
    raw, usage = await rework_worker(_spec(), "", "f", "", _state())
    assert raw is None and usage == {}
    from services.squad.slots import get_pool

    assert get_pool(["N02-M60-03"]).free_count == 1


@pytest.mark.asyncio
async def test_non_local_endpoint_is_refused_when_local_only(monkeypatch):
    import config
    from services.sovereignty import EgressDenied

    monkeypatch.setitem(config.URL_MAP, "N02-M60-03", "https://api.openai.com/v1")
    with pytest.raises(EgressDenied):
        await rework_worker(_spec(), "", "f", "", _state(local_only_routing=True))


@pytest.mark.asyncio
async def test_missing_model_or_pool_means_no_rework():
    assert await rework_worker(_spec(), "", "f", "", {"squad_pool": ["x"], "user_experts": {}}) == (None, {})
    assert await rework_worker(_spec(), "", "f", "", {"user_experts": {"general": [{"model": "m"}]}}) == (None, {})


@pytest.mark.asyncio
async def test_correction_round_forbids_blocking_and_puts_feedback_after_the_previous_answer(monkeypatch):
    seen = {}

    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"content": "STATUS: done\nRESULT:\nok"}})

    _install(monkeypatch, handler)
    await rework_worker(_spec(), "[K1] fact", "sentence 5 is off-topic", "old answer", _state())
    system, user = (m["content"] for m in seen["payload"]["messages"])
    assert "CORRECTION ROUND" in system and "'STATUS: blocked' is not allowed" in system
    assert user.index("[YOUR PREVIOUS ANSWER]") < user.index("[REVIEWER FEEDBACK")
    assert user.rstrip().endswith("not the feedback.")
