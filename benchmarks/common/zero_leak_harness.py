"""Zero-leak benchmark harness wrapper for MoE Sovereign (WP4 / Match 3)."""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from benchmarks.common.state_manifest import build_moe_state_manifest, diff_state_manifests


class ZeroLeakBenchmarkHarness:
    """Manage pre/post manifests, per-run isolated data dirs, and clean hook teardown."""

    def __init__(
        self,
        repo_root: Path,
        output_dir: Path,
        *,
        run_id: str,
        arm_id: str,
        seed: int = 0,
        expect_graph_readonly: bool = True,
        expect_learning_writes: bool = False,
        kv_cache_mode: str = "cold_unload",
        collectors: Optional[Mapping[str, Callable[[], dict[str, Any]]]] = None,
        reset_hooks: Optional[list[Callable[[], None]]] = None,
        unload_kv_hook: Optional[Callable[[], bool]] = None,
        env: Optional[Mapping[str, str]] = None,
    ):
        self.repo_root = Path(repo_root)
        self.output_dir = Path(output_dir)
        self.run_id = run_id
        self.arm_id = arm_id
        self.seed = seed
        self.expect_graph_readonly = expect_graph_readonly
        self.expect_learning_writes = expect_learning_writes
        self.kv_cache_mode = kv_cache_mode
        self.collectors = collectors or {}
        self.reset_hooks = list(reset_hooks or [])
        self.unload_kv_hook = unload_kv_hook
        self.env = env
        self.run_data_dir: Optional[Path] = None
        self.pre_manifest: Optional[dict[str, Any]] = None
        self.post_manifest: Optional[dict[str, Any]] = None
        self.manifest_diff: Optional[dict[str, Any]] = None
        self._tmpdir: Optional[tempfile.TemporaryDirectory] = None

    def __enter__(self) -> "ZeroLeakBenchmarkHarness":
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._tmpdir = tempfile.TemporaryDirectory(prefix=f"moe_run_{self.run_id}_")
        self.run_data_dir = Path(self._tmpdir.name) / "data"
        source_data = self.repo_root / "data"
        if source_data.is_dir():
            shutil.copytree(source_data, self.run_data_dir)
        else:
            self.run_data_dir.mkdir(parents=True, exist_ok=True)

        for hook in self.reset_hooks:
            hook()
        if self.kv_cache_mode == "cold_unload" and self.unload_kv_hook is not None:
            if not self.unload_kv_hook():
                raise RuntimeError("Ollama/vLLM KV cache unload verification failed")

        self.pre_manifest = build_moe_state_manifest(
            self.repo_root,
            run_id=self.run_id,
            arm_id=self.arm_id,
            phase="pre",
            seed=self.seed,
            env=self.env,
            collectors=self.collectors,
            data_dir=self.run_data_dir,
            kv_cache_mode=self.kv_cache_mode,
        )
        (self.output_dir / "pre_manifest.json").write_text(
            json.dumps(self.pre_manifest, indent=2), encoding="utf-8"
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            self.post_manifest = build_moe_state_manifest(
                self.repo_root,
                run_id=self.run_id,
                arm_id=self.arm_id,
                phase="post",
                seed=self.seed,
                env=self.env,
                collectors=self.collectors,
                data_dir=self.run_data_dir,
                kv_cache_mode=self.kv_cache_mode,
            )
            if self.pre_manifest is not None:
                self.manifest_diff = diff_state_manifests(
                    self.pre_manifest,
                    self.post_manifest,
                    expect_graph_readonly=self.expect_graph_readonly,
                    expect_learning_writes=self.expect_learning_writes,
                )
            (self.output_dir / "post_manifest.json").write_text(
                json.dumps(self.post_manifest, indent=2), encoding="utf-8"
            )
            if self.manifest_diff is not None:
                (self.output_dir / "manifest_diff.json").write_text(
                    json.dumps(self.manifest_diff, indent=2), encoding="utf-8"
                )
        finally:
            if self._tmpdir is not None:
                self._tmpdir.cleanup()
                self._tmpdir = None
