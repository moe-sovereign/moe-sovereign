import pytest
from unittest.mock import AsyncMock, MagicMock, patch
import json
import numpy as np

from services.dynamic_router import (
    get_complexity,
    get_gates,
    _match_existing_template,
    _score_and_allocate_model,
    get_dynamic_template
)

# Test prompt classifications
def test_heuristic_get_complexity():
    assert get_complexity("What is 2+2? Answer in one word.") == "trivial"
    assert get_complexity("What did I mention earlier about the database port?") == "memory_recall"
    assert get_complexity("Analyze the difference between TCP and UDP protocols step by step.") == "complex"
    assert get_complexity("Write a python class to handle postgres database connections.") == "moderate"

def test_heuristic_get_gates():
    # Trivial / recall has no gates active
    assert get_gates("2+2", "trivial") == (0.0, 0.0)
    assert get_gates("what did I say", "memory_recall") == (0.0, 0.0)
    
    # Complex always has web active
    assert get_gates("analyze papers", "complex") == (1.0, 1.0)
    
    # Moderate only if keywords present
    assert get_gates("standard code support", "moderate") == (0.0, 1.0)
    assert get_gates("what are the latest news today?", "moderate") == (1.0, 1.0)

# Test ChromaDB cache matching
@pytest.mark.asyncio
async def test_match_existing_template():
    mock_coll = MagicMock()
    # Cache hit scenario (distance < 0.18)
    mock_coll.query.return_value = {
        "ids": [["moe-dyn-12345"]],
        "distances": [[0.12]],
        "metadatas": [[{"name": "Dynamic Template 12345"}]]
    }
    
    with patch("services.dynamic_router._template_collection", mock_coll):
        tmpl_id, name = await _match_existing_template("test query")
        assert tmpl_id == "moe-dyn-12345"
        assert name == "Dynamic Template 12345"
        
    # Cache miss scenario (distance >= 0.18)
    mock_coll.query.return_value = {
        "ids": [["moe-dyn-12345"]],
        "distances": [[0.22]],
        "metadatas": [[{"name": "Dynamic Template 12345"}]]
    }
    
    with patch("services.dynamic_router._template_collection", mock_coll):
        tmpl_id, name = await _match_existing_template("test query")
        assert tmpl_id is None
        assert name is None

# Test model scoring and allocation
@pytest.mark.asyncio
async def test_score_and_allocate_model():
    models = [
        {"model_id": "qwen3.6:35b@N04-RTX", "model_name": "qwen3.6:35b", "endpoint": "N04-RTX", "is_warmed": True, "is_local": True},
        {"model_id": "llama3.3:70b@cloud", "model_name": "llama3.3:70b", "endpoint": "cloud", "is_warmed": False, "is_local": False}
    ]
    
    metadata = {
        "qwen3.6:35b@N04-RTX": {"context_window": 32768, "benchmark_scores": {"mmlu": 90.0}},
        "llama3.3:70b@cloud": {"context_window": 131072, "benchmark_scores": {"mmlu": 85.0}}
    }
    
    # 1. Normal mode (allows cloud)
    with patch("services.dynamic_router._get_thompson_score", AsyncMock(return_value=0.5)), \
         patch("random.random", return_value=1.0):
        allocated = await _score_and_allocate_model("general", models, metadata, local_only=False)
        assert len(allocated) == 2
        # RTX is primary since it has warmed and local priority bonuses
        assert allocated[0]["model_id"] == "qwen3.6:35b@N04-RTX"
        assert allocated[1]["model_id"] == "llama3.3:70b@cloud"
        
    # 2. Local-only mode (strictly blocks cloud)
    with patch("services.dynamic_router._get_thompson_score", AsyncMock(return_value=0.5)), \
         patch("random.random", return_value=1.0):
        allocated_local = await _score_and_allocate_model("general", models, metadata, local_only=True)
        assert len(allocated_local) == 1
        assert allocated_local[0]["model_id"] == "qwen3.6:35b@N04-RTX"

