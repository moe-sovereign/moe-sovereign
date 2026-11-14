#!/usr/bin/env python3
"""Seed, check or remove the fictional knowledge for the squad KB-only benchmark task.

The facts describe an invented tidal turbine ("Tarnhalm-7"), so no model can know them from training.
They are written to the knowledge graph with the benchmark user's tenant id, so only that user's requests can
retrieve them, and every node and relation carries ``bench_tag`` so ``remove`` deletes exactly these and nothing else.

  python3 benchmarks/squad_probes/seed_kb_task.py seed|check|remove
Needs the Neo4j container (default ``neo4j-knowledge``) and NEO4J_PASS (environment or .env).
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

TAG = "bench-kb-tarnhalm-20261114"
TENANT = os.environ.get("BENCH_KB_TENANT", "user:b1a128df87944e5f808a9fc9a10e064a")
CONTAINER = os.environ.get("NEO4J_CONTAINER", "neo4j-knowledge")

# (subject, subject type, relation, object, object type)
FACTS: list[tuple[str, str, str, str, str]] = [
    ("Tarnhalm-7 Gezeitenturbine", "System", "HAT_KOMPONENTE", "Kessel-Rotor KR-12", "Komponente"),
    ("Tarnhalm-7 Gezeitenturbine", "System", "HAT_KOMPONENTE", "Dichtring Orsted-D4", "Komponente"),
    ("Tarnhalm-7 Gezeitenturbine", "System", "HAT_KOMPONENTE", "Lagerschale Brenner-L2", "Komponente"),
    ("Tarnhalm-7 Gezeitenturbine", "System", "MAX_STILLSTANDSFENSTER", "8 Stunden pro Fenster", "Wert"),
    ("Kessel-Rotor KR-12", "Komponente", "WARTUNGSINTERVALL", "1730 Betriebsstunden", "Wert"),
    ("Kessel-Rotor KR-12", "Komponente", "MAX_DREHZAHL", "412 U/min", "Wert"),
    ("Kessel-Rotor KR-12", "Komponente", "WARTUNG_PER", "Halden-Verfahren 88", "Verfahren"),
    ("Kessel-Rotor KR-12", "Komponente", "HAENGT_AB_VON", "Dichtring Orsted-D4", "Komponente"),
    ("Dichtring Orsted-D4", "Komponente", "TAUSCHINTERVALL", "5200 Betriebsstunden", "Wert"),
    ("Dichtring Orsted-D4", "Komponente", "WERKSTOFF", "Vynalit-Verbund", "Werkstoff"),
    ("Dichtring Orsted-D4", "Komponente", "WARTUNG_PER", "Quartz-Tausch 31", "Verfahren"),
    ("Vynalit-Verbund", "Werkstoff", "UNVERTRAEGLICH_MIT", "Schmierfett Brannoc-3", "Betriebsstoff"),
    ("Vynalit-Verbund", "Werkstoff", "FREIGEGEBEN_MIT", "Schmierfett Corvane-9", "Betriebsstoff"),
    ("Lagerschale Brenner-L2", "Komponente", "TAUSCHINTERVALL", "900 Betriebsstunden", "Wert"),
    ("Lagerschale Brenner-L2", "Komponente", "WARTUNG_PER", "Quartz-Tausch 31", "Verfahren"),
    ("Halden-Verfahren 88", "Verfahren", "ANZUGSMOMENT", "148 Nm", "Wert"),
    ("Halden-Verfahren 88", "Verfahren", "BENOETIGT_QUALIFIKATION", "Zertifikat Sigma-3", "Qualifikation"),
    ("Halden-Verfahren 88", "Verfahren", "STILLSTAND", "5 Stunden", "Wert"),
    ("Quartz-Tausch 31", "Verfahren", "ANZUGSMOMENT", "62 Nm", "Wert"),
    ("Quartz-Tausch 31", "Verfahren", "BENOETIGT_QUALIFIKATION", "Zertifikat Sigma-2", "Qualifikation"),
    ("Quartz-Tausch 31", "Verfahren", "STILLSTAND", "3 Stunden", "Wert"),
    ("Zertifikat Sigma-3", "Qualifikation", "UMFASST", "Zertifikat Sigma-2", "Qualifikation"),
]


def _password() -> str:
    value = os.environ.get("NEO4J_PASS", "")
    if value:
        return value
    env = pathlib.Path(__file__).resolve().parents[2] / ".env"
    for line in env.read_text().splitlines():
        if line.startswith("NEO4J_PASS="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit("NEO4J_PASS is not set")


def _run(cypher: str) -> str:
    proc = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "cypher-shell", "-u", "neo4j", "-p", _password(), "--format", "plain"],
        input=cypher, capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"cypher-shell failed: {proc.stderr.strip()[:400]}")
    return proc.stdout.strip()


def _q(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def seed() -> None:
    names = {n for f in FACTS for n in (f[0], f[3])}
    clash = _run(
        "MATCH (e:Entity) WHERE e.name IN [" + ",".join(_q(n) for n in sorted(names)) + "] "
        "AND coalesce(e.bench_tag,'') <> " + _q(TAG) + " RETURN count(e)"
    ).splitlines()[-1]
    if clash != "0":
        raise SystemExit(f"{clash} entities with these names already exist outside the benchmark tag; aborting")
    statements = []
    for s, st, rel, o, ot in FACTS:
        statements.append(
            f"MERGE (a:Entity {{name: {_q(s)}}}) ON CREATE SET a.type = {_q(st)}, a.source = 'bench', "
            f"a.tenant_id = {_q(TENANT)}, a.bench_tag = {_q(TAG)} "
            f"MERGE (b:Entity {{name: {_q(o)}}}) ON CREATE SET b.type = {_q(ot)}, b.source = 'bench', "
            f"b.tenant_id = {_q(TENANT)}, b.bench_tag = {_q(TAG)} "
            f"MERGE (a)-[r:{rel}]->(b) ON CREATE SET r.source = 'extracted', r.created = timestamp(), "
            f"r.valid_from = timestamp(), r.verified = true, r.confidence = 0.95, r.version = 1, "
            f"r.source_model = {_q(TAG)}, r.bench_tag = {_q(TAG)};"
        )
    _run("\n".join(statements))
    print(f"seeded {len(FACTS)} facts for tenant {TENANT}")


def check() -> None:
    print("relations:", _run(f"MATCH ()-[r]->() WHERE r.bench_tag = {_q(TAG)} RETURN count(r)").splitlines()[-1])
    print("entities:", _run(f"MATCH (e:Entity) WHERE e.bench_tag = {_q(TAG)} RETURN count(e)").splitlines()[-1])


def remove() -> None:
    _run(f"MATCH ()-[r]->() WHERE r.bench_tag = {_q(TAG)} DELETE r")
    _run(f"MATCH (e:Entity) WHERE e.bench_tag = {_q(TAG)} DETACH DELETE e")
    check()


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    {"seed": seed, "check": check, "remove": remove}.get(action, lambda: sys.exit(__doc__))()
