"""Capture the deployment contract without talking to a cluster."""
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def parse_instructions(text: str) -> list[str]:
    result, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        current = f"{current} {line}".strip() if current else line
        if current.rstrip().endswith("\\"):
            current = current.rstrip()[:-1].rstrip()
            continue
        result.append(current)
        current = ""
    if current:
        result.append(current)
    return result


def instructions(path: Path) -> list[str]:
    return parse_instructions(path.read_text(encoding="utf-8"))


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def dockerignore_patterns():
    return [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def included(path: str) -> bool:
    allowed = False
    for pattern in dockerignore_patterns():
        if pattern.startswith("!"):
            if fnmatch.fnmatch(path, pattern[1:]):
                allowed = True
        elif fnmatch.fnmatch(path, pattern):
            allowed = False
    return allowed


def test_ship_scopes_and_isolates_replicas(tmp_path):
    stub = tmp_path / "kubectl"
    stub.write_text("""#!/bin/sh
set -eu
[ "$1 $2 $3 $4" = "--context example --namespace sample" ] || exit 2
shift 4
case "$*" in
  "get secret factory -o name") touch "$CAPTURE/checked" ;;
  "apply -f -") test -f "$CAPTURE/checked" && cat > "$CAPTURE/rendered" ;;
  "rollout status deployment/factory --timeout=180s") test -s "$CAPTURE/rendered" && touch "$CAPTURE/ready" ;;
  *) exit 3 ;;
esac
""")
    stub.chmod(0o700)
    env = dict(PATH=f"{tmp_path}:{os.environ['PATH']}", CAPTURE=str(tmp_path),
               KUBECTL_CONTEXT="example", NAMESPACE="sample", IMAGE="app:v1", AGENT_IMAGE="agent:v2",
               TF_REPO="org/repo", TF_ORIGINS="https://factory.example.org", TF_ALLOWED_LOGINS="alex",
               TF_MODEL_UPSTREAM="https://model.example.org/v1", TF_IMPORT_EXISTING="true",
               TF_SLACK_CHANNEL="#testing")
    bad = subprocess.run(["deploy/ship.sh"], env=dict(env, TF_REPO="org/repo\ninvalid"),
                         capture_output=True, timeout=10)
    assert bad.returncode and b"Invalid REPO" in bad.stderr
    missing = subprocess.run(["deploy/ship.sh"], env={k: v for k, v in env.items() if k != "TF_REPO"},
                             capture_output=True, timeout=10)
    assert missing.returncode and b"TF_REPO: parameter not set" in missing.stderr
    assert not (tmp_path / "ready").exists()
    subprocess.run(["deploy/ship.sh"], env=env, check=True, timeout=10)
    assert (tmp_path / "ready").exists()
    rendered = (tmp_path / "rendered").read_text()
    assert "__" not in rendered
    resources = {(r["kind"], r["metadata"]["name"]): r for r in yaml.safe_load_all(rendered)}
    assert resources["RoleBinding", "factory"]["subjects"][0]["namespace"] == "sample"
    assert resources["Role", "factory"]["rules"] == [
        {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create", "get", "delete"]}
    ]
    deployment = resources["Deployment", "factory"]["spec"]
    assert deployment["replicas"] == 2
    annotations = deployment["template"]["metadata"]["annotations"]
    config_hash = annotations["factory/config-hash"]
    assert config_hash and "__" not in config_hash
    pod = deployment["template"]["spec"]
    assert pod["topologySpreadConstraints"][0]["topologyKey"] == "kubernetes.io/hostname"
    assert pod["volumes"][0]["secret"]["secretName"] == "factory"
    expected_config = {
        "AGENT_IMAGE": env["AGENT_IMAGE"],
        "TF_PUBLIC_URL": "",
        "TF_GITHUB_CLIENT_ID": "",
        "TF_IMPORT_EXISTING": env["TF_IMPORT_EXISTING"],
        "TF_LINEAR_TEAM": "",
        "TF_JIRA_URL": "",
        "TF_JIRA_PROJECT": "",
        "TF_JIRA_EMAIL": "",
        "TF_BITBUCKET_USER": "",
        "TF_SLACK_CHANNEL": env["TF_SLACK_CHANNEL"],
        "TF_REPO": env["TF_REPO"],
        "TF_ALLOWED_LOGINS": env["TF_ALLOWED_LOGINS"],
        "TF_GITHUB_ADMIN": "",
        "TF_ORIGINS": env["TF_ORIGINS"],
        "TF_MODEL_UPSTREAM": env["TF_MODEL_UPSTREAM"],
        "TF_PRICE_INPUT_PER_M": "1",
        "TF_PRICE_CACHED_INPUT_PER_M": "0.1",
        "TF_PRICE_OUTPUT_PER_M": "2",
    }
    assert resources["ConfigMap", "factory-env"]["data"] == expected_config
    app, = pod["containers"]
    assert app["image"] == env["IMAGE"]
    assert app["readinessProbe"]["httpGet"] == {"path": "/ready", "port": 8080}
    assert app["livenessProbe"]["httpGet"] == {"path": "/healthz", "port": 8080}
    assert "env" not in app
    assert app["envFrom"] == [{"configMapRef": {"name": "factory-env"}}]
    assert app["volumeMounts"] == [{"name": "secrets", "mountPath": "/secrets", "readOnly": True}]
    subprocess.run(["deploy/ship.sh"], env=env, check=True, timeout=10)
    same_resources = {(r["kind"], r["metadata"]["name"]): r for r in yaml.safe_load_all((tmp_path / "rendered").read_text())}
    same_hash = same_resources["Deployment", "factory"]["spec"]["template"]["metadata"]["annotations"]["factory/config-hash"]
    assert same_hash == config_hash
    env.update(TF_PRICE_INPUT_PER_M="3.5", TF_PRICE_CACHED_INPUT_PER_M="0.7", TF_PRICE_OUTPUT_PER_M="12")
    subprocess.run(["deploy/ship.sh"], env=env, check=True, timeout=10)
    custom_resources = {(r["kind"], r["metadata"]["name"]): r for r in yaml.safe_load_all((tmp_path / "rendered").read_text())}
    custom_config = custom_resources["ConfigMap", "factory-env"]["data"]
    assert custom_config["TF_PRICE_INPUT_PER_M"] == "3.5"
    assert custom_config["TF_PRICE_CACHED_INPUT_PER_M"] == "0.7"
    assert custom_config["TF_PRICE_OUTPUT_PER_M"] == "12"
    custom_hash = custom_resources["Deployment", "factory"]["spec"]["template"]["metadata"]["annotations"]["factory/config-hash"]
    assert custom_hash != config_hash
    bare = subprocess.run(["deploy/ship.sh"], env={k: v for k, v in env.items() if k != "TF_MODEL_UPSTREAM"},
                          check=True, timeout=10)
    assert bare.returncode == 0
    bare_resources = {(r["kind"], r["metadata"]["name"]): r for r in yaml.safe_load_all((tmp_path / "rendered").read_text())}
    assert bare_resources["ConfigMap", "factory-env"]["data"]["TF_MODEL_UPSTREAM"] == ""
    service = resources["Service", "factory"]["spec"]
    assert service["selector"] == deployment["template"]["metadata"]["labels"]
    assert {p["name"]: p["port"] for p in service["ports"]} == {"web": 8080, "gate": 8081, "hooks": 8083}
    policy = resources["NetworkPolicy", "factory-ingress"]["spec"]
    assert policy["podSelector"]["matchLabels"] == service["selector"]
    assert policy["ingress"] == [
        {"from": [{"podSelector": {"matchLabels": labels}}], "ports": [{"port": port}]}
        for labels, port in [({"app": "agent"}, 8081), ({"factory-access": "web"}, 8080),
                             ({"factory-access": "hooks"}, 8083)]
    ]
    agent = resources["NetworkPolicy", "agent-egress"]["spec"]
    assert agent["podSelector"]["matchLabels"] == {"app": "agent"}
    assert agent["ingress"] == []
    assert agent["egress"] == [{"to": [{"podSelector": {"matchLabels": service["selector"]}}],
                                "ports": [{"port": 8081}]}]


def test_optional_self_test_image_builds_from_trusted_worker_with_pins():
    dockerfile = ROOT / "deploy/agent/Dockerfile.self-test"
    assert dockerfile.is_file()
    steps = instructions(dockerfile)
    froms = [step for step in steps if step.startswith("FROM ")]
    assert froms == ["FROM python:3.12-slim-bookworm AS python312", "FROM ${WORKER_IMAGE}"]
    assert "ARG WORKER_IMAGE" in steps
    copies = [step for step in steps if step.startswith("COPY ")]
    assert any("--from=python312 /usr/local /usr/local" in step for step in copies)
    assert any(step.endswith("COPY requirements.txt /tmp/requirements.txt") or "requirements.txt /tmp/requirements.txt" in step for step in copies)
    assert any("tests/requirements.txt /tmp/tests-requirements.txt" in step for step in copies)
    assert not any(token in step for step in copies for token in ("factory/", "web/", "tests/test_"))
    assert not any(step.startswith("CMD") for step in steps)
    assert steps[-1] == 'ENTRYPOINT ["python3", "/app/factory/worker.py"]'
    users = [step.split()[1] for step in steps if step.startswith("USER ")]
    assert users[0] == "root" and users[-1] == "agent"
    assert any(step.startswith("ENV ") and "PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright" in step for step in steps)
    runs = " ".join(step for step in steps if step.startswith("RUN "))
    assert "python3 -m pip install" in runs
    assert "-r /tmp/requirements.txt -r /tmp/tests-requirements.txt" in runs
    play = next(step for step in steps if "python3 -m playwright install --with-deps chromium --only-shell" in step)
    before, after = play.split("python3 -m playwright install --with-deps chromium --only-shell", 1)
    assert before.index("apt-get update") < before.index("apt-get install -y --no-install-recommends libatomic1")
    assert "rm -rf" in after and "/var/lib/apt/lists/*" in after
    assert "chmod -R a+rX /opt/ms-playwright" in runs
    standard = instructions(ROOT / "deploy/agent/Dockerfile")
    assert [step for step in standard if step.startswith("FROM ")] == ["FROM debian:bookworm-slim"]
    assert standard[-1] == 'ENTRYPOINT ["python3", "/app/factory/worker.py"]'
    assert not any("playwright" in step.lower() for step in standard)


def test_self_test_build_context_contains_only_dependency_inputs():
    patterns = dockerignore_patterns()
    assert patterns[0] == "*"
    for required in (
        "!factory/*.py",
        "!web/static/*",
        "!requirements.txt",
        "!tests/requirements.txt",
        "!deploy/Dockerfile",
        "!deploy/agent/Dockerfile",
        "!deploy/agent/Dockerfile.self-test",
    ):
        assert required in patterns
    for path in (
        "requirements.txt",
        "tests/requirements.txt",
        "deploy/agent/Dockerfile.self-test",
        "factory/worker.py",
        "web/static/app.js",
    ):
        assert included(path), f"{path} is missing from the build context"
    for path in (
        "tests/test_self_host.py",
        "tests/test_worker.py",
        ".git/config",
        "docs/workflow.gif",
        "deploy/k8s.yaml",
    ):
        assert not included(path), f"{path} must stay out of the build context"
    for requirement_file in ("requirements.txt", "tests/requirements.txt"):
        lines = [
            line.strip()
            for line in (ROOT / requirement_file).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert lines and all("==" in line for line in lines)
    play = (ROOT / "tests/requirements.txt").read_text(encoding="utf-8")
    assert "playwright==" in play and "pgserver==" in play and "pytest==" in play


def test_engine_image_declares_version_build_arg_and_env():
    steps = instructions(ROOT / "deploy/Dockerfile")
    assert steps[0] == "FROM python:3.12-slim"
    assert "ARG TF_VERSION=dev" in steps
    assert "ENV TF_VERSION=${TF_VERSION}" in steps
    assert steps.index("ARG TF_VERSION=dev") < steps.index("ENV TF_VERSION=${TF_VERSION}")


def test_worker_image_selects_opencode_asset_by_target_arch(tmp_path):
    steps = instructions(ROOT / "deploy/agent/Dockerfile")
    assert "ARG OPENCODE_VERSION=2.6.7" in steps
    assert "ARG TARGETARCH" in steps
    assert "ARG TARGETARCH=amd64" not in steps
    download = next(
        step for step in steps
        if step.startswith("RUN ") and "opencode" in step and "curl" in step
    )
    script = download[len("RUN "):]
    version = next(
        step.split("=", 1)[1]
        for step in steps if step.startswith("ARG OPENCODE_VERSION=")
    )
    stubs = tmp_path / "bin"
    stubs.mkdir()
    capture = tmp_path / "curl-args"
    for name, body in {
        "curl": 'printf "%s\\n" "$*" >> "$CAPTURE"',
        "tar": "exit 0",
        "chmod": "exit 0",
        "rm": "exit 0",
        "opencode": "exit 0",
    }.items():
        path = stubs / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def run(arch):
        if capture.exists():
            capture.unlink()
        return subprocess.run(
            ["sh", "-c", script],
            env={"PATH": f"{stubs}:{os.environ['PATH']}", "TARGETARCH": arch,
                 "OPENCODE_VERSION": version, "CAPTURE": str(capture)},
            capture_output=True, text=True, timeout=10,
        )

    for arch, asset in (("", "opencode-linux-x64.tar.gz"),
                        ("amd64", "opencode-linux-x64.tar.gz"),
                        ("arm64", "opencode-linux-arm64.tar.gz")):
        result = run(arch)
        assert result.returncode == 0, result.stderr
        expected = f"https://github.com/anomalyco/opencode/releases/download/v{version}/{asset}"
        assert expected in capture.read_text(encoding="utf-8")
    rejected = run("riscv64")
    assert rejected.returncode != 0
    assert "Unsupported TARGETARCH: riscv64" in rejected.stderr
    assert not capture.exists()
    assert steps[-1] == 'ENTRYPOINT ["python3", "/app/factory/worker.py"]'
    assert "USER agent" in steps


def test_release_workflow_publishes_multi_arch_engine_and_worker_images():
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    steps = data["jobs"]["images"]["steps"]
    by_id = {step["id"]: step for step in steps if isinstance(step, dict) and "id" in step}
    assert any(step.get("uses", "").startswith("docker/setup-qemu-action@") for step in steps)
    assert any(step.get("uses", "").startswith("docker/setup-buildx-action@") for step in steps)
    assert by_id["engine"]["with"]["platforms"] == "linux/amd64,linux/arm64"
    assert by_id["worker"]["with"]["platforms"] == "linux/amd64,linux/arm64"
    assert by_id["engine"]["with"]["push"] is True
    assert by_id["worker"]["with"]["push"] is True
    engine_tags = [line.strip() for line in by_id["engine"]["with"]["tags"].splitlines() if line.strip()]
    worker_tags = [line.strip() for line in by_id["worker"]["with"]["tags"].splitlines() if line.strip()]
    assert engine_tags == [
        "ghcr.io/${{ github.repository }}-engine:${{ github.ref_name }}",
        "ghcr.io/${{ github.repository }}-engine:latest",
    ]
    assert worker_tags == [
        "ghcr.io/${{ github.repository }}-worker:${{ github.ref_name }}",
        "ghcr.io/${{ github.repository }}-worker:latest",
    ]
    assert by_id["self-test"]["with"]["platforms"] == "linux/amd64"
    assert "linux/arm64:aarch64" in text and "linux/amd64:x86_64" in text
    smoke = next(step["run"] for step in steps if isinstance(step, dict) and "linux/arm64:aarch64" in step.get("run", ""))
    assert "docker buildx imagetools inspect" in smoke
    assert "plat_digest" in smoke
    assert '"$worker_ref"' not in smoke.split("docker run", 1)[1]
    assert "Release blocked: no successful Check workflow run found" in text
    downloads = [
        step for step in data["jobs"]["publish"]["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    ]
    assert len(downloads) == 2
    assert all(step.get("with", {}).get("name") for step in downloads)
    assert {step["with"]["name"] for step in downloads} == {"binaries", "images"}
    assert all(step["with"].get("path") == "." for step in downloads)


def test_docs_layout_and_local_markdown_links_resolve():
    guides = ("ARCHITECTURE.md", "DEPLOYMENT.md", "NORTH_STAR.md", "TESTING.md", "WORKERS.md", "WORKFLOWS.md")
    assert sorted(path.name for path in ROOT.glob("*.md")) == ["README.md"]
    for name in guides:
        assert (ROOT / "docs" / name).is_file()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for name in guides:
        assert f"docs/{name}" in readme
    for path in (ROOT / "README.md", *(ROOT / "docs" / name for name in guides)):
        for target in re.findall(r"\]\(([^)]+)\)", path.read_text(encoding="utf-8")):
            if "://" in target or target.startswith("#"):
                continue
            assert (path.parent / target.split("#", 1)[0]).exists(), (
                f"{path.relative_to(ROOT)} links to missing {target}"
            )


def test_deployment_cold_start_orders_release_install_and_keeps_proxy_private():
    text = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    release_start = text.index("### Install from a published release")
    release_end = text.index("#### In-cluster PostgreSQL 16")
    release = text[release_start:release_end]
    ordered = [
        'git clone --branch "$RELEASE_TAG"',
        'ghcr.io/curie-eng/tiny-factory-engine:$RELEASE_TAG',
        'ghcr.io/curie-eng/tiny-factory-worker:$RELEASE_TAG',
        'docker pull "$IMAGE"',
        'docker pull "$AGENT_IMAGE"',
        'create namespace "$NAMESPACE"',
        'create secret generic factory',
        '\ndeploy/ship.sh\n',
    ]
    positions = [release.index(command) for command in ordered]
    assert positions == sorted(positions)
    assert release.count("create secret generic factory") == 1
    assert "create secret generic factory" not in text[text.index("## Try one ticket"):release_start]

    proxy = text[text.index("#### HTTPS proxy"):text.index("### Build from source")]
    assert "factory-access: web" in proxy
    assert "proxy_set_header Origin $http_origin;" in proxy
    assert "proxy_buffering off;" in proxy
    assert "factory:8080" in proxy
    assert "type: ClusterIP" in proxy
    assert "type: LoadBalancer" not in proxy
    assert "internal" in proxy.lower()

    source = text[text.index("### Build from source"):text.index("### Optional preconfigured connections")]
    assert "git clone https://github.com/curie-eng/tiny-factory.git" in source
    assert "git checkout" in source
    assert "docker build -f deploy/Dockerfile" in source
    assert "docker build -f deploy/agent/Dockerfile" in source


def test_deployment_cold_start_allows_admin_model_and_code_setup():
    text = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    release = text[text.index("### Install from a published release"):text.index("#### In-cluster PostgreSQL 16")]
    try_one = text[text.index("## Try one ticket"):text.index("### Install from a published release")]
    prompt_block = try_one.split("```bash", 1)[1].split("```", 1)[0]
    assert "for key in database-url admin-login; do" in prompt_block
    assert "model-key" not in prompt_block
    assert "export TF_MODEL_UPSTREAM=" not in release
    assert "missing_setup=[tickets, code, model]" in text
    assert "Model and Code in Admin" in release
    assert "model-key" in release and "TF_MODEL_UPSTREAM" in release
    assert "Optional `model-key`" in text[text.index("## Run it"):]


def test_deployment_quickstart_covers_own_repository_worker_build(tmp_path):
    from factory.domain import workflow

    text = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    quickstart = text[text.index("## Local K3s laptop quickstart"):text.index("## Try one ticket")]
    release = text[text.index("### Install from a published release"):text.index("#### In-cluster PostgreSQL 16")]
    for section in (quickstart, release):
        lines = section.splitlines()
        engine = next(i for i, line in enumerate(lines) if line.startswith("export IMAGE="))
        agent = next(i for i, line in enumerate(lines) if line.startswith("export AGENT_IMAGE="))
        engine_context = " ".join(lines[max(0, engine - 1):engine + 1]).lower()
        agent_context = " ".join(lines[max(0, agent - 1):agent + 1]).lower()
        for word in ("engine", "web", "gate", "hooks", "scheduler"):
            assert word in engine_context
        assert "worker" in agent_context and "sandbox" in agent_context

    own = quickstart[quickstart.index("Run on your own repository"):]
    assert "[WORKERS.md](WORKERS.md)" in own
    assert "[WORKFLOWS.md](WORKFLOWS.md)" in own
    assert "ghcr.io/curie-eng/tiny-factory-worker:<tag>" in own
    assert "--network=none" in own
    for recipe in ("WORKERS.md#go", "WORKERS.md#rust", "WORKERS.md#node--typescript",
                   "WORKERS.md#python", "WORKERS.md#verify-offline-readiness"):
        assert f"]({recipe})" in own

    blocks = re.findall(r"```(\w+)\n(.*?)```", own, re.S)
    shell = next(body for lang, body in blocks if lang == "sh")
    starter = next(body for lang, body in blocks if lang == "yaml")
    config = workflow(starter)
    steps = {step["name"]: step for step in config["steps"]}
    assert list(steps) == ["Plan", "Implement", "PR Review", "Check"]
    assert steps["Plan"]["read_only"] is True
    assert steps["Implement"].get("read_only", False) is False
    assert steps["PR Review"]["review"] is True
    assert steps["PR Review"]["read_only"] is True
    assert config["check"] == "python3 -m pytest -q"

    work = tmp_path / "repo"
    (work / "worker").mkdir(parents=True)
    (work / "deploy").mkdir()
    (work / "worker/Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (work / "go.mod").write_text("module example\n", encoding="utf-8")
    (work / "go.sum").write_text("", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CAPTURE/docker.log"\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    ship = work / "deploy/ship.sh"
    ship.write_text(
        '#!/bin/sh\nprintf "%s\\n%s\\n" "$PWD" "$AGENT_IMAGE" > "$CAPTURE/ship.log"\n',
        encoding="utf-8",
    )
    ship.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", CAPTURE=str(tmp_path))
    subprocess.run(["bash", "-c", shell], cwd=work, env=env, check=True,
                   capture_output=True, text=True, timeout=10)
    docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8").splitlines()
    build = next(call for call in docker_calls if call.startswith("build "))
    push = next(call for call in docker_calls if call.startswith("push "))
    tag = build.split("-t ", 1)[1].split()[0]
    assert build.split()[-1] == "worker-build"
    assert push == f"push {tag}"
    assert (tmp_path / "ship.log").read_text(encoding="utf-8").splitlines() == [str(work), tag]


def test_worker_guide_documents_base_contract_and_offline_recipes():
    guide = (ROOT / "docs/WORKERS.md").read_text(encoding="utf-8")
    for keyword in ("ghcr.io/curie-eng/tiny-factory-worker", "USER agent", "--network=none",
                    "Go", "Rust", "Node", "Python"):
        assert keyword in guide
    assert "docs/WORKERS.md" in (ROOT / "README.md").read_text(encoding="utf-8")
    deployment = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "WORKERS.md" in deployment
    assert "ghcr.io/curie-eng/tiny-factory-engine" in deployment
    assert "ghcr.io/curie-eng/tiny-factory-worker" in deployment
    blocks = [part.split("```", 1)[0] for part in guide.split("```dockerfile\n")[1:]]
    recipes = [block for block in blocks if block.startswith("FROM ghcr.io/curie-eng/tiny-factory-worker:<tag>\n")]
    assert len(recipes) == 4
    allowed_copies = {
        "COPY go.mod go.sum /tmp/go-deps/",
        "COPY Cargo.toml Cargo.lock /tmp/cargo-deps/",
        "COPY package.json package-lock.json /tmp/node-deps/",
        "COPY requirements.txt /tmp/requirements.txt",
    }
    for recipe in recipes:
        steps = parse_instructions(recipe)
        assert steps[-1] == 'ENTRYPOINT ["python3", "/app/factory/worker.py"]'
        users = [step.split()[1] for step in steps if step.startswith("USER ")]
        assert users[0] == "root" and users[-1] == "agent"
        copies = [step for step in steps if step.startswith("COPY ")]
        assert copies and all(step in allowed_copies for step in copies)
    layered = [block for block in blocks if block.startswith("FROM ghcr.io/curie-eng/tiny-factory-worker:<tag> AS ")]
    assert len(layered) == 1
    layered_steps = parse_instructions(layered[0])
    assert layered_steps[-1] == 'ENTRYPOINT ["python3", "/app/factory/worker.py"]'
    assert any("--from=tf-worker /usr/local/bin/opencode" in s for s in layered_steps)
    assert any("--from=tf-worker /app/factory/worker.py" in s for s in layered_steps)
    assert 'docker run --rm --network=none --entrypoint ""' in guide
    assert "paths:" in guide and "worker/Dockerfile" in guide
    assert "go.sum" in guide and "Cargo.lock" in guide
    assert "package-lock.json" in guide and "requirements.txt" in guide
    assert "AGENT_IMAGE" in guide


def test_tiny_factory_yaml():
    from factory.domain import workflow

    text = (ROOT / "tiny-factory.yaml").read_text(encoding="utf-8")
    config = workflow(text)
    steps = {step["name"]: step for step in config["steps"]}
    assert "Check" in steps
    assert steps["PR Review"]["review"] is True
    assert steps["PR Review"]["read_only"] is True
    assert steps["Plan"]["read_only"] is True
    assert "1-line verdict" in steps["Plan"]["do"]
    assert "numbered options" in steps["Plan"]["do"]
    assert "1-line verdict" in steps["Implement"]["do"]
    assert "compact changed-files list" in steps["Implement"]["do"]
    for command in ("python3 deploy/check-size.py", "python3 deploy/check-boundaries.py",
                    'for f in web/static/*.js; do node --input-type=module --check < "$f" || exit 1; done',
                    "python3 -m pytest -q"):
        assert command in config["check"]
    assert "model" not in text and "review_model" not in text
    assert not re.search(r"https?://|@|curie-eng|github\.com", text)


def test_tiny_factory_yaml_conditional_browser_checks(tmp_path):
    from factory.domain import workflow

    check = workflow((ROOT / "tiny-factory.yaml").read_text(encoding="utf-8"))["check"]
    stub = tmp_path / "bin"
    stub.mkdir()
    log = tmp_path / "calls"
    for name in ("python3", "node"):
        path = stub / name
        path.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\nexit 0\n', encoding="utf-8")
        path.chmod(0o755)
    work = tmp_path / "work"
    (work / "web/static").mkdir(parents=True)
    (work / "web/static/app.js").write_text("export {};\n", encoding="utf-8")

    def calls(changed=None):
        if log.exists():
            log.unlink()
        env = {"PATH": f"{stub}:{os.environ['PATH']}", "CALLS": str(log)}
        if changed is not None:
            env["TF_CHANGED_FILES"] = changed
        subprocess.run(["bash", "-c", check], cwd=work, env=env, check=True,
                       capture_output=True, text=True, timeout=10)
        return log.read_text(encoding="utf-8").splitlines()

    def browser(calls_list):
        return [call for call in calls_list
                if "tests/test_browser.py" in call and "--ignore" not in call]

    assert browser(calls()) == []
    assert browser(calls("factory/domain.py")) == []
    assert any(call.endswith("-k admin") for call in browser(calls("web/static/admin.js")))
    assert any("detail or ticket or message or answer or review" in call
               for call in browser(calls("web/static/detail.js")))
    inbox_filter = "inbox or sidebar or theme or mobile or missing_setup or token"
    for changed in ("web/static/inbox.js", "web/static/state.js", "web/static/app.css"):
        assert any(call.endswith(f"-k {inbox_filter}") for call in browser(calls(changed)))
    for changed in ("web/static/app.js", "web/static/themes.css"):
        selected = browser(calls(changed))
        assert selected and "-k " in selected[0]

    docs_calls = calls("docs/WORKFLOWS.md\nREADME.md\ntests/test_deploy.py")
    assert any("tests/test_deploy.py tests/test_vanilla_deploy.py" in c for c in docs_calls)
    assert not any("--ignore=tests/test_browser.py" in c for c in docs_calls)
    assert not any("tests/test_self_host.py" in c for c in docs_calls)

    code_calls = calls("factory/domain.py")
    assert any("--ignore=tests/test_browser.py --ignore=tests/test_self_host.py" in c for c in code_calls)
    assert not any("tests/test_self_host.py" in c and "--ignore" not in c for c in code_calls)

    self_host_calls = calls("tests/test_self_host.py")
    assert any("tests/test_self_host.py" in c and "--ignore" not in c for c in self_host_calls)


def test_boundary_fixture_allows_only_jira_bitbucket_shared_atlassian_http(tmp_path):
    deploy = tmp_path / "deploy"
    factory = tmp_path / "factory"
    deploy.mkdir()
    factory.mkdir()
    shutil.copy2(ROOT / "deploy/check-boundaries.py", deploy / "check-boundaries.py")
    (factory / "atlassian_http.py").write_text("", encoding="utf-8")
    (factory / "jira.py").write_text("from .atlassian_http import atlassian_call\n", encoding="utf-8")
    (factory / "bitbucket.py").write_text("from .atlassian_http import atlassian_call\n", encoding="utf-8")
    script = [sys.executable, str(deploy / "check-boundaries.py")]
    allowed = subprocess.run(script, capture_output=True, text=True, timeout=10)
    assert allowed.returncode == 0, allowed.stderr

    for module in ("worker", "domain", "engine", "linear"):
        (factory / f"{module}.py").write_text("from .atlassian_http import atlassian_call\n", encoding="utf-8")
        denied = subprocess.run(script, capture_output=True, text=True, timeout=10)
        assert denied.returncode != 0
        assert f"{module}.py:1 cannot import atlassian_http" in denied.stderr
        (factory / f"{module}.py").write_text("", encoding="utf-8")

    (factory / "jira.py").write_text("from .bitbucket import Bitbucket\n", encoding="utf-8")
    sibling = subprocess.run(script, capture_output=True, text=True, timeout=10)
    assert sibling.returncode != 0
    assert "jira.py:1 cannot import bitbucket" in sibling.stderr


def test_ci_runs_size_boundaries_and_full_suite():
    workflow = (ROOT / ".github/workflows/check.yml").read_text(encoding="utf-8")
    for expected in ("python3 deploy/check-size.py", "python3 deploy/check-boundaries.py",
                     "merge_group:", "TheConnMan/sfci@v1", "mode: auto", "language: python",
                     "pytest-args: -q", "fast-tests:", "browser-tests:", "self-host-tests:",
                     "-n auto --dist load", "--ignore=tests/test_browser.py",
                     "--ignore=tests/test_self_host.py", "tests/test_browser.py",
                     "tests/test_self_host.py", "needs: [fast-tests, browser-tests, self-host-tests]"):
        assert expected in workflow
    jobs = workflow.split("\njobs:\n", 1)[1]
    fast, rest = jobs.split("\n  browser-tests:\n", 1)
    browser, rest = rest.split("\n  self-host-tests:\n", 1)
    self_host, aggregator = rest.split("\n  test:\n", 1)
    assert "playwright" not in fast.lower()
    assert "playwright" in browser.lower()
    assert "playwright" in self_host.lower()
    assert "pytest-args: -q tests/test_self_host.py" in self_host
    assert "-n auto" not in self_host
    assert "needs: [fast-tests, browser-tests, self-host-tests]" in aggregator
    assert "if: always()" in aggregator
    assert aggregator.count("= success") == 3
    assert 'test "$FAST" = success' in aggregator
    assert 'test "$BROWSER" = success' in aggregator
    assert 'test "$SELF_HOST" = success' in aggregator
    assert "needs.fast-tests.result" in aggregator
    assert "needs.browser-tests.result" in aggregator
    assert "needs.self-host-tests.result" in aggregator

    def job_value(section, key):
        match = re.search(rf"{re.escape(key)}:\s*(\S+)", section)
        assert match, f"{key} missing"
        return match.group(1)

    prefixes = {job_value(s, "cache-key-prefix") for s in (fast, browser, self_host)}
    graphs = {job_value(s, "graph-path") for s in (fast, browser, self_host)}
    assert len(prefixes) == 3
    assert len(graphs) == 3



def test_check_size_without_git_matches_git(tmp_path):
    import importlib.util
    import shutil
    import sys

    copied = tmp_path / "repo"
    shutil.copytree(ROOT, copied, ignore=shutil.ignore_patterns(
        ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        "node_modules", ".venv", "*.egg-info"))
    original = subprocess.run([sys.executable, str(ROOT / "deploy/check-size.py")],
                              cwd=ROOT, capture_output=True, text=True, timeout=10)
    isolated = subprocess.run([sys.executable, str(copied / "deploy/check-size.py")],
                              cwd=copied, capture_output=True, text=True, timeout=10)
    assert original.returncode == 0, original.stdout + original.stderr
    assert isolated.returncode == 0, isolated.stdout + isolated.stderr
    assert isolated.stdout == original.stdout

    spec = importlib.util.spec_from_file_location("check_size", ROOT / "deploy/check-size.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    mini = tmp_path / "mini"
    (mini / "factory").mkdir(parents=True)
    (mini / ".gitignore").write_text("*.py\n!keep.py\nignored_dir/\ntarget/\n", encoding="utf-8")
    (mini / "keep.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    for rel in ("ignored.py", "ignored_dir/hidden.py", "node_modules/dep.py",
                "__pycache__/cache.py", "target/out.py", "factory/mod.pyc",
                ".DS_Store", ".coverage"):
        path = mini / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
    totals = module.count(mini)
    assert totals["backend"] == 2
    assert totals.total() == 2


def test_line_packing_detects_minified_sources(tmp_path):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("check_size", ROOT / "deploy/check-size.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.line_packing_violations(ROOT) == []

    (tmp_path / "factory").mkdir()
    (tmp_path / "web/static").mkdir(parents=True)
    (tmp_path / "factory/bad.py").write_text(
        "value = 1\n"
        "x = '" + "a" * 160 + "'; y = 2\n"
        "a = 1; b = 2; c = 3\n", encoding="utf-8")
    (tmp_path / "web/static/bad.js").write_text(
        "const ok = 1;\n"
        "const a = '" + "x" * 230 + "'; const b = 2;\n", encoding="utf-8")
    (tmp_path / "web/static/bad.css").write_text(
        ".a{color:red}\n"
        ".a{color:red}.b{color:blue}.c{color:green}.d{color:black}\n"
        ".a{color:red} .b{content:'" + "x" * 360 + "'}\n", encoding="utf-8")
    (tmp_path / "web/static/allowed.js").write_text(
        "for (let i = 0; i < 10; i++) { doThing('" + "x" * 220 + "') }\n"
        "const path = '" + ("M1 1;L2 2;" * 30) + "';\n"
        "const tpl = `" + ("a;b;" * 80) + "`;\n", encoding="utf-8")
    (tmp_path / "web/static/allowed.css").write_text(
        "@keyframes spin{0%{opacity:0}25%{opacity:.25}50%{opacity:.5}100%{opacity:1}}\n"
        ".icon{background:url(data:image/svg+xml;utf8,<svg>{}{}{}</svg>)}\n"
        ".icon{content:\"}.a{}.b{}.c{}\"}\n", encoding="utf-8")

    assert module.line_packing_violations(tmp_path) == [
        "factory/bad.py:2",
        "factory/bad.py:3",
        "web/static/bad.css:2",
        "web/static/bad.css:3",
        "web/static/bad.js:2",
    ]
    script = tmp_path / "deploy/check-size.py"
    script.parent.mkdir()
    script.write_text((ROOT / "deploy/check-size.py").read_text(encoding="utf-8"), encoding="utf-8")
    run = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                         capture_output=True, text=True, timeout=10)
    assert run.returncode != 0
    for violation in ("factory/bad.py:2", "web/static/bad.js:2", "web/static/bad.css:2"):
        assert violation in run.stdout



def test_long_line_ratchet_passes_at_cap_and_fails_above(tmp_path):
    import shutil
    import subprocess
    import sys

    script = tmp_path / "deploy/check-size.py"
    script.parent.mkdir()
    script.write_text((ROOT / "deploy/check-size.py").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "factory").mkdir()
    long_file = tmp_path / "factory/long.py"
    line = "# " + "x" * 139 + "\n"
    long_file.write_text(line * 344, encoding="utf-8")
    at_cap = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                            capture_output=True, text=True, timeout=10)
    assert at_cap.returncode == 0, at_cap.stdout + at_cap.stderr
    assert "factory/long.py:" not in at_cap.stdout
    long_file.write_text(line * 345, encoding="utf-8")
    above_cap = subprocess.run([sys.executable, str(script)], cwd=tmp_path,
                               capture_output=True, text=True, timeout=10)
    assert above_cap.returncode != 0
    assert "factory/long.py:1" in above_cap.stdout
    assert "factory/long.py:345" in above_cap.stdout


def test_docker_compose_local_trial_contract(tmp_path):
    data = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8"))
    pg = data["services"]["postgres"]
    assert pg["image"] == "postgres:16"
    assert pg["healthcheck"]["test"]

    factory = data["services"]["factory"]
    assert factory["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert factory["ports"] == ["127.0.0.1:8080:8080"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in factory["volumes"]
    env = factory["environment"]
    assert env["TF_RUNTIME"] == "docker"
    assert env["TF_LOCAL_HTTP"] == "1"
    assert env["TF_GATE_HOST"] == "factory"
    assert env["TF_DOCKER_NETWORK"] == "factory-gate"
    assert env["TF_ORIGINS"] == "http://localhost:8080"
    assert env["TF_PUBLIC_URL"] == "http://localhost:8080"
    for key in (
        "TF_DATABASE_URL",
        "TF_WORKER_SECRET",
        "TF_ADMIN_USER",
        "TF_ADMIN_PASSWORD",
        "TF_REPO",
        "TF_ALLOWED_LOGINS",
        "AGENT_IMAGE",
    ):
        assert key in env
    assert set(factory["networks"]) == {"default", "factory-gate"}
    net = data["networks"]["factory-gate"]
    assert net["name"] == "factory-gate"
    assert net["internal"] is True

    text = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    section = text[text.index("## Laptop trial with Docker Compose"):text.index("## Local K3s laptop quickstart")]
    blocks = re.findall(r"```sh\n(.*?)```", section, re.S)
    try_block = next(block for block in blocks if "deploy/try.sh" in block)
    subprocess.run(["sh", "-n"], input=try_block, text=True, check=True)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'printf "docker %s\\n" "$*" >> "$LOG"\n'
        "printf '4242\\n'\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    openssl = bin_dir / "openssl"
    openssl.write_text("#!/bin/sh\nprintf 'deadbeef\\n'\n", encoding="utf-8")
    openssl.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'printf "curl %s\\n" "$*" >> "$LOG"\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", LOG=str(log))
    env.pop("DOCKER_GID", None)
    export_block = next(
        block for block in blocks if "export TF_REPO=" in block
    ).replace("<tag>", "v1.0.0")
    probe = export_block + (
        '\nprintf "%s\\n" "$TF_REPO" "$TF_ALLOWED_LOGINS" "$TF_ADMIN_USER" '
        '"$IMAGE" "$AGENT_IMAGE" "$DOCKER_GID"'
    )
    exported = subprocess.run(["sh", "-c", probe], env=env,
                              capture_output=True, text=True, check=True)
    assert exported.stdout.splitlines() == [
        "your-org/your-repo",
        "your-github-login",
        "admin",
        "ghcr.io/curie-eng/tiny-factory-engine:v1.0.0",
        "ghcr.io/curie-eng/tiny-factory-worker:v1.0.0",
        "4242",
    ]
    calls = log.read_text(encoding="utf-8").splitlines()
    assert any(c.startswith("docker run ") and "--entrypoint stat" in c for c in calls)
    log.write_text("", encoding="utf-8")
    up_block = next(
        block for block in blocks
        if "docker compose -f deploy/docker-compose.yml up -d" in block
    )
    subprocess.run(["sh", "-c", up_block], env=env,
                   capture_output=True, text=True, check=True)
    assert log.read_text(encoding="utf-8").splitlines() == [
        "docker compose -f deploy/docker-compose.yml up -d",
        "curl -fsS http://localhost:8080/ready",
    ]


def _make_try_stubs(tmp_path: Path, origin_url: str) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    ctx_dir = tmp_path / "captured-ctx"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "docker %s\\n" "$*" >> "$LOG"\n'
        'if [ "${1:-}" = "run" ]; then\n'
        '  printf "%s" "${DOCKER_GID_LOOKUP_OUTPUT-991}"\n'
        '  exit "${DOCKER_GID_LOOKUP_STATUS:-0}"\n'
        'fi\n'
        'if [ "${1:-}" = "build" ]; then\n'
        '  shift; while [ $# -gt 1 ]; do shift; done\n'
        '  rm -rf "$CTX_DIR" && cp -r "$1" "$CTX_DIR"\n'
        "fi\n"
        'if [ "${1:-}" = "rmi" ]; then\n'
        '  exit "${DOCKER_RMI_STATUS:-0}"\n'
        "fi\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    git = bin_dir / "git"
    git.write_text(
        "#!/bin/sh\n"
        'printf "git %s\\n" "$*" >> "$LOG"\n'
        f'printf "%s\\n" "{origin_url}"\n',
        encoding="utf-8",
    )
    git.chmod(0o755)
    return bin_dir, ctx_dir


def _install_curl_stub(bin_dir: Path, log: Path) -> None:
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "curl %s\\n" "$*" >> "$LOG"\n'
        'out=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -o) out="$2"; shift 2 ;;\n'
        '    -*) shift ;;\n'
        '    *) shift ;;\n'
        '  esac\n'
        'done\n'
        'if [ "${CURL_STATUS:-0}" -ne 0 ]; then\n'
        '  printf "partial\\n" > "$out"\n'
        '  exit "$CURL_STATUS"\n'
        'fi\n'
        'printf "services:\\n  factory:\\n    image: test\\n" > "$out"\n',
        encoding="utf-8",
    )
    curl.chmod(0o755)


def _run_python_dockerfile_run(tmp_path, ctx_dir, dockerfile, pyproject_text=None,
                               pip_status=0):
    import sys

    steps = parse_instructions(dockerfile)
    runs = [step[4:] for step in steps if step.startswith("RUN ")]
    assert len(runs) == 1
    sandbox = tmp_path / "sandbox"
    if sandbox.exists():
        shutil.rmtree(sandbox)
    tmp_d = sandbox / "tmp-d"
    venv = sandbox / "opt-venv"
    apt_lists = sandbox / "var-lib-apt-lists"
    bin_dir = sandbox / "bin"
    for directory in (tmp_d, venv / "bin", apt_lists, bin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    for source in ctx_dir.iterdir():
        if source.is_file():
            shutil.copy2(source, tmp_d / source.name)
    if pyproject_text is not None:
        (tmp_d / "pyproject.toml").write_text(pyproject_text, encoding="utf-8")
    log = sandbox / "calls.log"
    pip = venv / "bin/pip"
    pip.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "pip %s\\n" "$*" >> "$LOG"\n'
        'if [ "${1:-}" = "uninstall" ]; then\n'
        '  printf "uninstall-self:%s\\n" "$(cat "$4")" >> "$LOG"\n'
        '  exit "${PIP_UNINSTALL_STATUS:-0}"\n'
        "fi\n"
        'exit "${PIP_INSTALL_STATUS:-0}"\n',
        encoding="utf-8",
    )
    pip.chmod(0o755)
    apt_get = bin_dir / "apt-get"
    apt_get.write_text(
        "#!/bin/sh\n"
        'printf "apt-get %s\\n" "$*" >> "$LOG"\n',
        encoding="utf-8",
    )
    apt_get.chmod(0o755)
    python = bin_dir / "python3"
    python.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'printf "python3 %s\\n" "$*" >> "$LOG"\n'
        'if [ "${1:-}" = "-m" ] && [ "${2:-}" = "venv" ]; then\n'
        '  mkdir -p "$3/bin"\n'
        "  exit 0\n"
        "fi\n"
        f"exec {shlex.quote(sys.executable)} \"$@\"\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    command = (
        runs[0]
        .replace("/tmp/d", str(tmp_d))
        .replace("/opt/venv", str(venv))
        .replace("/var/lib/apt/lists", str(apt_lists))
    )
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        LOG=str(log),
        PIP_UNINSTALL_STATUS=str(pip_status),
    )
    result = subprocess.run(["sh", "-c", command], env=env,
                            capture_output=True, text=True, timeout=10)
    return result, log.read_text(encoding="utf-8")


def _run_uv_dockerfile_run(tmp_path, ctx_dir, dockerfile, uname_m="x86_64"):
    import hashlib
    import sys

    steps = parse_instructions(dockerfile)
    runs = [step[4:] for step in steps if step.startswith("RUN ")]
    assert len(runs) == 1
    sandbox = tmp_path / "uv-sandbox"
    if sandbox.exists():
        shutil.rmtree(sandbox)
    tmp_d = sandbox / "tmp-d"
    venv = sandbox / "opt-venv"
    uv_python = sandbox / "opt-uv-python"
    apt_lists = sandbox / "var-lib-apt-lists"
    agent_cache = sandbox / "home-agent-cache"
    bin_dir = sandbox / "bin"
    for directory in (tmp_d, venv, uv_python, apt_lists, agent_cache, bin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    replacements = [
        ("/tmp/d", str(tmp_d)),
        ("/opt/venv", str(venv)),
        ("/opt/uv-python", str(uv_python)),
        ("/var/lib/apt/lists", str(apt_lists)),
        ("/home/agent/.cache/uv", str(agent_cache / "uv")),
        ("/usr/local/bin", str(bin_dir)),
    ]

    def apply_replacements(text):
        for old, new in replacements:
            text = text.replace(old, new)
        return text

    for step in steps:
        if not step.startswith("COPY "):
            continue
        copy_args = shlex.split(step[5:])
        dest = apply_replacements(copy_args[-1])
        sources = copy_args[:-1]
        if sources == ["."]:
            for source in sorted(ctx_dir.rglob("*")):
                if source.is_file():
                    target = Path(dest) / source.relative_to(ctx_dir)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
        else:
            for source_name in sources:
                source_name = source_name.rstrip("*")
                if source_name:
                    shutil.copy2(ctx_dir / source_name, Path(dest) / source_name)
    log = sandbox / "calls.log"

    def write_stub(name, body):
        stub = bin_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
        return stub

    write_stub("apt-get", "#!/bin/sh\nprintf 'apt-get %s\\n' \"$*\" >> \"$LOG\"\n")
    write_stub("uname", "#!/bin/sh\nprintf '%s\\n' \"${UNAME_M:-x86_64}\"\n")
    write_stub(
        "curl",
        "#!/bin/sh\n"
        "set -eu\n"
        "printf 'curl %s\\n' \"$*\" >> \"$LOG\"\n"
        "out=''\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -o) out=\"$2\"; shift 2 ;;\n"
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        "printf 'fake-uv-tarball\\n' > \"$out\"\n",
    )
    uv_body = (
        "#!/bin/sh\n"
        "set -eu\n"
        "printf 'uv %s\\n' \"$*\" >> \"$LOG\"\n"
        "venv_dir=${UV_PROJECT_ENVIRONMENT:?}\n"
        "mkdir -p \"$venv_dir/bin\"\n"
        "py_home=$(\"$REAL_PYTHON\" -c 'import sys; print(sys.base_prefix + \"/bin\")')\n"
        "py_ver=$(\"$REAL_PYTHON\" -c 'import platform; print(platform.python_version())')\n"
        "printf 'home = %s\\ninclude-system-site-packages = false\\nversion = %s\\n' \"$py_home\" \"$py_ver\" > \"$venv_dir/pyvenv.cfg\"\n"
        "ln -sf \"$REAL_PYTHON\" \"$venv_dir/bin/python\"\n"
        "pure=$(\"$venv_dir/bin/python\" -c 'import sysconfig; print(sysconfig.get_paths()[\"purelib\"])')\n"
        "mkdir -p \"$pure\"\n"
    )
    write_stub(
        "tar",
        "#!/bin/sh\n"
        "set -eu\n"
        "printf 'tar %s\\n' \"$*\" >> \"$LOG\"\n"
        "dest=''\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -C) dest=\"$2\"; shift 2 ;;\n"
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        "a=$(uname -m)\n"
        "mkdir -p \"$dest/uv-$a-unknown-linux-gnu\"\n"
        "cp \"$UV_STUB_SOURCE\" \"$dest/uv-$a-unknown-linux-gnu/uv\"\n"
        "chmod 755 \"$dest/uv-$a-unknown-linux-gnu/uv\"\n",
    )
    uv_source = sandbox / "uv-stub-source"
    uv_source.write_text(uv_body, encoding="utf-8")
    uv_source.chmod(0o755)
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        LOG=str(log),
        REAL_PYTHON=sys.executable,
        UV_STUB_SOURCE=str(uv_source),
        UNAME_M=uname_m,
    )
    for step in steps:
        if step.startswith("ENV "):
            for pair in shlex.split(step[4:]):
                if "=" in pair:
                    key, value = pair.split("=", 1)
                    value = value.replace("$PATH", os.environ["PATH"])
                    env[key] = apply_replacements(value)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    command = apply_replacements(runs[0])
    fake_digest = hashlib.sha256(b"fake-uv-tarball\n").hexdigest()
    command = command.replace(
        "5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9", fake_digest
    ).replace(
        "8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef", fake_digest
    )
    result = subprocess.run(["sh", "-c", command], env=env,
                            capture_output=True, text=True, timeout=30)
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    return result, calls, venv



def test_try_script_standalone_curl_install(tmp_path):
    script_text = (ROOT / "deploy/try.sh").read_text(encoding="utf-8")
    cases = [
        ("explicit", "TF_TRY_DIR", "state $HOME `id` \"dq\" 'sq'", "latest", "main"),
        ("xdg", "XDG_STATE_HOME", "xdg state", "v1.2.3", "v1.2.3"),
        ("home", "HOME", "home", "latest", "main"),
    ]
    for name, var, dirname, release_tag, expected_ref in cases:
        case = tmp_path / name
        repo = case / "repo"
        repo.mkdir(parents=True)
        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        (repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
        (repo / "sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (repo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        bin_dir, ctx_dir = _make_try_stubs(case, "https://github.com/acme/standalone.git")
        log = case / "calls.log"
        _install_curl_stub(bin_dir, log)
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            LOG=str(log),
            CTX_DIR=str(ctx_dir),
            RELEASE_TAG=release_tag,
            CURL_STATUS="0",
            TF_ADMIN_PASSWORD="test-password",
            TF_WORKER_SECRET="s" * 32,
        )
        for key in ("TF_TRY_DIR", "XDG_STATE_HOME", "ENV_FILE"):
            env.pop(key, None)
        env[var] = str(case / dirname)
        if var != "HOME":
            env["HOME"] = str(case / "home-unused")
        if var == "TF_TRY_DIR":
            state = case / dirname
        elif var == "XDG_STATE_HOME":
            state = case / dirname / "tiny-factory"
        else:
            state = case / dirname / ".local/state/tiny-factory"
        res = subprocess.run(["sh", "-s", "--", "--no-up", str(repo)], input=script_text,
                             cwd=repo, env=env, capture_output=True, text=True, timeout=10)
        assert res.returncode == 0, res.stderr
        compose_file = state / "docker-compose.yml"
        env_file = state / ".env.try"
        assert (state.stat().st_mode & 0o777) == 0o700
        assert compose_file.is_file()
        assert (env_file.stat().st_mode & 0o777) == 0o600
        assert sorted(p.name for p in repo.iterdir()) == [
            "README.md", "docker-compose.yml", "requirements.txt", "sh"
        ]
        assert (repo / "docker-compose.yml").read_text(encoding="utf-8") == "services: {}\n"
        calls = log.read_text(encoding="utf-8").splitlines()
        expected_url = f"https://raw.githubusercontent.com/curie-eng/tiny-factory/{expected_ref}/deploy/docker-compose.yml"
        assert any(c.startswith(f"curl -fsSL {expected_url} -o ") for c in calls)
        expected_image = "tiny-factory-worker-standalone:local"
        assert any(c.startswith(f"docker build -t {expected_image} ") for c in calls)
        assert not any(c.startswith("docker compose") for c in calls)
        teardown = next(line[len("Teardown: "):] for line in res.stdout.splitlines()
                        if line.startswith("Teardown: "))
        env_q = shell_quote(str(env_file))
        compose_q = shell_quote(str(compose_file))
        state_q = shell_quote(str(state))
        image_q = shell_quote(expected_image)
        assert teardown == (
            f"docker compose --env-file {env_q} -f {compose_q} down -v; "
            f"docker rmi {image_q} 2>/dev/null || true; "
            f"rm -f -- {env_q} {compose_q} && "
            f"{{ rmdir {state_q} 2>/dev/null || true; }}"
        )
        assert "rm -rf" not in teardown
        keep = state / "keep.txt"
        if name == "explicit":
            keep.write_text("unrelated\n", encoding="utf-8")
        log.write_text("", encoding="utf-8")
        env["DOCKER_RMI_STATUS"] = "1"
        executed = subprocess.run(["sh", "-c", teardown], env=env,
                                  capture_output=True, text=True, timeout=10)
        assert executed.returncode == 0, executed.stderr
        assert not env_file.exists() and not compose_file.exists()
        if name == "explicit":
            assert keep.read_text(encoding="utf-8") == "unrelated\n"
            assert state.is_dir()
            env_file.mkdir()
            compose_file.write_text("services: {}\n", encoding="utf-8")
            log.write_text("", encoding="utf-8")
            failed = subprocess.run(["sh", "-c", teardown], env=env,
                                    capture_output=True, text=True, timeout=10)
            assert failed.returncode != 0
            assert keep.read_text(encoding="utf-8") == "unrelated\n"
        else:
            assert not state.exists()
        teardown_calls = log.read_text(encoding="utf-8").splitlines()
        assert teardown_calls[0] == (
            f"docker compose --env-file {env_file} -f {compose_file} down -v"
        )
        assert teardown_calls[1] == f"docker rmi {expected_image}"
        assert (repo / "docker-compose.yml").read_text(encoding="utf-8") == "services: {}\n"


def test_try_script_python_src_and_self_uninstall(tmp_path):
    script = ROOT / "deploy/try.sh"
    repo = tmp_path / "iniconfig"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "Iniconfig"\nversion = "1.0.0"\nrequires-python = ">=3.13"\ndependencies = ["pytest>=8"]\n',
        encoding="utf-8",
    )
    (repo / "src").mkdir()
    (repo / "src/iniconfig.py").write_text("def parse():\n    return 1\n", encoding="utf-8")
    bin_dir, ctx_dir = _make_try_stubs(tmp_path, "https://github.com/acme/iniconfig.git")
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        LOG=str(tmp_path / "calls.log"),
        CTX_DIR=str(ctx_dir),
        ENV_FILE=str(tmp_path / ".env.try"),
    )
    env.pop("AGENT_IMAGE", None)
    res = subprocess.run([str(script), "--no-up", str(repo)], env=env,
                         capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    assert sorted(p.name for p in ctx_dir.iterdir()) == [
        "Dockerfile", "copy_manifests.py", "pyproject.toml"
    ]
    dockerfile = (ctx_dir / "Dockerfile").read_text(encoding="utf-8")
    steps = parse_instructions(dockerfile)
    assert "ENV PYTHONPATH=src" in steps
    assert not (ctx_dir / "src").exists()
    executed, calls, venv = _run_uv_dockerfile_run(tmp_path, ctx_dir, dockerfile)
    assert executed.returncode == 0, executed.stderr
    uv_calls = [line for line in calls.splitlines() if line.startswith("uv ")]
    assert uv_calls == [
        "uv sync --no-install-workspace --all-extras --all-groups --python 3.13"
    ]
    assert "pip " not in calls
    assert ": OK" in executed.stdout
    executed_arm, arm_calls, _arm_venv = _run_uv_dockerfile_run(
        tmp_path, ctx_dir, dockerfile, uname_m="aarch64"
    )
    assert executed_arm.returncode == 0, executed_arm.stderr
    assert ": OK" in executed_arm.stdout
    assert "uv sync --no-install-workspace --all-extras --all-groups --python 3.13" in arm_calls

    req_repo = tmp_path / "reqsrc"
    req_repo.mkdir()
    (req_repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
    (req_repo / "src").mkdir()
    req_ctx = tmp_path / "req-ctx"
    req_res = subprocess.run(
        [str(script), "--no-up", str(req_repo)],
        env=dict(env, CTX_DIR=str(req_ctx), ENV_FILE=str(tmp_path / ".env.req")),
        capture_output=True, text=True, timeout=10,
    )
    assert req_res.returncode == 0, req_res.stderr
    req_dockerfile = (req_ctx / "Dockerfile").read_text(encoding="utf-8")
    assert "ENV PYTHONPATH=src" in parse_instructions(req_dockerfile)
    req_run, req_calls = _run_python_dockerfile_run(tmp_path, req_ctx, req_dockerfile)
    assert req_run.returncode == 0, req_run.stderr
    assert "pip install --no-cache-dir -r " in req_calls
    assert "pip uninstall" not in req_calls



def test_try_script_warns_on_remote_docker_host(tmp_path):
    script = ROOT / "deploy/try.sh"
    for index, host in enumerate(("ssh://user@remote-host", "tcp://10.0.0.5:2376")):
        case = tmp_path / str(index)
        repo = case / "plain"
        repo.mkdir(parents=True)
        (repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
        bin_dir, ctx_dir = _make_try_stubs(case, "https://github.com/acme/plain.git")
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            LOG=str(case / "calls.log"),
            CTX_DIR=str(ctx_dir),
            ENV_FILE=str(case / ".env.try"),
            DOCKER_HOST=host,
        )
        res = subprocess.run([str(script), "--no-up", str(repo)], env=env,
                             capture_output=True, text=True, timeout=10)
        assert res.returncode == 0, res.stderr
        assert "DOCKER_HOST" in res.stderr
        assert host in res.stderr
        assert "remote" in res.stderr.lower()
        assert "Open http://localhost:8080" not in res.stdout
        open_line = next(line for line in res.stdout.splitlines() if line.startswith("Open "))
        assert host in open_line and "remote Docker host" in open_line

    local_case = tmp_path / "local"
    local_repo = local_case / "plain"
    local_repo.mkdir(parents=True)
    (local_repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
    bin_dir, ctx_dir = _make_try_stubs(local_case, "https://github.com/acme/plain.git")
    local_env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        LOG=str(local_case / "calls.log"),
        CTX_DIR=str(ctx_dir),
        ENV_FILE=str(local_case / ".env.try"),
        DOCKER_HOST="unix:///var/run/docker.sock",
    )
    local_res = subprocess.run([str(script), "--no-up", str(local_repo)], env=local_env,
                               capture_output=True, text=True, timeout=10)
    assert local_res.returncode == 0, local_res.stderr
    assert "DOCKER_HOST is set" not in local_res.stderr
    assert "Open http://localhost:8080" in local_res.stdout


def test_deployment_docs_laptop_teardown_is_copy_pasteable(tmp_path):
    text = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    section = text[text.index("## Laptop trial with Docker Compose"):text.index("## Local K3s laptop quickstart")]
    blocks = re.findall(r"```sh\n(.*?)```", section, re.S)
    block = next(b for b in blocks if "docker-compose.yml down -v" in b)
    assert "$ENV_FILE" not in block and "$COMPOSE_FILE" not in block
    assert "~/.local/state/tiny-factory/.env.try" in block
    assert "~/.local/state/tiny-factory/docker-compose.yml" in block
    assert "rmdir ~/.local/state/tiny-factory 2>/dev/null || true" in block
    assert "docker rmi" not in block
    home = tmp_path / "home"
    state = home / ".local/state/tiny-factory"
    state.mkdir(parents=True)
    env_file = state / ".env.try"
    compose_file = state / "docker-compose.yml"
    env_file.write_text("TF_ADMIN_PASSWORD=secret\n", encoding="utf-8")
    compose_file.write_text("services: {}\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$LOG"\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    env = dict(
        os.environ,
        HOME=str(home),
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        LOG=str(log),
    )
    res = subprocess.run(["sh", "-c", block], env=env,
                         capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    assert log.read_text(encoding="utf-8").splitlines() == [
        "compose --env-file "
        f"{home}/.local/state/tiny-factory/.env.try -f "
        f"{home}/.local/state/tiny-factory/docker-compose.yml down -v"
    ]
    assert not env_file.exists() and not compose_file.exists()
    assert not state.exists()


def test_try_script_standalone_compose_download_failure(tmp_path):
    script_text = (ROOT / "deploy/try.sh").read_text(encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    bin_dir, ctx_dir = _make_try_stubs(tmp_path, "https://github.com/acme/standalone.git")
    log = tmp_path / "calls.log"
    _install_curl_stub(bin_dir, log)
    state = tmp_path / "state"
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        LOG=str(log),
        CTX_DIR=str(ctx_dir),
        TF_TRY_DIR=str(state),
        RELEASE_TAG="latest",
        CURL_STATUS="22",
        TF_ADMIN_PASSWORD="test-password",
        TF_WORKER_SECRET="s" * 32,
    )
    env.pop("XDG_STATE_HOME", None)
    env.pop("ENV_FILE", None)
    res = subprocess.run(["sh", "-s", "--", str(repo)], input=script_text,
                         cwd=repo, env=env, capture_output=True, text=True, timeout=10)
    assert res.returncode != 0
    assert "Failed to download docker-compose.yml" in res.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert any(c.startswith("curl -fsSL ") for c in calls)
    assert not any(c.startswith("docker compose") for c in calls)
    assert not (state / "docker-compose.yml").exists()
    assert not (state / ".env.try").exists()
    assert list(state.iterdir()) == []
    assert sorted(p.name for p in repo.iterdir()) == ["README.md"]


def test_try_script_builds_local_manifest_only_worker_images(tmp_path):
    script = ROOT / "deploy/try.sh"
    assert script.is_file() and os.access(script, os.X_OK)
    lines = script.read_text(encoding="utf-8").splitlines()
    assert all(len(line) <= 140 for line in lines)

    cases = [
        ("go", {"go.mod": "module example\n", "go.sum": ""}, "main.go", "go mod download", "git@github.com:acme/Go-App.git", "acme/Go-App", "go-app"),
        ("rust", {"Cargo.toml": "[package]\nname='x'\n", "Cargo.lock": ""}, "src/main.rs", "cargo fetch --locked", "https://github.com/acme/rust_svc.git", "acme/rust_svc", "rust-svc"),
        ("node", {"package.json": "{}\n", "package-lock.json": "{}\n"}, "index.js", "npm ci --ignore-scripts", "https://github.com/acme/web-ui", "acme/web-ui", "web-ui"),
        ("python-req", {"requirements.txt": "pytest==8.0.0\n"}, "app.py", "pip install --no-cache-dir -r /tmp/d/requirements.txt", "ssh://git@github.com/acme/py-api.git", "acme/py-api", "py-api"),
        ("python-toml", {"pyproject.toml": "[project]\nname='p'\ndependencies=['pytest>=8']\n"}, "pkg/mod.py", "uv sync --no-install-workspace --all-extras --all-groups --python 3.11", "https://github.com/acme/py-lib.git", "acme/py-lib", "py-lib"),
    ]
    for name, manifests, source_file, expected_cmd, origin_url, expected_repo, expected_slug in cases:
        case_dir = tmp_path / name
        repo = case_dir / "repo"
        repo.mkdir(parents=True)
        for rel, content in manifests.items():
            (repo / rel).write_text(content, encoding="utf-8")
        src = repo / source_file
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text("SECRET_SOURCE = 1\n", encoding="utf-8")
        (repo / "secret.txt").write_text("do-not-copy\n", encoding="utf-8")
        bin_dir, ctx_dir = _make_try_stubs(case_dir, origin_url)
        env_file = case_dir / ".env.try"
        log = case_dir / "calls.log"
        supplied_pw = "super-secret-pw-123"
        supplied_secret = "a" * 64
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            LOG=str(log),
            CTX_DIR=str(ctx_dir),
            ENV_FILE=str(env_file),
            RELEASE_TAG="v0.8.1",
            TF_ADMIN_PASSWORD=supplied_pw,
            TF_WORKER_SECRET=supplied_secret,
        )
        res = subprocess.run([str(script), "--no-up", str(repo)], env=env, check=True,
                             capture_output=True, text=True, timeout=10)
        assert supplied_pw not in res.stdout + res.stderr
        assert supplied_secret not in res.stdout + res.stderr
        calls = log.read_text(encoding="utf-8").splitlines()
        expected_image = f"tiny-factory-worker-{expected_slug}:local"
        assert any(c.startswith(f"docker build -t {expected_image} ") for c in calls)
        assert not any(c.startswith("docker push") for c in calls)
        assert not any(c.startswith("docker compose") for c in calls)
        ctx_files = sorted(p.name for p in ctx_dir.iterdir())
        expected_files = sorted(["Dockerfile", *(["copy_manifests.py", "pyproject.toml"] if name == "python-toml" else manifests.keys())])
        assert ctx_files == expected_files
        dockerfile = (ctx_dir / "Dockerfile").read_text(encoding="utf-8")
        dockerfile_steps = parse_instructions(dockerfile)
        assert dockerfile.startswith("FROM ghcr.io/curie-eng/tiny-factory-worker:v0.8.1\n")
        assert any(expected_cmd in step for step in dockerfile_steps)
        assert "USER agent" in dockerfile
        assert 'ENTRYPOINT ["python3", "/app/factory/worker.py"]' in dockerfile
        assert (env_file.stat().st_mode & 0o777) == 0o600
        parsed = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines())
        assert parsed["TF_REPO"] == expected_repo
        assert parsed["AGENT_IMAGE"] == expected_image
        assert parsed["IMAGE"] == "ghcr.io/curie-eng/tiny-factory-engine:v0.8.1"
        assert len(parsed["TF_WORKER_SECRET"]) >= 32
        assert parsed["TF_ADMIN_USER"] == "admin"
        assert parsed["TF_ALLOWED_LOGINS"] == "admin"


def test_try_script_fallback_and_compose_up(tmp_path):
    script = ROOT / "deploy/try.sh"
    repo = tmp_path / "plain"
    repo.mkdir()
    (repo / "README.md").write_text("# Hello\n", encoding="utf-8")
    bin_dir, ctx_dir = _make_try_stubs(tmp_path, "https://github.com/acme/plain.git")
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\nprintf 'curl %s\\n' \"$*\" >> \"$LOG\"\nexit 99\n", encoding="utf-8")
    curl.chmod(0o755)
    env_file = tmp_path / ".env.try"
    log = tmp_path / "calls.log"
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        LOG=str(log),
        CTX_DIR=str(ctx_dir),
        ENV_FILE=str(env_file),
        RELEASE_TAG="v0.9.0",
    )
    env.pop("AGENT_IMAGE", None)
    res = subprocess.run([str(script), str(repo)], env=env,
                         capture_output=True, text=True, timeout=10)
    assert res.returncode != 0
    assert "AGENT_IMAGE=<image> deploy/try.sh" in res.stderr
    assert "docs/WORKERS.md" in res.stderr
    assert "Open " not in res.stdout
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    assert not any(c.startswith("curl ") for c in calls)
    assert not any(c.startswith("docker build") for c in calls)
    assert not any(c.startswith("docker compose") for c in calls)
    assert not env_file.exists()

    help_res = subprocess.run([str(script), "--help"], capture_output=True, text=True, timeout=10)
    assert help_res.returncode == 0 and "Usage:" in help_res.stdout
    bad_dir = subprocess.run([str(script), str(tmp_path / "missing")], capture_output=True, text=True, timeout=10)
    assert bad_dir.returncode != 0 and "Not a directory" in bad_dir.stderr



def test_try_script_uses_container_socket_group(tmp_path):
    script = ROOT / "deploy/try.sh"
    repo = tmp_path / "plain"
    repo.mkdir()
    (repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
    bin_dir, ctx_dir = _make_try_stubs(tmp_path, "https://github.com/acme/plain.git")
    host_stat = bin_dir / "stat"
    host_stat.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    host_stat.chmod(0o755)
    env_file = tmp_path / ".env.try"
    log = tmp_path / "calls.log"
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", LOG=str(log),
               CTX_DIR=str(ctx_dir), ENV_FILE=str(env_file), RELEASE_TAG="v0.9.1")
    env.pop("DOCKER_GID", None)
    subprocess.run([str(script), "--no-up", str(repo)], env=env, check=True,
                   capture_output=True, text=True, timeout=10)
    parsed = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines())
    assert parsed["DOCKER_GID"] == "991"
    calls = log.read_text(encoding="utf-8").splitlines()
    assert any(c.startswith("docker run ") and "--entrypoint stat" in c for c in calls)


def test_try_script_keeps_supplied_docker_gid(tmp_path):
    script = ROOT / "deploy/try.sh"
    repo = tmp_path / "plain"
    repo.mkdir()
    (repo / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
    bin_dir, ctx_dir = _make_try_stubs(tmp_path, "https://github.com/acme/plain.git")
    env_file = tmp_path / ".env.try"
    log = tmp_path / "calls.log"
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", LOG=str(log),
               CTX_DIR=str(ctx_dir), ENV_FILE=str(env_file), RELEASE_TAG="v0.9.1",
               DOCKER_GID="1234")
    subprocess.run([str(script), "--no-up", str(repo)], env=env, check=True,
                   capture_output=True, text=True, timeout=10)
    parsed = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines())
    assert parsed["DOCKER_GID"] == "1234"
    calls = log.read_text(encoding="utf-8").splitlines()
    assert not any(c.startswith("docker run ") for c in calls)


def test_try_script_stops_when_socket_group_unknown(tmp_path):
    script = ROOT / "deploy/try.sh"
    for index, (output, status) in enumerate((("", "1"), ("not-a-number", "0"))):
        case = tmp_path / str(index)
        repo = case / "plain"
        repo.mkdir(parents=True)
        bin_dir, ctx_dir = _make_try_stubs(case, "https://github.com/acme/plain.git")
        log = case / "calls.log"
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", LOG=str(log),
                   CTX_DIR=str(ctx_dir), ENV_FILE=str(case / ".env.try"),
                   RELEASE_TAG="v0.9.1", DOCKER_GID_LOOKUP_OUTPUT=output,
                   DOCKER_GID_LOOKUP_STATUS=status)
        env.pop("DOCKER_GID", None)
        res = subprocess.run([str(script), str(repo)], env=env,
                             capture_output=True, text=True, timeout=10)
        assert res.returncode != 0
        assert "DOCKER_GID" in res.stderr
        calls = log.read_text(encoding="utf-8").splitlines()
        assert not any(c.startswith("docker compose") for c in calls)
        assert "Open http://localhost:8080" not in res.stdout


def test_try_script_pyproject_deps_and_closing_message(tmp_path):
    import sys

    script = ROOT / "deploy/try.sh"
    toml = (
        '[project]\n'
        'name = "demo"\n'
        'version = "1.0.0"\n'
        'requires-python = ">=3.13"\n'
        'dependencies = ["click>=8"]\n'
    )
    repo = tmp_path / "py"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(toml, encoding="utf-8")
    bin_dir, ctx_dir = _make_try_stubs(tmp_path, "https://github.com/acme/py.git")
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
               LOG=str(tmp_path / "calls.log"), CTX_DIR=str(ctx_dir), ENV_FILE=str(tmp_path / ".env.try"))
    env.pop("AGENT_IMAGE", None)
    res = subprocess.run([str(script), "--no-up", str(repo)], env=env, check=True,
                         capture_output=True, text=True, timeout=10)
    assert sorted(p.name for p in ctx_dir.iterdir()) == ["Dockerfile", "copy_manifests.py", "pyproject.toml"]
    dockerfile = (ctx_dir / "Dockerfile").read_text(encoding="utf-8")
    executed, calls, _venv = _run_uv_dockerfile_run(tmp_path, ctx_dir, dockerfile)
    assert executed.returncode == 0, executed.stderr
    assert "uv sync --no-install-workspace --all-extras --all-groups --python 3.13" in calls
    for phrase in ("/admin", "ticket source", "code host", "model", "labels", "People", "tiny-factory.yaml"):
        assert phrase in res.stdout

    copier = ctx_dir / "copy_manifests.py"

    def run_copier(content, dirname):
        case = tmp_path / dirname
        case.mkdir()
        out_ctx = case / "ctx"
        out_ctx.mkdir()
        (case / "pyproject.toml").write_text(content, encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(copier), str(case), str(out_ctx)],
            capture_output=True, text=True, timeout=10,
        ), out_ctx

    for spec, expected in (
        ('[project]\nrequires-python = ">=3.13"\n', "3.13"),
        ('[project]\nrequires-python = ">3.12.1"\n', "3.12"),
        ('[project]\nrequires-python = ">=3.11,<3.14"\n', "3.11"),
        ('[project]\nrequires-python = ">=3.10"\n', "3.11"),
        ('[project]\nrequires-python = "<4"\n', "3.11"),
        ('[project]\nrequires-python = ">=3"\n', "3.11"),
        ('[project]\nrequires-python = "!=3.11"\n', "3.12"),
        ('[project]\nrequires-python = "==3.13.*"\n', "3.13"),
        ('[project]\nrequires-python = "~=3.13"\n', "3.13"),
        ('[project]\ndependencies = ["click>=8"]\n', "3.11"),
    ):
        parsed, _out = run_copier(spec, f"minor-{expected}-{abs(hash(spec)) % 100000}")
        assert parsed.returncode == 0, parsed.stderr
        assert parsed.stdout.split()[0] == expected

    for bad in (
        '[project]\nrequires-python = ">=banana"\n',
        '[project\ndependencies = [\n',
        '[project]\nrequires-python = 3.13\n',
        '[project]\nrequires-python = "==3.10.*"\n',
        '[project]\nrequires-python = ">=3.13,<3.13"\n',
        '[project]\nrequires-python = "<3.11"\n',
        '[project]\nrequires-python = ">=4"\n',
        '[project]\nrequires-python = "==3.13.*,==3.12.*"\n',
    ):
        parsed, _out = run_copier(bad, f"bad-{abs(hash(bad)) % 100000}")
        assert parsed.returncode != 0, bad

    lock_repo = tmp_path / "lockrepo"
    lock_repo.mkdir()
    (lock_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0.0"\nrequires-python = ">=3.13"\ndependencies = ["click>=8"]\n',
        encoding="utf-8",
    )
    (lock_repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    lock_ctx = tmp_path / "lock-ctx"
    subprocess.run([str(script), "--no-up", str(lock_repo)],
                   env=dict(env, CTX_DIR=str(lock_ctx), ENV_FILE=str(tmp_path / ".env.lock")),
                   check=True, capture_output=True, text=True, timeout=10)
    assert (lock_ctx / "uv.lock").is_file()
    lock_dockerfile = (lock_ctx / "Dockerfile").read_text(encoding="utf-8")
    lock_run, lock_calls, _lock_venv = _run_uv_dockerfile_run(tmp_path, lock_ctx, lock_dockerfile)
    assert lock_run.returncode == 0, lock_run.stderr
    assert "uv sync --frozen --no-install-workspace --python 3.13" in lock_calls
    assert "--all-extras" not in lock_calls

    both_repo = tmp_path / "both"
    both_repo.mkdir()
    (both_repo / "requirements.txt").write_text("from-req==1.0\n", encoding="utf-8")
    (both_repo / "pyproject.toml").write_text('[project]\ndependencies = ["from-toml==2.0"]\n', encoding="utf-8")
    both_ctx = tmp_path / "both-ctx"
    subprocess.run([str(script), "--no-up", str(both_repo)],
                   env=dict(env, CTX_DIR=str(both_ctx), ENV_FILE=str(tmp_path / ".env.both")),
                   check=True, capture_output=True, text=True, timeout=10)
    assert sorted(p.name for p in both_ctx.iterdir()) == ["Dockerfile", "requirements.txt"]
    assert (both_ctx / "requirements.txt").read_text(encoding="utf-8") == "from-req==1.0\n"



def test_try_script_preserves_agent_image(tmp_path):
    script = ROOT / "deploy/try.sh"
    for name, with_manifest in (("manifest", True), ("plain", False)):
        case = tmp_path / name
        repo = case / "repo"
        repo.mkdir(parents=True)
        if with_manifest:
            (repo / "pyproject.toml").write_text(
                '[project]\nname = "demo"\ndependencies = ["click>=8"]\n', encoding="utf-8")
        bin_dir, ctx_dir = _make_try_stubs(case, "https://github.com/acme/demo.git")
        env_file = case / ".env.try"
        log = case / "calls.log"
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            LOG=str(log),
            CTX_DIR=str(ctx_dir),
            ENV_FILE=str(env_file),
            RELEASE_TAG="v0.9.0",
            AGENT_IMAGE="registry.example/custom:v1",
        )
        res = subprocess.run([str(script), str(repo)], env=env,
                             capture_output=True, text=True, timeout=10)
        assert res.returncode == 0, res.stderr
        calls = log.read_text(encoding="utf-8").splitlines()
        assert not any(c.startswith("docker build") for c in calls)
        assert any(
            c == f"docker compose --env-file {env_file} -f {ROOT / 'deploy/docker-compose.yml'} up -d"
            for c in calls
        )
        assert not ctx_dir.exists()
        parsed = dict(line.split("=", 1) for line in env_file.read_text(encoding="utf-8").splitlines())
        assert parsed["AGENT_IMAGE"] == "registry.example/custom:v1"


