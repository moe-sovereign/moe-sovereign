"""install.sh host port conflict detection.

Regression: install.sh wrote fixed host ports into .env. A host that already
ran its own Prometheus, Grafana, node_exporter or cAdvisor made `compose up`
fail with "address already in use", and services such as the exporters had
no conflict handling at all.
"""
import re
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
INSTALL = ROOT / "install.sh"
COMPOSE_FILES = [ROOT / "docker-compose.yml", ROOT / "docker-compose.codex.yml"]


def _installer_port_keys() -> set[str]:
    text = INSTALL.read_text(encoding="utf-8")
    block = re.search(r"_MOE_HOST_PORTS=\((.*?)\n\)", text, re.S).group(1)
    return set(re.findall(r'"([A-Z0-9_]+):\d+:[a-z0-9-]+"', block))


def _compose_port_entries() -> list[str]:
    entries = []
    for path in COMPOSE_FILES:
        in_ports = False
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped == "ports:":
                in_ports = True
                continue
            if in_ports and stripped.startswith("- "):
                entries.append(stripped[2:].split("#")[0].strip().strip('"'))
            elif in_ports and stripped:
                in_ports = False
    return entries


def test_every_published_host_port_is_checked_by_the_installer():
    keys = _installer_port_keys()
    missing, hardcoded = [], []
    for entry in _compose_port_entries():
        # "127.0.0.1:${KEY:-1}:9090" / "${KEY}:3000" — host part precedes the
        # container port.
        host = entry.rsplit(":", 1)[0]
        # Last variable of the host part is the port; an optional first one
        # (MONITORING_BIND_ADDR) is the bind address.
        found = re.findall(r"\$\{([A-Z0-9_]+)", host)
        if not found:
            hardcoded.append(entry)
        elif found[-1] not in keys:
            missing.append(found[-1])
    assert not hardcoded, f"host ports without a .env variable: {hardcoded}"
    assert not missing, f"ports not checked by install.sh: {missing}"


def _helpers() -> str:
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index("# ── Host port conflict detection")
    end = text.index("\n}\n", text.index("_env_set() {")) + 3
    return text[start:end]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_foreign_listener_moves_port_and_disabled_groups_are_untouched(tmp_path):
    foreign = socket.socket()
    foreign.bind(("127.0.0.1", 0))
    foreign.listen()
    busy = foreign.getsockname()[1]
    env = tmp_path / ".env"
    env.write_text(
        f"NODE_EXPORTER_HOST_PORT={busy}\nPROMETHEUS_HOST_PORT=1\nGRAFANA_HOST_PORT=1\n"
    )
    script = tmp_path / "t.sh"
    script.write_text(
        "set -euo pipefail\nIFS=$'\\n\\t'\n"
        '_renv() { grep -E "^${1}=" "${MOE_ENV_FILE}" 2>/dev/null | head -1 | cut -d= -f2-; }\n'
        f"MOE_ENV_FILE={env}\nINSTALL_DIR={tmp_path}\n"
        + _helpers()
        + "\n_resolve_host_ports core monitoring\n"
        'for c in "${_MOE_PORTS_CHANGED[@]}"; do _env_set "${c%%=*}" "${c#*=}"; done\n'
        'echo "NEO4J=${NEO4J_HTTP_PORT}"\n'
    )
    try:
        out = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                             timeout=60, check=True).stdout
    finally:
        foreign.close()
    values = dict(line.split("=", 1) for line in env.read_text().splitlines())
    assert values["NODE_EXPORTER_HOST_PORT"] != str(busy)
    assert f"NODE_EXPORTER_HOST_PORT: {busy} is already in use" in out
    # Two services configured onto the same port are separated as well.
    assert values["GRAFANA_HOST_PORT"] == "2"
    assert "already assigned to another MoE service" in out
    # neo4j profile not enabled: its port is neither checked nor changed.
    assert "NEO4J=7474" in out
