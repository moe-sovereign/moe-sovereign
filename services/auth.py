"""
services/auth.py — API key and OIDC token validation.

Single source of truth for all authentication logic. Used by:
  - routes/* handlers (direct import, no lazy trick needed)
  - main.py (chat completions, rate limiting, usage tracking)

JWKS cache (_jwks_cache, _cache_lock) is module-level state here —
it is purely auth-scoped and does not belong in state.py.
"""

import hashlib
import json
import logging
import os
import threading
import time
from typing import Optional

import httpx
from fastapi import HTTPException, Request

import state
from config import OIDC_ENABLED, OIDC_JWKS_URL, OIDC_CLIENT_ID, OIDC_ISSUER
from metrics import PROM_BUDGET_EXCEEDED

logger = logging.getLogger("MOE-SOVEREIGN")

# JWKS cache: (keys_dict, fetched_at_monotonic)
_jwks_cache: tuple = (None, 0.0)
_cache_lock  = threading.Lock()


# ---------------------------------------------------------------------------
# DB fallback key lookup (also used by integration tests directly)
# ---------------------------------------------------------------------------

async def _db_fallback_key_lookup(key_hash: str) -> Optional[dict]:
    """Fallback: validate API key directly from Postgres on Valkey cache miss."""
    try:
        if state._userdb_pool is None:
            return None
        import psycopg  # noqa — only needed at call time
        from psycopg.rows import dict_row
        async with state._userdb_pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT ak.*, u.is_active AS user_active, u.id AS uid "
                    "FROM api_keys ak JOIN users u ON ak.user_id = u.id "
                    "WHERE ak.key_hash=%s AND ak.is_active=TRUE AND u.is_active=TRUE",
                    (key_hash,),
                )
                row = await cur.fetchone()
        if not row:
            return None
        user_id = row["user_id"]
        try:
            from admin_ui.database import sync_user_to_redis as _sync
            await _sync(user_id)
        except Exception as _sync_err:
            logger.warning("sync_user_to_redis failed for user %s: %s", user_id, _sync_err)
        if state.redis_client:
            data = await state.redis_client.hgetall(f"user:apikey:{key_hash}")
            if data and data.get("is_active") == "1":
                return data
        # Redis unavailable or sync failed — build a minimal auth dict from the
        # DB row so startup-window requests and cache-miss keys don't 401.
        logger.warning(
            "auth: Valkey unavailable — serving minimal fallback context for user %s "
            "(permissions, CC profiles, templates and budget checks NOT applied this request)",
            user_id,
        )
        return {
            "user_id":          user_id,
            "username":         row.get("username") or row.get("user_id", ""),
            "is_active":        "1",
            "permissions_json": "{}",
            "key_id":           row.get("id", ""),
            "budget_daily":     "",
            "budget_monthly":   "",
            "budget_total":     "",
            "budget_type":      "subscription",
            "budget_cost_factor": "1.0",
            "user_templates_json":  "{}",
            "user_cc_profiles_json": "{}",
            "user_connections_json": "{}",
            "user_model_groups_json": "[]",
            "default_cc_profile_id": "",
            "key_cc_profile_id": "",
            "native_context_mode": row.get("native_context_mode") or "",
            "dynamic_routing":  "1" if row.get("dynamic_routing") else "0",
            "local_only_routing": "1" if row.get("local_only_routing") else "0",
            "free_only": "1" if row.get("free_only") else "0",
        }
    except Exception as e:
        logger.warning("DB fallback auth error: %s", e)
        return None


# ---------------------------------------------------------------------------
# JWKS + OIDC
# ---------------------------------------------------------------------------

async def _fetch_jwks() -> Optional[dict]:
    """Fetch and cache JWKS from Authentik (10 min TTL)."""
    global _jwks_cache
    with _cache_lock:
        keys, fetched_at = _jwks_cache
    if keys and (time.time() - fetched_at) < 600:
        return keys
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(OIDC_JWKS_URL)
            if r.status_code == 200:
                with _cache_lock:
                    _jwks_cache = (r.json(), time.time())
                return r.json()
    except Exception as e:
        logger.warning("JWKS fetch failed: %s", e)
    return keys


