import asyncio
import json

import pytest
from services import free_policy as fp_
from services.pipeline import rotor


def _entry(mid, tags=("free",), ctx=None, **extra):
    return {"id": mid, "tags": list(tags), "context_window": ctx, **extra}


CONNS = {
    "nv": {"api_type": "openai", "url": "https://nv.example/v1", "api_key": "k1", "models_cache": [
        _entry("meta/llama-3.3-70b-instruct", ctx=131072, tags=["free", "agentic"]),
        _entry("nvidia/nemotron-3.5-lightning-30b-a3b"),
        _entry("paid-model-1", tags=[]),
        {"id": "gone", "tags": ["free"], "probe_last": {"ok": False, "error_class": "not_found"}},
        _entry("nvidia/llama-3.1-nemotron-safety-guard-8b-v3"),
        _entry("nvidia/nv-embedqa-1b-v2"),
    ]},
    "or": {"api_type": "openai", "url": "https://or.example/v1", "api_key": "k2", "models_cache": [
        _entry("meta-llama/llama-3.3-70b-instruct:free", ctx=65536),
        _entry("nvidia/nemotron-3.5-lightning-30b-a3b:free"),
        _entry("qwen/qwen3-8b:free"),
    ]},
    "sub": {"api_type": "mcp", "url": "http://bridge", "models_cache": [_entry("gpt-x")]},
    "ant": {"api_type": "anthropic", "url": "https://a.example", "models_cache": [_entry("claude-x")]},
}
CTX = {"user_id": "u1", "user_connections_json": json.dumps(CONNS)}


class _Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class JSONResponse:                     # stands in for starlette's, which the test config stubs out
    def __init__(self, content, status_code=200, headers=None):
        self.body = json.dumps(content).encode()
        self.status_code = status_code
        self.headers = _Headers(headers or {})


@pytest.fixture(autouse=True)
def _fake_response(monkeypatch):
    monkeypatch.setattr(rotor, "JSONResponse", JSONResponse)


def run(coro):
    return asyncio.run(coro)


# ── free_only policy ─────────────────────────────────────────────────────────────

def test_resolve_free_only(monkeypatch):
    monkeypatch.delenv("FREE_ONLY_COMPLIANCE", raising=False)
    assert fp_.resolve_free_only({}, {"free_only": "1"}) is True
    assert fp_.resolve_free_only({}, {"free_only": "0"}) is False
    monkeypatch.setenv("FREE_ONLY_COMPLIANCE", "true")
    assert fp_.resolve_free_only({}, {}) is True


def test_connection_model_is_free_uses_only_the_flag():
    assert fp_.connection_model_is_free(CONNS, "nv", "meta/llama-3.3-70b-instruct@nv")
    assert not fp_.connection_model_is_free(CONNS, "nv", "paid-model-1")
    assert not fp_.connection_model_is_free(CONNS, "sub", "gpt-x")          # subscription models are never free
    assert not fp_.connection_model_is_free(CONNS, "nope", "x")


def test_endpoint_and_template_rules():
    local = lambda url: url.startswith("http://10.")
    urls = {"HOSTA": "http://10.0.0.5:11434", "CLOUD": "https://cloud.example"}
    assert fp_.endpoint_is_free("m", "HOSTA", CONNS, urls, local)
    assert not fp_.endpoint_is_free("m", "CLOUD", CONNS, urls, local)
    assert not fp_.endpoint_is_free("m", "unknown", CONNS, urls, local)
    cfg = {"planner_model": "x@HOSTA", "judge_model": "paid-model-1@nv",
           "experts": {"general": [{"model": "qwen/qwen3-8b:free@or"}, {"model": "y@CLOUD"}]}}
    assert sorted(fp_.template_refs(cfg)) == ["paid-model-1@nv", "qwen/qwen3-8b:free@or", "x@HOSTA", "y@CLOUD"]
    assert fp_.template_violations(cfg, CONNS, urls, local) == ["paid-model-1@nv", "y@CLOUD"]


def test_filter_connections_free_for_the_router():
    out = fp_.filter_connections_free(CONNS)
    assert set(out) == {"nv", "or", "ant"} and "sub" not in out          # subscription (MCP) connections removed
    assert [e["id"] for e in out["nv"]["models_cache"]][:3] == ["meta/llama-3.3-70b-instruct", "nvidia/nemotron-3.5-lightning-30b-a3b", "gone"]


