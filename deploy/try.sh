#!/bin/sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
shell_quote() {
  printf "'"
  printf '%s' "$1" | sed "s/'/'\\\\''/g"
  printf "'"
}
NO_UP=0
TARGET=""
for arg in "$@"; do
  case "$arg" in
    --no-up) NO_UP=1 ;;
    --help|-h) printf 'Usage: %s [--no-up] [repo-path]\n' "$0"; exit 0 ;;
    -*) printf 'Unknown option: %s\n' "$arg" >&2; exit 2 ;;
    *) [ -z "$TARGET" ] || { printf 'Too many arguments\n' >&2; exit 2; }; TARGET="$arg" ;;
  esac
done
TARGET="${TARGET:-.}"; [ -d "$TARGET" ] || { printf 'Not a directory: %s\n' "$TARGET" >&2; exit 1; }
TARGET=$(CDPATH= cd -- "$TARGET" && pwd) && RELEASE_TAG="${RELEASE_TAG:-latest}"
COMPOSE_FILE=""
STATE_DIR=""
case "$0" in
  */*) [ ! -f "$SCRIPT_DIR/docker-compose.yml" ] || COMPOSE_FILE="$SCRIPT_DIR/docker-compose.yml" ;;
esac
if [ -z "$COMPOSE_FILE" ]; then
  STATE_DIR="${TF_TRY_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/tiny-factory}"
  (umask 077 && mkdir -p -- "$STATE_DIR")
  COMPOSE_FILE="$STATE_DIR/docker-compose.yml"
  REF="$RELEASE_TAG"
  [ "$RELEASE_TAG" != latest ] || REF=main
  url="${TF_TRY_COMPOSE_URL:-https://raw.githubusercontent.com/curie-eng/tiny-factory/${REF}/deploy/docker-compose.yml}"
  tmp=$(mktemp "$STATE_DIR/.compose.XXXXXX")
  if ! curl -fsSL "$url" -o "$tmp" || [ ! -s "$tmp" ]; then
    rm -f -- "$tmp" 2>/dev/null || true
    printf 'Failed to download docker-compose.yml from %s\n' "$url" >&2
    exit 1
  fi
  mv -f -- "$tmp" "$COMPOSE_FILE"
fi
ENV_FILE="${ENV_FILE:-$(dirname -- "$COMPOSE_FILE")/.env.try}"
[ -s "$COMPOSE_FILE" ] || { printf 'Missing compose file: %s\n' "$COMPOSE_FILE" >&2; exit 1; }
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
remote_docker=0
if [ -n "${DOCKER_HOST:-}" ]; then
  case "$DOCKER_HOST" in
    unix://*) ;;
    *)
      remote_docker=1
      printf 'Warning: DOCKER_HOST is set to %s; containers will run on that remote host, not localhost.\n' \
        "$DOCKER_HOST" >&2
      ;;
  esac
fi
DOCKER_GID="${DOCKER_GID:-}"
if [ -z "$DOCKER_GID" ]; then
  DOCKER_GID=$(docker run --rm \
    -v /var/run/docker.sock:/var/run/docker.sock \
    --entrypoint stat "$IMAGE" -c %g /var/run/docker.sock 2>/dev/null || true)
  case "$DOCKER_GID" in
    ''|*[!0-9]*)
      printf '%s' 'Could not determine DOCKER_GID from the Docker socket. ' >&2
      printf '%s' 'Set DOCKER_GID to the socket group, for example: ' >&2
      printf '%s' 'docker run --rm -v /var/run/docker.sock:/var/run/docker.sock ' >&2
      printf '%s\n' '--entrypoint stat <image> -c %g /var/run/docker.sock' >&2
      exit 1 ;;
  esac
fi
AGENT_IMAGE="$BASE_WORKER"; ctx=""
trap '[ -z "$ctx" ] || rm -rf -- "$ctx"' EXIT INT TERM
write_pyproject_parser() {
  cat <<'PY'
import re
import sys

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

with open(sys.argv[1], "rb") as fh:
    data = tomllib.load(fh)

def norm(key):
    return re.sub(r"[-_.]+", "-", key).lower()

def table(val, name):
    if val is None:
        return {}
    if not isinstance(val, dict):
        sys.exit(f"Invalid {name} in pyproject.toml: expected table")
    return {norm(k): v for k, v in val.items()}

proj = table(data.get("project"), "[project]")
opt = table(proj.get("optional-dependencies"), "project.optional-dependencies")
groups = table(data.get("dependency-groups"), "dependency-groups")
name_re = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
raw_name = proj.get("name")
self_name = None
if isinstance(raw_name, str) and name_re.match(raw_name):
    self_name = norm(raw_name)
self_re = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([^\]]*)\])?(.*)$"
)
deps = []
seen_g = set()
seen_o = set()

def add(items, name):
    if items is None:
        return
    if not isinstance(items, list):
        sys.exit(f"Invalid {name} in pyproject.toml: expected list")
    for x in items:
        if isinstance(x, dict) and isinstance(x.get("include-group"), str) and len(x) == 1:
            g = norm(x["include-group"])
            if g not in seen_g:
                seen_g.add(g)
                add(groups.get(g), f"dependency-groups.{g}")
            continue
        if not isinstance(x, str):
            sys.exit(f"Invalid entry in {name}: {x!r}")
        s = x.strip()
        if not s:
            continue
        if "\n" in s or "\r" in s or s.startswith("-") or s.endswith("\\"):
            sys.exit(f"Invalid dependency: {s!r}")
        m = self_name and self_re.match(s)
        if m and norm(m.group(1)) == self_name:
            for e in (m.group(2) or "").split(","):
                k = norm(e.strip())
                if k and k not in seen_o:
                    seen_o.add(k)
                    add(opt.get(k), f"project.optional-dependencies.{k}")
            continue
        deps.append(s)

add(proj.get("dependencies"), "project.dependencies")
for k in ("dev", "test", "tests"):
    if k not in seen_o:
        seen_o.add(k)
        add(opt.get(k), f"project.optional-dependencies.{k}")
for k in ("dev", "test", "tests"):
    if k not in seen_g:
        seen_g.add(k)
        add(groups.get(k), f"dependency-groups.{k}")

with open(sys.argv[2], "w", encoding="utf-8") as out:
    out.writelines(r + "\n" for r in dict.fromkeys(deps))
if len(sys.argv) > 3:
    with open(sys.argv[3], "w", encoding="utf-8") as out:
        if self_name:
            out.write(self_name + "\n")
PY
}
copy_opt() {
  [ ! -f "$TARGET/$1" ] || cp -- "$TARGET/$1" "$ctx/"
}
apt='apt-get update && apt-get install -y --no-install-recommends'
build_df() {
  printf 'FROM %s\nUSER root\n' "$BASE_WORKER"
  if [ -f "$TARGET/go.mod" ]; then
    copy_opt go.mod
    copy_opt go.sum
    printf '%s\n' 'ARG GO_VERSION=1.24.6' 'COPY go.mod go.sum* /tmp/d/' \
      'ENV GOPATH=/home/agent/go GOMODCACHE=/home/agent/go/pkg/mod' \
      'ENV GOCACHE=/home/agent/.cache/go-build PATH=/usr/local/go/bin:$PATH'
    printf 'RUN %s build-essential && rm -rf /var/lib/apt/lists/* && \\\n' "$apt"
    printf '    a=$(uname -m | sed '\''s/x86_64/amd64/;s/aarch64/arm64/'\'') && \\\n'
    printf '    curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-${a}.tar.gz" | \\\n'
    printf '    tar -C /usr/local -xzf - && \\\n'
    printf '    mkdir -p "$GOMODCACHE" "$GOCACHE" && \\\n'
    printf '    cd /tmp/d && go mod download && \\\n'
    printf '    chown -R agent:agent /home/agent/go /home/agent/.cache && \\\n'
    printf '    rm -rf /tmp/d\n'
  elif [ -f "$TARGET/Cargo.toml" ]; then
    copy_opt Cargo.toml
    copy_opt Cargo.lock
    cf="cargo fetch"
    if [ -f "$TARGET/Cargo.lock" ]; then
      cf="cargo fetch --locked"
    fi
    printf '%s\n' \
      'ENV RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo PATH=/usr/local/cargo/bin:$PATH' \
      'COPY Cargo.toml Cargo.lock* /tmp/d/'
    printf 'RUN %s build-essential && rm -rf /var/lib/apt/lists/* && \\\n' "$apt"
    printf '    curl --proto =https --tlsv1.2 -sSf https://sh.rustup.rs | \\\n'
    printf '    sh -s -- -y --no-modify-path --profile minimal && \\\n'
    printf '    cd /tmp/d && %s && \\\n' "$cf"
    printf '    chown -R agent:agent "$RUSTUP_HOME" "$CARGO_HOME" && \\\n'
    printf '    rm -rf /tmp/d\n'
  elif [ -f "$TARGET/package.json" ]; then
    copy_opt package.json
    copy_opt package-lock.json
    nc="npm install --ignore-scripts"
    if [ -f "$TARGET/package-lock.json" ]; then
      nc="npm ci --ignore-scripts"
    fi
    printf '%s\n' 'ENV npm_config_cache=/home/agent/.npm' \
      'COPY package.json package-lock.json* /tmp/d/'
    printf 'RUN mkdir -p "$npm_config_cache" && cd /tmp/d && %s && \\\n' "$nc"
    printf '    chown -R agent:agent "$npm_config_cache" && rm -rf /tmp/d\n'
  else
    if [ -f "$TARGET/requirements.txt" ]; then
      copy_opt requirements.txt
      printf 'COPY requirements.txt /tmp/d/\n'
      printf 'RUN %s python3-pip python3-venv && \\\n' "$apt"
      printf '    rm -rf /var/lib/apt/lists/* && \\\n'
      printf '    python3 -m venv /opt/venv && \\\n'
      printf '    /opt/venv/bin/pip install --no-cache-dir \\\n'
      printf '      -r /tmp/d/requirements.txt && \\\n'
    else
      copy_opt pyproject.toml
      write_pyproject_parser > "$ctx/deps.py"
      printf 'COPY pyproject.toml deps.py /tmp/d/\n'
      printf 'RUN %s python3-pip python3-venv && \\\n' "$apt"
      printf '    rm -rf /var/lib/apt/lists/* && \\\n'
      printf '    python3 /tmp/d/deps.py /tmp/d/pyproject.toml \\\n'
      printf '      /tmp/d/requirements.txt /tmp/d/self_pkg.txt && \\\n'
      printf '    python3 -m venv /opt/venv && \\\n'
      printf '    if [ -s /tmp/d/requirements.txt ]; then \\\n'
      printf '      /opt/venv/bin/pip install --no-cache-dir \\\n'
      printf '        -r /tmp/d/requirements.txt; \\\n'
      printf '    fi && \\\n'
      printf '    if [ -s /tmp/d/self_pkg.txt ]; then \\\n'
      printf '      /opt/venv/bin/pip uninstall -y -r /tmp/d/self_pkg.txt; \\\n'
      printf '    fi && \\\n'
    fi
    printf '    chmod -R a+rX /opt/venv && rm -rf /tmp/d\n'
    printf 'ENV PATH=/opt/venv/bin:$PATH\n'
    if [ -d "$TARGET/src" ]; then
      printf 'ENV PYTHONPATH=src\n'
    fi
  fi
  printf 'USER agent\nENTRYPOINT ["python3", "/app/factory/worker.py"]\n'
}
for m in go.mod Cargo.toml package.json requirements.txt pyproject.toml; do
  if [ -f "$TARGET/$m" ]; then
    ctx=$(mktemp -d)
    build_df > "$ctx/Dockerfile"
    break
  fi
done
if [ -n "$ctx" ]; then
  AGENT_IMAGE="tiny-factory-worker-${slug:-repo}:local"
  docker build -t "$AGENT_IMAGE" "$ctx"
fi
umask 077
printf '%s=%s\n' TF_REPO "$TF_REPO" TF_ADMIN_USER "$TF_ADMIN_USER" \
  TF_ADMIN_PASSWORD "$TF_ADMIN_PASSWORD" TF_ALLOWED_LOGINS "$TF_ALLOWED_LOGINS" \
  TF_WORKER_SECRET "$TF_WORKER_SECRET" IMAGE "$IMAGE" \
  AGENT_IMAGE "$AGENT_IMAGE" DOCKER_GID "$DOCKER_GID" > "$ENV_FILE"
chmod 600 "$ENV_FILE"
if [ "$NO_UP" -ne 1 ]; then
  docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d
fi
if [ "$remote_docker" -eq 1 ]; then
  printf 'Open port 8080 on remote Docker host %s (DOCKER_HOST) as %s ' \
    "$DOCKER_HOST" "$TF_ADMIN_USER"
  printf '(env written to %s; credentials not printed).\n' "$ENV_FILE"
else
  printf 'Open http://localhost:8080 as %s (env written to %s; credentials not printed).\n' \
    "$TF_ADMIN_USER" "$ENV_FILE"
fi
printf 'Next at /admin: configure ticket source, code host, model, labels, your GitHub login under People,\n'
printf 'and add tiny-factory.yaml on the default branch.\n'
printf 'Teardown: docker compose --env-file %s -f %s down -v' \
  "$(shell_quote "$ENV_FILE")" "$(shell_quote "$COMPOSE_FILE")"
if [ -n "$ctx" ]; then
  printf '; docker rmi %s 2>/dev/null || true' "$(shell_quote "$AGENT_IMAGE")"
fi
if [ -n "$STATE_DIR" ]; then
  printf '; rm -f -- %s %s && { rmdir %s 2>/dev/null || true; }\n' \
    "$(shell_quote "$ENV_FILE")" "$(shell_quote "$COMPOSE_FILE")" \
    "$(shell_quote "$STATE_DIR")"
else
  printf '; rm -f -- %s\n' "$(shell_quote "$ENV_FILE")"
fi