async def _validate_oidc_token(token: str) -> Optional[dict]:
    """Validate an OIDC JWT from Authentik and return user context dict."""
    if not OIDC_ENABLED:
        return None
    try:
        import jwt as _jwt
        jwks = await _fetch_jwks()
        if not jwks:
            return None
        header = _jwt.get_unverified_header(token)
        kid = header.get("kid")
        key = None
        for k in jwks.get("keys", []):
            if k.get("kid") == kid or kid is None:
                key = _jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(k))
                break
        if key is None:
            return None
        payload = _jwt.decode(
            token, key=key, algorithms=["RS256"],
            audience=OIDC_CLIENT_ID, issuer=OIDC_ISSUER,
        )
        username = payload.get("preferred_username") or payload.get("sub", "")
        email    = payload.get("email", "")
        groups   = payload.get("groups", [])
        is_admin = "moe-admins" in groups
        try:
            if state._userdb_pool is not None:
                from psycopg.rows import dict_row
                async with state._userdb_pool.connection() as conn:
                    async with conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(
                            "SELECT * FROM users WHERE username=%s OR email=%s LIMIT 1",
                            (username, email),
                        )
                        local = await cur.fetchone()
                if local:
                    return {
                        "user_id":        local["id"],
                        "username":       local["username"],
                        "is_admin":       bool(local.get("is_admin", is_admin)),
                        "budget_daily":   None,
                        "budget_monthly": None,
                        "is_active":      "1",
                        "auth_method":    "oidc",
                    }
        except Exception:
            pass
        return {
            "user_id":        hashlib.sha256(
                f"oidc:{payload.get('sub', username)}".encode()
            ).hexdigest()[:32],
            "username":       username,
            "is_admin":       is_admin,
            "budget_daily":   None,
            "budget_monthly": None,
            "is_active":      "1",
            "auth_method":    "oidc",
        }
    except Exception as e:
        logger.debug("OIDC token validation failed: %s", e)
        return None


async def _validate_api_key(raw_key: str) -> Optional[dict]:
    """Validate API key or OIDC JWT. Returns user-dict or {"error": "..."}."""
    if not raw_key:
        return {"error": "invalid_key"}
    if OIDC_ENABLED and not raw_key.startswith("moe-sk-"):
        # Anthropic OAuth tokens (sk-ant-oat...) arrive here when a Claude Code
        # client has `claude login` active and ANTHROPIC_API_KEY is not set or
        # CC ignores it. We try OIDC first, but if the JWKS server is unreachable
        # we log a clear warning so the admin can diagnose the rejection.
        if raw_key.startswith("sk-ant-"):
            logger.warning(
                "auth: rejected Anthropic OAuth/session token (sk-ant-...). "
                "Client must configure ANTHROPIC_API_KEY=moe-sk-... and run "
                "`claude logout` so the moe-sk- key is used for authentication. "
                "Key prefix: %.20s...", raw_key,
            )
            return {"error": "invalid_key"}
        oidc_ctx = await _validate_oidc_token(raw_key)
        if oidc_ctx:
            return oidc_ctx
        logger.warning(
            "auth: non-moe-sk- key rejected (OIDC validation failed or OIDC disabled). "
            "Key prefix: %.16s...", raw_key,
        )
        return {"error": "invalid_key"}
    if not raw_key.startswith("moe-sk-"):
        return {"error": "invalid_key"}
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    try:
        # Redis may be None during the startup window before lifespan completes.
        # Fall through to DB immediately instead of rejecting valid keys.
        if state.redis_client is None:
            data = await _db_fallback_key_lookup(key_hash)
        else:
            try:
                data = await state.redis_client.hgetall(f"user:apikey:{key_hash}")
            except Exception:
                data = {}
            if not data or data.get("is_active") != "1":
                data = await _db_fallback_key_lookup(key_hash)
        if not data:
            return {"error": "invalid_key"}
        from datetime import date
        today = date.today().strftime("%Y-%m-%d")
        month = date.today().strftime("%Y-%m")
        uid   = data.get("user_id", "")
        r     = state.redis_client
        if r and data.get("budget_daily"):
            used = int(await r.get(f"user:{uid}:tokens:daily:{today}") or 0)
            if used >= int(data["budget_daily"]):
                PROM_BUDGET_EXCEEDED.labels(user_id=uid, limit_type="daily").inc()
                return {"error": "budget_exceeded", "limit_type": "daily"}
        if r and data.get("budget_monthly"):
            used = int(await r.get(f"user:{uid}:tokens:monthly:{month}") or 0)
            if used >= int(data["budget_monthly"]):
                PROM_BUDGET_EXCEEDED.labels(user_id=uid, limit_type="monthly").inc()
                return {"error": "budget_exceeded", "limit_type": "monthly"}
        if r and data.get("budget_total"):
            used = int(await r.get(f"user:{uid}:tokens:total") or 0)
            if used >= int(data["budget_total"]):
                PROM_BUDGET_EXCEEDED.labels(user_id=uid, limit_type="total").inc()
                return {"error": "budget_exceeded", "limit_type": "total"}
        if uid and state._userdb_pool is not None:
            try:
                from admin_ui.database import get_user_teams as _get_user_teams
                from admin_ui.database import check_team_budget as _check_team_budget
                for _team_id in await _get_user_teams(uid):
                    _ok, _reason = await _check_team_budget(_team_id, 0)
                    if not _ok:
                        PROM_BUDGET_EXCEEDED.labels(user_id=uid, limit_type="team").inc()
                        return {"error": "budget_exceeded", "limit_type": "team",
                                "team_id": _team_id, "message": _reason}
            except Exception as _be:
                logger.debug("Team budget check skipped: %s", _be)
        return data
    except Exception as e:
        logger.warning("Auth error: %s", e)
        return {"error": "invalid_key"}


