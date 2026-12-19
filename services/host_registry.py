"""Host-centric inference inventory: pure helpers (no I/O).

MoE Sovereign historically stored every inference instance as a flat entry in
``INFERENCE_SERVERS``.  The inventory is now two-level: a *host* (one physical
machine / one OS IP, with power-management data) owns several *instances*
(port + API settings).  PostgreSQL is the authority; the legacy flat list is a
projection so the orchestrator keeps working unchanged.

This module contains only deterministic transformations and validation so it
can be unit-tested without a database, Valkey or network:

* grouping a legacy flat list into hosts + instances (migration)
* deriving an instance URL from its host
* projecting hosts + instances back to the legacy flat list
* validating hosts, instances and keepalive overrides
* producing views that never contain secrets or network identifiers
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

EXTERNAL_HOST_ID = "external"

SHUTDOWN_METHODS = ("none", "ssh", "redfish_graceful", "ipmi_soft")
WAKE_METHODS = ("none", "redfish", "ipmi", "wol")
BMC_TYPES = ("redfish", "ipmi")

DEFAULT_BOOT_TIMEOUT_S = 900
DEFAULT_MIN_UPTIME_S = 600
DEFAULT_SSH_SHUTDOWN_CMD = "sudo -n systemctl poweroff"

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_MAC_RE = re.compile(r"^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$", re.IGNORECASE)
_SHUTDOWN_CMD_RE = re.compile(r"^[A-Za-z0-9 _./=-]{1,120}$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$",
    re.IGNORECASE,
)

# Legacy keys that map to dedicated instance columns; everything else lives in
# ``settings`` so unknown/future keys survive a DB round trip unchanged.
_LEGACY_COLUMN_KEYS = frozenset({"name", "url", "token"})
# Keys the projection adds on top of the legacy format.
PROJECTION_ONLY_KEYS = frozenset({"host", "idle_keepalive_s"})

# Secrets and network identifiers: never leave the authenticated admin API.
_HOST_SECRET_KEYS = frozenset({"bmc_password_enc", "bmc_password", "plug_token_enc", "plug_token"})
_HOST_NETWORK_KEYS = frozenset(
    {"os_ip", "bmc_ip", "bmc_mac", "wol_mac", "wol_broadcast", "ssh_user", "bmc_user", "wol_relay", "ssh_host_alias", "ssh_key_path",
     "plug_ha_url", "plug_entity_id"}
)


# ─── Construction ────────────────────────────────────────────────────────────

DEFAULT_PLUG_OFF_DELAY_S = 180  # buffer after the host first stops answering before the socket is cut
DEFAULT_PLUG_ON_DELAY_S = 30    # wait after the socket is on until the NIC/BIOS is up and WoL can be sent
PLUG_ENTITY_RE = re.compile(r"^switch\.[a-z0-9_]{1,80}$")


def new_host(**overrides: Any) -> dict:
    """Return a host record with all defaults; power management starts off."""
    host: dict = {
        "id": "",
        "name": "",
        "os_ip": "",
        "notes": "",
        "bmc_type": "redfish",
        "bmc_ip": "",
        "bmc_mac": "",
        "bmc_user": "",
        "bmc_password_enc": "",
        "bmc_tls_verify": False,
        "wol_mac": "",
        "wol_broadcast": "",
        "wol_port": 9,
        "wol_relay": "",
        "ssh_user": "",
        "ssh_host_alias": "",
        "ssh_key_path": "",
        "ssh_port": 22,
        "ssh_shutdown_cmd": DEFAULT_SSH_SHUTDOWN_CMD,
        "shutdown_method": "none",
        "wake_method": "none",
        "power_mgmt_enabled": False,
        "power_protected": False,
        "idle_keepalive_s": None,
        "boot_timeout_s": DEFAULT_BOOT_TIMEOUT_S,
        "min_uptime_s": DEFAULT_MIN_UPTIME_S,
        # Switched socket (Home Assistant): cuts the power after a clean shutdown, restores it first on wake.
        "plug_enabled": False,
        "plug_ha_url": "",
        "plug_entity_id": "",
        "plug_token_enc": "",
        "plug_off_delay_s": DEFAULT_PLUG_OFF_DELAY_S,
        "plug_on_delay_s": DEFAULT_PLUG_ON_DELAY_S,
    }
    host.update(overrides)
    return host


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", (value or "").strip().lower()).strip("-")
    return slug[:63] or "host"


# ─── URL handling ────────────────────────────────────────────────────────────

def parse_server_url(url: str) -> dict:
    """Split a legacy server URL into scheme/host/port/path.

    ``port`` is None when the URL carries none, so the derived URL round-trips
    byte-for-byte.
    """
    parts = urlsplit((url or "").strip())
    return {
        "scheme": parts.scheme or "http",
        "host": parts.hostname or "",
        "port": parts.port,
        "path": parts.path or "",
    }


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def instance_url(host: Optional[dict], inst: dict) -> str:
    """Derive the base URL of an instance from its host (or its override)."""
    override = (inst.get("url_override") or "").strip()
    if override:
        return override
    if host is None:
        return ""
    address = host.get("os_ip", "")
    if ":" in address and not address.startswith("["):
        address = f"[{address}]"
    port = inst.get("port")
    netloc = f"{address}:{port}" if port else address
    return f"{inst.get('scheme') or 'http'}://{netloc}{inst.get('path_suffix') or ''}"


# ─── Migration: flat list → hosts + instances ────────────────────────────────

def _host_name_for(instance_names: list[str], address: str) -> str:
    """Pick a readable host name: the shared leading token of its instances."""
    prefixes = {n.split("-", 1)[0] for n in instance_names if n}
    if len(prefixes) == 1:
        prefix = next(iter(prefixes))
        if prefix:
            return prefix
    return address


def group_legacy_servers(servers: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    """Group a legacy INFERENCE_SERVERS list by host address.

    Entries whose URL host is an IP literal are grouped per IP.  Everything
    else (DNS names, cloud APIs) goes to the pseudo host ``external`` with the
    full URL kept in ``url_override``.  Migrated hosts start with power
    management disabled and *protected*, so nothing shuts down until an
    operator opts in per host.
    """
    entries = [s for s in servers if isinstance(s, dict) and s.get("name")]
    by_address: dict[str, list[dict]] = {}
    external: list[dict] = []
    for entry in entries:
        parsed = parse_server_url(entry.get("url", ""))
        if parsed["host"] and _is_ip(parsed["host"]):
            by_address.setdefault(parsed["host"], []).append(entry)
        else:
            external.append(entry)

    hosts: list[dict] = []
    instances: list[dict] = []
    used_ids: set[str] = set()
    order = 0

    def _make_instance(entry: dict, host_id: str, *, external_host: bool) -> dict:
        nonlocal order
        parsed = parse_server_url(entry.get("url", ""))
        inst = {
            "name": entry["name"],
            "host_id": host_id,
            "port": None if external_host else parsed["port"],
            "scheme": parsed["scheme"],
            "path_suffix": "" if external_host else parsed["path"],
            "url_override": (entry.get("url") or "").strip() if external_host else "",
            "token": entry.get("token", "ollama"),
            "idle_keepalive_s": None,
            "sort_order": order,
            "settings": {k: v for k, v in entry.items() if k not in _LEGACY_COLUMN_KEYS},
        }
        order += 1
        return inst

    for address, group in by_address.items():
        name = _host_name_for([e["name"] for e in group], address)
        host_id = slugify(name)
        if host_id in used_ids or host_id == EXTERNAL_HOST_ID:
            host_id = slugify(address.replace(".", "-"))
        used_ids.add(host_id)
        hosts.append(new_host(id=host_id, name=name, os_ip=address, power_protected=True))
        instances.extend(_make_instance(e, host_id, external_host=False) for e in group)

    if external:
        hosts.append(new_host(id=EXTERNAL_HOST_ID, name="External endpoints", os_ip=""))
        instances.extend(_make_instance(e, EXTERNAL_HOST_ID, external_host=True) for e in external)

    instances.sort(key=lambda i: i["sort_order"])
    # Preserve the operator's original list order across hosts.
    original = {e["name"]: idx for idx, e in enumerate(entries)}
    for inst in instances:
        inst["sort_order"] = original.get(inst["name"], inst["sort_order"])
    instances.sort(key=lambda i: i["sort_order"])
    return hosts, instances


# ─── Projection: hosts + instances → legacy flat list ────────────────────────

def project_servers(hosts: Iterable[dict], instances: Iterable[dict]) -> list[dict]:
    """Build the flat INFERENCE_SERVERS list the orchestrator consumes."""
    host_map = {h["id"]: h for h in hosts}
    projected: list[dict] = []
    for inst in sorted(instances, key=lambda i: (i.get("sort_order", 0), i["name"])):
        host = host_map.get(inst.get("host_id"))
        if host is None:
            continue  # orphan: never emit an endpoint without a resolvable host
        entry: dict = {
            "name": inst["name"],
            "url": instance_url(host, inst),
            "token": inst.get("token", "ollama") or "ollama",
        }
        entry.update(inst.get("settings") or {})
        if host["id"] != EXTERNAL_HOST_ID:
            entry["host"] = host["id"]
        if inst.get("idle_keepalive_s"):
            entry["idle_keepalive_s"] = int(inst["idle_keepalive_s"])
        projected.append(entry)
    return projected


# ─── Keepalive ───────────────────────────────────────────────────────────────

def effective_keepalive(host: dict, inst: dict) -> Optional[int]:
    """Idle seconds after which an instance counts as unused.

    None means "never idle-expires" (host keepalive not configured), which
    blocks automatic shutdown.  An instance may only *extend* the host value.
    """
    host_ka = host.get("idle_keepalive_s") or 0
    if host_ka <= 0:
        return None
    inst_ka = inst.get("idle_keepalive_s") or 0
    return max(int(host_ka), int(inst_ka))


# ─── Validation ──────────────────────────────────────────────────────────────

def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def validate_inventory(hosts: list[dict], instances: list[dict]) -> list[str]:
    """Return a list of human-readable errors; empty means valid."""
    errors: list[str] = []
    host_ids: set[str] = set()

    for h in hosts:
        hid = h.get("id", "")
        label = f"host '{hid or h.get('name') or '?'}'"
        if not _SLUG_RE.match(hid or ""):
            errors.append(f"{label}: id must match [a-z0-9][a-z0-9_-]*")
        if hid in host_ids:
            errors.append(f"{label}: duplicate id")
        host_ids.add(hid)
        if hid == EXTERNAL_HOST_ID:
            if h.get("power_mgmt_enabled"):
                errors.append(f"{label}: power management is not available for external endpoints")
            continue

        addr = h.get("os_ip", "")
        if not addr or not (_is_ip(addr) or _HOSTNAME_RE.match(addr)):
            errors.append(f"{label}: os_ip must be an IP address or hostname")
        for key, allowed in (
            ("shutdown_method", SHUTDOWN_METHODS),
            ("wake_method", WAKE_METHODS),
            ("bmc_type", BMC_TYPES),
        ):
            if h.get(key) not in allowed:
                errors.append(f"{label}: {key} must be one of {', '.join(allowed)}")
        for key in ("bmc_ip", "wol_broadcast"):
            if h.get(key) and not _is_ip(h[key]):
                errors.append(f"{label}: {key} must be an IP address")
        for key in ("bmc_mac", "wol_mac"):
            if h.get(key) and not _MAC_RE.match(h[key]):
                errors.append(f"{label}: {key} must be a MAC address (aa:bb:cc:dd:ee:ff)")
        for key in ("wol_port", "ssh_port"):
            if not (isinstance(h.get(key), int) and 1 <= h[key] <= 65535):
                errors.append(f"{label}: {key} must be 1-65535")
        ka = h.get("idle_keepalive_s")
        if ka is not None and not _positive_int(ka):
            errors.append(f"{label}: idle_keepalive_s must be a positive integer or empty")
        for key in ("boot_timeout_s", "min_uptime_s"):
            if not _positive_int(h.get(key)):
                errors.append(f"{label}: {key} must be a positive integer")

        shutdown, wake, bmc = h.get("shutdown_method"), h.get("wake_method"), h.get("bmc_type")
        if shutdown == "ssh" and not (h.get("ssh_user") or h.get("ssh_host_alias")):
            errors.append(f"{label}: ssh shutdown requires ssh_user or an ssh_host_alias")
        alias = h.get("ssh_host_alias") or ""
        if alias and not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", alias):
            errors.append(f"{label}: ssh_host_alias may only contain letters, digits and '_.-'")
        key_path = h.get("ssh_key_path") or ""
        if key_path and (not re.match(r"^/[A-Za-z0-9_./-]{1,200}$", key_path) or ".." in key_path.split("/")):
            errors.append(f"{label}: ssh_key_path must be an absolute path inside the container without '..'")
        if h.get("ssh_user") and not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", h["ssh_user"]):
            errors.append(f"{label}: ssh_user contains invalid characters")
        if not _SHUTDOWN_CMD_RE.match(h.get("ssh_shutdown_cmd") or ""):
            errors.append(f"{label}: ssh_shutdown_cmd may only contain letters, digits and ' _./=-'")
        if shutdown in ("redfish_graceful", "ipmi_soft") or wake in ("redfish", "ipmi"):
            if not h.get("bmc_ip"):
                errors.append(f"{label}: BMC power method requires bmc_ip")
            if not h.get("bmc_user"):
                errors.append(f"{label}: BMC power method requires bmc_user")
        if (shutdown == "redfish_graceful" or wake == "redfish") and bmc != "redfish":
            errors.append(f"{label}: redfish methods require bmc_type=redfish")
        if (shutdown == "ipmi_soft" or wake == "ipmi") and bmc != "ipmi":
            errors.append(f"{label}: ipmi methods require bmc_type=ipmi")
        if wake == "wol" and not h.get("wol_mac"):
            errors.append(f"{label}: wake-on-LAN requires wol_mac")
        relay = h.get("wol_relay") or ""
        if relay:
            relay_host = next((x for x in hosts if x.get("id") == relay), None)
            if relay == hid:
                errors.append(f"{label}: wol_relay cannot be the host itself")
            elif relay_host is None:
                errors.append(f"{label}: wol_relay '{relay}' is not a defined host")
            elif not (relay_host.get("ssh_user") or relay_host.get("ssh_host_alias")):
                errors.append(f"{label}: wol_relay host '{relay}' needs an ssh_user or ssh_host_alias")
        if h.get("plug_enabled"):
            url = (h.get("plug_ha_url") or "").strip()
            if not re.match(r"^https?://[^\s/]+(/[^\s]*)?$", url):
                errors.append(f"{label}: switched socket needs a Home Assistant URL (http:// or https://)")
            if not PLUG_ENTITY_RE.match(h.get("plug_entity_id") or ""):
                errors.append(f"{label}: switched socket entity must be a switch.* entity id")
            if not h.get("plug_token_enc"):
                errors.append(f"{label}: switched socket needs a Home Assistant token")
            if shutdown == "none":
                errors.append(f"{label}: switched socket needs a shutdown_method (the socket is cut only after a clean shutdown)")
            for key in ("plug_off_delay_s", "plug_on_delay_s"):
                if not _positive_int(h.get(key)):
                    errors.append(f"{label}: {key} must be a positive integer")
        if h.get("power_mgmt_enabled"):
            if shutdown == "none":
                errors.append(f"{label}: power management needs a shutdown_method")
            if wake == "none":
                errors.append(
                    f"{label}: power management needs a wake_method, otherwise the host "
                    "could never be started again"
                )
            if not _positive_int(ka):
                errors.append(f"{label}: power management needs a host idle_keepalive_s")

    host_map = {h["id"]: h for h in hosts if h.get("id")}
    seen: set[str] = set()
    for inst in instances:
        name = inst.get("name", "")
        label = f"instance '{name or '?'}'"
        if not name.strip():
            errors.append("instance without a name")
            continue
        if name in seen:
            errors.append(f"{label}: duplicate name")
        seen.add(name)
        host = host_map.get(inst.get("host_id"))
        if host is None:
            errors.append(f"{label}: unknown host '{inst.get('host_id')}'")
            continue
        if host["id"] == EXTERNAL_HOST_ID:
            if not (inst.get("url_override") or "").strip():
                errors.append(f"{label}: external endpoints need a full URL")
        else:
            port = inst.get("port")
            if not (isinstance(port, int) and 1 <= port <= 65535):
                errors.append(f"{label}: port must be 1-65535")
        override = inst.get("idle_keepalive_s")
        if override is not None:
            if not _positive_int(override):
                errors.append(f"{label}: idle_keepalive_s must be a positive integer or empty")
            elif not (host.get("idle_keepalive_s") or 0) > 0:
                errors.append(f"{label}: keepalive override needs a host keepalive")
            elif override <= host["idle_keepalive_s"]:
                errors.append(
                    f"{label}: keepalive override ({override}s) must be greater than the "
                    f"host keepalive ({host['idle_keepalive_s']}s)"
                )

    return errors


# ─── Safe views ──────────────────────────────────────────────────────────────

def host_admin_view(host: dict) -> dict:
    """Host as shown in the authenticated admin UI: secrets replaced by a flag."""
    view = {k: v for k, v in host.items() if k not in _HOST_SECRET_KEYS}
    view["bmc_password_set"] = bool(host.get("bmc_password_enc"))
    view["plug_token_set"] = bool(host.get("plug_token_enc"))
    return view


def host_mirror_view(host: dict, instance_names: list[str]) -> dict:
    """Host as mirrored into Valkey for the orchestrator: no secrets, no network identifiers."""
    keep = {
        "id", "name", "shutdown_method", "wake_method", "power_mgmt_enabled",
        "power_protected", "idle_keepalive_s", "boot_timeout_s", "min_uptime_s",
    }
    view = {k: host.get(k) for k in keep}
    view["instances"] = sorted(instance_names)
    return view


def assert_no_sensitive_keys(view: dict) -> None:
    """Raise if a public/mirror view leaks a secret or network identifier."""
    leaked = (_HOST_SECRET_KEYS | _HOST_NETWORK_KEYS) & set(view)
    if leaked:
        raise ValueError(f"sensitive host keys in public view: {sorted(leaked)}")


# ─── Coercion of untrusted UI payloads ───────────────────────────────────────

def coerce_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
        return default


def coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "on", "yes")


def coerce_host(raw: dict, existing: Optional[dict] = None, *, encrypt=None) -> dict:
    """Normalise a host from the UI.

    ``bmc_password`` (plaintext, optional) replaces the stored secret; an empty
    value keeps ``existing['bmc_password_enc']``.  ``encrypt`` is the Fernet
    helper of the database layer (injected to keep this module pure).
    """
    base = new_host()
    host = dict(base)
    for key, default in base.items():
        if key in ("bmc_password_enc",):
            continue
        value = raw.get(key, default)
        if isinstance(default, bool):
            host[key] = coerce_bool(value)
        elif key in ("wol_port", "ssh_port", "boot_timeout_s", "min_uptime_s", "plug_off_delay_s", "plug_on_delay_s"):
            host[key] = coerce_int(value, default)
        elif key == "idle_keepalive_s":
            host[key] = coerce_int(value, None)
        else:
            host[key] = (str(value).strip() if value is not None else "")
    host["id"] = host["id"].lower() or slugify(host["name"])
    host["plug_token_enc"] = (existing or {}).get("plug_token_enc", "")
    plug_token = (raw.get("plug_token") or "").strip()
    if plug_token and encrypt is not None:
        host["plug_token_enc"] = encrypt(plug_token)
    if raw.get("plug_token_clear"):
        host["plug_token_enc"] = ""
    host["bmc_password_enc"] = (existing or {}).get("bmc_password_enc", "")
    plaintext = (raw.get("bmc_password") or "").strip()
    if plaintext and encrypt is not None:
        host["bmc_password_enc"] = encrypt(plaintext)
    if raw.get("bmc_password_clear"):
        host["bmc_password_enc"] = ""
    return host


def coerce_instance(raw: dict, existing: Optional[dict] = None, *, sort_order: int = 0) -> dict:
    """Normalise an instance from the UI; a blank token keeps the stored one."""
    token = (raw.get("token") or "").strip()
    if not token:
        token = (existing or {}).get("token") or "ollama"
    # Merge over the stored settings so keys the UI does not edit (including
    # future/unknown ones) survive a save; ``None`` removes a key.
    settings = dict((existing or {}).get("settings") or {})
    submitted = raw.get("settings")
    if isinstance(submitted, dict):
        for key, value in submitted.items():
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value
    return {
        "name": str(raw.get("name", "")).strip(),
        "host_id": str(raw.get("host_id", "")).strip().lower(),
        "port": coerce_int(raw.get("port"), None),
        # Absent keys keep the stored value; new instances get the OpenAI/Ollama-compatible
        # "/v1" base path every consumer of INFERENCE_SERVERS expects.
        "scheme": (str(raw["scheme"] if "scheme" in raw else (existing or {}).get("scheme") or "http").strip() or "http"),
        "path_suffix": str(raw["path_suffix"] if "path_suffix" in raw
                           else (existing or {}).get("path_suffix", "/v1") or "").strip(),
        "url_override": str(raw.get("url_override") or "").strip(),
        "token": token,
        "idle_keepalive_s": coerce_int(raw.get("idle_keepalive_s"), None),
        "sort_order": sort_order,
        "settings": settings,
    }
