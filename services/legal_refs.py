"""Detection and repair of German statute references in user prompts.

Two jobs, both deterministic:

* ``mentions_statute`` - a prompt that cites a norm ("§ 242 StGB", "Art. 1 GG",
  "Grundgesetz") must never take the trivial fast path, because the answer has
  to be backed by the ``legal_*`` MCP tools instead of model memory.
* ``restore_paragraph_suffix`` - small planners often drop the letter suffix of
  a norm ("§ 573c" becomes "573").  The suffix is restored from the prompt.
"""
from __future__ import annotations

import re

_LAWS = (
    r"bgb|stgb|stpo|zpo|hgb|gg|grundgesetz\w*|ao|sgb|vwgo|vwvfg|arbgg|kschg|"
    r"bdsg|dsgvo|gdpr|urhg|gmbhg|aktg|inso|owig|stvo|tmg|ttdsg|uwg|gwb"
)
_STATUTE_RE = re.compile(
    rf"(?:§§?\s*\d|(?<!\w)art(?:ikel|\.)?\s*\d|(?<!\w)(?:{_LAWS})(?!\w))",
    re.IGNORECASE,
)
# "§ 573c", "§573c BGB", "Art. 12a GG"
_NORM_WITH_SUFFIX_RE = re.compile(
    r"(?:§§?|art(?:ikel|\.)?)\s*(\d+)\s?([a-z])(?![a-z])", re.IGNORECASE
)


def mentions_statute(text: str) -> bool:
    """True when the prompt cites a German statute or norm."""
    return bool(text and _STATUTE_RE.search(text))


def restore_paragraph_suffix(prompt: str, paragraph: str) -> str:
    """Re-attach a dropped letter suffix (``573`` -> ``573c``) from the prompt.

    Only acts when ``paragraph`` is a bare number and the prompt cites exactly
    one suffixed norm with that number; otherwise the value is returned as is.
    """
    para = str(paragraph or "").strip()
    if not para.isdigit() or not prompt:
        return paragraph
    found = {
        m.group(2).lower()
        for m in _NORM_WITH_SUFFIX_RE.finditer(prompt)
        if m.group(1) == para
    }
    if len(found) == 1:
        return para + found.pop()
    return paragraph