def _extract_api_key(request: Request) -> Optional[str]:
    """Extract API key from x-api-key, anthropic-api-key, or Authorization header.

    Priority order (highest to lowest):
    1. x-api-key — explicit MoE Sovereign key, always wins
    2. anthropic-api-key — Anthropic SDK canonical header (same semantics as x-api-key)
    3. Authorization: Bearer moe-sk-... — moe-sk- keys via Bearer are fine
    4. Authorization: Bearer sk-ant-oat... — Anthropic OAuth tokens, logged as warning

    This order matters: Claude Code clients that are also logged in via
    `claude login` may send their Anthropic OAuth token (`sk-ant-oat...`)
    in Authorization: Bearer. When ANTHROPIC_API_KEY=moe-sk-... is also set,
    CC sends it as x-api-key (SDK header), so x-api-key always wins.

    If only a Bearer token is present and it looks like an Anthropic OAuth token,
    we still return it — _validate_api_key will reject it with a clear log message
    instead of silently failing after an unreachable JWKS endpoint.
    """
    # 1. x-api-key (highest priority — explicit MoE Sovereign key)
    api_key = request.headers.get("x-api-key", "").strip()
    if api_key:
        return api_key
    # 2. anthropic-api-key (Anthropic SDK canonical header)
    api_key = request.headers.get("anthropic-api-key", "").strip()
    if api_key:
        return api_key
    # 3 & 4. Authorization: Bearer
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token.startswith("sk-ant-"):
            # Anthropic OAuth / session token — will be rejected by _validate_api_key
            # Log as debug so the rejection is traceable in logs
            logger.debug(
                "auth: received Anthropic OAuth token (sk-ant-...) — "
                "rejected (not a moe-sk- key). Configure ANTHROPIC_API_KEY=moe-sk-... "
                "or run `claude logout` on the client to suppress this."
            )
        return token
    return None


async def require_admin_or_system(raw_request: Request) -> dict:
    """FastAPI dependency for internal /v1/admin/* routes.

    These are administrative operations (backup, ontology healer control,
    RLSF trigger, document ingestion) meant to be called only by moe-admin,
    never by an end-user client. The core container publishes its port on
    all interfaces, so relying on network placement alone is not sufficient —
    see the 2026-09-11 review report. Requires either SYSTEM_API_KEY or a
    user API key whose account has is_admin set.

    is_admin comes from admin_ui/database.py::sync_user_to_redis ("1" for admins,
    empty otherwise). A key cached before that field existed is treated as a plain
    user until its cache entry is rewritten (key or user change, or 24 h expiry);
    the minimal fallback context used while Valkey is down never carries it.
    """
    raw_key = _extract_api_key(raw_request)
    if not raw_key:
        raise HTTPException(status_code=401, detail="Unauthorized")
    sys_key = os.environ.get("SYSTEM_API_KEY", "").strip()
    if sys_key and raw_key == sys_key:
        return {"is_admin": True, "auth_via": "system_key"}
    user_ctx = await _validate_api_key(raw_key)
    if "error" in user_ctx:
        raise HTTPException(status_code=401, detail=user_ctx["error"])
    if not user_ctx.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user_ctx


async def require_user_or_system(raw_request: Request) -> dict:
    """FastAPI dependency: any valid API key (user or SYSTEM_API_KEY), else 401.

    Returns {"user_id": str, "is_system": bool}. Use it for routes that write on
    behalf of a user; the user id becomes the tenant of what is written.
    """
    raw_key = _extract_api_key(raw_request)
    if not raw_key:
        raise HTTPException(status_code=401, detail="Unauthorized")
    sys_key = os.environ.get("SYSTEM_API_KEY", "").strip()
    if sys_key and raw_key == sys_key:
        return {"user_id": "system", "is_system": True}
    user_ctx = await _validate_api_key(raw_key)
    if not user_ctx or "error" in user_ctx:
        raise HTTPException(status_code=401, detail=(user_ctx or {}).get("error", "Unauthorized"))
    return {"user_id": user_ctx.get("user_id", ""), "is_system": False}


def _extract_session_id(request: Request) -> Optional[str]:
    """Extract or derive a session ID for semantic memory continuity.

    Priority: explicit headers → conversation fingerprint (hash of first 3 user messages).
    Supported explicit headers: x-claude-code-session-id, x-stainless-session-id,
    x-session-id, x-conversation-id, x-request-id.
    """
    import json as _json
    import hashlib as _hashlib
    h = request.headers
    explicit = (
        h.get("x-claude-code-session-id") or h.get("x-stainless-session-id") or
        h.get("x-session-id") or h.get("x-conversation-id") or h.get("x-request-id")
    )
    if explicit:
        return explicit
    try:
        body_bytes = request.state._body if hasattr(request.state, "_body") else None
        if body_bytes:
            body = _json.loads(body_bytes)
            user_msgs = [
                str(m.get("content", ""))[:200]
                for m in body.get("messages", []) if m.get("role") == "user"
            ][:3]
            if user_msgs:
                user_id = request.state.user_id if hasattr(request.state, "user_id") else ""
                seed = user_id + "".join(user_msgs)
                fp = _hashlib.sha256(seed.encode()).hexdigest()[:24]
                return f"fp-{fp}"
    except Exception:
        pass
    return None