# Test full dynamic template compilation
@pytest.mark.asyncio
async def test_get_dynamic_template_integration():
    mock_session = MagicMock()
    # Mock ONNX outputs: experts, complexity, gates
    # Index 4 is 'general'
    mock_experts = np.zeros((1, 14), dtype=np.float32)
    mock_experts[0, 4] = 2.0  # logit for 'general' -> prob > 0.5
    
    # Index 1 is 'moderate'
    mock_complexity = np.zeros((1, 4), dtype=np.float32)
    mock_complexity[0, 1] = 5.0
    
    # Index 0 is web_research, Index 1 is graphrag
    mock_gates = np.zeros((1, 2), dtype=np.float32)
    mock_gates[0, 0] = -1.0 # web off
    mock_gates[0, 1] = 2.0  # graphrag on
    
    mock_session.run.return_value = [mock_experts, mock_complexity, mock_gates]
    
    models = [
        {"model_id": "qwen3.6:35b@N04-RTX", "model_name": "qwen3.6:35b", "endpoint": "N04-RTX", "is_warmed": True, "is_local": True}
    ]
    
    # Mock database connections and telemetry polls
    with patch("services.dynamic_router._onnx_session", mock_session), \
         patch("services.dynamic_router._embedding_function", MagicMock(return_value=[[0.0]*384])), \
         patch("services.dynamic_router._match_existing_template", AsyncMock(return_value=(None, None))), \
         patch("services.dynamic_router._get_cluster_state", AsyncMock(return_value=models)), \
         patch("services.dynamic_router._save_template_to_db_and_cache", AsyncMock(return_value="moe-dyn-test")), \
         patch("services.dynamic_router._get_pool", MagicMock()) as mock_db_pool:
         
        # Mock connection cursor return
        mock_conn = AsyncMock()
        mock_conn.cursor = MagicMock()
        mock_cur = AsyncMock()
        mock_cur.fetchall.return_value = [
            ("qwen3.6:35b@N04-RTX", 32768, '{"mmlu": 80.0}')
        ]
        mock_conn.cursor.return_value.__aenter__.return_value = mock_cur
        mock_db_pool.return_value.connection.return_value.__aenter__.return_value = mock_conn
        
        tmpl = await get_dynamic_template("Please assist with my request.", local_only=True)
        
        assert tmpl is not None
        assert tmpl["planner_model"] == "qwen3.6:35b@N04-RTX"
        assert tmpl["judge_model"] == "qwen3.6:35b@N04-RTX"
        assert tmpl["enable_graphrag"] is True
        assert tmpl["enable_web_research"] is False
        assert "general" in tmpl["experts"]
        assert tmpl["deliberation_policy"]["activation"] == "adaptive"
        assert tmpl["deliberation_policy"]["mode"] == "auto"


@pytest.mark.asyncio
async def test_get_dynamic_template_connection_combining():
    mock_session = MagicMock()
    # Mock ONNX outputs
    mock_experts = np.zeros((1, 14), dtype=np.float32)
    mock_experts[0, 4] = 2.0  # general
    mock_complexity = np.zeros((1, 4), dtype=np.float32)
    mock_complexity[0, 1] = 5.0
    mock_gates = np.zeros((1, 2), dtype=np.float32)
    mock_session.run.return_value = [mock_experts, mock_complexity, mock_gates]

    global_models = [
        {"model_id": "llama-global@G01", "model_name": "llama-global", "endpoint": "G01", "is_warmed": True, "is_local": True}
    ]

    user_connections = {
        "U01": {
            "url": "http://localhost:11434",
            "models_cache": [
                {"id": "qwen-user@U01"}
            ]
        }
    }

    with patch("services.dynamic_router._onnx_session", mock_session), \
         patch("services.dynamic_router._embedding_function", MagicMock(return_value=[[0.0]*384])), \
         patch("services.dynamic_router._match_existing_template", AsyncMock(return_value=(None, None))), \
         patch("services.dynamic_router._get_cluster_state", AsyncMock(return_value=global_models)), \
         patch("services.dynamic_router._save_template_to_db_and_cache", AsyncMock(return_value="moe-dyn-test")), \
         patch("services.dynamic_router._get_pool", MagicMock()) as mock_db_pool:
         
        # Mock database connections
        mock_conn = AsyncMock()
        mock_conn.cursor = MagicMock()
        mock_cur = AsyncMock()
        mock_cur.fetchall.return_value = [
            ("llama-global@G01", 32768, '{"mmlu": 80.0}'),
            ("qwen-user@U01", 32768, '{"mmlu": 80.0}')
        ]
        mock_conn.cursor.return_value.__aenter__.return_value = mock_cur
        mock_db_pool.return_value.connection.return_value.__aenter__.return_value = mock_conn

        # Case 1: Combined (default) -> both global and user connections are used
        tmpl_combined = await get_dynamic_template("test", user_connections=user_connections)
        assert tmpl_combined is not None
        assert "llama-global@G01" in str(tmpl_combined)
        assert "qwen-user" in str(tmpl_combined)
        assert "U01" in str(tmpl_combined)

        # Case 2: Global-only -> user connections are ignored
        tmpl_global = await get_dynamic_template("test", user_connections=user_connections, global_only=True)
        assert tmpl_global is not None
        assert "llama-global@G01" in str(tmpl_global)
        assert "qwen-user" not in str(tmpl_global)

        # Case 3: User-connections-only -> global connections are ignored
        tmpl_user = await get_dynamic_template("test", user_connections=user_connections, user_conns_only=True)
        assert tmer_or_not_none(tmpl_user)
        assert "qwen-user@U01" in str(tmpl_user)
        assert "llama-global@G01" not in str(tmpl_user)


