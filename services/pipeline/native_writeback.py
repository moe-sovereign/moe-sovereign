"""Store finished answers of enriched native requests in the cache and knowledge base."""
from __future__ import annotations

import asyncio

import state
from config import NATIVE_ENRICHED_WRITEBACK
from services.agent_enrichment import agent_writeback, classify_turn, collect_evidence
from services.tracking import _record_stage

_pending: set[asyncio.Task] = set()


def _user_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or any(b.get("type") == "tool_result" for b in content if isinstance(b, dict)):
        return ""
    return "\n".join(b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") in ("text", "input_text"))


class NativeWriteback:
    """Collects one upstream answer. Built from the request as the client sent it, before
    retrieved reference data is attached, so evidence is never stored as part of the question."""

    def __init__(self, body: dict, api: str, user_id: str):
        items = body.get("input") if api == "responses" else body.get("messages")
        if isinstance(items, str):
            items = [{"role": "user", "content": items}]
        items = [m for m in items if isinstance(m, dict)] if isinstance(items, list) else []
        system = body.get("instructions") or body.get("system") or next(
            (m.get("content") for m in items if m.get("role") == "system"), "")
        if isinstance(system, list):
            system = "\n".join(b.get("text", "") for b in system if isinstance(b, dict))
        users = [{"role": "user", "content": t} for m in items if m.get("role") == "user" and (t := _user_text(m))]
        turn = classify_turn(users[-1:], None, "openai", user_id, system if isinstance(system, str) else "")
        self.api, self.user_id, self.query, self.scope = api, user_id, turn.query.strip(), turn.scope
        self.evidence = collect_evidence(items)
        self._text: list[str] = []
        self._tools = self._complete = False

    @classmethod
    def for_request(cls, body: dict, api: str, user_id: str) -> "NativeWriteback | None":
        if not NATIVE_ENRICHED_WRITEBACK or body.get("no_cache") or not user_id or user_id == "anon":
            return None
        collector = cls(body, api, user_id)
        return collector if collector.query else None

    def feed_event(self, event: dict) -> None:
        """One decoded SSE data object."""
        if self.api == "openai":
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                self._tools = self._tools or bool(delta.get("tool_calls"))
                self._text.append(delta.get("content") or "")
                if choice.get("finish_reason"):
                    self._complete = choice["finish_reason"] == "stop"
        elif self.api == "anthropic":
            delta = event.get("delta") or {}
            if (event.get("content_block") or {}).get("type") == "tool_use":
                self._tools = True
            if delta.get("type") == "text_delta":
                self._text.append(delta.get("text") or "")
            if delta.get("stop_reason"):
                self._complete = delta["stop_reason"] in ("end_turn", "stop_sequence")
        elif event.get("type") == "response.completed":
            self.feed_response(event.get("response") or {})

    def feed_response(self, data: dict) -> None:
        """A complete, non-streamed response object."""
        if self.api == "openai":
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            self._tools = bool(message.get("tool_calls"))
            self._text = [message.get("content") or ""]
            self._complete = choice.get("finish_reason") == "stop"
            return
        if self.api == "anthropic":
            blocks = data.get("content") or []
            self._complete = data.get("stop_reason") in ("end_turn", "stop_sequence")
        else:
            output = data.get("output") or []
            self._tools = any(str(i.get("type", "")).endswith("_call") for i in output)
            blocks = [b for i in output if i.get("type") == "message" for b in i.get("content") or []]
            self._complete = data.get("status") == "completed"
        self._tools = self._tools or any(b.get("type") == "tool_use" for b in blocks)
        self._text = [b.get("text", "") for b in blocks if b.get("type") in ("text", "output_text")]

    def answer(self) -> str:
        """The final answer, or "" for tool turns and truncated or failed responses."""
        return "" if self._tools or not self._complete else "".join(self._text)

    def store(self, *, chat_id: str, model: str, session_id: str, api_key_id: str,
              origin: str = "", promote: bool = True) -> None:
        answer = self.answer()
        if not answer:
            return

        async def write() -> None:
            await _record_stage(chat_id, "agent_writeback", "started")
            try:
                await agent_writeback(
                    self.query, answer, self.scope, f"user:{self.user_id}", self.user_id, model, session_id,
                    state.redis_client, state.agent_cache_collection,
                    path="anthropic" if self.api == "anthropic" else "openai", api_key_id=api_key_id,
                    evidence=self.evidence, origin=origin, promote=promote)
            finally:
                await _record_stage(chat_id, "agent_writeback", "done")

        task = asyncio.create_task(write())
        _pending.add(task)
        task.add_done_callback(_pending.discard)
