# Squad mode: first end-to-end measurements, 2026-11-14

**Status:** the functional behaviour is *validated* on the named instance and revisions (section 3). The timing
numbers are *measured* with very small samples (2 to 3 runs per cell, one prompt per type) and are **not** a
quality benchmark: no answer was scored by an independent model. Treat them as an engineering baseline.

**What was tested:** initiative I-3 (`services/squad/`). A planner (`qwen3.6:35b`) writes work orders with acceptance
criteria, up to 8 workers (`qwen3.5:9b`, one Tesla M60 each on N02) run them in parallel with per-order GraphRAG
context, a review-only judge returns verdicts, and code assembles the answer from the verbatim worker texts.

## 1. Setup

| Item | Value |
|---|---|
| API | `http://192.168.155.225:8002/v1`, benchmark user key, always through the API (template name or `model@node`) |
| Templates | owned templates of the benchmark user: `Squad 9b - Leitung 35b N04-RTX`, `... N02-M60-01`, `... N11-M10` |
| Workers | `qwen3.5:9b` on `N02-M60-02` to `-09`, `num_ctx` 180224 (176k; 256k does not fit 8 GB), `keep_alive` -1 |
| Planner and judge | `qwen3.6:35b` with `num_ctx` 262144 on N04-RTX, N02-M60-01 or N11-M10 |
| Runs | `benchmarks/squad_probes/e2e.py --no-cache` (planner and answer caches bypassed), non-streaming |
| Revisions | `fdd4d75b` (series A and B), `e27c6b9d` (series C), `359da978` (series D, final) |
| Fork | Ollama `0.40.6` (legacy GPU fork), single-GPU instances `:11435` to `:11442` on N02. All measurements in this document ran on `0.40.6`; on 2026-11-14 all 9 N02-M60 instances were updated to `0.40.10` (digest `cca2aa32…`) and on 2026-11-15 to `0.40.16` (digest `cc8e4722…`, fork CI run 43693758673 after the NCCL `maxCTAs` guard fix), so later runs are not directly comparable. |

Prompts: **short** = four-part TCP/QUIC comparison, at most five sentences per part; **long** = eight-section
overview of process scheduling, about 200 words per section, German.

## 2. Results

### 2.1 Short prompt (4 parts), total seconds per run

| Configuration | Runs (s) | Notes |
|---|---|---|
| `qwen3.5:9b` alone (N02-M60-02) | 47.6 / 46.8 / 49.3 | about 600 completion tokens |
| `qwen3.6:35b` alone (N04-RTX) | 23.1 / 26.2 / 19.6 | about 500 to 640 completion tokens |
| Squad, lead N04-RTX (rev `fdd4d75b`) | 100.4 / 104.8 / 106.0 | 4 workers |
| Squad, lead N04-RTX (rev `359da978`) | 112.4 / 111.9 | 8 workers planned in both runs |
| Squad, lead N02-M60-01 | 124.8 / 207.1 / 150.7 | judge 36 to 60 s |
| Squad, lead N11-M10 | 370.9 / 273.9 / 208.8 | judge 98 to 246 s |

Stage split of the N04-RTX lead (rev `fdd4d75b`, from the orchestrator log): planner 16 to 21 s, workers in parallel
about 38 s (including knowledge retrieval), judge about 11 s, rework 30 to 40 s. With the shared work of one 35b
answering in about 23 s, the squad cannot win on a prompt this short.

### 2.2 Long prompt (8 sections)

| Configuration | Runs (s) | Words in answer | s per 100 words |
|---|---|---|---|
| `qwen3.5:9b` alone | 165.7 / 167.0 | 1190 / 1216 | 13.9 / 13.7 |
| `qwen3.6:35b` alone (N04-RTX) | 110.3 / 89.9 | 1611 / 1382 | 6.8 / 6.5 |
| Squad N04-RTX, rev `fdd4d75b` | 122.3 / 114.0 | 1543 / 557 | 7.9 / 20.5 |
| Squad N04-RTX, rev `e27c6b9d` | 306.5 / 158.5 / 204.8 | 2298 / 1374 / 1611 | 13.3 / 11.5 / 12.7 |
| Squad N04-RTX, rev `359da978` | 143.5 / 133.6 / 151.4 | 1199 / 743 / 1305 | 12.0 / 18.0 / 11.6 |

