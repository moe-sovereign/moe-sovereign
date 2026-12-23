"""CLI adapters for subscription-backed agent harnesses.

Wraps the headless/print modes of:
  - agy   (Google Antigravity CLI,  gemini/gpt/claude models via Abo)
  - codex (OpenAI Codex CLI,        ChatGPT-Plus-Abo)
  - grok  (xAI Grok Build CLI,      grok.com-Abo)
  - claude (Claude Code CLI,        Claude-Abo) — für Symmetrie

Alle Runs nutzen HOME=$HARNESS_HOME (Standard /home/harness, im Container ein
Volume), damit die dort hinterlegten Abo-Profile (auth.json / credentials)
greifen. Die Anmeldung erfolgt einmal pro CLI interaktiv im Container
(scripts/harness-login.sh); die Brücke liest nie Zugangsdaten, sie prüft nur,
ob die Profildateien existieren.
"""

from __future__ import annotations

import json
import re
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
PROFILE_HOME = os.environ.get("HARNESS_HOME", "/home/harness")
WORKSPACE = Path(os.environ.get("HARNESS_WORKSPACE", str(BASE / "workspace")))
CLI_BIN_DIR = os.environ.get("HARNESS_CLI_BIN", "/opt/cli/bin")
MAX_TEXT = 200_000          # harte Deckelung für Ergebnistexte
DEFAULT_TIMEOUT = 600       # Sekunden
MAX_TIMEOUT = 3600

MODES = ("read-only", "workspace-write")


def _env() -> dict:
    env = dict(os.environ)
    env["HOME"] = PROFILE_HOME
    preferred = [CLI_BIN_DIR, f"{PROFILE_HOME}/.local/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    rest = [p for p in env.get("PATH", "").split(os.pathsep) if p and p not in preferred]
    env["PATH"] = os.pathsep.join(preferred + rest)
    # Nicht als verschachtelte Harness-Session starten.
    for k in ("CLAUDECODE", "CODEX_HOME_OVERRIDE", "TERM_PROGRAM_SESSION"):
        env.pop(k, None)
    return env


def _find_bin(name: str) -> str:
    for cand in (f"{CLI_BIN_DIR}/{name}", f"{PROFILE_HOME}/.local/bin/{name}", f"/usr/bin/{name}", f"/usr/local/bin/{name}"):
        if os.path.exists(cand):
            return cand
    return shutil.which(name) or name


def _truncate(text: str) -> str:
    if text and len(text) > MAX_TEXT:
        return text[:MAX_TEXT] + f"\n…[getürzt: {len(text) - MAX_TEXT} Zeichen]"
    return text


# These CLIs get the prompt as one argv string (Linux caps a single argument at 128 KiB); the others read stdin.
ARGV_PROMPT_HARNESSES = ("copilot", "opencode")
ARGV_PROMPT_MAX_CHARS = 100_000


def _spawn(cmd: list[str], timeout_s: int, cwd: str, input_text: str | None = None) -> subprocess.CompletedProcess:
    kw = {}
    if input_text is not None:
        kw["input"] = input_text
    else:
        kw["stdin"] = subprocess.DEVNULL
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        env=_env(),
        cwd=cwd,
        **kw,
    )


# --------------------------------------------------------------------------
# Kommando-Aufbau je Harness. Rückgabe: (argv, extra) — extra enthält
# optional tmpfile-Pfade o. Ä.
# --------------------------------------------------------------------------

def _claude_cmd(prompt, model, mode, session_id, max_turns, cwd, effort, extra):
    cmd = [_find_bin("claude"), "-p", "--output-format", "stream-json", "--verbose"]
    if model:
        cmd += ["--model", model]
    if session_id:
        cmd += ["--resume", session_id]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]
    if mode == "read-only":
        cmd += ["--allowedTools", "Read,Grep,Glob,LS,WebFetch"]
    else:
        cmd += ["--dangerously-skip-permissions"]
    extra["stdin"] = prompt
    return cmd, extra


