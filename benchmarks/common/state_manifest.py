"""Reproducible 10-surface Run & State Manifest builder for MoE Sovereign (joint_v1 / WP4).

Generalizes benchmarks/freehand/snapshot_config.py across all 10 stateful surfaces
in moe-infra and emits RunManifest dicts conforming to schemas/joint_v1/run_manifest.schema.json.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping, Optional


_SECRET_KEY_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "CREDENTIAL", "AUTH")

DEFAULT_CHROMA_COLLECTIONS = (
    "moe_fact_cache",
    "task_type_prototypes",
    "moe_agent_cache",
    "routing_patterns",
    "dynamic_templates",
    "context_index",
    "conversation_memory",
)

DEFAULT_VALKEY_PREFIXES = (
    "moe:plan:*",
    "moe:routebandit:*",
    "hitl_gate:*",
    "moe:l0:*",
    "moe:sticky:*",
)

DEFAULT_MUTABLE_FILES = (
    "data/declarative_advice.json",
    "data/heuristics_recommendations.json",
    "data/validity_monitor_state.json",
    "decision_log.sqlite3",
    "models/habe_vector.npy",
    "models/habe_vocab.json",
)


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_json(data: Any) -> str:
    """Compute canonical SHA-256 hex digest of a JSON-serializable object."""
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def _is_secret_key(key: str) -> bool:
    upper = key.upper()
    return any(marker in upper for marker in _SECRET_KEY_MARKERS)


def sanitize_feature_flags(env: Mapping[str, str]) -> dict[str, str]:
    """Extract non-secret feature flags and configuration switches for manifest hashing."""
    allowed_prefixes = (
        "VERIFIER_",
        "CORRECTION_MEMORY",
        "ROUTING_",
        "MOE_",
        "PLANNER_",
        "JUDGE_",
        "AGENT_",
        "FREEHAND_",
        "GUIDANCE_",
        "PIPELINE_",
    )
    sanitized: dict[str, str] = {}
    for k, v in sorted(env.items()):
        if _is_secret_key(k):
            continue
        if k.startswith(allowed_prefixes):
            sanitized[k] = str(v)
    return sanitized


def _git_code_digest(repo_root: Path) -> str:
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        suffix = "-dirty" if dirty else ""
        return (head or "unknown") + suffix
    except Exception:
        return "unknown"


def _surface_entry(
    kind: str,
    count: int,
    payload: Any,
    *,
    namespace: str = "default",
    isolated: bool = False,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": kind,
        "count": max(0, int(count)),
        "sha256": sha256_json(payload),
        "namespace": namespace,
        "isolated": bool(isolated),
    }
    if extra:
        entry.update(extra)
    return entry


def collect_mutable_files_surface(repo_root: Path, data_dir: Optional[Path] = None) -> dict[str, Any]:
    """Hash mutable JSON/SQLite/numpy/few-shot state files under repo_root and data_dir."""
    root = data_dir or repo_root
    file_hashes: dict[str, str] = {}
    for rel in DEFAULT_MUTABLE_FILES:
        candidate = (data_dir / Path(rel).name) if (data_dir and rel.startswith("data/")) else (repo_root / rel)
        if candidate.is_file():
            if candidate.suffix == ".sqlite3":
                try:
                    with sqlite3.connect(candidate.as_uri() + "?mode=ro", uri=True) as db:
                        tables = [
                            r[0]
                            for r in db.execute(
                                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                            ).fetchall()
                        ]
                        row_sum = sum(db.execute(f"SELECT COUNT(*) FROM \"{t}\"").fetchone()[0] for t in tables)
                        file_hashes[rel] = sha256_json({"tables": tables, "rows": row_sum})
                        continue
                except Exception:
                    pass
            file_hashes[rel] = hashlib.sha256(candidate.read_bytes()).hexdigest()

    few_shot_dir = root / "few_shot"
    if few_shot_dir.is_dir():
        for md in sorted(few_shot_dir.glob("*.md")):
            file_hashes[f"few_shot/{md.name}"] = hashlib.sha256(md.read_bytes()).hexdigest()

    return _surface_entry(
        "mutable_files",
        len(file_hashes),
        file_hashes,
        namespace=str(root),
        isolated=data_dir is not None,
        extra={"files": file_hashes},
    )


def build_moe_state_manifest(
    repo_root: Path,
    *,
    run_id: str,
    arm_id: str,
    phase: str,
    seed: int = 0,
    env: Optional[Mapping[str, str]] = None,
    collectors: Optional[Mapping[str, Callable[[], dict[str, Any]]]] = None,
    data_dir: Optional[Path] = None,
    kv_cache_mode: str = "uncontrolled",
    external_cache_epoch: Optional[str] = None,
    prompt_template_sha256: Optional[str] = None,
    model_digests: Optional[dict[str, str]] = None,
    unexpected_context_entries: int = 0,
    notes: Optional[str] = None,
) -> dict[str, Any]:
    """Build a complete 10-surface joint_v1 RunManifest for MoE Sovereign."""
    if phase not in {"pre", "post"}:
        raise ValueError("phase must be 'pre' or 'post'")
    active_env = dict(env if env is not None else os.environ)
    flags = sanitize_feature_flags(active_env)
    custom = dict(collectors or {})

    code_digest = _git_code_digest(repo_root)
    surfaces: dict[str, dict[str, Any]] = {}

    # 1. Code & container
    surfaces["code_and_container"] = (
        custom["code_and_container"]()
        if "code_and_container" in custom
        else _surface_entry("code", 1, {"git": code_digest}, namespace=str(repo_root), isolated=True)
    )
    # 2. Neo4j GraphRAG + Correction/Episodic Memory
    surfaces["neo4j"] = (
        custom["neo4j"]()
        if "neo4j" in custom
        else _surface_entry("neo4j", 0, {"status": "not_probed"}, namespace="default", isolated=False)
    )
    # 3. ChromaDB vector collections (7 collections)
    surfaces["chromadb"] = (
        custom["chromadb"]()
        if "chromadb" in custom
        else _surface_entry(
            "chromadb",
            0,
            {"collections": list(DEFAULT_CHROMA_COLLECTIONS), "status": "not_probed"},
            namespace="default",
            isolated=False,
        )
    )
    # 4. Valkey caches, plan cache & bandits
    surfaces["valkey"] = (
        custom["valkey"]()
        if "valkey" in custom
        else _surface_entry(
            "valkey",
            0,
            {"prefixes": list(DEFAULT_VALKEY_PREFIXES), "status": "not_probed"},
            namespace="default",
            isolated=False,
        )
    )
    # 5. PostgreSQL checkpoints & admin templates
    surfaces["postgres"] = (
        custom["postgres"]()
        if "postgres" in custom
        else _surface_entry("postgres", 0, {"status": "not_probed"}, namespace="default", isolated=False)
    )
    # 6. Mutable /app/data & model auxiliary files
    surfaces["mutable_data_files"] = (
        custom["mutable_data_files"]()
        if "mutable_data_files" in custom
        else collect_mutable_files_surface(repo_root, data_dir=data_dir)
    )
    # 7. Kafka & maintenance daemon control
    surfaces["kafka_and_maintenance"] = (
        custom["kafka_and_maintenance"]()
        if "kafka_and_maintenance" in custom
        else _surface_entry("daemon", 0, {"status": "not_probed"}, namespace="default", isolated=False)
    )
    # 8. Inference servers (Ollama / vLLM /api/tags & /api/ps)
    surfaces["inference_servers"] = (
        custom["inference_servers"]()
        if "inference_servers" in custom
        else _surface_entry("inference", 0, {"kv_cache_mode": kv_cache_mode}, namespace="default", isolated=False)
    )
    # 9. Feature flags (secret-stripped)
    surfaces["feature_flags"] = _surface_entry(
        "feature_flags",
        len(flags),
        flags,
        namespace="env",
        isolated=True,
        extra={"flags": flags},
    )
    # 10. In-process orchestrator globals
    surfaces["in_process_state"] = (
        custom["in_process_state"]()
        if "in_process_state" in custom
        else _surface_entry("in_process", 0, {"run_id": run_id}, namespace=run_id, isolated=True)
    )

    required_isolated = (
        surfaces["neo4j"].get("isolated", False)
        and surfaces["chromadb"].get("isolated", False)
        and surfaces["valkey"].get("isolated", False)
        and surfaces["mutable_data_files"].get("isolated", False)
    )
    initial_verified = bool(required_isolated and unexpected_context_entries == 0)

    return {
        "schema_version": "joint_v1",
        "platform": "moe_sovereign",
        "run_id": run_id,
        "arm_id": arm_id,
        "phase": phase,
        "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "seed": int(seed),
        "code_digest": code_digest,
        "feature_flags_digest": sha256_json(flags),
        "surfaces": surfaces,
        "initial_state_verified": initial_verified,
        "unexpected_context_entries": int(unexpected_context_entries),
        "model_digests": dict(model_digests or {}),
        "prompt_template_sha256": prompt_template_sha256,
        "kv_cache_mode": kv_cache_mode,
        "external_cache_epoch": external_cache_epoch,
        "notes": notes,
    }


def diff_state_manifests(
    pre_manifest: Mapping[str, Any],
    post_manifest: Mapping[str, Any],
    *,
    expect_graph_readonly: bool = True,
    expect_learning_writes: bool = False,
) -> dict[str, Any]:
    """Compare pre/post RunManifests to detect F18 graph drift, F22 silent no-ops, and cache leakage."""
    pre_surfaces = pre_manifest.get("surfaces", {})
    post_surfaces = post_manifest.get("surfaces", {})
    changed_surfaces: dict[str, dict[str, Any]] = {}

    for name in sorted(set(pre_surfaces) | set(post_surfaces)):
        pre_s = pre_surfaces.get(name, {})
        post_s = post_surfaces.get(name, {})
        if pre_s.get("sha256") != post_s.get("sha256") or pre_s.get("count") != post_s.get("count"):
            changed_surfaces[name] = {
                "pre_count": pre_s.get("count", 0),
                "post_count": post_s.get("count", 0),
                "pre_sha256": pre_s.get("sha256"),
                "post_sha256": post_s.get("sha256"),
                "count_delta": int(post_s.get("count", 0)) - int(pre_s.get("count", 0)),
            }

    neo4j_changed = "neo4j" in changed_surfaces
    unexpected_graph_mutation = bool(expect_graph_readonly and neo4j_changed)
    silent_learning_noop = bool(expect_learning_writes and not neo4j_changed)
    cache_or_bandit_drift = bool("valkey" in changed_surfaces or "chromadb" in changed_surfaces)

    return {
        "run_id": post_manifest.get("run_id"),
        "arm_id": post_manifest.get("arm_id"),
        "changed_surfaces": changed_surfaces,
        "unexpected_graph_mutation": unexpected_graph_mutation,
        "silent_learning_noop": silent_learning_noop,
        "cache_or_bandit_drift": cache_or_bandit_drift,
    }
