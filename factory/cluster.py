"""Each attempt has a distinct name and a revocable, run-scoped grant."""
import hashlib
import hmac
import ssl
import time
from pathlib import Path

import httpx

_AGENT_CMD = ["python3", "/app/factory/worker.py"]


class _Runtime:
    def __init__(self, config, host):
        self.key = config["TF_WORKER_SECRET"].encode()
        if len(self.key) < 32:
            raise ValueError("Use a random worker secret of at least 32 bytes.")
        self.image, self.internal = config["AGENT_IMAGE"], f"http://{host}:8081"

    def token(self, job, attempt): return hmac.digest(self.key, f"{job}/{attempt}".encode(), "sha256").hex()
    def digest(self, job, attempt): return hashlib.sha256(self.token(job, attempt).encode()).hexdigest()
    def _name(self, job, attempt): return f"tf-{job}-{attempt}"
    def _request(self, label, method, url, data=None, ok=(), headers=None):
        try: r = self.client.request(method, url, json=data, headers=headers)
        except (httpx.HTTPError, OSError): raise RuntimeError(f"{label} unavailable.") from None
        if r.status_code in ok: return None
        if not r.is_success: raise RuntimeError(f"{label} rejected the request.")
        return r.json() if r.content else None


class Cluster(_Runtime):
    def __init__(self, config):
        super().__init__(config, config.get("TF_GATE_HOST") or config["FACTORY_SERVICE_HOST"])
        self.sa = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        namespace = (self.sa / "namespace").read_text().strip()
        self.url = f"https://kubernetes.default.svc/apis/batch/v1/namespaces/{namespace}/jobs"
        self.client = httpx.Client(verify=ssl.create_default_context(cafile=str(self.sa / "ca.crt")), timeout=8)

    def call(self, method, path="", data=None):
        try: token = (self.sa / "token").read_text().strip()
        except OSError: raise RuntimeError("Kubernetes unavailable.") from None
        return self._request("Kubernetes", method, self.url + path, data,
                             (409,) if method == "POST" else (404,), {"Authorization": "Bearer " + token})

    def _condition_ended(self, state):
        return any(c["type"] in ("FailureTarget", "Failed", "Complete", "SuccessCriteriaMet")
                   and c["status"] == "True" for c in state.get("conditions", []))

    def status(self, job, attempt):
        data = self.call("GET", f"/{self._name(job, attempt)}")
        return "missing" if not data else "ended" if self._condition_ended(data.get("status", {})) else "running"

    def delete(self, job, attempt):
        if attempt: self.call("DELETE", f"/{self._name(job, attempt)}", {"propagationPolicy": "Background"})

    def _job_body(self, job, attempt, deadline, image):
        name = self._name(job, attempt)
        container = dict(name="agent", image=image, command=_AGENT_CMD,
                         env=[dict(name="TF_INTERNAL", value=self.internal),
                              dict(name="TF_GRANT", value=self.token(job, attempt))],
                         resources=dict(requests=dict(cpu="500m", memory="768Mi"),
                                        limits=dict(cpu="1", memory="1Gi", **{"ephemeral-storage": "2Gi"})),
                         securityContext=dict(allowPrivilegeEscalation=False, capabilities=dict(drop=["ALL"])))
        pod = dict(automountServiceAccountToken=False, restartPolicy="Never", containers=[container],
                   securityContext=dict(runAsNonRoot=True, runAsUser=1000, seccompProfile=dict(type="RuntimeDefault")))
        spec = dict(backoffLimit=0, ttlSecondsAfterFinished=300,
                    template=dict(metadata=dict(labels=dict(app="agent")), spec=pod),
                    activeDeadlineSeconds=max(1, deadline - int(time.time())))
        return dict(apiVersion="batch/v1", kind="Job", metadata=dict(name=name), spec=spec)

    def start(self, job, attempt, deadline, image): self.call("POST", data=self._job_body(job, attempt, deadline, image))


class DockerCluster(_Runtime):
    def __init__(self, config, client=None, transport=None):
        super().__init__(config, config.get("TF_GATE_HOST") or "factory")
        self.network = config.get("TF_DOCKER_NETWORK") or "factory-gate"
        socket_path = config.get("TF_DOCKER_SOCKET") or "/var/run/docker.sock"
        self.client = client or httpx.Client(transport=transport or httpx.HTTPTransport(uds=socket_path),
                                             base_url="http://docker", timeout=15)

    def _call(self, method, path, data=None, ok=()): return self._request("Docker", method, path, data, ok)

    def status(self, job, attempt):
        data = self._call("GET", f"/containers/{self._name(job, attempt)}/json", ok=(404,))
        if not data: return "missing"
        state = data.get("State") or {}
        return "running" if state.get("Running") is True or state.get("Status") in ("created", "running", "restarting") else "ended"

    def delete(self, job, attempt):
        if attempt: self._call("DELETE", f"/containers/{self._name(job, attempt)}?force=1", ok=(404,))

    def start(self, job, attempt, deadline, image):
        name = self._name(job, attempt)
        body = dict(Image=image, User="1000:1000", Cmd=_AGENT_CMD,
                    Env=[f"TF_INTERNAL={self.internal}", f"TF_GRANT={self.token(job, attempt)}"],
                    HostConfig=dict(CapDrop=["ALL"], SecurityOpt=["no-new-privileges:true"], NetworkMode=self.network))
        self._call("POST", f"/containers/create?name={name}", body, ok=(409,))
        self._call("POST", f"/containers/{name}/start", ok=(304,))
