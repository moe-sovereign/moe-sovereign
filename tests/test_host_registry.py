"""Pure-logic tests for the host-centric inference inventory."""

import json

import pytest

from services import host_registry as hr

LEGACY = [
    {"name": "N04-RTX", "url": "http://192.168.155.224:11434/v1", "gpu_count": 1,
     "token": "ollama", "api_type": "ollama", "cost_factor": 1.0, "enabled": True,
     "vram_gb": 24, "ontology_enabled": True, "curator_model": "x:1"},
    {"name": "N04-RGTX", "url": "http://192.168.155.224:11435/v1", "gpu_count": 1,
     "token": "secret", "api_type": "ollama", "enabled": True, "timeout": 600,
     "rate_limit_requests": 5.0, "rate_limit_period_amount": 1.0,
     "rate_limit_period_unit": "second", "model_load_delay": 30, "unknown_future_key": [1, 2]},
    {"name": "N11-TM10", "url": "http://192.168.155.231:11434/v1", "api_type": "ollama"},
    {"name": "N11-M10", "url": "http://192.168.155.231:11434/v1", "api_type": "ollama"},
    {"name": "Cloud", "url": "https://api.example.com/v1", "token": "sk-1", "api_type": "openai"},
]


def _strip_projection(entries):
    return [{k: v for k, v in e.items() if k not in hr.PROJECTION_ONLY_KEYS} for e in entries]


def _expected(entries):
    out = []
    for e in entries:
        e = dict(e)
        e.setdefault("token", "ollama")
        out.append(e)
    return out


def test_group_by_ip_names_and_protection():
    hosts, instances = hr.group_legacy_servers(LEGACY)
    by_id = {h["id"]: h for h in hosts}
    assert set(by_id) == {"n04", "n11", "external"}
    assert by_id["n04"]["os_ip"] == "192.168.155.224"
    assert by_id["n04"]["power_protected"] is True
    assert by_id["n04"]["power_mgmt_enabled"] is False
    assert {i["name"] for i in instances if i["host_id"] == "n04"} == {"N04-RTX", "N04-RGTX"}
    # two logical instances on one port stay two instances
    assert len([i for i in instances if i["host_id"] == "n11"]) == 2


def test_projection_roundtrip_is_lossless():
    hosts, instances = hr.group_legacy_servers(LEGACY)
    projected = _strip_projection(hr.project_servers(hosts, instances))
    assert projected == _expected(LEGACY)


def test_roundtrip_survives_json_serialisation():
    hosts, instances = hr.group_legacy_servers(LEGACY)
    hosts2, instances2 = json.loads(json.dumps([hosts, instances]))
    assert _strip_projection(hr.project_servers(hosts2, instances2)) == _expected(LEGACY)


def test_projection_adds_host_but_not_for_external():
    hosts, instances = hr.group_legacy_servers(LEGACY)
    proj = {e["name"]: e for e in hr.project_servers(hosts, instances)}
    assert proj["N04-RTX"]["host"] == "n04"
    assert "host" not in proj["Cloud"]


def test_projection_skips_orphans():
    hosts, instances = hr.group_legacy_servers(LEGACY)
    instances.append({"name": "orphan", "host_id": "gone", "port": 1, "sort_order": 99})
    assert "orphan" not in {e["name"] for e in hr.project_servers(hosts, instances)}


def test_url_without_port_roundtrips():
    hosts, instances = hr.group_legacy_servers([{"name": "A-1", "url": "http://10.0.0.5/v1"}])
    assert hr.project_servers(hosts, instances)[0]["url"] == "http://10.0.0.5/v1"


def test_effective_keepalive_override_only_extends():
    host = hr.new_host(id="h", idle_keepalive_s=600)
    assert hr.effective_keepalive(host, {"idle_keepalive_s": None}) == 600
    assert hr.effective_keepalive(host, {"idle_keepalive_s": 1800}) == 1800
    assert hr.effective_keepalive(host, {"idle_keepalive_s": 60}) == 600
    assert hr.effective_keepalive(hr.new_host(id="h"), {"idle_keepalive_s": 1800}) is None


def _valid_host(**kw):
    base = dict(id="n11", name="N11", os_ip="192.168.155.231", ssh_user="philipp",
                shutdown_method="ssh", wake_method="wol", wol_mac="00:23:24:56:2b:68",
                wol_broadcast="192.168.155.255", idle_keepalive_s=600, power_mgmt_enabled=True)
    base.update(kw)
    return hr.new_host(**base)


def _inst(**kw):
    base = dict(name="N11-M10", host_id="n11", port=11434, scheme="http", path_suffix="/v1",
                url_override="", idle_keepalive_s=None, settings={})
    base.update(kw)
    return base


def test_valid_inventory_has_no_errors():
    assert hr.validate_inventory([_valid_host()], [_inst()]) == []


def test_keepalive_override_must_exceed_host():
    errs = hr.validate_inventory([_valid_host()], [_inst(idle_keepalive_s=600)])
    assert any("must be greater" in e for e in errs)
    errs = hr.validate_inventory([_valid_host()], [_inst(idle_keepalive_s=100)])
    assert any("must be greater" in e for e in errs)
    assert hr.validate_inventory([_valid_host()], [_inst(idle_keepalive_s=601)]) == []


