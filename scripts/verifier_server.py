#!/usr/bin/env python3
"""Scoring server for the answer verifier (scalar-head model trained by benchmarks/orchestration_suite/prm/train_prm.py).

  verifier_server.py --model-dir <run>/final [--host 127.0.0.1 --port 8120 --batch 4 --max-len 5120]

  POST /score  {"items": [{"prompt": "...", "answer": "..."}]}  ->  {"scores": [p, ...]}   p = P(answer is correct), same order
  GET  /health ->  {"status": "ok", "model": "<dir>", "model_sha256": "<hex>"}

Changes (joint_v1 / WP2): added VERIFIER_MODEL_DIR / VERIFIER_HOST / VERIFIER_PORT env fallbacks,
deterministic `model_sha256` metadata in `/health`, and optional constant-time Bearer token auth
via `VERIFIER_INTERNAL_TOKEN` while preserving existing CLI and `/score` contracts.
"""
import argparse
import hashlib
import hmac
import math
import os
from pathlib import Path
from typing import Optional


def text_of(prompt: str, answer: str) -> str:
    """Format prompt and candidate answer identically to PRM training."""
    return f"[TASK]\n{prompt}\n[ANSWER]\n{answer}"


def sigmoid(x: float) -> float:
    """Numerically stable logistic sigmoid."""
    return 1.0 / (1.0 + math.exp(-x)) if x >= 0 else math.exp(x) / (1.0 + math.exp(x))


def length_order(texts: list) -> list:
    """Indices longest first: padding stays small and an out-of-memory batch fails on the first call."""
    return sorted(range(len(texts)), key=lambda i: len(texts[i]), reverse=True)


def compute_model_digest(model_dir: str) -> str:
    """Compute a fast deterministic SHA-256 fingerprint from config metadata and weight shard listing."""
    root = Path(model_dir)
    if not root.exists():
        return hashlib.sha256(model_dir.encode("utf-8")).hexdigest()
    hasher = hashlib.sha256()
    for name in ("config.json", "tokenizer_config.json"):
        cfg = root / name
        if cfg.is_file():
            hasher.update(name.encode("utf-8"))
            hasher.update(cfg.read_bytes())
    for item in sorted(root.iterdir()):
        if item.suffix in {".safetensors", ".bin"} and item.is_file():
            stat = item.stat()
            hasher.update(f"{item.name}:{stat.st_size}".encode("utf-8"))
    return hasher.hexdigest()


def verify_internal_token(authorization_header: str, *, internal_token: Optional[str] = None) -> bool:
    """Constant-time check for optional Bearer VERIFIER_INTERNAL_TOKEN."""
    expected = internal_token if internal_token is not None else os.getenv("VERIFIER_INTERNAL_TOKEN", "")
    if not expected:
        return True
    if not authorization_header or not authorization_header.startswith("Bearer "):
        return False
    provided = authorization_header[len("Bearer "):].strip()
    return hmac.compare_digest(provided, expected)


def build_app(
    score_fn,
    model_name: str,
    *,
    model_sha256: Optional[str] = None,
    internal_token: Optional[str] = None,
):
    """Build the FastAPI scoring app with optional Bearer auth and health digest reporting."""
    from fastapi import FastAPI, HTTPException, Request
    from pydantic import BaseModel

    class Item(BaseModel):
        prompt: str
        answer: str

    class Req(BaseModel):
        items: list[Item]

    app = FastAPI(title="answer verifier")
    resolved_digest = model_sha256 or compute_model_digest(model_name)

    def _require_internal_auth(request: Request) -> None:
        auth = request.headers.get("authorization", "")
        if not verify_internal_token(auth, internal_token=internal_token):
            raise HTTPException(status_code=401, detail="Invalid or missing internal verifier token")

    @app.get("/health")
    def health():
        return {"status": "ok", "model": model_name, "model_sha256": resolved_digest}

    @app.post("/score")
    def score(req: Req, request: Request):
        _require_internal_auth(request)
        return {"scores": score_fn([text_of(i.prompt, i.answer) for i in req.items])}

    return app


def load_scorer(model_dir: str, batch: int, max_len: int):
    """Load the HF sequence-classification verifier onto GPU."""
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    tok = AutoTokenizer.from_pretrained(model_dir)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    tok.padding_side = "right"
    model = AutoModelForSequenceClassification.from_pretrained(model_dir, torch_dtype=torch.bfloat16).cuda().eval()
    model.config.pad_token_id = tok.pad_token_id

    def score(texts: list) -> list:
        out = [0.0] * len(texts)
        order = length_order(texts)
        with torch.no_grad():
            for s in range(0, len(order), batch):
                idx = order[s:s + batch]
                enc = tok([texts[i] for i in idx], truncation=True, max_length=max_len, padding=True, return_tensors="pt").to("cuda")
                logits = model(**enc).logits.squeeze(-1).float().cpu().tolist()
                logits = [logits] if isinstance(logits, float) else logits
                for i, lg in zip(idx, logits):
                    out[i] = round(sigmoid(lg), 5)
        return out

    return score


def main() -> None:
    """CLI entrypoint supporting both flags and environment variable defaults."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model-dir", default=os.getenv("VERIFIER_MODEL_DIR", ""))
    ap.add_argument("--host", default=os.getenv("VERIFIER_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.getenv("VERIFIER_PORT", "8120")))
    ap.add_argument("--batch", type=int, default=4)
    ap.add_argument("--max-len", type=int, default=5120)
    a = ap.parse_args()
    if not a.model_dir:
        ap.error("--model-dir or VERIFIER_MODEL_DIR is required")
    import uvicorn
    digest = compute_model_digest(a.model_dir)
    uvicorn.run(
        build_app(load_scorer(a.model_dir, a.batch, a.max_len), a.model_dir, model_sha256=digest),
        host=a.host,
        port=a.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
