"""scripts/monitoring_integration.py — reuse of existing Prometheus/Grafana.

install.sh asks whether MoE Sovereign is integrated into an already running
Prometheus/Grafana or gets its own instances. These tests drive the helper
against small fake Prometheus/Grafana HTTP servers.
"""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("monitoring_integration",
                                               ROOT / "scripts" / "monitoring_integration.py")
mi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mi)


class _Fake:
    """Tiny HTTP server; `routes` maps (method, path-prefix) -> handler(req, body)."""

    def __init__(self, routes):
        fake = self
        self.routes = routes
        self.calls = []

        class H(BaseHTTPRequestHandler):
            def _do(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.calls.append((self.command, self.path, body, dict(self.headers)))
                for (method, prefix), fn in fake.routes.items():
                    if method == self.command and self.path.startswith(prefix):
                        status, payload = fn(self.path, body)
                        break
                else:
                    status, payload = 404, {"message": "not found"}
                text = isinstance(payload, str)
                raw = payload.encode() if text else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain" if text else "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = _do

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake():
    servers = []

    def make(routes):
        s = _Fake(routes)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


# ── scrape_config_files patching ────────────────────────────────────────────

def test_adds_scrape_config_files_block_when_missing():
    out = mi.add_scrape_config_file("global:\n  scrape_interval: 15s\n", "moe.yml")
    assert out.endswith("scrape_config_files:\n  - moe.yml\n")


def test_appends_to_existing_block_with_its_indentation():
    cfg = "scrape_config_files:\n    - other.yml\nscrape_configs: []\n"
    out = mi.add_scrape_config_file(cfg, "moe.yml")
    assert "scrape_config_files:\n    - moe.yml\n    - other.yml\n" in out


def test_is_idempotent_and_refuses_flow_style():
    cfg = "scrape_config_files:\n  - 'moe.yml'\n"
    assert mi.add_scrape_config_file(cfg, "moe.yml") == cfg
    assert mi.add_scrape_config_file("scrape_config_files: [a.yml]\n", "moe.yml") is None


def test_scrape_config_keeps_dashboard_job_labels_and_is_valid_yaml(tmp_path):
    yaml = pytest.importorskip("yaml")
    bundled = tmp_path / "prometheus.yml"
    bundled.write_text(
        "scrape_configs:\n"
        "- job_name: node-exporter\n  static_configs:\n  - targets: [node-exporter:9100]\n"
        "- job_name: ollama-endpoints\n  static_configs:\n  - targets: ['10.0.0.5:11434']\n"
    )
    text = mi.scrape_config("192.168.1.10", 8002, 9101, 9338, "/etc/prometheus/n.yml", bundled)
    jobs = {j["job_name"]: j for j in yaml.safe_load(text)["scrape_configs"]}
    assert set(jobs) == {"moe-sovereign-moe-orchestrator", "moe-sovereign-node-exporter",
                         "moe-sovereign-cadvisor", "moe-sovereign-inference-nodes",
                         "moe-sovereign-ollama-endpoints"}
    # Unique job_name in the foreign config, original job label for the dashboards.
    assert jobs["moe-sovereign-node-exporter"]["relabel_configs"] == [
        {"target_label": "job", "replacement": "node-exporter"}]
    assert jobs["moe-sovereign-node-exporter"]["static_configs"][0]["targets"] == ["192.168.1.10:9101"]
    assert jobs["moe-sovereign-ollama-endpoints"]["relabel_configs"][-1]["replacement"] == "ollama-endpoints"


# ── detection ────────────────────────────────────────────────────────────────

def _prom_routes(lifecycle=True, reload_ok=True, version="2.53.0"):
    state = {"ts": 100.0, "ok": 1.0}

    def metrics(path, _):
        return 200, ("# HELP prometheus_config_last_reload_successful x\n"
                     f"prometheus_config_last_reload_successful {state['ok']}\n"
                     f"prometheus_config_last_reload_success_timestamp_seconds {state['ts']:e}\n")

    def reload(path, _):
        # Like Prometheus: the success timestamp only moves on a good reload.
        state["ok"] = 1.0 if reload_ok else 0.0
        if reload_ok:
            state["ts"] += 1
        return (200, {}) if reload_ok else (500, "failed to reload config")

    return {
        ("GET", "/api/v1/status/buildinfo"): lambda p, b: (200, {"status": "success", "data": {"version": version}}),
        ("GET", "/api/v1/status/flags"): lambda p, b: (200, {"status": "success", "data": {
            "config.file": "/etc/prometheus/prometheus.yml",
            "web.enable-lifecycle": "true" if lifecycle else "false"}}),
        ("GET", "/metrics"): metrics,
        ("POST", "/-/reload"): reload,
    }


def test_probe_identifies_prometheus_and_grafana(fake, monkeypatch):
    prom = fake(_prom_routes())
    graf = fake({("GET", "/api/health"): lambda p, b: (200, {"database": "ok", "version": "11.2.0"})})
    other = fake({})
    assert mi.probe(prom.port, [])["kind"] == "prometheus"
    assert mi.probe(prom.port, [])["lifecycle"] is True
    assert mi.probe(graf.port, []) == {"kind": "grafana", "url": graf.url, "version": "11.2.0",
                                      "container": "", "isolated": False}
    assert mi.probe(other.port, []) is None


def test_detect_skips_excluded_own_ports(fake, monkeypatch):
    prom = fake(_prom_routes())
    monkeypatch.setattr(mi, "containers", lambda: [])
    monkeypatch.setattr(mi, "COMMON_PORTS", [prom.port])
    assert [i["url"] for i in mi.detect(set())] == [prom.url]
    assert mi.detect({prom.port}) == []


# ── Prometheus integration ──────────────────────────────────────────────────

def _cfg(tmp_path):
    cfg = tmp_path / "prometheus.yml"
    cfg.write_text("global:\n  scrape_interval: 15s\n")
    return cfg


def test_integrate_patches_reloads_and_verifies(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(mi.shutil, "which", lambda name: None)  # no promtool
    prom = fake(_prom_routes())
    cfg = _cfg(tmp_path)
    status, msg = mi.prometheus_integrate(prom.url, cfg, str(cfg), "scrape_configs: []\n",
                                          None, True, "", False)
    assert status == "ok", msg
    assert "scrape_config_files:\n  - moe-sovereign-scrape.yml" in cfg.read_text()
    assert (tmp_path / mi.SCRAPE_FILE_NAME).read_text() == "scrape_configs: []\n"
    assert list(tmp_path.glob("prometheus.yml.bak-moe-*"))


def test_integrate_rolls_back_when_prometheus_rejects_the_config(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(mi.shutil, "which", lambda name: None)
    prom = fake(_prom_routes(reload_ok=False))
    cfg = _cfg(tmp_path)
    original = cfg.read_text()
    status, msg = mi.prometheus_integrate(prom.url, cfg, str(cfg), "bad\n", None, True, "", False)
    assert status == "failed"
    assert "restored" in msg
    assert cfg.read_text() == original
    assert not (tmp_path / mi.SCRAPE_FILE_NAME).exists()


def test_integrate_refuses_when_change_cannot_be_validated(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(mi.shutil, "which", lambda name: None)  # no promtool, no systemctl
    prom = fake(_prom_routes(lifecycle=False))
    cfg = _cfg(tmp_path)
    original = cfg.read_text()
    status, _ = mi.prometheus_integrate(prom.url, cfg, str(cfg), "x\n", None, False, "", False)
    assert status == "failed"
    assert cfg.read_text() == original


@pytest.mark.parametrize("version,file_mount,expected", [
    ("2.42.0", False, "predates"), ("2.53.0", True, "single file")])
def test_integrate_leaves_unsupported_setups_to_the_operator(fake, tmp_path, version, file_mount, expected):
    prom = fake(_prom_routes(version=version))
    cfg = _cfg(tmp_path)
    original = cfg.read_text()
    status, msg = mi.prometheus_integrate(prom.url, cfg, str(cfg), "x\n", None, True, "", file_mount)
    assert status == "manual" and expected in msg
    assert cfg.read_text() == original


# ── Grafana import ───────────────────────────────────────────────────────────

def test_grafana_import_creates_datasource_folder_and_dashboards(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("MOE_GRAFANA_TOKEN", "glsa_secret")
    names = []

    def create_ds(path, body):
        names.append(body["name"])
        # First name collides with a datasource the operator already has.
        return (409, {"message": "exists"}) if len(names) == 1 else (200, {"id": 1})

    graf = fake({
        ("GET", "/api/folders?limit"): lambda p, b: (200, []),
        ("POST", "/api/datasources"): create_ds,
        ("POST", "/api/folders"): lambda p, b: (200, {"uid": b["uid"]}),
        ("POST", "/api/dashboards/db"): lambda p, b: (200, {"status": "success"}),
    })
    dash_dir = tmp_path / "dashboards"
    dash_dir.mkdir()
    (dash_dir / "a.json").write_text(json.dumps({"id": 7, "uid": "moe-a", "title": "A"}))

    assert mi.grafana_check(graf.url) == (True, "ok")
    log = mi.grafana_import(graf.url, "http://10.0.0.2:9090", dash_dir)

    assert names == ["MoE Sovereign Prometheus", "MoE Sovereign Prometheus (2)"]
    ds_call = next(c for c in graf.calls if c[0] == "POST" and c[1] == "/api/datasources")
    assert ds_call[2]["uid"] == "moe-prometheus" and ds_call[2]["url"] == "http://10.0.0.2:9090"
    dash_call = next(c for c in graf.calls if c[1] == "/api/dashboards/db")
    assert dash_call[2]["dashboard"]["id"] is None
    assert dash_call[2]["folderUid"] == "moe-sovereign" and dash_call[2]["overwrite"] is True
    assert all(c[3]["Authorization"] == "Bearer glsa_secret" for c in graf.calls)
    assert "dashboard imported: A" in log


def test_grafana_import_updates_existing_moe_datasource(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("MOE_GRAFANA_TOKEN", "")
    monkeypatch.setenv("MOE_GRAFANA_USER", "admin")
    monkeypatch.setenv("MOE_GRAFANA_PASSWORD", "pw")
    graf = fake({
        ("GET", "/api/datasources/uid/moe-prometheus"): lambda p, b: (200, {"name": "Mine"}),
        ("PUT", "/api/datasources/uid/moe-prometheus"): lambda p, b: (200, {}),
        ("GET", "/api/folders/moe-sovereign"): lambda p, b: (200, {}),
    })
    (tmp_path / "d").mkdir()
    mi.grafana_import(graf.url, "http://x:9090", tmp_path / "d")
    put = next(c for c in graf.calls if c[0] == "PUT")
    assert put[2]["name"] == "Mine" and put[2]["url"] == "http://x:9090"
    assert put[3]["Authorization"].startswith("Basic ")


def test_grafana_check_reports_bad_credentials(fake, monkeypatch):
    monkeypatch.setenv("MOE_GRAFANA_TOKEN", "wrong")
    graf = fake({("GET", "/api/folders"): lambda p, b: (401, {"message": "invalid"})})
    ok, msg = mi.grafana_check(graf.url)
    assert not ok and "401" in msg


def test_bundled_dashboards_reference_the_datasource_uid_the_import_creates():
    for path in (ROOT / "grafana" / "dashboards").glob("*.json"):
        text = path.read_text(encoding="utf-8")
        uids = {m for m in __import__("re").findall(r'"datasource":\s*\{[^}]*"uid":\s*"([^"]+)"', text)}
        assert uids <= {mi.DATASOURCE_UID, "-- Grafana --", "grafana"}, (path.name, uids)
