"""Structured client errors for failed native ``model@node`` passthrough calls.

The non-streaming native branches in ``services/pipeline/chat.py`` call the
inference node directly via httpx. Before this module, any upstream failure
(node down, timeout, HTTP error, malformed body) propagated as an unhandled
exception and FastAPI answered with a bare ``500 Internal Server Error`` text
body — no OpenAI error object, no request id, and no distinction between
"node unreachable" and an orchestrator bug.

``map_native_upstream_error`` classifies the known upstream failure classes
into an OpenAI-compatible error body with a stable ``code``. It returns
``None`` for anything else so genuine orchestrator bugs keep surfacing as
exceptions instead of being disguised as upstream problems.

Public messages name only the node and model the client itself selected;
they never contain upstream URLs, tokens, or raw upstream response bodies.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass(frozen=True)
class NativeUpstreamError:
    status_code: int
    code: str
    error_type: str
    message: str
    upstream_status: int | None = None

    def body(self, request_id: str) -> dict[str, Any]:
        err: dict[str, Any] = {
            "message": self.message,
            "type": self.error_type,
            "code": self.code,
            "request_id": request_id,
        }
        if self.upstream_status is not None:
            err["upstream_status"] = self.upstream_status
        return {"error": err}


def map_native_upstream_error(
    exc: BaseException, *, node: str, model: str
) -> NativeUpstreamError | None:
    """Map an upstream failure to a structured error, or ``None`` if unknown."""
    target = f"model '{model}' on inference node '{node}'"

    # ConnectTimeout is a TimeoutException subclass, but semantically the node
    # was never reached — report it together with refused connections.
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return NativeUpstreamError(
            502, "upstream_unreachable", "upstream_error",
            f"Inference node '{node}' is unreachable; model '{model}' could not be called.",
        )
    if isinstance(exc, httpx.TimeoutException):
        return NativeUpstreamError(
            504, "upstream_timeout", "timeout_error",
            f"The request to {target} timed out.",
        )
    if isinstance(exc, httpx.HTTPStatusError):
        upstream = exc.response.status_code
        if upstream == 404:
            # Ollama answers 404 when the model is not present on the node.
            return NativeUpstreamError(
                404, "model_not_found", "invalid_request_error",
                f"The {target} was not found (upstream HTTP 404).", upstream,
            )
        if upstream == 429:
            return NativeUpstreamError(
                429, "upstream_rate_limited", "rate_limit_error",
                f"The {target} is rate limited (upstream HTTP 429).", upstream,
            )
        if upstream in (400, 413, 422):
            # Request-shaped rejections (bad parameters, context too large)
            # are the caller's to fix, so keep them in the 4xx class.
            return NativeUpstreamError(
                400, "upstream_bad_request", "invalid_request_error",
                f"The {target} rejected the request (upstream HTTP {upstream}).", upstream,
            )
        # 401/403 mean our node credentials are wrong — an operator problem,
        # not the client's; 5xx and anything else are upstream faults.
        return NativeUpstreamError(
            502, "upstream_error", "upstream_error",
            f"The {target} returned an error (upstream HTTP {upstream}).", upstream,
        )
    if isinstance(exc, json.JSONDecodeError):
        return NativeUpstreamError(
            502, "upstream_invalid_response", "upstream_error",
            f"The {target} returned a response that is not valid JSON.",
        )
    if isinstance(exc, httpx.TransportError):
        # RemoteProtocolError, ReadError, WriteError, ProxyError, ...
        return NativeUpstreamError(
            502, "upstream_connection_error", "upstream_error",
            f"The connection to {target} failed mid-request.",
        )
    return None
