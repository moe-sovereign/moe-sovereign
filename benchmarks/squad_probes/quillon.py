"""Reference interpreter for "Quillon", an invented language used to score the squad KB benchmark.

Quillon exists only in the knowledge base (see seed_kb_task.py), so a model can write a working program only
by using the retrieved rules. The interpreter runs the program found in an answer and returns its output, which
the benchmark compares with the expected lines. Integers and strings only, no I/O besides ``shout``.

Grammar (every statement ends with "!", blocks sit between "<<" and ">>", "~~" starts a comment):
  bind NAME <- expr!          rebind NAME <- expr!        shout(expr)!
  cycle NAME from expr until expr << stmt* >>          (from inclusive, until exclusive)
  when expr << stmt* >> [otherwise << stmt* >>]
  craft NAME(a, b) => expr!   (the expression is the return value)
  expr: comparison (is, differs, below, above) over arithmetic (+ -) over (* divvy remn), "&" joins text
"""

from __future__ import annotations

import re
from typing import Any

_TOKEN = re.compile(
    r'\s*(?:(~~[^\n]*)|(\d+)|("(?:[^"\\]|\\.)*")|(<-|=>|<<|>>|[()!,+\-*&])|([A-Za-z_][A-Za-z_0-9]*))'
)
_KEYWORDS = {"bind", "rebind", "shout", "cycle", "from", "until", "when", "otherwise", "craft"}
_COMPARE = {"is", "differs", "below", "above"}
MAX_STEPS = 20000


class QuillonError(Exception):
    pass


