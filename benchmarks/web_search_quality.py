"""Measure web-search backends on a fixed question set.

Usage: python benchmarks/web_search_quality.py [--searxng URL] [--backends searxng,ddg,github,wikipedia,...]

Each question carries expected domains and/or keywords; a backend "hits" when any of
them shows up in its top-5 results.  Output: per backend result rate, hit rate and
median latency.  Network calls are real; nothing is written except a JSON report.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

# (question, expected domain fragments, expected keywords)
QUESTIONS = [
    ("grafana loki latest release", ["github.com/grafana/loki", "grafana.com"], ["loki"]),
    ("prometheus node_exporter release notes", ["github.com/prometheus"], ["node_exporter"]),
    ("hashicorp nomad latest version", ["github.com/hashicorp/nomad", "hashicorp.com"], ["nomad"]),
    ("opentelemetry collector changelog", ["github.com/open-telemetry", "opentelemetry.io"], ["collector"]),
    ("python asyncio TaskGroup documentation", ["docs.python.org"], ["taskgroup"]),
    ("fastapi dependency injection yield", ["fastapi.tiangolo.com", "github.com/fastapi"], ["fastapi"]),
    ("postgresql 17 release notes", ["postgresql.org"], ["postgresql"]),
    ("neo4j cypher merge relationship", ["neo4j.com"], ["merge"]),
    ("valkey vs redis license difference", ["valkey.io", "github.com/valkey-io", "redis.io"], ["valkey"]),
    ("ollama num_ctx parameter modelfile", ["github.com/ollama", "ollama.com"], ["num_ctx"]),
    ("attention is all you need paper", ["arxiv.org"], ["attention"]),
    ("mixture of experts routing survey", ["arxiv.org"], ["mixture"]),
    ("retrieval augmented generation graph rag paper", ["arxiv.org"], ["graph"]),
    ("kafka consumer group rebalance protocol", ["kafka.apache.org", "confluent.io", "apache.org"], ["rebalanc"]),
    ("docker compose healthcheck depends_on condition", ["docs.docker.com"], ["healthcheck"]),
    ("kubernetes pod disruption budget", ["kubernetes.io"], ["disruption"]),
    ("rust borrow checker explained", ["rust-lang.org", "doc.rust-lang.org"], ["borrow"]),
    ("javascript promise allsettled mdn", ["developer.mozilla.org"], ["allsettled"]),
    ("wer hat die fussball weltmeisterschaft 2014 gewonnen", ["wikipedia.org"], ["deutschland", "germany"]),
    ("hauptstadt von australien", ["wikipedia.org"], ["canberra"]),
    ("ISO 8601 datumsformat", ["wikipedia.org"], ["iso 8601"]),
    ("linux kernel latest stable release", ["kernel.org", "wikipedia.org"], ["kernel"]),
    ("nvidia tesla m60 cuda support end", ["nvidia.com", "wikipedia.org"], ["m60", "maxwell"]),
    ("qwen3 model card huggingface", ["huggingface.co", "github.com/qwenlm"], ["qwen"]),
    ("bge-m3 embedding model", ["huggingface.co", "arxiv.org"], ["bge"]),
    ("chromadb collection query where filter", ["docs.trychroma.com", "github.com/chroma-core"], ["chroma"]),
    ("langgraph state graph conditional edges", ["langchain-ai.github.io", "github.com/langchain-ai"], ["langgraph"]),
    ("stackoverflow python asyncio gather exceptions", ["stackoverflow.com", "docs.python.org"], ["gather"]),
    ("traefik reverse proxy docker labels", ["doc.traefik.io", "traefik.io"], ["traefik"]),
    ("bundesliga tabelle aktuell", ["kicker.de", "bundesliga.com", "sportschau.de", "wikipedia.org"], ["bundesliga"]),
]


def _get(url: str, headers: dict | None = None, timeout: float = 15.0):
    req = urllib.request.Request(url, headers={"User-Agent": "moe-bench/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def b_searxng(q: str, base: str) -> list[dict]:
    eng = os.environ.get("SEARXNG_ENGINES", "")
    extra = f"&engines={urllib.parse.quote(eng)}" if eng else ""
    d = _get(f"{base.rstrip('/')}/search?q={urllib.parse.quote(q)}&format=json{extra}")
    return [{"url": r.get("url", ""), "text": f"{r.get('title','')} {r.get('content','')}"} for r in d.get("results", [])[:5]]


def b_ddg(q: str, base: str) -> list[dict]:
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS
    with DDGS() as d:
        return [{"url": r.get("href", ""), "text": f"{r.get('title','')} {r.get('body','')}"} for r in d.text(q, max_results=5)]


def b_github(q: str, base: str) -> list[dict]:
    d = _get("https://api.github.com/search/repositories?per_page=5&q=" + urllib.parse.quote(q))
    return [{"url": r["html_url"], "text": f"{r['full_name']} {r.get('description') or ''}"} for r in d.get("items", [])]


def b_wikipedia(q: str, base: str) -> list[dict]:
    lang = "de" if any(w in q for w in ("wer ", "hauptstadt", "datumsformat", "tabelle")) else "en"
    d = _get(f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=5&srsearch=" + urllib.parse.quote(q))
    return [{"url": f"https://{lang}.wikipedia.org/wiki/" + urllib.parse.quote(r["title"].replace(" ", "_")),
             "text": f"{r['title']} {r.get('snippet','')}"} for r in d["query"]["search"]]


def b_arxiv(q: str, base: str) -> list[dict]:
    import re
    raw = urllib.request.urlopen(urllib.request.Request(
        "https://export.arxiv.org/api/query?max_results=5&search_query=all:" + urllib.parse.quote(q),
        headers={"User-Agent": "moe-bench/1.0"}), timeout=15).read().decode()
    return [{"url": u, "text": t} for u, t in re.findall(r"<id>(http[^<]+)</id>.*?<title>([^<]+)</title>", raw, re.S)][:5]


def b_stackexchange(q: str, base: str) -> list[dict]:
    d = _get("https://api.stackexchange.com/2.3/search/advanced?site=stackoverflow&pagesize=5&q=" + urllib.parse.quote(q))
    return [{"url": r["link"], "text": r["title"]} for r in d.get("items", [])]


BACKENDS = {"searxng": b_searxng, "ddg": b_ddg, "github": b_github, "wikipedia": b_wikipedia,
            "arxiv": b_arxiv, "stackexchange": b_stackexchange}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--searxng", default="http://127.0.0.1:8080")
    ap.add_argument("--backends", default="searxng,ddg,github,wikipedia,arxiv,stackexchange")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    report: dict = {}
    for name in a.backends.split(","):
        fn = BACKENDS[name]
        got = hit = 0
        lat: list[float] = []
        errors = 0
        for q, doms, kws in QUESTIONS:
            t0 = time.time()
            try:
                res = fn(q, a.searxng)
            except Exception:
                res, errors = [], errors + 1
            lat.append(time.time() - t0)
            if res:
                got += 1
                if any(any(d in r["url"].lower() for d in doms) or any(k in r["text"].lower() for k in kws) for r in res):
                    hit += 1
            time.sleep(0.4)
        n = len(QUESTIONS)
        report[name] = {"results": f"{got}/{n}", "relevant": f"{hit}/{n}", "errors": errors,
                        "median_s": round(statistics.median(lat), 2)}
        print(name, report[name], flush=True)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
