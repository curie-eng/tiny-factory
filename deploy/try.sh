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
    --no-up)
      NO_UP=1
      ;;
    --help | -h)
      printf 'Usage: %s [--no-up] [repo-path]\n' "$0"
      exit 0
      ;;
    -*)
      printf 'Unknown option: %s\n' "$arg" >&2
      exit 2
      ;;
    *)
      if [ -n "$TARGET" ]; then
        printf 'Too many arguments\n' >&2
        exit 2
      fi
      TARGET="$arg"
      ;;
  esac
done

TARGET="${TARGET:-.}"
if [ ! -d "$TARGET" ]; then
  printf 'Not a directory: %s\n' "$TARGET" >&2
  exit 1
fi
TARGET=$(CDPATH= cd -- "$TARGET" && pwd)
RELEASE_TAG="${RELEASE_TAG:-latest}"

COMPOSE_FILE=""
STATE_DIR=""
case "$0" in
  */*)
    if [ -f "$SCRIPT_DIR/docker-compose.yml" ]; then
      COMPOSE_FILE="$SCRIPT_DIR/docker-compose.yml"
    fi
    ;;
esac

if [ -z "$COMPOSE_FILE" ]; then
  STATE_DIR="${TF_TRY_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/tiny-factory}"
  (umask 077 && mkdir -p -- "$STATE_DIR")
  COMPOSE_FILE="$STATE_DIR/docker-compose.yml"
  REF="$RELEASE_TAG"
  if [ "$RELEASE_TAG" = latest ]; then
    REF=main
  fi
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
if [ ! -s "$COMPOSE_FILE" ]; then
  printf 'Missing compose file: %s\n' "$COMPOSE_FILE" >&2
  exit 1
fi

BASE_WORKER="ghcr.io/curie-eng/tiny-factory-worker:$RELEASE_TAG"
IMAGE="${IMAGE:-ghcr.io/curie-eng/tiny-factory-engine:$RELEASE_TAG}"
if [ -z "${TF_REPO:-}" ]; then
  url=$(git -C "$TARGET" remote get-url origin 2>/dev/null || true)
  TF_REPO=$(printf '%s' "$url" | sed -E 's#^(https?://[^/]+/|ssh://[^@]+@[^/]+/|git@[^:]+:)##; s#\.git$##; s#/$##')
fi
case "$TF_REPO" in
  *[!A-Za-z0-9._/-]* | "" | */*/* | /* | */)
    printf 'Invalid TF_REPO: %s\n' "$TF_REPO" >&2
    exit 1
    ;;
  */*)
    ;;
  *)
    printf 'Invalid TF_REPO (expected owner/repo): %s\n' "$TF_REPO" >&2
    exit 1
    ;;
esac
slug=$(printf '%s' "${TF_REPO##*/}" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | sed 's/^-*//; s/-*$//')
TF_ADMIN_USER="${TF_ADMIN_USER:-admin}"
TF_ALLOWED_LOGINS="${TF_ALLOWED_LOGINS:-$TF_ADMIN_USER}"
TF_ADMIN_PASSWORD="${TF_ADMIN_PASSWORD:-$(openssl rand -hex 16)}"
TF_WORKER_SECRET="${TF_WORKER_SECRET:-$(openssl rand -hex 32)}"

remote_docker=0
if [ -n "${DOCKER_HOST:-}" ]; then
  case "$DOCKER_HOST" in
    unix://*)
      ;;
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
    '' | *[!0-9]*)
      printf '%s\n' 'Could not determine DOCKER_GID from the Docker socket.' >&2
      printf '%s\n' 'Set DOCKER_GID to the socket group, for example DOCKER_GID=991 deploy/try.sh <repo>.' >&2
      exit 1
      ;;
  esac
fi

