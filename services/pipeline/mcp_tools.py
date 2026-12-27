"""Client tool calls for MCP model endpoints (agent harness bridge).

An MCP model endpoint is a text model: the harness CLI answers one prompt with one text.
Agent clients (OpenCode build mode, Claude Code, Codex ...) need function calling, so this
module bridges it:

1. the client's tool definitions (OpenAI Chat, OpenAI Responses or Anthropic format) are
   turned into a compact text block with a fixed call protocol;
2. the model answers with ``<tool_call>{"name": ..., "arguments": {...}}</tool_call>`` blocks;
3. those blocks are parsed and returned to the client as real tool calls. The **client**
   runs them (on its own machine, with its own credentials) and sends the results back,
   which are rendered as ``<tool_result>`` blocks in the next prompt.

Nothing is executed on the server and the bridge stays read-only. The model is told not to
use the CLI's own tools; the bridge sandbox would stop writes anyway.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field

MAX_CALLS = 8                 # calls accepted from one answer
TOOLS_BLOCK_MAX = 24000       # characters of the tool description block (shrunk to fit)
_NAME = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")

INTRO = ("You are answering as a text model inside an API conversation. Answer the last user message. "
         "The client application runs tools on your behalf; you cannot execute anything yourself in this "
         "conversation, so do not use your own built-in tools, shell or file access, and do not say that "
         "you lack access.")
PROTOCOL = (
    "To use a tool, answer with one block per call, exactly in this form:\n"
    '<tool_call>{"name": "TOOL_NAME", "arguments": {"param": "value"}}</tool_call>\n'
    "The arguments must be valid JSON that matches the tool's parameters. You may write one short sentence "
    "before the blocks but nothing after the last block. The client runs the call and returns its output as "
    "<tool_result>; then continue or give the final answer. If no tool is needed, answer in plain text "
    "without any block."
)


# ── Tool definitions ─────────────────────────────────────────────────────────

def normalize_tools(body: dict, api: str) -> list[dict]:
    """[{name, description, schema}] from the request's ``tools`` (all three wire formats)."""
    raw = body.get("tools")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for tool in raw:
        if not isinstance(tool, dict):
            continue
        if api == "anthropic":
            if tool.get("type") not in (None, "custom"):        # server-side tools (web search ...) are not ours
                continue
            name, desc, schema = tool.get("name"), tool.get("description"), tool.get("input_schema")
        else:
            if tool.get("type") not in (None, "function"):
                continue
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            name, desc, schema = fn.get("name"), fn.get("description"), fn.get("parameters")
        if not isinstance(name, str) or not _NAME.match(name) or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "description": desc if isinstance(desc, str) else "",
                    "schema": schema if isinstance(schema, dict) else {}})
    return out


def tool_choice(body: dict, api: str) -> tuple[str, str]:
    """(mode, tool name): mode is ``auto``, ``none``, ``any`` (must call some tool) or ``tool`` (a named one)."""
    choice = body.get("tool_choice")
    if isinstance(choice, str):
        return {"none": ("none", ""), "required": ("any", ""), "any": ("any", "")}.get(choice, ("auto", ""))
    if isinstance(choice, dict):
        kind = choice.get("type")
        if kind == "none":
            return "none", ""
        if kind == "any":
            return "any", ""
        if kind in ("tool", "function"):
            name = choice.get("name") or (choice.get("function") or {}).get("name") or ""
            return ("tool", name) if name else ("any", "")
    return "auto", ""


def bridged_tools(body: dict, api: str) -> tuple[list[dict], tuple[str, str]]:
    """Tools to relay for this request and the tool choice; none when the client forbids tool use."""
    choice = tool_choice(body, api)
    if choice[0] == "none":
        return [], choice
    return normalize_tools(body, api), choice


def _type_str(schema) -> str:
    if not isinstance(schema, dict):
        return "any"
    if isinstance(schema.get("enum"), list):
        return "|".join(json.dumps(v, ensure_ascii=False) for v in schema["enum"][:12])
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = "|".join(str(k) for k in kind)
    if kind == "array":
        return f"array<{_type_str(schema.get('items'))}>"
    return str(kind or "any")


