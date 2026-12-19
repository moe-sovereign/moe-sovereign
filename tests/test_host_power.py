"""Safety-rule tests for host power management (pure logic + packet format)."""

import pytest

from services import host_power as hp
from services.host_power import InstanceActivity as A

NOW = 100_000.0


def _host(**kw):
    base = dict(power_mgmt_enabled=True, power_protected=False, shutdown_method="ssh",
                wake_method="wol", min_uptime_s=600)
    base.update(kw)
    return base


def _idle(name="a", keepalive=600, last_used=NOW - 2000, loaded=0):
    return A(name, keepalive, last_used, loaded)


def _decide(host=None, acts=None, state=hp.UP, up_since=NOW - 5000):
    return hp.decide_shutdown(host or _host(), acts if acts is not None else [_idle()],
                              now=NOW, state=state, up_since=up_since)


def test_idle_host_shuts_down():
    d = _decide(acts=[_idle("a"), _idle("b", keepalive=1800, last_used=NOW - 1801)])
    assert d.shutdown and d.reason == "idle"


@pytest.mark.parametrize("host,reason", [
    (_host(power_mgmt_enabled=False), "disabled"),
    (_host(power_protected=True), "protected"),
    (_host(shutdown_method="none"), "no_method"),
    (_host(wake_method="none"), "no_method"),
])
def test_host_level_blockers(host, reason):
    d = _decide(host=host)
    assert not d.shutdown and d.reason == reason


@pytest.mark.parametrize("state", [hp.SLEEPING, hp.WAKING, hp.DRAINING, hp.UNKNOWN, hp.WAKE_FAILED])
def test_only_up_hosts_are_shut_down(state):
    assert not _decide(state=state).shutdown


def test_min_uptime_protects_freshly_booted_host():
    assert _decide(up_since=NOW - 100).reason == "min_uptime"
    assert _decide(up_since=None).reason == "min_uptime"


def test_one_busy_instance_blocks_whole_host():
    d = _decide(acts=[_idle("a"), _idle("b", last_used=NOW - 10)])
    assert not d.shutdown and d.reason == "within_keepalive:b"


def test_instance_override_longer_than_host_is_honoured():
    d = _decide(acts=[_idle("a"), _idle("b", keepalive=7200, last_used=NOW - 3600)])
    assert not d.shutdown and d.reason == "within_keepalive:b"


def test_idle_resident_model_does_not_block_shutdown():
    # Ollama keeps the model for its own 24 h keep_alive; the host is idle anyway.
    assert _decide(acts=[_idle("a"), _idle("b", loaded=1, last_used=NOW - 7200)]).shutdown


def test_loaded_model_within_keepalive_still_blocks():
    d = _decide(acts=[_idle("a"), _idle("b", loaded=1, last_used=NOW - 10)])
    assert not d.shutdown and d.reason == "within_keepalive:b"


def test_failed_probe_blocks_shutdown():
    d = _decide(acts=[_idle("a"), _idle("b", loaded=None)])
    assert not d.shutdown and d.reason == "probe_failed:b"


def test_never_used_instance_is_idle_since_boot_not_forever():
    assert _decide(acts=[_idle(last_used=None)]).shutdown
    h = _host(min_uptime_s=0)
    assert not _decide(host=h, acts=[_idle(last_used=None)], up_since=NOW - 100).shutdown


def test_exactly_at_keepalive_is_not_yet_idle():
    assert not _decide(acts=[_idle(keepalive=600, last_used=NOW - 600)]).shutdown
    assert _decide(acts=[_idle(keepalive=600, last_used=NOW - 601)]).shutdown


def test_missing_keepalive_or_instances_blocks():
    assert _decide(acts=[_idle(keepalive=None)]).reason == "no_keepalive:a"
    assert _decide(acts=[]).reason == "no_instances"


def test_state_machine():
    def ns(prev, reach, since=NOW - 10, bt=900):
        return hp.next_state(prev, reachable=reach, now=NOW, since=since, boot_timeout_s=bt)

    assert ns(hp.WAKING, True) == hp.UP
    assert ns(hp.WAKING, False) == hp.WAKING
    assert ns(hp.WAKING, False, since=NOW - 901) == hp.WAKE_FAILED
    assert ns(hp.STOPPING, True) == hp.STOPPING
    assert ns(hp.STOPPING, True, since=NOW - 301) == hp.UP      # shutdown evidently failed
    assert ns(hp.STOPPING, False) == hp.SLEEPING
    assert ns(hp.UP, False) == hp.UNKNOWN                        # vanished: not "sleeping"
    assert ns(hp.SLEEPING, False) == hp.SLEEPING
    assert ns(hp.SLEEPING, True) == hp.UP                        # someone powered it on
    assert ns(hp.DRAINING, True) == hp.DRAINING
    assert ns(hp.DRAINING, False) == hp.UNKNOWN
    assert ns(hp.WAKE_FAILED, True) == hp.UP


def test_magic_packet_format():
    pkt = hp.magic_packet("00:23:24:56:2b:68")
    assert len(pkt) == 102 and pkt[:6] == b"\xff" * 6
    assert pkt[6:12] == bytes.fromhex("002324562b68") and pkt[6:] == pkt[6:12] * 16
    with pytest.raises(ValueError):
        hp.magic_packet("00:23")


