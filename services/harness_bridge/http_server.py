"""harness-agents MCP bridge — Streamable-HTTP transport for MoE Sovereign.

Part of the MoE Sovereign stack (compose service ``harness-bridge``). It serves
the harness adapters over MCP Streamable HTTP so the orchestrator can use
subscription models as native ``model@<connection>`` endpoints. The CLIs run
unmodified and headless under the operator's own login, stored in the
service's home volume.

One MCP endpoint per harness keeps the contract unambiguous for MoE:

    /claude/mcp   -> claude_ask, harness_models
    /codex/mcp    -> codex_ask,  harness_models
    /grok/mcp     -> grok_ask,   harness_models
    /agy/mcp      -> agy_ask,    harness_models
    /copilot/mcp  -> copilot_ask, harness_models
    /opencode/mcp -> opencode_ask, harness_models

Plain HTTP helpers: ``GET /health`` (no auth, only {"status":"ok"}, used by the
container health check) and ``GET /status`` (bearer auth: CLI versions and
whether a login profile exists; never credentials).

Hardening compared with the stdio server (network callers are less trusted):

* Every request needs ``Authorization: Bearer $HARNESS_MCP_TOKEN``; the server
  refuses to start without a token of at least 32 characters.
* Runs are always ``read-only`` and always use the bridge sandbox workspace;
  remote callers cannot choose ``mode`` or ``cwd``.
* Prompts are capped (default 1000000 characters; Copilot and OpenCode still take the prompt as an argument and are limited to 100000).
* DNS-rebinding protection with an explicit Host allowlist.

Environment:
    HARNESS_MCP_TOKEN           required bearer token
    HARNESS_MCP_HOST            bind address (default 127.0.0.1; 0.0.0.0 in the container)
    HARNESS_MCP_PORT            port (default 8792)
    HARNESS_MCP_ALLOWED_HOSTS   comma list of Host headers (default: bind host,
                                127.0.0.1, localhost, host.docker.internal, harness-bridge — each with port)
    HARNESS_MCP_HARNESSES       comma list of harnesses to expose (default all)
    HARNESS_MCP_MAX_PROMPT      prompt cap in characters (default 1000000)
    HARNESS_CLAUDE_MODELS       comma list of full Claude model IDs offered in
                                addition to the CLI aliases
    HARNESS_HOME                home directory holding the login profiles (default /home/harness)
    HARNESS_WORKSPACE           sandbox working directory of every run
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import sys

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

import harnesses

_TITLES = {
    "claude": "Claude Code CLI (Anthropic subscription)",
    "codex": "OpenAI Codex CLI (ChatGPT subscription)",
    "grok": "xAI Grok Build CLI (grok.com subscription)",
    "agy": "Google Antigravity CLI (subscription)",
    "copilot": "GitHub Copilot CLI (Copilot subscription)",
    "opencode": "OpenCode CLI (free Zen models)",
}
_EFFORT = {"", "low", "medium", "high", "xhigh", "max"}


def _env_list(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in os.getenv(name, default).split(",") if v.strip()]


MAX_PROMPT = int(os.getenv("HARNESS_MCP_MAX_PROMPT", "1000000"))


def list_models(harness: str) -> dict:
    out = harnesses.list_models(harness)
    if harness == "claude":
        extra = [{"id": m} for m in _env_list("HARNESS_CLAUDE_MODELS")]
        known = {m.get("id") for m in out.get("models", [])}
        out["models"] = [m for m in extra if m["id"] not in known] + out.get("models", [])
    return out


def build_server(harness: str) -> MCPServer:
    server = MCPServer(
        f"harness-{harness}",
        instructions=(
            f"{_TITLES[harness]} as a read-only text model. Call {harness}_ask with a "
            "self-contained prompt; list model IDs with harness_models."
        ),
    )

    def ask(prompt: str, model: str = "", session_id: str = "", timeout_s: int = 600,
            max_turns: int = 0, effort: str = "") -> str:
        if len(prompt) > MAX_PROMPT:
            return json.dumps({"error": f"prompt exceeds {MAX_PROMPT} characters", "code": "prompt_too_large"})
        if effort not in _EFFORT:
            return json.dumps({"error": "invalid effort", "code": "invalid_argument"})
        out = harnesses.run_harness(
            harness, prompt, model=model, mode="read-only", session_id=session_id,
            cwd="", timeout_s=timeout_s, max_turns=max_turns, effort=effort,
        )
        out.pop("cwd", None)          # host paths are not the caller's business
        out.pop("command", None)
        return json.dumps(out, ensure_ascii=False, default=str)

    ask.__name__ = f"{harness}_ask"
    ask.__doc__ = (
        f"{_TITLES[harness]}: run one read-only headless turn. Returns JSON with "
        "result, session_id, usage, duration_s and error on failure."
    )
    server.tool(name=f"{harness}_ask", title=_TITLES[harness])(ask)

    served = harness

    # Same argument name as the stdio contract: harness_models(harness=...).
    def harness_models(harness: str = served) -> str:
        """List the model IDs this harness accepts."""
        if harness != served:
            return json.dumps({"error": f"this endpoint serves only '{served}'"})
        return json.dumps(list_models(served), ensure_ascii=False)

    server.tool(name="harness_models")(harness_models)
    return server


class BearerAuth:
    """Constant-time bearer check in front of every MCP endpoint."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            if scope.get("path") == "/health":
                await JSONResponse({"status": "ok"})(scope, receive, send)
                return
            supplied = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self.expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_app(token: str, host: str, port: int) -> Starlette:
    allowed = _env_list("HARNESS_MCP_ALLOWED_HOSTS") or [
        f"{h}:{port}" for h in dict.fromkeys((host, "127.0.0.1", "localhost", "host.docker.internal", "harness-bridge"))
    ]
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                         allowed_hosts=allowed, allowed_origins=[])
    selected = _env_list("HARNESS_MCP_HARNESSES") or sorted(_TITLES)
    unknown = set(selected) - set(_TITLES)
    if unknown:
        raise SystemExit(f"unknown harnesses: {sorted(unknown)}")

    subapps = {}
    for harness in selected:
        subapps[harness] = build_server(harness).streamable_http_app(
            streamable_http_path="/mcp", json_response=True, stateless_http=True,
            transport_security=security, host=host,
        )

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        # Mounted Starlette apps do not run their own lifespan; enter each
        # session manager explicitly.
        async with contextlib.AsyncExitStack() as stack:
            for sub in subapps.values():
                await stack.enter_async_context(sub.router.lifespan_context(sub))
            yield

    async def status_endpoint(_request):
        return JSONResponse(harnesses.status())

    routes = [Route("/status", status_endpoint)] + [Mount(f"/{h}", app=a) for h, a in subapps.items()]
    app = Starlette(routes=routes, lifespan=lifespan)
    return BearerAuth(app, token)


def main() -> None:
    token = os.getenv("HARNESS_MCP_TOKEN", "")
    if len(token) < 32:
        sys.exit("HARNESS_MCP_TOKEN must be set (>= 32 characters)")
    host = os.getenv("HARNESS_MCP_HOST", "127.0.0.1")
    port = int(os.getenv("HARNESS_MCP_PORT", "8792"))
    uvicorn.run(build_app(token, host, port), host=host, port=port, log_level="info",
                proxy_headers=False, server_header=False)


if __name__ == "__main__":
    main()
