"""Glue-layer tests with an in-memory fake of the admin database module."""

import json

import pytest

from services import host_inventory as hi
from services import host_registry as hr

LEGACY = [
    {"name": "N11-M10", "url": "http://192.168.155.231:11434/v1", "api_type": "ollama", "token": "tok"},
    {"name": "N04-RTX", "url": "http://192.168.155.224:11434/v1", "api_type": "ollama"},
]


class FakeDb:
    def __init__(self):
        self.hosts, self.instances = [], []
        self.saved = 0

    @staticmethod
    def encrypt_api_key(plain):
        return "enc:" + plain if plain else ""

    async def list_inference_hosts(self):
        return [dict(h) for h in self.hosts]

    async def list_inference_instances(self):
        return [dict(i) for i in self.instances]

    async def save_inference_inventory(self, hosts, instances):
        self.hosts, self.instances = [dict(h) for h in hosts], [dict(i) for i in instances]
        self.saved += 1


@pytest.mark.asyncio
async def test_migration_is_idempotent():
    db = FakeDb()
    assert await hi.ensure_migrated(db, LEGACY) is True
    assert await hi.ensure_migrated(db, LEGACY) is False and db.saved == 1
    assert {h["id"] for h in db.hosts} == {"n11", "n04"}


@pytest.mark.asyncio
async def test_migration_with_nothing_to_migrate_is_noop():
    db = FakeDb()
    assert await hi.ensure_migrated(db, []) is False and db.saved == 0


def _payload(db, **host_over):
    hosts = [{**h, **host_over} if h["id"] == "n11" else dict(h) for h in db.hosts]
    return {"hosts": hosts, "instances": [dict(i) for i in db.instances]}


@pytest.mark.asyncio
async def test_apply_keeps_secrets_when_blank_and_replaces_when_given():
    db = FakeDb()
    await hi.ensure_migrated(db, LEGACY)
    db.hosts[0]["bmc_password_enc"] = "enc:old"
    env = {}
    host_id = db.hosts[0]["id"]

    payload = {"hosts": [{**h, "bmc_password": ""} for h in db.hosts],
               "instances": [{**i, "token": ""} for i in db.instances]}
    await hi.apply_inventory(db, payload, env.update)
    assert next(h for h in db.hosts if h["id"] == host_id)["bmc_password_enc"] == "enc:old"
    assert next(i for i in db.instances if i["name"] == "N11-M10")["token"] == "tok"

    payload["hosts"][0]["bmc_password"] = "new-pw"
    await hi.apply_inventory(db, payload, env.update)
    assert next(h for h in db.hosts if h["id"] == host_id)["bmc_password_enc"] == "enc:new-pw"
    # the .env projection never contains the BMC password
    assert "new-pw" not in env["INFERENCE_SERVERS"] and "enc:" not in env["INFERENCE_SERVERS"]


@pytest.mark.asyncio
async def test_apply_rejects_invalid_and_persists_nothing():
    db = FakeDb()
    await hi.ensure_migrated(db, LEGACY)
    saved = db.saved
    payload = {"hosts": [dict(h, idle_keepalive_s=600) for h in db.hosts],
               "instances": [dict(i, idle_keepalive_s=100) for i in db.instances]}
    env = {}
    with pytest.raises(hi.InventoryError) as exc:
        await hi.apply_inventory(db, payload, env.update)
    assert "must be greater" in str(exc.value)
    assert db.saved == saved and env == {}


@pytest.mark.asyncio
async def test_apply_reports_diff_and_projects_to_env():
    db = FakeDb()
    await hi.ensure_migrated(db, LEGACY)
    payload = {"hosts": [dict(h) for h in db.hosts],
               "instances": [i for i in db.instances if i["name"] != "N04-RTX"]
               + [dict(db.instances[0], name="N11-NEW", port=11435)]}
    env = {}
    diff = await hi.apply_inventory(db, payload, env.update)
    assert diff["removed"] == ["N04-RTX"] and [s["name"] for s in diff["added"]] == ["N11-NEW"]
    servers = json.loads(env["INFERENCE_SERVERS"])
    assert {s["name"]: s["url"] for s in servers}["N11-NEW"] == "http://192.168.155.231:11435/v1"


