"""Idle/wake controller for inference hosts (runs inside the ``moe-admin`` container).

Per tick and host it derives the power state, honours wake requests set by the
orchestrator (``moe:host_wake_request:<id>``) and performs the guarded idle
shutdown.  Safety lives in :func:`services.host_power.decide_shutdown`; this
module adds the drain → re-check → shutdown sequence so a request that arrives
between the decision and the power-off aborts the shutdown.

Valkey keys (all values JSON or epoch strings, no secrets, no network data):

* ``moe:host_state:<id>``          {"state", "since", "up_since"}
* ``moe:instance_last_used:<name>`` epoch seconds of the last observed request
  (written by this controller from ``/api/ps`` ``expires_at`` changes; the
  orchestrator may write it too — the newer value wins)
* ``moe:instance_ps_sig:<name>``   last seen {model: expires_at} of an instance
* ``moe:host_wake_request:<id>``   any value, TTL'd, written by the orchestrator
* ``moe:instance_models:<name>``   JSON list of cached model names
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Mapping, Optional

from services import ha_plug
from services import host_power as hp
from services import host_registry as hr

logger = logging.getLogger(__name__)

STATE_KEY = "moe:host_state:{}"
LAST_USED_KEY = "moe:instance_last_used:{}"
PS_SIG_KEY = "moe:instance_ps_sig:{}"
WAKE_REQUEST_KEY = "moe:host_wake_request:{}"
INSTANCE_MODELS_KEY = "moe:instance_models:{}"
PLUG_OFF_DUE_KEY = "moe:host_plug_off_due:{}"   # epoch: socket may be cut after this (host silent since)
WAKE_AT_KEY = "moe:host_wake_at:{}"              # epoch: send the wake command after this (socket was just switched on)
PLUG_RETRY_S = 60.0
PLUG_MAX_TRIES = 5

DRAIN_RECHECK_S = 10.0
WAKE_FAILED_RETRY_S = 120.0
MODEL_REFRESH_S = 300.0


def _base_url(url: str) -> str:
    return url.rstrip("/").removesuffix("/v1")


class HostController:
    """Stateless between ticks except for what lives in Valkey."""

    def __init__(
        self,
        db: Any,
        redis_cli: Any,
        *,
        key_path: str,
        known_hosts: str,
        clock: Callable[[], float] = time.time,
        probe_tcp: Optional[Callable[[str, int], Awaitable[bool]]] = None,
        probe_ps: Optional[Callable[[str, str], Awaitable[Optional[dict]]]] = None,
        fetch_models: Optional[Callable[[str, str], Awaitable[Optional[list]]]] = None,
        shutdown: Optional[Callable[..., Awaitable[tuple[int, str]]]] = None,
        wake: Optional[Callable[..., Awaitable[tuple[int, str]]]] = None,
        plug: Any = None,
    ) -> None:
        self.db = db
        self.redis = redis_cli
        self.key_path = key_path
        self.known_hosts = known_hosts
        self.clock = clock
        self.probe_tcp = probe_tcp or _tcp_probe
        self.probe_ps = probe_ps or _ps_probe
        self.fetch_models = fetch_models or _tags_probe
        self.shutdown = shutdown or hp.shutdown_host
        self.wake = wake or hp.wake_host
        self.plug = plug or ha_plug
        self._plug_tries: dict[str, int] = {}
        self._model_refreshed: dict[str, float] = {}
        self._lock = asyncio.Lock()

    # ── state helpers ────────────────────────────────────────────────────────

    async def get_state(self, host_id: str) -> dict:
        raw = await self.redis.get(STATE_KEY.format(host_id))
        if raw:
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                pass
        return {"state": hp.UNKNOWN, "since": self.clock(), "up_since": None}

    async def _set_state(self, host_id: str, state: str, *, since: float, up_since: Optional[float],
                         hold: str = "") -> None:
        await self.redis.set(
            STATE_KEY.format(host_id),
            json.dumps({"state": state, "since": since, "up_since": up_since, "hold": hold}),
        )

    async def _event(self, host: Mapping[str, Any], action: str, *, method: str = "",
                     trigger: str, result: str, detail: str = "") -> None:
        logger.info("host %s: %s via %s (%s) -> %s%s", host["id"], action, method or "-", trigger, result,
                    f" [{detail}]" if detail else "")
        try:
            await self.db.log_host_power_event(
                host["id"], action, method=method, trigger=trigger, result=result, detail=detail)
        except Exception as exc:  # noqa: BLE001 - audit failure must not break the loop
            logger.warning("host power audit failed for %s: %s", host["id"], type(exc).__name__)

    # ── probes ───────────────────────────────────────────────────────────────

    async def _reachable(self, host: Mapping[str, Any], instances: list[dict]) -> bool:
        ports = {i["port"] for i in instances if i.get("port")}
        if not ports:
            return False
        results = await asyncio.gather(*[self.probe_tcp(host["os_ip"], p) for p in ports])
        return any(results)

    async def _activities(self, host: Mapping[str, Any], instances: list[dict]) -> list[hp.InstanceActivity]:
        acts = []
        now = self.clock()
        for inst in instances:
            settings = inst.get("settings") or {}
            if settings.get("enabled", True) is False:
                continue  # a deactivated instance must not keep the host awake
            raw = await self.redis.get(LAST_USED_KEY.format(inst["name"]))
            try:
                last_used = float(raw) if raw else None
            except ValueError:
                last_used = None
            loaded: Optional[int] = None
            if settings.get("api_type", "ollama") == "ollama":
                ps = await self.probe_ps(hr.instance_url(host, inst), inst.get("token") or "ollama")
                if ps is not None:
                    loaded = len(ps)
                    last_used = await self._observe_activity(inst["name"], ps, now, last_used)
            acts.append(hp.InstanceActivity(
                name=inst["name"], keepalive_s=hr.effective_keepalive(host, inst),
                last_used=last_used, loaded_models=loaded))
        return acts

    async def _observe_activity(self, name: str, ps: dict, now: float, last_used: Optional[float]) -> Optional[float]:
        """Treat a new model or a moved ``expires_at`` as a request since the last sample.

        Ollama refreshes ``expires_at`` on every request, so this also sees
        traffic that bypasses the orchestrator.  The very first sample only
        establishes the baseline.
        """
        sig_key = PS_SIG_KEY.format(name)
        previous_raw = await self.redis.get(sig_key)
        await self.redis.set(sig_key, json.dumps(ps, sort_keys=True))
        if previous_raw is None:
            return last_used
        try:
            previous = json.loads(previous_raw)
        except json.JSONDecodeError:
            return last_used
        if ps and ps != previous:
            await self.redis.set(LAST_USED_KEY.format(name), str(now))
            return now
        return last_used

    # ── actions ──────────────────────────────────────────────────────────────

    def _password(self, host: Mapping[str, Any]) -> str:
        return self.db.decrypt_api_key(host.get("bmc_password_enc", ""))

    async def power_off(self, host: dict, *, trigger: str) -> tuple[int, str]:
        rc, detail = await self.shutdown(
            host, self._password(host), key_path=self.key_path, known_hosts=self.known_hosts)
        await self._event(host, "shutdown", method=host.get("shutdown_method", ""),
                          trigger=trigger, result="ok" if rc == 0 else f"failed:{rc}", detail=detail)
        return rc, detail

    async def relay_for(self, host: Mapping[str, Any]) -> Optional[dict]:
        relay_id = host.get("wol_relay") or ""
        if not relay_id:
            return None
        return next((h for h in await self.db.list_inference_hosts() if h["id"] == relay_id), None)

    def _plug_args(self, host: Mapping[str, Any]) -> tuple[str, str, str]:
        return (host.get("plug_ha_url", ""), self.db.decrypt_api_key(host.get("plug_token_enc", "")),
                host.get("plug_entity_id", ""))

    async def _send_wake(self, host: dict, *, trigger: str) -> tuple[int, str]:
        relay = await self.relay_for(host) if host.get("wake_method") == "wol" else None
        rc, detail = await self.wake(host, self._password(host), relay=relay,
                                     key_path=self.key_path, known_hosts=self.known_hosts)
        await self._event(host, "wake", method=host.get("wake_method", ""),
                          trigger=trigger, result="ok" if rc == 0 else f"failed:{rc}", detail=detail)
        return rc, detail

    async def power_on(self, host: dict, *, trigger: str) -> tuple[int, str]:
        """Start a host. With a switched socket the power comes first: socket on, then (after the
        NIC had time to come up) the wake command - sent by the tick, not blocking here."""
        if not host.get("plug_enabled"):
            return await self._send_wake(host, trigger=trigger)
        try:
            await self.plug.turn_on(*self._plug_args(host))
        except ha_plug.PlugError as exc:
            await self._event(host, "plug_on", method="home_assistant", trigger=trigger,
                              result="failed", detail=str(exc))
            return 1, f"socket could not be switched on: {exc}"
        await self._event(host, "plug_on", method="home_assistant", trigger=trigger, result="ok")
        delay = int(host.get("plug_on_delay_s") or 0)
        if host.get("wake_method", "none") != "none":
            await self.redis.set(WAKE_AT_KEY.format(host["id"]), str(self.clock() + delay))
        return 0, f"socket on, wake command in {delay}s"

    async def manual_shutdown(self, host_id: str) -> tuple[int, str]:
        """Operator-initiated shutdown (UI double-confirmed); bypasses the idle rules."""
        async with self._lock:
            host = await self._host(host_id)
            if host.get("shutdown_method", "none") == "none":
                return 2, "no shutdown method configured"
            rc, detail = await self.power_off(host, trigger="manual")
            if rc == 0:
                await self._set_state(host_id, hp.STOPPING, since=self.clock(), up_since=None)
            return rc, detail

    async def manual_wake(self, host_id: str) -> tuple[int, str]:
        async with self._lock:
            host = await self._host(host_id)
            if host.get("wake_method", "none") == "none" and not host.get("plug_enabled"):
                return 2, "no wake method configured"
            rc, detail = await self.power_on(host, trigger="manual")
            if rc == 0:
                await self._set_state(host_id, hp.WAKING, since=self.clock(), up_since=None)
            return rc, detail

    async def _host(self, host_id: str) -> dict:
        for h in await self.db.list_inference_hosts():
            if h["id"] == host_id:
                return h
        raise KeyError(host_id)

    # ── main tick ────────────────────────────────────────────────────────────

    async def tick(self) -> None:
        async with self._lock:
            hosts = await self.db.list_inference_hosts()
            instances = await self.db.list_inference_instances()
            by_host: dict[str, list[dict]] = {}
            for inst in instances:
                by_host.setdefault(inst["host_id"], []).append(inst)
            for host in hosts:
                if host["id"] == hr.EXTERNAL_HOST_ID or not host.get("os_ip"):
                    continue
                try:
                    await self._tick_host(host, by_host.get(host["id"], []))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad host must not stop the others
                    logger.warning("host controller: %s failed: %s", host["id"], type(exc).__name__)

    async def _tick_host(self, host: dict, instances: list[dict]) -> None:
        now = self.clock()
        stored = await self.get_state(host["id"])
        prev, since, up_since = stored["state"], float(stored["since"]), stored.get("up_since")
        reachable = await self._reachable(host, instances)
        state = hp.next_state(prev, reachable=reachable, now=now, since=since,
                              boot_timeout_s=float(host.get("boot_timeout_s") or hp.STOP_GRACE_S)
                              + (float(host.get("plug_on_delay_s") or 0) if host.get("plug_enabled") else 0.0))
        if state != prev:
            since = now
            if state == hp.UP:
                up_since = now  # conservative: uptime counts from first observation
            elif state in (hp.SLEEPING, hp.UNKNOWN, hp.WAKE_FAILED):
                up_since = None
            if prev == hp.WAKING and state == hp.UP:
                took = int(now - float(stored["since"]))
                await self._event(host, "ready", trigger="wake", result="ok",
                                  detail=f"available {took}s after wake command")
            elif prev == hp.STOPPING and state == hp.SLEEPING:
                took = int(now - float(stored["since"]))
                await self._event(host, "off", trigger="shutdown", result="ok",
                                  detail=f"powered off {took}s after shutdown command")
                if host.get("plug_enabled"):
                    # The buffer starts now: the first moment the host no longer answers.
                    buffer_s = int(host.get("plug_off_delay_s") or 0)
                    await self.redis.set(PLUG_OFF_DUE_KEY.format(host["id"]), str(now + buffer_s))
                    self._plug_tries[host["id"]] = 0
                    await self._event(host, "plug_off", method="home_assistant", trigger="shutdown",
                                      result="scheduled", detail=f"socket off in {buffer_s}s if the host stays silent")
            elif prev == hp.STOPPING and state == hp.UP and host.get("plug_enabled"):
                await self._event(host, "plug_off", method="home_assistant", trigger="shutdown",
                                  result="skipped:host_still_answers", detail="shutdown did not take effect, socket stays on")
            if state == hp.WAKE_FAILED:
                await self._event(host, "wake", method=host.get("wake_method", ""), trigger="timeout",
                                  result="failed:boot_timeout")
        if state == hp.UP and up_since is None:
            up_since = now

        # Wake requests from the orchestrator.
        request_key = WAKE_REQUEST_KEY.format(host["id"])
        if await self.redis.get(request_key):
            retry_ok = state == hp.WAKE_FAILED and now - since >= WAKE_FAILED_RETRY_S
            if state == hp.SLEEPING or retry_ok:
                if host.get("power_mgmt_enabled") and (host.get("wake_method", "none") != "none" or host.get("plug_enabled")):
                    rc, _ = await self.power_on(host, trigger="request")
                    if rc == 0:
                        state, since, up_since = hp.WAKING, now, None
            await self.redis.delete(request_key)

        if host.get("plug_enabled"):
            await self._plug_step(host, state, now, reachable)

        # Guarded idle shutdown: decide → drain → re-check → power off.
        hold = stored.get("hold", "")
        if state == hp.UP and not host.get("power_mgmt_enabled"):
            hold = "disabled"
        elif state != hp.UP and state != hp.DRAINING:
            hold = ""
        if host.get("power_mgmt_enabled") and state in (hp.UP, hp.DRAINING):
            acts = await self._activities(host, instances)
            if state == hp.UP:
                decision = hp.decide_shutdown(host, acts, now=now, state=hp.UP, up_since=up_since)
                hold = "" if decision.shutdown else decision.reason
                if decision.shutdown:
                    state, since = hp.DRAINING, now
                    await self._event(host, "drain", trigger="idle", result="started")
            elif now - since >= DRAIN_RECHECK_S:
                decision = hp.decide_shutdown(host, acts, now=now, state=hp.UP, up_since=up_since)
                if decision.shutdown:
                    rc, _ = await self.power_off(host, trigger="idle")
                    state, since = (hp.STOPPING, now) if rc == 0 else (hp.UP, now)
                else:
                    state, since = hp.UP, now
                    await self._event(host, "drain", trigger="idle", result=f"aborted:{decision.reason}")
        elif state == hp.DRAINING:
            state, since = hp.UP, now  # power management switched off mid-drain

        if hold != stored.get("hold", ""):
            # Make the otherwise silent "why is nothing shutting down" answer visible.
            logger.info("host %s: shutdown held back: %s", host["id"], hold or "-")
        await self._set_state(host["id"], state, since=since, up_since=up_since, hold=hold)
        if state == hp.UP:
            await self._refresh_models(host, instances, now)

    async def _plug_step(self, host: dict, state: str, now: float, reachable: bool) -> None:
        """Switched socket: cut it after a clean shutdown (+ silent buffer), send the delayed wake."""
        hid = host["id"]
        due_key, wake_key = PLUG_OFF_DUE_KEY.format(hid), WAKE_AT_KEY.format(hid)
        due = await self.redis.get(due_key)
        if due:
            if state != hp.SLEEPING or reachable:
                # The host answered again within the buffer: discard it, the socket stays on.
                await self.redis.delete(due_key)
                await self._event(host, "plug_off", method="home_assistant", trigger="shutdown",
                                  result="aborted:host_answers", detail="host answered during the buffer, socket stays on")
            elif now >= float(due):
                try:
                    await self.plug.turn_off(*self._plug_args(host))
                except ha_plug.PlugError as exc:
                    tries = self._plug_tries.get(hid, 0) + 1
                    self._plug_tries[hid] = tries
                    if tries >= PLUG_MAX_TRIES:
                        await self.redis.delete(due_key)
                        await self._event(host, "plug_off", method="home_assistant", trigger="shutdown",
                                          result="failed:giving_up", detail=str(exc))
                    else:
                        await self.redis.set(due_key, str(now + PLUG_RETRY_S))
                        await self._event(host, "plug_off", method="home_assistant", trigger="shutdown",
                                          result="failed:retry", detail=str(exc))
                else:
                    await self.redis.delete(due_key)
                    await self._event(host, "plug_off", method="home_assistant", trigger="shutdown", result="ok")
        wake_at = await self.redis.get(wake_key)
        if wake_at:
            if state != hp.WAKING:
                await self.redis.delete(wake_key)
            elif now >= float(wake_at):
                await self.redis.delete(wake_key)
                if reachable:
                    await self._event(host, "wake", method=host.get("wake_method", ""), trigger="socket",
                                      result="skipped:host_already_up", detail="host booted on its own after power was restored")
                else:
                    await self._send_wake(host, trigger="socket")

    async def _refresh_models(self, host: dict, instances: list[dict], now: float) -> None:
        for inst in instances:
            settings = inst.get("settings") or {}
            if settings.get("api_type", "ollama") != "ollama" or settings.get("enabled", True) is False:
                continue
            if now - self._model_refreshed.get(inst["name"], 0.0) < MODEL_REFRESH_S:
                continue
            self._model_refreshed[inst["name"]] = now
            models = await self.fetch_models(hr.instance_url(host, inst), inst.get("token") or "ollama")
            if models is None:
                continue  # unreachable instance on a reachable host: keep the cache
            await self.db.upsert_instance_models(inst["name"], models)
            await self.redis.set(INSTANCE_MODELS_KEY.format(inst["name"]),
                                 json.dumps([m["name"] for m in models]))

    async def run(self, interval: float = 15.0) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("host controller tick failed: %s", type(exc).__name__)
            await asyncio.sleep(interval)


# ─── Default probes ──────────────────────────────────────────────────────────

async def _tcp_probe(address: str, port: int, timeout: float = 2.0) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


async def _ps_probe(url: str, token: str) -> Optional[dict]:
    """Loaded models of an Ollama instance as {name: expires_at}; None when unreachable."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{_base_url(url)}/api/ps", headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return None
        return {m.get("name", "?"): str(m.get("expires_at", "")) for m in (r.json().get("models") or [])}
    except Exception:  # noqa: BLE001
        return None


async def _tags_probe(url: str, token: str) -> Optional[list]:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(f"{_base_url(url)}/api/tags", headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return None
        return [
            {"name": m.get("name", ""), "size_bytes": int(m.get("size") or 0),
             "parameter_size": (m.get("details") or {}).get("parameter_size", ""),
             "quantization": (m.get("details") or {}).get("quantization_level", "")}
            for m in r.json().get("models", [])
        ]
    except Exception:  # noqa: BLE001
        return None
