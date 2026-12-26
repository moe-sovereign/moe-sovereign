"""Similar spelling must not merge entities that carry different identifiers."""
import pytest

from graph_rag.manager import _fuzzy_resolve_entity_name


@pytest.mark.parametrize("new,known", [
    ("Brennweg-5628 Systeme", "Brennweg-6BFC Systeme"), ("192.168.1.10", "192.168.1.11"),
    ("qwen3.6:35b", "qwen3.8:35b"), ("server-01", "server-02"), ("Prometheus v3.17.0", "Prometheus v3.16.0"),
    ("werk-D/steuerung.md", "werk-T/steuerung.md"), ("src/api/config.py", "src/app/config.py"), ("Server A", "Server B"),
])
def test_different_identifiers_stay_separate(new, known):
    assert _fuzzy_resolve_entity_name(new, {known}) == new


@pytest.mark.parametrize("new,known", [
    ("Prometheus Server", "Prometheus-Server"), ("qwen3.6 35b", "Qwen3.6:35b"),
])
def test_spelling_variants_still_merge(new, known):
    assert _fuzzy_resolve_entity_name(new, {known}) == known
