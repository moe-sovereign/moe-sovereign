"""Client tool bridge for MCP model endpoints: definitions, prompt block, answer parsing."""
import json

import pytest

from services.pipeline import mcp_tools as t

BASH = {"type": "function", "function": {
    "name": "bash", "description": "Run a shell command.",
    "parameters": {"type": "object", "required": ["command"], "properties": {
        "command": {"type": "string", "description": "The command line"},
        "timeout": {"type": "number"}}}}}
TOOLS = t.normalize_tools({"tools": [BASH]}, "openai")


def test_normalize_all_three_wire_formats():
    chat = t.normalize_tools({"tools": [BASH]}, "openai")
    assert chat == [{"name": "bash", "description": "Run a shell command.", "schema": BASH["function"]["parameters"]}]
    flat = {"type": "function", "name": "read", "description": "d", "parameters": {"type": "object"}}
    assert t.normalize_tools({"tools": [flat]}, "responses")[0]["name"] == "read"
    anth = {"name": "edit", "description": "e", "input_schema": {"type": "object"}}
    assert t.normalize_tools({"tools": [anth]}, "anthropic")[0]["schema"] == {"type": "object"}


def test_normalize_skips_server_tools_duplicates_and_bad_names():
    tools = [{"type": "web_search_20250305", "name": "web_search"}, {"name": "ok", "input_schema": {}},
             {"name": "OK"}, {"name": "bad name!"}, "junk", {"name": 5}]
    assert [x["name"] for x in t.normalize_tools({"tools": tools}, "anthropic")] == ["ok"]
    assert t.normalize_tools({}, "openai") == [] and t.normalize_tools({"tools": "x"}, "openai") == []


@pytest.mark.parametrize("choice,expected", [
    (None, ("auto", "")), ("auto", ("auto", "")), ("none", ("none", "")), ("required", ("any", "")),
    ({"type": "function", "function": {"name": "bash"}}, ("tool", "bash")),
    ({"type": "function", "name": "bash"}, ("tool", "bash")),
    ({"type": "any"}, ("any", "")), ({"type": "tool", "name": "edit"}, ("tool", "edit")),
    ({"type": "none"}, ("none", "")), ({"type": "auto"}, ("auto", "")),
])
def test_tool_choice(choice, expected):
    assert t.tool_choice({"tool_choice": choice} if choice is not None else {}, "openai") == expected


def test_choice_none_relays_no_tools():
    assert t.bridged_tools({"tools": [BASH], "tool_choice": "none"}, "openai")[0] == []
    assert len(t.bridged_tools({"tools": [BASH]}, "openai")[0]) == 1


def test_tools_block_describes_tools_and_shrinks_to_fit():
    block = t.tools_block(TOOLS, ("auto", ""), 24000)
    assert "<tool_call>" in block and "- bash: Run a shell command." in block
    assert "command (string, required) - The command line" in block and "timeout (number)" in block
    assert "must call" not in block
    assert "You must call the tool bash" in t.tools_block(TOOLS, ("tool", "bash"), 24000)
    assert "You must call a tool" in t.tools_block(TOOLS, ("any", ""), 24000)
    many = [{"name": f"tool_{i}", "description": "d" * 600,
             "schema": {"properties": {f"p{j}": {"type": "string", "description": "x" * 300} for j in range(10)}}}
            for i in range(40)]
    small = t.tools_block(many, ("auto", ""), 6000)
    assert len(small) < 6000 + len(t.PROTOCOL) + 200
    assert "tool_0" in small and "x" * 50 not in small       # parameter text dropped first


def test_parse_single_call_with_text_before():
    r = t.parse_calls('Checking.\n<tool_call>{"name": "bash", "arguments": {"command": "ls -la"}}</tool_call>', TOOLS)
    assert r.text == "Checking." and not r.malformed
    assert len(r.calls) == 1 and r.calls[0]["name"] == "bash" and r.calls[0]["arguments"] == {"command": "ls -la"}
    assert r.calls[0]["id"].startswith("call_")
    assert t.parse_calls('<tool_call>{"name":"bash","arguments":{}}</tool_call>', TOOLS, "anthropic").calls[0]["id"].startswith("toolu_")


def test_parse_multiple_calls_nested_json_and_braces_in_strings():
    text = ('<tool_call>{"name": "bash", "arguments": {"command": "echo \\"}</tool_call>{\\" && ls"}}</tool_call>\n'
            '<tool_call>{"name": "BASH", "arguments": {"command": "pwd"}}</tool_call>')
    r = t.parse_calls(text, TOOLS)
    assert [c["arguments"]["command"] for c in r.calls] == ['echo "}</tool_call>{" && ls', "pwd"]
    assert r.calls[1]["name"] == "bash"                      # canonical spelling of the tool


def test_parse_limits_number_of_calls():
    text = "".join('<tool_call>{"name":"bash","arguments":{}}</tool_call>' for _ in range(12))
    assert len(t.parse_calls(text, TOOLS).calls) == t.MAX_CALLS
    assert len(t.parse_calls(text, TOOLS, max_calls=1).calls) == 1


def test_parse_accepts_arguments_as_string_and_alias_keys():
    r = t.parse_calls('<tool_call>{"tool": "bash", "parameters": "{\\"command\\": \\"id\\"}"}</tool_call>', TOOLS)
    assert r.calls[0]["arguments"] == {"command": "id"}
    assert t.parse_calls('<tool_call>{"name": "bash"}</tool_call>', TOOLS).calls[0]["arguments"] == {}


def test_parse_bare_json_and_fenced_json_fallback():
    one = t.parse_calls('{"name": "bash", "arguments": {"command": "ls"}}', TOOLS)
    assert one.calls[0]["arguments"] == {"command": "ls"} and one.text == ""
    fenced = t.parse_calls('```json\n[{"name": "bash", "arguments": {"command": "a"}}, '
                           '{"name": "bash", "arguments": {"command": "b"}}]\n```', TOOLS)
    assert [c["arguments"]["command"] for c in fenced.calls] == ["a", "b"]


def test_unknown_tool_and_broken_json_are_not_calls():
    unknown = t.parse_calls('<tool_call>{"name": "rm_rf", "arguments": {}}</tool_call>', TOOLS)
    assert unknown.calls == [] and unknown.malformed and "rm_rf" in unknown.text
    broken = t.parse_calls('<tool_call>{"name": "bash", "arguments": {"command": ', TOOLS)
    assert broken.calls == [] and broken.malformed
    assert t.parse_calls('{"name": "rm_rf", "arguments": {}}', TOOLS).calls == []


def test_plain_text_and_json_that_is_not_a_call_stay_text():
    r = t.parse_calls("The answer is 42.", TOOLS)
    assert (r.text, r.calls, r.malformed) == ("The answer is 42.", [], False)
    assert t.parse_calls('{"result": 1}', TOOLS).calls == []


def test_history_rendering():
    assert t.render_call("bash", '{"command": "ls"}') == '<tool_call>{"name": "bash", "arguments": {"command": "ls"}}</tool_call>'
    assert t.render_call("bash", "not json") == '<tool_call>{"name": "bash", "arguments": "not json"}</tool_call>'
    assert t.render_call("x", None) == '<tool_call>{"name": "x", "arguments": {}}</tool_call>'
    assert t.render_result("out", "bash") == '<tool_result name="bash">\nout\n</tool_result>'
    # what the model is shown for an earlier call parses back into the same call
    again = t.parse_calls(t.render_call("bash", {"command": "ls"}), TOOLS)
    assert json.loads(json.dumps(again.calls[0]["arguments"])) == {"command": "ls"}
