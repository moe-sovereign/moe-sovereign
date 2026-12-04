"""Operator-pinned planner/judge selection in the dynamic router.

Regression (2026-12-04): PLANNER_MODEL/JUDGE_MODEL were matched by base name
only and PLANNER_ENDPOINT/JUDGE_ENDPOINT were ignored. With N04-RTX down,
moe-auto's planner and judge (qwen3.6:35b) silently landed on a Tesla M10
node and a moderate prompt sat in planning for >4.5 minutes. Cached dynamic
templates also kept their compile-time node forever.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

import services.dynamic_router as dr

_SERVERS = [{"name": "N04-RTX"}, {"name": "N04-TM10-01"}, {"name": "N11-TM10"}, {"name": "CLOUD"}]


def _m(name, endpoint, warmed=False, local=True):
    return {"model_id": f"{name}@{endpoint}", "model_name": name, "endpoint": endpoint,
            "is_warmed": warmed, "is_local": local}


@pytest.fixture(autouse=True)
def _servers(monkeypatch):
    monkeypatch.setattr(dr, "INFERENCE_SERVERS_LIST", _SERVERS)


def test_preferred_endpoint_wins_over_discovery_order_and_warm_state():
    choices = [_m("qwen3.6:35b", "N04-TM10-01", warmed=True), _m("qwen3.6:35b", "N04-RTX")]
    pick = dr._select_pinned_model(choices, "qwen3.6:35b", "N04-RTX", "planner")
    assert pick["endpoint"] == "N04-RTX"


def test_exact_tag_is_required():
    choices = [_m("qwen3.6:7b", "N04-RTX"), _m("qwen3.6:35b", "N11-TM10")]
    pick = dr._select_pinned_model(choices, "qwen3.6:35b", "N04-RTX", "planner")
    assert pick["model_id"] == "qwen3.6:35b@N11-TM10"
    assert dr._select_pinned_model([_m("qwen3.6:7b", "N04-RTX")], "qwen3.6:35b", "N04-RTX", "p") is None


def test_untagged_pin_matches_latest():
    pick = dr._select_pinned_model([_m("mymodel:latest", "N04-RTX")], "mymodel", "", "planner")
    assert pick["model_id"] == "mymodel:latest@N04-RTX"


def test_fallback_prefers_warmed_then_server_order(caplog):
    cold_first = [_m("qwen3.6:35b", "N04-TM10-01"), _m("qwen3.6:35b", "N11-TM10", warmed=True)]
    with caplog.at_level("WARNING", logger="MOE-SOVEREIGN"):
        pick = dr._select_pinned_model(cold_first, "qwen3.6:35b", "N04-RTX", "planner")
    assert pick["endpoint"] == "N11-TM10"
    assert "not available on preferred endpoint N04-RTX" in caplog.text

    all_cold = [_m("qwen3.6:35b", "N11-TM10"), _m("qwen3.6:35b", "N04-TM10-01")]
    assert dr._select_pinned_model(all_cold, "qwen3.6:35b", "N04-RTX", "p")["endpoint"] == "N04-TM10-01"


def test_selection_never_widens_the_given_scope():
    # Caller filtered for local_only: the non-local preferred endpoint is absent.
    local_choices = [m for m in (_m("qwen3.6:35b", "CLOUD", local=False),
                                 _m("qwen3.6:35b", "N11-TM10")) if m["is_local"]]
    pick = dr._select_pinned_model(local_choices, "qwen3.6:35b", "CLOUD", "planner")
    assert pick["endpoint"] == "N11-TM10"


@pytest.mark.asyncio
async def test_cached_template_is_repinned_to_preferred_endpoint(monkeypatch):
    monkeypatch.setattr(dr, "_PLANNER_MODEL_ENV", "qwen3.6:35b")
    monkeypatch.setattr(dr, "_PLANNER_ENDPOINT_ENV", "N04-RTX")
    monkeypatch.setattr(dr, "_JUDGE_MODEL_ENV", "qwen3.6:35b")
    monkeypatch.setattr(dr, "_JUDGE_ENDPOINT_ENV", "N04-RTX")
    monkeypatch.setattr(dr, "_get_cluster_state", AsyncMock(return_value=[
        _m("qwen3.6:35b", "N04-TM10-01", warmed=True), _m("qwen3.6:35b", "N04-RTX")]))
    cfg = {"id": "moe-dyn-x", "planner_model": "qwen3.6:35b@N04-TM10-01",
           "judge_model": "qwen3.6:35b@N04-TM10-01"}
    await dr._repin_cached_roles(cfg, local_only=False)
    assert cfg["planner_model"] == "qwen3.6:35b@N04-RTX"
    assert cfg["judge_model"] == "qwen3.6:35b@N04-RTX"


@pytest.mark.asyncio
async def test_cached_template_with_non_pinned_model_is_untouched(monkeypatch):
    monkeypatch.setattr(dr, "_PLANNER_MODEL_ENV", "qwen3.6:35b")
    monkeypatch.setattr(dr, "_PLANNER_ENDPOINT_ENV", "N04-RTX")
    monkeypatch.setattr(dr, "_JUDGE_MODEL_ENV", "")
    monkeypatch.setattr(dr, "_get_cluster_state", AsyncMock(return_value=[_m("qwen3.6:35b", "N04-RTX")]))
    cfg = {"planner_model": "olmo-planner:Q4@N02-M60-01", "judge_model": "judge:27b@N04-TM10-01"}
    await dr._repin_cached_roles(cfg, local_only=False)
    assert cfg == {"planner_model": "olmo-planner:Q4@N02-M60-01", "judge_model": "judge:27b@N04-TM10-01"}


@pytest.mark.asyncio
async def test_cached_repin_respects_local_only_and_survives_discovery_errors(monkeypatch):
    monkeypatch.setattr(dr, "_PLANNER_MODEL_ENV", "qwen3.6:35b")
    monkeypatch.setattr(dr, "_PLANNER_ENDPOINT_ENV", "CLOUD")
    monkeypatch.setattr(dr, "_JUDGE_MODEL_ENV", "")
    monkeypatch.setattr(dr, "_get_cluster_state", AsyncMock(return_value=[
        _m("qwen3.6:35b", "CLOUD", local=False), _m("qwen3.6:35b", "N11-TM10")]))
    cfg = {"planner_model": "qwen3.6:35b@N11-TM10", "judge_model": ""}
    await dr._repin_cached_roles(cfg, local_only=True)
    assert cfg["planner_model"] == "qwen3.6:35b@N11-TM10"

    monkeypatch.setattr(dr, "_get_cluster_state", AsyncMock(side_effect=RuntimeError("down")))
    await dr._repin_cached_roles(cfg, local_only=False)  # must not raise
    assert cfg["planner_model"] == "qwen3.6:35b@N11-TM10"


@pytest.mark.asyncio
async def test_compiled_template_uses_preferred_endpoint(monkeypatch):
    """Production entry point: get_dynamic_template with the incident's topology."""
    monkeypatch.setattr(dr, "_PLANNER_MODEL_ENV", "qwen3.6:35b")
    monkeypatch.setattr(dr, "_PLANNER_ENDPOINT_ENV", "N04-RTX")
    monkeypatch.setattr(dr, "_JUDGE_MODEL_ENV", "qwen3.6:35b")
    monkeypatch.setattr(dr, "_JUDGE_ENDPOINT_ENV", "N04-RTX")
    session = MagicMock()
    experts = np.zeros((1, 14), dtype=np.float32)
    experts[0, 4] = 2.0
    complexity = np.zeros((1, 4), dtype=np.float32)
    complexity[0, 1] = 5.0
    gates = np.zeros((1, 2), dtype=np.float32)
    session.run.return_value = [experts, complexity, gates]
    # Discovery order puts the slow, warmed M10 node first — the incident shape.
    models = [_m("qwen3.6:35b", "N04-TM10-01", warmed=True), _m("qwen3.6:35b", "N04-RTX")]
    with patch.object(dr, "_onnx_session", session), \
         patch.object(dr, "_embedding_function", MagicMock(return_value=[[0.0] * 384])), \
         patch.object(dr, "_match_existing_template", AsyncMock(return_value=(None, None))), \
         patch.object(dr, "_get_cluster_state", AsyncMock(return_value=models)), \
         patch.object(dr, "_save_template_to_db_and_cache", AsyncMock(return_value="moe-dyn-t")), \
         patch.object(dr, "_get_pool", MagicMock()) as pool:
        conn = AsyncMock()
        conn.cursor = MagicMock()
        cur = AsyncMock()
        cur.fetchall.return_value = [("qwen3.6:35b@N04-RTX", 32768, "{}"),
                                     ("qwen3.6:35b@N04-TM10-01", 32768, "{}")]
        conn.cursor.return_value.__aenter__.return_value = cur
        pool.return_value.connection.return_value.__aenter__.return_value = conn
        tmpl = await dr.get_dynamic_template("Please assist with my request.", local_only=True)
    assert tmpl["planner_model"] == "qwen3.6:35b@N04-RTX"
    assert tmpl["judge_model"] == "qwen3.6:35b@N04-RTX"