@pytest.mark.asyncio
async def test_mirror_has_no_secrets_or_ips():
    db = FakeDb()
    await hi.ensure_migrated(db, LEGACY)
    db.hosts[0]["bmc_password_enc"] = "enc:secret"

    class Pipe:
        def __init__(self, store): self.store, self.ops = store, []
        def delete(self, *k): self.ops.append(("del", k))
        def hset(self, key, mapping): self.store[key] = mapping
        async def execute(self): return None

    class Redis:
        def __init__(self): self.store = {}
        def pipeline(self): return Pipe(self.store)

    r = Redis()
    await hi.mirror_to_valkey(r, db.hosts, db.instances)
    blob = json.dumps(r.store)
    assert "192.168" not in blob and "secret" not in blob
    assert r.store[hi.MIRROR_INSTANCE_HOST_KEY]["N11-M10"] == "n11"


def test_admin_payload_hides_token_and_password():
    hosts = [hr.new_host(id="h", os_ip="10.0.0.1", bmc_password_enc="enc:x")]
    inst = [{"name": "a", "host_id": "h", "port": 1, "scheme": "http", "path_suffix": "/v1",
             "url_override": "", "token": "sekret", "settings": {}}]
    out = hi.admin_payload(hosts, inst)
    assert "sekret" not in json.dumps(out) and "enc:x" not in json.dumps(out)
    assert out["hosts"][0]["bmc_password_set"] is True and out["instances"][0]["token_set"] is True
    assert out["instances"][0]["url"] == "http://10.0.0.1:1/v1"


@pytest.mark.asyncio
async def test_patch_instance_settings_keeps_db_authoritative():
    db = FakeDb()
    await hi.ensure_migrated(db, LEGACY)
    env = {}
    entry = await hi.patch_instance_settings(db, "N11-M10", {"ontology_enabled": True, "enabled": False}, env.update)
    assert entry["ontology_enabled"] is True and entry["enabled"] is False
    assert next(i for i in db.instances if i["name"] == "N11-M10")["settings"]["ontology_enabled"] is True
    await hi.patch_instance_settings(db, "N11-M10", {"ontology_enabled": None}, env.update)
    assert "ontology_enabled" not in json.loads(env["INFERENCE_SERVERS"])[1]
    assert "ontology_enabled" not in next(i for i in db.instances if i["name"] == "N11-M10")["settings"]
    assert await hi.patch_instance_settings(db, "nope", {"x": 1}, env.update) is None


def test_coerce_instance_merges_settings_and_keeps_unknown_keys():
    existing = {"token": "tok", "settings": {"api_type": "ollama", "future_key": [1], "gpu_count": 2}}
    inst = hr.coerce_instance({"name": "a", "host_id": "H", "port": "11434", "token": "",
                               "settings": {"gpu_count": 4, "vram_gb": None}}, existing)
    assert inst["settings"] == {"api_type": "ollama", "future_key": [1], "gpu_count": 4}
    assert inst["token"] == "tok" and inst["port"] == 11434 and inst["host_id"] == "h"


@pytest.mark.asyncio
async def test_stale_page_cannot_overwrite_newer_inventory():
    db = FakeDb()
    await hi.ensure_migrated(db, LEGACY)
    loaded = hi.admin_payload(db.hosts, db.instances)["version"]       # page A is rendered
    first = _payload(db, notes="from page B")
    first["base_version"] = loaded
    await hi.apply_inventory(db, first, lambda env: None)                # page B saves first
    stale = _payload(db, notes="stale page A")
    stale["base_version"] = loaded                                       # page A still holds the old version
    saved_before = db.saved
    with pytest.raises(hi.InventoryError) as err:
        await hi.apply_inventory(db, stale, lambda env: None)
    assert "reload the page" in err.value.errors[0] and db.saved == saved_before
    assert db.hosts[0]["notes"] == "from page B"
    fresh = _payload(db, notes="current")                                # no base_version (wizard) still works
    await hi.apply_inventory(db, fresh, lambda env: None)