In raw time the squad needs 114 to 151 s against 166 s for the 9b alone (9 to 31 % less) and is not faster than the
35b alone on N04-RTX. Answer length varies strongly (557 to 1611 words); per 100 words the squad (11.6 to 20.5 s) is not
clearly faster than the 9b alone (13.7 to 13.9 s) because several squad answers were shorter. Only the per-100-words
column compares like with like.

### 2.3 What the judge costs and what it flags

- Judge output with the N04-RTX lead was 198 to 513 tokens per request against 798 to 2452 worker tokens (ratio 0.16 to
  0.29). The other leads wrote more (up to 0.52; one N11 run 0.83 after an invalid-JSON retry). The planned target of
  below 0.10 was **not** reached: a verdict object for each order alone is about 40 tokens.
- Retention (share of the final text copied verbatim from worker results) was 0.93 to 0.999.
- The judge rated 25 to 75 % of the orders `fix` or `redo` in most runs (one run 100 %); each rework costs about as much
  as the first pass. Reasons seen: wrong language, text outside the assigned section, too short against the stated word target, CJK
  characters, factual errors (for example head-of-line blocking attributed to TCP as a QUIC benefit), irrelevant
  citations.
- Subtle factual errors pass: plausibility review against criteria is not fact checking (see the TCP/QUIC answers).
- Rework results are accepted after deterministic pre-checks only, not reviewed a second time.

### 2.4 Probes

| Probe | Result |
|---|---|
| Context faithfulness (30 counterfactual items, deterministic scoring) | `qwen3.5:9b` 30/30, `qwen3.6:35b` 30/30, Wilson 95 % interval 0.886 to 1.0. The test is at ceiling and does not separate the models. |
| `qwen3.5:9b` on one Tesla M60 (batch 64) | prefill 63.8 / 71.5 / 72.2 tok/s at 480 / 1665 / 4885 prompt tokens, decode 11.8 tok/s |
| `qwen3.6:35b` on N04-RTX | prefill 292 / 581 / 1036 tok/s at 480 / 1661 / 4886 prompt tokens, decode 19.9 tok/s (range 18.8 to 23.3; the fork README reports 40 to 42; the host is shared and the figure is a single-session API measurement) |
| `qwen3.5:9b` on one Tesla M10 | **not measured**: the only instance with that model holds the 35b model, loading would evict it |

## 3. Behaviour validated end to end

- Work orders reach the workers on distinct endpoints at the same time (8 slots, one request per GPU); all runs ended
  with status 200 and `unverified=0` on revision `359da978`.
- The judge never rewrote worker text; intro and outro that talked about the internal process are dropped.
- `local_only`: a squad pool with a non-local endpoint disables the mode (unit test), requests to non-local endpoints
  are blocked in the rework path (unit test).
- Defects found by these runs and fixed: workers unloaded after every request (server default), reworks that forced a
  context reload, generic expert format leaking into answers, English work orders for a German request, a
  chain-of-thought pass on the judge model, a language reference that made workers write about all sections.

## 4. Open risks and limits

- **Knowledge graph pollution (resolved).** Committed squad answers are fact-extracted into the production graph. 31
  relations with `source_model = 'qwen3.5:9b::general'` were created by these test runs, including statements the judge
  rated as wrong. They were deleted on 2026-11-14 at the owner's request. `created` is an epoch integer, so the filter is
  `r.created >= 1794614400`. 25 neighbour nodes that only had these relations remain without relations. The gate that keeps
  unreviewed worker facts out of the graph is still open (section 5).
- **Retrieval quality.** The graph mostly returns entity names without facts and some unrelated entities; workers then
  cite irrelevant lines. This is the known term-overlap scoring gap, not changed here.
- **Quality score:** first measurement in section 6 (small sample, one judge model).
- **Small samples**, one prompt per type, three revisions across the series; M10 workers and 9b on K80 untested.
- Web, MCP or math context in the same request sends all worker texts to the regular merger instead of the review.

## 6. Quality benchmark on knowledge-base-only tasks (2026-11-14, revision `a3b00fb7`)

