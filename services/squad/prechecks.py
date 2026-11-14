"""Cheap, deterministic checks of a worker result before the judge sees it."""

from __future__ import annotations

from services.squad.contracts import EVIDENCE_ID_RE, SquadTaskSpec, SquadWorkerResult

MIN_BODY_CHARS = 20
# Findings the judge should see but that never force a rework on their own: small workers often
# omit citations, and a forced second pass for that alone would double the work.
SOFT_FINDING_MARKERS = ("no evidence is cited",)


def is_blocking(finding: str) -> bool:
    """True when a pre-check finding must trigger a rework of the work order."""
    return not any(marker in finding for marker in SOFT_FINDING_MARKERS)


def precheck_result(
    spec: SquadTaskSpec,
    result: SquadWorkerResult | None,
    known_evidence_ids: set[str],
) -> list[str]:
    """Return findings for one result; an empty list means the result passed."""
    if result is None:
        return ["no worker result"]
    if result.status == "blocked":
        return [f"worker blocked: {result.blocked_reason}"]
    findings: list[str] = []
    if len(result.body.strip()) < MIN_BODY_CHARS:
        findings.append("result is empty or shorter than 20 characters")
    cited = set()
    for line in [result.body, *result.evidence]:
        cited.update(EVIDENCE_ID_RE.findall(line))
    unknown = sorted(cited - known_evidence_ids)
    if unknown:
        findings.append(f"cites unknown evidence id(s): {', '.join(unknown)}")
    if known_evidence_ids and not cited:
        findings.append("knowledge context was provided but no evidence is cited")
    return findings
