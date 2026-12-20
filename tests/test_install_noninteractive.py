"""install.sh unattended behaviour.

Regression: without a TTY the admin password prompt looped forever, and an
ADMIN_PASSWORD given in the environment was reset before it was read. On a fresh
install the explicit --profile flags also carried only neo4j/caddy/authentik, so
compose ignored COMPOSE_PROFILES from .env and never started the monitoring stack.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

INSTALL = Path(__file__).parents[1] / "install.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


def _prompt_password_src() -> str:
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index("prompt_password() {")
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def _run(script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=15,  # the old loop never returned
        env={"PATH": "/usr/bin:/bin", **(env or {})},
    )


def _pw(preset: str, existing: str, tty: str = "0") -> subprocess.CompletedProcess:
    script = (
        "set -euo pipefail\n"
        f'HAS_TTY={tty}\n_ADMIN_PASSWORD_PRESET="{preset}"\nADMIN_PASSWORD=""\n'
        + _prompt_password_src()
        + f'prompt_password ADMIN_PASSWORD "{existing}"\nprintf "RESULT=%s" "$ADMIN_PASSWORD"\n'
    )
    return _run(script)


def test_preset_password_is_used_without_a_terminal():
    r = _pw("s3cret-preset-pw", "")
    assert r.returncode == 0, r.stderr
    assert r.stdout.endswith("RESULT=s3cret-preset-pw")


def test_preset_password_wins_over_existing():
    r = _pw("new-password-123", "old-password-456")
    assert r.stdout.endswith("RESULT=new-password-123")


def test_short_preset_password_is_rejected():
    r = _pw("short", "")
    assert r.returncode == 1
    assert "at least 10" in r.stderr


def test_no_terminal_keeps_existing_password_on_update():
    r = _pw("", "existing-password-1")
    assert r.returncode == 0, r.stderr
    assert r.stdout.endswith("RESULT=existing-password-1")


def test_no_terminal_fresh_install_fails_fast_instead_of_looping():
    r = _pw("", "")
    assert r.returncode == 1
    assert "ADMIN_PASSWORD" in r.stderr


def test_environment_values_are_captured_before_the_reset():
    text = INSTALL.read_text(encoding="utf-8")
    capture = text.index('_ADMIN_PASSWORD_PRESET="${ADMIN_PASSWORD:-}"')
    reset = text.index('\nADMIN_PASSWORD=""\n', capture)
    assert capture < reset
    assert '"${_ADMIN_USER_PRESET:-${EXISTING_ADMIN_USER:-admin}}"' in text


def test_profile_flags_come_from_env_file(tmp_path):
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index("_PROFILE_ARGS=()")
    end = text.index("\n# Docker Compose >= v2.37", start)
    env = tmp_path / ".env"
    env.write_text('X=1\nCOMPOSE_PROFILES=neo4j,monitoring,ollama\n')
    r = _run(
        f'set -euo pipefail\nMOE_ENV_FILE="{env}"\n{text[start:end]}\n'
        'printf "%s " "${_PROFILE_ARGS[@]}"\n'
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == [
        "--profile", "neo4j", "--profile", "monitoring", "--profile", "ollama",
    ]


def test_empty_profile_list_gives_no_flags(tmp_path):
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index("_PROFILE_ARGS=()")
    end = text.index("\n# Docker Compose >= v2.37", start)
    env = tmp_path / ".env"
    env.write_text("COMPOSE_PROFILES=\n")
    r = _run(
        f'set -euo pipefail\nMOE_ENV_FILE="{env}"\n{text[start:end]}\n'
        'echo "n=${#_PROFILE_ARGS[@]}"\n'
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "n=0"