def test_keepalive_override_needs_host_keepalive():
    errs = hr.validate_inventory([_valid_host(idle_keepalive_s=None, power_mgmt_enabled=False)],
                                 [_inst(idle_keepalive_s=900)])
    assert any("needs a host keepalive" in e for e in errs)


@pytest.mark.parametrize("override,fragment", [
    (dict(wake_method="none", wol_mac=""), "wake_method"),
    (dict(shutdown_method="none"), "shutdown_method"),
    (dict(idle_keepalive_s=None), "idle_keepalive_s"),
    (dict(ssh_user=""), "ssh_user"),
    (dict(wol_mac=""), "wol_mac"),
    (dict(wol_mac="nonsense"), "MAC"),
    (dict(shutdown_method="redfish_graceful"), "bmc"),
])
def test_power_management_requires_complete_config(override, fragment):
    errs = hr.validate_inventory([_valid_host(**override)], [_inst()])
    assert any(fragment in e for e in errs), errs


def test_redfish_requires_bmc_fields_and_type():
    host = _valid_host(shutdown_method="redfish_graceful", wake_method="redfish",
                       bmc_ip="192.168.155.172", bmc_user="admin", bmc_type="redfish")
    assert hr.validate_inventory([host], [_inst()]) == []
    host["bmc_type"] = "ipmi"
    assert any("bmc_type=redfish" in e for e in hr.validate_inventory([host], [_inst()]))


def test_inventory_structural_errors():
    errs = hr.validate_inventory([_valid_host(), _valid_host()], [_inst(), _inst(port=0, host_id="zz")])
    joined = " | ".join(errs)
    assert "duplicate id" in joined and "duplicate name" in joined and "unknown host" in joined


def test_external_host_rules():
    ext = hr.new_host(id=hr.EXTERNAL_HOST_ID, name="External")
    assert hr.validate_inventory([ext], [_inst(host_id="external", port=None)])  # missing URL
    ok = _inst(host_id="external", port=None, url_override="https://api.example.com/v1")
    assert hr.validate_inventory([ext], [ok]) == []
    ext["power_mgmt_enabled"] = True
    assert any("not available" in e for e in hr.validate_inventory([ext], [ok]))


def test_views_do_not_leak_secrets_or_network_identifiers():
    host = _valid_host(bmc_password_enc="gAAAA-secret", bmc_ip="192.168.155.172",
                       bmc_mac="18:c0:4d:e3:80:14", bmc_user="admin")
    admin = hr.host_admin_view(host)
    assert "bmc_password_enc" not in admin and admin["bmc_password_set"] is True
    mirror = hr.host_mirror_view(host, ["b", "a"])
    hr.assert_no_sensitive_keys(mirror)
    assert mirror["instances"] == ["a", "b"]
    assert "192.168" not in json.dumps(mirror)
    with pytest.raises(ValueError):
        hr.assert_no_sensitive_keys({"os_ip": "x"})


def test_coerce_instance_defaults_keep_v1_path_and_scheme():
    new = hr.coerce_instance({"name": "a", "host_id": "h", "port": 11434})
    assert new["path_suffix"] == "/v1" and new["scheme"] == "http"
    existing = {"scheme": "https", "path_suffix": "", "settings": {}}
    kept = hr.coerce_instance({"name": "a", "host_id": "h", "port": 1}, existing)
    assert kept["scheme"] == "https" and kept["path_suffix"] == ""
    assert hr.coerce_instance({"name": "a", "host_id": "h", "port": 1, "path_suffix": "/x"}, existing)["path_suffix"] == "/x"


def test_wol_relay_must_be_a_defined_ssh_host():
    host = _valid_host(wol_relay="dock")
    assert any("not a defined host" in e for e in hr.validate_inventory([host], [_inst()]))
    dock = hr.new_host(id="dock", name="Dock", os_ip="192.168.155.225", shutdown_method="none", wake_method="none")
    assert any("needs an ssh_user" in e for e in hr.validate_inventory([host, dock], [_inst()]))
    dock["ssh_user"] = "philipp"
    assert hr.validate_inventory([host, dock], [_inst()]) == []
    assert any("itself" in e for e in hr.validate_inventory([_valid_host(wol_relay="n11")], [_inst()]))


def test_ssh_alias_and_key_path_validation():
    ok = _valid_host(shutdown_method="ssh", ssh_user="", ssh_host_alias="N11-M10", ssh_key_path="/app/data/host_power/id")
    assert hr.validate_inventory([ok], [_inst()]) == []
    for bad in ({"ssh_host_alias": "-oProxyCommand=x"}, {"ssh_host_alias": "a b"},
                {"ssh_key_path": "relative/key"}, {"ssh_key_path": "/keys/../etc/shadow"}, {"ssh_key_path": "/k;rm"}):
        errs = hr.validate_inventory([{**ok, **bad}], [_inst()])
        assert errs, bad
    assert any("ssh_user or an ssh_host_alias" in e for e in
               hr.validate_inventory([{**ok, "ssh_host_alias": ""}], [_inst()]))
