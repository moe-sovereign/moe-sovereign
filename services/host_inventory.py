"""Glue between the host-centric inventory tables, the legacy ``.env`` list and Valkey.

``db`` is the admin database module (injected so this module stays importable
and testable without a connection pool).
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Callable, Optional

from services import host_registry as hr

logger = logging.getLogger(__name__)

MIRROR_HOSTS_KEY = "moe:hosts"
MIRROR_INSTANCE_HOST_KEY = "moe:instance_host"


class InventoryError(ValueError):
    """Raised with all validation messages when a submitted inventory is invalid."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def inventory_version(hosts: list[dict], instances: list[dict]) -> str:
    """Fingerprint of the stored inventory (secrets only enter the hash, never the output).

    The servers page carries it back on save: a page that was loaded before the
    inventory changed elsewhere must not overwrite the newer values with its stale form."""
    blob = json.dumps({"hosts": hosts, "instances": instances}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def servers_json(servers: list[dict]) -> str:
    return json.dumps(servers, ensure_ascii=False, separators=(",", ":"))


async def ensure_migrated(db: Any, legacy_servers: list[dict]) -> bool:
    """Create hosts/instances from the legacy list when the tables are empty.

    Idempotent: returns True only when a migration was performed.
    """
    if await db.list_inference_hosts():
        return False
    if not legacy_servers:
        return False
    hosts, instances = hr.group_legacy_servers(legacy_servers)
    errors = hr.validate_inventory(hosts, instances)
    if errors:
        raise InventoryError(errors)
    await db.save_inference_inventory(hosts, instances)
    logger.info("Migrated %d legacy inference servers into %d hosts", len(instances), len(hosts))
    return True


async def load_inventory(db: Any) -> tuple[list[dict], list[dict]]:
    return await db.list_inference_hosts(), await db.list_inference_instances()


async def apply_inventory(
    db: Any,
    payload: dict,
    write_env: Callable[[dict], Any],
) -> dict:
    """Validate and persist a submitted inventory, then refresh the ``.env`` projection.

    Returns ``{"servers", "removed", "added", "hosts", "instances"}``; raises
    :class:`InventoryError` (nothing persisted) when validation fails.
    """
    old_hosts, old_instances = await load_inventory(db)
    base = payload.get("base_version")
    if base and base != inventory_version(old_hosts, old_instances):
        raise InventoryError([
            "The host inventory was changed since this page was loaded - reload the page "
            "and repeat your change (nothing was saved)"])
    old_host_map = {h["id"]: h for h in old_hosts}
    old_inst_map = {i["name"]: i for i in old_instances}

    hosts = []
    for raw in payload.get("hosts") or []:
        rid = str(raw.get("id") or "").strip().lower()
        hosts.append(hr.coerce_host(raw, old_host_map.get(rid), encrypt=db.encrypt_api_key))
    instances = []
    for idx, raw in enumerate(payload.get("instances") or []):
        existing = old_inst_map.get(str(raw.get("name", "")).strip())
        instances.append(hr.coerce_instance(raw, existing, sort_order=idx))

    errors = hr.validate_inventory(hosts, instances)
    if errors:
        raise InventoryError(errors)

    await db.save_inference_inventory(hosts, instances)
    servers = hr.project_servers(hosts, instances)
    write_env({"INFERENCE_SERVERS": servers_json(servers)})

    old_names = {i["name"] for i in old_instances}
    new_names = {i["name"] for i in instances}
    return {
        "servers": servers,
        "removed": sorted(old_names - new_names),
        "added": [s for s in servers if s["name"] not in old_names],
        "hosts": hosts,
        "instances": instances,
    }


async def mirror_to_valkey(redis_cli: Any, hosts: list[dict], instances: list[dict]) -> None:
    """Publish a secret-free host view so the orchestrator needs no DB access."""
    if redis_cli is None:
        return
    by_host: dict[str, list[str]] = {}
    for inst in instances:
        by_host.setdefault(inst["host_id"], []).append(inst["name"])
    mapping = {}
    for h in hosts:
        view = hr.host_mirror_view(h, by_host.get(h["id"], []))
        hr.assert_no_sensitive_keys(view)
        mapping[h["id"]] = json.dumps(view, ensure_ascii=False)
    inst_map = {i["name"]: i["host_id"] for i in instances}
    pipe = redis_cli.pipeline()
    pipe.delete(MIRROR_HOSTS_KEY, MIRROR_INSTANCE_HOST_KEY)
    if mapping:
        pipe.hset(MIRROR_HOSTS_KEY, mapping=mapping)
    if inst_map:
        pipe.hset(MIRROR_INSTANCE_HOST_KEY, mapping=inst_map)
    await pipe.execute()


def admin_payload(hosts: list[dict], instances: list[dict]) -> dict:
    """Inventory for the admin UI: no BMC password, no instance token."""
    return {
        "version": inventory_version(hosts, instances),
        "hosts": [hr.host_admin_view(h) for h in hosts],
        "instances": [
            {**{k: v for k, v in i.items() if k != "token"},
             "token_set": bool(i.get("token") and i["token"] != "ollama"),
             "url": hr.instance_url(next((h for h in hosts if h["id"] == i["host_id"]), None), i)}
            for i in instances
        ],
    }


async def patch_instance_settings(
    db: Any,
    name: str,
    updates: dict,
    write_env: Callable[[dict], Any],
) -> Optional[dict]:
    """Patch settings keys of one instance (``None``/"" removes a key) and re-project.

    Used by the quick toggles (active, ontology) so the database stays the
    single authority.  Returns the projected legacy entry, or None if unknown.
    """
    hosts, instances = await load_inventory(db)
    target = next((i for i in instances if i["name"] == name), None)
    if target is None:
        return None
    settings = dict(target.get("settings") or {})
    for key, value in updates.items():
        if value is None or value == "":
            settings.pop(key, None)
        else:
            settings[key] = value
    target["settings"] = settings
    await db.save_inference_inventory(hosts, instances)
    servers = hr.project_servers(hosts, instances)
    write_env({"INFERENCE_SERVERS": servers_json(servers)})
    return next((s for s in servers if s["name"] == name), None)
