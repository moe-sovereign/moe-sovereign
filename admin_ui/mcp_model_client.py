"""Minimal MCP Streamable-HTTP client for MCP-backed model endpoints.

An "MCP model endpoint" is an MCP server that exposes one text-model tool
(``<harness>_ask`` or ``ask``) and optionally a model listing tool
(``harness_models`` or ``models``). The harness-agents bridge serves one such
endpoint per agent CLI (``/claude/mcp``, ``/codex/mcp`` ...).

Only ``httpx`` is required so the same file can ship in the orchestrator and
in the admin image (``admin_ui/mcp_model_client.py`` must stay byte-identical;
``tests/test_mcp_model_client.py`` enforces this).

Every tool result is untrusted data: callers receive plain strings/dicts and
must never interpret them as instructions.
"""
from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from typing import Any

import httpx

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "moe-sovereign", "version": "1"}
_ids = itertools.count(1)


class McpModelError(Exception):
    """Failure talking to an MCP model endpoint. ``code`` is a stable public identifier."""

    def __init__(self, code: str, message: str, *, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class McpToolContract:
    """The tools an MCP model endpoint offers, resolved from ``tools/list``."""

    ask_tool: str
    models_tool: str | None
    harness: str | None
    ask_params: frozenset[str]


def _parse_body(response: httpx.Response, request_id: int) -> dict:
    """Return the JSON-RPC response object for ``request_id`` from a JSON or SSE reply."""
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("text/event-stream"):
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                msg = json.loads(line[5:])
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == request_id:
                return msg
        raise McpModelError("mcp_protocol_error", "no JSON-RPC response in event stream")
    try:
        msg = response.json()
    except ValueError as exc:
        raise McpModelError("mcp_protocol_error", "invalid JSON from MCP endpoint") from exc
    if isinstance(msg, list):
        msg = next((m for m in msg if isinstance(m, dict) and m.get("id") == request_id), None)
    if not isinstance(msg, dict):
        raise McpModelError("mcp_protocol_error", "unexpected JSON-RPC payload")
    return msg


class McpSession:
    """One initialized MCP session over Streamable HTTP. Use as an async context manager."""

    def __init__(self, url: str, token: str = "", *, timeout: float = 30.0,
                 client: httpx.AsyncClient | None = None):
        self.url = url
        self._own_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        self._headers = {"Content-Type": "application/json",
                         "Accept": "application/json, text/event-stream"}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        self._session_id: str | None = None
        self._timeout = timeout

    async def __aenter__(self) -> "McpSession":
        try:
            await self._initialize()
        except BaseException:
            await self.aclose()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._session_id:
            try:
                await self._client.delete(self.url, headers=self._request_headers(), timeout=5.0)
            except httpx.HTTPError:
                pass
        if self._own_client:
            await self._client.aclose()

    def _request_headers(self) -> dict:
        headers = dict(self._headers)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _post(self, payload: dict, timeout: float | None) -> httpx.Response:
        try:
            r = await self._client.post(self.url, headers=self._request_headers(), json=payload,
                                        timeout=timeout or self._timeout)
        except httpx.TimeoutException as exc:
            raise McpModelError("mcp_timeout", "MCP endpoint timed out") from exc
        except httpx.HTTPError as exc:
            raise McpModelError("mcp_unreachable", "MCP endpoint is unreachable") from exc
        if r.status_code in (401, 403):
            raise McpModelError("mcp_unauthorized", "MCP endpoint rejected the credentials", status=r.status_code)
        if r.status_code >= 400:
            raise McpModelError("mcp_http_error", f"MCP endpoint answered HTTP {r.status_code}", status=r.status_code)
        return r

    async def request(self, method: str, params: dict | None = None, *, timeout: float | None = None) -> Any:
        request_id = next(_ids)
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        msg = _parse_body(await self._post(payload, timeout), request_id)
        if msg.get("error"):
            err = msg["error"] if isinstance(msg["error"], dict) else {}
            raise McpModelError("mcp_rpc_error", str(err.get("message") or "MCP error")[:300])
        return msg.get("result")

    async def _initialize(self) -> None:
        request_id = next(_ids)
        r = await self._post({"jsonrpc": "2.0", "id": request_id, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO}}, None)
        self._session_id = r.headers.get("mcp-session-id") or None
        msg = _parse_body(r, request_id)
        if msg.get("error"):
            raise McpModelError("mcp_rpc_error", "MCP initialize failed")
        version = (msg.get("result") or {}).get("protocolVersion")
        if version:
            self._headers["MCP-Protocol-Version"] = version
        # Notifications get 202 without body.
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, None)

    async def list_tools(self) -> list[dict]:
        result = await self.request("tools/list") or {}
        tools = result.get("tools") if isinstance(result, dict) else None
        return [t for t in tools or [] if isinstance(t, dict) and isinstance(t.get("name"), str)]

    async def call_tool(self, name: str, arguments: dict, *, timeout: float | None = None) -> str:
        """Call a tool and return its concatenated text content. Tool errors raise McpModelError."""
        result = await self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout) or {}
        text = "".join(c.get("text", "") for c in result.get("content") or []
                       if isinstance(c, dict) and c.get("type") == "text")
        if result.get("isError"):
            raise McpModelError("mcp_tool_error", (text or "MCP tool failed")[:300])
        return text