**Method.** Two invented subjects that exist only as seeded graph facts (tenant of the benchmark user, tag-marked,
removable with `benchmarks/squad_probes/seed_kb_task.py remove`). Arms: `qwen3.5:9b@N02-M60-02` alone, squad template
(lead `qwen3.6:35b@N04-RTX`, 8 workers with per-order retrieval), `qwen3.6:35b@N04-RTX` alone. 3 rounds per case. Score =
0.4 x deterministic + 0.6 x judge (`gpt-oss:20b`). The deterministic part is objective: regex over the required values
(Tarnhalm) or execution of the extracted program in a reference interpreter (Quillon, 10 if the output matches, else 0).

| Case | Arm | Deterministic (0-10) | Judge (0-10) | Mean latency |
|---|---|---|---|---|
| Tarnhalm maintenance plan (KB only), 3 rounds | 9b alone | 0.67 | 5.00 | 52 s |
| | squad | **7.78** (7.33 / 8.0 / 8.0) | 4.33 | 411 s |
| | 35b alone | 0.22 | 4.00 | 8 s |
| Quillon program from KB, 3 rounds | all three arms | 0.00 | 3.3 / 2.2 / 4.0 (9b / squad / 35b, over both Quillon cases) | squad 254 s |
| Quillon, specification in the prompt (reference), 3 rounds | all three arms | 0.00 | | |

**Reading.**
- Tarnhalm: the squad is the only arm that retrieves and applies the facts (earlier revision `c5675643`: 6.66, now 7.78).
  The two native arms cannot know the values (deterministic 0.2 to 0.7). The squad needs 411 s against 8 s, so this is
  a result for tasks that need the knowledge base, not a speed result.
- Quillon: **no arm passed once, including the 35b with the full specification in the prompt.** Checked by running every
  answer in the interpreter: errors such as `otherwise when`, `and`, `i divvy 3 remn is 0`, Python-like `function` bodies.
  The task is therefore too hard for this model size at the stated strictness and does **not discriminate** between the
  arms. It only shows that the squad's retrieved syntax is not applied correctly by 9b workers.
- The judge model is unreliable: it gave 5/10 to answers that stated "no values available" and to Python-style programs
  that the interpreter rejects. Deterministic scores are the trustworthy column.

**Limits.** One case per subject, 3 rounds, one judge model, one revision, facts seeded for the test (no organic graph),
no confidence intervals. The Tarnhalm squad answers still contain wrong sums in some rounds (checked by the judge
reasoning, not exhaustively).

## 5. Next steps

1. Quality benchmark: `MOE_BENCHMARK_ORDER=squad` with an independent scorer.
2. Rework policy as a switch (rework only `redo`, or none), because rework is the largest avoidable stage.
   **Done (branch `feature/deterministic-quality-loop`):** `SQUAD_REWORK_POLICY=all|redo_only|off`
   (`services/squad/judge.py`, default `all` bit-identical). `redo_only` reworks only `redo` verdicts or
   blocking pre-check findings and reports skipped `fix` verdicts in `metrics["rework_skipped_by_policy"]`;
   `off` skips rework and marks would-be reworks unverified (fail-closed).
3. Planner time: a short plan from a smaller model for simple splits.
4. Retrieval relevance filter and a gate that keeps unreviewed worker facts out of the production graph.
5. **Done (same branch):** two further judge-flagged rework reasons moved into deterministic pre-checks
   (`services/squad/prechecks.py`): answer-language mismatch (reuses `looks_german`) and missed word target
   (first numeric `words`/`Wörter` acceptance criterion, fires below half the target). Both blocking, both
   fire only on unambiguous signal.
6. **Pending (deploy-gated):** local A/B of `all` vs `redo_only` on the two frozen prompts (short/long),
   3 runs per cell, `--no-cache`. The policy is read from the orchestrator environment, so each arm needs
   its own orchestrator configuration. Run only when no benchmark is active and after the branch is merged
   and deployed; report latency, judge tokens, rework rate, retention with n/date/revision/limits and no
   quality claim without an independent scorer (see `docs/experiments/2026-11-25-rework-policy-ab-runbook.md`).
