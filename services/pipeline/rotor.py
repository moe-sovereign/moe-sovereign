"""Rotor: spread every request of one session over the free models of all the owner's API connections.

Free tiers have small quotas per provider. A client such as OpenCode talks to one model id; the rotor makes
that one id draw on all free quotas at once:

* ``moe-rotor``            diverse: any free model of any connection,
* ``<model>@rotor``        same model: only the providers that offer this model (recognised by architecture
                           and size first, then by name and context window, see services/model_identity.py).

Per request the rotor takes the least recently used free model that is not cooling down, forwards the
request unchanged (tools, streaming, tool results) through ``forward_native`` and, when the provider
refuses (rate limit, model missing, overloaded, payment required), puts that model on a cooldown and
tries the next one. The conversation stays with the client, so a switch of model between two turns is
invisible to it.

Only models the owner flagged free are ever used, and only on connections with the chat-completions
protocol, so a rotor session cannot spend money.
"""
from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Optional

from starlette.responses import JSONResponse

from services import model_groups, model_identity
from services.free_policy import entry_is_free

logger = logging.getLogger("MOE-SOVEREIGN")

ROTOR_MODEL = "moe-rotor"
ROTOR_NODE = "rotor"
MAX_ATTEMPTS = 4
ATTEMPT_TIMEOUT_S = 60.0           # a free model that does not answer within this is skipped
SUPPORTED_API_TYPES = model_groups.SUPPORTED_API_TYPES
is_chat_model = model_groups.is_chat_model

# Cooldowns in seconds by what the provider said.
COOLDOWN_RATE_LIMIT = (60, 1800)   # (first, cap); doubles with each consecutive refusal
COOLDOWN_NOT_FOUND = 3600
COOLDOWN_AUTH = 3600
COOLDOWN_PAYMENT = 86400
COOLDOWN_UNAVAILABLE = 300
COOLDOWN_BAD_REQUEST = 60


@dataclass
class Candidate:
    conn: str
    model: str                                   # the provider's own id
    entry: dict
    endpoint: dict
    fp: model_identity.Fingerprint
    key: str = field(init=False)

    def __post_init__(self):
        self.key = f"{self.conn}|{self.model}"

    @property
    def tags(self) -> set:
        return {str(t).lower() for t in self.entry.get("tags") or []}


def parse_request(model: str) -> Optional[tuple]:
    """``("diverse", "")`` for ``moe-rotor``, ``("same", base)`` for ``base@rotor``, else ``None``."""
    if model == ROTOR_MODEL:
        return ("diverse", "")
    base, sep, node = (model or "").rpartition("@")
    if sep and node == ROTOR_NODE and base:
        return ("same", base)
    return None


# ── pool ────────────────────────────────────────────────────────────────────────

def build_pool(user_ctx: dict, *, egress_ok=lambda endpoint: True, free_only: bool = True) -> list[Candidate]:
    """Models of the owner's chat-completions connections that can be called at all.

    The Rotor uses only models flagged free (``free_only``); a model group may allow paid models too."""
    try:
        connections = json.loads(user_ctx.get("user_connections_json") or "{}")
    except (ValueError, TypeError):
        return []
    pool: list[Candidate] = []
    for conn, cfg in connections.items():
        if (cfg or {}).get("api_type", "openai") not in SUPPORTED_API_TYPES:
            continue
        for entry in cfg.get("models_cache") or []:
            if not isinstance(entry, dict) or (free_only and not entry_is_free(entry)) or not entry.get("id") \
                    or not is_chat_model(entry["id"]):
                continue
            last = entry.get("probe_last") or {}
            if last.get("error_class") in ("not_found", "bad_request"):
                continue                         # the account has no such model: do not waste a call
            model = entry["id"].rsplit("@", 1)[0]
            endpoint = {"model": model, "node": conn, "url": cfg["url"], "token": cfg.get("api_key") or "ollama",
                        "api_type": cfg.get("api_type", "openai"), "timeout": ATTEMPT_TIMEOUT_S,
                        "rate_limit_config": cfg.get("rate_limit_config") or {}, "_user_conn": True}
            if not egress_ok(endpoint):
                continue
            pool.append(Candidate(conn, model, entry, endpoint,
                                  model_identity.fingerprint(model, context=entry.get("context_window"))))
    return pool