@pytest.mark.asyncio
async def test_generate_fallback_structured_prompts():
    from services.dynamic_router import _generate_fallback_structured_prompts
    
    # Test English and step hint
    res = _generate_fallback_structured_prompts("Explain in English step by step", ["math"])
    assert "Prefer generating responses and plans in English." in res["planner_prompt"]
    assert "Break down the reasoning into clear, numbered steps." in res["planner_prompt"]
    assert "math" in res["experts"]
    assert "Prefer generating responses and plans in English." in res["experts"]["math"]["system_prompt"]
    
    # Test German hint
    res_de = _generate_fallback_structured_prompts("Bitte auf Deutsch", ["code_reviewer"])
    assert "Prefer generating responses and plans in German." in res_de["planner_prompt"]
    assert "code_reviewer" in res_de["experts"]
    assert "Prefer generating responses and plans in German." in res_de["experts"]["code_reviewer"]["system_prompt"]


@pytest.mark.asyncio
async def test_generate_prompt_specific_prompts_llm():
    from services.dynamic_router import _generate_prompt_specific_prompts
    import os
    
    mock_res = MagicMock()
    mock_res.content = json.dumps({
        "planner_prompt": "LLM custom planner prompt",
        "judge_prompt": "LLM custom judge prompt",
        "experts": {
            "math": {
                "system_prompt": "LLM custom math expert prompt"
            }
        }
    })
    
    # Mock LLM instance and env variable
    mock_llm = AsyncMock()
    mock_llm.ainvoke.return_value = mock_res
    
    with patch.dict(os.environ, {"DYNAMIC_SYSTEM_PROMPTS_LLM_ENABLED": "true"}), \
         patch("services.llm_instances.planner_llm", mock_llm):
        res = await _generate_prompt_specific_prompts("custom query", ["math"])
        
        assert res["planner_prompt"] == "LLM custom planner prompt"
        assert res["judge_prompt"] == "LLM custom judge prompt"
        assert res["experts"]["math"]["system_prompt"] == "LLM custom math expert prompt"
        mock_llm.ainvoke.assert_called_once()


@pytest.mark.asyncio
async def test_score_and_allocate_model_intervention():
    models = [
        {"model_id": "model_A@node", "model_name": "model_A", "endpoint": "node", "is_warmed": True, "is_local": True},
        {"model_id": "model_B@node", "model_name": "model_B", "endpoint": "node", "is_warmed": True, "is_local": True}
    ]
    
    metadata = {
        "model_A@node": {"context_window": 4096, "benchmark_scores": {"mmlu": 90.0}},
        "model_B@node": {"context_window": 4096, "benchmark_scores": {"mmlu": 80.0}}
    }
    
    interventions = []
    # Force random.random to return 0.01 so that intervention is triggered
    with patch("services.dynamic_router._get_thompson_score", AsyncMock(return_value=0.5)), \
         patch("random.random", return_value=0.01):
        allocated = await _score_and_allocate_model("general", models, metadata, local_only=False, interventions=interventions)
        # Check that swap occurred: primary model should be model_B instead of model_A
        assert len(allocated) == 2
        assert allocated[0]["model_id"] == "model_B@node"
        assert allocated[1]["model_id"] == "model_A@node"
        assert len(interventions) == 1
        assert interventions[0]["is_intervention"] is True
        assert interventions[0]["intervened"] == "model_B@node"
        assert interventions[0]["default"] == "model_A@node"
        assert interventions[0]["expert"] == "general"



