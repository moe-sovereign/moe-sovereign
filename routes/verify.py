"""HTTP routes for the joint_v1 standalone Verification API (/v1/verify)."""
from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, HTTPException, Request

from services import answer_verifier as av
from services.auth import _extract_api_key, _validate_api_key
from services.verifier_contract import (
    VerifyRequest,
    VerifyResponse,
    evaluate_verification_request,
    load_calibration_profiles,
)

router = APIRouter(prefix="/v1/verify", tags=["verification"])


class VerificationAuthError(Exception):
    """Framework-free auth error mapped to HTTP 401 by the FastAPI layer."""


async def _require_verified_caller(request: Request) -> dict:
    """Authenticate external callers via standard MoE API key or system key."""
    raw_key = _extract_api_key(request)
    if not raw_key:
        raise VerificationAuthError("Missing API key")
    system_key = os.getenv("SYSTEM_API_KEY", "")
    if system_key and hmac.compare_digest(raw_key, system_key):
        return {"user_id": "system", "is_system": True}
    user_ctx = await _validate_api_key(raw_key)
    if not user_ctx or "error" in user_ctx:
        raise VerificationAuthError("Invalid API key")
    return {"user_id": user_ctx.get("user_id", ""), "is_system": False}


async def handle_verify_health() -> dict:
    """Framework-free handler returning non-secret verifier readiness metadata."""
    profiles = load_calibration_profiles()
    return {
        "status": "ok",
        "schema_version": "joint_v1",
        "verifier_mode": av.verifier_mode(),
        "verifier_configured": av.verifier_config() is not None,
        "calibration_profiles": sorted(profiles.keys()),
    }


async def handle_verify_claim(payload: VerifyRequest, request: Request) -> tuple[int, dict]:
    """Framework-free handler enforcing auth and running evaluate_verification_request."""
    try:
        await _require_verified_caller(request)
    except VerificationAuthError as exc:
        return 401, {"detail": str(exc)}
    resp = await evaluate_verification_request(payload)
    return 200, resp.model_dump(mode="json")


@router.get("/health")
async def verify_health():
    """Report non-secret verifier readiness and loaded calibration profile names."""
    return await handle_verify_health()


@router.post("", response_model=VerifyResponse)
async def verify_claim_endpoint(payload: VerifyRequest, request: Request):
    """Evaluate a claim or execution result and return a joint_v1 verification recommendation."""
    status, body = await handle_verify_claim(payload, request)
    if status != 200:
        raise HTTPException(status_code=status, detail=body.get("detail", "Unauthorized"))
    return body
