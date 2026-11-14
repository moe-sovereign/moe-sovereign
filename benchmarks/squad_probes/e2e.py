#!/usr/bin/env python3
"""End-to-end driver for squad-mode templates through the MoE Sovereign API.

Every call goes through the API (template name or ``model@node`` native
passthrough), never directly against Ollama. The API key comes from the
environment (``MOE_API_KEY``); it is never printed.

Examples:
  MOE_API_KEY=... python3 benchmarks/squad_probes/e2e.py \
      --model "Squad 9b - Leitung 35b N04-RTX" --runs 2
  MOE_API_KEY=... python3 benchmarks/squad_probes/e2e.py \
      --model "qwen3.5:9b@N02-M60-02" --runs 1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

import httpx

DEFAULT_PROMPT = (
    "Vergleiche TCP und QUIC in vier getrennten Teilen: (1) Verbindungsaufbau und Handshake, "
    "(2) Staukontrolle und Verlustbehandlung, (3) Verschlüsselung und Sicherheit, "
    "(4) Auswirkungen auf Latenz in mobilen Netzen. Antworte jeweils in höchstens fünf Sätzen."
)


def run_once(base: str, key: str, model: str, prompt: str, timeout: float, no_cache: bool = False) -> dict[str, Any]:
    started = time.monotonic()
    with httpx.Client(timeout=timeout) as client:
        response = client.post(
            f"{base.rstrip('/')}/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                **({"no_cache": True} if no_cache else {}),
            },
        )
    elapsed = round(time.monotonic() - started, 1)
    out: dict[str, Any] = {"status": response.status_code, "seconds": elapsed}
    if response.status_code == 202:
        # Trust gate holding the draft: approve it like the benchmark harness does, time stays the pipeline time.
        gate = response.json().get("gate_id")
        with httpx.Client(timeout=120.0) as client:
            approved = client.post(f"{base.rstrip('/')}/gates/{gate}/approve", headers={"Authorization": f"Bearer {key}"})
        out["gate"] = response.json().get("reason")
        if approved.status_code == 200:
            out["answer"] = approved.json().get("response_draft", "")
            return out
        out["error"] = f"gate approval failed: HTTP {approved.status_code}"
        return out
    try:
        body = response.json()
    except ValueError:
        out["error"] = response.text[:500]
        return out
    if response.status_code != 200:
        out["error"] = json.dumps(body, ensure_ascii=False)[:500]
        return out
    choice = (body.get("choices") or [{}])[0]
    out["answer"] = (choice.get("message") or {}).get("content", "")
    out["usage"] = body.get("usage")
    out["metadata"] = body.get("metadata")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default=os.environ.get("MOE_API_BASE", "http://192.168.155.225:8002"))
    parser.add_argument("--model", required=True, help="template name or model@node")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=18000.0)
    parser.add_argument("--json", action="store_true", help="print full JSON per run")
    parser.add_argument("--no-cache", action="store_true",
                        help="bypass the answer and planner caches so every run plans afresh")
    args = parser.parse_args()
    key = os.environ.get("MOE_API_KEY", "")
    if not key:
        print("MOE_API_KEY is not set", file=sys.stderr)
        return 2
    for index in range(args.runs):
        label = "cold" if index == 0 else f"warm{index}"
        result = run_once(args.base, key, args.model, args.prompt, args.timeout, args.no_cache)
        squad = (result.get("metadata") or {}).get("squad") or {}
        print(f"== {args.model} [{label}] status={result['status']} seconds={result['seconds']}")
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=1))
            continue
        if "error" in result:
            print("ERROR:", result["error"])
            continue
        if squad:
            ratio = (
                squad["judge_completion_tokens"] / squad["worker_completion_tokens"]
                if squad.get("worker_completion_tokens") else None
            )
            print(
                f"workers={squad['workers']} verdicts={squad['verdicts']} reworked={squad['reworked']} "
                f"unverified={squad['unverified']} retention={squad['retention_ratio']} "
                f"judge_tokens={squad['judge_completion_tokens']} worker_tokens={squad['worker_completion_tokens']} "
                f"judge/worker={ratio if ratio is None else round(ratio, 3)} judge_seconds={squad['judge_seconds']}"
            )
            print("endpoints:", squad.get("endpoints"))
            print("worker_seconds:", squad.get("worker_seconds"))
        else:
            print("(no squad metadata in this response)")
        print("usage:", result.get("usage"))
        print("--- answer ---")
        print((result.get("answer") or "")[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
