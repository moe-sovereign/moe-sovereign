"""Orchestrator-side view of host power state: prefer awake nodes, wake on demand.

The admin-side controller (``services.host_controller``) owns power actions.  The
orchestrator only *reads* ``moe:host_state:<id>`` and *asks* for a wake via
``moe:host_wake_request:<id>``; it never touches a BMC, SSH key or password.

Policy (decided with the operator): a request that can be served by an awake
node is routed there and does **not** wake anything; a sleeping host is woken
only when the requested model is available nowhere else, and the request waits
at most for its remaining deadline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

HOST_STATE_KEY = "moe:host_state:{}"
WAKE_REQUEST_KEY = "moe:host_wake_request:{}"
INSTANCE_HOST_KEY = "moe:instance_host"
INSTANCE_MODELS_KEY = "moe:instance_models:{}"

# States in which a node cannot serve requests right now.
ASLEEP_STATES = frozenset({"sleeping", "stopping", "waking", "wake_failed"})
WAKE_REQUEST_TTL_S = 120
POLL_INTERVAL_S = 2.0


class HostAsleepError(RuntimeError):
    """The node's host is not serving and did not come up within the allowed time."""

    def __init__(self, node: str, state: str):
        super().__init__(f"host of node '{node}' is {state}")
        self.node, self.state = node, state


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)


async def node_host(redis_cli: Any, node: str) -> Optional[str]:
    if redis_cli is None:
        return None
    try:
        return _text(await redis_cli.hget(INSTANCE_HOST_KEY, node))
    except Exception:  # noqa: BLE001 - power state is advisory, never fatal
        return None


async def node_state(redis_cli: Any, node: str) -> Optional[str]:
    """Power state of the node's host; None when unmanaged or unknown to Valkey."""
    host_id = await node_host(redis_cli, node)
    if not host_id:
        return None
    try:
        raw = _text(await redis_cli.get(HOST_STATE_KEY.format(host_id)))
        return json.loads(raw).get("state") if raw else None
    except Exception:  # noqa: BLE001
        return None


async def cached_models(redis_cli: Any, node: str) -> Optional[list[str]]:
    """Last known model names of a node; None when nothing is cached."""
    if redis_cli is None:
        return None
    try:
        raw = _text(await redis_cli.get(INSTANCE_MODELS_KEY.format(node)))
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None


async def prefer_awake(redis_cli: Any, nodes: list[str], model: str) -> list[str]:
    """Drop sleeping nodes unless the model is available nowhere else.

    Unknown power state counts as awake (today's behaviour).  A node without a
    model cache is assumed to be able to serve the model.
    """
    if redis_cli is None or len(nodes) < 2:
        return nodes
    states = {n: await node_state(redis_cli, n) for n in nodes}
    awake = [n for n in nodes if states[n] not in ASLEEP_STATES]
    if len(awake) == len(nodes):
        return nodes

    async def serves(node: str) -> bool:
        models = await cached_models(redis_cli, node)
        return models is None or model in models

    awake_serving = [n for n in awake if await serves(n)]
    if awake_serving:
        return awake_serving
    asleep_serving = [n for n in nodes if n not in awake and await serves(n)]
    return asleep_serving or nodes


async def ensure_awake(redis_cli: Any, node: str, *, timeout_s: float,
                       poll_s: float = POLL_INTERVAL_S, sleep=asyncio.sleep,
                       clock=time.monotonic) -> None:
    """Make sure the node's host is serving, waking it if needed.

    Raises :class:`HostAsleepError` when the host is still down after
    ``timeout_s`` (already the smaller of boot timeout and request budget).
    """
    state = await node_state(redis_cli, node)
    if state not in ASLEEP_STATES:
        return
    host_id = await node_host(redis_cli, node)
    deadline = clock() + max(0.0, timeout_s)
    while True:
        if state in ("sleeping", "wake_failed"):
            try:
                await redis_cli.set(WAKE_REQUEST_KEY.format(host_id), "1",
                                    ex=WAKE_REQUEST_TTL_S, nx=True)
            except Exception:  # noqa: BLE001
                logger.warning("wake request for %s could not be stored", host_id)
        if clock() >= deadline:
            raise HostAsleepError(node, state or "unknown")
        await sleep(min(poll_s, max(0.0, deadline - clock())))
        state = await node_state(redis_cli, node)
        if state not in ASLEEP_STATES:
            return


async def wake_budget_s(redis_cli: Any, node: str, request_state: Optional[dict]) -> float:
    """Seconds the request may wait: boot timeout of the host, capped by the request deadline."""
    boot = 900.0
    host_id = await node_host(redis_cli, node)
    if host_id:
        try:
            raw = _text(await redis_cli.hget("moe:hosts", host_id))
            boot = float(json.loads(raw).get("boot_timeout_s") or boot) if raw else boot
        except Exception:  # noqa: BLE001
            pass
    from services.deadline import remaining_timeout

    return remaining_timeout(request_state, boot, stage="host-wake")