def tmer_or_not_none(val):
    assert val is not None
    return True


@pytest.mark.asyncio
async def test_score_and_allocate_model_force_weak():
    models = [
        {"model_id": "model_large:70b@node", "model_name": "model_large:70b", "endpoint": "node", "is_warmed": True, "is_local": True},
        {"model_id": "model_small:8b@node", "model_name": "model_small:8b", "endpoint": "node", "is_warmed": True, "is_local": True}
    ]
    
    metadata = {
        "model_large:70b@node": {"context_window": 4096, "benchmark_scores": {"mmlu": 90.0}, "parameter_size_b": 70.0},
        "model_small:8b@node": {"context_window": 4096, "benchmark_scores": {"mmlu": 70.0}, "parameter_size_b": 8.0}
    }
    
    # 1. Without force_weak -> large model has higher score and is allocated first
    with patch("services.dynamic_router._get_thompson_score", AsyncMock(return_value=0.5)), \
         patch("random.random", return_value=1.0):
        allocated = await _score_and_allocate_model("general", models, metadata, local_only=False, force_weak=False)
        assert allocated[0]["model_id"] == "model_large:70b@node"

    # 2. With force_weak -> large model is filtered out (since 70B > EXPERT_TIER_BOUNDARY_B=20)
    with patch("services.dynamic_router._get_thompson_score", AsyncMock(return_value=0.5)), \
         patch("random.random", return_value=1.0):
        allocated_weak = await _score_and_allocate_model("general", models, metadata, local_only=False, force_weak=True)
        assert len(allocated_weak) == 1
        assert allocated_weak[0]["model_id"] == "model_small:8b@node"


@pytest.mark.asyncio
async def test_routellm_template_routing_integration():
    mock_session = MagicMock()
    # Mock ONNX outputs (complexity='moderate', gates off)
    mock_experts = np.zeros((1, 14), dtype=np.float32)
    mock_experts[0, 4] = 2.0  # general
    mock_complexity = np.zeros((1, 4), dtype=np.float32)
    mock_complexity[0, 1] = 5.0
    mock_gates = np.zeros((1, 2), dtype=np.float32)
    mock_session.run.return_value = [mock_experts, mock_complexity, mock_gates]

    models = [
        {"model_id": "model_large:70b@node", "model_name": "model_large:70b", "endpoint": "node", "is_warmed": True, "is_local": True},
        {"model_id": "model_small:8b@node", "model_name": "model_small:8b", "endpoint": "node", "is_warmed": True, "is_local": True}
    ]

    # Mock RouteLLM weights (w is 1024-dim vector, b is scalar)
    w_mock = np.ones((1024,), dtype=np.float32) * -0.5
    b_mock = -1.0
    
    # We query with mock embedding
    mock_embed = np.ones((1024,), dtype=np.float32) * 0.1 # np.dot(0.1, -0.5*1024) + b = -51.2 - 1 = -52.2 -> sigmoid is 0.0 -> weak model path
    
    with patch("services.dynamic_router._onnx_session", mock_session), \
         patch("services.dynamic_router._embedding_function", MagicMock(return_value=[[0.0]*384])), \
         patch("services.dynamic_router._match_existing_template", AsyncMock(return_value=(None, None))), \
         patch("services.dynamic_router._get_cluster_state", AsyncMock(return_value=models)), \
         patch("services.dynamic_router._save_template_to_db_and_cache", AsyncMock(return_value="moe-dyn-test")), \
         patch("services.dynamic_router._get_pool", MagicMock()) as mock_db_pool, \
         patch("services.dynamic_router._routellm_w", w_mock), \
         patch("services.dynamic_router._routellm_b", b_mock), \
         patch("services.dynamic_router.ROUTELLM_ENABLED", True), \
         patch("services.dynamic_router.get_bge_embedding", AsyncMock(return_value=mock_embed)):
         
        # Mock database connection cursor
        mock_conn = AsyncMock()
        mock_conn.cursor = MagicMock()
        mock_cur = AsyncMock()
        mock_cur.fetchall.return_value = [
            ("model_large:70b@node", 4096, '{"mmlu": 90.0}', 70.0, 'other', '[]'),
            ("model_small:8b@node", 4096, '{"mmlu": 70.0}', 8.0, 'other', '[]')
        ]
        mock_conn.cursor.return_value.__aenter__.return_value = mock_cur
        mock_db_pool.return_value.connection.return_value.__aenter__.return_value = mock_conn

        tmpl = await get_dynamic_template("Test RouteLLM query")
        
        # RouteLLM probability should be very low, so force_weak=True, meaning it should select model_small
        assert tmpl is not None
        assert "RouteLLM_Score" in tmpl["reasoning_trace"]
        assert "path=weak" in tmpl["reasoning_trace"]
        assert tmpl["experts"]["general"]["models"][0]["model"] == "model_small:8b"



