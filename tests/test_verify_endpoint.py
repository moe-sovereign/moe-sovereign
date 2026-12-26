"""Tests for joint_v1 verification contract, /v1/verify route, verifier_server auth, and calibration."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.orchestration_suite.prm.calibrate_verifier import calibrate_records
from routes import verify as verify_route
from scripts.verifier_server import compute_model_digest, verify_internal_token
from services.verifier_contract import (
    ExecutionEvidenceInput,
    VerifyRequest,
    evaluate_verification_request,
)


def _cal_profiles():
    return {
        "village_code": {
            "method": "temperature",
            "temperature": 1.0,
            "tau_block": 0.25,
            "tau_pass": 0.75,
            "ece": 0.04,
            "version": "joint_v1",
        }
    }


@pytest.mark.asyncio
async def test_deterministic_execution_checks():
    """Tier-1 deterministic evidence passes when clean and rejects masking, timeout, and tampering."""
    clean = VerifyRequest(
        task_prompt="Run unit tests",
        candidate_answer="All 12 unit tests passed.",
        claim_type="deterministic",
        domain_profile="village_code",
        execution_evidence=ExecutionEvidenceInput(
            exit_code=0,
            timed_out=False,
            masking_flags=[],
            input_tampered=False,
            stdout_sha256="a" * 64,
            stderr_sha256="b" * 64,
            duration_ms=120,
        ),
    )
    resp = await evaluate_verification_request(clean, calibration_profiles=_cal_profiles())
    assert resp.state_recommendation == "result_verified"
    assert resp.outcome == "ok"
    assert resp.calibration_status == "deterministic_only"
    assert "exit_code_zero" in resp.checks_passed

    masked = clean.model_copy(
        update={
            "execution_evidence": clean.execution_evidence.model_copy(update={"masking_flags": ["shell_or_echo"]})
        }
    )
    resp_masked = await evaluate_verification_request(masked, calibration_profiles=_cal_profiles())
    assert resp_masked.state_recommendation == "verification_rejected"
    assert resp_masked.outcome == "masking_rejected"

    timed_out = clean.model_copy(
        update={"execution_evidence": clean.execution_evidence.model_copy(update={"timed_out": True})}
    )
    resp_to = await evaluate_verification_request(timed_out, calibration_profiles=_cal_profiles())
    assert resp_to.state_recommendation == "verification_rejected"
    assert resp_to.outcome == "execution_timed_out"

    tampered = clean.model_copy(
        update={"execution_evidence": clean.execution_evidence.model_copy(update={"input_tampered": True})}
    )
    resp_tamp = await evaluate_verification_request(tampered, calibration_profiles=_cal_profiles())
    assert resp_tamp.state_recommendation == "verification_rejected"
    assert resp_tamp.outcome == "input_tampered"


@pytest.mark.asyncio
async def test_calibrated_analytical_decision_bands():
    """Calibrated analytical scoring cleanly separates pass, abstention band, and block."""
    base = VerifyRequest(
        task_prompt="Explain root cause",
        candidate_answer="Detailed evidence-backed analysis of module failure.",
        claim_type="analytical",
        domain_profile="village_code",
    )
    high = await evaluate_verification_request(base, scorer=lambda p, a: (0.88, "ok"), calibration_profiles=_cal_profiles())
    assert high.state_recommendation == "result_verified"
    assert high.calibration_status == "calibrated"

    mid = await evaluate_verification_request(base, scorer=lambda p, a: (0.50, "ok"), calibration_profiles=_cal_profiles())
    assert mid.state_recommendation == "verification_uncertain"

    low = await evaluate_verification_request(base, scorer=lambda p, a: (0.10, "ok"), calibration_profiles=_cal_profiles())
    assert low.state_recommendation == "verification_rejected"


@pytest.mark.asyncio
async def test_uncalibrated_domain_never_promotes_to_verified(monkeypatch):
    """Uncalibrated domains stay in verification_uncertain even on high raw scores (F19/F28 safeguard)."""
    monkeypatch.delenv("VERIFIER_ALLOW_UNCALIBRATED_PASS", raising=False)
    req = VerifyRequest(
        task_prompt="Summarize document",
        candidate_answer="Comprehensive summary of the design rationale.",
        claim_type="analytical",
        domain_profile="unseen_domain",
    )
    resp = await evaluate_verification_request(req, scorer=lambda p, a: (0.99, "ok"), calibration_profiles=_cal_profiles())
    assert resp.calibration_status == "uncalibrated_fallback"
    assert resp.state_recommendation == "verification_uncertain"
    assert "uncalibrated_domain_profile" in resp.checks_failed


@pytest.mark.asyncio
async def test_unreachable_verifier_fails_explicitly(monkeypatch):
    """Unreachable neural verifier returns verification_uncertain, never silent pass."""
    monkeypatch.delenv("VERIFIER_URL", raising=False)
    req = VerifyRequest(
        task_prompt="Analyze benchmark trade-off",
        candidate_answer="Detailed comparison across arms.",
        claim_type="analytical",
        domain_profile="village_code",
    )
    resp = await evaluate_verification_request(req, calibration_profiles=_cal_profiles())
    assert resp.state_recommendation == "verification_uncertain"
    assert resp.outcome == "verification_uncertain"


@pytest.mark.asyncio
async def test_verify_http_route_handlers_with_auth(monkeypatch, tmp_path: Path):
    """Framework-free /v1/verify handlers enforce API keys and return joint_v1 payloads."""
    cal_file = tmp_path / "cal.json"
    cal_file.write_text(json.dumps({"profiles": _cal_profiles()}), encoding="utf-8")
    monkeypatch.setenv("VERIFIER_CALIBRATION_FILE", str(cal_file))
    monkeypatch.setenv("SYSTEM_API_KEY", "test-system-secret")

    health = await verify_route.handle_verify_health()
    assert health["status"] == "ok"
    assert health["calibration_profiles"] == ["village_code"]

    payload = VerifyRequest(
        task_prompt="Run script",
        candidate_answer="Executed cleanly with output digest verified.",
        claim_type="deterministic",
        domain_profile="village_code",
        execution_evidence=ExecutionEvidenceInput(
            exit_code=0,
            timed_out=False,
            masking_flags=[],
            input_tampered=False,
            stdout_sha256="a" * 64,
            stderr_sha256="b" * 64,
            duration_ms=50,
        ),
    )

    monkeypatch.setattr(verify_route, "_extract_api_key", lambda req: "")
    status_unauth, _ = await verify_route.handle_verify_claim(payload, SimpleNamespace(headers={}))
    assert status_unauth == 401

    monkeypatch.setattr(verify_route, "_extract_api_key", lambda req: "test-system-secret")
    status_ok, body_ok = await verify_route.handle_verify_claim(payload, SimpleNamespace(headers={}))
    assert status_ok == 200
    assert body_ok["schema_version"] == "joint_v1"
    assert body_ok["state_recommendation"] == "result_verified"


def test_verifier_server_optional_token_and_digest(tmp_path: Path):
    """verifier_server computes deterministic model_sha256 and enforces VERIFIER_INTERNAL_TOKEN."""
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"model_type": "olmo"}', encoding="utf-8")

    digest = compute_model_digest(str(model_dir))
    assert len(digest) == 64
    assert digest == compute_model_digest(str(model_dir))

    assert verify_internal_token("", internal_token="") is True
    assert verify_internal_token("", internal_token="secret-verifier-token") is False
    assert verify_internal_token("Bearer wrong", internal_token="secret-verifier-token") is False
    assert verify_internal_token("Bearer secret-verifier-token", internal_token="secret-verifier-token") is True


def test_offline_calibrate_verifier():
    """Offline calibration produces valid ECE, AUROC, FAR, FRR, and thresholds."""
    records = [
        {"domain": "village_ops", "score": 0.92, "label": 1},
        {"domain": "village_ops", "score": 0.88, "label": 1},
        {"domain": "village_ops", "score": 0.81, "label": 1},
        {"domain": "village_ops", "score": 0.45, "label": 0},
        {"domain": "village_ops", "score": 0.15, "label": 0},
        {"domain": "village_ops", "score": 0.08, "label": 0},
    ]
    out = calibrate_records(records, method="temperature", max_far=0.05)
    assert out["schema_version"] == "joint_v1"
    prof = out["profiles"]["village_ops"]
    assert prof["auroc"] == 1.0
    assert 0.0 <= prof["ece"] <= 1.0
    assert 0.0 <= prof["far"] <= 0.05
    assert prof["tau_block"] <= prof["tau_pass"]
