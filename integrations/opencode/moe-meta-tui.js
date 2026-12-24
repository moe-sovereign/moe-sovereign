// MoE Sovereign: Kontingent, Rate-Limit und Kosten nach jeder Antwort in OpenCode anzeigen.
//
// Nach jeder abgeschlossenen Antwort eines MoE-Modells ("<modell>@<server>") fragt das Plugin
// GET <baseURL>/moe/meta?model=<id> ab und zeigt eine kurze Einblendung:
//   * Abo-Modelle (MCP): Kontingent-Fenster (z. B. 5 h / 7 d) mit Reset-Zeit, Kosten des letzten Aufrufs, Aufrufe pro Stunde
//   * Ollama-Knoten:      tatsächlich geladenes Kontextfenster
// Angezeigt wird nur, was der Anbieter bzw. MoE tatsächlich meldet; fehlende Felder werden weggelassen.
//
// Registrierung: in ~/.config/opencode/tui.jsonc unter "plugin" eintragen:  "./moe-meta-tui.js"
// Optional: MOE_META_TOAST=0 schaltet die Einblendung ab, MOE_META_PROVIDER=<id> wählt den Provider (Standard moe-sovereign).

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const PROVIDER = process.env.MOE_META_PROVIDER || "moe-sovereign";
const TIMEOUT_MS = 8_000;
const TOAST_MS = 9_000;

const configDir = () => path.join(process.env.XDG_CONFIG_HOME ?? path.join(os.homedir(), ".config"), "opencode");
const expandEnv = (v) => (typeof v === "string" ? v.replace(/\{env:([^}]+)\}/g, (_, n) => process.env[n] ?? "") : v);

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return undefined;
  }
}

function connection() {
  const opt = readJson(path.join(configDir(), "opencode.json"))?.provider?.[PROVIDER]?.options ?? {};
  let key = expandEnv(opt.apiKey) || "";
  if (!key) {
    const h = opt.headers?.Authorization ?? opt.headers?.authorization;
    key = typeof h === "string" ? expandEnv(h).replace(/^Bearer\s+/i, "") : "";
  }
  if (!key) {
    const dataDir = process.env.XDG_DATA_HOME ?? path.join(os.homedir(), ".local", "share");
    const entry = readJson(path.join(dataDir, "opencode", "auth.json"))?.[PROVIDER];
    key = typeof entry?.key === "string" ? entry.key : "";
  }
  const base = expandEnv(opt.baseURL);
  return base && key ? { base: base.replace(/\/+$/, ""), key } : undefined;
}

const clock = (epoch) =>
  new Date(epoch * 1000).toLocaleString("de-DE", { weekday: "short", hour: "2-digit", minute: "2-digit" });
const WINDOW = { five_hour: "5 h", seven_day: "7 d" };
const pct = (n) => `${Number.isInteger(n) ? n : n.toFixed(1)} %`;

export function describe(meta) {
  const lines = [];
  for (const w of meta.quota ?? []) {
    lines.push(`Kontingent ${WINDOW[w.window] ?? w.window}: ${pct(w.used_pct)} genutzt` +
      (w.resets_at ? `, Reset ${clock(w.resets_at)}` : ""));
  }
  const last = meta.last_call;
  const bits = [];
  if (typeof last?.cost_usd === "number") bits.push(`Kosten ${last.cost_usd < 0.01 ? last.cost_usd.toFixed(4) : last.cost_usd.toFixed(2)} $`);
  if (typeof last?.premium_requests === "number") bits.push(`${last.premium_requests} Premium Request`);
  const hourly = meta.limits?.hourly_calls;
  if (hourly?.limit > 0) bits.push(`${hourly.used}/${hourly.limit} Aufrufe in dieser Stunde`);
  if (bits.length) lines.push(bits.join(" · "));
  if (meta.context?.length) {
    lines.push(`Kontext: ${meta.context.length.toLocaleString("de-DE")} Tokens (${meta.context.source === "loaded" ? "geladen" : "zuletzt geladen"})`);
  }
  return lines;
}

async function fetchMeta(conn, model) {
  const res = await fetch(`${conn.base}/moe/meta?model=${encodeURIComponent(model)}`, {
    headers: { Authorization: `Bearer ${conn.key}` },
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  return res.ok ? await res.json() : undefined;
}

export default {
  id: "moe-meta",
  tui: async (api) => {
    if (process.env.MOE_META_TOAST === "0") return;
    const shown = new Set();
    const off = api.event.on("message.updated", async (event) => {
      const info = event?.properties?.info;
      if (info?.role !== "assistant" || !info.time?.completed || shown.has(info.id)) return;
      if (!String(info.providerID ?? "").startsWith(PROVIDER) || !String(info.modelID ?? "").includes("@")) return;
      shown.add(info.id);
      if (shown.size > 200) shown.delete(shown.values().next().value);
      try {
        const conn = connection();
        const meta = conn && (await fetchMeta(conn, info.modelID));
        const lines = meta ? describe(meta) : [];
        if (lines.length) api.ui.toast({ variant: "info", title: info.modelID, message: lines.join("\n"), duration: TOAST_MS });
      } catch {
        // Anzeige ist optional: kein Gateway, kein Toast.
      }
    });
    api.lifecycle.onDispose(off);
  },
};
