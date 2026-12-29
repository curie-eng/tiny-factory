"""Generated worker Job resources and scheduling fit without a cluster."""
import time

import httpx

from factory.cluster import Cluster


def cpu_millis(quantity):
    return int(quantity[:-1]) if quantity.endswith("m") else int(quantity) * 1000


def test_worker_job_requests_limits_and_three_fit_two_cpu_node(tmp_path):
    (tmp_path / "token").write_text("service-account-token")
    posted = []

    class Client:
        def request(self, method, url, json=None, headers=None):
            posted.append((method, url, json, headers))
            return httpx.Response(200, json={"kind": "Job"}, request=httpx.Request(method, url))

    cluster = object.__new__(Cluster)
    cluster.key = b"k" * 32
    cluster.image = "worker:v1"
    cluster.internal = "http://factory:8081"
    cluster.url = "https://kubernetes.default.svc/apis/batch/v1/namespaces/test/jobs"
    cluster.sa = tmp_path
    cluster.client = Client()
    cluster.start(7, 1, int(time.time()) + 300, "worker:v1")
    assert len(posted) == 1
    method, url, body, headers = posted[0]
    assert method == "POST" and url == cluster.url
    assert headers == {"Authorization": "Bearer service-account-token"}
    assert body["metadata"]["name"] == "tf-7-1"
    pod = body["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["restartPolicy"] == "Never"
    container, = pod["containers"]
    resources = container["resources"]
    assert resources == {
        "requests": {"cpu": "500m", "memory": "768Mi"},
        "limits": {"cpu": "1", "memory": "1Gi", "ephemeral-storage": "2Gi"},
    }
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
    }
    available = cpu_millis("2") - cpu_millis("200m")
    assert available == 1800
    assert 3 * cpu_millis(resources["requests"]["cpu"]) <= available
    env = {item["name"]: item["value"] for item in container["env"]}
    assert env == {"TF_INTERNAL": cluster.internal, "TF_GRANT": cluster.token(7, 1)}


def test_docker_cluster_lifecycle_and_idempotency():
    import hashlib
    import json

    import pytest

    from factory.cluster import DockerCluster

    calls = []
    responses = {}

    def handler(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, request.url.query.decode(), body))
        key = (request.method, request.url.path)
        if key in responses:
            val = responses[key]
            if isinstance(val, Exception):
                raise val
            status, payload = val
            return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)
        return httpx.Response(200, json={})

    base_config = {"TF_WORKER_SECRET": "k" * 32, "AGENT_IMAGE": "worker:v1"}
    with pytest.raises(ValueError):
        DockerCluster(dict(base_config, TF_WORKER_SECRET="short"), transport=httpx.MockTransport(handler))

    docker = DockerCluster(base_config, transport=httpx.MockTransport(handler))
    assert docker.internal == "http://factory:8081"
    assert docker.network == "factory-gate"
    assert docker.digest(7, 2) == hashlib.sha256(docker.token(7, 2).encode()).hexdigest()

    custom = DockerCluster(
        dict(base_config, TF_GATE_HOST="engine-gate", TF_DOCKER_NETWORK="custom-net"),
        transport=httpx.MockTransport(handler),
    )
    assert custom.internal == "http://engine-gate:8081"
    assert custom.network == "custom-net"

    responses[("POST", "/containers/create")] = (201, {"Id": "abc"})
    responses[("POST", "/containers/tf-7-2/start")] = (204, None)
    docker.start(7, 2, int(time.time()) + 300, "worker:v2")
    assert len(calls) == 2
    assert calls[0][0:3] == ("POST", "/containers/create", "name=tf-7-2")
    assert calls[0][3] == {
        "Image": "worker:v2",
        "User": "1000:1000",
        "Cmd": ["python3", "/app/factory/worker.py"],
        "Env": [f"TF_INTERNAL={docker.internal}", f"TF_GRANT={docker.token(7, 2)}"],
        "HostConfig": {
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "NetworkMode": "factory-gate",
        },
    }
    assert calls[1][0:3] == ("POST", "/containers/tf-7-2/start", "")

    calls.clear()
    responses[("POST", "/containers/create")] = (409, {"message": "exists"})
    responses[("POST", "/containers/tf-7-2/start")] = (304, None)
    docker.start(7, 2, int(time.time()) + 300, "worker:v2")
    assert len(calls) == 2

    responses[("GET", "/containers/tf-7-2/json")] = (404, None)
    assert docker.status(7, 2) == "missing"
    for state in ({"Running": True}, {"Status": "created"}, {"Status": "running"}, {"Status": "restarting"}):
        responses[("GET", "/containers/tf-7-2/json")] = (200, {"State": state})
        assert docker.status(7, 2) == "running"
    for state in ({"Status": "exited"}, {"Status": "dead"}, {}):
        responses[("GET", "/containers/tf-7-2/json")] = (200, {"State": state})
        assert docker.status(7, 2) == "ended"

    calls.clear()
    docker.delete(7, 0)
    assert calls == []
    responses[("DELETE", "/containers/tf-7-2")] = (404, None)
    docker.delete(7, 2)
    assert calls == [("DELETE", "/containers/tf-7-2", "force=1", None)]

    responses[("GET", "/containers/tf-7-2/json")] = (500, {"message": "boom"})
    with pytest.raises(RuntimeError, match="Docker rejected"):
        docker.status(7, 2)
    responses[("GET", "/containers/tf-7-2/json")] = httpx.ConnectError("down")
    with pytest.raises(RuntimeError, match="Docker unavailable"):
        docker.status(7, 2)
