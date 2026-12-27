# Subscription terms for MCP model endpoints: AI-assisted research

**Captured on 2026-12-23.** Terms change without notice; check the linked sources again before relying on any statement below.

> **This is not legal advice, not a compliance audit and not a vendor statement.** It was produced by an AI assistant
> (Claude, Anthropic) reading the vendors' public terms with web access on the date above. No lawyer has reviewed it, and
> statements about the implementation were checked against the code only. MoE Sovereign makes **no claim** that using a vendor
> subscription through it is permitted. See also [MCP model endpoints](mcp-harness-models.md#subscription-terms-and-operator-responsibility).

## What was assessed

The optional MCP model endpoints let a request for `model@mcp-<server>` run on the **official, unmodified command-line
client** of a vendor (`claude -p`, `codex exec`, `grok -p`, `agy -p`), started headless on the operator's own host and
signed in with the operator's own login. The bridge process never reads or stores credentials; it only checks that the
login files exist. The MCP layer around the client is the project's own wrapper, **not** a vendor MCP server. Only text
and tool calls are passed through; the client's tools are relayed as text and run by the client, never by MoE.

In enriched mode the gateway can add knowledge-graph and cache hits to the question and can store the finished answer
in the local cache and knowledge base. Such records carry an origin marker (`origin=mcp:<server>`,
`source_model=<model>@<server>`), `MCP_WRITEBACK_MODE=no-serve` keeps them from being served again, and they are left
out of federation exports and distillation datasets (see the [provenance and limits](mcp-harness-models.md#subscription-terms-and-operator-responsibility)).

## Result in short

| Question | Finding |
|---|---|
| Is this use expressly permitted? | **No vendor was found to permit it expressly** (official subscription CLI, headless, as the model behind a self-hosted API). |
| Is it expressly prohibited? | **No vendor was found to prohibit exactly this case.** The prohibitions found target credential sharing, pooling, resale, client manipulation, scraping and proxy operation. |
| Which parts carry the most risk? | Serving more than one person from one subscription; storing and re-serving vendor output; using output for training or distillation; very high or unattended call volume. |
| What follows from that? | Treat it as **unclear, individual-use only**. The consequence the vendors name most often is suspension of the subscription. |

The "compound system" argument (own knowledge base, cache and API; the vendor model is one component) helps where a vendor
allows calling its client as a tool from another harness. It is weak where the terms limit a subscription to ordinary
individual use or bar programmatic extraction of output.

## Findings by vendor

"Unclear" means that neither an express permission nor an express prohibition for this setup was found. Quotes are
short extracts, dated as read on 2026-12-23.

| Vendor | What the terms say | Assessment |
|---|---|---|
| **Anthropic** (Claude) | Subscription sign-in is meant for "ordinary use of Claude Code and other native Anthropic applications". Third parties may not "route requests through" plan credentials "on behalf of their users"; those clauses address developers who receive or hold credentials, which this bridge does not. An end user running the unmodified Claude Code binary with their own subscription is not prevented. Consumer Terms (effective 2025-10-08) bar access "through automated or non-human means, whether through a bot, script, or otherwise" except with an API key or explicit permission. Products and services that embed Claude are pointed to API keys. `claude -p` is not discussed. | **Unclear.** Credential clauses do not apply. Open: whether headless use as a backend for other programs is still "individual usage". |
| **Google** (Antigravity) | Additional Terms §6 forbid credentials in third-party software outside the official runtime, a "raw model proxy for an external agent loop", and sharing or pooling. They permit an unmodified harness through supported interfaces, "calling it as a tool or subagent from another harness" and the headless CLI. The named consequence is suspension of Antigravity access, with appeal, not of the wider Google account. | **Unclear, most favourable.** Text-only use without tool relay speaks against an "external agent loop". |
| **OpenAI** (Codex / ChatGPT) | EU Terms of Use (2026-01-16) forbid "automatically or programmatically extracting data or Output", sharing credentials and using output to develop competing models. The Sign in with ChatGPT terms (effective 2026-11-04, §3.1) bar pooling and using one user's subscription for another user's requests, require that "requests must originate from the user's local runtime or a remote runtime only that user controls", and say: "Use the user's plan only for the application they connected. Do not provide general-purpose API access for other tools or unrelated requests." Those terms are addressed to developers of apps that offer the sign-in; they do not mention the Codex CLI, so it is not established that they bind an operator running the unmodified CLI. If they did, a general `/v1/chat/completions` facade over a subscription would be the case that last sentence describes. OpenAI itself documents `codex exec`, the SDK and the app server as integration paths. Codex documentation was read only as a summary and recommends API keys for automation. | **Unclear, with a specific open clause.** One person on a local runtime fits the intent of the sign-in terms; the extraction clause and the "no general-purpose API access" sentence remain open. Treat the generic model-API use of a Codex subscription as the riskiest case here. |
| **xAI** (Grok / Grok Build) | The consumer terms could not be read (access refused). A search excerpt of the acceptable-use policy treats unauthorised automated access by bot or script as a violation. The Grok Build documentation describes headless scripts and ACP and recommends an API key for CI. Anysphere's terms (2026-09-03) restrict scraping and resale, and it is not established that they govern Grok Build. | **Unverified.** Do not read this row as an assessment. |

Not used by the bridge, listed for orientation (terms read, no bridge exists in MoE Sovereign):

| Vendor | Finding |
|---|---|
| GitHub Copilot | The CLI, ACP and headless use are documented by the vendor; one person per login. Lowest concern of those reviewed. Each call uses one premium request of the signed-in plan (the CLI reports it), so the quota, not the terms, is the practical limit. |
| OpenCode free models (OpenCode Zen) | Not a subscription: the vendor offers a limited free tier through its own CLI. The [Zen documentation](https://opencode.ai/docs/zen/) (read 2026-12-23) states per model what happens to the data: some free models are documented as not used for training, others are retained and used to improve the model, and the NVIDIA trial endpoints ask not to submit personal or confidential data. The free tier has a usage limit (HTTP 429 with a waiting time). Whether a gateway may serve other people through that free tier was not assessed; the bridge serves one operator. |
| Kimi Code | API-key use in third-party tools is supported; altering the User-Agent is forbidden. |
| Z.ai (GLM Coding Plan) | Calls "from your own applications, bots … or other systems", proxying and multi-user use are barred. Highest concern of those reviewed. |
| Qwen / Alibaba Coding Plan | Terms not found. No statement made. |

## How the implementation limits the exposure

- Original, unmodified vendor clients, signed in by the operator; no credentials read, stored or forwarded; no client identity changed.
- Per MCP server: call pacing, a cap on parallel turns and an hourly call cap (`MCP_RATE_LIMIT_RPS`, `MCP_MAX_CONCURRENT`, `MCP_MAX_CALLS_PER_HOUR`). These are conservative defaults chosen by the project, **not** vendor-published limits.
- Text only: no tools of the vendor client are relayed.
- Origin markers, `MCP_WRITEBACK_MODE` (`full`, `no-serve`, `off`) and exclusion from federation exports and distillation datasets.
- Admin interface notices, and a confirmation when `*@mcp-…` is granted to a user.
- An MCP endpoint never satisfies a `local_only` policy: prompts and enriched knowledge leave the installation for the vendor.

## What this research did not cover

- Enforcement practice. Statements about suspensions come from press reports, not from vendor documents.
- OpenAI's rest-of-world terms, usage policies and service terms; the Anthropic, Google and OpenAI terms beyond the sections quoted; xAI's own terms; Qwen, Kimi's membership agreement and Cursor's acceptable-use policy.
- Whether other terms or regional law (consumer versus business customer, unfair-terms control, copyright and database rights in outputs) change the picture. Obtain legal advice before commercial use or any use by or for other people.
- Data protection: prompts and attached knowledge are transferred to the vendor (location depends on the vendor).
- Whether a vendor would accept the setup. The only reliable answer is a written confirmation from the vendor for the plan in use.

## Sources, read on 2026-12-23

- Anthropic: [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance); [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) (effective 2025-10-08)
- Google: [Antigravity terms](https://antigravity.google/terms) (§6, page undated); [AI Studio terms](https://aistudio.google.com/docs/terms) (2026-03-23)
- OpenAI: [EU Terms of Use](https://openai.com/policies/eu-terms-of-use/) (2026-01-16); [Sign in with ChatGPT terms](https://openai.com/policies/sign-in-with-chatgpt-terms/) (2026-11-04)
- xAI: [Acceptable Use Policy](https://x.ai/legal/acceptable-use-policy) (search excerpt only); [Grok Build](https://docs.grok.com/build/overview); [Anysphere terms](https://cursor.com/terms-of-service) (2026-09-03)
- GitHub: [Terms of Service](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service) (2026-04-27); [Acceptable Use Policies](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies); [Copilot CLI](https://docs.github.com/en/copilot/concepts/agents/copilot-cli/about-copilot-cli)
- Z.ai: [DevPack FAQ](https://docs.z.ai/devpack/faq); [subscription terms](https://docs.z.ai/legal-agreement/subscription-terms); [usage policy](https://docs.z.ai/devpack/usage-policy)
- Kimi: [Kimi Code](https://www.kimi.com/code/docs/); [model use agreement](https://platform.kimi.ai/docs/agreement/modeluse) (2026-07-30)
- Qwen: [qwen-code](https://github.com/QwenLM/qwen-code)
- Secondary (press, not authoritative): [The Register, 2026-02-20](https://www.theregister.com/2026/02/20/anthropic_clarifies_ban_third_party_claude_access)