# ── Freehand experiment (plan box 03): guidance_profile request path ────────

def _mock_classifier_session():
    mock_session = MagicMock()
    mock_experts = np.zeros((1, 14), dtype=np.float32)
    mock_experts[0, 4] = 2.0
    mock_complexity = np.zeros((1, 4), dtype=np.float32)
    mock_complexity[0, 1] = 5.0
    mock_gates = np.zeros((1, 2), dtype=np.float32)
    mock_gates[0, 0] = -1.0
    mock_gates[0, 1] = 2.0
    mock_session.run.return_value = [mock_experts, mock_complexity, mock_gates]
    return mock_session


def _mock_model_pool():
    pool = MagicMock()
    conn = AsyncMock()
    cur = AsyncMock()
    cur.fetchall.return_value = [("qwen3.6:35b@NodeA", 32768, '{"mmlu": 80.0}')]
    cur.fetchone.return_value = {"config_json": json.dumps({
        "planner_model": "qwen3.6:35b@NodeA",
        "judge_model": "qwen3.6:35b@NodeA",
        "experts": {},
        # stored config predates guidance_profile — must not leak to requests
        "deliberation_policy": {"schema_version": "1.0", "activation": "disabled", "mode": "auto"},
    })}
    conn.cursor = MagicMock(return_value=cur)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    pool.return_value.connection.return_value.__aenter__.return_value = conn
    return pool


@pytest.mark.asyncio
async def test_guidance_profile_applied_on_compile_and_cache_hit():
    """Request path observes the resolved profile in the policy snapshot that
    reaches expert dispatch — including a second request served from the
    template cache, which must re-resolve instead of reusing stored profiles."""
    from services.deliberation.contracts import parse_deliberation_policy

    models = [{"model_id": "qwen3.6:35b@NodeA", "model_name": "qwen3.6:35b",
               "endpoint": "NodeA", "is_warmed": True, "is_local": True}]

    # 1) compile path: lean profile lands in the generated policy snapshot
    with patch("services.dynamic_router._onnx_session", _mock_classifier_session()), \
         patch("services.dynamic_router._embedding_function", MagicMock(return_value=[[0.0]*384])), \
         patch("services.dynamic_router._match_template_candidates", AsyncMock(return_value=[])), \
         patch("services.dynamic_router._get_cluster_state", AsyncMock(return_value=models)), \
         patch("services.dynamic_router._save_template_to_db_and_cache", AsyncMock(return_value="moe-dyn-lean")), \
         patch("services.dynamic_router._get_pool", _mock_model_pool()):
        tmpl = await get_dynamic_template(
            "Please assist with my request.", local_only=True,
            deliberation_activation="required", guidance_profile="lean",
            resource_meter=True, context_selection=True,
        )
    assert tmpl is not None
    assert tmpl["deliberation_policy"]["guidance_profile"] == "lean"
    assert tmpl["deliberation_policy"]["activation"] == "required"
    assert tmpl["deliberation_policy"]["resource_meter"] is True
    assert tmpl["deliberation_policy"]["context_selection"] is True
    # dispatch-side parse keeps the resolved profile
    assert parse_deliberation_policy(tmpl["deliberation_policy"]).guidance_profile == "lean"

    # 2) default stays guided (existing behavior preserved)
    with patch("services.dynamic_router._onnx_session", _mock_classifier_session()), \
         patch("services.dynamic_router._embedding_function", MagicMock(return_value=[[0.0]*384])), \
         patch("services.dynamic_router._match_template_candidates", AsyncMock(return_value=[])), \
         patch("services.dynamic_router._get_cluster_state", AsyncMock(return_value=models)), \
         patch("services.dynamic_router._save_template_to_db_and_cache", AsyncMock(return_value="moe-dyn-lean")), \
         patch("services.dynamic_router._get_pool", _mock_model_pool()):
        tmpl_default = await get_dynamic_template("Another request.", local_only=True)
    assert tmpl_default["deliberation_policy"]["guidance_profile"] == "guided"

    # 3) cache hit: stored policy (guided-era, even activation=disabled) is
    #    overwritten by the current request's resolved profile
    with patch("services.dynamic_router._onnx_session", MagicMock()), \
         patch("services.dynamic_router.MOE_USERDB_URL", "postgresql://mock"), \
         patch("services.dynamic_router._match_template_candidates",
               AsyncMock(return_value=[("moe-dyn-lean", "Dynamic Template lean")])), \
         patch("services.dynamic_router._get_cluster_state", AsyncMock(return_value=models)), \
         patch("services.dynamic_router._get_pool", _mock_model_pool()), \
         patch("services.dynamic_router._repin_cached_roles", AsyncMock(return_value=None)):
        cached = await get_dynamic_template(
            "Please assist with my request.", local_only=True,
            deliberation_activation="required", guidance_profile="lean",
        )
    assert cached is not None
    assert cached["deliberation_policy"]["guidance_profile"] == "lean"
    assert cached["deliberation_policy"]["activation"] == "required"
    # second request under the guided arm gets guided from the same cache row
    with patch("services.dynamic_router._onnx_session", MagicMock()), \
         patch("services.dynamic_router.MOE_USERDB_URL", "postgresql://mock"), \
         patch("services.dynamic_router._match_template_candidates",
               AsyncMock(return_value=[("moe-dyn-lean", "Dynamic Template lean")])), \
         patch("services.dynamic_router._get_cluster_state", AsyncMock(return_value=models)), \
         patch("services.dynamic_router._get_pool", _mock_model_pool()), \
         patch("services.dynamic_router._repin_cached_roles", AsyncMock(return_value=None)):
        cached_guided = await get_dynamic_template(
            "Please assist with my request.", local_only=True,
            deliberation_activation="required", guidance_profile="guided",
        )
    assert cached_guided["deliberation_policy"]["guidance_profile"] == "guided"
    assert cached_guided["deliberation_policy"]["resource_meter"] is False
    assert cached_guided["deliberation_policy"]["context_selection"] is False