def same_model_pool(pool: list[Candidate], base_model: str) -> list[Candidate]:
    """Members of ``pool`` that are the model ``base_model`` (any spelling)."""
    context = next((c.entry.get("context_window") for c in pool
                    if c.model == base_model or c.model.lower() == base_model.lower()), None)
    wanted = model_identity.fingerprint(base_model, context=context)
    return [c for c in pool if model_identity.match(wanted, c.fp)]


def groups(pool: list[Candidate]) -> list[tuple]:
    """Models that at least two connections offer free, as ``(representative id, [connections])``."""
    by_key: dict = {}
    for cand in pool:
        by_key.setdefault(model_identity.group_key(cand.fp), []).append(cand)
    out = []
    for members in by_key.values():
        conns = sorted({m.conn for m in members})
        if len(conns) >= 2:
            out.append((sorted(m.model for m in members)[0], conns))
    return sorted(out)


# ── state: cooldowns and least-recently-used ───────────────────────────────────

class RotorState:
    """Cooldowns and last use per (user, connection, model). Valkey when available, else this process."""

    def __init__(self):
        self._mem: dict = {}

    @staticmethod
    def _client():
        try:
            import state
        except ImportError:
            return None
        return getattr(state, "redis_client", None)

    async def _get(self, key: str) -> Optional[str]:
        cli = self._client()
        if cli is not None:
            try:
                val = await cli.get(key)
                return val.decode() if isinstance(val, bytes) else val
            except Exception:  # noqa: BLE001
                pass
        item = self._mem.get(key)
        if item and (item[1] is None or item[1] > time.time()):
            return item[0]
        return None

    async def _set(self, key: str, value: str, ttl: Optional[int]) -> None:
        cli = self._client()
        if cli is not None:
            try:
                await cli.set(key, value, ex=ttl)
                return
            except Exception:  # noqa: BLE001
                pass
        self._mem[key] = (value, time.time() + ttl if ttl else None)

    async def cooling_until(self, user: str, cand: Candidate) -> float:
        val = await self._get(f"moe:rotor:cool:{user}:{cand.key}")
        try:
            return float(val) if val else 0.0
        except ValueError:
            return 0.0

    async def cool(self, user: str, cand: Candidate, seconds: int) -> None:
        if seconds > 0:
            await self._set(f"moe:rotor:cool:{user}:{cand.key}", str(time.time() + seconds), int(seconds) + 5)

    async def report_payment(self, user: str, cand: Candidate) -> None:
        """Evidence for the daily list update: the provider refused this model for payment (costs nothing to learn)."""
        await self._set(f"moe:rotor:paid:{user}:{cand.key}", str(int(time.time())), 7 * 86400)

    async def refusals(self, user: str, cand: Candidate) -> int:
        try:
            return int(await self._get(f"moe:rotor:fail:{user}:{cand.key}") or 0)
        except ValueError:
            return 0

    async def set_refusals(self, user: str, cand: Candidate, n: int) -> None:
        await self._set(f"moe:rotor:fail:{user}:{cand.key}", str(n), 3600)

    async def last_used(self, user: str, cand: Candidate) -> float:
        try:
            return float(await self._get(f"moe:rotor:last:{user}:{cand.key}") or 0)
        except ValueError:
            return 0.0

    async def touch(self, user: str, cand: Candidate) -> None:
        await self._set(f"moe:rotor:last:{user}:{cand.key}", str(time.time()), 86400)


STATE = RotorState()


# ── request shape ───────────────────────────────────────────────────────────────

def request_needs(body: dict) -> dict:
    """What the request demands of a model: tools, images, and a rough size in tokens."""
    messages = body.get("messages") or []
    vision = any(isinstance(m.get("content"), list) and any(isinstance(p, dict) and p.get("type") == "image_url"
                                                           for p in m["content"]) for m in messages if isinstance(m, dict))
    try:
        size = len(json.dumps(messages, ensure_ascii=False)) // 3
    except (TypeError, ValueError):
        size = 0
    out = int(body.get("max_tokens") or body.get("max_completion_tokens") or 0)
    return {"tools": bool(body.get("tools")), "vision": vision, "tokens": size + out}