def _write_workspace(repo, dotted=False):
    repo.mkdir(parents=True, exist_ok=True)
    if dotted:
        root_toml = (
            'tool.uv.workspace.members = [\n'
            '  "packages/*",  # every package\n'
            ']\n'
            'tool.uv.workspace.exclude = ["packages/excluded"]\n'
            '[project]\n'
            'name = "root"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.13"\n'
            'dependencies = ["aci-protocol"]\n'
        )
    else:
        root_toml = (
            '[project]\n'
            'name = "root"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.13"\n'
            'dependencies = ["aci-protocol"]\n'
            '[tool.uv.workspace]\n'
            'members = [\n'
            '  "packages/*",  # every package\n'
            ']\n'
            'exclude = [\n'
            '  "packages/excluded/",\n'
            ']\n'
        )
    (repo / "pyproject.toml").write_text(root_toml, encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    for member in ("aci-protocol", "other", "excluded"):
        pkg = repo / "packages" / member / "pyproject.toml"
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_text(f'[project]\nname = "{member}"\nversion = "0.1.0"\n', encoding="utf-8")
    src = repo / "packages" / "aci-protocol" / "src" / "aci_protocol"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("MARKER = 'aci-src'\n", encoding="utf-8")
    other_pkg = repo / "packages" / "other" / "otherpkg"
    other_pkg.mkdir(parents=True)
    (other_pkg / "__init__.py").write_text("MARKER = 'other-flat'\n", encoding="utf-8")
    excluded_pkg = repo / "packages" / "excluded" / "excludedpkg"
    excluded_pkg.mkdir(parents=True)
    (excluded_pkg / "__init__.py").write_text("MARKER = 'excluded'\n", encoding="utf-8")
    (repo / "secret.txt").write_text("do-not-copy\n", encoding="utf-8")
    root_pkg = repo / "src" / "rootpkg"
    root_pkg.mkdir(parents=True)
    (root_pkg / "__init__.py").write_text("MARKER = 'root-src'\n", encoding="utf-8")


def _symlink_escape(repo):
    outside = repo.parent / "outside-pkg"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "pyproject.toml").write_text('[project]\nname = "evil"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "packages" / "evil").symlink_to(outside, target_is_directory=True)


def _dotdot_escape(repo):
    outside = repo.parent / "outside-pkg"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "pyproject.toml").write_text('[project]\nname = "evil"\nversion = "0.1.0"\n', encoding="utf-8")
    toml = (repo / "pyproject.toml").read_text(encoding="utf-8").replace('"packages/*"', '"../outside-pkg"')
    (repo / "pyproject.toml").write_text(toml, encoding="utf-8")


