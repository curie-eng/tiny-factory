# Install and operate one factory

Use a dedicated namespace, an empty PostgreSQL 16 database owned by the app role, a registry the nodes can pull from and a Kubernetes network plugin that enforces NetworkPolicy. Use Linux amd64 or arm64 workers. Keep TLS on the browser and webhook routes. Provide a private, authenticated database connection and a model endpoint compatible with the configured model. The manifest supplies neither ingress nor PostgreSQL.

## Laptop trial with Docker Compose

Zero-clone trial from an existing repository checkout:

```sh
curl -fsSL https://raw.githubusercontent.com/curie-eng/tiny-factory/main/deploy/try.sh | sh -s -- .
```

Set `RELEASE_TAG=<tag>` (default `latest`) to pin a release. Standalone mode downloads `docker-compose.yml` and writes `.env.try` under `${TF_TRY_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/tiny-factory}` without touching the target repository. Tear down and remove the generated files with:

```sh
docker compose --env-file ~/.local/state/tiny-factory/.env.try -f ~/.local/state/tiny-factory/docker-compose.yml down -v
rm -f ~/.local/state/tiny-factory/.env.try ~/.local/state/tiny-factory/docker-compose.yml && \
  { rmdir ~/.local/state/tiny-factory 2>/dev/null || true; }
```

If `deploy/try.sh` built a local worker image, remove it too with `docker rmi tiny-factory-worker-<repo>:local` (substitute your repository slug for `<repo>`). To try a repository you do not own, use a fork so you can install the GitHub App and commit `tiny-factory.yaml` on the default branch.

Try Tiny Factory on macOS (Docker Desktop, OrbStack, or Colima) or Linux in about 90 seconds without Kubernetes or local TLS certificates. The Compose file runs PostgreSQL 16 and one engine container bound to `127.0.0.1:8080`, mounts the Docker socket so the engine can launch worker containers, and puts workers on an `internal: true` network named `factory-gate` where they can reach only `factory:8081` and no external internet.

Fastest path for an existing repository (no registry push required):

```sh
deploy/try.sh /path/to/your-repo
```

`deploy/try.sh` infers `TF_REPO` from the repository's `origin` remote, detects Go, Rust, Node, or Python manifests to build a local `tiny-factory-worker-<repo>:local` image from a manifests-only temp context. Python `pyproject.toml` repositories, including `uv` workspaces, use one pinned `uv` path that copies only manifests and member `pyproject.toml` files, never source or secrets; the host running `deploy/try.sh` needs Python 3.11 or newer for its manifest copier. A caller-supplied `AGENT_IMAGE` is preserved and skips the auto-build. When no supported manifest matches and `AGENT_IMAGE` is unset, the script exits nonzero before Compose starts and prints how to retry with a custom image (see [WORKERS.md](WORKERS.md)). It detects the Docker socket group from inside a container that mounts the socket unless `DOCKER_GID` is supplied (stopping with an actionable error if it cannot), writes `.env.try` with mode `0600`, and starts Docker Compose against the local daemon. Pass `--no-up` to build the image and generate the env file without starting Compose. Override `RELEASE_TAG`, `TF_REPO`, `TF_ADMIN_USER`, `TF_ADMIN_PASSWORD`, `TF_ALLOWED_LOGINS`, `TF_WORKER_SECRET`, `AGENT_IMAGE`, or `ENV_FILE` via the environment as needed.

Manual setup:

1. Export the required environment variables. `IMAGE` runs the Tiny Factory engine (web, gate, hooks, scheduler), and `AGENT_IMAGE` runs the isolated worker sandbox containers.

```sh
export TF_REPO=your-org/your-repo
export TF_ALLOWED_LOGINS=your-github-login
export TF_WORKER_SECRET=$(openssl rand -hex 32)
export TF_ADMIN_USER=admin
export TF_ADMIN_PASSWORD=$(openssl rand -hex 16)
export IMAGE=ghcr.io/curie-eng/tiny-factory-engine:<tag>
export AGENT_IMAGE=ghcr.io/curie-eng/tiny-factory-worker:<tag>
# Grant the UID 1000 container access to the Docker socket (unless already set):
if [ -z "${DOCKER_GID:-}" ]; then
  export DOCKER_GID=$(docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
    --entrypoint stat "$IMAGE" -c %g /var/run/docker.sock)
fi
```

On macOS with Docker Desktop, OrbStack, or Colima, `DOCKER_GID` is still required: `deploy/try.sh` reads the socket group from inside a container that mounts the socket, so Colima's socket location on the host does not matter. A supplied `DOCKER_GID` always takes precedence, and if the group cannot be determined the script stops with an error naming `DOCKER_GID` instead of falling back to group `0`. No `/secrets` mount is required in Compose mode because `TF_DATABASE_URL`, `TF_WORKER_SECRET`, `TF_ADMIN_USER`, and `TF_ADMIN_PASSWORD` are read directly from the environment.

2. Start PostgreSQL and the engine, then open `http://localhost:8080`.

```sh
docker compose -f deploy/docker-compose.yml up -d
curl -fsS http://localhost:8080/ready
```

`TF_LOCAL_HTTP=1` relaxes the `Secure` flag on session cookies only when the request host is `localhost` or `127.0.0.1`, so Safari and Chrome can sign in over plain HTTP during the trial. All other hosts and deployments keep `Secure` enabled.

3. Sign in with `TF_ADMIN_USER` and `TF_ADMIN_PASSWORD`, open `/admin`, and finish setup: ticket source, code host, model, labels, your GitHub login under People (note `deploy/try.sh` defaults `TF_ALLOWED_LOGINS` to `admin`, which is not a GitHub login), and a `tiny-factory.yaml` on the default branch. To run on your own repository, build a custom `AGENT_IMAGE` from `ghcr.io/curie-eng/tiny-factory-worker:<tag>` using the recipes in [WORKERS.md](WORKERS.md), verify it with `--network=none`, and restart Compose with `AGENT_IMAGE` pointing to that image tag.

