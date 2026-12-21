# Native Gateway: the layer between the API and a native model

Status: **current** for the path and the two modes; the availability-based endpoint choice is **proposed** in PR #420
and not yet merged. Source: `services/pipeline/native_proxy.py`, `native_context.py`, `native_writeback.py`,
`upstream_errors.py`; entry in `services/pipeline/chat.py`.

MoE Sovereign has two ways to answer a request. A `moe-*` model, a template or `moe-auto` runs the LangGraph pipeline
(planner, experts, tools, judge). A request for a **native model** (`model` or `model@node`, no template) skips the
planner and the experts and is forwarded to one model. Between the incoming API message and that model sits the
**Native Gateway**. It is not a bare proxy: it decides where the request may go, applies the key's policy, can add
knowledge the user already has, and can store the finished answer.

```mermaid
flowchart TD
    C["Client<br/>/v1/chat/completions · /v1/messages · /v1/responses"] --> F{"Facade<br/>MoE mode, template<br/>or native model?"}
    F -->|"moe-*, moe-auto, template"| P["LangGraph pipeline<br/>planner · experts · tools · judge"]
    P --> OUT
    F -->|"model or model@node"| R

    subgraph NG["Native Gateway"]
        R["1. Resolve endpoint<br/>key grants · private connections<br/>pinned node or floating choice"]
        G["2. Guards<br/>local_only egress · protocol match<br/>rate limit · active-request registry"]
        E{"3. Key mode"}
        EN["Enrich<br/>graph facts of the user's tenants<br/>agent-cache hit for the same question"]
        R --> G --> E
        G -->|"rejected: 403 / 422"| OUT
        E -->|"direct"| M
        E -->|"enriched"| EN --> M
    end

    M["4. Native model<br/>Ollama · OpenAI-compatible · Messages API"]
    M --> RC{"5. Facts attached and<br/>answer says 'unknown'?"}
    RC -->|"yes, not streamed"| M2["one repeat with a hint"]
    RC -->|"no"| BACK
    M2 --> BACK
    BACK["Answer returns through the gateway<br/>(streamed events pass unchanged)"] --> OUT([Response to the client<br/>header X-MoE-Native-Context])
    BACK -.->|"final answer"| W["6. Write-back (enriched only)<br/>judge approval, then agent cache<br/>and knowledge graph via Kafka"]
    BACK -.-> A["7. Accounting<br/>usage log · key budget · audit · error mapping"]

    EN -.reads.-> KG[("Neo4j graph · Valkey/Chroma agent cache")]
    W -.writes.-> KG
```

## What each step does

The answer goes back to the client as soon as the model produces it (a stream is passed through event by event).
Steps 6 and 7 run beside it, on a copy of the final answer, and never delay the response.

1. **Resolve endpoint.** The key's `model_endpoint` grants (exact model before `*`) and the user's own API
   connections whose model list contains the model are candidates. `model@node` pins one host. Without `@node` today
   the first candidate wins; PR #420 replaces this with an availability-based choice (see
   [Floating](../admin/templates.md#floating-for-direct-model-requests)).
2. **Guards.** `local_only` blocks any non-local URL before a byte is sent. The wire protocol must match the node
   (a Messages-only node needs the Messages API; shared nodes accept only self-contained Responses turns). Rate limits
   of a private connection apply, and the request is registered as active for monitoring.
3. **Key mode.** `raw` (called *Direct* in the key portal) forwards the client's history, tools and options
   unchanged. `enriched` is the learning mode below. The mode is a property of the API key; the response header
   `X-MoE-Native-Context` names it. See [API keys](../portal/keys.md).
4. **Native model.** The call goes out on the same wire format the client used. The backend keeps control of its own
   inference defaults.
5. **Re-check.** Only in enriched mode, only for a non-streamed OpenAI-format answer, and only when facts were
   attached: an answer that gives up ("I don't know") is asked once more with a hint. A streamed answer cannot be
   taken back, so there the case is only counted (`moe_native_unknown_answer_total`).
6. **Write-back.** Only in enriched mode. After the answer the judge scores it; an approved answer goes into the
   user's agent cache and, via ingestion, into the knowledge graph. Tool-call turns, truncated or failed answers, short
   answers and "unknown" replies are not stored. `no_cache: true` skips lookup and storing;
   `NATIVE_ENRICHED_WRITEBACK=false` turns storing off.
7. **Accounting.** Usage log, budget (only for shared nodes, not for the user's own connections), audit record, and
   a structured error for an upstream failure.

## Why it exists

A native model has no memory of earlier research. The gateway gives it the same persistent knowledge the pipeline
uses, without paying for a planner and several experts on every turn, and it keeps the key policy (grants, budget,
`local_only`) in one place. This does not make a small model more capable: it only supplies facts it did not have. A
wrong earlier extraction is used just as readily as a right one, which is why write-back is judge-gated and the
facts carry their recording date.

## Limits

- Enrichment and cache lookup need an answerable question; tool results pass through unchanged.
- No automatic retry on a second endpoint when the chosen upstream call fails.
- The gateway is bypassed by templates and `moe-*` modes: those use the pipeline described in
  [Pipeline](pipeline.md).