def _one_tool(tool: dict, level: int) -> str:
    """level 0: full descriptions, 1: short descriptions without parameter text, 2: names and parameter types only."""
    desc = " ".join(tool["description"].split())
    desc = desc[:400] if level == 0 else desc[:120] if level == 1 else ""
    schema = tool["schema"]
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = set(schema.get("required") or []) if isinstance(schema.get("required"), list) else set()
    params = []
    for pname, pschema in props.items():
        text = f"{pname} ({_type_str(pschema)}{', required' if pname in required else ''})"
        pdesc = " ".join(str(pschema.get("description", "")).split())[:160] if (level == 0 and isinstance(pschema, dict)) else ""
        params.append(f"{text} - {pdesc}" if pdesc else text)
    line = f"- {tool['name']}" + (f": {desc}" if desc else "")
    if params:
        line += "\n    arguments: " + ("; ".join(params) if level < 2 else ", ".join(params))
    else:
        line += "\n    arguments: none"
    return line


def tools_block(tools: list[dict], choice: tuple[str, str], max_chars: int) -> str:
    """Instruction text for the model: protocol, tool choice and the tool list, shrunk to ``max_chars``."""
    cap = max(2000, min(TOOLS_BLOCK_MAX, max_chars))
    rule = ""
    if choice[0] == "any":
        rule = "\nYou must call a tool in this turn."
    elif choice[0] == "tool":
        rule = f"\nYou must call the tool {choice[1]} in this turn."
    listing = ""
    for level in (0, 1, 2):
        listing = "\n".join(_one_tool(t, level) for t in tools)
        if len(listing) <= cap:
            break
    if len(listing) > cap:
        listing = listing[:cap] + "\n…[tool list shortened]"
    return f"{PROTOCOL}{rule}\n\nTools:\n{listing}"


# ── History rendering (used for earlier turns of the conversation) ───────────

def render_call(name: str, arguments) -> str:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except ValueError:
            pass
    return "<tool_call>" + json.dumps({"name": name, "arguments": arguments if arguments is not None else {}},
                                     ensure_ascii=False) + "</tool_call>"


def render_result(text: str, name: str = "") -> str:
    attr = f' name="{name}"' if name else ""
    return f"<tool_result{attr}>\n{text}\n</tool_result>"


# ── Answer parsing ───────────────────────────────────────────────────────────

@dataclass
class Parsed:
    text: str = ""
    calls: list = field(default_factory=list)    # [{id, name, arguments(dict)}]
    malformed: bool = False                      # a tool_call block was started but is not usable


def new_call_id(api: str = "openai") -> str:
    return ("toolu_" if api == "anthropic" else "call_") + uuid.uuid4().hex[:24]


def _as_call(obj, names: dict, api: str):
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("tool") or obj.get("tool_name")
    if isinstance(name, str):
        canonical = names.get(name.lower())
    else:
        canonical = None
    if not canonical:
        return None
    args = obj.get("arguments", obj.get("parameters", obj.get("input", {})))
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            return None
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return None
    return {"id": new_call_id(api), "name": canonical, "arguments": args}


def parse_calls(text: str, tools: list[dict], api: str = "openai", max_calls: int = MAX_CALLS) -> Parsed:
    """Split an answer into plain text and tool calls. Unknown tool names are never turned into calls."""
    names = {t["name"].lower(): t["name"] for t in tools}
    decoder = json.JSONDecoder()
    pieces: list[str] = []
    calls: list[dict] = []
    malformed = False
    pos = 0
    tag = "<tool_call>"
    while True:
        i = text.find(tag, pos)
        if i < 0:
            pieces.append(text[pos:])
            break
        pieces.append(text[pos:i])
        k = i + len(tag)
        while k < len(text) and (text[k].isspace() or text[k] == "`"):
            k += 1
        try:
            obj, end = decoder.raw_decode(text, k)
        except ValueError:
            malformed = True
            pieces.append(text[i:])
            break
        call = _as_call(obj, names, api)
        while end < len(text) and text[end].isspace():
            end += 1
        if text.startswith("</tool_call>", end):
            end += len("</tool_call>")
        if call is None:
            malformed = True
            pieces.append(text[i:end])
        elif len(calls) < max_calls:
            calls.append(call)
        pos = end
    if calls or malformed:
        return Parsed(text="".join(pieces).strip(), calls=calls, malformed=malformed)
    # Fallback: the whole answer is one JSON call (or a list of them), possibly in a code fence.
    body = text.strip()
    body = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", body).strip()
    if body[:1] in ("{", "["):
        try:
            data = json.loads(body)
        except ValueError:
            return Parsed(text=text.strip())
        items = data if isinstance(data, list) else [data]
        found = [c for c in (_as_call(it, names, api) for it in items) if c]
        if found and len(found) == len(items):
            return Parsed(text="", calls=found[:max_calls])
    return Parsed(text=text.strip())