@pytest.mark.asyncio
async def test_unknown_guidance_profile_fails_before_dispatch():
    from services.deliberation.contracts import DeliberationPolicyError, dynamic_deliberation_policy

    with pytest.raises(DeliberationPolicyError):
        dynamic_deliberation_policy("adaptive", "chaotic")


def test_config_validation_rejects_unknown_guidance_profile():
    import subprocess, sys, textwrap
    code = textwrap.dedent("""
        import os
        os.environ["MOE_AUTO_GUIDANCE_PROFILE"] = "chaotic"
        try:
            import config  # noqa
        except ValueError as exc:
            print("REJECTED:", exc)
        else:
            print("ACCEPTED")
    """)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert "REJECTED: MOE_AUTO_GUIDANCE_PROFILE must be guided or lean" in out.stdout, out.stdout + out.stderr

# The semantic template cache matches on prompt text only and is shared by all
# users and routing scopes; a hit must still respect the requesting key's scope.
_OWN_CONN = {"own-cloud": {"url": "https://api.example.com/v1", "models_cache": [
    {"id": "chat-120b", "tags": ["free"]}, {"id": "chat-8b"},
]}}
_SCOPE_SERVERS = [{"name": "LAN-GPU", "url": "http://localhost:11434"},
                  {"name": "OPS-CLOUD", "url": "https://api.example.com/v1"}]


def _tmpl(expert_model, expert_ep, planner="lan-model:30b", judge="lan-model:30b"):
    return {"planner_model": planner, "judge_model": judge,
            "experts": {"general": {"models": [{"model": expert_model, "endpoint": expert_ep, "role": "primary"}]}}}


def _scope(config, user_connections=None, **flags):
    from services import dynamic_router as dr

    kw = {"local_only": False, "global_only": False, "user_conns_only": False, "free_only": False}
    kw.update(flags)
    with patch.object(dr, "INFERENCE_SERVERS_LIST", _SCOPE_SERVERS):
        endpoints = {} if kw["user_conns_only"] else dr._global_endpoint_locality([])
        return dr._template_scope_violation(
            config, user_connections=user_connections, global_endpoints=endpoints, **kw
        )


