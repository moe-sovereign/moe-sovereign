"""Unified joint_v1 verification contract for MoE Sovereign and AI Village Gen 2.

Combines Tier-1 deterministic execution & plausibility checks with Tier-2
domain-calibrated neural verifier scoring. Never trusts uncalibrated external
probabilities blindly: missing calibration profiles stay in the abstention
band (`verification_uncertain`) unless deterministic checks already suffice.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Callable, Optional
from uuid import uuid4

from pydantic import BaseModel, Field

from services import answer_verifier as av
from services.quality_gate import verify_response_plausibility


VALID_CLAIM_TYPES = {"deterministic", "hybrid", "analytical"}
DEFAULT_CALIBRATION_DIR_ENV = "VERIFIER_CALIBRATION_FILE"


class ExecutionEvidenceInput(BaseModel):
    """Structured execution proof produced by a bounded sandbox or worker."""

    exit_code: int
    timed_out: bool = False
    masking_flags: list[str] = Field(default_factory=list)
    input_tampered: bool = False
    stdout_sha256: str = ""
    stderr_sha256: str = ""
    duration_ms: int = 0
    env_digest: Optional[str] = None
    resource_spec: Optional[dict[str, Any]] = None


class VerifyRequest(BaseModel):
    """Input payload for POST /v1/verify."""

    task_prompt: str = Field(..., min_length=1)
    candidate_answer: str = ""
    claim_type: str = Field(default="analytical")
    domain_profile: str = Field(default="general_text")
    execution_evidence: Optional[ExecutionEvidenceInput] = None
    run_id: Optional[str] = None
    context_facts: list[str] = Field(default_factory=list)
    precision_bindings: Optional[dict[str, Any]] = None
    local_only_routing: bool = False
    require_neural: bool = False


class VerifyResponse(BaseModel):
    """Joint_v1 verification recommendation returned by POST /v1/verify."""

    schema_version: str = "joint_v1"
    state_recommendation: str
    outcome: str
    raw_score: Optional[float] = None
    calibrated_score: Optional[float] = None
    calibration_profile: str
    calibration_status: str
    verifier_id: str
    verifier_model_digest: Optional[str] = None
    checks_passed: list[str] = Field(default_factory=list)
    checks_failed: list[str] = Field(default_factory=list)
    evidence_hash: str
    decision_id: str


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _clamp_prob(prob: float) -> float:
    return min(1.0 - 1e-6, max(1e-6, float(prob)))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    exp_x = math.exp(x)
    return exp_x / (1.0 + exp_x)


def load_calibration_profiles(path: Optional[str] = None) -> dict[str, dict[str, Any]]:
    """Load domain calibration profiles from VERIFIER_CALIBRATION_FILE or path."""
    target = (path or os.getenv(DEFAULT_CALIBRATION_DIR_ENV, "")).strip()
    if not target:
        return {}
    file_path = Path(target)
    if not file_path.is_file():
        return {}
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    profiles = raw.get("profiles") if isinstance(raw, dict) and "profiles" in raw else raw
    return profiles if isinstance(profiles, dict) else {}


def apply_calibration(
    raw_score: float,
    profile_name: str,
    profiles: dict[str, dict[str, Any]],
    *,
    default_block: float = 0.2,
    default_pass: float = 0.7,
) -> tuple[float, str, float, float]:
    """Scale raw verifier probability using a domain profile or mark uncalibrated fallback."""
    profile = profiles.get(profile_name) if isinstance(profiles, dict) else None
    if not isinstance(profile, dict):
        return round(float(raw_score), 5), "uncalibrated_fallback", default_block, default_pass

    method = str(profile.get("method", "identity")).strip().lower()
    p = _clamp_prob(raw_score)
    logit = math.log(p / (1.0 - p))
    if method == "platt":
        a = float(profile.get("a", 1.0))
        b = float(profile.get("b", 0.0))
        calibrated = _sigmoid(a * logit + b)
    elif method == "temperature":
        temp = max(1e-3, float(profile.get("temperature", 1.0)))
        calibrated = _sigmoid(logit / temp)
    else:
        calibrated = float(raw_score)

    tau_block = float(profile.get("tau_block", default_block))
    tau_pass = max(tau_block, float(profile.get("tau_pass", default_pass)))
    return round(calibrated, 5), "calibrated", tau_block, tau_pass


def _check_execution_evidence(ev: ExecutionEvidenceInput) -> tuple[Optional[str], list[str], list[str]]:
    """Verify deterministic sandbox execution integrity before neural evaluation."""
    passed: list[str] = []
    failed: list[str] = []

    if ev.masking_flags:
        failed.append("masking_guard:" + ",".join(ev.masking_flags))
        return "masking_rejected", passed, failed
    passed.append("no_exit_code_masking")

    if ev.input_tampered:
        failed.append("input_tampered")
        return "input_tampered", passed, failed
    passed.append("inputs_untampered")

    if ev.timed_out:
        failed.append("execution_timed_out")
        return "execution_timed_out", passed, failed
    passed.append("within_timeout")

    if ev.exit_code != 0:
        failed.append(f"nonzero_exit_code:{ev.exit_code}")
        return "execution_failed", passed, failed
    passed.append("exit_code_zero")
    return None, passed, failed


async def evaluate_verification_request(
    req: VerifyRequest,
    *,
    scorer: Optional[Callable[[str, str], Any]] = None,
    calibration_profiles: Optional[dict[str, dict[str, Any]]] = None,
    verifier_model_digest: Optional[str] = None,
) -> VerifyResponse:
    """Evaluate a claim through Tier-1 deterministic checks and Tier-2 calibrated scoring."""
    claim_type = req.claim_type if req.claim_type in VALID_CLAIM_TYPES else "analytical"
    checks_passed: list[str] = []
    checks_failed: list[str] = []
    decision_id = f"ver_{uuid4().hex[:16]}"
    profiles = calibration_profiles if calibration_profiles is not None else load_calibration_profiles()
    model_digest = verifier_model_digest or os.getenv("VERIFIER_MODEL_DIGEST") or None
    verifier_id = f"moe_verifier:{req.domain_profile}"

    def make_response(
        *,
        state_rec: str,
        outcome: str,
        cal_status: str,
        raw_score: Optional[float] = None,
        cal_score: Optional[float] = None,
    ) -> VerifyResponse:
        digest_payload = {
            "prompt": req.task_prompt,
            "answer": req.candidate_answer,
            "claim_type": claim_type,
            "domain_profile": req.domain_profile,
            "run_id": req.run_id,
            "execution_evidence": req.execution_evidence.model_dump() if req.execution_evidence else None,
            "checks_passed": checks_passed,
            "checks_failed": checks_failed,
            "outcome": outcome,
        }
        evidence_hash = hashlib.sha256(_canonical_json(digest_payload).encode("utf-8")).hexdigest()
        return VerifyResponse(
            state_recommendation=state_rec,
            outcome=outcome,
            raw_score=raw_score,
            calibrated_score=cal_score,
            calibration_profile=req.domain_profile,
            calibration_status=cal_status,
            verifier_id=verifier_id,
            verifier_model_digest=model_digest,
            checks_passed=checks_passed,
            checks_failed=checks_failed,
            evidence_hash=evidence_hash,
            decision_id=decision_id,
        )

    # Tier 1a: Execution evidence integrity checks
    if req.execution_evidence is not None:
        fail_outcome, ev_passed, ev_failed = _check_execution_evidence(req.execution_evidence)
        checks_passed.extend(ev_passed)
        checks_failed.extend(ev_failed)
        if fail_outcome is not None:
            return make_response(
                state_rec="verification_rejected",
                outcome=fail_outcome,
                cal_status="deterministic_only",
            )

    # Tier 1b: Optional precision bindings check
    if isinstance(req.precision_bindings, dict) and req.precision_bindings.get("status") == "mismatch":
        checks_failed.append("precision_binding_mismatch")
        return make_response(
            state_rec="verification_rejected",
            outcome="verification_rejected",
            cal_status="deterministic_only",
        )

    # Tier 1c: Candidate answer plausibility (for non-empty text outputs)
    if req.candidate_answer.strip():
        plaus = verify_response_plausibility(
            req.candidate_answer,
            req.context_facts,
            task_text=req.task_prompt,
        )
        if not plaus.get("plausible"):
            checks_failed.append(f"plausibility_failed:{plaus.get('reason')}")
            return make_response(
                state_rec="verification_rejected",
                outcome="verification_rejected",
                cal_status="deterministic_only",
            )
        checks_passed.append("response_plausible")

    # Deterministic claims with clean execution evidence pass at Tier 1 unless neural check requested.
    if claim_type == "deterministic" and req.execution_evidence is not None and not req.require_neural:
        return make_response(
            state_rec="result_verified",
            outcome="ok",
            cal_status="deterministic_only",
        )

    # Tier 2: Neural verifier scoring
    raw_score: Optional[float] = None
    score_status = "unavailable"
    if scorer is not None:
        result = scorer(req.task_prompt, req.candidate_answer)
        if hasattr(result, "__await__"):
            result = await result
        if isinstance(result, tuple) and len(result) == 2:
            raw_score, score_status = result
        else:
            raw_score, score_status = float(result), "ok"
    else:
        cfg = av.verifier_config()
        if cfg is not None:
            raw_score, score_status = await av.score_answer(
                {"local_only_routing": req.local_only_routing},
                req.task_prompt,
                req.candidate_answer,
                cfg,
            )

    if raw_score is None or score_status != "ok":
        checks_failed.append(f"verifier_{score_status}")
        return make_response(
            state_rec="verification_uncertain",
            outcome="verification_uncertain",
            cal_status="uncalibrated_fallback",
        )

    checks_passed.append("neural_verifier_scored")
    allow_uncal_pass = os.getenv("VERIFIER_ALLOW_UNCALIBRATED_PASS", "0").strip() == "1"
    cfg = av.verifier_config() or {"block": 0.2, "pass": 0.7}
    cal_score, cal_status, tau_block, tau_pass = apply_calibration(
        raw_score,
        req.domain_profile,
        profiles,
        default_block=cfg["block"],
        default_pass=cfg["pass"],
    )

    if cal_score < tau_block:
        checks_failed.append(f"calibrated_below_block:{cal_score:.4f}<{tau_block:.4f}")
        return make_response(
            state_rec="verification_rejected",
            outcome="verification_rejected",
            cal_status=cal_status,
            raw_score=float(raw_score),
            cal_score=cal_score,
        )

    if cal_status == "uncalibrated_fallback" and not allow_uncal_pass:
        checks_failed.append("uncalibrated_domain_profile")
        return make_response(
            state_rec="verification_uncertain",
            outcome="verification_uncertain",
            cal_status=cal_status,
            raw_score=float(raw_score),
            cal_score=cal_score,
        )

    if cal_score >= tau_pass:
        checks_passed.append(f"calibrated_pass:{cal_score:.4f}>={tau_pass:.4f}")
        return make_response(
            state_rec="result_verified",
            outcome="ok",
            cal_status=cal_status,
            raw_score=float(raw_score),
            cal_score=cal_score,
        )

    checks_failed.append(f"abstention_band:{tau_block:.4f}<={cal_score:.4f}<{tau_pass:.4f}")
    return make_response(
        state_rec="verification_uncertain",
        outcome="verification_uncertain",
        cal_status=cal_status,
        raw_score=float(raw_score),
        cal_score=cal_score,
    )
