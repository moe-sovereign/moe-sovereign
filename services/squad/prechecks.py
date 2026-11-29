"""Cheap, deterministic checks of a worker result before the judge sees it."""

from __future__ import annotations

import re

from services.squad.assemble import looks_german
from services.squad.contracts import EVIDENCE_ID_RE, SquadTaskSpec, SquadWorkerResult

# CJK/Hangul/Kana: small multilingual models occasionally slip into these mid-sentence.
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")

MIN_BODY_CHARS = 20
# Word target stated in an acceptance criterion ("about 200 words", "200 Wörter"). First match wins.
_WORD_TARGET_RE = re.compile(r"(\d+)\s*(?:words|wörter|worten)", re.IGNORECASE)
# Language check only fires on a substantial body; short fragments carry too little signal.
MIN_LANGUAGE_WORDS = 8
# Findings the judge should see but that never force a rework on their own: small workers often
# omit citations, and a forced second pass for that alone would double the work.
SOFT_FINDING_MARKERS = ("no evidence is cited",)

RESTATE_NGRAM = 5
RESTATE_MIN_WORDS = 25
RESTATE_THRESHOLD = 0.5


def restated_share(body: str, kb_context: str) -> float:
    """Share of the result's word 5-grams that also occur verbatim in the knowledge context.

    A result that mostly copies the context recites it instead of applying it to the work order.
    Numbers and names quoted inside an own sentence barely move this share.
    """
    words = re.findall(r"\w+", (body or "").lower())
    if len(words) < RESTATE_MIN_WORDS:
        return 0.0
    context = re.findall(r"\w+", (kb_context or "").lower())
    grams = {tuple(context[i:i + RESTATE_NGRAM]) for i in range(len(context) - RESTATE_NGRAM + 1)}
    mine = [tuple(words[i:i + RESTATE_NGRAM]) for i in range(len(words) - RESTATE_NGRAM + 1)]
    return sum(1 for g in mine if g in grams) / len(mine) if mine else 0.0


def is_blocking(finding: str) -> bool:
    """True when a pre-check finding must trigger a rework of the work order."""
    return not any(marker in finding for marker in SOFT_FINDING_MARKERS)


def precheck_result(
    spec: SquadTaskSpec,
    result: SquadWorkerResult | None,
    known_evidence_ids: set[str],
    question: str = "",
    kb_context: str = "",
) -> list[str]:
    """Return findings for one result; an empty list means the result passed."""
    if result is None:
        return ["no worker result"]
    if result.status == "blocked":
        return [f"worker blocked: {result.blocked_reason}"]
    findings: list[str] = []
    if len(result.body.strip()) < MIN_BODY_CHARS:
        findings.append("result is empty or shorter than 20 characters")
    if _CJK_RE.search(result.body) and not _CJK_RE.search(question):
        findings.append("contains characters of a foreign writing system (CJK) in a non-CJK answer")
    if kb_context and restated_share(result.body, kb_context) >= RESTATE_THRESHOLD:
        findings.append(
            "restates the knowledge context instead of applying it to the work order (derive the result for the case)"
        )
    cited = set()
    for line in [result.body, *result.evidence]:
        cited.update(EVIDENCE_ID_RE.findall(line))
    unknown = sorted(cited - known_evidence_ids)
    if unknown:
        findings.append(f"cites unknown evidence id(s): {', '.join(unknown)}")
    if known_evidence_ids and not cited:
        findings.append("knowledge context was provided but no evidence is cited")
    body_words = len(result.body.split())
    if question and body_words >= MIN_LANGUAGE_WORDS and looks_german(question) != looks_german(result.body):
        findings.append("answer language differs from the request language")
    target = 0
    for criterion in spec.acceptance:
        match = _WORD_TARGET_RE.search(criterion)
        if match:
            target = int(match.group(1))
            break
    if target > 0 and body_words < 0.5 * target:
        findings.append("answer is below half the requested word target")
    return findings
