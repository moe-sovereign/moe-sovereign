#!/usr/bin/env python3
"""Knowledge-loop benchmark over OpenCode: research, cache replay, knowledge-base recall.

    MOE_BENCH_API_KEY=... python3 run.py run            # full run
    MOE_BENCH_API_KEY=... python3 run.py smoke          # one research question, template arm
    python3 run.py cleanup <runid> [--apply]            # list (and delete) what a run left behind
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import evaluate  # noqa: E402
import probes  # noqa: E402
from proxy import Recorder  # noqa: E402

MODEL = "qwen4:35b-a3b@N04-RTX"
TEMPLATE = "bench-qwen4-knowledge"
MOE_URL = os.getenv("MOE_BENCH_URL", "http://127.0.0.1:8002")
ADMIN_CONTAINER = "moe-admin"
OPENCODE = shutil.which("opencode") or str(Path.home() / ".opencode/bin/opencode")
ROOT = Path.home() / "moe-bench-knowledge"
RESULTS = HERE.parent / "results"
RECALL_TOOLS = ["read"]
# websearch asks interactively for a search integration and fails in `opencode run`
RESEARCH_TOOLS = ["read", "glob", "grep", "webfetch"]

_TEMPLATE_CODE = r'''
import asyncio, json, sys
sys.path.insert(0, "/app")
import database as db
P = json.loads(sys.stdin.read())
async def main():
    await db.init_db()
    user = await db.get_user_by_username("horndev")
    mine = [t for t in await db.list_user_templates(user["id"]) if t["name"] == P["name"]]
    if P["action"] == "create" and not mine:
        cfg = {"tool_expert_model": P["model"], "judge_model": P["model"],
               "agent_cache": True, "agent_graphrag": True, "agent_ingest": True}
        await db.create_user_template(user["id"], P["name"], "OpenCode knowledge-loop benchmark", 1.0, cfg)
    if P["action"] == "delete":
        for t in mine:
            await db.delete_user_template(t["id"], user["id"])
    await db.sync_user_to_redis(user["id"])
    print(json.dumps({"user_id": user["id"]}))
asyncio.run(main())
'''


def template(action: str) -> str:
    """Create or delete the benchmark template; retried because the admin container may be restarting."""
    for attempt in range(3):
        proc = subprocess.run(["docker", "exec", "-i", ADMIN_CONTAINER, "python3", "-c", _TEMPLATE_CODE],
                              input=json.dumps({"action": action, "name": TEMPLATE, "model": MODEL}),
                              capture_output=True, text=True, timeout=120)
        if proc.returncode == 0:
            return json.loads(proc.stdout.strip().splitlines()[-1])["user_id"]
        time.sleep(30)
    raise RuntimeError(f"template {action} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-600:]}")


def make_topic(arm: str, research: Path) -> dict:
    """Invented facts with a run-unique suffix, spread over several files."""
    tag = lambda: secrets.token_hex(2).upper()  # noqa: E731
    plant, plant2 = f"Korvath-{tag()}", f"Zelmora-{tag()}"
    coolant, company = f"Velanit-{tag()}", f"Brennweg-{tag()} Systeme"
    person = f"Mirela Ostvang-{tag()}"
    folder = research / f"werk-{arm}"
    folder.mkdir(parents=True)
    (folder / "anlagenregister.md").write_text(
        f"# Anlagenregister\n\n- Die Anlage {plant} verwendet das Kühlmittel {coolant}.\n"
        f"- Die Anlage {plant} steht in Halle 7.\n")
    (folder / "lieferanten.csv").write_text(
        f"stoff;hersteller\n{coolant};{company}\nSchmierfett K2;Muster GmbH\n")
    (folder / "ansprechpartner.txt").write_text(
        f"Beim Unternehmen {company} ist {person} für die Kühlmittel verantwortlich.\n")
    return {"plant": plant, "plant2": plant2, "coolant": coolant, "company": company, "person": person}


def latest_release(repo: str) -> str:
    r = httpx.get(f"https://api.github.com/repos/{repo}/releases/latest", timeout=30,
                  headers={"User-Agent": "moe-bench"})
    r.raise_for_status()
    return r.json()["tag_name"].lstrip("v")


def opencode_env(base: Path, proxy_url: str, tools: list[str]) -> dict:
    """Own XDG tree: no global MCP servers, plugins, instructions or sessions."""
    permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
    permissions += [{"action": t, "resource": "*", "effect": "allow"} for t in tools]
    config = {"$schema": "https://opencode.ai/config.json", "permissions": permissions, "providers": {"moebench": {
        "name": "MoE bench", "package": "@ai-sdk/openai-compatible",
        "settings": {"baseURL": proxy_url, "apiKey": "injected-by-proxy"},
        "models": {"tmpl": {"name": "template", "modelID": TEMPLATE}, "direct": {"name": "direct", "modelID": MODEL}}}}}
    (base / "config/opencode").mkdir(parents=True, exist_ok=True)
    (base / "config/opencode/opencode.json").write_text(json.dumps(config, indent=1))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MOE_", "OPENCODE_"))}
    for name in ("config", "data", "state", "cache"):
        env[f"XDG_{name.upper()}_HOME"] = str(base / name)
    return env


class Run:
    def __init__(self, run_id: str, api_key: str):
        self.id = run_id
        self.dir = ROOT / run_id
        self.research, self.recall = self.dir / "research", self.dir / "recall"
        self.research.mkdir(parents=True)
        self.recall.mkdir()
        self.prompts = yaml.safe_load((HERE / "prompts.yaml").read_text())
        self.proxy = Recorder(MOE_URL, api_key)
        self.envs = {"research": opencode_env(self.dir / "oc-research", self.proxy.url, RESEARCH_TOOLS),
                     "recall": opencode_env(self.dir / "oc-recall", self.proxy.url, RECALL_TOOLS)}
        self.user_id = template("create")
        self.tenant = f"user:{self.user_id}"
        self.data = {"run_id": run_id, "started": dt.datetime.now().isoformat(), "model": MODEL,
                     "template": TEMPLATE, "tenant": self.tenant, "topics": {}, "steps": [],
                     "scopes": [self.scope(self.research), self.scope(self.recall)]}

    def scope(self, workdir: Path) -> str:
        return hashlib.sha256(f"{self.user_id}|{workdir}".encode()).hexdigest()[:16]

    def topic(self, arm: str) -> dict:
        topic = make_topic(arm, self.research)
        for kind, repo in self.prompts["repositories"][arm].items():
            topic[f"repo_{kind}"] = repo
            topic[f"version_{kind}"] = latest_release(repo)
        software = topic["repo_combined"].split("/")[1]
        (self.research / f"werk-{arm}" / "steuerung.md").write_text(
            f"Die Anlage {topic['plant2']} wird mit der Software {software} "
            f"({topic['repo_combined']} auf GitHub) gesteuert.\n")
        topic["software"] = software
        self.data["topics"][arm] = topic
        self.save()
        return topic

    def question(self, group: str, kind: str, arm: str) -> tuple[str, list[str]]:
        t = self.data["topics"][arm]
        repo = t.get(f"repo_{kind}", "")
        text = self.prompts[group][kind].format(plant=t["plant"], plant2=t["plant2"], repo=repo).strip()
        markers = {"local": [t["coolant"], t["company"], t["person"]], "web": [t["version_web"]],
                   "combined": [t["software"], t["version_combined"]]}[kind]
        if group == "recall" and kind == "combined":
            markers = [t["software"]]
        return text, markers

    def ask(self, step: str, group: str, kind: str, arm: str, via: str) -> dict:
        """One `opencode run`. `arm` selects the facts, `via` the route (T template, D direct)."""
        question, markers = self.question(group, kind, arm)
        workdir = self.recall if group == "recall" else self.research
        start = len(self.proxy.records)
        self.proxy.no_cache = step.startswith("control")
        began = time.time()
        rec = {"step": step, "kind": kind, "arm": arm, "via": via, "question": question, "markers": markers,
               "workdir": str(workdir), "answer": "", "tool_calls": [], "error": ""}
        cmd = [OPENCODE, "run", "--standalone", "--format", "json", "--title", f"bench {self.id} {step}",
               "-m", f"moebench/{'tmpl' if via == 'T' else 'direct'}", question]
        try:
            proc = subprocess.run(cmd, cwd=workdir, env={**self.envs["recall" if group == "recall" else "research"],
                                  "PWD": str(workdir)}, capture_output=True, text=True, timeout=900,
                                  stdin=subprocess.DEVNULL)
            texts = []
            for line in proc.stdout.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                part = event.get("part") or {}
                if event.get("type") == "tool_use":
                    state = part.get("state") or {}
                    rec["tool_calls"].append({"tool": part.get("tool"), "status": state.get("status"),
                                              "input": state.get("input")})
                elif event.get("type") == "text":
                    texts.append(part.get("text", ""))
                elif event.get("type") == "error":
                    rec["error"] = json.dumps(event.get("error"))[:300]
            rec["answer"] = texts[-1] if texts else ""
            if not rec["answer"] and not rec["error"]:
                rec["error"] = f"no answer (exit {proc.returncode}): {proc.stderr.strip()[-200:]}"
        except subprocess.TimeoutExpired:
            rec["error"] = "timeout after 900 s"
        rec["seconds"] = round(time.time() - began, 1)
        rec["requests"] = self.proxy.records[start:]
        time.sleep(2)  # stage traces are written asynchronously
        try:
            rec["stages"] = sorted(evaluate.stages(probes.traces(began, time.time(), MODEL.split("@")[0])))
        except Exception as exc:
            rec["stages"] = [f"probe-error:{exc}"]
        self.data["steps"].append(rec)
        self.save()
        print(f"[{dt.datetime.now():%H:%M:%S}] {step:<22} via {via} {rec['seconds']:>6}s tools={len(rec['tool_calls'])} "
              f"markers={len(evaluate.found_markers(rec['answer'], markers))}/{len(markers)} "
              f"cache={[r['agent_cache'] for r in rec['requests'] if r['agent_cache']]} {rec['error']}", flush=True)
        return rec

    def wait_persisted(self, rec: dict, timeout: int) -> None:
        t = self.data["topics"][rec["arm"]]
        terms = {"local": [t["coolant"], t["company"], t["plant"]], "web": [t["version_web"]],
                 "combined": [t["plant2"], t["version_combined"]]}[rec["kind"]]
        began, found = time.time(), {}
        while True:
            try:
                found = probes.persistence(self.scope(self.research), rec["question"], terms, self.tenant)
            except Exception as exc:
                found = {"probe_error": str(exc)}
            stage = evaluate.persistence_stage(found)
            if stage in ("vollständig", "Judge verworfen") or time.time() - began > timeout:
                break
            time.sleep(15)
        rec["persistence"] = {**found, "stage": stage, "waited_s": round(time.time() - began)}
        self.save()
        print(f"    persistence: {stage} after {rec['persistence']['waited_s']}s", flush=True)

    def save(self) -> None:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / f"opencode_knowledge_{self.id}.json").write_text(
            json.dumps(self.data, indent=1, ensure_ascii=False))


def report(data: dict) -> str:
    steps = {s["step"]: s for s in data["steps"]}
    lines = [f"# OpenCode-Wissenskreislauf {data['run_id']}", "",
             f"Modell: `{data['model']}` · Weg T = Template `{data['template']}`, Weg D = Direktaufruf", "",
             "| Schritt | Weg | Ergebnis | Zeit (s) | Tool-Calls | Persistenz |", "|---|---|---|---|---|---|"]
    for name, s in steps.items():
        if name.startswith("control"):
            verdict = "wusste es nicht" if not evaluate.found_markers(s["answer"], s["markers"]) else "wusste es schon"
        elif name.startswith("research"):
            verdict = evaluate.research_verdict(s)
        elif name.startswith(("repeat", "paraphrase")):
            verdict = "Cache: " + evaluate.cache_verdict(s)
        else:
            verdict = "Wissen: " + evaluate.recall_verdict(s, steps.get(f"control-{s['arm']}-{s['kind']}"))
        lines.append(f"| {name} | {s['via']} | {verdict} | {s['seconds']} | {len(s['tool_calls'])} | "
                     f"{s.get('persistence', {}).get('stage', '')} |")
    lines += ["", "Grenzen: ein Durchlauf je Fall, keine Statistik; Web-Sollwerte von der GitHub-API zum Laufzeitpunkt."]
    return "\n".join(lines) + "\n"


def execute(run: Run, smoke: bool) -> None:
    kinds = ["local"] if smoke else ["local", "web", "combined"]
    arms = ["T"] if smoke else ["T", "D"]
    for arm in arms:
        run.topic(arm)
    for arm in arms:
        for kind in kinds:
            # sent with no_cache: a control answer must not end up in the knowledge base itself
            run.ask(f"control-{arm}-{kind}", "recall", kind, arm, "D")
    for arm in arms:
        for kind in kinds:
            rec = run.ask(f"research-{arm}-{kind}", "research", kind, arm, arm)
            run.wait_persisted(rec, 600)
            run.ask(f"repeat-{arm}-{kind}", "research", kind, arm, arm)
            if kind == "local":
                run.ask(f"paraphrase-{arm}-{kind}", "paraphrase", kind, arm, arm)
    for arm in arms:
        for kind in kinds:
            run.ask(f"recall-{arm}-{kind}", "recall", kind, arm, arm)
    if not smoke:  # can the direct (read-only) route use what the template route stored?
        for kind in kinds:
            run.ask(f"recall-TviaD-{kind}", "recall", kind, "T", "D")


WEBLOOP_REPOS = ["grafana/loki", "grafana/tempo", "prometheus/node_exporter", "hashicorp/nomad", "open-telemetry/opentelemetry-collector"]


def webloop(run: Run, route: str) -> None:
    """Repeat the web research on fresh repositories to see how reliably the answer is stored and recalled."""
    arms = []
    for i, repo in enumerate(WEBLOOP_REPOS):
        arm = f"W{i}"
        # only the web fields matter; the file-based fields stay unused
        run.data["topics"][arm] = {"repo_web": repo, "version_web": latest_release(repo),
                                   **{k: f"unused-{run.id}-{arm}-{k}" for k in
                                      ("plant", "plant2", "coolant", "company", "person", "software", "version_combined")}}
        arms.append(arm)
    run.save()
    for arm in arms:  # does the model know it already? (sent with no_cache, see ask)
        run.ask(f"control-{arm}-web", "recall", "web", arm, "D")
    for arm in arms:
        rec = run.ask(f"research-{arm}-web", "research", "web", arm, route)
        run.wait_persisted(rec, 300)
    for arm in arms:
        run.ask(f"recall-{arm}-web", "recall", "web", arm, route)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["run", "smoke", "cleanup", "webloop"])
    ap.add_argument("--route", choices=["D", "T"], default="D", help="webloop: route for the research")
    ap.add_argument("run_id", nargs="?")
    ap.add_argument("--apply", action="store_true", help="cleanup: really delete")
    args = ap.parse_args()
    if args.command == "cleanup":
        if not args.run_id or not args.run_id.replace("-", "").isalnum():
            ap.error("cleanup needs the run id")
        data = json.loads((RESULTS / f"opencode_knowledge_{args.run_id}.json").read_text())
        terms = [t[k] for t in data["topics"].values() for k in ("plant", "plant2", "coolant", "company", "person")]
        since_ms = int(dt.datetime.fromisoformat(data["started"]).timestamp() * 1000)
        print(json.dumps(probes.cleanup(data["scopes"], terms, [s["question"] for s in data["steps"]], since_ms,
                                        args.apply), indent=1, ensure_ascii=False))
        if args.apply:
            template("delete")
            shutil.rmtree(ROOT / args.run_id, ignore_errors=True)
        return
    key = os.environ.get("MOE_BENCH_API_KEY")
    if not key:
        ap.error("MOE_BENCH_API_KEY is not set")
    run = Run(dt.datetime.now().strftime("%Y%m%d-%H%M%S"), key)
    print("run id", run.id, flush=True)
    try:
        if args.command == "webloop":
            webloop(run, args.route)
        else:
            execute(run, args.command == "smoke")
    finally:
        text = report(run.data)
        (RESULTS / f"opencode_knowledge_{run.id}.md").write_text(text)
        print(text)


if __name__ == "__main__":
    main()