write_manifest_copier() {
  cat <<'PY'
import fnmatch
import glob
import re
import shutil
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    sys.exit("copy_manifests.py needs host Python 3.11+ with tomllib; upgrade python3")

target = Path(sys.argv[1])
ctx = Path(sys.argv[2])


def fail(message):
    sys.exit(f"error: {message}")


def load(path):
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        fail(f"missing manifest: {path}")
    except tomllib.TOMLDecodeError as exc:
        fail(f"malformed TOML in {path}: {exc}")


def dig(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def str_list(value, name):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        fail(f"{name} must be a list of strings")
    return value


def python_minor(spec):
    if spec is None:
        return "3.11"
    if not isinstance(spec, str):
        fail("project.requires-python must be a string")
    minor = (3, 11)
    for raw in spec.split(","):
        clause = raw.strip()
        match = re.fullmatch(r"(>=|>|==|~=)\s*(\d+)\.(\d+)(?:\.\d+)?(?:\.\*)?", clause)
        if match:
            minor = max(minor, (int(match.group(2)), int(match.group(3))))
            continue
        if not re.fullmatch(r"(<=|<|!=)\s*\d+\.\d+(?:\.\d+)?(?:\.\*)?", clause):
            fail(f"malformed requires-python clause: {clause!r}")
    if minor[0] != 3:
        fail(f"unsupported requires-python minimum: {spec!r}")
    return f"{minor[0]}.{minor[1]}"


data = load(target / "pyproject.toml")
project = dig(data, "project")

if project is not None and not isinstance(project, dict):
    fail("project must be a table")

spec = project.get("requires-python") if isinstance(project, dict) else None
workspace = dig(data, "tool", "uv", "workspace")
is_workspace = workspace is not None

if is_workspace and not isinstance(workspace, dict):
    fail("tool.uv.workspace must be a table")

members = (
    str_list(workspace.get("members"), "tool.uv.workspace.members")
    if is_workspace else []
)
exclude = (
    str_list(workspace.get("exclude"), "tool.uv.workspace.exclude")
    if is_workspace else []
)
lock = target / "uv.lock"

if is_workspace and not lock.is_file():
    fail("uv workspace requires uv.lock at the workspace root")

shutil.copy2(target / "pyproject.toml", ctx / "pyproject.toml")

if lock.is_file():
    shutil.copy2(lock, ctx / "uv.lock")

if is_workspace:
    if not members:
        fail("uv workspace must declare tool.uv.workspace.members")
    seen = set()
    for pattern in members:
        matches = sorted(glob.glob(pattern, root_dir=target, recursive=True))
        dirs = [m for m in matches if (target / m).is_dir()]
        if not dirs:
            fail(f"workspace member pattern matched nothing: {pattern}")
        for rel in dirs:
            rel = Path(rel).as_posix()
            if rel in seen:
                continue
            if any(fnmatch.fnmatchcase(rel, p) for p in exclude):
                continue
            seen.add(rel)
            manifest = target / rel / "pyproject.toml"
            if not manifest.is_file():
                fail(f"missing workspace member manifest: {manifest}")
            dest = ctx / rel / "pyproject.toml"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(manifest, dest)

print(python_minor(spec))
print("1" if is_workspace else "0")
PY
}

write_sitecustomize() {
  cat <<'PY'
import fnmatch
import glob
import os
import sys
from pathlib import Path


def workspace_paths():
    try:
        import tomllib
    except ModuleNotFoundError:
        raise RuntimeError("sitecustomize.py needs Python 3.11+ with tomllib")

    cwd = Path.cwd().resolve()
    for directory in (cwd, *cwd.parents):
        manifest = directory / "pyproject.toml"
        if not manifest.is_file():
            continue
        if not (directory / "uv.lock").is_file():
            continue
        with manifest.open("rb") as fh:
            data = tomllib.load(fh)
        workspace = data.get("tool", {}).get("uv", {}).get("workspace", {})
        if not isinstance(workspace, dict):
            raise RuntimeError("tool.uv.workspace must be a table")
        paths = []
        for pattern in workspace.get("members") or []:
            exclude = workspace.get("exclude") or []
            for match in sorted(glob.glob(pattern, root_dir=directory, recursive=True)):
                member = directory / match
                if not member.is_dir():
                    continue
                rel = Path(match).as_posix()
                if any(fnmatch.fnmatchcase(rel, p) for p in exclude):
                    continue
                src = member / "src"
                paths.append(str(src if src.is_dir() else member))
        return paths
    return None


required = os.environ.get("TF_UV_WORKSPACE_REQUIRED") == "1"

try:
    found = workspace_paths()
except Exception as exc:
    if required:
        raise SystemExit(f"TF_UV_WORKSPACE_REQUIRED: {exc}")
    found = None

if found is None and required:
    raise SystemExit(
        "TF_UV_WORKSPACE_REQUIRED=1 but no uv workspace root "
        "(pyproject.toml + uv.lock) found from cwd"
    )

for path in reversed(found or []):
    if path not in sys.path:
        sys.path.insert(0, path)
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

  elif [ -f "$TARGET/requirements.txt" ]; then
    copy_opt requirements.txt
    printf 'COPY requirements.txt /tmp/d/\n'
    printf 'RUN %s python3-pip python3-venv && \\\n' "$apt"
    printf '    rm -rf /var/lib/apt/lists/* && \\\n'
    printf '    python3 -m venv /opt/venv && \\\n'
    printf '    /opt/venv/bin/pip install --no-cache-dir \\\n'
    printf '      -r /tmp/d/requirements.txt && \\\n'
    printf '    chmod -R a+rX /opt/venv && rm -rf /tmp/d\n'
    printf 'ENV PATH=/opt/venv/bin:$PATH\n'
    if [ -d "$TARGET/src" ]; then
      printf 'ENV PYTHONPATH=src\n'
    fi

  else
    uv_sync="uv sync --no-install-workspace --all-extras --all-groups --python ${UV_PYTHON_MINOR:-3.11}"
    if [ -f "$TARGET/uv.lock" ]; then
      uv_sync="uv sync --frozen --no-install-workspace --python ${UV_PYTHON_MINOR:-3.11}"
    fi
    printf '%s\n' \
      'ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_CACHE_DIR=/home/agent/.cache/uv' \
      'ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy' \
      'COPY . /tmp/d/'
    printf 'RUN %s ca-certificates && rm -rf /var/lib/apt/lists/* && \\\n' "$apt"
    printf '    a=$(uname -m) && case "$a" in \\\n'
    printf '    x86_64) d=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9 ;; \\\n'
    printf '    aarch64) d=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef ;; \\\n'
    printf '    *) printf %%s\\n "unsupported architecture: $a" >&2; exit 1 ;; esac && \\\n'
    printf '    curl -fsSL \\\n'
    printf '    "https://github.com/astral-sh/uv/releases/download/0.14.0/uv-${a}-unknown-linux-gnu.tar.gz" \\\n'
    printf '    -o /tmp/d/uv.tar.gz && \\\n'
    printf '    printf %%s\\n "$d  /tmp/d/uv.tar.gz" | sha256sum -c - && \\\n'
    printf '    tar -xzf /tmp/d/uv.tar.gz -C /tmp/d && \\\n'
    printf '    install -m 0755 /tmp/d/uv-${a}-unknown-linux-gnu/uv /usr/local/bin/uv && \\\n'
    printf '    cd /tmp/d && %s && \\\n' "$uv_sync"
    if [ "${IS_WORKSPACE:-0}" = 1 ]; then
      printf '    cp /tmp/d/sitecustomize.py "$(/opt/venv/bin/python -c %s)/sitecustomize.py" && \\\n' \
        "'import sysconfig; print(sysconfig.get_paths()[\"purelib\"])'"
    fi
    printf '    chmod -R a+rX /opt/venv /opt/uv-python && \\\n'
    printf '    rm -f /tmp/d/Dockerfile && \\\n'
    printf '    rm -rf /tmp/d /home/agent/.cache/uv\n'
    printf 'ENV UV_OFFLINE=1 UV_NO_SYNC=1 PATH=/opt/venv/bin:$PATH\n'
    if [ "${IS_WORKSPACE:-0}" != 1 ]; then
      if [ -d "$TARGET/src" ]; then
        printf 'ENV PYTHONPATH=src\n'
      fi
    fi
  fi

  printf 'USER agent\nENTRYPOINT ["python3", "/app/factory/worker.py"]\n'
}

SUPPLIED_AGENT_IMAGE="${AGENT_IMAGE:-}"
ctx=""
trap '[ -z "$ctx" ] || rm -rf -- "$ctx"' EXIT INT TERM

supported=""
for m in go.mod Cargo.toml package.json requirements.txt pyproject.toml; do
  if [ -f "$TARGET/$m" ]; then
    supported="$m"
    break
  fi
done

if [ -z "$SUPPLIED_AGENT_IMAGE" ] && [ -z "$supported" ]; then
  printf 'No supported dependency manifest found in %s (see docs/WORKERS.md).\n' "$TARGET" >&2
  printf 'Build a worker image, then retry with:\n' >&2
  printf 'AGENT_IMAGE=<image> deploy/try.sh <repo>\n' >&2
  exit 1
fi

if [ -n "$SUPPLIED_AGENT_IMAGE" ]; then
  AGENT_IMAGE="$SUPPLIED_AGENT_IMAGE"
else
  ctx=$(mktemp -d)

  if [ "$supported" = pyproject.toml ]; then
    write_manifest_copier > "$ctx/copy_manifests.py"
    copier_out=$(python3 "$ctx/copy_manifests.py" "$TARGET" "$ctx")
    UV_PYTHON_MINOR=$(printf '%s\n' "$copier_out" | sed -n '1p')
    IS_WORKSPACE=$(printf '%s\n' "$copier_out" | sed -n '2p')
    if [ "$IS_WORKSPACE" = 1 ]; then
      write_sitecustomize > "$ctx/sitecustomize.py"
    fi
  fi

  build_df > "$ctx/Dockerfile"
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
