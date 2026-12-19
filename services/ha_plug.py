"""Switched socket of a host, driven through Home Assistant's REST API.

Deliberately narrow: only the ``switch`` domain, only ``turn_on`` / ``turn_off`` and
reading the state.  The long-lived token is passed in (decrypted by the caller), sent
only as a bearer header and never logged or returned.
"""

from __future__ import annotations

import re
from typing import Any, Optional

import httpx

ENTITY_RE = re.compile(r"^switch\.[a-z0-9_]{1,80}$")
TIMEOUT_S = 10.0


class PlugError(RuntimeError):
    """Socket call failed; the message never contains the token or the URL."""


def _check(entity_id: str) -> None:
    if not ENTITY_RE.match(entity_id or ""):
        raise PlugError("entity must be a switch.* entity id")


def _client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


async def get_state(ha_url: str, token: str, entity_id: str, *, client: Optional[Any] = None) -> str:
    """Return ``on`` / ``off`` (or ``unavailable`` / ``unknown``) for the socket."""
    _check(entity_id)
    base = ha_url.rstrip("/")
    try:
        async with (client or _client(TIMEOUT_S)) as c:
            r = await c.get(f"{base}/api/states/{entity_id}", headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            raise PlugError(f"Home Assistant answered HTTP {r.status_code}")
        return str(r.json().get("state", "unknown"))
    except PlugError:
        raise
    except Exception as exc:  # noqa: BLE001 - never leak URL/token through the exception text
        raise PlugError(f"Home Assistant not reachable ({type(exc).__name__})") from None


async def _service(service: str, ha_url: str, token: str, entity_id: str, client: Optional[Any]) -> None:
    _check(entity_id)
    base = ha_url.rstrip("/")
    try:
        async with (client or _client(TIMEOUT_S)) as c:
            r = await c.post(f"{base}/api/services/switch/{service}",
                             headers={"Authorization": f"Bearer {token}"}, json={"entity_id": entity_id})
        if r.status_code not in (200, 201):
            raise PlugError(f"Home Assistant answered HTTP {r.status_code}")
    except PlugError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PlugError(f"Home Assistant not reachable ({type(exc).__name__})") from None


async def turn_on(ha_url: str, token: str, entity_id: str, *, client: Optional[Any] = None) -> None:
    await _service("turn_on", ha_url, token, entity_id, client)


async def turn_off(ha_url: str, token: str, entity_id: str, *, client: Optional[Any] = None) -> None:
    await _service("turn_off", ha_url, token, entity_id, client)
