#!/usr/bin/env python3
"""Integrate MoE Sovereign monitoring into already running Prometheus/Grafana.

Used by install.sh. Standard library only (PyYAML is used when available to
carry over extra scrape jobs, but is not required).

Subcommands
  detect               find Prometheus/Grafana instances listening on this host
  host-ip              print this host's primary IPv4 address
  grafana-check        verify Grafana credentials (MOE_GRAFANA_TOKEN or
                       MOE_GRAFANA_USER / MOE_GRAFANA_PASSWORD from the env)
  grafana-import       create/update the MoE datasource, import all dashboards
  prometheus-scrape    write the MoE scrape-config file only
  prometheus-integrate add that file to an existing prometheus.yml via
                       `scrape_config_files`, reload, verify, roll back on error

Credentials are read from the environment, never from argv (argv is visible
to every local user via ps).
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRAPE_FILE_NAME = "moe-sovereign-scrape.yml"
NODE_TARGETS_FILE_NAME = "moe-sovereign-node-targets.yml"
DATASOURCE_UID = "moe-prometheus"
DATASOURCE_NAME = "MoE Sovereign Prometheus"
FOLDER_UID = "moe-sovereign"
FOLDER_TITLE = "MoE Sovereign"
# `scrape_config_files` exists since Prometheus 2.43.
MIN_PROMETHEUS = (2, 43)
COMMON_PORTS = list(range(9090, 9100)) + list(range(3000, 3011))
# Jobs of the bundled prometheus.yml that are covered by the generated core
# jobs (or are meaningless outside the bundled instance).
CORE_JOBS = {"prometheus", "moe-orchestrator", "node-exporter", "cadvisor", "inference-nodes"}

# Installer-local services only: never route through an HTTP proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ── HTTP ─────────────────────────────────────────────────────────────────────

def _request(method: str, url: str, *, data=None, headers=None, timeout: float = 10.0):
    """Return (status, body). status is None when nothing HTTP answered."""
    hdrs = dict(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return None, b""


def _json(raw: bytes):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None


# ── Detection ────────────────────────────────────────────────────────────────

def listening_ports() -> set[int]:
    ports: set[int] = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) > 3 and cols[3] == "0A":
                ports.add(int(cols[1].rsplit(":", 1)[1], 16))
    return ports


def _run(cmd: list[str], timeout: float = 10.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def containers() -> list[dict]:
    """Running containers of docker and podman: name, image, runtime, host ports."""
    found = []
    for rt in ("docker", "podman"):
        if not shutil.which(rt):
            continue
        for line in _run([rt, "ps", "--format", "{{.Names}}|{{.Image}}|{{.Ports}}"]).splitlines():
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            ports = {int(p) for p in re.findall(r":(\d+)->", parts[2])}
            found.append({"name": parts[0], "image": parts[1], "runtime": rt, "ports": ports})
    return found


def candidate_ports(exclude: set[int], ctrs: list[dict]) -> list[int]:
    ports = set(COMMON_PORTS)
    for c in ctrs:
        if re.search(r"prometheus|grafana", c["image"] + c["name"], re.I):
            ports |= c["ports"]
    for line in _run(["ss", "-ltnpH"]).splitlines():
        if re.search(r"prometheus|grafana", line, re.I):
            m = re.search(r":(\d+)\s", line)
            if m:
                ports.add(int(m.group(1)))
    return sorted(p for p in ports if p not in exclude)


def _container_for_port(port: int, ctrs: list[dict], kind: str) -> dict | None:
    match = next((c for c in ctrs if port in c["ports"]), None)
    if match:
        return match
    # network_mode: host publishes nothing; accept an unambiguous candidate.
    host_net = [c for c in ctrs if not c["ports"] and kind in (c["image"] + c["name"]).lower()]
    return host_net[0] if len(host_net) == 1 else None


def _host_path_in_container(ctr: dict, path: str) -> tuple[str, bool]:
    """Map an in-container path to its host path. Returns (host_path, file_mount)."""
    raw = _run([ctr["runtime"], "inspect", "--format", "{{json .Mounts}}", ctr["name"]])
    mounts = _json(raw.encode()) or []
    best = None
    for m in mounts:
        dest, src = m.get("Destination", ""), m.get("Source", "")
        if dest and src and (path == dest or path.startswith(dest.rstrip("/") + "/")):
            if best is None or len(dest) > len(best[0]):
                best = (dest, src)
    if best is None:
        return "", False
    dest, src = best
    return src + path[len(dest):], path == dest


def probe(port: int, ctrs: list[dict]) -> dict | None:
    base = f"http://127.0.0.1:{port}"
    status, raw = _request("GET", base + "/api/v1/status/buildinfo", timeout=1.5)
    data = _json(raw) if status == 200 else None
    if isinstance(data, dict) and data.get("status") == "success" \
            and isinstance(data.get("data"), dict) and "version" in data["data"]:
        info = {"kind": "prometheus", "url": base, "version": data["data"]["version"],
                "config": "", "container": "", "file_mount": False, "lifecycle": False,
                "isolated": False}
        status, raw = _request("GET", base + "/api/v1/status/flags", timeout=1.5)
        flags = (_json(raw) or {}).get("data", {}) if status == 200 else {}
        info["lifecycle"] = str(flags.get("web.enable-lifecycle", "")).lower() == "true"
        cfg = flags.get("config.file", "")
        ctr = _container_for_port(port, ctrs, "prometheus")
        if ctr:
            info["container"] = f"{ctr['runtime']}:{ctr['name']}"
            # Own network namespace (published ports): host loopback is not
            # reachable from inside; host-network containers share it.
            info["isolated"] = bool(ctr["ports"])
            if cfg:
                info["config"], info["file_mount"] = _host_path_in_container(ctr, cfg)
            info["config_in_instance"] = cfg
        else:
            info["config"] = cfg
            info["config_in_instance"] = cfg
        return info
    status, raw = _request("GET", base + "/api/health", timeout=1.5)
    data = _json(raw) if status == 200 else None
    if isinstance(data, dict) and "database" in data and "version" in data:
        ctr = _container_for_port(port, ctrs, "grafana")
        return {"kind": "grafana", "url": base, "version": data["version"],
                "container": f"{ctr['runtime']}:{ctr['name']}" if ctr else "",
                "isolated": bool(ctr and ctr["ports"])}
    return None


def detect(exclude: set[int]) -> list[dict]:
    ctrs = containers()
    listening = listening_ports()
    found = []
    for port in candidate_ports(exclude, ctrs):
        # Outside the common ranges only probe what really listens; inside
        # them probe anyway (WSL2: Windows-side listeners are not in /proc).
        if port not in listening and port not in COMMON_PORTS:
            continue
        info = probe(port, ctrs)
        if info:
            found.append(info)
    return found


def host_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))  # TEST-NET, no packet is sent
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


# ── Grafana ──────────────────────────────────────────────────────────────────

def grafana_headers() -> dict:
    token = os.environ.get("MOE_GRAFANA_TOKEN", "")
    if token:
        return {"Authorization": f"Bearer {token}"}
    user = os.environ.get("MOE_GRAFANA_USER", "")
    password = os.environ.get("MOE_GRAFANA_PASSWORD", "")
    cred = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {cred}"}


def grafana_check(url: str) -> tuple[bool, str]:
    status, _ = _request("GET", url.rstrip("/") + "/api/folders?limit=1", headers=grafana_headers())
    if status == 200:
        return True, "ok"
    if status in (401, 403):
        return False, f"authentication failed (HTTP {status})"
    return False, "Grafana not reachable" if status is None else f"unexpected HTTP {status}"


def _datasource_body(name: str, prom_url: str) -> dict:
    return {"name": name, "uid": DATASOURCE_UID, "type": "prometheus", "access": "proxy",
            "url": prom_url, "isDefault": False,
            "jsonData": {"httpMethod": "POST", "timeInterval": "15s"}}


def grafana_import(url: str, prom_url: str, dashboards_dir: Path) -> list[str]:
    base, hdrs, log = url.rstrip("/"), grafana_headers(), []
    # Datasource with the uid the bundled dashboards reference.
    status, raw = _request("GET", f"{base}/api/datasources/uid/{DATASOURCE_UID}", headers=hdrs)
    if status == 200:
        existing = _json(raw) or {}
        body = _datasource_body(existing.get("name", DATASOURCE_NAME), prom_url)
        status, raw = _request("PUT", f"{base}/api/datasources/uid/{DATASOURCE_UID}", data=body, headers=hdrs)
        verb = "updated"
    else:
        name, status = DATASOURCE_NAME, None
        for attempt in range(1, 4):
            status, raw = _request("POST", f"{base}/api/datasources",
                               data=_datasource_body(name, prom_url), headers=hdrs)
            if status != 409:
                break
            name = f"{DATASOURCE_NAME} ({attempt + 1})"
        verb = "created"
    if status != 200:
        raise RuntimeError(f"datasource could not be {verb}: HTTP {status} {raw[:200]!r}")
    log.append(f"datasource '{DATASOURCE_UID}' {verb} -> {prom_url}")

    status, _ = _request("GET", f"{base}/api/folders/{FOLDER_UID}", headers=hdrs)
    if status != 200:
        status, raw = _request("POST", f"{base}/api/folders",
                           data={"uid": FOLDER_UID, "title": FOLDER_TITLE}, headers=hdrs)
        if status not in (200, 409, 412):
            raise RuntimeError(f"folder could not be created: HTTP {status} {raw[:200]!r}")

    for path in sorted(dashboards_dir.glob("*.json")):
        dash = json.loads(path.read_text(encoding="utf-8"))
        dash["id"] = None
        status, raw = _request("POST", f"{base}/api/dashboards/db", headers=hdrs, data={
            "dashboard": dash, "folderUid": FOLDER_UID, "overwrite": True,
            "message": "Imported by MoE Sovereign install.sh"})
        if status != 200:
            raise RuntimeError(f"dashboard {path.name} failed: HTTP {status} {raw[:200]!r}")
        log.append(f"dashboard imported: {dash.get('title', path.stem)}")
    return log


# ── Prometheus ───────────────────────────────────────────────────────────────

def _q(value: str) -> str:
    return json.dumps(value)  # JSON strings are valid YAML scalars


def _job(name: str, body: list[str]) -> list[str]:
    # Unique job_name (the existing config may already have a "node-exporter"),
    # but keep the job label the bundled dashboards filter on.
    return [f"- job_name: {_q('moe-sovereign-' + name)}",
            "  relabel_configs:",
            "  - target_label: job",
            f"    replacement: {_q(name)}",
            *body]


def _extra_jobs(bundled_config: Path) -> list[str]:
    """Carry over jobs added to the bundled prometheus.yml (e.g. ollama-endpoints)."""
    try:
        import yaml  # type: ignore
    except ImportError:
        return []
    try:
        cfg = yaml.safe_load(bundled_config.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    lines: list[str] = []
    for job in cfg.get("scrape_configs") or []:
        name = job.get("job_name", "")
        if not name or name in CORE_JOBS:
            continue
        job = dict(job)
        job.pop("job_name")
        relabel = list(job.pop("relabel_configs", []) or [])
        relabel.append({"target_label": "job", "replacement": name})
        dumped = yaml.safe_dump({"relabel_configs": relabel, **job}, sort_keys=False)
        lines += [f"- job_name: {_q('moe-sovereign-' + name)}"]
        lines += ["  " + ln for ln in dumped.rstrip("\n").splitlines()]
    return lines


def scrape_config(target_host: str, orchestrator_port: int, node_exporter_port: int,
                  cadvisor_port: int, node_targets: str = "",
                  bundled_config: Path | None = None) -> str:
    t = lambda port: _q(f"{target_host}:{port}")  # noqa: E731
    lines = ["# Generated by MoE Sovereign install.sh — scrape jobs for this MoE host.",
             "# Included from prometheus.yml via `scrape_config_files`.",
             "scrape_configs:"]
    lines += _job("moe-orchestrator", ["  metrics_path: /metrics", "  static_configs:",
                                       f"  - targets: [{t(orchestrator_port)}]"])
    lines += _job("node-exporter", ["  static_configs:", f"  - targets: [{t(node_exporter_port)}]"])
    lines += _job("cadvisor", ["  static_configs:", f"  - targets: [{t(cadvisor_port)}]",
                               "  metric_relabel_configs:",
                               "  - source_labels: [__name__]",
                               "    regex: container_(tasks_state|memory_failures_total)",
                               "    action: drop"])
    if node_targets:
        lines += _job("inference-nodes", ["  scrape_timeout: 10s", "  file_sd_configs:",
                                          f"  - files: [{_q(node_targets)}]",
                                          "    refresh_interval: 60s"])
    if bundled_config is not None:
        lines += _extra_jobs(bundled_config)
    return "\n".join(lines) + "\n"


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", version)[:2])


def add_scrape_config_file(config_text: str, entry: str) -> str | None:
    """Add `entry` to `scrape_config_files`. None when the layout is unsupported."""
    lines = config_text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        m = re.match(r"^scrape_config_files:\s*(#.*)?$", line.rstrip("\n"))
        if not m:
            if re.match(r"^scrape_config_files:", line):
                return None  # flow style ([...]) — leave it to a human
            continue
        j, indent = i + 1, "  "
        while j < len(lines) and (not lines[j].strip() or re.match(r"^\s+(-|#)", lines[j])):
            item = re.match(r"^(\s+)-\s*['\"]?([^'\"#\s]+)", lines[j])
            if item:
                indent = item.group(1)
                if item.group(2) == entry:
                    return config_text
            j += 1
        lines.insert(i + 1, f"{indent}- {entry}\n")
        return "".join(lines)
    sep = "" if config_text.endswith("\n") or not config_text else "\n"
    return f"{config_text}{sep}\nscrape_config_files:\n  - {entry}\n"


def _metric(url: str, name: str) -> float | None:
    """Read one of Prometheus' own metrics from its /metrics endpoint.

    Not via /api/v1/query: an existing Prometheus does not necessarily
    scrape itself, so its reload metrics may be absent from the TSDB.
    """
    status, raw = _request("GET", f"{url}/metrics", timeout=5)
    if status != 200:
        return None
    m = re.search(rf"^{re.escape(name)}(?:{{[^}}]*}})?\s+(\S+)", raw.decode(errors="replace"), re.M)
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def _reload(url: str, lifecycle: bool, container: str) -> bool:
    if lifecycle:
        status, _ = _request("POST", f"{url}/-/reload", timeout=30)
        if status == 200:
            return True
    if container:
        rt, name = container.split(":", 1)
        return subprocess.run([rt, "kill", "--signal", "HUP", name],
                              capture_output=True).returncode == 0
    if shutil.which("systemctl"):
        for unit in ("prometheus", "prometheus.service", "prometheus2"):
            if subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0:
                return subprocess.run(["systemctl", "reload", unit],
                                      capture_output=True).returncode == 0
    return False


def _write_in_place(path: Path, text: str) -> None:
    # In place, not write+rename: a single-file bind mount keeps its inode.
    with open(path, "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(text)
        fh.truncate()


def prometheus_integrate(url: str, config: Path, config_in_instance: str, scrape_text: str,
                         node_targets_src: Path | None, lifecycle: bool, container: str,
                         file_mount: bool) -> tuple[str, str]:
    """Returns (status, message); status is ok | manual | failed."""
    status, raw = _request("GET", f"{url}/api/v1/status/buildinfo", timeout=5)
    version = ((_json(raw) or {}).get("data") or {}).get("version", "") if status == 200 else ""
    if not version:
        return "failed", f"Prometheus at {url} is not reachable"
    if _version_tuple(version) < MIN_PROMETHEUS:
        return "manual", f"Prometheus {version} predates scrape_config_files (needs >= 2.43)"
    if not config.is_file():
        return "manual", f"config file {config} not found on this host"
    if file_mount:
        return "manual", ("prometheus.yml is bind-mounted as a single file; a sibling file "
                          "would not be visible inside the container")
    if not os.access(config, os.W_OK) or not os.access(config.parent, os.W_OK):
        return "manual", f"no write permission for {config}"

    original = config.read_text(encoding="utf-8")
    patched = add_scrape_config_file(original, SCRAPE_FILE_NAME)
    if patched is None:
        return "manual", "scrape_config_files uses flow style; add the entry by hand"

    promtool = shutil.which("promtool")
    before = _metric(url, "prometheus_config_last_reload_success_timestamp_seconds")
    scrape_path = config.parent / SCRAPE_FILE_NAME
    targets_path = config.parent / NODE_TARGETS_FILE_NAME
    backup = config.with_name(config.name + time.strftime(".bak-moe-%Y%m%d%H%M%S"))
    shutil.copy2(config, backup)

    def rollback(reason: str) -> tuple[str, str]:
        _write_in_place(config, original)
        scrape_path.unlink(missing_ok=True)
        targets_path.unlink(missing_ok=True)
        _reload(url, lifecycle, container)
        return "failed", f"{reason} — original configuration restored (backup: {backup})"

    if node_targets_src is not None and node_targets_src.is_file():
        shutil.copyfile(node_targets_src, targets_path)
    scrape_path.write_text(scrape_text, encoding="utf-8")
    if patched != original:
        _write_in_place(config, patched)

    if promtool:
        check = subprocess.run([promtool, "check", "config", str(config)],
                               capture_output=True, text=True)
        if check.returncode != 0:
            return rollback("promtool rejected the configuration: "
                            + (check.stdout + check.stderr).strip()[-300:])

    if not _reload(url, lifecycle, container):
        if promtool:
            return "ok", ("configuration validated with promtool; it takes effect when "
                          f"Prometheus is restarted (backup: {backup})")
        return rollback("Prometheus could not be reloaded (no --web.enable-lifecycle, "
                        "systemd unit or container) and promtool is missing, so the change "
                        "cannot be validated")

    for _ in range(20):
        time.sleep(0.5)
        ok = _metric(url, "prometheus_config_last_reload_successful")
        after = _metric(url, "prometheus_config_last_reload_success_timestamp_seconds")
        if ok == 1.0 and after is not None and (before is None or after > before):
            return "ok", f"scrape jobs active in {config} (backup: {backup})"
        if ok == 0.0:
            return rollback("Prometheus rejected the new configuration on reload")
    if before is None:
        return "ok", f"configuration reloaded (success not verifiable; backup: {backup})"
    return rollback("Prometheus did not confirm the reload")


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("detect")
    d.add_argument("--exclude-ports", default="")
    sub.add_parser("host-ip")
    g = sub.add_parser("grafana-check")
    g.add_argument("--url", required=True)
    gi = sub.add_parser("grafana-import")
    gi.add_argument("--url", required=True)
    gi.add_argument("--prometheus-url", required=True)
    gi.add_argument("--dashboards", required=True, type=Path)
    for name in ("prometheus-scrape", "prometheus-integrate"):
        p = sub.add_parser(name)
        p.add_argument("--target-host", required=True)
        p.add_argument("--orchestrator-port", type=int, required=True)
        p.add_argument("--node-exporter-port", type=int, required=True)
        p.add_argument("--cadvisor-port", type=int, required=True)
        p.add_argument("--node-targets", type=Path)
        p.add_argument("--bundled-config", type=Path)
        if name == "prometheus-scrape":
            p.add_argument("--out", type=Path, required=True)
        else:
            p.add_argument("--url", required=True)
            p.add_argument("--config", type=Path, required=True)
            p.add_argument("--config-in-instance", default="")
            p.add_argument("--container", default="")
            p.add_argument("--lifecycle", action="store_true")
            p.add_argument("--file-mount", action="store_true")
            p.add_argument("--save-snippet", type=Path)
    args = ap.parse_args(argv)

    if args.cmd == "detect":
        exclude = {int(p) for p in args.exclude_ports.replace(",", " ").split() if p.isdigit()}
        for info in detect(exclude):
            # kind|url|version|config|container|lifecycle|file_mount|config_in_instance|isolated
            print("|".join([info["kind"], info["url"], info["version"], info.get("config", ""),
                            info.get("container", ""), "1" if info.get("lifecycle") else "0",
                            "1" if info.get("file_mount") else "0",
                            info.get("config_in_instance", ""),
                            "1" if info.get("isolated") else "0"]))
        return 0
    if args.cmd == "host-ip":
        print(host_ip())
        return 0
    if args.cmd == "grafana-check":
        ok, msg = grafana_check(args.url)
        print(msg)
        return 0 if ok else 1
    if args.cmd == "grafana-import":
        try:
            for line in grafana_import(args.url, args.prometheus_url, args.dashboards):
                print(f"  {line}")
        except RuntimeError as exc:
            print(f"  [!] Grafana import failed: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "prometheus-integrate":
        cfg_dir = str(Path(args.config_in_instance or str(args.config)).parent)
        node_targets = (f"{cfg_dir}/{NODE_TARGETS_FILE_NAME}"
                        if args.node_targets and args.node_targets.is_file() else "")
    else:
        node_targets = str(args.node_targets) if args.node_targets and args.node_targets.is_file() else ""
    text = scrape_config(args.target_host, args.orchestrator_port, args.node_exporter_port,
                         args.cadvisor_port, node_targets, args.bundled_config)
    if args.cmd == "prometheus-scrape":
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(args.out)
        return 0
    if args.save_snippet:
        args.save_snippet.parent.mkdir(parents=True, exist_ok=True)
        args.save_snippet.write_text(text, encoding="utf-8")
    status, msg = prometheus_integrate(args.url, args.config, args.config_in_instance, text,
                                       args.node_targets, args.lifecycle, args.container,
                                       args.file_mount)
    print(f"{status}|{msg}")
    return 0 if status == "ok" else (2 if status == "manual" else 1)


if __name__ == "__main__":
    sys.exit(main())