def _agy_cmd(prompt, model, mode, session_id, max_turns, cwd, effort, extra):
    cmd = [_find_bin("agy"), "--output-format", "json"]
    if model:
        cmd += ["--model", model]
    if session_id:
        cmd += ["--conversation", session_id]
    if effort:
        cmd += ["--effort", effort]
    if mode == "read-only":
        cmd += ["--mode", "plan"]
    else:
        cmd += ["--mode", "auto", "--dangerously-skip-permissions"]
    extra["stdin"] = prompt
    return cmd, extra


def _grok_cmd(prompt, model, mode, session_id, max_turns, cwd, effort, extra):
    cmd = [_find_bin("grok"), "-p", "--output-format", "json"]
    if model:
        cmd += ["--model", model]
    if session_id:
        cmd += ["-r", session_id]
    if max_turns:
        cmd += ["--max-turns", str(max_turns)]
    if effort:
        cmd += ["--reasoning-effort", effort]
    if mode == "read-only":
        cmd += ["--tools", "read_file,grep,list_dir"]
    else:
        cmd += ["--always-approve", "--permission-mode", "bypassPermissions"]
    cmd += ["--cwd", cwd, "--no-subagents"]
    extra["stdin"] = prompt
    return cmd, extra


def _codex_cmd(prompt, model, mode, session_id, max_turns, cwd, effort, extra):
    base = [_find_bin("codex"), "exec"]
    if session_id:
        base += ["resume", session_id]
    last = tempfile.NamedTemporaryFile(
        prefix="codex-last-", suffix=".txt", delete=False, dir=tempfile.gettempdir()
    )
    last.close()
    extra["last_file"] = last.name
    cmd = base + [
        "--json",
        "--skip-git-repo-check",
        "-C", cwd,
        "-s", "read-only" if mode == "read-only" else "workspace-write",
        "--output-last-message", last.name,
    ]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f"model_reasoning_effort={effort}"]
    cmd.append("-")                      # prompt is read from stdin
    extra["stdin"] = prompt
    return cmd, extra


_PARSERS = {}

_WINDOW_NAMES = {300: "five_hour", 10080: "seven_day"}


def _quota_entry(window, used_pct, resets_at, status=""):
    try:
        entry = {"window": str(window)[:24], "used_pct": round(max(0.0, min(float(used_pct), 100.0)), 1)}
    except (TypeError, ValueError):
        return None
    if isinstance(resets_at, (int, float)) and resets_at > 0:
        entry["resets_at"] = int(resets_at)
    if status:
        entry["status"] = str(status)[:16]
    return entry


