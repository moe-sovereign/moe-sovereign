# Model groups

A model group bundles models of your own API connections and is offered through the API as one model:
`<slug>@group`. You manage groups in the MoE User Portal under **Models** (needs the same right as *Connections*).

## How a request is served

A request to `<slug>@group` is routed like the [Rotor](rotor-and-free-only.md): the least recently used member that is
not cooling down answers. When a provider refuses (rate limit, model missing, overloaded, payment required), that
member cools down and the next one is tried; the conversation stays with the client, so a switch between two turns is
invisible to it. Requests that need tools, images or a long context prefer members that have them. The response
carries `X-MoE-Group`, `X-MoE-Rotor-Model` and `X-MoE-Rotor-Attempts`.

Only the chat-completions API serves groups, and only connections of type `openai` or `ollama` take part.

## Automatic groups

Derived from the model lists of your connections; a group needs at least two models.

| Kind | Groups | Example id |
|---|---|---|
| Model family | one per family and version, across connections | `auto-family-qwen3@group` |
| Capability | `vision`, `reasoning`, `code`, `agentic`, from the model's tags or its name (`-vl`, `-coder`) | `auto-capability-vision@group` |
| Size and context | small (<10B), medium (10-40B), large (40B+), long context (128k+) | `auto-size-large@group` |
| Provider | all models of one connection | `auto-provider-myconn@group` |

Automatic groups follow the connection's model list: a model that appears or disappears there moves in or out of the
group. **Editing** one stores an override on top of it: a new name or model id, switch it off, exclude models of the
group, add models, allow paid models. **Reset** deletes the override.

## Your own groups

Pick models in the Models tab (filter by connection, capability, free or paid, size; group the list by connection,
family, capability, size or your groups) and create a group from the selection, or add the selection to an existing
group. The model id is the slug you choose (lower-case letters, digits, `.`, `_`, `-`; `auto-` is reserved).

## Cost control

Each group has **free models only** (default on). Then only members flagged free are used, so a request cannot cost
money. Switching it off allows paid members; the providers of your connections may bill those requests. A free-only
API key (`api_keys.free_only`) never reaches a paid model, whatever the group allows. "Free" means the flag of the
Free-model list, also for models on your own private network: flag those as free there, or switch the group's free-only
option off (a local model costs nothing per token). A key restricted to local hosts only reaches members whose
connection is on the private network, and the listing hides groups without such a member. `group` and `rotor` are reserved
connection names.

## API

`GET /v1/models` lists enabled groups that have at least one reachable member, with `moe.source = "group"`,
`moe.group = "auto" | "custom"`, `moe.models`, `moe.providers` and `moe.free_only`. Portal endpoints (session login):
`GET|POST /user/api/model-groups`, `PUT|DELETE /user/api/model-groups/{slug}`.

## Limits

Groups are resolved per request from your connections' cached model lists, so a model list that was never refreshed
gives stale members. Model groups are served by the chat-completions API; the Anthropic-style and Ollama-style
endpoints do not route them.
