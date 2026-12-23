# Harness bridge: the official, unmodified agent CLIs (Claude Code, Codex, Grok Build, Antigravity, Copilot, OpenCode)
# behind a small MCP HTTP server, so MoE Sovereign can offer subscription models as model@mcp-<server>.
# The image contains no credentials. Log in once per CLI inside the running container (scripts/harness-login.sh);
# the logins live in the harness-home volume.
#
# Build:  docker compose --profile harness build harness-bridge
# CLI versions are pinned to what was verified; override with --build-arg to update.

FROM node:22-bookworm-slim AS node-cli
ARG CLAUDE_VERSION=2.1.356
ARG CODEX_VERSION=0.179.0
ARG COPILOT_VERSION=1.0.129
RUN npm install -g --prefix /opt/cli --no-fund --no-audit \
        @anthropic-ai/claude-code@${CLAUDE_VERSION} @openai/codex@${CODEX_VERSION} @github/copilot@${COPILOT_VERSION}

FROM python:3.13-slim-bookworm
ARG GROK_VERSION=1.0.116
ARG AGY_VERSION=1.6.2
ARG OPENCODE_VERSION=2.6.6
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    HARNESS_HOME=/home/harness \
    HARNESS_WORKSPACE=/workspace \
    HARNESS_CLI_BIN=/opt/cli/bin \
    HARNESS_MCP_HOST=0.0.0.0 \
    HARNESS_MCP_PORT=8792

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git ripgrep tini \
 && rm -rf /var/lib/apt/lists/*

# Node runtime and the two npm-distributed CLIs.
COPY --from=node-cli /usr/local/bin/node /usr/local/bin/node
COPY --from=node-cli /opt/cli /opt/cli

# Grok Build and Antigravity ship their own installers (no npm package). Both verify what they download.
RUN useradd --create-home --home-dir /home/harness --uid 10001 --shell /bin/bash harness \
 && mkdir -p /opt/cli/bin /workspace && chown harness:harness /workspace

# The Grok installer stores the binary under the installing user's home and only links to it. The link target
# would be unreadable for the unprivileged user, so the real file is copied to /opt/cli/bin and the root home removed.
RUN curl -fsSL https://x.ai/cli/install.sh | GROK_BIN_DIR=/opt/cli/bin bash -s -- "${GROK_VERSION}" \
 && real="$(readlink -f /opt/cli/bin/grok)" \
 && rm -f /opt/cli/bin/grok /opt/cli/bin/agent /opt/cli/bin/gork \
 && install -m 755 "$real" /opt/cli/bin/grok \
 && rm -rf /root/.grok /root/.local

RUN curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /opt/cli/bin \
 && chmod -R a+rX /opt/cli

# OpenCode v2 installs to ~/.opencode/bin of the installing user; the real binary is copied to /opt/cli/bin.
RUN curl -fsSL https://opencode.ai/v2/install | bash -s -- --version "${OPENCODE_VERSION}" --no-modify-path \
 && install -m 755 /root/.opencode/bin/opencode /opt/cli/bin/opencode \
 && rm -rf /root/.opencode /root/.local /root/.cache /root/.config

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY harnesses.py http_server.py ./

USER harness
VOLUME ["/home/harness"]
EXPOSE 8792
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8792/health || exit 1
ENTRYPOINT ["tini", "--"]
CMD ["python", "http_server.py"]
