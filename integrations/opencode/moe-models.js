// Model discovery for OpenAI-compatible providers (OpenCode v2 plugin format).
//
// Active for every provider in opencode.json with  "options": { "discoverModels": true }
// The plugin fetches <baseURL>/models (with the provider's headers or options.apiKey) and groups the models by
// the @suffix of their id: every group is registered as its own provider "<id>-<suffix>" (own section in the
// model picker); models without a suffix go to the provider "<id>". Nothing is hard-wired.
//
// Optional filters per start (comma separated, suffixes without "@"):
//   MOE_MODELS_INCLUDE=NodeA,NodeB opencode
//   MOE_MODELS_EXCLUDE=ConnX,ConnY opencode
//   MOE_MODEL_SOURCES=connection opencode      (moe.source of /v1/models: connection, endpoint, mcp, mode, local)
//   MOE_DEFAULT_CTX=262144                     (context window for models for which MoE reports none)

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const TIMEOUT_MS = 120_000;
const PACKAGE = "@opencode/ai/providers/openai-compatible";

const list = (v) => (v ? v.split(",").map((s) => s.trim()).filter(Boolean) : []);
const slug = (s) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-");

function readConfig() {
  const dir = process.env.XDG_CONFIG_HOME ?? path.join(os.homedir(), ".config");
  return JSON.parse(fs.readFileSync(path.join(dir, "opencode", "opencode.json"), "utf8"));
}

// Resolve the OpenCode config syntax {env:NAME} here as well (the plugin reads the file raw).
const expandEnv = (v) =>
  typeof v === "string" ? v.replace(/\{env:([^}]+)\}/g, (_, n) => process.env[n] ?? "") : v;

// Fallback: key from auth.json (like OpenCode itself). Needed for background services
// (opencode serve) that start without an interactive shell and thus without .bashrc variables.
function authJsonKey(id) {
  try {
    const dir = process.env.XDG_DATA_HOME ?? path.join(os.homedir(), ".local", "share");
    const auth = JSON.parse(fs.readFileSync(path.join(dir, "opencode", "auth.json"), "utf8"));
    const entry = auth?.[id];
    return typeof entry?.key === "string" ? entry.key : "";
  } catch {
    return "";
  }
}

function toModel(providerID, m) {
  // Context only from what MoE reports (loaded window, prompt limit or the connection's window). Without a value
  // the default 262144 applies (MOE_DEFAULT_CTX overrides it).
  const ctx = m.context_length ?? m.context_window ?? (Number(process.env.MOE_DEFAULT_CTX) || 262144);
  return {
    id: m.id,
    modelID: m.id,
    providerID,
    type: "chat",
    name: m.display_name || m.id,
    settings: { provider: providerID },
    capabilities: { tools: true, input: ["text"], output: ["text"], temperature: true },
    variants: [],
    // OpenCode requires time.released. No Date.now(): a "newest per provider/family" filter would show only one
    // model. So every model gets its own family (the id) while MoE reports none, and a fixed date while MoE
    // reports none.
    family: m.family || m.id,
    time: { released: Number(m.released) || Date.parse(m.released) || 0 },
    cost: [],
    status: "active",
    enabled: true,
    limit: { context: ctx, output: m.max_output_tokens ?? Math.min(ctx, 32768) },
  };
}

async function discover(id, cfg, include, exclude, sources = []) {
  const baseURL = expandEnv(cfg.options.baseURL);
  const headers = Object.fromEntries(
    Object.entries(cfg.options.headers ?? {}).map(([k, v]) => [k, expandEnv(v)]),
  );
  const { Authorization: auth, authorization: auth2, ...otherHeaders } = headers;
  // Key from the Authorization header, options.apiKey (OpenCode default) or auth.json.
  const apiKey =
    expandEnv((auth ?? auth2 ?? "").replace(/^Bearer\s+/i, "") || cfg.options.apiKey || "") ||
    authJsonKey(id);
  const res = await fetch(`${baseURL.replace(/\/+$/, "")}/models`, {
    headers: apiKey ? { ...headers, Authorization: `Bearer ${apiKey}` } : headers,
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const { data } = await res.json();

  const groups = new Map();
  for (const m of data ?? []) {
    if (!m?.id) continue;
    const at = m.id.lastIndexOf("@");
    const suffix = at > 0 ? m.id.slice(at + 1) : "";
    if (include.length && !include.includes(suffix)) continue;
    if (exclude.includes(suffix)) continue;
    // moe.source (connection, endpoint, mcp, mode, local): MOE_MODEL_SOURCES=connection shows only the own connections.
    if (sources.length && m.moe?.source && !sources.includes(m.moe.source)) continue;
    if (!groups.has(suffix)) groups.set(suffix, []);
    groups.get(suffix).push(m);
  }

  return [...groups].map(([suffix, models]) => {
    const pid = suffix ? `${id}-${slug(suffix)}` : id;
    return {
      info: {
        id: pid,
        name: suffix ? `${cfg.name ?? id} @${suffix}` : (cfg.name ?? id),
        activation: "enabled",
        package: PACKAGE,
        settings: {
          baseURL,
          ...(apiKey ? { apiKey } : {}), headers: otherHeaders },
        integrationID: pid,
      },
      models: models.map((m) => toModel(pid, m)),
    };
  });
}

export default {
  id: "moe-models",
  setup: async (ctx) => {
    const include = list(process.env.MOE_MODELS_INCLUDE);
    const exclude = list(process.env.MOE_MODELS_EXCLUDE);
    const sources = list(process.env.MOE_MODEL_SOURCES);

    let entries = [];
    try {
      const targets = Object.entries(readConfig().provider ?? {}).filter(
        ([, p]) => p?.options?.discoverModels && p.options.baseURL,
      );
      const results = await Promise.all(
        targets.map(([id, p]) =>
          discover(id, p, include, exclude, sources).catch((err) => {
            console.error(`[model-discovery] ${id}: ${err.message}`);
            return [];
          }),
        ),
      );
      entries = results.flat();
    } catch (err) {
      console.error(`[model-discovery] ${err.message}`);
    }

    ctx.provider.transform((d) => {
      for (const e of entries) d.add(e);
    });
  },
};
