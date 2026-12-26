#!/usr/bin/env bash
# Log one agent CLI in inside the harness-bridge container (interactive, once per CLI).
# Usage: scripts/harness-login.sh claude|codex|grok|agy|status|shell
# The login flow is the CLI's own; the bridge never sees credentials. On a headless host the CLIs print a URL
# (and for some a one-time code) to open in a browser on another machine.
set -euo pipefail
cd "$(dirname "$0")/.."
COMPOSE=(docker compose --profile harness)
run() { "${COMPOSE[@]}" exec -it harness-bridge "$@"; }
case "${1:-}" in
  claude) run claude auth login ;;
  codex)  run codex login --device-auth ;;
  grok)   run grok login ;;
  agy)    run agy ;;          # first start prints the authorization URL and code
  status) "${COMPOSE[@]}" exec -T harness-bridge python -c \
            "import json,harnesses;print(json.dumps(harnesses.status(),indent=2))" ;;
  shell)  run bash ;;
  *) echo "usage: $0 claude|codex|grok|agy|status|shell" >&2; exit 2 ;;
esac