# ── rotor pool ───────────────────────────────────────────────────────────────────

def test_pool_only_free_chat_models_and_skips_unreachable_ones():
    pool = rotor.build_pool(CTX)
    ids = sorted(c.key for c in pool)
    assert "nv|paid-model-1" not in ids and "nv|gone" not in ids          # not free / probe: no such model
    assert not any("guard" in k or "embed" in k for k in ids)             # not chat models
    assert not any(k.startswith(("sub|", "ant|")) for k in ids)           # MCP and Messages-only connections
    assert len(pool) == 5
    assert rotor.build_pool(CTX, egress_ok=lambda ep: ep["node"] == "or") and \
        {c.conn for c in rotor.build_pool(CTX, egress_ok=lambda ep: ep["node"] == "or")} == {"or"}


def test_same_model_pool_matches_across_spellings():
    pool = rotor.build_pool(CTX)
    for spelling in ("llama-3.3-70b-instruct", "meta-llama/Llama-3.3-70B-Instruct", "llama3.3:70b"):
        same = rotor.same_model_pool(pool, spelling)
        assert sorted(c.conn for c in same) == ["nv", "or"], spelling
    assert rotor.same_model_pool(pool, "qwen/qwen3-8b") and len(rotor.same_model_pool(pool, "qwen3-8b")) == 1
    assert rotor.same_model_pool(pool, "llama-3.3-8b-instruct") == []


def test_groups_lists_models_offered_by_two_connections():
    g = rotor.groups(rotor.build_pool(CTX))
    assert len(g) == 2 and all(conns == ["nv", "or"] for _, conns in g)


def test_parse_request():
    assert rotor.parse_request("moe-rotor") == ("diverse", "")
    assert rotor.parse_request("llama-3.3-70b@rotor") == ("same", "llama-3.3-70b")
    assert rotor.parse_request("llama-3.3-70b@nv") is None and rotor.parse_request("@rotor") is None


# ── pick: rotation, cooldown, capabilities ─────────────────────────────────────────

def test_pick_rotates_least_recently_used():
    st = rotor.RotorState()
    pool = rotor.build_pool(CTX)

    async def go():
        seen = []
        for _ in range(len(pool)):
            c = await rotor.pick(pool, "u1", {}, set(), st)
            await st.touch("u1", c)
            seen.append(c.key)
            await asyncio.sleep(0.002)
        return seen
    seen = run(go())
    assert sorted(seen) == sorted(c.key for c in pool)                   # every free model used once before any repeats


def test_pick_skips_cooling_and_honours_needs():
    st = rotor.RotorState()
    pool = rotor.build_pool(CTX)
    agentic = next(c for c in pool if "agentic" in c.tags)

    async def go():
        a = await rotor.pick(pool, "u1", {"tools": True}, set(), st)      # prefers the agentic-tagged model
        await st.cool("u1", agentic, 60)
        b = await rotor.pick(pool, "u1", {"tools": True}, set(), st)      # agentic one cools: others still serve
        for c in pool:
            await st.cool("u1", c, 60)
        return a, b, await rotor.pick(pool, "u1", {}, set(), st), await rotor.soonest_ready(pool, "u1", st)
    a, b, none, wait = run(go())
    assert a.key == agentic.key and b.key != agentic.key and none is None and 55 <= wait <= 61


def test_pick_prefers_models_whose_context_fits():
    st = rotor.RotorState()
    pool = rotor.build_pool(CTX)
    chosen = run(rotor.pick(pool, "u1", {"tokens": 100000}, set(), st))
    assert chosen.fp.context is None or chosen.fp.context >= 110000


# ── dispatch: failover ───────────────────────────────────────────────────────────

def _fail(status, upstream=None, retry_after=None):
    body = {"error": {"code": "x", **({"upstream_status": upstream} if upstream else {})}}
    return JSONResponse(body, status_code=status, headers={"Retry-After": str(retry_after)} if retry_after else {})


def _dispatch(outcomes, mode="diverse", base="", ctx=CTX):
    calls = []

    async def forward(req, body, endpoint, user_ctx, perms, chat_id, session_id):
        calls.append(endpoint["node"] + "|" + endpoint["model"])
        out = outcomes.pop(0)
        return out if not callable(out) else out()

    st = rotor.RotorState()
    res = run(rotor.dispatch(None, {"messages": []}, ctx, {}, "c1", None, mode, base, forward=forward, state=st))
    return res, calls, st