def test_template_scope_violation_follows_routing_scope():
    lan_tmpl = _tmpl("lan-model:8b", "LAN-GPU")
    own_tmpl = _tmpl("chat-120b", "own-cloud", "chat-120b@own-cloud", "chat-120b@own-cloud")

    assert _scope(lan_tmpl) is None
    assert "not a user connection" in _scope(lan_tmpl, _OWN_CONN, user_conns_only=True)
    # Planner/judge without endpoint float over the global endpoints.
    assert "not a user connection" in _scope(_tmpl("chat-120b", "own-cloud"), _OWN_CONN, user_conns_only=True)
    assert _scope(own_tmpl, _OWN_CONN, user_conns_only=True) is None
    # Another user's connection, or a model this user's connection does not offer.
    assert "not available" in _scope(own_tmpl)
    assert "not offered" in _scope(_tmpl("other-model", "own-cloud"), _OWN_CONN)
    assert "not available" in _scope(own_tmpl, _OWN_CONN, global_only=True)
    assert "not local" in _scope(_tmpl("big", "OPS-CLOUD"), local_only=True)
    assert "not local" in _scope(own_tmpl, _OWN_CONN, local_only=True)


def test_template_scope_violation_keeps_free_only_keys_off_paid_endpoints():
    assert "not free" in _scope(_tmpl("big", "OPS-CLOUD"), free_only=True)
    assert "not free" in _scope(_tmpl("chat-8b", "own-cloud"), _OWN_CONN, free_only=True)
    assert _scope(_tmpl("lan-model:8b", "LAN-GPU"), free_only=True) is None
    assert _scope(_tmpl("chat-120b", "own-cloud", "chat-120b@own-cloud"), _OWN_CONN, free_only=True) is None


@pytest.mark.asyncio
async def test_template_candidates_skip_distant_hits():
    from services import dynamic_router as dr

    coll = MagicMock()
    coll.query.return_value = {"ids": [["a", "b", "c"]], "distances": [[0.05, 0.1, 0.3]],
                               "metadatas": [[{"name": "A"}, {"name": "B"}, {"name": "C"}]]}
    with patch.object(dr, "_template_collection", coll):
        assert await dr._match_template_candidates("x") == [("a", "A"), ("b", "B")]


@pytest.mark.asyncio
async def test_out_of_scope_cache_hit_falls_through_to_an_in_scope_candidate():
    from services import dynamic_router as dr

    paid = _tmpl("big", "OPS-CLOUD")
    local = _tmpl("lan-model:8b", "LAN-GPU")
    mock_cur = AsyncMock()
    mock_cur.fetchone.side_effect = [{"config_json": json.dumps(paid)}, {"config_json": json.dumps(local)}]
    mock_conn = AsyncMock()
    mock_conn.cursor = MagicMock()
    mock_conn.cursor.return_value.__aenter__.return_value = mock_cur
    cluster = AsyncMock(return_value=[])
    with patch.object(dr, "_onnx_session", MagicMock()), \
         patch.object(dr, "INFERENCE_SERVERS_LIST", _SCOPE_SERVERS), \
         patch.object(dr, "MOE_USERDB_URL", "postgresql://x"), \
         patch.object(dr, "_match_template_candidates",
                      AsyncMock(return_value=[("moe-dyn-paid", "P"), ("moe-dyn-local", "L")])), \
         patch.object(dr, "_get_cluster_state", cluster), \
         patch.object(dr, "_repin_cached_roles", AsyncMock()), \
         patch.object(dr, "_get_pool", MagicMock()) as pool:
        pool.return_value.connection.return_value.__aenter__.return_value = mock_conn
        tmpl = await get_dynamic_template("Explain TCP", free_only=True)
    assert tmpl["id"] == "moe-dyn-local"
    assert cluster.await_count == 1  # endpoint scope resolved once for all candidates


def _single_expert_session():
    session = MagicMock()
    experts = np.zeros((1, 14), dtype=np.float32)
    experts[0, 4] = 2.0  # general
    complexity = np.zeros((1, 4), dtype=np.float32)
    complexity[0, 1] = 5.0
    session.run.return_value = [experts, complexity, np.zeros((1, 2), dtype=np.float32)]
    return session


