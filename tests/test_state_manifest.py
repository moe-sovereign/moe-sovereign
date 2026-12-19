"""Tests for 10-surface RunManifest, F18/F22 diff detection, secret redaction, and ZeroLeakBenchmarkHarness."""
import json
from pathlib import Path

from benchmarks.common.state_manifest import (
    build_moe_state_manifest,
    diff_state_manifests,
    sanitize_feature_flags,
)
from benchmarks.common.zero_leak_harness import ZeroLeakBenchmarkHarness


def _clean_collectors(neo4j_count=10, neo4j_hash="a" * 64, valkey_count=0, valkey_hash="0" * 64):
    return {
        "neo4j": lambda: {
            "kind": "neo4j",
            "count": neo4j_count,
            "sha256": neo4j_hash,
            "namespace": "run_arm_1",
            "isolated": True,
        },
        "chromadb": lambda: {
            "kind": "chromadb",
            "count": 0,
            "sha256": "1" * 64,
            "namespace": "run_arm_1",
            "isolated": True,
        },
        "valkey": lambda: {
            "kind": "valkey",
            "count": valkey_count,
            "sha256": valkey_hash,
            "namespace": "run_arm_1",
            "isolated": True,
        },
    }


def test_sanitize_feature_flags_strips_all_secrets():
    """Verify keys containing secrets/tokens/passwords are never included in manifest feature_flags."""
    env = {
        "VERIFIER_MODE": "gate",
        "VERIFIER_INTERNAL_TOKEN": "super-secret-token",
        "MOE_ADMIN_PASSWORD": "secret-password",
        "PLANNER_MODEL": "olmo-3-7b",
        "OPENAI_API_KEY": "sk-test-secret",
        "CORRECTION_MEMORY_ENABLED": "false",
    }
    flags = sanitize_feature_flags(env)
    assert flags == {
        "CORRECTION_MEMORY_ENABLED": "false",
        "PLANNER_MODEL": "olmo-3-7b",
        "VERIFIER_MODE": "gate",
    }


def test_build_manifest_schema_compliance_and_f18_f22_diff(tmp_path: Path):
    """Manifest contains all 10 surfaces and diff detects F18 graph drift & F22 silent no-ops."""
    repo_root = tmp_path / "repo"
    data_dir = tmp_path / "iso_data"
    repo_root.mkdir()
    data_dir.mkdir()
    (data_dir / "declarative_advice.json").write_text('{"rules": []}', encoding="utf-8")

    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "schemas" / "joint_v1" / "run_manifest.schema.json").read_text(
            encoding="utf-8"
        )
    )

    pre = build_moe_state_manifest(
        repo_root,
        run_id="exp-0042",
        arm_id="arm-A",
        phase="pre",
        seed=777,
        env={"VERIFIER_MODE": "gate", "SYSTEM_API_KEY": "hidden"},
        collectors=_clean_collectors(neo4j_count=231, neo4j_hash="a" * 64),
        data_dir=data_dir,
        kv_cache_mode="cold_unload",
    )
    for req_key in schema["required"]:
        assert req_key in pre
    assert set(pre["surfaces"].keys()) == {
        "code_and_container",
        "neo4j",
        "chromadb",
        "valkey",
        "postgres",
        "mutable_data_files",
        "kafka_and_maintenance",
        "inference_servers",
        "feature_flags",
        "in_process_state",
    }
    assert pre["initial_state_verified"] is True

    # Simulate F18 unintended graph mutation while expect_graph_readonly=True
    post_f18 = build_moe_state_manifest(
        repo_root,
        run_id="exp-0042",
        arm_id="arm-A",
        phase="post",
        seed=777,
        collectors=_clean_collectors(neo4j_count=245, neo4j_hash="b" * 64, valkey_count=3, valkey_hash="c" * 64),
        data_dir=data_dir,
        kv_cache_mode="cold_unload",
    )
    diff_f18 = diff_state_manifests(pre, post_f18, expect_graph_readonly=True)
    assert diff_f18["unexpected_graph_mutation"] is True
    assert diff_f18["cache_or_bandit_drift"] is True

    # Simulate F22 silent learning no-op when learning writes were expected
    diff_f22 = diff_state_manifests(pre, pre, expect_graph_readonly=False, expect_learning_writes=True)
    assert diff_f22["silent_learning_noop"] is True


def test_zero_leak_harness_isolates_data_and_writes_manifests(tmp_path: Path):
    """Harness copies data dir to isolated temp dir and emits pre/post/diff JSON artifacts."""
    repo_root = tmp_path / "repo"
    (repo_root / "data").mkdir(parents=True)
    (repo_root / "data" / "declarative_advice.json").write_text('{"v": 1}', encoding="utf-8")
    out_dir = tmp_path / "out"
    reset_calls = []

    with ZeroLeakBenchmarkHarness(
        repo_root,
        out_dir,
        run_id="exp-0099",
        arm_id="arm-B",
        seed=42,
        kv_cache_mode="cold_unload",
        collectors=_clean_collectors(),
        reset_hooks=[lambda: reset_calls.append("reset")],
        unload_kv_hook=lambda: True,
    ) as h:
        assert len(reset_calls) == 1
        # Mutate only the isolated run_data_dir, leaving repo_root/data untouched
        (h.run_data_dir / "declarative_advice.json").write_text('{"v": 2}', encoding="utf-8")

    assert (repo_root / "data" / "declarative_advice.json").read_text(encoding="utf-8") == '{"v": 1}'
    assert (out_dir / "pre_manifest.json").is_file()
    assert (out_dir / "post_manifest.json").is_file()
    diff = json.loads((out_dir / "manifest_diff.json").read_text(encoding="utf-8"))
    assert "mutable_data_files" in diff["changed_surfaces"]
