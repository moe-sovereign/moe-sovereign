"""The admin backup must write pg_dump output to disk, not into memory."""
import ast
import os
import stat
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent / "admin_ui" / "app.py"


def _load():
    node = next(n for n in ast.parse(APP.read_text()).body
                if isinstance(n, ast.FunctionDef) and n.name == "_pg_dump_to_file")
    scope = {"Path": Path}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(APP), "exec"), scope)
    return scope["_pg_dump_to_file"]


def _fake_pg_dump(tmp_path, monkeypatch, body):
    tool = tmp_path / "pg_dump"
    tool.write_text("#!/bin/sh\nfor a in \"$@\"; do case $a in --file=*) out=${a#--file=};; esac; done\n" + body)
    tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def test_dump_is_written_by_pg_dump_itself(tmp_path, monkeypatch):
    _fake_pg_dump(tmp_path, monkeypatch, 'printf data > "$out"\n')
    archive = tmp_path / "db.dump"
    assert _load()("postgresql://x", archive, 30) == 4
    assert archive.read_text() == "data"


def test_failed_dump_leaves_no_file(tmp_path, monkeypatch):
    _fake_pg_dump(tmp_path, monkeypatch, 'printf half > "$out"\necho broken >&2\nexit 1\n')
    archive = tmp_path / "db.dump"
    with pytest.raises(RuntimeError, match="broken"):
        _load()("postgresql://x", archive, 30)
    assert not archive.exists() and not list(tmp_path.glob("*.partial")) and not list(tmp_path.glob(".*"))
