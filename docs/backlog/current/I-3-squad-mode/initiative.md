# I-3 Squad Mode: planner-led parallel small-model workers

Owner: Platform Engineering
Version: 1.0
Last verified: 2026-11-14
Level: Initiative
Status: Partial

## Strategic outcome

A large planner model writes self-contained work orders with acceptance
criteria; many small models (SLMs on 8 GB GPUs) execute them in parallel with
per-order knowledge context; a review-only judge checks each result against
its criteria and never re-solves it. The final answer is composed from the
verbatim worker texts. This keeps the efficiency gain of small models that the
previous synthesis judge cancelled by solving every task a second time.

## Current implementation

- Template switch `squad_mode` with a validated local `squad_pool`, `squad_max_workers`, `squad_kb`, `squad_ctx`
  (`services/squad/template.py`, `services/routing.py`). An invalid or non-local pool disables the mode (fail closed).
- Planner addendum and work-order contract (`services/squad/prompts.py`, `contracts.py`, `graph/planner.py`).
- Slot pool, one worker per endpoint at a time, constant `num_ctx` so single-GPU instances never reload
  (`services/squad/slots.py`, `dispatch.py`, `graph/expert.py`).
- Per-order tenant-scoped GraphRAG retrieval (`services/squad/retrieval.py`).
- Review-only judge, one bounded rework per defective order, deterministic assembly
  (`services/squad/judge.py`, `rework.py`, `assemble.py`, `graph/synthesis.py`).
- Prometheus `moe_squad_*` and `metadata.squad` per response.
- Benchmark arms in `benchmarks/run_scientific_benchmark.py` (order `squad`).

## Evidence boundary

Unit and contract tests exist for every module. End-to-end measurements of 2026-11-14 (revisions `fdd4d75b` to
`359da978`, 2 to 3 runs per cell) are in
[docs/experiments/2026-11-14-squad-mode.md](../../../experiments/2026-11-14-squad-mode.md): the review-only flow works
on the named instance, it is faster than the 9b alone on long answers, slower than the 35b alone on the RTX node and
slower than both on short prompts. No quality benchmark with an independent scorer has been run yet.

## Open items

- Worker tool loops (code execution, tests, web) are not part of this stage.
- Web/MCP/math context in the same request falls back to the regular merger over all worker texts.
- Retrieval uses Neo4j GraphRAG only; the ChromaDB answer cache is not tenant-filtered and is deliberately excluded.
- Rework runs outside the planner category routing and uses the slot pool.
