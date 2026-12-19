"""Host power management: shutdown decision, state machine and actuators.

The decision and state-transition functions are pure so the safety rules can
be tested exhaustively.  Actuators (Wake-on-LAN, Redfish, IPMI, SSH) are thin
async wrappers that never put secrets on a command line or into logs.

Safety invariant: a host is only shut down when *every* enabled instance has
been idle longer than its effective keepalive (a resident but idle model does
not count as activity).  Any probe failure or unknown state blocks the shutdown.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import socket
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

# Host states stored in Valkey (moe:host_state:<id>).
UP, DRAINING, STOPPING, SLEEPING, WAKING, WAKE_FAILED, UNKNOWN = (
    "up", "draining", "stopping", "sleeping", "waking", "wake_failed", "unknown",
)
ROUTABLE_STATES = frozenset({UP})
STOP_GRACE_S = 180  # a host still reachable this long after "stop" counts as up again


# ─── Shutdown decision ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class InstanceActivity:
    """Runtime facts about one enabled instance of a host."""

    name: str
    keepalive_s: Optional[int]       # effective keepalive (host/instance max); None = unset
    last_used: Optional[float]       # epoch seconds of last dispatched request
    loaded_models: Optional[int]     # None = /api/ps probe failed


@dataclass(frozen=True)
class Decision:
    shutdown: bool
    reason: str


def decide_shutdown(
    host: Mapping[str, Any],
    activities: Sequence[InstanceActivity],
    *,
    now: float,
    state: str,
    up_since: Optional[float],
) -> Decision:
    """Decide whether the idle controller may power the host off now."""
    if not host.get("power_mgmt_enabled"):
        return Decision(False, "disabled")
    if host.get("power_protected"):
        return Decision(False, "protected")
    if host.get("shutdown_method", "none") == "none" or host.get("wake_method", "none") == "none":
        return Decision(False, "no_method")
    if state != UP:
        return Decision(False, "not_up")
    if up_since is None or now - up_since < float(host.get("min_uptime_s") or 0):
        return Decision(False, "min_uptime")
    if not activities:
        return Decision(False, "no_instances")
    for act in activities:
        if act.loaded_models is None:
            return Decision(False, f"probe_failed:{act.name}")
    # A loaded model alone does not block: Ollama keeps models for its own
    # (often 24 h) keep_alive, which would postpone the shutdown for a day.  A
    # model counts as busy only while the instance is within its keepalive;
    # powering off unloads whatever is still resident.
    for act in activities:
        if not act.keepalive_s:
            return Decision(False, f"no_keepalive:{act.name}")
        # An instance that never served a request is idle since the host came up.
        idle_since = max(act.last_used or 0.0, up_since)
        if now - idle_since <= act.keepalive_s:
            return Decision(False, f"within_keepalive:{act.name}")
    return Decision(True, "idle")


# ─── State machine ───────────────────────────────────────────────────────────

def next_state(
    prev: str,
    *,
    reachable: bool,
    now: float,
    since: float,
    boot_timeout_s: float,
) -> str:
    """Derive the new host state from the previous one and a reachability probe."""
    if reachable:
        if prev == STOPPING and now - since < STOP_GRACE_S:
            return STOPPING          # shutdown in progress, services still answering
        if prev == DRAINING:
            return DRAINING          # drain is resolved by the controller, not the probe
        return UP
    if prev == WAKING:
        return WAKING if now - since < boot_timeout_s else WAKE_FAILED
    if prev in (STOPPING, SLEEPING):
        return SLEEPING
    if prev == WAKE_FAILED:
        return WAKE_FAILED
    return UNKNOWN                   # was up/draining/unknown and vanished: not ours to call "sleeping"


# ─── Actuators ───────────────────────────────────────────────────────────────

def magic_packet(mac: str) -> bytes:
    """Build the 102-byte Wake-on-LAN magic packet for ``mac``."""
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError("MAC address must have 6 octets")
    return b"\xff" * 6 + raw * 16


async def send_wol(mac: str, broadcast: str, port: int = 9) -> None:
    packet = magic_packet(mac)
    loop = asyncio.get_running_loop()

    def _send() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(3)
            sock.sendto(packet, (broadcast or "255.255.255.255", port))

    await loop.run_in_executor(None, _send)


# Broadcasts sent from inside a container never reach the LAN (verified on this setup),
# so the magic packet can be sent by a relay host over SSH instead. The script is fixed;
# only the validated MAC / address / port are passed, shell-quoted.
_WOL_RELAY_SCRIPT = (
    "import socket,sys;"
    "m=bytes.fromhex(sys.argv[1].replace(':','').replace('-',''));"
    "s=socket.socket(2,2);s.setsockopt(1,6,1);"
    "s.sendto(b'\\xff'*6+m*16,(sys.argv[2],int(sys.argv[3])))"
)


async def send_wol_via_relay(relay: Mapping[str, Any], mac: str, broadcast: str, port: int,
                             *, key_path: str, known_hosts: str) -> tuple[int, str]:
    magic_packet(mac)  # validates the MAC before anything is sent to a remote shell
    command = " ".join(["python3", "-c", shlex.quote(_WOL_RELAY_SCRIPT), shlex.quote(mac),
                        shlex.quote(broadcast or "255.255.255.255"), shlex.quote(str(int(port)))])
    rc, out = await ssh_run(relay, command, key_path=key_path, known_hosts=known_hosts)
    return rc, "magic packet sent via relay" if rc == 0 else (out or f"exit {rc}")


async def _run(argv: list[str], *, env_extra: Optional[dict] = None, timeout: float = 30.0) -> tuple[int, str]:
    env = {**os.environ, **(env_extra or {})}
    proc = await asyncio.create_subprocess_exec(
        *argv, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "timeout"
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace").strip()[-400:]


def ssh_argv(host: Mapping[str, Any], command: str, *, key_path: str, known_hosts: str) -> list[str]:
    """Build the ssh command line.

    With ``ssh_host_alias`` the alias is resolved by the ssh config file
    (``HOST_POWER_SSH_CONFIG``: HostName/User/Port come from there); otherwise
    ``ssh_user@os_ip:ssh_port`` is used.  A per-host ``ssh_key_path`` overrides the
    global key.  Values are validated by ``host_registry`` and never start with '-'.
    """
    key = host.get("ssh_key_path") or key_path
    argv = ["ssh"]
    config = os.environ.get("HOST_POWER_SSH_CONFIG", "/app/data/host_power/ssh_config")
    alias = host.get("ssh_host_alias") or ""
    if alias and config and os.path.exists(config):
        argv += ["-F", config]
    if key:
        argv += ["-i", key, "-o", "IdentitiesOnly=yes"]
    argv += ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
             "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={known_hosts}"]
    if alias:
        argv.append(alias)
    else:
        argv += ["-p", str(host.get("ssh_port") or 22), f"{host['ssh_user']}@{host['os_ip']}"]
    return argv + ["--", command]


async def ssh_run(host: Mapping[str, Any], command: str, *, key_path: str, known_hosts: str) -> tuple[int, str]:
    """Run an allow-listed command on the host via key-authenticated SSH."""
    return await _run(ssh_argv(host, command, key_path=key_path, known_hosts=known_hosts), timeout=30)


async def ipmi_power(host: Mapping[str, Any], action: str, password: str) -> tuple[int, str]:
    """``action``: soft | on | status. The password travels via IPMI_PASSWORD, never argv."""
    if action not in ("soft", "on", "status"):
        raise ValueError(f"unsupported ipmi action {action!r}")
    argv = ["ipmitool", "-I", "lanplus", "-H", host["bmc_ip"], "-U", host["bmc_user"], "-E",
            "chassis", "power", action]
    return await _run(argv, env_extra={"IPMI_PASSWORD": password}, timeout=30)


async def redfish_reset(host: Mapping[str, Any], reset_type: str, password: str) -> tuple[int, str]:
    """``reset_type``: GracefulShutdown | On (MegaRAC has no PowerCycle)."""
    import httpx

    if reset_type not in ("GracefulShutdown", "On", "ForceOff"):
        raise ValueError(f"unsupported redfish reset {reset_type!r}")
    url = f"https://{host['bmc_ip']}/redfish/v1/Systems/Self/Actions/ComputerSystem.Reset"
    try:
        async with httpx.AsyncClient(verify=bool(host.get("bmc_tls_verify")), timeout=20.0) as client:
            resp = await client.post(url, json={"ResetType": reset_type},
                                     auth=(host["bmc_user"], password))
        return (0 if resp.status_code < 300 else resp.status_code), f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001 - report transport failure, never the credentials
        return 1, f"{type(exc).__name__}"


async def redfish_power_state(host: Mapping[str, Any], password: str) -> tuple[int, str]:
    """Read-only BMC check: returns (0, "On"/"Off") or (rc, error class)."""
    import httpx

    try:
        async with httpx.AsyncClient(verify=bool(host.get("bmc_tls_verify")), timeout=10.0) as client:
            resp = await client.get(f"https://{host['bmc_ip']}/redfish/v1/Systems/Self",
                                    auth=(host["bmc_user"], password))
        if resp.status_code != 200:
            return resp.status_code, f"HTTP {resp.status_code}"
        return 0, str(resp.json().get("PowerState", "unknown"))
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}"


def ssh_probe_command(shutdown_cmd: str) -> str:
    """A command that proves SSH + sudo permission *without* powering the host off.

    ``sudo [-n] <cmd>`` is probed with ``sudo -n -l <cmd>`` (lists the rule, runs nothing);
    any other shutdown command is probed with ``true``.
    """
    parts = shutdown_cmd.split()
    if parts[:1] == ["sudo"]:
        rest = [p for p in parts[1:] if p != "-n"]
        if rest:
            return " ".join(["sudo", "-n", "-l", *rest])
    return "true"


async def run_connection_checks(
    host: Mapping[str, Any], ports: Sequence[int], password: str, *, key_path: str,
    known_hosts: str, tcp_probe, relay: Optional[Mapping[str, Any]] = None,
) -> list[dict]:
    """Non-destructive checks for the admin "test connection" button."""
    checks: list[dict] = []
    for port in sorted(set(ports)):
        ok = await tcp_probe(host["os_ip"], port)
        checks.append({"check": f"instance port {port}", "ok": ok, "detail": "open" if ok else "no answer"})
    if host.get("ssh_user") or host.get("ssh_host_alias"):
        if not os.path.exists(host.get("ssh_key_path") or key_path):
            checks.append({"check": "ssh", "ok": False, "detail": "SSH key file not mounted"})
        else:
            rc, out = await ssh_run(host, ssh_probe_command(host.get("ssh_shutdown_cmd") or ""),
                                    key_path=key_path, known_hosts=known_hosts)
            checks.append({"check": "ssh + sudo rule", "ok": rc == 0,
                           "detail": "ok" if rc == 0 else (out or f"exit {rc}")[:120]})
    if host.get("bmc_ip"):
        if host.get("bmc_type") == "redfish":
            rc, out = await redfish_power_state(host, password)
            checks.append({"check": "bmc redfish", "ok": rc == 0,
                           "detail": f"PowerState {out}" if rc == 0 else f"{out} (BMC IP may have changed - DHCP)"})
        else:
            rc, out = await ipmi_power(host, "status", password)
            checks.append({"check": "bmc ipmi", "ok": rc == 0, "detail": out[:120]})
    if host.get("wol_mac"):
        if relay is not None:
            rc, out = await ssh_run(relay, "python3 -c 'import socket'", key_path=key_path, known_hosts=known_hosts)
            checks.append({"check": f"wol relay {relay.get('id', '')}", "ok": rc == 0,
                           "detail": "ssh + python3 ok" if rc == 0 else (out or f"exit {rc}")[:120]})
        else:
            checks.append({"check": "wol", "ok": True,
                           "detail": "direct broadcast; does not reach the LAN from a container - use a relay host"})
    return checks


async def shutdown_host(host: Mapping[str, Any], password: str, *, key_path: str, known_hosts: str) -> tuple[int, str]:
    method = host.get("shutdown_method")
    if method == "ssh":
        return await ssh_run(host, host.get("ssh_shutdown_cmd") or "sudo -n systemctl poweroff",
                             key_path=key_path, known_hosts=known_hosts)
    if method == "redfish_graceful":
        return await redfish_reset(host, "GracefulShutdown", password)
    if method == "ipmi_soft":
        return await ipmi_power(host, "soft", password)
    return 2, "no shutdown method configured"


async def wake_host(host: Mapping[str, Any], password: str, *, relay: Optional[Mapping[str, Any]] = None,
                    key_path: str = "", known_hosts: str = "") -> tuple[int, str]:
    method = host.get("wake_method")
    if method == "wol":
        broadcast = host.get("wol_broadcast") or "255.255.255.255"
        port = int(host.get("wol_port") or 9)
        if relay is not None:
            return await send_wol_via_relay(relay, host["wol_mac"], broadcast, port,
                                            key_path=key_path, known_hosts=known_hosts)
        await send_wol(host["wol_mac"], broadcast, port)
        return 0, "magic packet sent"
    if method == "redfish":
        return await redfish_reset(host, "On", password)
    if method == "ipmi":
        return await ipmi_power(host, "on", password)
    return 2, "no wake method configured"
