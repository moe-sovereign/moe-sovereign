#!/usr/bin/env python3
"""Offline verifier calibration utility (Platt scaling, temperature scaling, ECE, AUROC, FAR/FRR).

Reads JSONL records containing {"score": float, "label": 0|1, "domain": str} and writes a
versioned calibration_profile.json consumable by services.verifier_contract.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
from typing import Iterable


def _clamp_prob(p: float) -> float:
    return min(1.0 - 1e-6, max(1e-6, float(p)))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    exp_x = math.exp(x)
    return exp_x / (1.0 + exp_x)


def compute_auroc(scores: list[float], labels: list[int]) -> float:
    """Compute exact Mann-Whitney AUROC over binary labels."""
    pos = [s for s, y in zip(scores, labels) if y == 1]
    neg = [s for s, y in zip(scores, labels) if y == 0]
    if not pos or not neg:
        return 0.5
    wins = 0.0
    for sp in pos:
        for sn in neg:
            if sp > sn:
                wins += 1.0
            elif sp == sn:
                wins += 0.5
    return round(wins / (len(pos) * len(neg)), 5)


def compute_ece(scores: list[float], labels: list[int], bins: int = 10) -> float:
    """Compute Expected Calibration Error across equal-width probability bins."""
    n = len(scores)
    if n == 0:
        return 0.0
    bucket_items: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for s, y in zip(scores, labels):
        idx = min(bins - 1, max(0, int(float(s) * bins)))
        bucket_items[idx].append((float(s), int(y)))
    ece = 0.0
    for items in bucket_items.values():
        avg_conf = sum(p for p, _ in items) / len(items)
        avg_acc = sum(y for _, y in items) / len(items)
        ece += (len(items) / n) * abs(avg_acc - avg_conf)
    return round(ece, 5)


def compute_far_frr(scores: list[float], labels: list[int], tau_pass: float, tau_block: float) -> dict[str, float]:
    """Compute False Acceptance Rate (accepted incorrect / all accepted) and False Rejection Rate."""
    accepted = [y for s, y in zip(scores, labels) if s >= tau_pass]
    positives = [s for s, y in zip(scores, labels) if y == 1]
    far = (sum(1 for y in accepted if y == 0) / len(accepted)) if accepted else 0.0
    frr = (sum(1 for s in positives if s < tau_block) / len(positives)) if positives else 0.0
    coverage = len(accepted) / len(scores) if scores else 0.0
    return {"far": round(far, 5), "frr": round(frr, 5), "accept_coverage": round(coverage, 5)}


def fit_temperature(scores: list[float], labels: list[int]) -> float:
    """Grid-search positive temperature minimizing binary cross-entropy."""
    logits = [math.log(_clamp_prob(s) / (1.0 - _clamp_prob(s))) for s in scores]
    best_t = 1.0
    best_loss = float("inf")
    for step in range(5, 81):
        t = step / 10.0
        loss = 0.0
        for lg, y in zip(logits, labels):
            p = _clamp_prob(_sigmoid(lg / t))
            loss -= y * math.log(p) + (1 - y) * math.log(1.0 - p)
        if loss < best_loss:
            best_loss = loss
            best_t = t
    return round(best_t, 3)


def fit_platt(scores: list[float], labels: list[int], *, steps: int = 400, lr: float = 0.1) -> tuple[float, float]:
    """Fit 2-parameter logistic Platt scaling via gradient descent on log-loss."""
    logits = [math.log(_clamp_prob(s) / (1.0 - _clamp_prob(s))) for s in scores]
    a, b = 1.0, 0.0
    n = max(1, len(logits))
    for _ in range(steps):
        grad_a = 0.0
        grad_b = 0.0
        for lg, y in zip(logits, labels):
            p = _sigmoid(a * lg + b)
            err = p - y
            grad_a += err * lg
            grad_b += err
        a -= lr * (grad_a / n)
        b -= lr * (grad_b / n)
    return round(a, 5), round(b, 5)


def select_thresholds(
    calibrated_scores: list[float],
    labels: list[int],
    *,
    max_far: float = 0.05,
    max_frr: float = 0.10,
) -> tuple[float, float]:
    """Select (tau_block, tau_pass) bounding False Acceptance Rate and False Rejection Rate."""
    tau_pass = 0.90
    for cand in [x / 100.0 for x in range(50, 99)]:
        accepted = [y for s, y in zip(calibrated_scores, labels) if s >= cand]
        if not accepted:
            continue
        far = sum(1 for y in accepted if y == 0) / len(accepted)
        if far <= max_far:
            tau_pass = cand
            break

    tau_block = 0.20
    positives = [s for s, y in zip(calibrated_scores, labels) if y == 1]
    if positives:
        for cand in [x / 100.0 for x in range(int(tau_pass * 100), 4, -1)]:
            frr = sum(1 for s in positives if s < cand) / len(positives)
            if frr <= max_frr:
                tau_block = cand
                break
    return round(min(tau_block, tau_pass), 3), round(max(tau_block, tau_pass), 3)


def calibrate_records(records: Iterable[dict], *, method: str = "temperature", max_far: float = 0.05, version: str = "joint_v1") -> dict:
    """Build per-domain calibration profiles from scored labeled validation records."""
    grouped: dict[str, tuple[list[float], list[int]]] = defaultdict(lambda: ([], []))
    for rec in records:
        domain = str(rec.get("domain") or "general_text")
        scores, labels = grouped[domain]
        scores.append(_clamp_prob(float(rec["score"])))
        labels.append(1 if int(rec["label"]) else 0)

    profiles: dict[str, dict] = {}
    for domain, (scores, labels) in sorted(grouped.items()):
        logits = [math.log(s / (1.0 - s)) for s in scores]
        if method == "platt":
            a, b = fit_platt(scores, labels)
            calibrated = [_sigmoid(a * lg + b) for lg in logits]
            params = {"method": "platt", "a": a, "b": b}
        else:
            temp = fit_temperature(scores, labels)
            calibrated = [_sigmoid(lg / temp) for lg in logits]
            params = {"method": "temperature", "temperature": temp}
        tau_block, tau_pass = select_thresholds(calibrated, labels, max_far=max_far)
        rates = compute_far_frr(calibrated, labels, tau_pass, tau_block)
        profiles[domain] = {
            **params,
            "tau_block": tau_block,
            "tau_pass": tau_pass,
            "auroc": compute_auroc(calibrated, labels),
            "ece_before": compute_ece(scores, labels),
            "ece": compute_ece(calibrated, labels),
            "sample_size": len(scores),
            "version": version,
            **rates,
        }
    return {"schema_version": "joint_v1", "profiles": profiles}


def main() -> None:
    """CLI entrypoint for offline verifier calibration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Input JSONL with score, label, domain")
    parser.add_argument("--output", required=True, type=Path, help="Output calibration_profile.json")
    parser.add_argument("--method", choices=("temperature", "platt"), default="temperature")
    parser.add_argument("--max-far", type=float, default=0.05)
    parser.add_argument("--version", default="joint_v1")
    args = parser.parse_args()

    records = [json.loads(line) for line in args.input.read_text(encoding="utf-8").splitlines() if line.strip()]
    profile = calibrate_records(records, method=args.method, max_far=args.max_far, version=args.version)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(profile, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
