"""Model groups: derived and custom groups, the owner's edits, routing through ``<slug>@group``, and the listing."""
import asyncio
import json
from pathlib import Path

import pytest

from services import model_groups as mg
from services.pipeline import rotor

ROOT = Path(__file__).resolve().parents[1]


def _e(mid, tags=("free",), ctx=None, **extra):
    return {"id": mid, "tags": list(tags), "context_window": ctx, **extra}


CONNS = {
    "nv": {"api_type": "openai", "url": "https://nv.example/v1", "api_key": "k1", "models_cache": [
        _e("meta/llama-3.3-70b-instruct", ctx=131072, tags=["free", "agentic"]),
        _e("qwen/qwen3-8b"),
        _e("qwen/qwen3-vl-30b", tags=["free", "vision"]),
        _e("paid-coder-70b", tags=["code"]),
        _e("nvidia/nv-embedqa-1b-v2"),                      # not a chat model
    ]},
    "or": {"api_type": "openai", "url": "https://or.example/v1", "api_key": "k2", "models_cache": [
        _e("meta-llama/llama-3.3-70b-instruct:free", ctx=65536),
        _e("qwen/qwen3-8b:free"),
        _e("qwen/qwen3-vl-30b:free", tags=["free", "vision"]),
        _e("solo-model-1b"),
    ]},
    "sub": {"api_type": "mcp", "url": "http://bridge", "models_cache": [_e("gpt-x"), _e("gpt-y")]},
}


def _by_key(groups):
    return {g.auto_key: g for g in groups if g.kind == "auto"}


# ── ids and slugs ────────────────────────────────────────────────────────────────

def test_parse_request_and_model_id():
    assert mg.parse_request("coding@group") == "coding"
    assert mg.parse_request("qwen3@rotor") is None and mg.parse_request("@group") is None
    assert mg.parse_request("plain-model") is None
    assert mg.Group(slug="x", name="X", kind="custom").model_id == "x@group"


@pytest.mark.parametrize("slug,ok", [("coding", True), ("my.group_1-a", True), ("auto-family-x", False),
                                     ("", False), ("Up", False), ("a@b", False), ("-lead", False), ("x" * 64, False)])
def test_custom_slug_rules(slug, ok):
    assert mg.valid_custom_slug(slug) is ok


# ── derived groups ───────────────────────────────────────────────────────────────

def test_chat_members_skip_non_chat_and_non_chat_completions_connections():
    refs = {m.ref for m in mg.chat_members(CONNS)}
    assert "nv|qwen/qwen3-8b" in refs and "or|qwen/qwen3-8b:free" in refs
    assert "nv|nvidia/nv-embedqa-1b-v2" not in refs and not any(r.startswith("sub|") for r in refs)


def test_auto_groups_by_family_capability_size_and_provider():
    groups = _by_key(mg.resolve(CONNS))
    assert {m.ref for m in groups["family:qwen3"].members} == {"nv|qwen/qwen3-8b", "or|qwen/qwen3-8b:free",
                                                               "nv|qwen/qwen3-vl-30b", "or|qwen/qwen3-vl-30b:free"}
    assert {m.ref for m in groups["capability:vision"].members} == {"nv|qwen/qwen3-vl-30b", "or|qwen/qwen3-vl-30b:free"}
    assert "capability:agentic" not in groups                 # one agentic model alone is no group
    assert "provider:nv" in groups and "provider:or" in groups and "provider:sub" not in groups
    assert any(k.startswith("size:") for k in groups)
    assert all(len(g.members) >= mg.MIN_AUTO_MEMBERS for g in groups.values())


def test_vision_is_recognised_from_the_model_name_too():
    conns = {"a": {"api_type": "openai", "models_cache": [_e("qwen/qwen3-vl-30b", tags=[]), _e("google/gemma-3-vl-12b", tags=[])]}}
    assert "capability:vision" in _by_key(mg.resolve(conns))


def test_auto_defaults_are_free_only_and_enabled_with_stable_slugs():
    group = _by_key(mg.resolve(CONNS))["provider:nv"]
    assert group.free_only and group.enabled and not group.edited
    assert group.slug == "auto-provider-nv" and group.model_id == "auto-provider-nv@group"
    assert mg.auto_slug("family:qwen3") == "auto-family-qwen3"