async def pick(cands: list[Candidate], user: str, needs: dict, exclude: set, state: RotorState = None,
               rng: random.Random = random) -> Optional[Candidate]:
    """Least recently used candidate that is not cooling down and fits the request."""
    state = state or STATE
    now = time.time()
    live = []
    for cand in cands:
        if cand.key in exclude or await state.cooling_until(user, cand) > now:
            continue
        live.append(cand)
    if not live:
        return None
    if needs.get("vision"):
        vision = [c for c in live if "vision" in c.tags]
        live = vision or live
    if needs.get("tools"):
        agentic = [c for c in live if "agentic" in c.tags]
        live = agentic or live
    need = needs.get("tokens") or 0
    if need:
        fits = [c for c in live if not (c.fp.context and c.fp.context < need * 1.1)]
        live = fits or live
    stamped = [(await state.last_used(user, c), rng.random(), c) for c in live]
    return min(stamped, key=lambda t: (t[0], t[1]))[2]


async def soonest_ready(cands: list[Candidate], user: str, state: RotorState = None) -> int:
    state = state or STATE
    now = time.time()
    waits = [max(0.0, await state.cooling_until(user, c) - now) for c in cands]
    return int(min(waits)) + 1 if waits else 0


# ── failure handling ────────────────────────────────────────────────────────────

def classify(response) -> tuple:
    """(upstream status or None, cooldown seconds, short label) of a failed forward_native response."""
    upstream = None
    try:
        err = (json.loads(response.body) or {}).get("error") or {}
        upstream = err.get("upstream_status")
        code = err.get("code") or ""
    except (ValueError, AttributeError, TypeError):
        code = ""
    status = response.status_code
    retry_after = None
    try:
        retry_after = int(float(response.headers.get("retry-after", "")))
    except (TypeError, ValueError):
        pass
    if status == 429 or upstream == 429:
        return upstream or 429, retry_after, "rate_limited"
    if upstream == 402:
        return 402, COOLDOWN_PAYMENT, "payment_required"
    if upstream in (401, 403):
        return upstream, COOLDOWN_AUTH, "auth"
    if status == 404 or upstream == 404 or code == "model_not_found":
        return 404, COOLDOWN_NOT_FOUND, "not_found"
    if status == 400:
        text = ""
        try:
            text = response.body.decode("utf-8", "ignore").lower()
        except (AttributeError, UnicodeDecodeError):
            pass
        if "only supports" in text or "systemone" in text:      # not a chat model: do not ask again today
            return upstream or 400, COOLDOWN_PAYMENT, "unsupported"
        return upstream or 400, COOLDOWN_BAD_REQUEST, "bad_request"
    return upstream, COOLDOWN_UNAVAILABLE, "unavailable"


async def record_failure(user: str, cand: Candidate, response, state: RotorState = None) -> str:
    state = state or STATE
    _, seconds, label = classify(response)
    if label == "rate_limited":
        first, cap = COOLDOWN_RATE_LIMIT
        n = await state.refusals(user, cand) + 1
        await state.set_refusals(user, cand, n)
        seconds = seconds if seconds else min(cap, first * 2 ** (n - 1))
        seconds = min(max(seconds, 1), 86400)
    await state.cool(user, cand, seconds)
    if label == "payment_required":
        await state.report_payment(user, cand)
    logger.info("rotor: %s -> %s, cooling %ss", cand.key, label, seconds)
    return label


def error_response(status: int, code: str, message: str, retry_after: int = 0) -> JSONResponse:
    headers = {"Retry-After": str(retry_after)} if retry_after else {}
    return JSONResponse({"error": {"message": message, "type": "rotor_error", "code": code}},
                        status_code=status, headers=headers)


# ── entry point ─────────────────────────────────────────────────────────────────