@pytest.mark.asyncio
async def test_ipmi_password_never_in_argv(monkeypatch):
    seen = {}

    async def fake_run(argv, *, env_extra=None, timeout=30.0):
        seen["argv"], seen["env"] = argv, env_extra
        return 0, "ok"

    monkeypatch.setattr(hp, "_run", fake_run)
    await hp.ipmi_power({"bmc_ip": "10.0.0.1", "bmc_user": "u"}, "soft", "s3cret")
    assert "s3cret" not in " ".join(seen["argv"]) and seen["env"] == {"IPMI_PASSWORD": "s3cret"}
    with pytest.raises(ValueError):
        await hp.ipmi_power({"bmc_ip": "10.0.0.1", "bmc_user": "u"}, "reset; poweroff", "x")


@pytest.mark.asyncio
async def test_wol_via_relay_runs_fixed_script_with_quoted_args(monkeypatch):
    seen = {}

    async def fake_run(argv, *, env_extra=None, timeout=30.0):
        seen["argv"] = argv
        return 0, ""

    monkeypatch.setattr(hp, "_run", fake_run)
    relay = {"id": "dockerhost", "os_ip": "192.0.2.5", "ssh_user": "philipp", "ssh_port": 22}
    host = {"wake_method": "wol", "wol_mac": "00:23:24:56:2b:68", "wol_broadcast": "192.0.2.255", "wol_port": 9}
    rc, detail = await hp.wake_host(host, "", relay=relay, key_path="/k", known_hosts="/kh")
    assert rc == 0 and "relay" in detail
    assert seen["argv"][-3] == "--" and seen["argv"][-4] == "philipp@192.0.2.5" or "philipp@192.0.2.5" in seen["argv"]
    remote = seen["argv"][-1]
    assert remote.startswith("python3 -c ") and "00:23:24:56:2b:68" in remote and "192.0.2.255" in remote
    with pytest.raises(ValueError):   # invalid MAC never reaches a remote shell
        await hp.send_wol_via_relay(relay, "00:23; poweroff", "192.0.2.255", 9, key_path="/k", known_hosts="/kh")


def test_relay_script_builds_the_same_packet_as_magic_packet():
    ns = {}
    captured = {}

    class FakeSocket:
        def __init__(self, *a): pass
        def setsockopt(self, *a): pass
        def sendto(self, data, addr): captured["data"], captured["addr"] = data, addr

    import sys, types
    fake = types.SimpleNamespace(socket=FakeSocket)
    sys.modules["socket"], real = fake, sys.modules["socket"]
    try:
        sys.argv, old_argv = ["x", "00:23:24:56:2b:68", "192.0.2.255", "9"], sys.argv
        exec(hp._WOL_RELAY_SCRIPT, ns)
    finally:
        sys.modules["socket"] = real
        sys.argv = old_argv
    assert captured["data"] == hp.magic_packet("00:23:24:56:2b:68") and captured["addr"] == ("192.0.2.255", 9)


def test_ssh_probe_never_runs_the_shutdown_itself():
    assert hp.ssh_probe_command("sudo -n systemctl poweroff") == "sudo -n -l systemctl poweroff"
    assert hp.ssh_probe_command("sudo systemctl poweroff") == "sudo -n -l systemctl poweroff"
    assert hp.ssh_probe_command("/sbin/poweroff") == "true"
    assert hp.ssh_probe_command("") == "true"
    for cmd in ("sudo -n systemctl poweroff", "sudo shutdown -h now", "poweroff"):
        assert "poweroff" not in hp.ssh_probe_command(cmd).replace("-l systemctl poweroff", "")


def test_ssh_argv_uses_alias_config_and_per_host_key(tmp_path, monkeypatch):
    cfg = tmp_path / "ssh_config"
    cfg.write_text("Host N11-M10\n  HostName 192.0.2.9\n")
    monkeypatch.setenv("HOST_POWER_SSH_CONFIG", str(cfg))
    host = {"os_ip": "192.0.2.9", "ssh_user": "", "ssh_port": 22, "ssh_host_alias": "N11-M10",
            "ssh_key_path": "/keys/n11"}
    argv = hp.ssh_argv(host, "true", key_path="/global", known_hosts="/kh")
    assert argv[:3] == ["ssh", "-F", str(cfg)] and ["-i", "/keys/n11"] == argv[3:5]
    assert argv[-3:] == ["N11-M10", "--", "true"] and "-p" not in argv and "/global" not in argv


def test_ssh_argv_without_alias_uses_user_ip_port_and_global_key(monkeypatch):
    monkeypatch.delenv("HOST_POWER_SSH_CONFIG", raising=False)
    host = {"os_ip": "192.0.2.9", "ssh_user": "philipp", "ssh_port": 2222, "ssh_host_alias": "", "ssh_key_path": ""}
    argv = hp.ssh_argv(host, "true", key_path="/global", known_hosts="/kh")
    assert "-F" not in argv and argv[argv.index("-i") + 1] == "/global"
    assert argv[-5:] == ["-p", "2222", "philipp@192.0.2.9", "--", "true"]