def _tokenize(source: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    source = source.rstrip()
    while pos < len(source):
        match = _TOKEN.match(source, pos)
        if not match or match.end() == pos:
            raise QuillonError(f"unexpected character at {pos}: {source[pos:pos + 12]!r}")
        pos = match.end()
        comment, number, string, symbol, word = match.groups()
        if comment:
            continue
        if number:
            tokens.append(("num", number))
        elif string:
            tokens.append(("str", bytes(string[1:-1], "utf-8").decode("unicode_escape")))
        elif symbol:
            tokens.append(("sym", symbol))
        else:
            tokens.append(("kw" if word in _KEYWORDS or word in _COMPARE or word in {"divvy", "remn"} else "id", word))
    return tokens


class _Machine:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.t = tokens
        self.i = 0
        self.out: list[str] = []
        self.steps = 0
        self.functions: dict[str, tuple[list[str], int]] = {}

    # -- token helpers -------------------------------------------------
    def peek(self) -> tuple[str, str]:
        return self.t[self.i] if self.i < len(self.t) else ("eof", "")

    def take(self, kind: str | None = None, value: str | None = None) -> str:
        tok = self.peek()
        if (kind and tok[0] != kind) or (value is not None and tok[1] != value):
            raise QuillonError(f"expected {value or kind} but found {tok[1]!r}")
        self.i += 1
        return tok[1]

    def tick(self) -> None:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise QuillonError("step limit exceeded")

    # -- statements ----------------------------------------------------
    def run(self) -> list[str]:
        scope: dict[str, Any] = {}
        while self.peek()[0] != "eof":
            self.statement(scope, execute=True)
        return self.out

    def block(self, scope: dict[str, Any], execute: bool) -> None:
        self.take("sym", "<<")
        while self.peek() != ("sym", ">>"):
            if self.peek()[0] == "eof":
                raise QuillonError("unterminated block")
            self.statement(scope, execute)
        self.take("sym", ">>")

    def statement(self, scope: dict[str, Any], execute: bool) -> None:
        self.tick()
        kind, word = self.peek()
        if word in ("bind", "rebind") and kind == "kw":
            self.i += 1
            name = self.take("id")
            self.take("sym", "<-")
            value = self.expr(scope, execute)
            self.take("sym", "!")
            if execute:
                if word == "rebind" and name not in scope:
                    raise QuillonError(f"rebind of unknown name {name}")
                scope[name] = value
        elif word == "shout" and kind == "kw":
            self.i += 1
            self.take("sym", "(")
            value = self.expr(scope, execute)
            self.take("sym", ")")
            self.take("sym", "!")
            if execute:
                self.out.append(str(value))
        elif word == "craft" and kind == "kw":
            self.i += 1
            name = self.take("id")
            self.take("sym", "(")
            params: list[str] = []
            while self.peek() != ("sym", ")"):
                params.append(self.take("id"))
                if self.peek() == ("sym", ","):
                    self.i += 1
            self.take("sym", ")")
            self.take("sym", "=>")
            self.functions[name] = (params, self.i)
            self.expr({}, execute=False)  # skip the body, it runs on call
            self.take("sym", "!")
        elif word == "cycle" and kind == "kw":
            self.i += 1
            name = self.take("id")
            self.take("kw", "from")
            start = self.expr(scope, execute)
            self.take("kw", "until")
            stop = self.expr(scope, execute)
            body = self.i
            if not execute:
                self.block(scope, False)
                return
            for number in range(int(start), int(stop)):
                self.tick()
                scope[name] = number
                self.i = body
                self.block(scope, True)
            if int(start) >= int(stop):
                self.i = body
                self.block(scope, False)
        elif word == "when" and kind == "kw":
            self.i += 1
            cond = self.expr(scope, execute)
            take_first = bool(cond) and execute
            self.block(scope, take_first)
            if self.peek() == ("kw", "otherwise"):
                self.i += 1
                self.block(scope, execute and not bool(cond))
        else:
            raise QuillonError(f"unknown statement start {word!r}")

    # -- expressions ---------------------------------------------------
    def expr(self, scope: dict[str, Any], execute: bool) -> Any:
        left = self.arith(scope, execute)
        if self.peek()[0] == "kw" and self.peek()[1] in _COMPARE:
            op = self.take()
            right = self.arith(scope, execute)
            if not execute:
                return 0
            return int({"is": left == right, "differs": left != right, "below": left < right, "above": left > right}[op])
        return left

    def arith(self, scope: dict[str, Any], execute: bool) -> Any:
        value = self.term(scope, execute)
        while self.peek() in (("sym", "+"), ("sym", "-"), ("sym", "&")):
            op = self.take()
            right = self.term(scope, execute)
            if not execute:
                continue
            if op == "&":
                value = f"{value}{right}"
            elif op == "+":
                value = value + right
            else:
                value = value - right
        return value

    def term(self, scope: dict[str, Any], execute: bool) -> Any:
        value = self.factor(scope, execute)
        while self.peek() in (("sym", "*"), ("kw", "divvy"), ("kw", "remn")):
            op = self.take()
            right = self.factor(scope, execute)
            if not execute:
                continue
            if op == "*":
                value = value * right
            elif right == 0:
                raise QuillonError("division by zero")
            elif op == "divvy":
                value = value // right
            else:
                value = value % right
        return value

    def factor(self, scope: dict[str, Any], execute: bool) -> Any:
        kind, word = self.peek()
        if kind == "num":
            self.i += 1
            return int(word)
        if kind == "str":
            self.i += 1
            return word
        if kind == "sym" and word == "(":
            self.i += 1
            value = self.expr(scope, execute)
            self.take("sym", ")")
            return value
        if kind == "id":
            self.i += 1
            if self.peek() == ("sym", "("):
                self.i += 1
                args: list[Any] = []
                while self.peek() != ("sym", ")"):
                    args.append(self.expr(scope, execute))
                    if self.peek() == ("sym", ","):
                        self.i += 1
                self.take("sym", ")")
                return self.call(word, args) if execute else 0
            if not execute:
                return 0
            if word not in scope:
                raise QuillonError(f"unknown name {word}")
            return scope[word]
        raise QuillonError(f"unexpected {word!r} in expression")

    def call(self, name: str, args: list[Any]) -> Any:
        if name not in self.functions:
            raise QuillonError(f"unknown function {name}")
        params, body = self.functions[name]
        if len(params) != len(args):
            raise QuillonError(f"{name} expects {len(params)} arguments")
        self.tick()
        saved = self.i
        self.i = body
        value = self.expr(dict(zip(params, args)), True)
        self.i = saved
        return value


def run(program: str) -> list[str]:
    """Execute a Quillon program and return the lines it printed; raises QuillonError on any violation."""
    return _Machine(_tokenize(program)).run()


_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)


def extract_program(answer: str) -> str:
    """The longest fenced code block of an answer, else the whole text."""
    blocks = _FENCE.findall(answer or "")
    return max(blocks, key=len) if blocks else (answer or "")


def check(answer: str, expected: list[str]) -> dict[str, Any]:
    """Run the program in ``answer`` and compare its printed lines with ``expected``."""
    try:
        output = run(extract_program(answer))
    except (QuillonError, ValueError, TypeError, RecursionError) as exc:
        return {"ok": False, "output": [], "error": str(exc)[:200]}
    return {"ok": output == expected, "output": output, "error": "" if output == expected else "output differs"}
