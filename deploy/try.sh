#!/bin/sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
COMPOSE_FILE="$SCRIPT_DIR/docker-compose.yml"; NO_UP=0; TARGET=""
for arg in "$@"; do
  case "$arg" in
    --no-up) NO_UP=1 ;;
    --help|-h) printf 'Usage: %s [--no-up] [repo-path]\n' "$0"; exit 0 ;;
    -*) printf 'Unknown option: %s\n' "$arg" >&2; exit 2 ;;
    *) [ -z "$TARGET" ] || { printf 'Too many arguments\n' >&2; exit 2; }; TARGET="$arg" ;;
  esac
done
TARGET="${TARGET:-.}"; [ -d "$TARGET" ] || { printf 'Not a directory: %s\n' "$TARGET" >&2; exit 1; }
TARGET=$(CDPATH= cd -- "$TARGET" && pwd)
[ -f "$COMPOSE_FILE" ] || { printf 'Missing compose file: %s\n' "$COMPOSE_FILE" >&2; exit 1; }
RELEASE_TAG="${RELEASE_TAG:-latest}"; ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/.env.try}"
BASE_WORKER="ghcr.io/curie-eng/tiny-factory-worker:$RELEASE_TAG"
IMAGE="${IMAGE:-ghcr.io/curie-eng/tiny-factory-engine:$RELEASE_TAG}"
if [ -z "${TF_REPO:-}" ]; then
  url=$(git -C "$TARGET" remote get-url origin 2>/dev/null || true)
  TF_REPO=$(printf '%s' "$url" | sed -E 's#^(https?://[^/]+/|ssh://[^@]+@[^/]+/|git@[^:]+:)##; s#\.git$##; s#/$##')
fi
case "$TF_REPO" in
  *[!A-Za-z0-9._/-]*|""|*/*/*|/*|*/) printf 'Invalid TF_REPO: %s\n' "$TF_REPO" >&2; exit 1 ;;
  */*) ;; *) printf 'Invalid TF_REPO (expected owner/repo): %s\n' "$TF_REPO" >&2; exit 1 ;;
esac
slug=$(printf '%s' "${TF_REPO##*/}" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | sed 's/^-*//; s/-*$//')
TF_ADMIN_USER="${TF_ADMIN_USER:-admin}"; TF_ALLOWED_LOGINS="${TF_ALLOWED_LOGINS:-$TF_ADMIN_USER}"
TF_ADMIN_PASSWORD="${TF_ADMIN_PASSWORD:-$(openssl rand -hex 16)}"
TF_WORKER_SECRET="${TF_WORKER_SECRET:-$(openssl rand -hex 32)}"
DOCKER_GID="${DOCKER_GID:-}"
[ -n "$DOCKER_GID" ] || [ ! -S /var/run/docker.sock ] || DOCKER_GID=$(stat -c %g /var/run/docker.sock 2>/dev/null || true)
AGENT_IMAGE="$BASE_WORKER"; ctx=""
trap '[ -z "$ctx" ] || rm -rf -- "$ctx"' EXIT INT TERM
copy_opt() { [ ! -f "$TARGET/$1" ] || cp -- "$TARGET/$1" "$ctx/"; }
apt='apt-get update && apt-get install -y --no-install-recommends'
build_df() {
  printf 'FROM %s\nUSER root\n' "$BASE_WORKER"
  if [ -f "$TARGET/go.mod" ]; then
    copy_opt go.mod; copy_opt go.sum
    printf 'ARG GO_VERSION=1.24.6\nCOPY go.mod go.sum* /tmp/d/\n'
    printf 'ENV GOPATH=/home/agent/go GOMODCACHE=/home/agent/go/pkg/mod GOCACHE=/home/agent/.cache/go-build PATH=/usr/local/go/bin:$PATH\n'
    printf 'RUN %s build-essential && rm -rf /var/lib/apt/lists/* && a=$(uname -m | sed '\''s/x86_64/amd64/;s/aarch64/arm64/'\'') && ' "$apt"
    printf 'curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-${a}.tar.gz" | tar -C /usr/local -xzf - && '
    printf 'mkdir -p "$GOMODCACHE" "$GOCACHE" && cd /tmp/d && go mod download && chown -R agent:agent /home/agent/go /home/agent/.cache && rm -rf /tmp/d\n'
  elif [ -f "$TARGET/Cargo.toml" ]; then
    copy_opt Cargo.toml; copy_opt Cargo.lock; cf="cargo fetch"; [ -f "$TARGET/Cargo.lock" ] && cf="cargo fetch --locked"
    printf 'ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo PATH=/usr/local/cargo/bin:$PATH\nCOPY Cargo.toml Cargo.lock* /tmp/d/\n'
    printf 'RUN %s build-essential && rm -rf /var/lib/apt/lists/* && curl --proto =https --tlsv1.2 -sSf https://sh.rustup.rs | ' "$apt"
    printf 'sh -s -- -y --no-modify-path --profile minimal && cd /tmp/d && %s && chown -R agent:agent "$RUSTUP_HOME" "$CARGO_HOME" && rm -rf /tmp/d\n' "$cf"
  elif [ -f "$TARGET/package.json" ]; then
    copy_opt package.json; copy_opt package-lock.json
    nc="npm install --ignore-scripts"; [ -f "$TARGET/package-lock.json" ] && nc="npm ci --ignore-scripts"
    printf 'ENV npm_config_cache=/home/agent/.npm\nCOPY package.json package-lock.json* /tmp/d/\n'
    printf 'RUN mkdir -p "$npm_config_cache" && cd /tmp/d && %s && chown -R agent:agent "$npm_config_cache" && rm -rf /tmp/d\n' "$nc"
  else
    if [ -f "$TARGET/requirements.txt" ]; then f=requirements.txt; pa="-r /tmp/d/$f"; else f=pyproject.toml; pa="/tmp/d"; fi
    copy_opt "$f"; printf 'COPY %s /tmp/d/\nRUN %s python3-pip python3-venv && rm -rf /var/lib/apt/lists/* && ' "$f" "$apt"
    printf 'python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir %s && chmod -R a+rX /opt/venv && rm -rf /tmp/d\n' "$pa"
    printf 'ENV PATH=/opt/venv/bin:$PATH\n'
  fi
  printf 'USER agent\nENTRYPOINT ["python3", "/app/factory/worker.py"]\n'
}
for m in go.mod Cargo.toml package.json requirements.txt pyproject.toml; do [ -f "$TARGET/$m" ] && { ctx=$(mktemp -d); build_df > "$ctx/Dockerfile"; break; }; done
if [ -n "$ctx" ]; then AGENT_IMAGE="tiny-factory-worker-${slug:-repo}:local"; docker build -t "$AGENT_IMAGE" "$ctx"; fi
umask 077
printf '%s=%s\n' TF_REPO "$TF_REPO" TF_ADMIN_USER "$TF_ADMIN_USER" TF_ADMIN_PASSWORD "$TF_ADMIN_PASSWORD" \
  TF_ALLOWED_LOGINS "$TF_ALLOWED_LOGINS" TF_WORKER_SECRET "$TF_WORKER_SECRET" \
  IMAGE "$IMAGE" AGENT_IMAGE "$AGENT_IMAGE" DOCKER_GID "$DOCKER_GID" > "$ENV_FILE"
chmod 600 "$ENV_FILE"
[ "$NO_UP" -eq 1 ] || docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d
printf 'Open http://localhost:8080 as %s (env written to %s; credentials not printed).\n' "$TF_ADMIN_USER" "$ENV_FILE"