def _metadata_pool(rows):
    conn = AsyncMock()
    conn.cursor = MagicMock()
    cur = AsyncMock()
    cur.fetchall.return_value = rows
    conn.cursor.return_value.__aenter__.return_value = cur
    pool = MagicMock()
    pool.return_value.connection.return_value.__aenter__.return_value = conn
    return pool


@pytest.mark.asyncio
async def test_compiled_template_outside_its_own_scope_is_not_cached():
    from services import dynamic_router as dr

    cloud = [{"model_id": "big@OPS-CLOUD", "model_name": "big", "endpoint": "OPS-CLOUD",
              "is_warmed": False, "is_local": False}]
    lan = [{"model_id": "lan-model:8b@LAN-GPU", "model_name": "lan-model:8b", "endpoint": "LAN-GPU",
            "is_warmed": True, "is_local": True}]
    save = AsyncMock(return_value="moe-dyn-t")
    with patch.object(dr, "_onnx_session", _single_expert_session()), \
         patch.object(dr, "INFERENCE_SERVERS_LIST", _SCOPE_SERVERS), \
         patch.object(dr, "_PLANNER_MODEL_ENV", ""), \
         patch.object(dr, "_JUDGE_MODEL_ENV", ""), \
         patch.object(dr, "_embedding_function", MagicMock(return_value=[[0.0] * 384])), \
         patch.object(dr, "_match_template_candidates", AsyncMock(return_value=[])), \
         patch.object(dr, "_save_template_to_db_and_cache", save), \
         patch.object(dr, "_get_pool", _metadata_pool([])), \
         patch("random.random", return_value=1.0):
        # local_only without a local model falls back to the cloud model.
        with patch.object(dr, "_get_cluster_state", AsyncMock(return_value=cloud)):
            tmpl = await get_dynamic_template("Explain TCP", local_only=True)
        assert tmpl["experts"]["general"]["models"][0]["endpoint"] == "OPS-CLOUD"
        assert save.call_args.kwargs["cacheable"] is False

        with patch.object(dr, "_get_cluster_state", AsyncMock(return_value=cloud + lan)):
            await get_dynamic_template("Explain TCP", local_only=True)
        assert save.call_args.kwargs["cacheable"] is True


@pytest.mark.asyncio
async def test_user_conns_only_planner_and_judge_stay_on_user_connections():
    from services import dynamic_router as dr

    conns = {"own-cloud": {"url": "https://api.example.com/v1",
                           "models_cache": [{"id": "chat-120b"}, {"id": "chat-8b"}, {"id": "embed-900b"}]}}
    rows = [
        ("chat-120b@own-cloud", 131072, "{}", 120, "other", "[]"),
        ("chat-8b@own-cloud", 131072, "{}", 8, "other", "[]"),
        ("embed-900b@own-cloud", 8192, "{}", 900, "other", '["embedding"]'),
    ]
    save = AsyncMock(return_value="moe-dyn-t")
    with patch.object(dr, "_onnx_session", _single_expert_session()), \
         patch.object(dr, "_PLANNER_MODEL_ENV", "operator-model:30b"), \
         patch.object(dr, "_PLANNER_ENDPOINT_ENV", ""), \
         patch.object(dr, "_JUDGE_MODEL_ENV", "operator-model:30b"), \
         patch.object(dr, "_JUDGE_ENDPOINT_ENV", ""), \
         patch.object(dr, "_embedding_function", MagicMock(return_value=[[0.0] * 384])), \
         patch.object(dr, "_match_template_candidates", AsyncMock(return_value=[])), \
         patch.object(dr, "_get_cluster_state", AsyncMock(return_value=[])), \
         patch.object(dr, "_save_template_to_db_and_cache", save), \
         patch.object(dr, "_get_pool", _metadata_pool(rows)), \
         patch("random.random", return_value=1.0):
        tmpl = await get_dynamic_template("Explain TCP", user_connections=conns, user_conns_only=True)
        assert tmpl["planner_model"] == "chat-120b@own-cloud"
        assert tmpl["judge_model"] == "chat-120b@own-cloud"
        assert save.call_args.kwargs["cacheable"] is True

        # Without the restriction the operator pin is kept (floating over global endpoints).
        tmpl = await get_dynamic_template("Explain TCP", user_connections=conns)
        assert tmpl["planner_model"] == "operator-model:30b"
        assert tmpl["judge_model"] == "operator-model:30b"