def test_usable_members_follow_free_only():
    group = _by_key(mg.resolve(CONNS))["provider:nv"]
    assert "nv|paid-coder-70b" in {m.ref for m in group.members}
    assert "nv|paid-coder-70b" not in {m.ref for m in group.usable()}
    group.free_only = False
    assert "nv|paid-coder-70b" in {m.ref for m in group.usable()}


# ── the owner's edits ────────────────────────────────────────────────────────────

def _override(key, **config):
    return {"id": "mg-1", "kind": "auto", "auto_key": key, "slug": config.pop("slug", ""),
            "name": config.pop("name", ""), "config": config}


def test_edit_of_an_auto_group_renames_excludes_adds_and_allows_paid():
    base = {m.ref for m in _by_key(mg.resolve(CONNS))["provider:nv"].members}
    row = _override("provider:nv", name="My NV", slug="nv-all", free_only=False,
                    exclude=["nv|qwen/qwen3-8b"], include=["or|solo-model-1b", "ghost|nothing"])
    group = _by_key(mg.resolve(CONNS, [row]))["provider:nv"]
    refs = {m.ref for m in group.members}
    assert group.name == "My NV" and group.slug == "nv-all" and group.edited and not group.free_only
    assert "nv|qwen/qwen3-8b" not in refs and "or|solo-model-1b" in refs and "ghost|nothing" not in refs
    assert refs == (base - {"nv|qwen/qwen3-8b"}) | {"or|solo-model-1b"}


def test_a_disabled_auto_group_is_kept_but_switched_off():
    group = _by_key(mg.resolve(CONNS, [_override("provider:nv", enabled=False)]))["provider:nv"]
    assert group.enabled is False and group.edited


def test_an_edit_survives_while_connections_change_under_it():
    shrunk = {**CONNS, "or": {**CONNS["or"], "models_cache": [_e("qwen/qwen3-8b:free")]}}
    group = _by_key(mg.resolve(shrunk, [_override("provider:nv", exclude=["nv|qwen/qwen3-8b"])]))["provider:nv"]
    assert "nv|qwen/qwen3-8b" not in {m.ref for m in group.members}      # the exclusion still holds
    gone = {"nv": CONNS["nv"]}
    assert "provider:or" not in _by_key(mg.resolve(gone, [_override("provider:or", enabled=False)]))


def test_custom_group_lists_members_and_reports_missing_ones():
    row = {"id": "mg-2", "kind": "custom", "slug": "mine", "name": "Mine",
           "config": {"members": ["nv|qwen/qwen3-8b", "or|qwen/qwen3-8b:free", "nv|vanished"], "free_only": False}}
    group = mg.find(mg.resolve(CONNS, [row]), "mine")
    assert group.kind == "custom" and group.free_only is False and group.edited
    assert [m.ref for m in group.members] == ["nv|qwen/qwen3-8b", "or|qwen/qwen3-8b:free"] and group.missing == ["nv|vanished"]


def test_slugs_stay_unique_first_claim_wins():
    rows = [{"id": "a", "kind": "custom", "slug": "dup", "name": "A", "config": {"members": ["nv|qwen/qwen3-8b"]}},
            {"id": "b", "kind": "custom", "slug": "dup", "name": "B", "config": {"members": ["or|qwen/qwen3-8b:free"]}},
            _override("provider:nv", slug="dup")]
    groups = mg.resolve(CONNS, rows)
    assert [g.slug for g in groups].count("dup") == 1


def test_validate_config():
    cfg = mg.validate_config({"description": "d" * 900, "free_only": False, "enabled": False,
                              "members": ["b|x", "a|y", "a|y"]})
    assert cfg["free_only"] is False and cfg["enabled"] is False and len(cfg["description"]) == 500
    assert cfg["members"] == ["a|y", "b|x"]
    assert mg.validate_config({})["free_only"] is True                      # the safe default
    for bad in ({"members": "x"}, {"members": ["no-separator"]}, {"include": [1]}, {"exclude": ["x|y"] * 3000}):
        with pytest.raises(ValueError):
            mg.validate_config(bad)


# ── routing through <slug>@group ─────────────────────────────────────────────────

class _Headers(dict):
    def get(self, key, default=None):
        return next((v for k, v in self.items() if k.lower() == key.lower()), default)


class JSONResponse:                     # stands in for starlette's, which the test config stubs out
    def __init__(self, content, status_code=200, headers=None):
        self.body = json.dumps(content).encode()
        self.status_code = status_code
        self.headers = _Headers(headers or {})


