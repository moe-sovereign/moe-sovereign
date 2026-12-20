# Prebuilt container images

Status: **current** (workflow `build-images`, added 2026-12-20). Not yet verified on a fresh host: the first run on
`main` creates the packages.

A fresh install compiles every service locally, which takes a long time and breaks whenever a dependency moves. The
workflow `.github/workflows/build-images.yml` builds the images once in CI and publishes them to the GitHub Container
Registry, so a host only pulls them.

## Images

| Image (`ghcr.io/moe-sovereign/…`) | Dockerfile | Compose services |
|---|---|---|
| `moe-orchestrator` | `Dockerfile` | `langgraph-app`, `moe-maintenance` |
| `moe-admin` | `admin_ui/Dockerfile` | `moe-admin` |
| `moe-mcp-precision` | `mcp_server/Dockerfile` | `mcp-precision` |
| `moe-mcp-knowledge` | `mcp_knowledge/Dockerfile` | `mcp-knowledge` |

Platform: `linux/amd64` only. Not built here: `moe-embed` (its base image `ollama/ollama:latest` is not pinned), the
Rust sandboxes, the docs sync image and the verifier; they still build locally.

## Tags

- `latest`: the current `main`.
- `sha-<short>`: one specific commit. Use it for reproducible installs and rollbacks.
- `<version>` and `<major>.<minor>`: for `v*` release tags.

## Use

```bash
MOE_PREBUILT_IMAGES=1 ./install.sh                 # latest
MOE_PREBUILT_IMAGES=1 MOE_IMAGE_TAG=sha-abc1234 ./install.sh   # pinned
```

Or by hand:

```bash
docker compose -f docker-compose.yml -f docker-compose.prebuilt.yml pull
docker compose -f docker-compose.yml -f docker-compose.prebuilt.yml up -d
```

`MOE_IMAGE_REGISTRY` (default `ghcr.io/moe-sovereign`) selects another registry or a fork. The `build:` sections stay in
the base file: if a pull fails, `up` builds that service locally. The installer switch needs Docker; with Podman it
builds locally and says so.

## Limits

- The packages must be public for an anonymous pull. A new GHCR package starts private; an owner of the organisation
  sets it to public once under *Package settings*. Until then the pull fails and the install falls back to a local build.
- The images contain code and dependencies, no configuration or secrets. `.env` stays on the host.
- A pull request builds the images but does not push them, so a broken dependency set fails in review.
- `mcp` is held at 1.x on purpose: the servers use `mcp.server.fastmcp`, which `mcp` 2.x removed. The build imports it,
  so an accidental 2.x bump fails the build.