def test_try_script_uv_workspace(tmp_path):
    import sys

    script = ROOT / "deploy/try.sh"
    for name, dotted in (("table", False), ("dotted", True)):
        case = tmp_path / name
        repo = case / "repo"
        _write_workspace(repo, dotted=dotted)
        bin_dir, ctx_dir = _make_try_stubs(case, "https://github.com/acme/ws.git")
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            LOG=str(case / "calls.log"),
            CTX_DIR=str(ctx_dir),
            ENV_FILE=str(case / ".env.try"),
        )
        env.pop("AGENT_IMAGE", None)
        res = subprocess.run([str(script), "--no-up", str(repo)], env=env,
                             capture_output=True, text=True, timeout=10)
        assert res.returncode == 0, res.stderr
        copied = sorted(
            p.relative_to(ctx_dir).as_posix()
            for p in ctx_dir.rglob("*") if p.is_file()
        )
        assert copied == [
            "Dockerfile",
            "copy_manifests.py",
            "packages/aci-protocol/pyproject.toml",
            "packages/other/pyproject.toml",
            "pyproject.toml",
            "sitecustomize.py",
            "uv.lock",
        ], copied
        dockerfile = (ctx_dir / "Dockerfile").read_text(encoding="utf-8")
        executed, calls, venv = _run_uv_dockerfile_run(tmp_path / name, ctx_dir, dockerfile)
        assert executed.returncode == 0, executed.stderr
        assert "uv sync --frozen --no-install-workspace --python 3.13" in calls
        purelib = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        assert (purelib / "tf_uv_workspace.py").is_file()
        assert (purelib / "tf_uv_workspace.pth").read_text(encoding="utf-8").strip() == "import tf_uv_workspace"
        steps = parse_instructions(dockerfile)
        assert "ENV PYTHONPATH=src" not in steps
        assert any(
            step == "ENV UV_OFFLINE=1 UV_NO_SYNC=1 PATH=/opt/venv/bin:$PATH" for step in steps
        )

        snapshot = case / "snapshot"
        shutil.copytree(repo, snapshot)
        probe = (
            "import aci_protocol, otherpkg, rootpkg, sys\n"
            "print(aci_protocol.MARKER)\n"
            "print(otherpkg.MARKER)\n"
            "print(rootpkg.MARKER)\n"
            "print(any('excluded' in p for p in sys.path))\n"
        )
        venv_python = str(venv / "bin" / "python")
        run_env = dict(os.environ)
        run_env.pop("PYTHONPATH", None)
        run_env.pop("TF_UV_WORKSPACE_REQUIRED", None)
        ran = subprocess.run([venv_python, "-c", probe], cwd=str(snapshot),
                             env=run_env, capture_output=True, text=True, timeout=10)
        assert ran.returncode == 0, ran.stderr
        assert ran.stdout.splitlines() == ["aci-src", "other-flat", "root-src", "False"]

        outside = case / "outside"
        outside.mkdir()
        ran = subprocess.run([venv_python, "-c", "print('ok')"], cwd=str(outside),
                             env=run_env, capture_output=True, text=True, timeout=10)
        assert ran.returncode == 0, ran.stderr
        assert ran.stdout.strip() == "ok"
        required_env = dict(run_env, TF_UV_WORKSPACE_REQUIRED="1")
        ran = subprocess.run([venv_python, "-c", "print('ok')"], cwd=str(outside),
                             env=required_env, capture_output=True, text=True, timeout=10)
        assert ran.returncode != 0
        assert "TF_UV_WORKSPACE_REQUIRED" in ran.stderr

    for name, mutate in (
        ("bad-toml", lambda repo: (repo / "pyproject.toml").write_text("[project\n", encoding="utf-8")),
        ("missing-lock", lambda repo: (repo / "uv.lock").unlink()),
        ("missing-member", lambda repo: (repo / "packages" / "other" / "pyproject.toml").unlink()),
        ("unmatched-glob", lambda repo: (repo / "pyproject.toml").write_text(
            (repo / "pyproject.toml").read_text(encoding="utf-8").replace('"packages/*"', '"nope/*"'),
            encoding="utf-8")),
        ("symlink-escape", lambda repo: _symlink_escape(repo)),
        ("dotdot-escape", lambda repo: _dotdot_escape(repo)),
    ):
        case = tmp_path / name
        repo = case / "repo"
        _write_workspace(repo)
        mutate(repo)
        bin_dir, ctx_dir = _make_try_stubs(case, "https://github.com/acme/ws.git")
        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            LOG=str(case / "calls.log"),
            CTX_DIR=str(ctx_dir),
            ENV_FILE=str(case / ".env.try"),
        )
        env.pop("AGENT_IMAGE", None)
        res = subprocess.run([str(script), "--no-up", str(repo)], env=env,
                             capture_output=True, text=True, timeout=10)
        assert res.returncode != 0, name
        assert "Open " not in res.stdout
        calls = (case / "calls.log").read_text(encoding="utf-8").splitlines() if (case / "calls.log").exists() else []
        assert not any(c.startswith("docker build") for c in calls)
        assert not any(c.startswith("docker compose") for c in calls)