@pytest.fixture(autouse=True)
def _fake_response(monkeypatch):
    monkeypatch.setattr(rotor, "JSONResponse", JSONResponse)


def _ctx(rows=None, conns=CONNS, **extra):
    return {"user_id": "u1", "user_connections_json": json.dumps(conns),
            "user_model_groups_json": json.dumps(rows or []), **extra}


def _serve(slug, ctx, outcomes=None, perms=None):
    calls, outcomes = [], list(outcomes or [])

    async def forward(req, body, endpoint, user_ctx, permissions, chat_id, session_id):
        calls.append(endpoint["node"] + "|" + endpoint["model"])
        return outcomes.pop(0) if outcomes else JSONResponse({"ok": True})

    res = asyncio.run(rotor.dispatch_group(None, {"messages": []}, ctx, perms or {}, "c1", None, slug,
                                           forward=forward, state=rotor.RotorState()))
    return res, calls


def test_group_request_goes_to_a_member_and_is_labelled():
    res, calls = _serve("auto-provider-nv", _ctx())
    assert res.status_code == 200 and len(calls) == 1 and calls[0].startswith("nv|")
    assert res.headers["X-MoE-Group"] == "auto-provider-nv" and res.headers["X-MoE-Rotor-Mode"] == "group"


def test_free_only_group_never_reaches_a_paid_model():
    seen = set()
    for _ in range(12):                                      # least-recently-used state is fresh each call: sample widely
        _res, calls = _serve("auto-provider-nv", _ctx())
        seen.update(calls)
    assert "nv|paid-coder-70b" not in seen and seen


def test_group_that_allows_paid_models_can_use_them():
    rows = [_override("provider:nv", free_only=False, include=[])]
    pool_refs = {c.key for c in rotor.build_pool(_ctx(rows), free_only=False)}
    assert "nv|paid-coder-70b" in pool_refs
    row = {"id": "c", "kind": "custom", "slug": "only-paid", "name": "P", "config": {"members": ["nv|paid-coder-70b"], "free_only": False}}
    res, calls = _serve("only-paid", _ctx([row]))
    assert res.status_code == 200 and calls == ["nv|paid-coder-70b"]


def test_a_free_only_key_overrides_a_group_that_allows_paid_models():
    row = {"id": "c", "kind": "custom", "slug": "only-paid", "name": "P", "config": {"members": ["nv|paid-coder-70b"], "free_only": False}}
    res, calls = _serve("only-paid", _ctx([row], free_only="1"))
    assert res.status_code == 404 and json.loads(res.body)["error"]["code"] == "group_no_models" and calls == []


def test_group_fails_over_to_the_next_member():
    refused = JSONResponse({"error": {"code": "x", "upstream_status": 429}}, status_code=429)
    res, calls = _serve("auto-provider-nv", _ctx(), [refused])
    assert res.status_code == 200 and len(calls) == 2 and calls[0] != calls[1]


def test_unknown_or_disabled_group_is_a_404():
    res, calls = _serve("does-not-exist", _ctx())
    assert res.status_code == 404 and json.loads(res.body)["error"]["code"] == "group_not_found" and calls == []
    res, calls = _serve("auto-provider-nv", _ctx([_override("provider:nv", enabled=False)]))
    assert res.status_code == 404 and calls == []


def test_rotor_behaviour_is_unchanged_by_the_group_refactor():
    pool = rotor.build_pool(_ctx())
    assert pool and all("free" in c.tags for c in pool)                    # default stays free-only
    assert rotor.is_chat_model("qwen/qwen3-8b") and not rotor.is_chat_model("nv-embedqa-1b-v2")


# ── wiring (the admin app and the chat path cannot be imported in this suite) ─────

def test_chat_path_serves_groups_before_the_rotor():
    src = (ROOT / "services" / "pipeline" / "chat.py").read_text()
    assert src.index("dispatch_group") < src.index("_rotor.dispatch(raw_request")


def test_group_rows_reach_the_orchestrator():
    db = (ROOT / "admin_ui" / "database.py").read_text()
    assert '"user_model_groups_json":  user_model_groups_json' in db and "list_user_model_groups(user_id)" in db
    assert '"user_model_groups_json": "[]"' in (ROOT / "services" / "auth.py").read_text()


