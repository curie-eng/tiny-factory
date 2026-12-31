# Custom worker images

Worker Jobs run without network access. Every language toolchain and dependency a
repository needs must be baked into the worker image before deployment. Extend
the published base image `ghcr.io/curie-eng/tiny-factory-worker:<tag>` (built by
`deploy/agent/Dockerfile`) instead of rebuilding the worker from scratch.

The worker image builds for `linux/amd64` and `linux/arm64`. Docker sets
`TARGETARCH` automatically (defaulting to `amd64`); unsupported architectures
fail the build with an explicit error instead of falling back.

## Base image contract

The base image provides:

- Debian Bookworm with `bash`, `curl`, `git`, `nodejs`, `npm`, `python3`,
  `python3-pytest` and `ripgrep` at `/usr/bin/rg`.
- `opencode` at `/usr/local/bin/opencode`.
- User `agent` with UID 1000 and home `/home/agent`.
- `ENTRYPOINT ["python3", "/app/factory/worker.py"]`.

Every custom image must:

- Never bake repository source or secrets into the image. Copy only dependency
  manifests and lockfiles from a trusted build context.
- Install build-time packages as `USER root`, then switch back to `USER agent`
  before the final `ENTRYPOINT`.
- Preserve the base `ENTRYPOINT ["python3", "/app/factory/worker.py"]`.
- Keep caches, toolchains and installed dependencies readable (and where needed
  writable) by UID 1000.
- Verify offline readiness with the smoke test below before updating
  `AGENT_IMAGE`.

## Go

```dockerfile
FROM ghcr.io/curie-eng/tiny-factory-worker:<tag>
USER root
ARG GO_VERSION=1.24.6
ARG GOARCH=amd64
ENV GOPATH=/home/agent/go \
    GOMODCACHE=/home/agent/go/pkg/mod \
    GOCACHE=/home/agent/.cache/go-build \
    PATH=/usr/local/go/bin:$PATH
COPY go.mod go.sum /tmp/go-deps/
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-${GOARCH}.tar.gz" \
      | tar -C /usr/local -xzf - \
 && mkdir -p "$GOMODCACHE" "$GOCACHE" \
 && cd /tmp/go-deps && go mod download \
 && chown -R agent:agent /home/agent/go /home/agent/.cache \
 && rm -rf /tmp/go-deps
USER agent
ENTRYPOINT ["python3", "/app/factory/worker.py"]
```

`GO_VERSION` pins an official toolchain matching the repository `go` directive;
override it with `--build-arg GO_VERSION=...` (and `GOARCH=arm64` on ARM hosts)
as needed. Debian Bookworm's `golang-go` package is too old for current
modules. `build-essential` provides `gcc` and `libc6-dev` for `go test -race`.

Offline check example (mount the repository read-only so source is not baked
into the image):

```sh
docker run --rm --network=none --entrypoint "" \
  -v "$PWD:/work:ro" -w /work my-worker:test \
  env GOFLAGS=-mod=readonly go test ./...
```

## Rust

```dockerfile
FROM ghcr.io/curie-eng/tiny-factory-worker:<tag>
USER root
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/* \
 && curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
      | sh -s -- -y --no-modify-path --profile minimal
COPY Cargo.toml Cargo.lock /tmp/cargo-deps/
RUN cd /tmp/cargo-deps && cargo fetch --locked \
 && chown -R agent:agent "$RUSTUP_HOME" "$CARGO_HOME" \
 && rm -rf /tmp/cargo-deps
USER agent
ENTRYPOINT ["python3", "/app/factory/worker.py"]
```

Offline check example: `cargo check --offline --locked`.

## Node / TypeScript

The base image includes `nodejs` and `npm`. Pre-populate the npm cache so an
offline `npm ci` can recreate `node_modules` in the job workspace.

```dockerfile
FROM ghcr.io/curie-eng/tiny-factory-worker:<tag>
USER root
ENV npm_config_cache=/home/agent/.npm
COPY package.json package-lock.json /tmp/node-deps/
RUN mkdir -p "$npm_config_cache" \
 && cd /tmp/node-deps && npm ci --ignore-scripts \
 && chown -R agent:agent "$npm_config_cache" \
 && rm -rf /tmp/node-deps
USER agent
ENTRYPOINT ["python3", "/app/factory/worker.py"]
```

Offline check example: `npm ci --offline --ignore-scripts && npm test`.

## Python

The base image includes `python3` and `pytest`. Install project dependencies
into a shared virtual environment readable by UID 1000, following the
`deploy/agent/Dockerfile.self-test` pattern of installing pinned dependencies at
build time.

```dockerfile
FROM ghcr.io/curie-eng/tiny-factory-worker:<tag>
USER root
COPY requirements.txt /tmp/requirements.txt
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-pip python3-venv \
 && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
 && chmod -R a+rX /opt/venv \
 && rm -rf /tmp/requirements.txt
ENV PATH=/opt/venv/bin:$PATH
USER agent
ENTRYPOINT ["python3", "/app/factory/worker.py"]
```

