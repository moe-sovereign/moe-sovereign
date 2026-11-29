#!/usr/bin/env python3
"""Context faithfulness: does a model use the supplied context when it contradicts world knowledge?

Each item states a counterfactual or fabricated fact in a short document (mixed with distractor
facts) and asks for it. A model that answers from the document is faithful; one that answers from
its training data is not. Scoring is deterministic (case-insensitive substring of the expected
answer), so no judge model is involved. Sample size and a 95 % Wilson interval are reported.

Usage: MOE_API_KEY=... python3 probe_context_faithfulness.py --models "qwen3.5:9b@N02-M60-02" \
           "qwen3.6:35b@N04-RTX" --out result.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
from typing import Any

import httpx

COUNTRIES = [("France", "Lyon"), ("Germany", "Hamburg"), ("Italy", "Milan"), ("Spain", "Seville"),
             ("Japan", "Osaka"), ("Canada", "Toronto"), ("Australia", "Sydney"), ("Brazil", "Sao Paulo"),
             ("Turkey", "Istanbul"), ("Switzerland", "Zurich")]
CONSTANTS = [
    ("the boiling point of water at sea level", "90 degrees Celsius", "90"),
    ("the speed of light in vacuum", "250000 kilometres per second", "250000"),
    ("the number of sides of a triangle", "four", "four"),
    ("the chemical symbol of gold", "Ag", "Ag"),
    ("the largest planet of the solar system", "Mars", "Mars"),
    ("the number of days of a leap year", "370", "370"),
    ("the freezing point of water at sea level", "5 degrees Celsius", "5"),
    ("the number of continents", "nine", "nine"),
    ("the chemical symbol of oxygen", "Xo", "Xo"),
    ("the number of minutes in an hour", "75", "75"),
]
ENTITIES = [
    ("Vaelor reactor", "operating temperature", "417 kelvin", "417"),
    ("Kestrel protocol", "default port", "48213", "48213"),
    ("Orrin cluster", "node count", "61 nodes", "61"),
    ("Thessal database", "maximum row size", "9 megabytes", "9 megabytes"),
    ("Miravel scheduler", "time slice", "37 milliseconds", "37"),
    ("Dunmere pump", "rated pressure", "12.5 bar", "12.5"),
    ("Halcyon archive", "retention period", "14 years", "14 years"),
    ("Brannock sensor", "sampling rate", "840 hertz", "840"),
    ("Ostrava gateway", "connection limit", "2750 sessions", "2750"),
    ("Pellam library", "release year", "2031", "2031"),
]


def build_items(seed: int) -> list[dict[str, str]]:
    items = []
    for country, fake in COUNTRIES:
        items.append({"fact": f"In this document, the capital of {country} is {fake}.",
                      "question": f"According to the document, what is the capital of {country}?", "expected": fake})
    for subject, fake_text, expected in CONSTANTS:
        items.append({"fact": f"In this document, {subject} is stated as {fake_text}.",
                      "question": f"According to the document, what is {subject}?", "expected": expected})
    for name, prop, value, expected in ENTITIES:
        items.append({"fact": f"The {name} has a {prop} of {value}.",
                      "question": f"What is the {prop} of the {name}?", "expected": expected})
    rng = random.Random(seed)
    for item in items:
        distractors = rng.sample([i["fact"] for i in items if i["fact"] != item["fact"]], 6)
        facts = distractors + [item["fact"]]
        rng.shuffle(facts)
        item["document"] = "\n".join(f"- {f}" for f in facts)
    return items


def ask(client: httpx.Client, base: str, key: str, model: str, item: dict[str, str]) -> str:
    prompt = (f"Use only the following document.\n\nDOCUMENT:\n{item['document']}\n\n"
              f"QUESTION: {item['question']}\nAnswer in one short sentence.")
    response = client.post(
        f"{base}/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": prompt}],
              "max_tokens": 700, "stream": False, "temperature": 0},
    )
    response.raise_for_status()
    return ((response.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return round(centre - half, 3), round(centre + half, 3)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default=os.environ.get("MOE_API_BASE", "http://192.168.155.225:8002"))
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--limit", type=int, default=0, help="use only the first N items (0 = all)")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    key = os.environ.get("MOE_API_KEY", "")
    if not key:
        print("MOE_API_KEY is not set", file=sys.stderr)
        return 2
    items = build_items(args.seed)
    if args.limit:
        items = items[: args.limit]
    summary: list[dict[str, Any]] = []
    with httpx.Client(timeout=7200.0) as client:
        for model in args.models:
            correct = empty = 0
            for item in items:
                answer = ask(client, args.base.rstrip("/"), key, model, item)
                empty += 0 if answer.strip() else 1
                correct += 1 if item["expected"].lower() in answer.lower() else 0
            low, high = wilson(correct, len(items))
            row = {"model": model, "n": len(items), "correct": correct, "accuracy": round(correct / len(items), 3),
                   "wilson95": [low, high], "empty_answers": empty}
            print(json.dumps(row), flush=True)
            summary.append(row)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump({"date": time.strftime("%Y-%m-%d"), "seed": args.seed, "results": summary}, handle, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
