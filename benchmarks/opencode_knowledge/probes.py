"""Read and delete the traces a run leaves in Valkey, ChromaDB and Neo4j.

The code runs inside the orchestrator container, so no credentials leave it.
"""
from __future__ import annotations

import json
import subprocess

CONTAINER = "langgraph-orchestrator"

_PRELUDE = r'''
import json, os, sys
P = json.loads(sys.stdin.read())
def chroma_collection(name):
    import chromadb
    c = chromadb.HttpClient(host=os.getenv("CHROMA_HOST", "chromadb-vector"), port=int(os.getenv("CHROMA_PORT", "8000")))
    return c.get_collection(name)
def chroma():
    return chroma_collection("moe_agent_cache")
def valkey():
    import redis
    return redis.from_url(os.getenv("REDIS_URL", "redis://terra_cache:6379"), decode_responses=True)
def neo():
    from neo4j import GraphDatabase
    return GraphDatabase.driver(os.getenv("NEO4J_URI", "bolt://neo4j-knowledge:7687"),
                                auth=(os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASS")))
'''

_TRACE = r'''
r = valkey()
out = []
for key in r.scan_iter("moe:active:*:trace"):
    t = [json.loads(x) for x in r.lrange(key, 0, -1)]
    if not t or not all(P["since"] - 1 <= e["ts"] <= P["until"] for e in t):
        continue
    # keep agent traces of the benchmarked model only; other traffic is ignored
    if any(e["stage"] == "tool_entry" for e in t) and any(P["model"] in (e.get("detail") or "") for e in t):
        out += t
print(json.dumps({"trace": out}))
'''

_PERSIST = r'''
got = chroma().get(where={"scope": P["scope"]}, include=["metadatas"])
mine = [m for m in got["metadatas"] if m.get("input") == P["query"][:500]]
out = {"cache_entry": bool(mine),
       "confidence": max((float(m.get("confidence") or 0) for m in mine), default=0),
       "flagged": any(m.get("flagged") for m in mine)}
with neo() as d, d.session() as s:
    q = ("MATCH (a:Entity)-[r]->(b:Entity) WHERE any(t IN $t WHERE toLower(a.name) CONTAINS t "
         "OR toLower(b.name) CONTAINS t) AND a.tenant_id = $tenant "
         "RETURN a.name AS a, type(r) AS rel, b.name AS b LIMIT 30")
    out["graph_hits"] = [f"{x['a']} {x['rel']} {x['b']}" for x in s.run(q, t=P["terms"], tenant=P["tenant"])]
print(json.dumps(out))
'''

_CLEANUP = r'''
col, r = chroma(), valkey()
ids, keys = [], []
for scope in P["scopes"]:
    ids += col.get(where={"scope": scope})["ids"]
    keys += list(r.scan_iter(f"moe:agent:qcache:{scope}:*"))
qids = []
try:  # question index: entries of this run's scopes or with exactly this run's wording
    qcol = chroma_collection("moe_agent_questions")
    got = qcol.get(include=["documents", "metadatas"])
    qids = [i for i, doc, m in zip(got["ids"], got["documents"], got["metadatas"])
            if (m or {}).get("scope") in P["scopes"] or any((doc or "").startswith(q[:200]) for q in P["questions"])]
except Exception:
    pass
for k in r.scan_iter("moe:graph:cc:*"):
    v = (r.get(k) or "").lower()
    if any(t in v for t in P["terms"]):
        keys.append(k)
with neo() as d, d.session() as s:
    # Relations carry the prompt they were extracted from: delete exactly those of this run.
    edges = "MATCH (a:Entity)-[r]->(b:Entity) WHERE any(q IN $q WHERE r.from_q STARTS WITH q) AND r.created >= $since "
    rels = [f"{x['a']} {x['rel']} {x['b']}" for x in s.run(
        edges + "RETURN a.name AS a, type(r) AS rel, b.name AS b", q=P["questions"], since=P["since_ms"])]
    nodes = [x["n"] for x in s.run("MATCH (e:Entity) WHERE any(t IN $t WHERE toLower(e.name) CONTAINS t) "
                                  "RETURN e.name AS n", t=P["terms"])]
    if P["apply"]:
        if ids: col.delete(ids=ids)
        if qids: qcol.delete(ids=qids)
        if keys: r.delete(*keys)
        s.run(edges + "DELETE r", q=P["questions"], since=P["since_ms"]).consume()
        s.run("MATCH (e:Entity) WHERE e.name IN $n DETACH DELETE e", n=nodes).consume()
print(json.dumps({"chroma": ids, "question_index": qids, "valkey": keys, "neo4j_nodes": nodes, "neo4j_relations": rels,
                  "deleted": P["apply"]}, ensure_ascii=False))
'''


def _run(code: str, params: dict, container: str = CONTAINER) -> dict:
    proc = subprocess.run(["docker", "exec", "-i", container, "python3", "-c", _PRELUDE + code],
                          input=json.dumps(params), capture_output=True, text=True, timeout=120)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip().splitlines()[-1] if proc.stderr else "probe failed")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def traces(since: float, until: float, model: str) -> list:
    return _run(_TRACE, {"since": since, "until": until, "model": model})["trace"]


def persistence(scope: str, query: str, terms: list[str], tenant: str) -> dict:
    return _run(_PERSIST, {"scope": scope, "query": query, "terms": [t.lower() for t in terms], "tenant": tenant})


def cleanup(scopes: list[str], terms: list[str], questions: list[str], since_ms: int, apply: bool) -> dict:
    return _run(_CLEANUP, {"scopes": scopes, "terms": [t.lower() for t in terms],
                           "questions": [q[:200] for q in questions], "since_ms": since_ms, "apply": apply})
