# Rotor and free-only keys

Free tiers have small quotas, and each provider has its own. Two features make them usable in practice:
the **Rotor** spreads the requests of one session over the free quotas of all your API connections, and
the **free-only key** guarantees that a key can never reach a paid model.

Both build on the *Free* flag of a model, which the Free-model list of each connection maintains (price list,
chat probe or your own choice, see [Metadata of MCP model calls](mcp-model-metadata.md)).

## Rotor

Select one model id in the client (OpenCode, Codex, any OpenAI-compatible agent). Every request of the session
is then served by another free model, so no single quota runs dry and the session never needs a model switch.

| Model id | Meaning |
|---|---|
| `moe-rotor` | **Diverse:** any free model of any of your connections. |
| `<model>@rotor` | **Same model:** only the providers that offer this model free. Listed in `/v1/models` for every model at least two connections offer. |

Per request the Rotor takes the **least recently used** free model that is not cooling down and forwards the
request unchanged (tools, streaming, tool results). If the provider refuses, that model gets a cooldown and the
next one answers, up to four attempts. The conversation lives in the client, so a change of model between two
turns is invisible to it.

* **Cooldown by cause:** rate limit (`Retry-After` if given, else 60 s doubling to 30 min), model not found 1 h,
  credentials refused 1 h, *payment required* 24 h (such a model is not free), overloaded 5 min, bad request 1 min.
* **Which models take part:** free-flagged chat models of connections that speak the chat-completions protocol
  (`openai`, `ollama`). Embedding, moderation and speech models, models the last chat probe could not find, and
  subscription (MCP) models are left out. Under `local_only` only private hosts qualify.
* **Needs of the request:** for tool calls models tagged `agentic` are preferred, for images models tagged `vision`,
  and models whose known context window is too small for the request are skipped.
* **Answer headers:** `X-MoE-Rotor-Model` (`model@connection`), `X-MoE-Rotor-Mode` (`diverse` or `same`),
  `X-MoE-Rotor-Attempts`.
* **Errors:** `rotor_no_free_models` (404) when no free model matches, `rotor_all_cooling` (429 with `Retry-After`)
  when every candidate is cooling down.
* **Limits:** chat-completions API only (not the Messages or Responses API); a stream that breaks after the first
  token cannot be moved to another model.

### How "the same model" is decided

Providers spell one model differently (`meta-llama/Llama-3.3-70B-Instruct`, `llama3.3:70b`,
`meta/llama-3.3-70b-instruct`), so models are compared in this order (`services/model_identity.py`):

1. **Architecture:** family and version (`llama` 3.3) and the edition that makes a different model (`vl`, `coder`,
   `reasoning`, `flash`, `lightning`, ...).
2. **Size:** total parameters, and for mixture-of-experts models the active parameters (`30b-a3b`).
3. Only then **name** and **context window** rank the candidates that passed 1 and 2.

Different family, version, size, edition, or base versus instruct, or a different dated revision (`2507` against
`2411`), means a different model however alike the names look. Quantisation and serving words (`fp8`, `turbo`,
`gguf`, `:free`) are ignored. A model whose name states no size (`deepseek-v3.1`) matches only another one without a size.

## Free-only keys

In the user portal (*API keys*) every key has the switch **Free only**. Such a key may use only

* models flagged free on your own connections, and
* models on inference hosts on a private network (no per-token bill).

Everything else is refused with `403 model_not_free` *before* a request leaves the system: other connection
models, hosts on the public internet, subscription (MCP) models. The rule applies to direct `model@connection`
calls on every API (chat, Messages, Responses, Ollama-compatible), to fixed templates (every `model@node` in
planner, judge and experts is checked), to the dynamic router (its candidate pool is cut down to the allowed
models) and to the model list. The Rotor only ever uses free models, so it works under this switch.
`FREE_ONLY_COMPLIANCE=true` applies the rule to every key.

Built-in modes without a template (for example `moe-orchestrator`) run on the hosts the administrator configured;
the rule does not look behind them.

## Daily update of the free lists

MoE Admin refreshes every connection once a day (first run 15 minutes after start) and re-evaluates the free flags:

1. **Model list and price list** are fetched again (no tokens).
2. **Availability check:** an empty chat request (`messages: []`) is sent for every chat model. It produces no tokens.
   Providers that look the model up before the body answer 404 for a model they do not offer; such a model is marked
   *not found* and the Rotor skips it. Any other answer proves nothing and changes nothing. A provider that answers
   404 for every model is ignored, as its path is wrong. Some providers (ollama.com) check the body first and
   answer 400 for everything; there the check stays silent.
3. **Payment refusals the Rotor met in live traffic** (HTTP 402) are folded into the list: the model loses its *free*
   tag, unless a user set that tag by hand.
4. **Chat probes** (they generate tokens when the model answers) follow the **account balance**, read first. A probe is
   sent only where the provider reports a balance of **exactly zero**: with credit, or with a debt (negative), a
   successful call would be billed, so nothing is sent. A balance that cannot be read counts as "not zero". Per run:
   models never probed, models whose last probe is older than `FREE_RECHECK_DAYS`, and all free-flagged ones. A
   successful probe on a zero balance marks the model free, a refusal for payment marks it paid.

A manual scan can **force** a refused probe: the portal's free-model dialog has a checkbox "I acknowledge that costs may
arise" (`acknowledge_cost: true` in the `free-scan` request). The forced run still skips models whose price list shows a
price, a success on such an account is recorded as "usable" but does not mark the model free (it may have been billed),
and a refusal for payment still marks it paid. The daily run never forces.

Providers without a balance query are probed, by the daily run and by a manual scan, only for a connection the
owner has declared a *free account*. That declaration states that the account has no credit and that no cost can
arise; the owner is responsible for it (the portal asks for confirmation). Where a balance can be read, it wins over
the declaration: a connection declared free but showing credit is not probed.

Run it now: `POST /api/endpoint-monitoring/free-scan-all` (MoE Admin).

## Account balance

Where the provider offers a read-only balance query, MoE reads it (no tokens, no cost) and shows it in the portal under
*My Connections*: per connection and as a total in USD. Connections without a query show *cannot be queried* and are
left out of the total. Checked against real accounts: OpenRouter (`/api/v1/credits`), DeepSeek (`/user/balance`),
ollama.com (`/api/balance`). Other providers are added once their query has been tried.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `FREE_ONLY_COMPLIANCE` | `false` | Apply the free-only rule to every key. |
| `FREE_SCAN_PROBE_CAP` | `200` | Models one chat probe run of the Free-model list may call (admin service). |
| `FREE_MODELS_SCAN_INTERVAL_S` | `86400` | Interval of the daily update (`0` disables it). |
| `FREE_MODELS_SCAN_DELAY_S` | `900` | Wait after start before the first run. |
| `AVAILABILITY_CHECK_CAP` | `600` | Models per connection the availability check covers. |
| `FREE_RECHECK_DAYS` | `7` | Age after which a probe result is checked again (only where the balance is zero). |
