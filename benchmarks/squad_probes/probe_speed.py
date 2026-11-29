#!/usr/bin/env python3
"""Prefill and decode rate of a model on a node, measured through the MoE API.

Calls use the ``model@node`` native route. A unique nonce at the start of every prompt defeats
Ollama's prompt-prefix cache, which would otherwise make repeated prefill timings meaningless.
Prefill rate = prompt_tokens / time of a 1-token answer (includes request overhead, so it is a
lower bound for short prompts). Decode rate = generated tokens / time of a second request with the
identical prompt: its prefix is served from Ollama's cache, so that time is almost pure decode.
A warm-up call absorbs a model load.

Usage: MOE_API_KEY=... python3 probe_speed.py --models "qwen3.5:9b@N02-M60-02" --out result.json
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from typing import Any

import httpx

FILLER = (
    "The committee reviewed the quarterly infrastructure report and noted that storage utilisation, "
    "network latency and job queue depth stayed within the agreed limits during the whole period. "
)


def make_prompt(target_words: int) -> str:
    nonce = uuid.uuid4().hex
    body = (FILLER * (target_words // len(FILLER.split()) + 1)).split()[:target_words]
    return f"[{nonce}] " + " ".join(body) + "\n\nWrite a long, detailed analysis of this text of at least 400 words."


def call(client: httpx.Client, base: str, key: str, model: str, prompt: str, max_tokens: int) -> tuple[float, dict]:
    started = time.monotonic()
    response = client.post(
        f"{base}/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": prompt}],
              "max_tokens": max_tokens, "stream": False},
    )
    elapsed = time.monotonic() - started
    response.raise_for_status()
    return elapsed, response.json()


def spread(values: list[float]) -> dict[str, float]:
    return {"median": round(statistics.median(values), 1), "min": round(min(values), 1), "max": round(max(values), 1)}


def probe(client, base, key, model, words, repeats) -> dict[str, Any]:
    call(client, base, key, model, make_prompt(50), 1)  # warm-up / model load
    prefill, decode, prompt_tokens = [], [], []
    for _ in range(repeats):
        prompt = make_prompt(words)
        t1, body1 = call(client, base, key, model, prompt, 1)
        t2, body2 = call(client, base, key, model, prompt, 129)  # same prompt: prefix is cached
        tokens = int((body1.get("usage") or {}).get("prompt_tokens") or 0)
        generated = int((body2.get("usage") or {}).get("completion_tokens") or 0)
        prompt_tokens.append(tokens)
        if tokens and t1 > 0:
            prefill.append(tokens / t1)
        if generated >= 64 and t2 > 0:
            decode.append(generated / t2)
    return {
        "model": model, "target_words": words, "repeats": repeats,
        "prompt_tokens_mean": round(statistics.mean(prompt_tokens)) if prompt_tokens else 0,
        "prefill_tok_s": spread(prefill) if prefill else None,
        "decode_tok_s": spread(decode) if decode else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default=os.environ.get("MOE_API_BASE", "http://192.168.155.225:8002"))
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--words", nargs="+", type=int, default=[400, 1500, 4500])
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    key = os.environ.get("MOE_API_KEY", "")
    if not key:
        print("MOE_API_KEY is not set", file=sys.stderr)
        return 2
    results = []
    with httpx.Client(timeout=7200.0) as client:
        for model in args.models:
            for words in args.words:
                row = probe(client, args.base.rstrip("/"), key, model, words, args.repeats)
                print(json.dumps(row), flush=True)
                results.append(row)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump({"date": time.strftime("%Y-%m-%d"), "results": results}, handle, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
