"""Home Assistant switched socket: narrow API, no secrets in errors, registry rules."""

import httpx
import pytest

from services import ha_plug, host_inventory as hi, host_registry as hr


class _Client:
    """Stands in for httpx.AsyncClient; records the requests."""
    def __init__(self, status=200, body=None, boom=False):
        self.status, self.body, self.boom, self.requests = status, body or {}, boom, []

    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False

    async def get(self, url, headers=None):
        self.requests.append(("GET", url, headers, None))
        if self.boom:
            raise httpx.ConnectError("http://secret-ha.local refused")
        return httpx.Response(self.status, json=self.body)

    async def post(self, url, headers=None, json=None):
        self.requests.append(("POST", url, headers, json))
        if self.boom:
            raise httpx.ConnectError("http://secret-ha.local refused")
        return httpx.Response(self.status, json=self.body)


@pytest.mark.asyncio
async def test_turn_on_off_use_only_the_switch_services():
    c = _Client()
    await ha_plug.turn_on("http://ha:8123/", "TOK", "switch.n11", client=c)
    await ha_plug.turn_off("http://ha:8123", "TOK", "switch.n11", client=c)
    assert [r[1] for r in c.requests] == ["http://ha:8123/api/services/switch/turn_on",
                                          "http://ha:8123/api/services/switch/turn_off"]
    assert all(r[3] == {"entity_id": "switch.n11"} and r[2]["Authorization"] == "Bearer TOK" for r in c.requests)


@pytest.mark.asyncio
async def test_state_read_and_other_domains_are_refused():
    assert await ha_plug.get_state("http://ha", "T", "switch.n11", client=_Client(body={"state": "on"})) == "on"
    for bad in ("light.kitchen", "switch.", "lock.door", "switch.a/../b"):
        with pytest.raises(ha_plug.PlugError):
            await ha_plug.turn_off("http://ha", "T", bad, client=_Client())


@pytest.mark.asyncio
async def test_errors_never_contain_token_or_url():
    for kwargs in ({"boom": True}, {"status": 401}):
        with pytest.raises(ha_plug.PlugError) as err:
            await ha_plug.turn_off("http://secret-ha.local:8123", "SECRET-TOKEN", "switch.n11", client=_Client(**kwargs))
        assert "SECRET-TOKEN" not in str(err.value) and "secret-ha" not in str(err.value)


def _host(**over):
    base = dict(id="n11", name="N11", os_ip="10.0.0.11", ssh_user="philipp", shutdown_method="ssh",
                plug_enabled=True, plug_ha_url="http://ha.local:8123", plug_entity_id="switch.n11",
                plug_token_enc="enc:T")
    return hr.new_host(**{**base, **over})


def test_validation_requires_url_entity_token_and_shutdown_method():
    assert hr.validate_inventory([_host()], []) == []
    for over, needle in ((dict(plug_ha_url="ftp://x"), "Home Assistant URL"),
                         (dict(plug_entity_id="light.x"), "switch.* entity"),
                         (dict(plug_token_enc=""), "token"),
                         (dict(shutdown_method="none"), "shutdown_method")):
        errs = hr.validate_inventory([_host(**over)], [])
        assert any(needle in e for e in errs), (over, errs)


def test_token_is_encrypted_kept_and_never_in_views():
    enc = lambda p: "enc:" + p
    h = hr.coerce_host({"id": "n11", "name": "N11", "os_ip": "10.0.0.11", "plug_token": "TOK-123"}, None, encrypt=enc)
    assert h["plug_token_enc"] == "enc:TOK-123"
    kept = hr.coerce_host({"id": "n11", "name": "N11", "os_ip": "10.0.0.11"}, h, encrypt=enc)
    assert kept["plug_token_enc"] == "enc:TOK-123"                              # blank keeps
    cleared = hr.coerce_host({"id": "n11", "name": "N11", "os_ip": "10.0.0.11", "plug_token_clear": True}, h, encrypt=enc)
    assert cleared["plug_token_enc"] == ""
    admin = hr.host_admin_view(h)
    assert "plug_token_enc" not in admin and admin["plug_token_set"] is True
    mirror = hr.host_mirror_view(_host(), [])
    for key in ("plug_ha_url", "plug_entity_id", "plug_token_enc", "os_ip"):
        assert key not in mirror
    hr.assert_no_sensitive_keys(mirror)
    with pytest.raises(ValueError):
        hr.assert_no_sensitive_keys({"plug_ha_url": "x"})
    assert "TOK-123" not in str(admin) and "enc:TOK-123" not in str(admin)