4. Graduate to Kubernetes when ready. Use the [Local K3s laptop quickstart](#local-k3s-laptop-quickstart) below or deploy `deploy/ship.sh` on a single-node K3s EC2 instance with a durable database, Secret mounts, HTTPS ingress, and NetworkPolicy enforcement.

## Local K3s laptop quickstart

Use this path for a single-node K3s cluster on a laptop with one repository. `deploy/agent/Dockerfile` supports `linux/amd64` and `linux/arm64` builds, and multi-arch release images ship starting with the next release after v0.7.0. Until those release images ship, use an amd64 laptop or an amd64 K3s node with published release images. Keep the cluster private and assume K3s is already installed with NetworkPolicy enforcement, its bundled Traefik ingress and local-path storage.

1. Set the release and environment, then create the namespace. Replace the tag, repository, GitHub login and host with your values. `TF_ALLOWED_LOGINS` is the allowlist and seeds Admin People. Add `127.0.0.1 factory.localhost` to `/etc/hosts` if your resolver does not send `*.localhost` to loopback.

```sh
export RELEASE_TAG=<tag>
git clone --branch "$RELEASE_TAG" --depth 1 https://github.com/curie-eng/tiny-factory.git
cd tiny-factory
export KUBECTL_CONTEXT=default NAMESPACE=tiny-factory
export TF_REPO=your-org/your-repo TF_ALLOWED_LOGINS=your-github-login
export TF_ORIGINS=https://factory.localhost TF_PUBLIC_URL=https://factory.localhost
# IMAGE runs the Tiny Factory engine (web, gate, hooks, scheduler).
export IMAGE="ghcr.io/curie-eng/tiny-factory-engine:$RELEASE_TAG"
# AGENT_IMAGE runs the isolated worker sandbox Jobs.
export AGENT_IMAGE="ghcr.io/curie-eng/tiny-factory-worker:$RELEASE_TAG"
kubectl --context "$KUBECTL_CONTEXT" create namespace "$NAMESPACE"
```

2. Start the in-cluster PostgreSQL 16 database. Apply the StatefulSet and Service from [In-cluster PostgreSQL 16](#in-cluster-postgresql-16) after creating its password Secret, then wait for it. The same password goes into the factory `database-url` Secret in the next step.

```sh
export PG_PASSWORD=$(openssl rand -hex 24)
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" create secret generic factory-postgres \
  --from-literal=password="$PG_PASSWORD"
# Apply the StatefulSet and Service from the In-cluster PostgreSQL 16 section.
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" rollout status statefulset/factory-postgres --timeout=180s
```

3. Create the three required Secret files outside the checkout and create Secret `factory`. The in-cluster example uses `sslmode=disable`; `admin-login` uses `username:password`; `worker-secret` is random hex. Configure Model in Admin later, so no `model-key` file is needed.

```sh
umask 077
SECRET_DIR=$(mktemp -d)
openssl rand -hex 32 > "$SECRET_DIR/worker-secret"
printf '%s' "postgresql://factory:$PG_PASSWORD@factory-postgres.$NAMESPACE.svc:5432/factory?sslmode=disable" > "$SECRET_DIR/database-url"
read -rsp "Admin username:password: " admin_login
printf '\n'
printf '%s' "$admin_login" > "$SECRET_DIR/admin-login"
unset admin_login
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" create secret generic factory \
  --from-file="${SECRET_DIR:?}/"
```

4. Apply the labeled private HTTPS proxy from [HTTPS proxy](#https-proxy): the `factory-web-proxy` ConfigMap, the Deployment whose pod carries `factory-access: web`, and its `ClusterIP` Service. Keep the proxy Service private and route HTTPS to it through K3s Traefik with a local certificate for `factory.localhost`; only the same-namespace proxy labeled `factory-access=web` can reach `factory:8080`. Create TLS Secret `factory-tls` from a locally trusted certificate, then apply the Ingress.

```sh
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" create secret tls factory-tls \
  --cert=local.crt --key=local.key
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" apply -f - <<'YAML'
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: factory-web
spec:
  ingressClassName: traefik
  tls: [{hosts: [factory.localhost], secretName: factory-tls}]
  rules: [{host: factory.localhost, http: {paths: [{path: /, pathType: Prefix, backend: {service: {name: factory-web-proxy, port: {number: 80}}}}]}}]
YAML
```

5. Deploy the published release images with `deploy/ship.sh`, check both engine Pods and verify readiness. `/ready` returns plain `ok`; after sign-in, `/api/state` reports `missing_setup=[tickets, code, model]` on a disconnected boot, which means the app is ready for Admin setup.

```sh
deploy/ship.sh
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" get pods -l app=factory -o wide
curl -fsS "$TF_PUBLIC_URL/ready"
```

6. Sign in at `$TF_PUBLIC_URL` with the local admin login. Open the sliders at the bottom of the sidebar, then Admin → Connections to configure Code with a GitHub App installed on the one repository and configure Model. Select the start label under Labels that start work, confirm People, save, then apply that label to one new issue and watch the run in the inbox. Edit the default branch's `tiny-factory.yaml` for workflow changes; see [WORKFLOWS.md](WORKFLOWS.md) for the schema and recipes.

7. Run on your own repository. Build a custom `AGENT_IMAGE` from `ghcr.io/curie-eng/tiny-factory-worker:<tag>` in a separate directory that contains only the Dockerfile and dependency manifests, then push the image and set `AGENT_IMAGE` to that immutable reference before rerunning `deploy/ship.sh`. Choose the recipe for your toolchain in [WORKERS.md](WORKERS.md), and verify the image with the `--network=none` [offline readiness check](WORKERS.md#verify-offline-readiness) before deploying it.

| Toolchain | Recipe | Dependency manifests |
| --- | --- | --- |
| Go | [Go recipe](WORKERS.md#go) | `go.mod` and `go.sum` |
| Rust | [Rust recipe](WORKERS.md#rust) | `Cargo.toml` and `Cargo.lock` |
| Node or TypeScript | [Node / TypeScript recipe](WORKERS.md#node--typescript) | `package.json` and `package-lock.json` |
| Python | [Python recipe](WORKERS.md#python) | `requirements.txt` or `pyproject.toml` |

Create `worker/Dockerfile` from the recipe, then build from the manifests-only directory:

```sh
tag=$(date -u +%Y%m%d%H%M%S)
mkdir -p worker-build
cp worker/Dockerfile worker-build/Dockerfile
cp go.mod go.sum worker-build/
docker build -t "registry.example.org/team/my-worker:$tag" worker-build
docker push "registry.example.org/team/my-worker:$tag"
export AGENT_IMAGE="registry.example.org/team/my-worker:$tag"
deploy/ship.sh
```

Replace the Go manifest copies with the files for your toolchain. The build context is only `worker-build`, so repository source and secrets are not baked into the image.

Add a minimal `tiny-factory.yaml` on the repository's default branch. Replace the check command with your repository's offline test command, and provide the repository's `/plan` command or replace that step instruction. See [WORKFLOWS.md](WORKFLOWS.md) for repo-native OpenCode skills and per-label step filtering.

```yaml
check: python3 -m pytest -q
workflow: [
  {name: Plan, read_only: true, do: "Use the repository's /plan command to analyze the ticket. Return planner JSON with decision, summary, plan and test_command."},
  {name: Implement, do: "Implement the approved plan, run the check and return implementer JSON."},
  {name: PR Review, review: true, do: "Review the ticket and final diff read-only and return strict reviewer JSON."}
]
```

To graduate from the laptop, run the same single-node pattern on one EC2 instance or one K3s server with a durable data volume or managed PostgreSQL, the same Secret and worker secret, a stable private HTTPS endpoint and tested backups. Both engine replicas and worker Pods can share that one node for a small installation. One installation still serves one repository, with one default-branch `tiny-factory.yaml`.

## Try one ticket

Start with a disposable GitHub repository containing a README. The goal is one small pull request that you can inspect and close. Leave Slack, Linear and webhooks for later.

**Already running a factory?** Skip to [Connect GitHub and run a ticket](#connect-github-and-run-a-ticket).

**Installing from scratch?** You need the infrastructure above and permission to create a GitHub App. Use a shell with Git, Python 3, Docker, OpenSSL and kubectl. Model and Code can be configured in Admin after the factory boots; the factory sends repository content to the model, so use a project approved for that endpoint.

1. In a fresh Bash shell, create the three required secret files outside the checkout. Paste values at the hidden prompts. Use a URL of the form `postgresql://USER:PASSWORD@HOST/DB?sslmode=require` with a host reachable from the cluster.

```bash
umask 077
SECRET_DIR=$(mktemp -d)
openssl rand -hex 32 > "$SECRET_DIR/worker-secret"
for key in database-url admin-login; do
  read -rsp "Enter $key (admin-login uses username:password): " value
  printf '\n'
  printf '%s' "$value" > "$SECRET_DIR/$key"
  unset value
done
```

For non-interactive setup, prepare the same three files in a protected directory yourself, for example from your secret manager. Step 2 creates the Secret from `SECRET_DIR` without prompts after the namespace exists.

2. Run the [install from a published release](#install-from-a-published-release) commands below. Replace the example settings, including your GitHub login in `TF_ALLOWED_LOGINS`. Preserve the worker secret in your secret manager before removing the temporary files. Check that both pods are ready and your private HTTPS address returns plain `ok` at `/ready`. A disconnected factory boots with `missing_setup=[tickets, code, model]` in `/api/state` and can be ready for setup; configure Model and Code in Admin.

### Connect GitHub and run a ticket

1. Sign in with the local administrator login. Click the sliders at the bottom of the sidebar, then open **Connections → Code**. If GitHub is already configured, check the repository shown below Connections. Otherwise choose **Set up → Create GitHub App**. Install the app only on the trial repository, generate a private key, enter the numeric App ID, select the PEM file, then choose **Test connection** and **Connect**. Use **GitHub Issues** for Tickets.
2. Create the label `teeny-tiny` under **Issues → Labels** in GitHub. Reopen Admin and check **Labels that start work**. Select only `teeny-tiny`. Confirm your GitHub login is under **People**. In **Connections → Model**, set **Default model** to a model your endpoint serves. Under **Limits**, set **Tickets at once** to 1 and choose a spending limit. Under **Pull requests**, turn off **Request CI on publication**, **Repair failed checks** and **Resolve merge conflicts**. Save changes.
3. Create a GitHub issue titled **Add a project description**. In the body write “Add the sentence ‘This is a factory trial.’ below the first heading in README.md. Change no other files. Verify the sentence occurs exactly once.” Apply `teeny-tiny` using the allowed GitHub account once `/ready` returns `ok` after connecting GitHub.
4. Watch **Working**, then open the ticket. Without webhooks the next sync normally starts within 90 seconds. Success means one PR with one sentence added and no unrelated changes. Close the PR without merging. If the issue never appears, verify the selected repository, label and login. If work fails, open the failed step and check the model name, spending limit and worker output.

### Optional Slack demo

1. In Slack, invite the app to the trial channel. Copy the channel ID from the channel details and your member ID from the profile menu. Follow [Slack permissions](#events-and-integrations) and reinstall the app after changing scopes.
2. In Admin → Connections → Chat choose Slack. Enter the bot token, Socket Mode app token and channel ID. In Chat → Members, pair your member ID with a GitHub login listed under People. Test the connection and connect. The connection test checks access without posting.
3. Start the trial ticket above. Look for one Slack message whose steps update in place. Open the linked PR in GitHub. To test inbound work separately, mention the bot with a new small request and verify exactly one new issue. Replies belong in that message’s thread.

### Using OpenRouter

Create an [API key](https://openrouter.ai/settings/keys) with a credit limit. Enter it in **Connections → Model**, or optionally mount it as `model-key` and set `TF_MODEL_UPSTREAM=https://openrouter.ai/api/v1` during install to preconfigure the endpoint. Choose a [model with tool support](https://openrouter.ai/models?supported_parameters=tools) and paste its full ID, for example `deepseek/deepseek-v4.1-flash`, into **Connections → Model → Default model**. Each step can use a different ID in tiny-factory.yaml. Use the same provider endpoint for all steps.

For all endpoints, pre-request reservations use the static rate card (`TF_PRICE_INPUT_PER_M`, `TF_PRICE_CACHED_INPUT_PER_M` and `TF_PRICE_OUTPUT_PER_M`; set them to cover the most expensive model in use). On the official OpenRouter endpoint, requests ask for usage explicitly (`usage: {"include": true}`) and reject unpriced request features; final spend settles from the reported `usage.cost` in USD (including zero), adds `cost_details.upstream_inference_cost` for BYOK responses, and falls back to validated token usage with the static rate card when cost is unavailable. Keep a provider credit limit on the API key to bound single-request overruns if a model's real price exceeds the static reservation rate.

Pending reservations are tracked separately from reported spend. `spent + reserved` enforces each ticket's cap atomically across concurrent requests, but `reserved` never appears in the displayed, checkpointed or engine-reported amount spent: only settled `spent` does. A successful or reconcilable request releases only its own reservation and adds the actual charge (recording overruns in full so later calls are refused). An ambiguous failure retains its reservation until the job ends, keeping it out of displayed spend while still protecting the budget.

### Install from a published release

1. Clone the requested release tag. Replace `<tag>` with the release being installed, such as the tag that published these docs. The checkout supplies `deploy/ship.sh` and `deploy/k8s.yaml`; the container images come from GHCR. Set these example values to your own, including your GitHub login in `TF_ALLOWED_LOGINS`, then pull the published engine and worker images for that tag.

```sh
set -eu
export RELEASE_TAG=<tag>
git clone --branch "$RELEASE_TAG" --depth 1 https://github.com/curie-eng/tiny-factory.git
cd tiny-factory
export KUBECTL_CONTEXT=example-context NAMESPACE=factory-team
export TF_REPO=example/project TF_ALLOWED_LOGINS=example-maintainer
export TF_ORIGINS=https://factory.example.org TF_PUBLIC_URL=https://factory.example.org
export TF_IMPORT_EXISTING=true
# IMAGE runs the Tiny Factory engine (web, gate, hooks, scheduler).
export IMAGE="ghcr.io/curie-eng/tiny-factory-engine:$RELEASE_TAG"
# AGENT_IMAGE runs the isolated worker sandbox Jobs.
export AGENT_IMAGE="ghcr.io/curie-eng/tiny-factory-worker:$RELEASE_TAG"
docker pull "$IMAGE"
docker pull "$AGENT_IMAGE"
```

To build your own images instead of pulling the release images, follow [Build from source](#build-from-source). The model is optional at install time: configure Model and Code in Admin after booting. To preconfigure the model from environment instead, also mount a `model-key` file in the Secret and set `TF_MODEL_UPSTREAM=https://model.example.org/v1` before running `deploy/ship.sh`.

2. Keep the same shell so `SECRET_DIR` still points to your three files. Confirm the target context. The create commands intentionally fail on an existing namespace or Secret. Use the upgrade procedure for an existing installation. The `kubectl create secret` line creates the Secret non-interactively from the prepared files in `SECRET_DIR` after the namespace exists.

```sh
kubectl --context "$KUBECTL_CONTEXT" create namespace "$NAMESPACE"
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" create secret generic factory \
  --from-file="${SECRET_DIR:?}/"
factoryctl() {
  kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" "$@"
}
deploy/ship.sh
factoryctl get pods -l app=factory -o wide
factoryctl get endpointslices -l kubernetes.io/service-name=factory
```

3. Route the private HTTPS origin to Service `factory` port 8080 via a proxy pod labeled `factory-access=web` in that namespace. Session cookies require HTTPS. Preserve Origin and allow unbuffered event streams. See [HTTPS proxy](#https-proxy) for a copy-paste example. Agents alone reach 8081. The Service must exist before engine Pods start because they use its injected host address. Allow engine access to DNS, Kubernetes API, PostgreSQL, GitHub, the model and any enabled providers. Agent egress goes only to the gate. Do not add a broader policy that grants other access.
4. Check both pods are Ready and on distinct nodes if host availability matters. Verify `curl -fsS "$TF_PUBLIC_URL/ready"` returns plain `ok`. A bare install reports `missing_setup=[tickets, code, model]` in `/api/state`; sign in and configure Model and Code in Admin. With GitHub configured, readiness means a sync has succeeded at least once. Check current sync time separately. Sign in, verify repository, models, spend and people in Admin. Import mode suppresses existing GitHub labels on first sync only. New authorized labels can start immediately. On the disposable repo apply the label to one new issue, verify one Job, one outcome and the expected PR head. Confirm viewer access in a second browser. Keep merges manual.
5. For webhooks follow [provider setup](#events-and-integrations). Only forward the signed POST paths to 8083 from a separate same-namespace proxy labeled `factory-access=hooks`. The listener starts only with a signing secret. Verify a provider ping, the next sync and rejection of unsigned requests before relying on events.

Return to [Connect GitHub and run a ticket](#connect-github-and-run-a-ticket).

#### In-cluster PostgreSQL 16

For a plain in-cluster PostgreSQL 16 database use `sslmode=disable` in `database-url`; use `sslmode=require` when PostgreSQL terminates TLS. Create a password Secret, then apply this StatefulSet and Service:

```sh
kubectl --context "$KUBECTL_CONTEXT" --namespace "$NAMESPACE" create secret generic factory-postgres \
  --from-literal=password="$(openssl rand -hex 24)"
```

```yaml
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: factory-postgres
spec:
  serviceName: factory-postgres
  replicas: 1
  selector:
    matchLabels:
      app: factory-postgres
  template:
    metadata:
      labels:
        app: factory-postgres
    spec:
      containers:
        - name: postgres
          image: postgres:16
          ports:
            - name: postgres
              containerPort: 5432
          env:
            - name: POSTGRES_USER
              value: factory
            - name: POSTGRES_DB
              value: factory
            - name: POSTGRES_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: factory-postgres
                  key: password
          volumeMounts:
            - name: data
              mountPath: /var/lib/postgresql/data
  volumeClaimTemplates:
    - metadata:
        name: data
      spec:
        accessModes: ["ReadWriteOnce"]
        resources:
          requests:
            storage: 20Gi
---
apiVersion: v1
kind: Service
metadata:
  name: factory-postgres
spec:
  selector:
    app: factory-postgres
  ports:
    - name: postgres
      port: 5432
      targetPort: 5432
```

Use `postgresql://factory:<password>@factory-postgres.<namespace>.svc:5432/factory?sslmode=disable` for this plain in-cluster example, or `sslmode=require` with a TLS-enabled endpoint.

#### HTTPS proxy

The default NetworkPolicy allows Service `factory` port 8080 only from pods labeled `factory-access=web` in the same namespace. When an external TLS-terminating ingress such as Traefik, NGINX or Tailscale Serve already handles HTTPS, deploy a same-namespace nginx proxy pod with that label. The ingress forwards plain HTTP to the proxy Service, which preserves the browser `Origin` header and streams responses to `http://factory:8080` without buffering. Its proxy Service is `ClusterIP` so it stays private: expose it only to your internal ingress or an internal load balancer in your cluster. If you change the Service to `LoadBalancer`, add your provider's internal-only annotation (for example `service.beta.kubernetes.io/aws-load-balancer-scheme: internal` on AWS or `networking.gke.io/loadBalancerType: Internal` on GKE); never use a public load balancer.

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: factory-web-proxy
data:
  default.conf: |
    server {
      listen 8080;
      location / {
        proxy_pass http://factory:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Origin $http_origin;
        proxy_set_header X-Forwarded-Proto https;
        proxy_buffering off;
        proxy_read_timeout 1h;
      }
    }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: factory-web-proxy
spec:
  replicas: 1
  selector:
    matchLabels:
      app: factory-web-proxy
  template:
    metadata:
      labels:
        app: factory-web-proxy
        factory-access: web
    spec:
      containers:
        - name: nginx
          image: nginx:1.27-alpine
          ports:
            - name: http
              containerPort: 8080
          volumeMounts:
            - name: config
              mountPath: /etc/nginx/conf.d
      volumes:
        - name: config
          configMap:
            name: factory-web-proxy
---
apiVersion: v1
kind: Service
metadata:
  name: factory-web-proxy
spec:
  type: ClusterIP
  selector:
    app: factory-web-proxy
  ports:
    - name: http
      port: 80
      targetPort: 8080
```

For optional direct TLS termination without an external ingress, create a TLS Secret named `factory-tls` containing `tls.crt` and `tls.key` and use this NodePort variant. It terminates TLS inside the same-namespace proxy pod and forwards to `http://factory:8080` with the same Origin and buffering settings. Restrict NodePort access with firewall rules or an internal load balancer; never expose it publicly.

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: factory-web-proxy
data:
  default.conf: |
    server {
      listen 8443 ssl;
      ssl_certificate /tls/tls.crt;
      ssl_certificate_key /tls/tls.key;
      location / {
        proxy_pass http://factory:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Origin $http_origin;
        proxy_set_header X-Forwarded-Proto https;
        proxy_buffering off;
        proxy_read_timeout 1h;
      }
    }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: factory-web-proxy
spec:
  replicas: 1
  selector:
    matchLabels:
      app: factory-web-proxy
  template:
    metadata:
      labels:
        app: factory-web-proxy
        factory-access: web
    spec:
      containers:
        - name: nginx
          image: nginx:1.27-alpine
          ports:
            - name: https
              containerPort: 8443
          volumeMounts:
            - name: config
              mountPath: /etc/nginx/conf.d
            - name: tls
              mountPath: /tls
              readOnly: true
      volumes:
        - name: config
          configMap:
            name: factory-web-proxy
        - name: tls
          secret:
            secretName: factory-tls
---
apiVersion: v1
kind: Service
metadata:
  name: factory-web-proxy
spec:
  type: NodePort
  selector:
    app: factory-web-proxy
  ports:
    - name: https
      port: 443
      targetPort: 8443
```

### Build from source

To run unreleased changes or build your own images, clone the repository and check out the commit or branch you want to build instead of the release tag, keep the same configuration from the install path, and replace the image pull commands with a build from that clean checkout. Build in an authorized build environment. Record both image digests and the configuration revision with the release.

```sh
git clone https://github.com/curie-eng/tiny-factory.git
cd tiny-factory
git checkout <commit-or-branch>
revision=$(git rev-parse HEAD)
export IMAGE=registry.example.org/team/factory:$revision
export AGENT_IMAGE=registry.example.org/team/agent:$revision
docker build -f deploy/Dockerfile -t "$IMAGE" .
docker build -f deploy/agent/Dockerfile -t "$AGENT_IMAGE" .
docker push "$IMAGE"
docker push "$AGENT_IMAGE"
```

Then continue with the namespace, Secret and `deploy/ship.sh` steps above. If you already cloned a release tag, fetch and check out the desired commit or branch before building.

### Optional preconfigured connections

1. Install a GitHub App on just the target repository. Give it read and write for contents, issues, pull requests and Actions (reruns), plus read for checks and metadata. Keep branch protection in place. Create the `teeny-tiny` label. Check the default branch's `tiny-factory.yaml` and ensure its setup and check commands work in the isolated worker without network downloads. The workflow's optional `image` key does not select the worker. Only `AGENT_IMAGE` does. Test first on a disposable repository.
2. In a protected directory outside the checkout, create one file per [Secret key](#run-it). Include only required files and keys for enabled integrations. For preconfigured GitHub the names are `app.json` (numeric `id` field), `app.pem`, `database-url`, `worker-secret` and `admin-login`; add `model-key` only for environment-based model setup. For two-way Slack Socket Mode add `slack-bot-token`, `slack-app-token` and `slack-users.json` alongside `TF_SLACK_CHANNEL`. Generate the worker key once with `openssl rand -hex 32`. Redirect its output to the protected file. Use separate local users for team access. Back up the keys separately. Keep optional integrations disabled until their destinations are approved.

### Custom worker images

For repositories that need Go, Rust, Node/TypeScript, Python or other offline dependencies, follow [WORKERS.md](WORKERS.md). It documents the base `ghcr.io/curie-eng/tiny-factory-worker:<tag>` contract, copy-pasteable Dockerfile recipes, the `--network=none` smoke test and a GHCR CI rebuild snippet. Custom images must switch back to `USER agent`, preserve the worker entrypoint and never bake repository source or secrets.

### Browser and self-host checks

The standard worker stays lightweight: it includes Node, Python and pytest but no browser dependencies. A job cannot download a browser or packages during setup. Build the optional `deploy/agent/Dockerfile.self-test` from the exact trusted standard worker image in a trusted build environment. It installs Python 3.12, the pins from `requirements.txt` and `tests/requirements.txt`, and the matching Playwright Chromium shell and system libraries at build time, with the browser readable by UID 1000 and the worker entrypoint and `USER agent` preserved. The candidate source is not baked into the image; the worker receives the job snapshot from the gate.

```sh
worker=$(docker build -f deploy/agent/Dockerfile -q .)
self_test=$(docker build -f deploy/agent/Dockerfile.self-test --build-arg WORKER_IMAGE="$worker" -q .)
# Push immutable references and use the self-test digest or tag as AGENT_IMAGE.
```

Set `AGENT_IMAGE` to the immutable self-test image and rerun `deploy/ship.sh`. `AGENT_IMAGE` selects the image deployment-wide for every new job in this factory. Change workflow steps by editing tiny-factory.yaml in the repository; Admin cannot install packages or select another image per ticket. Keep the old worker pullable for replacement attempts.

The single offline command is `python3 -m pytest -q tests/test_self_host.py`; the full authoritative suite is `python3 -m pytest -q`. The self-host test runs a disposable candidate factory from the job snapshot through browser login, an authorized fixture ticket, visible progress, a real child check and a local PR awaiting review, plus failure, timeout and nesting refusal cases. It uses only loopback ports, synthetic tracker/code-host grants, local Git and disposable PostgreSQL, and cleans up children, listeners, database resources and its workspace under 600 seconds.

When a selected repository has no `tiny-factory.yaml` check command, a planner can request the offline command for that ticket by returning `test_command: python3 -m pytest -q tests/test_self_host.py` in its planner JSON; the worker uses that as the check unless `tiny-factory.yaml` supplies `check`, which takes precedence. For a repository with a check command, set it to run your offline browser or self-host test against a local server. Before rolling out a new self-test image, manually accept it from a clean snapshot without `.git` as UID 1000 under 1 CPU, 1 GiB memory, 2 GiB ephemeral storage and the existing network limits, and confirm the default worker image behavior is unchanged.

## Scaling on Kubernetes

Each ticket runs in a separate `batch/v1` Job with requests of `500m` CPU and `768Mi` RAM. Cluster Autoscaler or Karpenter can scale nodes when pending worker Pods cannot be scheduled; keep the node pool minimum large enough for the two engine replicas and set a maximum that bounds cost. Jobs carry `activeDeadlineSeconds` from the ticket deadline and are cleaned up after completion.

Workers reach PostgreSQL only through the gate, so raising concurrency does not open direct database connections per worker. Size PostgreSQL for engine replicas, the gate's request pool and the small shared job state rather than one connection per agent. In Admin → Limits, raise **Tickets at once** above the default 3 with no fixed ceiling. Increase it gradually while watching node capacity, model latency and spend.

## Upgrade and roll back

For a compatible release, keep the worker secret, database and network endpoints stable. Each run records its worker image when claimed. Keep that immutable image pullable until the run finishes, including replacement attempts. Roll the engine normally and check that the same job continues from its last checkpoint. New claims use the image configured on the replica that claims them. Both versions must understand the same task, grant and checkpoint formats during overlap.

For the first upgrade from unpinned workers, a schema or wire format change, or an incompatible rollback, pause new claims, drain active jobs, freeze incoming changes and take a backup. Save the previous source revision, image pair, Secret version and nonsecret environment. Check database changes for backward compatibility. Run `deploy/ship.sh` with the new image pair and repeat the readiness and sign-in checks. After Secret-only changes run `factoryctl rollout restart deployment/factory` and `factoryctl rollout status deployment/factory --timeout=180s`. Resume once both replicas agree.

If a rollout fails, keep work paused. Restore the previous configuration and compatible Secret, then run the previous revision's ship script with **both** previous image references. A Deployment undo alone leaves policy and Secret changes in place. If the old binary cannot read the new schema, keep writers offline and recover separately. Never overwrite a newer database to fix an image failure.

## Recover

Use PostgreSQL service definitions named `factory_source` and `factory_drill` with protected credentials. The drill target must be a newly created empty database isolated from all running engines. Use matching PostgreSQL client tools. Store backups encrypted off host. They include private code, messages and session data. Choose a backup interval based on how much unpublished work you can afford to lose.

```sh
umask 077
archive=$(mktemp)
pg_dump -Fc -f "$archive" 'service=factory_source'
pg_restore --exit-on-error --no-owner --no-acl -d 'service=factory_drill' "$archive"
psql 'service=factory_drill' -X -v ON_ERROR_STOP=1 <<'SQL'
SELECT data->>'status', count(*) FROM inbox GROUP BY 1;
SELECT ticket, attempt, checkpoint->>'index', deadline FROM jobs;
SELECT key, value FROM meta WHERE key IN ('paused','synced','dirty');
SQL
```

Compare with the recorded backup time, expected ticket counts and checkpoint identifiers. Do not start a connected engine for a drill. Retain the backup under the retention policy and retire the isolated copy after verification.

For a real loss, block traffic and stop every writer, including old workers. Fence the old primary so it cannot accept writes. Restore to a fresh target or promote a verified standby using your database provider's procedure. Compare provider-side PR heads, comments, queued approvals, pending notifications and in-flight work with the restored snapshot **before** reconnecting. Pausing alone does not prevent pending merges or notification delivery. Invalidate restored sessions, discard obsolete approvals and reconcile ambiguous jobs with the operator before allowing writes. Point both replicas at the same recovered endpoint and compatible key set, repeat the checks above, then reopen traffic. Record the last retained checkpoint, outage and any missing actions. Without a backup, start with a new database and import mode. Review each ticket before retrying.

## Diagnose

1. No ready endpoints? Inspect `factoryctl describe deployment factory`, Pod events and `factoryctl logs deployment/factory --tail=100` locally. Check database connectivity, GitHub installation scope and API quota. Never share Secret dumps.
2. Stale inbox? Compare `meta.synced` to `meta.dirty` and inspect `meta.failures`. Verify proxy routing and provider delivery responses. Polling still works without hooks.
3. Stalled worker? Check `factoryctl get jobs`, Pod scheduling, gate connectivity and job heartbeat. A missing Job can be recreated. A lost heartbeat allows replacement after three minutes. Stop from the inbox before a manual retry.

## Working without the inbox

After setup you can label an issue in GitHub, mention the app in a comment for a change, and review or merge on GitHub. In a connected Slack channel, mention the bot to open a new ticket. Reply to its progress message to answer a question or request a change. Reply `retry` after failure. A mention starts real work and can spend the configured budget. Use GitHub to merge, edit tiny-factory.yaml in the repository to change workflow steps, and use Admin to change connections or limits.

## Run it

Use Python 3.12, Git, PostgreSQL 16 and Kubernetes with network policy enforcement. For a tagged release, clone that tag for `deploy/ship.sh` and `deploy/k8s.yaml`, then pull the published images `ghcr.io/curie-eng/tiny-factory-engine` and `ghcr.io/curie-eng/tiny-factory-worker` by immutable version tag, as in [Install from a published release](#install-from-a-published-release). Build both images from the root with the Dockerfiles in deploy and deploy/agent only when [building from source](#build-from-source). Give the factory its own database and namespace. Two engine replicas serve the web app and coordinate work through PostgreSQL. Each agent runs in a separate Job without a Kubernetes service account token.

Create a Secret named `factory` with these keys.

1. Optional when connecting through Admin. Use `app.json` with the GitHub App id and `app.pem` with its signing key. Install the app on the selected repository with access to issues, pull requests, contents, checks and Actions.
2. `database-url` with the PostgreSQL connection string and `worker-secret` with at least 32 random bytes encoded as text. Keep the same worker secret on all replicas. Optional `model-key` preconfigures the model endpoint; otherwise configure Model in Admin.
3. `admin-login` containing one username and password separated by a colon. Optional `team-logins` has one username, role and password per line separated by colons. Roles are admin, member and viewer. Restart the replicas after changes.
4. Optional `github-client-secret` for GitHub sign-in. Set TF_PUBLIC_URL and TF_GITHUB_CLIENT_ID and register the public URL followed by `/auth/github/callback`, or configure sign-in in Admin → Connections as described below. Allowed GitHub users sign in as members and can post as themselves. Use a local admin account for settings or set TF_GITHUB_ADMIN to one allowed GitHub login. The sliders button opens Admin at the bottom of the sidebar. Local comments are attributed through the app. Expired GitHub sessions require sign-in again.
5. Optional `webhook-secret` for signed requests at `/hooks/github`. When all enabled trackers have signing secrets, the engine reconciles every five minutes as a fallback. Otherwise it checks every 90 seconds. A cold import reads label histories and pull request checks, so large repositories need GitHub API headroom.

Set KUBECTL_CONTEXT, NAMESPACE, IMAGE, AGENT_IMAGE, TF_REPO, TF_ALLOWED_LOGINS and TF_ORIGINS for `deploy/ship.sh`. Use an owner/repository pair, comma-separated login and HTTPS origin lists. Optionally set `TF_MODEL_UPSTREAM` with `model-key` to preconfigure the model using an OpenAI-compatible base URL including the API version; otherwise configure Model in Admin. Route HTTPS to port 8080 from pods labeled `factory-access=web` in the same namespace. Keep port 8081 private to the workers. Check `/ready` before routing requests.

## Admin connections

Open Admin and choose Connections. Set up GitHub for the configured repository, then choose GitHub Issues, Linear or Jira as the ticket source. Pair each Linear, Jira or Slack member ID with an allowed GitHub login. Test connection checks access without saving. Connect stores encrypted settings shared by all replicas. Disconnect overrides mounted defaults and leaves ticket history intact. Revoke credentials at the provider separately.

Back up the shared `provider-key` separately from PostgreSQL. Without that optional key the factory uses the shared worker secret for encryption. Keep the same key across upgrades and restores. Changing it without re-encrypting the saved settings prevents startup.

Connections offers GitHub Issues, Linear or Jira for Tickets and GitHub or Bitbucket for Code. Configure the provider, choose it in the corresponding list and choose Apply. GitHub Issues reuses the GitHub App under Code. Test connection checks provider access without saving. Connect stores encrypted settings shared by all replicas. Disconnect clears saved settings, overrides mounted defaults, leaves ticket history intact and returns the affected source to GitHub when it was selected. Revoke provider credentials separately.

### API tokens and MCP

Open Admin and find API tokens. Enter a token name, choose viewer, member or admin, and choose Create token. The new token is shown once and begins with `tf_`. Copy it then; the factory stores only its hash in PostgreSQL. Send it as `Authorization: Bearer <token>` to `/mcp` and `/api/*`. Token authentication does not use cookies, CSRF tokens or Origin checks, and token query parameters are rejected. Each token has the permissions of its assigned role. Revoke a saved token from the list to delete it immediately; the action is recorded in the audit history.

For mounted tokens, add an `api-tokens` file to the `factory` Secret with one `name:role:token` entry per line, where role is viewer, member or admin. Mounted tokens appear in the Admin API tokens list by name and role without a mounted label, and their Revoke action cannot remove them. Mounted tokens remain active until you remove the entry from the Secret and restart both replicas. Keep token values out of logs and images.

POST `/mcp` accepts JSON-RPC 2.0 requests. Authenticate with `Authorization: Bearer <token>`; unauthenticated requests and tokens in query parameters are refused. The endpoint implements `initialize`, `tools/list` and `tools/call`; `notifications/*` requests return 202. `tools/call` takes a tool `name` and an `arguments` object. Tools enforce the token role as shown.

| Tool | Required role | Purpose |
| --- | --- | --- |
| `get_state` | viewer | Read factory state and tickets, optionally filtered by `status`. |
| `get_ticket` | viewer | Read one ticket by `number` or `ticket`. |
| `get_output` | viewer | Read run output for a ticket, optionally after a sequence value. |
| `get_settings` | admin | Read settings and redacted provider status. |
| `update_settings` | admin | Update factory settings. |
| `ticket_action` | member | Run `retry`, `stop`, `merge`, `cancel_merge`, `close`, `reopen`, `answer`, `message`, `fix_conflict`, `run_ci`, `dismiss` or `undo`. |
| `factory_control` | admin | Pause or resume the factory. |
| `eval_action` | member for `create_case` and `update_case`, admin for `create_suite`, viewer for `get_suite` | Create or update eval cases, create a suite or read suite results. |

### Jira tickets

Jira Cloud is an optional ticket source alongside GitHub Issues and Linear. In Admin → Connections → Tickets choose Jira and enter Site URL, Project key, Account email, Team members and API token. Site URL must be a Jira Cloud site such as `https://your-site.atlassian.net`; project key is uppercase such as `ENG`; the email and API token belong to the Jira account that reads issues and comments. In Team members add one `member_id=github_login` line per person, where `member_id` is the immutable Jira account ID and the GitHub login is already an allowed person. Choose Test connection to verify the account and project without saving, then Connect. Changing the site URL requires entering a new API token. Disconnect clears saved Jira settings and returns Tickets to GitHub Issues if Jira was selected; ticket history remains.

To preconfigure Jira from the Secret, mount `jira-token`, optionally `jira-users.json` mapping Jira account IDs to GitHub logins, and set `TF_JIRA_URL`, `TF_JIRA_PROJECT` and optionally `TF_JIRA_EMAIL` on the deployment. Mounted Jira settings remain active until saved or disconnected in Admin. For signed refreshes mount `jira-webhook-secret` and register `/hooks/jira` on the hooks listener port 8083 with that secret. Deliveries must carry an `X-Hub-Signature` header with the `sha256=` HMAC-SHA256 signature; a valid delivery requests a fresh read. Restart both replicas after changing Secret values.

### Bitbucket code hosting

Bitbucket Cloud is an optional code host alongside GitHub. In Admin → Connections → Code choose Bitbucket and enter the service account email as Account email and an API token with account read, repository write and pull request write access to the configured `workspace/repository`. The repository comes from `TF_REPO`. Choose Test connection to verify the account identity, repository, main branch and pull request access without saving, then Connect. Disconnect clears saved Bitbucket settings and returns Code to GitHub if Bitbucket was selected; existing tickets remain.

To preconfigure Bitbucket from the Secret, mount `bitbucket-token` and optionally `bitbucket-users.json` mapping Bitbucket account UUIDs to GitHub logins, then set `TF_BITBUCKET_USER` to the service account email or username. Mounted Bitbucket settings remain active until saved or disconnected in Admin. For signed refreshes mount `bitbucket-webhook-secret` and register `/hooks/bitbucket` on the hooks listener port 8083 with that secret. Deliveries must carry an `X-Hub-Signature` header with the `sha256=` HMAC-SHA256 signature and match the configured repository `full_name`; a valid delivery requests a fresh read. Restart both replicas after changing Secret values.

## GitHub sign-in

Before enabling GitHub sign-in, verify you can sign in with a local admin account such as `admin-login` or `TF_ADMIN_USER`/`TF_ADMIN_PASSWORD`. Keep that account working so you can recover if GitHub sign-in fails or is misconfigured. GitHub login still requires the `TF_ALLOWED_LOGINS` allowlist; `TF_GITHUB_ADMIN` maps one allowed login to admin.

Open Admin → Connections → GitHub sign-in. Set `TF_PUBLIC_URL` to the public origin first, then copy the shown callback URL into a GitHub OAuth App under Settings → Developer settings → OAuth Apps. The GitHub sign-in Client ID and client secret belong to that OAuth App; they are different from the repository GitHub App ID and private key (.pem) used by Code. Enter both and save. The secret is write-only: it is encrypted with the shared provider key, never returned to the browser, and the field is blank whenever the form is reopened. Mounted deployment credentials remain active, shown as **Mounted**, until you save or disable sign-in. Saved settings show **Saved** and apply to both replicas without a restart.

Rotating the Client ID or secret invalidates pending callbacks, including a callback whose token exchange is already in flight; users can start a new sign-in. **Disable** requires a remaining local admin account, clears pending callbacks and GitHub sessions while preserving local sessions, and shows **Disabled**. Repository connections and mounted defaults are unchanged by sign-in changes. If GitHub sign-in stops working, sign in with the local admin account, correct the OAuth App settings or callback URL, or rotate credentials; if you cannot reach Admin, fix `TF_PUBLIC_URL` or the mounted secret and restart, or remove GitHub sign-in and use local accounts.

## Model provider

Open Admin → Connections → Model and choose **Set up**. Enter an HTTPS OpenAI-compatible base URL such as `https://api.openai.com/v1` or `https://openrouter.ai/api/v1`, the API key, and the default model ID from that provider (for example `deepseek/deepseek-v4.1-flash`). Only public destinations are accepted; credentials, query strings and fragments are rejected. Save validates the URL and public DNS answers without sending a completion request. The key is encrypted with the shared provider key and never returned to browsers, logs, tickets or workers. If mounted, the deployment's `model-key` and `TF_MODEL_UPSTREAM` settings continue to serve requests until the first save.

The saved URL, key and default model are stored together in PostgreSQL and used by both replicas on the next request. Workflow shows the active steps and raw tiny-factory.yaml read-only; edit the file in the repository to change a step model. Provider or model changes are rejected while any run is queued, running or publishing.

To rotate an idle installation, wait for active runs to finish, then open Admin → Connections → Model. Replace the key and save without changing the URL to keep the endpoint; changing the base URL requires entering a new key. A blank key keeps the saved key only when the normalized URL is unchanged. Save reports **Saved**, not verified, because no paid request is sent.

## Workflow models

In Admin, Workflow shows the active steps from tiny-factory.yaml read-only, with the Check row and raw file. Change steps, setup, check, timeout and step model overrides by editing tiny-factory.yaml in the repository. Admin → Connections → Model sets one default model unless a model provider is configured; each step can override it in tiny-factory.yaml with a model available at the configured endpoint. Running jobs retain their workflow and worker image across compatible rolling upgrades. Use immutable image tags and retain older images until their jobs finish. Changes to the worker protocol require a migration before rollout.

In Connections, choose GitHub Issues, Linear or Jira for tickets. Choose one or more start labels per source. Any selected label applied by an approved person can start work, including on existing tickets. Automatic CI and conflict repairs are opt-in and share one attempt per factory PR. The repair gets a fresh run budget and requires the last factory-published revision for tracked runs. An imported app PR can also enter repair when the start label was applied by an authorized user. Merge still requires approval. Dependabot triage needs alerts read permission. Admin shows up to 20 open alerts by severity with the first patched version when available. It never publishes advisory details to tickets or Slack. A mapped Slack user can reply `retry` to a failed run for a fresh attempt under current limits.

## Events and integrations

The dedicated listener on port 8083 accepts signed POST requests up to 4 MiB. Linear timestamps must be within 60 seconds of server time. Route it from pods labeled `factory-access=hooks`. Keep the UI and worker ports private. For GitHub, register `/hooks/github` on the configured repository with JSON payloads and the same secret. Subscribe to issues, issue comments, pull requests, check runs, workflow runs and pushes. A successful ping returns 202. Verify that `meta.synced` advances past `meta.dirty`. The listener verifies signatures and repository identity, deduplicates identical payloads for a day and requests a fresh read. It never runs instructions from a delivery. Worker coordination still checks PostgreSQL every second.

Linear is optional and adds a single team alongside GitHub issues. Set TF_LINEAR_TEAM to the team key and mount `linear-key` for a dedicated account and `linear-users.json` mapping immutable Linear member UUIDs to allowed GitHub logins. An empty object disables automatic starts from Linear. Add `linear-webhook-secret` and register `/hooks/linear` for issues and comments to enable signed refreshes. Keep the signing key unique to this integration. Restart both replicas after changing secrets.

Existing Linear tickets import without starting work. Apply the configured label as a mapped member for new work. Start follow-up comments with `@factory`. Replies from the inbox use the dedicated Linear account and include the sender's name. Code hosting, PR comments, checks and merges use the configured Code source, GitHub by default. The PR includes the Linear identifier and URL. Linear's own GitHub integration controls any automatic issue closure. Use only a team whose issue content is approved for the destination repository.

For Slack, configure two-way Slack Socket Mode for one channel (such as `#testing`): set `TF_SLACK_CHANNEL` to the channel name or ID and mount `slack-bot-token` (bot OAuth token), `slack-app-token` (app-level Socket Mode token with `connections:write`) and `slack-users.json` (mapping immutable Slack user IDs to allowed GitHub logins; an empty object disables inbound starts). Grant the Slack app `app_mentions:read`, `channels:history`, `channels:read`, `groups:history`, `groups:read`, `chat:write` and `im:write`, subscribe to `app_mention` and channel/group `message` events, and invite the bot to the configured channel. Mentions from mapped, allowed users create an idempotent GitHub issue and start work. Each run maintains one Block Kit progress message updated in place with `chat.update` on a durable timestamp (inside the mention thread for Slack mentions, or as a channel parent post for GitHub-started runs), showing a compact live step checklist, current activity, questions or outcomes, and ticket, inbox, PR and check links. Edits are coalesced and retried safely across replicas and restarts. Replies in the thread feed the same inbox conversation, and bot or unmapped messages are ignored. When a run waits for input, the bot sends one deduplicated question DM to the run starter if their GitHub login is paired in `slack-users.json`; unmapped starters and DM failures do not block channel updates.

Jira and Bitbucket are optional integrations alongside GitHub, Linear and Slack. Jira uses `/hooks/jira` with `jira-webhook-secret` and the Jira Cloud site, project and account described under [Jira tickets](#jira-tickets). Bitbucket uses `/hooks/bitbucket` with `bitbucket-webhook-secret` and the repository and service account described under [Bitbucket code hosting](#bitbucket-code-hosting). Both routes are served by the signed listener on port 8083; an unconfigured secret returns 404 and an invalid signature returns 403.

## Recovery

When migrating, stop the old writer before enabling new work. Set TF_IMPORT_EXISTING to true to import preexisting labels without replaying them. Check the inbox before retrying work. The old SQLite store is a separate archive. Sessions, logs and in-flight jobs require a PostgreSQL backup to survive loss of the database. GitHub can reconstruct open labeled tickets and visible results, but cannot reconstruct unpublished work.

Use a durable PostgreSQL endpoint and test backup restoration and primary failover separately. The application manifest does not deploy a database or elect a database primary. A single host, database or ingress can still interrupt service. The worker saves completed steps. Interrupted steps can repeat, so make setup and checks safe to retry. The workflow timeout defaults to 30 minutes and tops out at 24 hours. Heartbeat loss after three minutes triggers replacement, with at most three replacements. The idle limit is 30 minutes. Replacements share the original spending limit and deadline.

The audit table keeps the last 10,000 actions. Finished job logs expire after seven days. Ticket state is shared, but each replica caches its own inbox projection. The first request and reconnections transfer a full snapshot. Normal updates send changed tickets.

## Development

Follow the [test setup](TESTING.md#local-suite) for Python, Chromium and the isolated database. Run `python3 deploy/check-size.py` before adding a dependency or feature. The permanent ceiling is 10,000 physical production lines, including the UI and deployment code.
