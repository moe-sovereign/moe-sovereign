"""Recognise the same model under different providers' spellings.

Providers write one model many ways (``meta-llama/Llama-3.3-70B-Instruct``, ``llama3.3:70b``,
``meta/llama-3.3-70b-instruct``), so equality is decided in this order:

1. **Architecture**: model family and version (``llama`` 3.3), and the edition that makes a
   different model (``vl``, ``coder``, ``reasoning``, ``flash`` ...).
2. **Size**: total parameters and, for mixture-of-experts models, the active parameters
   (``30b-a3b``).
3. Only then **name** (how alike the remaining words are) and **context window**
   (how close the advertised windows are) rank the match.

A pair that disagrees on family, size, edition or base-versus-instruct is never the same model,
however similar the names look. Standard library only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# Families in the order they are looked for; the first keyword found in a name is its family.
_FAMILIES = (
    "gpt-oss", "nemotron", "llama", "qwen", "gemma", "ministral", "magistral", "devstral", "codestral",
    "mixtral", "mistral", "deepseek", "glm", "kimi", "minimax", "phi", "granite", "olmo", "smollm",
    "command", "hunyuan", "ernie", "falcon", "yi", "step", "inkling", "laguna", "starcoder", "arctic",
    "gemini", "claude", "gpt", "o3", "grok", "solar", "internlm", "baichuan", "exaone", "sonar", "pplx",
)
_FAMILY_RE = re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(f) for f in _FAMILIES) + r")(?![a-z])")

# Words that name the same model and are dropped (spelling, packaging, serving).
_INSTRUCT = {"instruct", "it", "chat"}
_NOISE = {
    "hf", "free", "latest", "turbo", "fp8", "fp16", "bf16", "fp4", "awq", "gptq", "gguf", "int4", "int8", "nvfp4",
    "q4", "q5", "q6", "q8", "k", "m", "s", "l", "xl", "tput", "serverless", "dedicated", "preview",
    "meta", "openai", "nvidia", "google", "microsoft", "mistralai", "deepseek-ai", "ai",
}
_SYNONYMS = {"thinking": "reasoning", "think": "reasoning", "vision": "vl", "multimodal": "vl", "code": "coder"}
_SIZE_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)b(?![a-z0-9])")
_ACTIVE_RE = re.compile(r"(?<![a-z0-9])a(\d+(?:\.\d+)?)b(?![a-z0-9])")
_EFFECTIVE_RE = re.compile(r"(?<![a-z0-9])e(\d+(?:\.\d+)?)b(?![a-z0-9])")
_DATE_RE = re.compile(r"(?<![\w.])((?:20)?\d{2}[-_]?(?:0[1-9]|1[0-2])(?:[-_]?[0-3]\d)?|(?:0[1-9]|1[0-2])[0-3]\d)(?![\w.])")
_QUANT_RE = re.compile(r"(?<![a-z0-9])(?:i?q\d(?:_[a-z0-9]+)*|\d+bit|w\d+a\d+)(?![a-z0-9])")


@dataclass(frozen=True)
class Fingerprint:
    family: str = ""
    version: str = ""
    size_b: Optional[float] = None
    active_b: Optional[float] = None
    instruct: Optional[bool] = None          # True instruct/chat, False explicit base, None unstated
    edition: frozenset = field(default_factory=frozenset)
    revision: str = ""
    words: frozenset = field(default_factory=frozenset)
    context: Optional[int] = None
    raw: str = ""


def _basename(model_id: str) -> str:
    s = (model_id or "").strip().lower()
    if "@" in s:
        s = s.rsplit("@", 1)[0]
    s = s.rsplit("/", 1)[-1]            # org prefix is not part of the model
    return s


def fingerprint(model_id: str, *, meta: Optional[dict] = None, context: Optional[int] = None) -> Fingerprint:
    """Fingerprint a model id. ``meta`` is an optional model_metadata row (family, parameter_size_b)."""
    raw = _basename(model_id)
    s = raw
    # ":70b" and ":free" are tags, but ":70b" carries the size: keep the text, drop only known noise later.
    s = s.replace(":", "-").replace("_", "-").replace(" ", "-")
    s = _QUANT_RE.sub(" ", s)

    family, version = "", ""
    m = _FAMILY_RE.search(s)
    if m:
        family = m.group(1)
        after = re.match(r"[-.]?v?(\d+(?:\.\d+)?)(?![\d]*b)(?![a-z0-9])", s[m.end():])
        if after and not _SIZE_RE.match(" " + after.group(0)):
            version = after.group(1)
            s = s[:m.start()] + " " + s[m.end() + after.end():]
        else:
            s = s[:m.start()] + " " + s[m.end():]
    elif meta and (meta.get("family") or "") not in ("", "other"):
        family = str(meta["family"]).lower()
    else:
        head = re.match(r"[a-z]+", raw)
        family = head.group(0) if head else raw
        s = s[len(family):] if s.startswith(family) else s

    active = None
    am = _ACTIVE_RE.search(s)
    if am:
        active = float(am.group(1))
        s = s[:am.start()] + " " + s[am.end():]
    size = None
    em = _EFFECTIVE_RE.search(s)
    sm = _SIZE_RE.search(s)
    if sm:
        size = float(sm.group(1))
        s = s[:sm.start()] + " " + s[sm.end():]
    elif em:
        size = float(em.group(1))
        s = s[:em.start()] + " " + s[em.end():]
    if size is None and meta and meta.get("parameter_size_b"):
        size = float(meta["parameter_size_b"])

    revision = ""
    dm = _DATE_RE.search(s)
    if dm:
        revision = re.sub(r"\D", "", dm.group(1))[-4:]
        s = s[:dm.start()] + " " + s[dm.end():]

    instruct: Optional[bool] = None
    edition = set()
    tail: list = []
    for token in re.split(r"[^a-z0-9.]+", s):
        if not token:
            continue
        token = _SYNONYMS.get(token, token)
        if token in _INSTRUCT:
            instruct = True
        elif token == "base":
            instruct = False
        elif re.fullmatch(r"\d+(?:\.\d+)?", token):
            tail.append(token)          # "claude-opus-4-5": the version follows the edition word
        elif token in _NOISE or token in {"v", "x"}:
            continue
        else:
            edition.add(token)

    if tail and not version:
        version = ".".join(tail)
    spaced = re.sub(r"([a-z])(\d)", r"\1 \2", raw.replace(":", " ").replace("-", " ").replace("_", " "))
    words = frozenset(w for w in re.split(r"[^a-z0-9.]+", spaced) if w and w not in _NOISE)
    return Fingerprint(family=family, version=version, size_b=size, active_b=active,
                       instruct=instruct, edition=frozenset(edition), revision=revision,
                       words=words, context=context if context and context > 0 else None, raw=raw)


def _size_equal(a: Optional[float], b: Optional[float]) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= max(0.03 * max(a, b), 0.05)


def match(a: Fingerprint, b: Fingerprint) -> Optional[dict]:
    """Return ``{score, reasons}`` when both are the same model, else ``None``.

    The first four checks are gates (architecture, size, edition, base/instruct). Name and context
    window only rank pairs that passed them.
    """
    reasons = []
    if not a.family or a.family != b.family:
        return None
    reasons.append("architecture")
    if a.version and b.version and a.version != b.version:
        return None
    size_unknown = a.size_b is None and b.size_b is None     # e.g. "deepseek-v3.1": the name states no size
    if not size_unknown and not _size_equal(a.size_b, b.size_b):
        return None
    if (a.active_b is None) != (b.active_b is None) or (a.active_b is not None and not _size_equal(a.active_b, b.active_b)):
        return None
    reasons.append("size-unknown" if size_unknown else "size")
    if a.edition != b.edition:
        return None
    if a.instruct is not None and b.instruct is not None and a.instruct != b.instruct:
        return None
    score = 30 if size_unknown else 40
    if a.words or b.words:
        union = a.words | b.words
        score += round(40 * len(a.words & b.words) / len(union)) if union else 0
    reasons.append("name")
    if a.revision and b.revision:
        score += 10 if a.revision == b.revision else -60
    elif a.revision or b.revision:
        score -= 30
    else:
        score += 10
    if a.context and b.context:
        ratio = max(a.context, b.context) / min(a.context, b.context)
        score += 20 if ratio <= 1.25 else (10 if ratio <= 4 else 0)
        reasons.append("context")
    else:
        score += 5
    if a.version and b.version:
        score += 5
    return {"score": score, "reasons": reasons} if score >= 50 else None


def same_model(a: Fingerprint, b: Fingerprint) -> bool:
    return match(a, b) is not None


def group_key(fp: Fingerprint) -> tuple:
    """Stable key for listing: equal keys are the same model for display purposes."""
    return (fp.family, fp.version, round(fp.size_b or 0, 1), round(fp.active_b or 0, 1),
            tuple(sorted(fp.edition)), fp.revision)
