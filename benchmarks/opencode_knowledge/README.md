# OpenCode knowledge-loop benchmark

Checks over OpenCode whether qwen4:35b-a3b@N04-RTX (1) gathers knowledge with tools that is not in its weights,
(2) is served from the agent cache when the same prompt is repeated, and (3) can use knowledge that an earlier
prompt stored in the knowledge base.

## Routes

- **T** expert template `bench-qwen4-knowledge` (`agent_cache`, `agent_graphrag`, `agent_ingest`): reads and writes.
- **D** direct `qwen4:35b-a3b@N04-RTX` with a key in `enriched` mode: reads and writes; a cache entry is
  attached as reference, the model always answers. Control questions are sent with `no_cache`.

## Usage

    MOE_BENCH_API_KEY=... python3 run.py run            # full run
    MOE_BENCH_API_KEY=... python3 run.py smoke          # one local research question, route T
    python3 run.py cleanup <runid>                      # list what the run left behind
    python3 run.py cleanup <runid> --apply              # delete it, the template and the test folder

Run it on the MoE host: it uses `docker exec` for the template and for reading Valkey, ChromaDB and Neo4j.
It writes into the live cache and knowledge graph of the user `horndev`.

## Isolation

Facts are invented per run under `~/moe-bench-knowledge/<runid>/`. OpenCode gets its own XDG directories (no
global MCP servers, plugins or instructions) and may only read, search and fetch web pages. The API key stays in
the recording proxy and is never handed to OpenCode. `websearch` is left out: it asks interactively for a search
integration.

## Limits

One run per case, no statistics. Web ground truth comes from the GitHub releases API at run time. The agent-cache
judge only sees the first 600 characters of an answer, therefore the research prompts ask for short answers.

Results: `benchmarks/results/opencode_knowledge_<runid>.{json,md}` (not tracked).