For `pyproject.toml`, `deploy/try.sh` uses one pinned `uv` path for simple
repositories and for `uv` workspaces. The host running `deploy/try.sh` needs
Python 3.11 or newer, because its manifest copier uses the standard library
`tomllib` module to read `pyproject.toml` before the Docker build. It
installs `uv` 0.14.0 verified by SHA-256 digest, copies only
`pyproject.toml`, `uv.lock` when present, and workspace member manifests
into the build context (member paths that escape the repository or the build
context are rejected), picks the minimum compatible Python minor from
`requires-python`, and runs `uv sync` into `/opt/venv` (with `--frozen` when
a lockfile exists). At job runtime a resolver installed in the venv reads
the snapshot `pyproject.toml` and adds the workspace root `src/` when
present, plus each member `src/` directory, or the member directory itself
for flat layouts without `src/`, to `sys.path`, so the run snapshot is
imported instead of a baked copy. The resolver stays silent outside a
workspace, which is how the worker entrypoint runs from `/`. Set
`TF_UV_WORKSPACE_REQUIRED=1` in a check command to make a missing workspace
root fail loudly instead. Offline check example: `python3 -m pytest -q`.

## Automatic images from `deploy/try.sh`

1. A caller-supplied `AGENT_IMAGE` that is set and non-empty is preserved:
   `deploy/try.sh` skips the auto-build and passes the image through to
   `.env.try` and Compose.
2. Without `AGENT_IMAGE`, `deploy/try.sh` builds a local worker image from
   Go, Rust, Node, `requirements.txt`, or `pyproject.toml` manifests
   (including `uv` workspaces). Only dependency manifests are copied into
   the build context, never source files or secrets.
3. When no supported manifest matches and `AGENT_IMAGE` is unset,
   `deploy/try.sh` exits nonzero before Compose starts and prints the
   command to retry with a custom image, for example
   `AGENT_IMAGE=<image> deploy/try.sh <repo>`. Build and verify a custom
   image with the recipes above, then rerun with `AGENT_IMAGE` set.

## Layer onto an existing CI or dev image

If your repository already has a Linux Docker image with its toolchain and
cached dependencies (for example a Node 22, Go, Rust, or Python CI image), you
can turn it into a Tiny Factory worker by copying `opencode` and `worker.py`
from the published worker image:

```dockerfile
FROM ghcr.io/curie-eng/tiny-factory-worker:<tag> AS tf-worker
FROM your-existing-ci-image:tag
USER root
ENV OPENCODE_DISABLE_AUTOUPDATE=1 \
    OPENCODE_DISABLE_MODELS_FETCH=1 \
    OPENCODE_DISABLE_FREE_MODELS=1 \
    OPENCODE_RIPGREP_PATH=/usr/bin/rg
RUN command -v python3 >/dev/null && command -v git >/dev/null \
 && (command -v rg >/dev/null || (apt-get update && apt-get install -y --no-install-recommends ripgrep && rm -rf /var/lib/apt/lists/*)) \
 && (id -u 1000 >/dev/null 2>&1 || useradd --create-home --uid 1000 agent) \
 && mkdir -p /app/factory /usr/local/share/opencode-config /work \
 && chown -R 1000:1000 /work
COPY --from=tf-worker /usr/local/bin/opencode /usr/local/bin/opencode
COPY --from=tf-worker /app/factory/worker.py /app/factory/worker.py
USER 1000:1000
ENTRYPOINT ["python3", "/app/factory/worker.py"]
```

Ensure the UID 1000 user owns or can read your preinstalled toolchains and
dependency caches, and that `$HOME/.config/opencode` is writable by UID 1000.

## Verify offline readiness

Build the custom image from a directory containing only the Dockerfile and
dependency manifests or lockfiles, then run the offline contract check with
`--entrypoint ""` (otherwise Docker runs `/app/factory/worker.py` instead of
the check command):

```sh
docker build -t my-worker:test . \
 && docker run --rm --network=none --entrypoint "" my-worker:test \
      sh -eu -c 'test "$(id -u)" -eq 1000 && test -x /usr/local/bin/opencode && command -v rg >/dev/null && test -f /app/factory/worker.py && python3 --version && git --version && echo "offline worker contract ok"'
```

Confirm your language toolchain and dependency check also pass with
`--network=none --entrypoint ""`, mounting the repository read-only as in the
Go example (`-v "$PWD:/work:ro" -w /work`) so no source is baked into the image.
Use the equivalent check for your language, for example `go test ./...`,
`cargo check --offline --locked`, `npm ci --offline --ignore-scripts && npm test`,
or `python3 -m pytest -q`.

## Update `AGENT_IMAGE`

Push the verified image with an immutable tag or digest, then set `AGENT_IMAGE`
to that reference and rerun `deploy/ship.sh`. `AGENT_IMAGE` selects the worker
image deployment-wide for every new job. Keep the previous image pullable until
in-flight jobs and replacement attempts finish.

## Rebuild on lockfile changes

Keep this workflow in the repository that owns the custom image (for example
`.github/workflows/worker-image.yml`). It rebuilds and publishes to GHCR when
the worker Dockerfile or dependency lockfiles change.

```yaml
name: Worker image
on:
  push:
    branches: [main]
    paths:
      - worker/Dockerfile
      - go.mod
      - go.sum
      - Cargo.toml
      - Cargo.lock
      - package.json
      - package-lock.json
      - requirements.txt
      - pyproject.toml
  workflow_dispatch:
permissions:
  contents: read
  packages: write
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v4
      - uses: docker/login-action@v3
        with:
          registry: ghcr.io
          username: ${{ github.actor }}
          password: ${{ secrets.GITHUB_TOKEN }}
      - uses: docker/build-push-action@v6
        with:
          context: .
          file: worker/Dockerfile
          push: true
          tags: ghcr.io/${{ github.repository_owner }}/my-worker:${{ github.sha }}
```

Use the published `ghcr.io/curie-eng/tiny-factory-worker:<tag>` as the
`FROM` base in `worker/Dockerfile`.