def resolve_contract(tools: list[dict], *, ask_tool: str = "", models_tool: str = "",
                     harness: str = "") -> McpToolContract:
    """Pick the ask/models tools. Explicit configuration wins; otherwise exactly one
    ``*_ask``/``ask`` tool must exist (a multi-harness endpoint is ambiguous)."""
    by_name = {t["name"]: t for t in tools}
    if ask_tool:
        if ask_tool not in by_name:
            raise McpModelError("mcp_contract_error", f"tool '{ask_tool}' is not offered")
        chosen = ask_tool
    else:
        asks = [n for n in by_name if n == "ask" or n.endswith("_ask")]
        if len(asks) != 1:
            raise McpModelError("mcp_contract_error",
                                "endpoint must offer exactly one '*_ask' tool; use a per-harness URL "
                                "or configure the tool name" if asks else "no '*_ask' tool offered")
        chosen = asks[0]
    if not harness and chosen.endswith("_ask"):
        harness = chosen[: -len("_ask")]
    if models_tool and models_tool not in by_name:
        raise McpModelError("mcp_contract_error", f"tool '{models_tool}' is not offered")
    listing = models_tool or next((n for n in ("harness_models", "models") if n in by_name), None)
    schema = (by_name[chosen].get("inputSchema") or {}).get("properties") or {}
    return McpToolContract(chosen, listing, harness or None, frozenset(schema))


def _decode_json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def parse_models(text: str) -> list[dict]:
    """Normalise a model-listing result to ``[{"id": str, "name": str|None}]``."""
    data = _decode_json(text)
    items = data.get("models") if isinstance(data, dict) else data
    out: list[dict] = []
    for m in items if isinstance(items, list) else []:
        mid = m.get("id") if isinstance(m, dict) else m if isinstance(m, str) else None
        if isinstance(mid, str) and mid.strip() and len(mid) <= 200:
            out.append({"id": mid.strip(), "name": m.get("name") if isinstance(m, dict) else None})
    return out


async def discover(url: str, token: str, *, cfg: dict | None = None, timeout: float = 15.0) -> tuple[McpToolContract, list[dict]]:
    """Resolve the tool contract and list models (an empty list when no listing tool exists)."""
    cfg = cfg or {}
    async with McpSession(url, token, timeout=timeout) as session:
        contract = resolve_contract(await session.list_tools(), ask_tool=cfg.get("mcp_ask_tool", ""),
                                    models_tool=cfg.get("mcp_models_tool", ""), harness=cfg.get("mcp_harness", ""))
        models: list[dict] = []
        if contract.models_tool:
            args = {"harness": contract.harness} if contract.models_tool == "harness_models" and contract.harness else {}
            models = parse_models(await session.call_tool(contract.models_tool, args))
    return contract, models


def parse_ask_result(text: str) -> dict:
    """Normalise an ask result. JSON results (harness bridge) carry result/usage/error;
    any other text is the answer itself."""
    data = _decode_json(text)
    if not isinstance(data, dict):
        return {"result": text, "usage": {}}
    if data.get("error") or data.get("is_error"):
        message = data.get("error") or "model run failed"
        raise McpModelError(str(data.get("code") or "mcp_model_error"), str(message)[:300])
    result = data.get("result")
    if not isinstance(result, str):
        raise McpModelError("mcp_protocol_error", "ask result carries no text")
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    if meta.get("cost_usd") is None and isinstance(data.get("cost_usd"), (int, float)):
        meta = {**meta, "cost_usd": data["cost_usd"]}
    return {"result": result, "usage": usage, "session_id": data.get("session_id"), "meta": meta}


async def ask(url: str, token: str, *, model: str, prompt: str, timeout: float,
              cfg: dict | None = None) -> dict:
    """Run one text turn. Returns ``{"result", "usage", "session_id"}``."""
    cfg = cfg or {}
    async with McpSession(url, token, timeout=timeout) as session:
        contract = resolve_contract(await session.list_tools(), ask_tool=cfg.get("mcp_ask_tool", ""),
                                    harness=cfg.get("mcp_harness", ""))
        args: dict = {"prompt": prompt}
        if model and model != "default":
            args["model"] = model
        if "timeout_s" in contract.ask_params:
            args["timeout_s"] = max(30, int(timeout) - 5)
        if "mode" in contract.ask_params:
            args["mode"] = "read-only"   # MoE never grants write access to a harness
        return parse_ask_result(await session.call_tool(contract.ask_tool, args, timeout=timeout))