def test_every_portal_route_checks_access_and_resyncs():
    app = (ROOT / "admin_ui" / "app.py").read_text()
    for route in ('@app.get("/user/api/model-groups")', '@app.post("/user/api/model-groups")',
                  '@app.put("/user/api/model-groups/{slug}")', '@app.delete("/user/api/model-groups/{slug}")',
                  '@app.get("/user/models"'):
        body = app.split(route)[1].split("\n@app.")[0]
        assert "_require_connections_access(user_id)" in body, route
        if "get(" not in route:
            assert "sync_user_to_redis(user_id)" in body, route
    assert "{% include \"user_models_section.html\" %}" in (ROOT / "admin_ui" / "templates" / "user_portal.html").read_text()


# ── /v1/models listing ───────────────────────────────────────────────────────────

def test_listing_offers_enabled_groups_as_models():
    from routes import models as routes_models
    entries = {e["id"]: e for e in routes_models._group_entries(_ctx(), {}, 1)}
    assert "auto-provider-nv@group" in entries and "auto-provider-or@group" in entries
    entry = entries["auto-provider-nv@group"]
    assert entry["moe"]["source"] == "group" and entry["moe"]["group"] == "auto" and entry["moe"]["free_only"] is True
    assert entry["moe"]["models"] == 3 and entry["moe"]["providers"] == ["nv"]       # only the free members count
    assert "free" in entry["tags"]


def test_listing_hides_disabled_groups_and_groups_without_a_reachable_model():
    from routes import models as routes_models
    ids = {e["id"] for e in routes_models._group_entries(_ctx([_override("provider:nv", enabled=False)]), {}, 1)}
    assert "auto-provider-nv@group" not in ids
    row = {"id": "c", "kind": "custom", "slug": "only-paid", "name": "P", "config": {"members": ["nv|paid-coder-70b"]}}
    assert "only-paid@group" not in {e["id"] for e in routes_models._group_entries(_ctx([row]), {}, 1)}   # free-only, no free member


def test_listing_shows_a_paid_group_only_to_keys_that_may_spend():
    from routes import models as routes_models
    row = {"id": "c", "kind": "custom", "slug": "only-paid", "name": "P", "config": {"members": ["nv|paid-coder-70b"], "free_only": False}}
    entry = next(e for e in routes_models._group_entries(_ctx([row]), {}, 1) if e["id"] == "only-paid@group")
    assert entry["moe"]["free_only"] is False and "free" not in (entry.get("tags") or [])
    assert "only-paid@group" not in {e["id"] for e in routes_models._group_entries(_ctx([row], free_only="1"), {}, 1)}


def test_group_and_rotor_are_reserved_connection_names():
    app = (ROOT / "admin_ui" / "app.py").read_text()
    assert 'name.lower() in ("group", "rotor")' in app


def test_portal_section_renders_with_every_key_translated():
    """The partial parses, and each key it uses exists in all four languages."""
    import re
    import jinja2
    src = (ROOT / "admin_ui" / "templates" / "user_models_section.html").read_text()
    jinja2.Environment().parse(src)
    keys = set(re.findall(r"t\(request, '([a-z_.]+)'\)", src)) | {"portal.sidebar.models"}
    for loc in ("en_EN", "de_DE", "fr_FR", "zh_CN"):
        table = json.loads((ROOT / "admin_ui" / "lang" / f"{loc}.lang").read_text(encoding="utf-8"))
        assert not [k for k in keys if k not in table], loc


def test_listing_for_a_local_only_key_hides_groups_it_cannot_reach(monkeypatch):
    from routes import models as routes_models
    monkeypatch.setattr(routes_models, "egress_allowed", lambda endpoint, local_only: endpoint["url"].startswith("http://10."))
    monkeypatch.setattr("services.sovereignty.resolve_local_only", lambda perms, ctx: True)
    conns = {"lan": {"api_type": "ollama", "url": "http://10.0.0.5:11434", "models_cache": [_e("qwen3:8b"), _e("qwen3:14b")]},
             "cloud": {"api_type": "openai", "url": "https://cloud.example/v1", "models_cache": [_e("qwen3-8b"), _e("qwen3-14b")]}}
    ids = {e["id"] for e in routes_models._group_entries(_ctx(conns=conns), {}, 1)}
    assert "auto-provider-lan@group" in ids and "auto-provider-cloud@group" not in ids
