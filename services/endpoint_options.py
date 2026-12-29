"""
services/endpoint_options.py — which endpoints accept Ollama's ``options`` field.

Ollama reads ``options`` (num_ctx, num_predict, keep_alive) from the request
body. Strict OpenAI-compatible cloud APIs such as NVIDIA NIM reject unknown
request fields with HTTP 400, so sending it there makes every call fail before
a fallback model answers.

Kept free of heavy imports so services/llm_instances.py can use it at import
time without a circular import through services/inference.py.
"""

import logging

from config import INFERENCE_SERVERS_LIST

logger = logging.getLogger("MOE-SOVEREIGN")


def _base_url(url: str) -> str:
    return (url or "").rstrip("/").removesuffix("/v1")


def declared_api_type(url: str) -> str:
    """Return the api_type configured for ``url`` in INFERENCE_SERVERS_LIST.

    Returns "" when the URL is not a configured inference server.
    """
    base = _base_url(url)
    if not base:
        return ""
    for server in INFERENCE_SERVERS_LIST:
        if _base_url(server.get("url") or "") == base:
            return server.get("api_type", "ollama")
    return ""


def accepts_ollama_options(url: str, token: str = "", api_type: str = "") -> bool:
    """Whether a request to ``url`` may carry Ollama's ``options`` field.

    A declared api_type wins: the one passed in (e.g. from a user connection)
    or the one configured for the URL. Only Ollama endpoints receive options.
    For unknown endpoints, key-less and local URLs are treated as Ollama; a
    public URL with a real API key is a cloud API. A public Ollama behind an
    API key therefore loses its options unless its api_type is declared as
    "ollama".
    """
    declared = api_type or declared_api_type(url)
    if declared:
        return declared == "ollama"
    if not url or (token or "ollama") == "ollama":
        return True
    # Imported lazily: services.dynamic_router loads the embedding stack.
    from services.dynamic_router import _is_local_url
    accepts = _is_local_url(url)
    logger.debug(
        "endpoint_options: %s has no declared api_type; API key set, %s URL -> %s",
        url, "local" if accepts else "public",
        "Ollama options" if accepts else "no Ollama options (cloud API)",
    )
    return accepts