def ok():
    return JSONResponse({"ok": True})


def test_dispatch_fails_over_after_rate_limit_and_cools_the_model():
    res, calls, st = _dispatch([_fail(429, 429, 120), ok()])
    assert res.status_code == 200 and len(calls) == 2 and calls[0] != calls[1]
    assert res.headers["X-MoE-Rotor-Attempts"] == "2" and res.headers["X-MoE-Rotor-Mode"] == "diverse"
    first = next(c for c in rotor.build_pool(CTX) if c.key == calls[0])
    assert 110 <= run(st.cooling_until("u1", first)) - __import__("time").time() <= 121     # Retry-After honoured


def test_dispatch_cooldowns_by_cause():
    for status, upstream, minimum in ((404, 404, 3000), (502, 402, 80000), (502, 401, 3000), (504, None, 200)):
        res, calls, st = _dispatch([_fail(status, upstream), ok()])
        first = next(c for c in rotor.build_pool(CTX) if c.key == calls[0])
        left = run(st.cooling_until("u1", first)) - __import__("time").time()
        assert left > minimum, (status, upstream, left)


def test_dispatch_same_model_only_uses_matching_providers():
    res, calls, _ = _dispatch([_fail(429, 429), ok()], mode="same", base="llama-3.3-70b-instruct")
    assert res.status_code == 200 and sorted(calls) == ["nv|meta/llama-3.3-70b-instruct",
                                                          "or|meta-llama/llama-3.3-70b-instruct:free"]


def test_dispatch_when_everything_refuses():
    res, calls, _ = _dispatch([_fail(429, 429, 30)] * 4)
    assert res.status_code == 429 and json.loads(res.body)["error"]["code"] == "rotor_all_cooling"
    assert int(res.headers["Retry-After"]) >= 1 and len(calls) == 4


def test_dispatch_without_free_models_explains_what_to_do():
    ctx = {"user_id": "u1", "user_connections_json": json.dumps({"nv": {**CONNS["nv"], "models_cache": [_entry("x", tags=[])]}})}
    res, calls, _ = _dispatch([], ctx=ctx)
    assert res.status_code == 404 and json.loads(res.body)["error"]["code"] == "rotor_no_free_models" and not calls


def test_dynamic_router_pool_under_free_only():
    from services.dynamic_router import _free_only_pool
    models = [
        {"model_id": "a@HOST", "endpoint": "HOST", "is_local": True},
        {"model_id": "b@CLOUD", "endpoint": "CLOUD", "is_local": False},        # admin cloud endpoint: paid
        {"model_id": "c@nv", "endpoint": "nv", "is_local": False},               # owner's connection (already free-filtered)
    ]
    assert [m["model_id"] for m in _free_only_pool(models, {"nv": {}})] == ["a@HOST", "c@nv"]
    assert [m["model_id"] for m in _free_only_pool(models, None)] == ["a@HOST"]


def test_payment_refusal_is_reported_for_the_daily_list_update():
    res, calls, st = _dispatch([_fail(502, 402), ok()])
    first = calls[0]
    conn, model = first.split("|", 1)
    stored = [k for k in st._mem if k.startswith("moe:rotor:paid:u1:")]
    assert stored == [f"moe:rotor:paid:u1:{first}"], stored


def test_a_model_that_is_not_a_chat_model_is_not_asked_again_today():
    msg = JSONResponse({"error": {"code": "x", "message": "clef:27b is a decision model and only supports /v1/systemone"}},
                       status_code=400)
    res, calls, st = _dispatch([msg, ok()])
    first = next(c for c in rotor.build_pool(CTX) if c.key == calls[0])
    assert run(st.cooling_until("u1", first)) - __import__("time").time() > 80000
    assert not [k for k in st._mem if k.startswith("moe:rotor:paid:")]          # not a payment matter


def test_pool_skips_models_the_last_check_found_unusable():
    ctx = json.loads(json.dumps(CTX))
    conns = json.loads(ctx["user_connections_json"])
    first = next(iter(conns.values()))
    entry = first["models_cache"][0]
    entry["tags"] = list(entry.get("tags") or []) + ["free"]
    entry["probe_last"] = {"ok": False, "error_class": "bad_request"}
    ctx["user_connections_json"] = json.dumps(conns)
    assert all(c.entry is not entry and c.model != entry["id"].rsplit("@", 1)[0] for c in rotor.build_pool(ctx))
