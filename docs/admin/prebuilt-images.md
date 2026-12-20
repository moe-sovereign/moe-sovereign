# Prebuilt container images

Status: **current** (workflow `build-images`). `install.sh` installs and updates from these images by default; it no
longer compiles anything. Not yet verified on a fresh host.

Compiling every service on each host takes a long time and breaks whenever a dependency moves. The
workflow `.github/workflows/build-images.yml` builds the images once in CI and publishes them to the GitHub Container
Registry, so a host only pulls them.

## Images

| Image (`ghcr.io/moe-sovereign/…`) | Dockerfile | Compose services |
|---|---|---|
| `moe-orchestrator` | `Dockerfile` | `langgraph-app`, `moe-maintenance` |
| `moe-admin` | `admin_ui/Dockerfile` | `moe-admin` |
| `moe-mcp-precision` | `mcp_server/Dockerfile` | `mcp-precision` |
| `moe-mcp-knowledge` | `mcp_knowledge/Dockerfile` | `mcp-knowledge` |
| `moe-embed` | `services/moe-embed/Dockerfile` | `moe-embed` |
| `moe-docs-sync` | `docker/Dockerfile.sync` | `moe-docs-sync` |
| `moe-verifier` | `Dockerfile.verifier` | `moe-verifier` (profile `verifier`) |
| `moe-rust-compile-sandbox` | `services/rust_compile_sandbox/Dockerfile` | `rust-compile-sandbox` |
| `moe-rust-loom-sandbox` | `services/rust_loom_sandbox/Dockerfile` | `rust-loom-sandbox` |

Platform: `linux/amd64` only. `moe-embed` is built on `ollama/ollama:latest`, which is not pinned, so two builds of the
same commit can differ; pin it by tag or digest when reproducibility matters.

## Tags

- `latest`: the current `main`.
- `sha-<short>`: one specific commit. Use it for reproducible installs and rollbacks.
- `<version>` and `<major>.<minor>`: for `v*` release tags.

## Use

```bash
./install.sh                                  # install or update with the latest images
MOE_IMAGE_TAG=0.9.0 ./install.sh              # pinned release
MOE_IMAGE_TAG=sha-abc1234 ./install.sh        # pinned commit
MOE_LOCAL_BUILD=1 ./install.sh                # developers only: compile locally instead
```

If the pull fails the installer stops with an error and changes nothing; it does not fall back to a local build.

Or by hand:

```bash
docker compose -f docker-compose.yml -f docker-compose.prebuilt.yml pull
docker compose -f docker-compose.yml -f docker-compose.prebuilt.yml up -d
```

`MOE_IMAGE_REGISTRY` (default `ghcr.io/moe-sovereign`) selects another registry or a fork. The `build:` sections stay in
the base file for `MOE_LOCAL_BUILD=1`. The installer sets `COMPOSE_FILE`; this is verified for Docker. With Podman the
same overlay is passed but has not been tested.

## Limits

- The packages must be public for an anonymous pull. A new GHCR package starts private; an owner of the organisation
  sets it to public once under *Package settings*. Until then the pull fails and the install stops; `docker login ghcr.io` with a token that has `read:packages` is the workaround.
- The images contain code and dependencies, no configuration or secrets. `.env` stays on the host.
- A pull request builds the images but does not push them, so a broken dependency set fails in review.
- `mcp` is held at 1.x on purpose: the servers use `mcp.server.fastmcp`, which `mcp` 2.x removed. The build imports it,
  so an accidental 2.x bump fails the build.