def _codex_quota(thread_id: str) -> list:
    """Subscription windows the Codex CLI wrote into its session log (last token_count event). Read-only, no content."""
    if not thread_id or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", thread_id):
        return []
    root = Path(PROFILE_HOME) / ".codex" / "sessions"
    try:
        files = sorted(root.glob(f"*/*/*/rollout-*-{thread_id}.jsonl"), key=lambda f: f.stat().st_mtime)
        if not files:
            return []
        with open(files[-1], "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 200_000))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    limits = None
    for line in tail.splitlines():
        if '"rate_limits"' in line:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            found = (ev.get("payload") or {}).get("rate_limits") or ev.get("rate_limits")
            if isinstance(found, dict):
                limits = found
    out = []
    for key in ("primary", "secondary"):
        w = (limits or {}).get(key)
        if isinstance(w, dict):
            name = _WINDOW_NAMES.get(w.get("window_minutes"), f"{w.get('window_minutes')}min")
            e = _quota_entry(name, w.get("used_percent"), w.get("resets_at"))
            if e:
                out.append(e)
    return out


def _copilot_cmd(prompt, model, mode, session_id, max_turns, cwd, effort, extra):
    cmd = [_find_bin("copilot"), "-p", prompt, "--output-format", "json", "--no-ask-user",
           "--disable-builtin-mcps", "--no-auto-update", "--no-custom-instructions"]
    if model:
        cmd += ["--model", model]
    if session_id:
        cmd += ["--resume", session_id]
    if effort:
        cmd += ["--reasoning-effort", effort]
    if mode == "read-only":
        cmd += ["--available-tools", ""]           # text model only: no shell, no file access
    else:
        cmd += ["--allow-all-tools"]
    return cmd, extra


# OpenCode "Zen" free models: what the provider documents about the data (https://opencode.ai/docs/zen/, privacy
# section, captured 2026-12-23). Only models documented as "not used for training" are offered by default.
OPENCODE_FREE_DATA = {
    "muse-ember-1.1-free": ("no-training", "Not used for training; retained 30 days."),
    "subq-savant-1.4-free": ("no-training", "Not used for training; retained and may be reviewed to detect misuse."),
    "big-pickle": ("training", "During its free period collected data may be used to improve the model."),
    "iceman-free": ("training", "During its free period data is retained and used to improve the model."),
    "flint-v1.1-free": ("training", "During its free period collected data may be used to improve the model; retained 30 days."),
    "nemotron-3.5-lightning-free": ("training", "NVIDIA trial endpoint: logged to improve NVIDIA products; no personal or confidential data."),
    "nemotron-3.5-super-vl-free": ("training", "NVIDIA trial endpoint: logged to improve NVIDIA products; no personal or confidential data."),
}
_OPENCODE_DEFAULT_ALLOWED = tuple(k for k, v in OPENCODE_FREE_DATA.items() if v[0] == "no-training")


def _opencode_policy() -> str:
    """HARNESS_OPENCODE_MODELS: empty = documented no-training models only; 'all-free' = every free model; else a list."""
    return os.environ.get("HARNESS_OPENCODE_MODELS", "").strip()


def _opencode_free_ids() -> list[str]:
    p = _spawn([_find_bin("opencode"), "models", "--standalone"], 90, str(WORKSPACE))
    ids = [l.strip().split("/", 1)[1] for l in p.stdout.splitlines() if l.strip().startswith("opencode/")]
    return [i for i in ids if i.endswith("-free") or i == "big-pickle"]


def opencode_allowed(model: str) -> tuple[bool, str]:
    """Only free models, and by default only those the provider documents as not used for training."""
    name = (model or "").removeprefix("opencode/")
    policy = _opencode_policy()
    if not name:
        return False, "model is required (see harness_models)"
    if policy == "all-free":
        return (name.endswith("-free") or name == "big-pickle"), "only free models are offered"
    allowed = [m.strip() for m in policy.split(",") if m.strip()] or list(_OPENCODE_DEFAULT_ALLOWED)
    if name in allowed and (name.endswith("-free") or name == "big-pickle"):
        return True, ""
    return False, "model not enabled (HARNESS_OPENCODE_MODELS); default: free models documented as not used for training"


def _opencode_cmd(prompt, model, mode, session_id, max_turns, cwd, effort, extra):
    name = model if "/" in model else f"opencode/{model}"
    cmd = [_find_bin("opencode"), "run", "--standalone", "--format", "json", "-m", name]
    if session_id:
        cmd += ["--session", session_id]
    if mode == "read-only":
        cmd += ["--agent", "plan"]
    cmd += ["--", prompt]
    return cmd, extra


def _parse_claude(stdout: str, extra: dict) -> dict:
    try:
        data = json.loads(stdout)               # one JSON document (older output format)
        events = data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        events = list(_jsonl(stdout))           # stream-json: one event per line
    result = None
    session = None
    quota: list = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "result":
            result = ev
        if ev.get("session_id"):
            session = ev["session_id"]
        if ev.get("type") == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            windows = info.get("unifiedWindows") or {}
            quota = [e for e in (_quota_entry(n, (w.get("utilization") or 0) * 100, w.get("resetsAt"), w.get("status"))
                                 for n, w in windows.items() if isinstance(w, dict)) if e] or quota
    if result is None:
        raise ValueError(f"kein result-Objekt im claude-Output: {stdout[:300]}")
    return {
        "result": result.get("result", ""),
        "session_id": result.get("session_id") or session,
        "is_error": bool(result.get("is_error")),
        "num_turns": result.get("num_turns"),
        "usage": result.get("usage"),
        "cost_usd": result.get("total_cost_usd"),
        "meta": {"quota": quota} if quota else {},
    }


def _parse_agy(stdout: str, extra: dict) -> dict:
    o = json.loads(stdout)
    return {
        "result": o.get("response", ""),
        "session_id": o.get("conversation_id"),
        "is_error": o.get("status") not in ("SUCCESS", None),
        "status": o.get("status"),
        "num_turns": o.get("num_turns"),
        "usage": o.get("usage"),
        "duration_s": o.get("duration_seconds"),
    }


def _parse_grok(stdout: str, extra: dict) -> dict:
    o = json.loads(stdout)
    if o.get("type") == "error":          # e.g. {"type":"error","message":"API error (status 403 …)"}: surface it, not an empty answer
        return {"result": str(o.get("message") or "grok reported an error")[:1500], "session_id": None, "is_error": True,
                "stop_reason": "error", "num_turns": None, "usage": None, "cost_usd": None}
    return {
        "result": o.get("text") or o.get("result") or "",
        "session_id": o.get("sessionId"),
        "is_error": bool(o.get("error")) or o.get("subtype") == "error",
        "stop_reason": o.get("stopReason"),
        "num_turns": o.get("num_turns"),
        "usage": o.get("usage"),
        "cost_usd": o.get("total_cost_usd"),
    }


def _jsonl(stdout: str):
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def _parse_copilot(stdout: str, extra: dict) -> dict:
    text, model, session, usage, err = "", None, None, None, None
    for ev in _jsonl(stdout):
        t, d = ev.get("type"), ev.get("data") or {}
        if t == "assistant.message" and not d.get("toolRequests"):
            text, model = d.get("content") or text, d.get("model") or model
        elif t == "result":
            session, usage = ev.get("sessionId"), ev.get("usage")
            if ev.get("exitCode"):
                err = f"copilot exit {ev.get('exitCode')}"
        elif t == "error":
            err = d.get("message") or str(d)[:200]
    if not text and err:
        raise ValueError(err)
    premium = (usage or {}).get("premiumRequests")
    return {"result": text, "session_id": session, "is_error": bool(err and not text), "usage": usage,
            "resolved_model": model, "meta": {"premium_requests": premium} if premium is not None else {}}


def _parse_opencode(stdout: str, extra: dict) -> dict:
    parts, session, usage, cost, err = [], None, None, None, None
    for ev in _jsonl(stdout):
        t = ev.get("type")
        session = ev.get("sessionID") or session
        if t == "text":
            parts.append((ev.get("part") or {}).get("text") or "")
        elif t == "step_finish":
            p = ev.get("part") or {}
            usage, cost = p.get("tokens") or usage, p.get("cost", cost)
        elif t == "error":
            e = ev.get("error") or {}
            if e.get("type") == "provider.free-limit" or e.get("status") == 429:
                wait = int((e.get("retryAfterMs") or 0) / 1000)
                err = "free usage limit reached" + (f" (retry in about {wait // 60} min)" if wait else "")
            else:
                err = (e.get("message") or json.dumps(e))[:300]
    text = "".join(parts).strip()
    if not text and err:
        raise ValueError(err)
    return {"result": text, "session_id": session, "is_error": bool(err and not text), "usage": usage,
            "cost_usd": cost}


def _parse_codex(stdout: str, extra: dict) -> dict:
    thread_id, usage, texts, err = None, None, [], None
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if t == "thread.started":
            thread_id = ev.get("thread_id")
        elif t == "item.completed":
            it = ev.get("item") or {}
            if it.get("type") == "agent_message" and it.get("text"):
                texts.append(it["text"])
        elif t == "turn.completed":
            usage = ev.get("usage")
        elif t in ("error", "turn.failed"):
            err = (ev.get("error") or {}).get("message") or ev.get("message")
    last_file = extra.get("last_file")
    result = ""
    if last_file and os.path.exists(last_file):
        with open(last_file, encoding="utf-8", errors="replace") as fh:
            result = fh.read().strip()
    if not result and texts:
        result = texts[-1]
    if not result and err:
        raise ValueError(err)
    quota = _codex_quota(thread_id)
    return {
        "result": result,
        "session_id": thread_id,
        "is_error": bool(err and not result),
        "usage": usage,
        "meta": {"quota": quota} if quota else {},
    }


_BUILDERS = {
    "claude": (_claude_cmd, _parse_claude),
    "agy": (_agy_cmd, _parse_agy),
    "grok": (_grok_cmd, _parse_grok),
    "codex": (_codex_cmd, _parse_codex),
    "copilot": (_copilot_cmd, _parse_copilot),
    "opencode": (_opencode_cmd, _parse_opencode),
}


# --------------------------------------------------------------------------
# Öffentliche API
# --------------------------------------------------------------------------

def run_harness(
    harness: str,
    prompt: str,
    model: str = "",
    mode: str = "read-only",
    session_id: str = "",
    cwd: str = "",
    timeout_s: int = DEFAULT_TIMEOUT,
    max_turns: int = 0,
    effort: str = "",
) -> dict:
    """Führt einen Headless-Run aus und gibt ein normalisiertes Ergebnis-dict zurück."""
    if harness not in _BUILDERS:
        return {"error": f"unbekannter harness: {harness}", "known": sorted(_BUILDERS)}
    if not prompt or not prompt.strip():
        return {"error": "prompt darf nicht leer sein"}
    if mode not in MODES:
        return {"error": f"mode muss eine von {MODES} sein"}
    timeout_s = max(30, min(int(timeout_s or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    if harness == "opencode":
        ok, why = opencode_allowed(model)
        if not ok:
            return {"error": why, "code": "model_not_allowed", "harness": harness}

    if harness in ARGV_PROMPT_HARNESSES and len(prompt) > ARGV_PROMPT_MAX_CHARS:
        return {"error": f"prompt of {len(prompt)} characters exceeds the {ARGV_PROMPT_MAX_CHARS} this harness can take "
                         "as a command-line argument", "code": "prompt_too_large", "harness": harness}
    run_cwd = cwd or str(WORKSPACE)
    if not os.path.isabs(run_cwd) or not os.path.isdir(run_cwd):
        return {"error": f"cwd muss ein absolutes, existierendes Verzeichnis sein: {run_cwd}"}

    builder, parser = _BUILDERS[harness]
    extra: dict = {}
    cmd, extra = builder(prompt, model, mode, session_id, max_turns, run_cwd, effort, extra)

    t0 = time.monotonic()
    try:
        proc = _spawn(cmd, timeout_s, run_cwd, input_text=extra.get("stdin"))
    except subprocess.TimeoutExpired:
        return {"error": f"timeout nach {timeout_s}s", "harness": harness, "command": _redact(cmd)}
    finally:
        last_file = extra.get("last_file")
        if last_file and os.path.exists(last_file):
            os.unlink(last_file)
    dur = round(time.monotonic() - t0, 2)

    if proc.returncode != 0 and not proc.stdout.strip():
        return {
            "error": f"{harness} exit {proc.returncode}",
            "stderr": _truncate((proc.stderr or "")[-4000:]),
            "harness": harness,
        }
    try:
        out = parser(proc.stdout, extra)
    except (ValueError, json.JSONDecodeError) as exc:
        return {
            "error": f"parse-Fehler: {exc}",
            "raw_stdout": _truncate(proc.stdout[-4000:]),
            "stderr": _truncate((proc.stderr or "")[-2000:]),
            "harness": harness,
        }
    out.update({
        "harness": harness,
        "model": model or None,
        "mode": mode,
        "cwd": run_cwd,
        "duration_s": dur,
        "exit_code": proc.returncode,
    })
    meta = dict(out.get("meta") or {})
    if out.get("cost_usd") is not None:
        meta["cost_usd"] = out["cost_usd"]
    out["meta"] = meta
    if out.get("result"):
        out["result"] = _truncate(out["result"])
    return out


def list_models(harness: str) -> dict:
    if harness == "agy":
        p = _spawn([_find_bin("agy"), "models"], 60, str(WORKSPACE))
        rows = [l.split("\t") for l in p.stdout.splitlines() if "\t" in l]
        return {"harness": harness, "models": [{"id": r[0], "name": r[1].strip()} for r in rows]}
    if harness == "grok":
        p = _spawn([_find_bin("grok"), "models"], 60, str(WORKSPACE))
        ids = [l.strip().lstrip("*- ").split()[0] for l in p.stdout.splitlines() if l.strip().startswith(("*", "-"))]
        return {"harness": harness, "raw": p.stdout.strip(), "models": [{"id": i} for i in ids]}
    if harness == "copilot":
        # Copilot CLI cannot list models non-interactively (only /model inside a session): configured list.
        ids = [m.strip() for m in os.environ.get("HARNESS_COPILOT_MODELS", "auto,claude-sonnet-5.5").split(",") if m.strip()]
        return {"harness": harness, "models": [{"id": i} for i in ids],
                "note": "Each call uses one premium request of the signed-in Copilot plan."}
    if harness == "opencode":
        try:
            live = _opencode_free_ids()
        except Exception as exc:  # noqa: BLE001
            return {"harness": harness, "error": str(exc)}
        models = []
        for i in live:
            if opencode_allowed(i)[0]:
                kind, note = OPENCODE_FREE_DATA.get(i, ("undocumented", "Data handling not documented."))
                models.append({"id": i, "data_handling": kind, "note": note})
        return {"harness": harness, "models": models}
    if harness == "claude":
        # Abo-Aliase; echte IDs hängen am Plan (settings.json: ANTHROPIC_MODEL).
        return {"harness": harness, "models": [
            {"id": "sonnet"}, {"id": "opus"}, {"id": "haiku"}, {"id": "default"},
        ], "note": "Claude-Code-Abo-Aliase"}
    if harness == "codex":
        cache = Path(PROFILE_HOME) / ".codex" / "models_cache.json"
        try:
            data = json.loads(cache.read_text())
            ms = [{"id": m.get("slug"), "name": m.get("display_name")} for m in data.get("models", [])]
            return {"harness": harness, "models": ms}
        except Exception as exc:  # noqa: BLE001
            return {"harness": harness, "error": str(exc)}
    return {"error": f"unbekannter harness: {harness}"}


def _redact(cmd: list[str]) -> str:
    return " ".join(cmd)


def status() -> dict:
    """Version + grober Auth-Status je Harness (ohne Secrets auszugeben)."""
    out = {}
    for h in sorted(_BUILDERS):
        b = _find_bin(h)
        try:
            ver = subprocess.run(
                [b, "--version"], capture_output=True, text=True, timeout=30,
                env=_env(), stdin=subprocess.DEVNULL,
            ).stdout.strip().splitlines()[0] if True else ""
        except Exception:  # noqa: BLE001
            ver = "bin nicht gefunden"
        out[h] = {"bin": b, "version": ver}
    home = Path(PROFILE_HOME)
    checks = {
        "claude": [home / ".claude" / ".credentials.json"],
        "codex": [home / ".codex" / "auth.json"],
        "grok": [home / ".grok" / "auth.json"],
        # Antigravity 1.6 keeps its OAuth token under ~/.gemini/antigravity-cli; older builds used ~/.antigravitycli.
        "agy": [home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token-unified", home / ".antigravitycli"],
        "copilot": [home / ".copilot" / "config.json"],
        "opencode": [],      # free models need no login
    }
    for h, candidates in checks.items():
        # Presence only: the file's content is never read.
        out[h]["profile_present"] = any(f.exists() and (not f.is_file() or f.stat().st_size > 0) for f in candidates)
    out["opencode"]["login_required"] = False
    return out
