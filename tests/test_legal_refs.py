import pytest
from services.legal_refs import mentions_statute, restore_paragraph_suffix
from services.trivial_fast_path import is_moe_auto_preflight_eligible


@pytest.mark.parametrize("q", [
    "Was besagt Artikel 1 Absatz 1 des Grundgesetzes?",
    "Welche Höchststrafe sieht § 242 StGB vor?",
    "Wie lang ist die Frist nach §195 BGB?",
    "Was regelt Art. 5 GG?",
])
def test_statute_prompts_detected(q):
    assert mentions_statute(q)


@pytest.mark.parametrize("q", [
    "Nenne die Hauptstadt von Australien in einem Satz.",
    "Wie funktioniert ein Ringpuffer?",
    "Erkläre den Garten.",
])
def test_plain_prompts_not_detected(q):
    assert not mentions_statute(q)


@pytest.mark.parametrize("prompt,para,expected", [
    ("Kündigungsfrist nach § 573c BGB?", "573", "573c"),
    ("Art. 12a GG erklären", "12", "12a"),
    ("Kündigungsfrist nach § 573 BGB?", "573", "573"),
    ("§ 573c und § 573a BGB", "573", "573"),   # ambiguous: stays
    ("§ 242 StGB", "573", "573"),               # other number: stays
    ("§ 573c BGB", "573c", "573c"),
    ("", "573", "573"),
])
def test_restore_suffix(prompt, para, expected):
    assert restore_paragraph_suffix(prompt, para) == expected


def test_preflight_blocks_statute_question():
    kw = dict(mode="auto", has_history=False, has_multimodal=False, system_prompt="")
    assert not is_moe_auto_preflight_eligible(
        "Was besagt Artikel 1 Absatz 1 des Grundgesetzes?", "trivial", **kw)
    assert is_moe_auto_preflight_eligible(
        "Nenne die Hauptstadt von Australien in einem Satz.", "trivial", **kw)


@pytest.mark.parametrize("q", [
    "Was besagt Artikel 1 Absatz 1 des Grundgesetzes?",
    "Welche Höchststrafe sieht § 242 StGB vor?",
    "Wie lang ist die Frist nach § 195 BGB?",
])
def test_statute_questions_are_never_trivial(q):
    from complexity_estimator import estimate_complexity
    assert estimate_complexity(q) in ("moderate", "complex")


def test_plain_trivial_question_stays_trivial():
    from complexity_estimator import estimate_complexity
    assert estimate_complexity("Nenne die Hauptstadt von Australien in einem Satz.") == "trivial"
