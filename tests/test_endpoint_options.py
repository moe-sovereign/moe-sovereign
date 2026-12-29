"""Which endpoints receive Ollama's ``options`` field (services/endpoint_options.py)."""
import logging

import pytest

from services import endpoint_options
from services import inference

_NVIDIA = "https://integrate.api.nvidia.com/v1"
_SERVERS = [
    {"name": "gpu-node", "url": "https://gpu.example.com/v1", "api_type": "ollama"},
    {"name": "vllm", "url": "http://vllm:8000/v1", "api_type": "openai"},
]


@pytest.fixture(autouse=True)
def _servers(monkeypatch):
    monkeypatch.setattr(endpoint_options, "INFERENCE_SERVERS_LIST", _SERVERS)
    monkeypatch.setattr(inference, "INFERENCE_SERVERS_LIST", _SERVERS)


@pytest.mark.parametrize("url, token, api_type, expected", [
    # The declared api_type wins over URL and token heuristics.
    ("https://gpu.example.com", "secret", "", True),
    ("http://vllm:8000/v1", "ollama", "", False),
    (_NVIDIA, "ollama", "ollama", True),
    ("http://ollama:11434/v1", "ollama", "openai", False),
    # Unknown endpoints: public URL with a real key is a cloud API.
    (_NVIDIA, "nvapi-x", "", False),
    (_NVIDIA, "", "", True),
    ("http://10.0.0.5:11434/v1", "secret", "", True),
    ("", "secret", "", True),
])
def test_accepts_ollama_options(url, token, api_type, expected):
    assert endpoint_options.accepts_ollama_options(url, token, api_type) is expected


def test_public_ollama_behind_key_needs_declared_api_type(caplog):
    url = "https://ollama.example.com"
    with caplog.at_level(logging.DEBUG, logger="MOE-SOVEREIGN"):
        assert endpoint_options.accepts_ollama_options(url, "secret") is False
    assert f"{url} has no declared api_type" in caplog.text
    assert "secret" not in caplog.text
    # Declared on the connection or on the configured server, it keeps its options.
    assert endpoint_options.accepts_ollama_options(url, "secret", "ollama") is True
    assert endpoint_options.accepts_ollama_options("https://gpu.example.com", "secret") is True


def test_endpoint_api_type_classifies_unknown_cloud_url_as_openai():
    assert inference._endpoint_api_type(_NVIDIA, "nvapi-x") == "openai"
    assert inference._endpoint_api_type("http://10.0.0.5:11434", "ollama") == "ollama"
    assert inference._endpoint_api_type("http://vllm:8000", "ollama") == "openai"


@pytest.mark.parametrize("model_kw, max_tokens", [
    (inference._judge_model_kw, inference.MAX_JUDGE_TOKENS),
    (inference._planner_model_kw, inference.MAX_PLANNER_TOKENS),
])
def test_model_kw_sends_no_extra_body_to_cloud_apis(model_kw, max_tokens):
    assert model_kw("m", 8192, {}, _NVIDIA, "nvapi-x") == {"max_tokens": max_tokens}
    assert "options" in model_kw("m", 8192, {}, "http://ollama:11434/v1", "ollama")["extra_body"]
