"""MoE API-key verification for mcp-knowledge (fail-closed)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time

from mcp.server.auth.provider import AccessToken

logger = logging.getLogger("moe-knowledge.auth")

_CACHE_TTL_S = 30.0


def _db_lookup(key_hash: str):
    """Sync Postgres fallback (runs in a worker thread)."""
    import psycopg
    dsn = os.getenv("MOE_USERDB_URL", "")
    if not dsn:
        return None
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ak.user_id, ak.id, u.username "
                "FROM api_keys ak JOIN users u ON u.id = ak.user_id "
                "WHERE ak.key_hash=%s AND ak.is_active=TRUE AND u.is_active=TRUE",
                (key_hash,),
            )
            row = cur.fetchone()
            if not row:
                return None
            uid, kid, uname = row
            cur.execute(
                "SELECT resource_type, resource_id FROM permissions WHERE user_id=%s",
                (uid,),
            )
            perms: dict = {}
            for rt, ri in cur.fetchall():
                perms.setdefault(rt, []).append(ri)
    return {
        "user_id": uid, "key_id": kid, "username": uname,
        "permissions_json": json.dumps(perms), "is_active": "1",
    }


class MoeKeyVerifier:
    """TokenVerifier: MoE API key -> Valkey user cache -> AccessToken."""

    def __init__(self):
        self._redis = None
        self._cache: dict = {}

    async def _get_redis(self):
        if self._redis is None:
            import redis.asyncio as aioredis
            self._redis = aioredis.from_url(
                os.getenv("REDIS_URL", ""), decode_responses=True,
                socket_connect_timeout=3, socket_timeout=3,
            )
        return self._redis

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token or not token.startswith("moe-sk-"):
            return None
        key_hash = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        cached = self._cache.get(key_hash)
        if cached and now - cached[0] < _CACHE_TTL_S:
            return cached[1]
        data = None
        try:
            r = await self._get_redis()
            data = await r.hgetall(f"user:apikey:{key_hash}")
        except Exception as exc:
            logger.warning("valkey auth lookup failed: %s", exc)
        if not data or data.get("is_active") != "1":
            try:
                data = await asyncio.to_thread(_db_lookup, key_hash)
            except Exception as exc:
                logger.warning("db auth fallback failed: %s", exc)
                data = None
        result = None
        if data and data.get("is_active") == "1" and data.get("user_id"):
            try:
                perms = json.loads(data.get("permissions_json") or "{}")
            except Exception:
                perms = {}
            uid = data["user_id"]
            from mcp_knowledge.tenancy import build_tenant_ids
            result = AccessToken(
                token=token,
                client_id=data.get("key_id") or key_hash[:12],
                scopes=["knowledge:read"],
                subject=uid,
                claims={
                    "tenant_ids": build_tenant_ids(uid, perms),
                    "username": data.get("username", ""),
                },
            )
        self._cache[key_hash] = (now, result)
        return result