async def dispatch(raw_request, body: dict, user_ctx: dict, permissions: dict, chat_id: str,
                   session_id, mode: str, base_model: str, *, forward=None, state: RotorState = None):
    """Serve one chat-completions request through the rotor."""
    from services.pipeline import native_proxy
    from services.sovereignty import resolve_local_only
    forward = forward or native_proxy.forward_native
    state = state or STATE
    user = user_ctx.get("user_id", "")
    local_only = resolve_local_only(permissions, user_ctx)
    pool = build_pool(user_ctx, egress_ok=lambda ep: native_proxy.egress_allowed(ep, local_only))
    if mode == "same":
        pool = same_model_pool(pool, base_model)
    if not pool:
        what = f"'{base_model}' on at least one connection" if mode == "same" else "on any connection"
        return error_response(404, "rotor_no_free_models",
                              f"No free model {what}. Flag models as free in the connection's Free-model list.")
    return await serve_pool(pool, raw_request, body, user_ctx, permissions, chat_id, session_id, mode,
                            forward=forward, state=state)


async def serve_pool(pool: list[Candidate], raw_request, body: dict, user_ctx: dict, permissions: dict, chat_id: str,
                     session_id, mode: str, *, forward, state: RotorState, headers: Optional[dict] = None,
                     what: str = "free models"):
    """Send the request to the least recently used member of ``pool``; on a refusal cool it down and try the next."""
    user = user_ctx.get("user_id", "")
    needs = request_needs(body)
    exclude: set = set()
    last_error = None
    attempts = []
    for _ in range(MAX_ATTEMPTS):
        cand = await pick(pool, user, needs, exclude, state)
        if cand is None:
            break
        await state.touch(user, cand)
        response = await forward(raw_request, body, dict(cand.endpoint), user_ctx, permissions, chat_id, session_id)
        attempts.append(cand.key)
        if response.status_code < 400:
            response.headers["X-MoE-Rotor-Model"] = f"{cand.model}@{cand.conn}"
            response.headers["X-MoE-Rotor-Mode"] = mode
            response.headers["X-MoE-Rotor-Attempts"] = str(len(attempts))
            for name, value in (headers or {}).items():
                response.headers[name] = value
            return response
        exclude.add(cand.key)
        await record_failure(user, cand, response, state)
        last_error = response
    if last_error is not None and not await soonest_ready(pool, user, state):
        return last_error
    wait = await soonest_ready(pool, user, state)
    if wait:
        return error_response(429, "rotor_all_cooling",
                              f"All {len(pool)} {what} are cooling down after refusals; next one ready in {wait}s.",
                              retry_after=wait)
    return last_error or error_response(503, "rotor_unavailable", f"No member of the {what} could answer.")


async def dispatch_group(raw_request, body: dict, user_ctx: dict, permissions: dict, chat_id: str, session_id,
                         slug: str, *, forward=None, state: RotorState = None):
    """Serve one chat-completions request through the owner's model group ``<slug>@group``."""
    from services.pipeline import native_proxy
    from services.sovereignty import resolve_local_only
    from services import free_policy
    forward = forward or native_proxy.forward_native
    state = state or STATE
    try:
        connections = json.loads(user_ctx.get("user_connections_json") or "{}")
        rows = json.loads(user_ctx.get("user_model_groups_json") or "[]")
    except (ValueError, TypeError):
        connections, rows = {}, []
    group = model_groups.find(model_groups.resolve(connections, rows), slug)
    if group is None or not group.enabled:
        return error_response(404, "group_not_found", f"Model group '{slug}' does not exist or is switched off.")
    # A free-only key can never reach a paid model, whatever the group allows.
    free_only = group.free_only or free_policy.resolve_free_only(permissions, user_ctx)
    local_only = resolve_local_only(permissions, user_ctx)
    members = {m.ref for m in group.members}
    pool = [c for c in build_pool(user_ctx, egress_ok=lambda ep: native_proxy.egress_allowed(ep, local_only),
                                  free_only=free_only) if c.key in members]
    if not pool:
        hint = " Flag models as free in the connection's Free-model list, or allow paid models for this group." \
            if free_only else ""
        return error_response(404, "group_no_models", f"Model group '{slug}' has no model that can be called.{hint}")
    return await serve_pool(pool, raw_request, body, user_ctx, permissions, chat_id, session_id, "group",
                            forward=forward, state=state, headers={"X-MoE-Group": slug},
                            what=f"models of group '{slug}'")
