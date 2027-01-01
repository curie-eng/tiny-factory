import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import time
from threading import Event, Thread

import pytest
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from werkzeug.serving import make_server

from factory.cluster import Cluster
from factory.engine import Engine
from factory.gate import create_gate
from factory.publish import Publisher
from factory.store import Store
from support import write_scripted_opencode
from test_publish import Fake, encode


class Repo(Fake):
    merged = 0
    branch = None
    base = "main"
    entries = []
    pr_num = 9

    def labels(self):
        return ["teeny-tiny", "bug"]

    def issues(self, label):
        return [dict(number=7, title="Change", body="A small change.", html_url="https://test/7",
                     label_id=1, label_actor="alex", comments=len(self.entries), user=dict(login="alex"),
                     created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")]

    def workflow(self):
        return 'check: test -f README.md'

    def pr(self, number):
        return dict(self.pull(), ci="passed", mergeable=True)

    def _make_pull(self):
        return dict(number=self.pr_num, state="closed" if self.merged else "open", merged=bool(self.merged),
                    head=dict(ref=self.branch, sha=self.git("rev-parse", self.branch)),
                    html_url=f"https://example.test/{self.pr_num}", base=dict(ref=self.base))

    def pull(self, number=None, timeout=None):
        return self._make_pull()

    def pulls(self):
        return [self._make_pull()] if self.created else []

    def find_pull(self, branch):
        return self._make_pull() if self.created else None

    def create_pull(self, branch, base, title, body):
        assert not self.created
        self.branch = branch
        self.created = True
        self.pr_body = body
        return self._make_pull()

    def comments(self, number):
        return self.entries.copy() if number == 7 else []

    def merge(self, number, sha, base=None):
        pull = self.pr(number)
        assert pull["head"]["sha"] == sha
        if base is not None:
            assert base == pull["base"]["ref"]
        self.merged += 1


class Jobs(Cluster):
    def __init__(self):
        self.key = os.urandom(32)
        self.image = "worker:v1"
        self.images = []
        self.started = {}

    def start(self, job, attempt, deadline, image):
        assert (job, attempt) not in self.started
        self.images.append(image)
        self.started[job, attempt] = "running"

    def status(self, job, attempt):
        return self.started.get((job, attempt), "missing")

    def delete(self, job, attempt):
        self.started.pop((job, attempt), None)


@pytest.fixture
def system(tmp_path, pg_uri):
    gh = Repo(tmp_path)
    gh.git("init", "-b", "main")
    gh.main(**{"README.md": "original\n"})
    publisher = Publisher(gh)
    jobs = Jobs()
    cfg = dict(TF_REPO=gh.repo, TF_ALLOWED_LOGINS="alex")
    with ConnectionPool(pg_uri, kwargs={"row_factory": dict_row}) as pool:
        nodes = [Engine(Store(pool), gh, gh, publisher, jobs, cfg) for _ in range(2)]
        yield nodes, gh, jobs, pool


def race(nodes, func):
    with concurrent.futures.ThreadPoolExecutor(2) as workers:
        return list(workers.map(func, nodes))


def start_worker(node, jobs, count=4):
    for _ in range(count):
        node.tick()
    assert jobs.started


def finish_pr(node, jobs, pool, files):
    key = max(jobs.started)
    response = create_gate(pool, {}).test_client().post(
        "/result", json=dict(status="pr", summary="Done", files=files),
        headers={"Authorization": "Bearer " + jobs.token(*key)})
    assert response.status_code == 200
    node.tick()


def finish_result(node, jobs, pool, files, **extra):
    key = max(jobs.started)
    response = create_gate(pool, {}).test_client().post(
        "/result", json=dict(status="pr", summary="Done", files=files, **extra),
        headers={"Authorization": "Bearer " + jobs.token(*key)})
    assert response.status_code == 200
    node.tick()


def run_gate_worker(gate, jobs, key, tmp_path):
    fake = write_scripted_opencode(tmp_path / "fake-opencode")
    server = make_server("127.0.0.1", 0, gate, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = dict(PATH="/usr/bin:/bin", HOME=str(tmp_path),
                   TF_GRANT=jobs.token(*key), TF_INTERNAL=f"http://127.0.0.1:{server.server_port}",
                   OPENCODE_BIN=str(fake))
        subprocess.run([sys.executable, "factory/worker.py"], check=True, env=env, timeout=20)
    finally:
        server.shutdown()
        thread.join(2)
        server.server_close()


def fail_with_checkpoint(node, jobs, pool, key):
    gate = create_gate(pool, {}).test_client()
    headers = {"Authorization": "Bearer " + jobs.token(*key)}
    cp = dict(index=1, summary="Plan done", plan="saved plan", test_command="test -f README.md",
              files={"partial.txt": encode("partial\n")})
    assert gate.post("/checkpoint", json=cp, headers=headers).status_code == 200
    assert gate.post("/result", json=dict(status="failed", summary="Spending limit reached."),
                     headers=headers).status_code == 200
    node.tick()
    return cp


def existing_pr(node, repo, jobs, pool):
    node.sync()
    start_worker(node, jobs)
    finish_pr(node, jobs, pool, {"README.md": encode("first\n")})
    assert node.state()["tickets"][0]["status"] == "pr_open"
    old = repo.pull()["head"]["sha"]
    with node.store.lock(7) as c:
        ticket = node.store.ticket(c, 7)
        node.queue(c, ticket, "alex", "Update", "work")
        node.save(c, ticket)
    start_worker(node, jobs)
    return old


def test_stale_post_push_read_confirms_without_duplicate_work(system):
    (a, _), repo, jobs, pool = system
    old = existing_pr(a, repo, jobs, pool)
    original = repo.pull
    reads = []

    def stale_then_current(number=None, timeout=None):
        reads.append(timeout)
        pull = original(number, timeout)
        if len(reads) == 1:
            return dict(pull, head=dict(pull["head"], sha=old))
        return pull

    repo.pull = stale_then_current
    repo.pr = lambda n: dict(original(), ci="running", mergeable=True)
    finish_pr(a, jobs, pool, {"README.md": encode("second\n")})
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open" and not ticket["failure"]
    assert ticket["head_sha"] != old and ticket["published_sha"] == ticket["head_sha"]
    assert len(reads) == 2 and all(t and t > 0 for t in reads)
    assert all(step["state"] == "done" for step in ticket["steps"])
    assert repo.git("rev-list", "--count", "main.." + repo.branch) == "2"
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "waiting_ci" and not ticket["failure"]
    assert len(jobs.started) == 2 and ticket["run"] == 2


def test_persistent_stale_confirmation_recovers_only_exact_sync(system, monkeypatch):
    (a, b), repo, jobs, pool = system
    old = existing_pr(a, repo, jobs, pool)
    original = repo.pull

    def stale(number=None, timeout=None):
        pull = original(number, timeout)
        return dict(pull, head=dict(pull["head"], sha=old))

    repo.pull = stale
    monkeypatch.setattr("factory.publish.time.sleep", lambda _: None)
    finish_pr(a, jobs, pool, {"README.md": encode("second\n")})
    pushed = repo.git("rev-parse", repo.branch)
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "failed" and ticket["group"] == "needs"
    assert "unconfirmed" in ticket["failure"].lower()
    assert pushed != old and ticket["published_sha"] == pushed and ticket["head_sha"] == pushed
    assert all(step["state"] != "live" for step in ticket["steps"])
    repo.pull = original
    repo.pr = lambda n: dict(repo.pull(), ci="running", mergeable=True)
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "waiting_ci" and not ticket["failure"]
    assert ticket["head_sha"] == ticket["published_sha"] == pushed
    assert ticket["ended_at"] > 0
    assert all(step["state"] == "done" for step in ticket["steps"])
    with a.store.lock(7) as c:
        current = a.store.ticket(c, 7)
        current.update(status="failed", failure="Agent failed.", ended_at=100)
        a.save(c, current)
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "failed" and ticket["failure"] == "Agent failed."


@pytest.mark.parametrize("mode", ["sha", "owner"])
def test_post_push_confirmation_rejects_unexpected_state(system, mode):
    (a, _), repo, jobs, pool = system
    existing_pr(a, repo, jobs, pool)
    original = repo.pull

    def bad(number=None, timeout=None):
        pull = original(number, timeout)
        if mode == "owner":
            repo.bot = False
        else:
            pull = dict(pull, head=dict(pull["head"], sha="f" * 40))
        return pull

    repo.pull = bad
    finish_pr(a, jobs, pool, {"README.md": encode("second\n")})
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "failed"
    assert "Unexpected published pull request" in ticket["failure"]
    assert not ticket.get("unconfirmed")
    assert ticket["published_sha"] != repo.git("rev-parse", repo.branch)


def test_stopped_linear_ticket_projects_new_pr(system):
    (a, _), repo, _, _ = system

    class LinearFake:
        login = "factory[bot]"
        source = "linear"

        def issues(self, label):
            return [dict(number=77, external_id="linear-77", external_source="linear", identifier="SHOP-77", title="Linear task",
                         html_url="https://linear.test/77", body="Do it", label_id=1, label_actor="alex",
                         user={"login": "alex"},
                         created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")]

        def comments(self, issue_id):
            return []

    a.external, a.ticket_source, a.import_existing = LinearFake(), "linear", True
    a.sync()
    with a.store.lock(77) as c:
        ticket = a.store.ticket(c, 77)
        assert ticket["status"] == "stopped"
        ticket["head_sha"] = "a" * 40
        a.save(c, ticket)
    repo.branch = "teeny-tiny/77-1"
    repo.git("branch", repo.branch)
    repo.created = True
    repo.pr = lambda n: dict(repo.pull(), ci="running", mergeable=True)
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "waiting_ci"
    assert ticket["pr_number"] == 9 and ticket["head_sha"] == repo.pull()["head"]["sha"]


def test_two_nodes_worker_recovery_and_reconstruction(system, tmp_path):
    nodes, gh, jobs, pool = system
    a, b = nodes
    a.sync()
    for _ in range(4):
        race(nodes, lambda e: e.tick())
    assert len(jobs.started) == 1
    key = next(iter(jobs.started))
    gate = create_gate(pool, {})
    old = gate.test_client()
    old.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(*key)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=0.012")
    assert old.post("/checkpoint", json=dict(index=1, summary="Plan", files={})).status_code == 200
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=0.037")
    jobs.image = "worker:v2"
    jobs.started[key] = "ended"
    b.tick()
    b.tick()
    assert old.post("/result", json=dict(status="no_pr", summary="Late")).status_code == 401
    assert jobs.images == ["worker:v1", "worker:v1"]
    assert len(jobs.started) == 2
    fake = write_scripted_opencode(tmp_path / "fake-opencode")
    server = make_server("127.0.0.1", 0, gate, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = dict(PATH="/usr/bin:/bin", HOME=str(tmp_path),
                   TF_GRANT=jobs.token(key[0], 2), TF_INTERNAL=f"http://127.0.0.1:{server.server_port}",
                   OPENCODE_BIN=str(fake))
        subprocess.run([sys.executable, "factory/worker.py"], check=True, env=env, timeout=20)
    finally:
        server.shutdown()
        thread.join(2)
        server.server_close()
    race(nodes, lambda e: e.tick())
    assert gh.created
    costs = [step["cost_usd"] for step in a.state()["tickets"][0]["steps"]]
    assert costs == pytest.approx([0.012, 0.025, 0])
    assert gh.git("show", gh.branch + ":README.md").count("Scripted agent run") == 1
    assert any("Resumed" in row["text"] for row in a.output(7, 0))
    with pool.connection() as c:
        c.execute("TRUNCATE inbox, jobs, meta, logs")
    b.sync()
    a.tick()
    assert len(jobs.started) == 2
    ticket = a.state()["tickets"][0]
    assert ticket["can_merge"]
    with pytest.raises(ValueError):
        a.action("merge", 7, {"sha": "wrong"}, "alex")
    assert gh.merged == 0

    def click(node):
        try:
            node.action("merge", 7, {"sha": ticket["head_sha"]}, "alex")
            return True
        except (BlockingIOError, ValueError):
            return False

    assert sum(race(nodes, click)) == gh.merged == 1
    assert b.state()["tickets"][0]["status"] == "merged"


def test_custom_timeout_first_contact_after_idle_window_stays_running(system, monkeypatch):
    (a, b), repo, jobs, pool = system
    started = int(time.time()) - 1900
    clock = [started]
    monkeypatch.setattr("factory.engine.now", lambda: clock[0])
    repo.workflow = lambda: "timeout: 2h\ncheck: test -f README.md"
    a.sync()
    for _ in range(4):
        a.tick()
    assert len(jobs.started) == 1
    key = next(iter(jobs.started))
    clock[0] = int(time.time())
    gate = create_gate(pool, {}).test_client()
    gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(*key)
    assert gate.get("/task").status_code == 200
    b.tick()
    assert a.state()["tickets"][0]["status"] == "running"
    assert set(jobs.started) == {key}
    with pool.connection() as c:
        job = a.store.job(c, 7)
        assert job["contacted"] and job["heartbeat"] is None


def test_lease_and_stop(system):
    nodes, gh, jobs, pool = system
    a, b = nodes
    a.sync()
    for _ in range(4):
        a.tick()
    key = next(iter(jobs.started))
    gate = create_gate(pool, {}).test_client()
    gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(*key)
    assert gate.post("/heartbeat").status_code == 200
    assert a.state()["tickets"][0]["status"] == "running"
    with pool.connection() as c:
        c.execute("UPDATE jobs SET heartbeat=heartbeat-181")
    b.tick()
    a.tick()
    assert key not in jobs.started and (key[0], 2) in jobs.started
    b.action("stop", 7, {}, "alex")
    assert not jobs.started
    assert a.state()["tickets"][0]["status"] == "stopped"


def test_uncontacted_claims_stay_queued_past_heartbeat_window_and_expire(system, monkeypatch):
    (a, b), _, jobs, pool = system
    now = int(time.time())
    a.sync()
    for number in (8, 9):
        with a.store.lock(number) as c:
            a.store.save(c, dict(number=number, title=f"Ticket {number}", body="Change", created_at=now,
                                 updated_at=now + number, status="queued", started_by="alex", run=0,
                                 request="", kind="work", steps=[], messages=[]))
    for _ in range(4):
        a.tick()
    assert len(jobs.started) == 3
    assert {t["status"] for t in a.state()["tickets"]} == {"queued"}
    assert {t["group"] for t in a.state()["tickets"]} == {"queued"}
    assert all(t["can_stop"] for t in a.state()["tickets"])
    assert all(not any(s["state"] == "live" for s in t["steps"]) for t in a.state()["tickets"])
    with pool.connection() as c:
        job_ids = {r["ticket"]: r["id"] for r in c.execute("SELECT id,ticket FROM jobs")}
    key = (job_ids[7], 1)
    expected = {(job_ids[number], 1) for number in (7, 8, 9)}
    gate = create_gate(pool, {}).test_client()
    gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(*key)
    assert gate.get("/task").status_code == 200
    later = now + 181
    monkeypatch.setattr("factory.engine.now", lambda: later)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET contacted=%s, heartbeat=%s WHERE ticket=7", (later, later))
    a.tick()
    assert len(jobs.started) == 3 and set(jobs.started) == expected
    tickets = {t["number"]: t for t in a.state()["tickets"]}
    assert tickets[7]["status"] == "running"
    assert any(s["state"] == "live" for s in tickets[7]["steps"])
    for number in (8, 9):
        assert tickets[number]["status"] == "queued" and tickets[number]["group"] == "queued"
        assert tickets[number]["can_stop"]
        assert not any(s["state"] == "live" for s in tickets[number]["steps"])
        with pool.connection() as c:
            assert c.execute("SELECT data->>'status' AS status FROM inbox WHERE number=%s", (number,)).fetchone()["status"] == "running"
    b.action("stop", 8, {}, "alex")
    assert next(t for t in b.state()["tickets"] if t["number"] == 8)["status"] == "stopped"
    assert len(jobs.started) == 2
    with pool.connection() as c:
        c.execute("UPDATE jobs SET deadline=0 WHERE ticket=9")
    a.tick()
    tickets = {t["number"]: t for t in a.state()["tickets"]}
    assert tickets[9]["status"] == "failed" and "limit" in tickets[9]["failure"]
    assert len(jobs.started) == 1 and all(key[1] == 1 for key in jobs.started)


def test_contact_rotation_preserves_checkpoint_and_deadline_and_rejects_stale_grant(system):
    (a, b), _, jobs, pool = system
    a.sync()
    for _ in range(4):
        a.tick()
    job_id, attempt = next(iter(jobs.started))
    assert attempt == 1
    with pool.connection() as c:
        original = a.store.job(c, 7)["deadline"]
    assert a.state()["tickets"][0]["status"] == "queued"
    old = create_gate(pool, {}).test_client()
    old.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(job_id, 1)
    assert old.get("/task").status_code == 200
    assert a.state()["tickets"][0]["status"] == "running"
    assert old.post("/checkpoint", json=dict(index=1, summary="Plan", files={})).status_code == 200
    assert old.post("/heartbeat").status_code == 200
    with pool.connection() as c:
        c.execute("UPDATE jobs SET heartbeat=heartbeat-181")
    b.tick()
    with pool.connection() as c:
        job = b.store.job(c, 7)
        assert job["id"] == job_id and job["attempt"] == 2 and job["deadline"] == original
        assert job["contacted"] is None and job["heartbeat"] is None and job["progress"] == 1
    queued = b.state()["tickets"][0]
    assert queued["status"] == "queued" and queued["group"] == "queued"
    assert [s["state"] for s in queued["steps"][:2]] == ["done", "pending"]
    a.tick()
    assert len(jobs.started) == 1 and (job_id, 2) in jobs.started
    assert old.get("/task").status_code == 401
    assert old.post("/checkpoint", json=dict(index=2, summary="Late", files={})).status_code == 401
    with pool.connection() as c:
        job = a.store.job(c, 7)
        assert job["attempt"] == 2 and job["contacted"] is None and job["progress"] == 1
    fresh = create_gate(pool, {}).test_client()
    fresh.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(job_id, 2)
    assert fresh.get("/task").json["checkpoint"]["index"] == 1
    with pool.connection() as c:
        job = a.store.job(c, 7)
        assert job["attempt"] == 2 and job["contacted"] and job["deadline"] == original
    a.tick()
    running = a.state()["tickets"][0]
    assert running["status"] == "running"
    assert [s["state"] for s in running["steps"][:2]] == ["done", "live"]


def test_review_and_revision_progress_states_and_costs(system):
    (a, _), repo, jobs, pool = system
    repo.workflow = lambda: (
        "workflow:\n"
        "  - name: Plan\n    do: Read\n    read_only: true\n"
        "  - name: Implement\n    do: Edit\n"
        "  - name: PR Review\n    do: Review\n    read_only: true\n    review: true\n"
    )
    a.sync()
    start_worker(a, jobs)
    key = next(iter(jobs.started))
    gate = create_gate(pool, {}).test_client()
    headers = {"Authorization": "Bearer " + jobs.token(*key)}
    assert gate.get("/task", headers=headers).status_code == 200
    a.tick()
    steps = a.state()["tickets"][0]["steps"]
    assert [s["state"] for s in steps] == ["live", "pending", "pending", "pending"]

    def checkpoint(index, active, spent, cost_key=None):
        with pool.connection() as c:
            c.execute("UPDATE jobs SET spent=%s", (spent,))
        body = dict(index=index, summary="step", files={}, active=active, partial=True)
        if cost_key is not None:
            body["cost_key"] = cost_key
        assert gate.post("/checkpoint", json=body, headers=headers).status_code == 200
        a.tick()
        ticket = a.state()["tickets"][0]
        states = [s["state"] for s in ticket["steps"]]
        assert "live" in states
        return ticket["steps"]

    checkpoint(1, 1, 0.10)
    steps = checkpoint(2, 2, 0.25)
    assert [s["state"] for s in steps] == ["done", "done", "live", "pending"]
    steps = checkpoint(3, 3, 0.40)
    assert steps[2]["cost_usd"] == pytest.approx(0.15)
    steps = checkpoint(4, 1, 0.50)
    assert [s["state"] for s in steps] == ["done", "live", "pending", "pending"]
    steps = checkpoint(4, 3, 0.70, "5:1")
    assert [s["state"] for s in steps] == ["done", "done", "done", "live"]
    assert steps[1]["cost_usd"] == pytest.approx(0.35)
    steps = checkpoint(4, 2, 0.70, "6:3")
    assert [s["state"] for s in steps] == ["done", "done", "live", "pending"]
    assert steps[3]["cost_usd"] == pytest.approx(0.10)
    steps = checkpoint(4, 2, 0.85, "7:2")
    assert [s["state"] for s in steps] == ["done", "done", "live", "pending"]
    assert steps[2]["cost_usd"] == pytest.approx(0.30)


def test_conflict_progress_attributes_prior_spend_to_implement_before_review(system):
    (a, _), repo, jobs, pool = system
    repo.workflow = lambda: (
        "workflow:\n"
        "  - name: Plan\n    do: Read\n    read_only: true\n"
        "  - name: Implement\n    do: Edit\n"
        "  - name: PR Review\n    do: Review\n    read_only: true\n    review: true\n"
    )
    a.sync()
    start_worker(a, jobs)
    key = next(iter(jobs.started))
    gate = create_gate(pool, {}).test_client()
    headers = {"Authorization": "Bearer " + jobs.token(*key)}
    assert gate.get("/task", headers=headers).status_code == 200
    a.tick()

    def checkpoint(index, active, spent, cost_key):
        with pool.connection() as c:
            c.execute("UPDATE jobs SET spent=%s", (spent,))
        body = dict(index=index, summary="step", files={}, active=active, partial=True, cost_key=cost_key)
        assert gate.post("/checkpoint", json=body, headers=headers).status_code == 200
        a.tick()
        ticket = a.state()["tickets"][0]
        states = [s["state"] for s in ticket["steps"]]
        assert "live" in states
        return ticket["steps"]

    steps = checkpoint(0, 1, 0.0, "progress")
    assert [s["state"] for s in steps] == ["done", "live", "pending", "pending"]
    steps = checkpoint(0, 2, 0.40, "5:1")
    assert [s["state"] for s in steps] == ["done", "done", "live", "pending"]
    assert steps[1]["cost_usd"] == pytest.approx(0.40)
    steps = checkpoint(0, 2, 0.40, "progress")
    assert [s["state"] for s in steps] == ["done", "done", "live", "pending"]
    assert steps[1]["cost_usd"] == pytest.approx(0.40)
    steps = checkpoint(0, 2, 0.70, "6:2")
    assert [s["state"] for s in steps] == ["done", "done", "live", "pending"]
    assert steps[1]["cost_usd"] == pytest.approx(0.40)
    assert steps[2]["cost_usd"] == pytest.approx(0.30)


def test_merge_waits_for_matching_checks_and_can_cancel(system):
    (a, b), gh, jobs, pool = system
    gh.branch = "teeny-tiny/7-1"
    gh.git("branch", gh.branch)
    gh.created = True
    checks = ["running"]
    gh.pr = lambda n: dict(gh.pull(), ci=checks[0], mergeable=True)
    a.sync()
    fields = {"sha": gh.pull()["head"]["sha"]}
    assert a.action("merge", 7, fields, "alex")["ticket"]["status"] == "merging"
    b.action("cancel_merge", 7, fields, "alex")
    a.sync()
    assert not gh.merged
    a.action("merge", 7, fields, "alex")
    checks[0] = "passed"
    b.sync()
    assert gh.merged == 1


def test_deferred_merge_rejects_base_change(system):
    (a, b), gh, _, _ = system
    gh.branch = "teeny-tiny/7-1"
    gh.git("branch", gh.branch)
    gh.created = True
    gh.pr = lambda n: dict(gh.pull(), ci="running", mergeable=True)
    a.sync()
    sha = gh.pull()["head"]["sha"]
    assert a.action("merge", 7, {"sha": sha}, "alex")["ticket"]["status"] == "merging"
    gh.base = "release"
    gh.pr = lambda n: dict(gh.pull(), ci="passed", mergeable=True)
    b.sync()
    assert not gh.merged
    assert b.state()["tickets"][0]["status"] == "pr_open"
    with b.store.lock(7) as c:
        stored = b.store.ticket(c, 7)
    assert "approval" not in stored and stored["base_branch"] == "release"
    gh.base = "main"
    gh.pr = lambda n: dict(gh.pull(), ci="running", mergeable=True)
    a.sync()
    assert a.action("merge", 7, {"sha": sha}, "alex")["ticket"]["status"] == "merging"
    gh.pr = lambda n: dict(gh.pull(), ci="passed", mergeable=True)
    b.sync()
    assert gh.merged == 1


def test_refused_deferred_merge_is_isolated_and_next_ticket_imports(system):
    (a, _), gh, _, _ = system
    gh.branch = "teeny-tiny/7-1"
    gh.git("branch", gh.branch)
    gh.created = True
    gh.pr = lambda n: dict(gh.pull(), ci="running", mergeable=True)
    a.sync()
    fields = {"sha": gh.pull()["head"]["sha"]}
    a.action("merge", 7, fields, "alex")

    def refuse(number, sha, base=None):
        raise ValueError("Branch protection blocked the merge.")

    gh.merge = refuse
    gh.pr = lambda n: dict(gh.pull(), ci="passed", mergeable=True)
    issue7 = gh.issues("teeny-tiny")[0]
    issue8 = dict(number=8, title="Second change", body="Another change.",
                  html_url="https://test/8", label_id=2, label_actor="alex", comments=0,
                  user=dict(login="alex"), created_at="2026-01-02T00:00:00Z",
                  updated_at="2026-01-02T00:00:00Z")
    gh.issues = lambda label: [issue7, issue8]
    with a.store.lock(-1) as c:
        a.store.put(c, "synced", 0)
    a.sync()
    with a.store.lock(7) as c:
        stored = a.store.ticket(c, 7)
    assert stored["status"] == "failed" and "approval" not in stored
    assert "refused" in stored["failure"].lower()
    assert "blocked the merge" in stored["failure"]
    assert a.store.get("synced") > 0
    tickets = {t["number"]: t for t in a.state()["tickets"]}
    assert tickets[8]["status"] == "queued"


def test_blocked_pull_request_is_not_merged(system):
    (a, b), gh, _, _ = system
    gh.branch = "teeny-tiny/7-1"
    gh.git("branch", gh.branch)
    gh.created = True
    checks = "running"
    gh.pr = lambda n: dict(gh.pull(), ci=checks, mergeable=True)
    a.sync()
    a.action("merge", 7, {"sha": gh.pull()["head"]["sha"]}, "alex")
    checks = "passed"
    gh.pr = lambda n: dict(gh.pull(), ci="passed", mergeable=True, mergeable_state="blocked")
    calls = []
    gh.merge = lambda number, sha, base=None: calls.append((number, sha))
    b.sync()
    assert not calls
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open"
    assert not ticket["mergeable"] and not ticket["can_merge"]


def test_git_prepare_timeout_isolated_per_ticket(system, monkeypatch):
    (a, _), gh, _, pool = system
    issue7 = gh.issues("teeny-tiny")[0]
    issue8 = dict(issue7, number=8, title="Second", html_url="https://test/8")
    gh.issues = lambda label: [issue7, issue8]
    a.sync()
    a.tick()
    with pool.connection() as c:
        assert {a.store.ticket(c, n)["status"] for n in (7, 8)} == {"running"}
    real_run = subprocess.run
    calls = []

    def timeout_once(*args, **kwargs):
        calls.append(kwargs.get("timeout"))
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr("factory.publish.subprocess.run", timeout_once)
    a.tick()
    with pool.connection() as c:
        ticket7 = a.store.ticket(c, 7)
        assert ticket7["status"] == "running" and ticket7["errors"] == 1
        assert not a.store.ticket(c, 8).get("errors")
        assert a.store.job(c, 8)["prepared"]
    assert calls and all(value is not None and 0 < value <= 120 for value in calls)


def test_git_publish_timeout_isolated_per_ticket(system, monkeypatch):
    (a, _), repo, jobs, pool = system
    existing_pr(a, repo, jobs, pool)
    key = max(jobs.started)
    gate = create_gate(pool, {}).test_client()
    gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(*key)
    response = gate.post("/result", json=dict(status="pr", summary="Done",
                                               files={"README.md": encode("second\n")}))
    assert response.status_code == 200
    now = int(time.time())
    with a.store.lock(8) as c:
        a.store.save(c, dict(number=8, title="Second", body="Change", created_at=now, updated_at=now,
                             status="queued", started_by="alex", run=0, request="", kind="work",
                             steps=[], messages=[]))
    real_run = subprocess.run
    calls = []

    def timeout_once(*args, **kwargs):
        calls.append(kwargs.get("timeout"))
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr("factory.publish.subprocess.run", timeout_once)
    a.tick()
    assert calls and calls[0] <= 120
    with pool.connection() as c:
        ticket7 = a.store.ticket(c, 7)
        assert ticket7["status"] == "running" and ticket7["errors"] == 1
        assert a.store.ticket(c, 8)["status"] == "running"
        assert a.store.job(c, 7)["result"] is not None


def test_git_timeout_retries_reach_terminal_failure(system, monkeypatch):
    (a, _), _, _, pool = system
    a.sync()
    a.tick()

    def always_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))

    monkeypatch.setattr("factory.publish.subprocess.run", always_timeout)
    for errors in range(1, 5):
        a.tick()
        with pool.connection() as c:
            ticket = a.store.ticket(c, 7)
        assert ticket["status"] == "running" and ticket["errors"] == errors
    a.tick()
    with pool.connection() as c:
        ticket = a.store.ticket(c, 7)
    assert ticket["status"] == "failed"
    assert ticket["failure"] == "Agent service unavailable."


def test_expired_unprepared_job_skips_git_and_advances_next(system, monkeypatch):
    (a, _), _, _, pool = system
    a.sync()
    a.tick()
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket["started_at"] = 0
        a.save(c, ticket)
    with pool.connection() as c:
        assert a.store.job(c, 7)["deadline"] is None
    monkeypatch.setattr(a.publisher, "prepare",
                        lambda *args, **kwargs: pytest.fail("Git prepare ran for an expired job"))
    now = int(time.time())
    with a.store.lock(8) as c:
        a.store.save(c, dict(number=8, title="Second", body="Change", created_at=now, updated_at=now,
                             status="queued", started_by="alex", run=0, request="", kind="work",
                             steps=[], messages=[]))
    a.tick()
    tickets = {t["number"]: t for t in a.state()["tickets"]}
    assert tickets[7]["status"] == "failed" and "limit" in tickets[7]["failure"]
    with pool.connection() as c:
        assert a.store.ticket(c, 8)["status"] == "running"
        assert a.store.job(c, 7) is None
        assert a.store.job(c, 8) is not None


def test_web_reply_uses_token_and_tracks_sent_and_last_comment(system):
    (a, _), gh, _, _ = system
    a.sync()
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket.update(status="question", question="Need input")
        a.save(c, ticket)
    calls = []
    gh.comment = lambda *args: calls.append(args) or {"id": 123}
    fields = dict(id="web-1", text="Use the token path.")
    result = a.action("answer", 7, fields, "alex", "user-token")
    identity = hashlib.sha256(b"alex:7:web-1").hexdigest()
    assert result["ticket"]["status"] == "queued"
    assert calls == [(7, "Use the token path.", f"<!-- tf:answer:{identity} -->", "user-token")]
    a.action("answer", 7, fields, "alex", "user-token")
    assert len(calls) == 1
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
    assert ticket["sent"] == [identity]
    assert ticket["last_comment"] == 123
    assert ticket["messages"][-1]["name"] == "alex" and ticket["messages"][-1]["text"] == "Use the token path."


def test_resume_context_for_answer_paths_carries_prior_question_summary_and_bounded_thread(system):
    (a, _), gh, _, pool = system
    a.sync()
    gh.comment = lambda *args: {"id": 500}

    def seed(messages=None):
        with a.store.lock(7) as c:
            ticket = a.store.ticket(c, 7)
            ticket.update(status="question", question="Use A or B?",
                          summary="Prior plan: choose A or B",
                          messages=messages if messages is not None else [
                              {"at": i, "who": "person", "name": "alex", "text": f"msg-{i}"} for i in range(20)
                          ])
            a.save(c, ticket)

    def task_after():
        a.tick()
        a.tick()
        with pool.connection() as c:
            return a.store.job(c, 7)["task"]

    def check(task, expected_request):
        assert task["prior_question"] == "Use A or B?"
        assert task["prior_summary"] == "Prior plan: choose A or B"
        assert expected_request in task["request"]
        assert "Use A or B?" in json.dumps(task)
        assert 0 < len(task["recent_messages"]) <= 10
        assert any("B" in m["text"] for m in task["recent_messages"])

    seed()
    a.action("answer", 7, {"id": "ctx-web", "text": "B"}, "alex", "token")
    web_task = task_after()
    check(web_task, "B")
    assert len(web_task["recent_messages"]) == 10
    assert "msg-19" in json.dumps(web_task["recent_messages"])
    assert "msg-0" not in json.dumps(web_task["recent_messages"])
    a.action("stop", 7, {}, "alex")

    seed()
    with a.store.lock(7) as c:
        a.store.bind_slack_thread(c, "C1", "100.1", 7)
    assert a.handle_slack(dict(login="alex", channel="C1", ts="100.2", thread_ts="100.1", text="B")) == 7
    check(task_after(), "B")
    a.action("stop", 7, {}, "alex")

    gh.entries = [dict(id=600, body="@demo B", user=dict(login="alex", type="User"),
                       created_at="2099-01-01T00:02:00Z")]
    seed(messages=[])
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket["last_comment"] = 0
        a.save(c, ticket)
    a.sync()
    check(task_after(), "B")


def test_linear_reply_tracks_history_and_rejects_disconnected(system):
    (a, _), _, _, _ = system
    a.sync()
    calls = []

    class LinearFake:
        login = "factory[bot]"
        source = "linear"

        def comment(self, issue_id, body, marker):
            calls.append((issue_id, body, marker))
            return {"id": 55}

    a.external = LinearFake()
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket.update(external_id="linear-7", external_source="linear", status="question", question="Need input")
        a.save(c, ticket)
    fields = dict(id="linear-1", text="Answer @alex")
    assert a.action("answer", 7, fields, "alex", "user-token")["ticket"]["status"] == "queued"
    identity = hashlib.sha256(b"alex:7:linear-1").hexdigest()
    assert calls == [("linear-7", "alex\nAnswer @\u200balex", f"<!-- tf:local:{identity} -->")]
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
    assert ticket["sent"] == [identity]
    assert ticket["last_comment"] == 55
    assert ticket["messages"][-1]["name"] == "alex" and ticket["messages"][-1]["text"] == "Answer @alex"
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket["status"] = "question"
        a.save(c, ticket)
    a.external = None
    with pytest.raises(ValueError, match="disconnected"):
        a.action("answer", 7, dict(id="linear-2", text="Another reply"), "alex", None)
    assert len(calls) == 1


def test_slack_reply_routes_linear_and_keeps_disconnected_guard(system):
    (a, _), _, _, _ = system
    a.sync()
    calls = []

    class LinearFake:
        login = "factory[bot]"
        source = "linear"

        def comment(self, issue_id, body, marker):
            calls.append((issue_id, body, marker))
            return {"id": 321}

    a.external = LinearFake()
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket.update(external_id="linear-7", external_source="linear", status="running")
        a.save(c, ticket)
        a.store.bind_slack_thread(c, "C1", "100.1", 7)
    msg = dict(login="alex", channel="C1", ts="100.2", thread_ts="100.1", text="Hello from Slack")
    identity = hashlib.sha256(b"alex:7:slack:C1:100.2").hexdigest()
    assert a.handle_slack(msg) == 7
    assert calls == [("linear-7", "alex\nHello from Slack", f"<!-- tf:local:{identity} -->")]
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
    assert ticket["sent"] == [identity]
    assert ticket["last_comment"] == 321
    assert ticket["messages"][-1]["name"] == "alex" and ticket["messages"][-1]["text"] == "Hello from Slack"
    a.external = None
    assert a.handle_slack(dict(msg, ts="100.3", text="Again")) is None
    assert len(calls) == 1


def test_import_and_followup_are_idempotent(system):
    (a, b), gh, _, pool = system
    a.import_existing = True
    a.sync()
    assert b.state()["tickets"][0]["status"] == "stopped"
    called = []
    gh.comment = lambda *args: called.append(args) or {"id": 77}
    fields = dict(id="request-1", text="Keep the second test too.")
    for node in [a, b]:
        node.action("message", 7, fields, "alex")
    assert len(called) == 1
    assert b.state()["tickets"][0]["status"] == "queued"
    assert "sent" not in b.state()["tickets"][0]


def test_cache_across_nodes(system):
    from factory.web import create_app
    (a, b), gh, _, pool = system
    a.sync()
    app = create_app(a, pool, dict(TF_ADMIN_USER="alex", TF_ADMIN_PASSWORD="local"))
    client = app.test_client()
    assert client.post("/login", data=dict(username="alex", password="local")).status_code == 303
    first = client.get("/api/state")
    headers = {"If-None-Match": first.headers["ETag"]}
    state = a.state
    a.state = lambda: pytest.fail("Unchanged projection rebuilt")
    assert client.get("/api/state", headers=headers).status_code == 304
    a.state = state
    b.action("stop", 7, {}, "alex")
    changed = client.get("/api/state", headers=headers)
    assert changed.status_code == 200 and changed.json["tickets"][0]["status"] == "stopped"


def test_retry_restores_checkpoint_and_skips_plan(system, tmp_path):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    key = max(jobs.started)
    cp = fail_with_checkpoint(a, jobs, pool, key)
    with pool.connection() as c:
        stored = a.store.ticket(c, 7)
        assert not a.store.job(c, 7)
    assert stored["status"] == "failed"
    assert stored["resume"]["branch"] == stored["branch"]
    assert stored["resume"]["checkpoint"] == cp
    assert "resume" not in a.state()["tickets"][0]

    a.action("retry", 7, {}, "alex")
    start_worker(a, jobs)
    new_key = max(jobs.started)
    assert new_key[0] > key[0]
    with pool.connection() as c:
        job = a.store.job(c, 7)
        assert job["task"]["checkpoint"] == cp
        assert job["checkpoint"] == cp and job["progress"] == 1
        assert "resume" not in a.store.ticket(c, 7)
    gate = create_gate(pool, {})
    run_gate_worker(gate, jobs, new_key, tmp_path)
    a.tick()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open"
    assert repo.git("show", repo.branch + ":partial.txt") == "partial"
    assert "Scripted agent run" in repo.git("show", repo.branch + ":README.md")
    assert not any(row["text"].startswith("Scripted plan") for row in a.output(7, 0))
    with pool.connection() as c:
        stored = a.store.ticket(c, 7)
    assert "resume" not in stored and "resume" not in ticket


@pytest.mark.parametrize("moved", ["base", "head"])
def test_retry_discards_checkpoint_when_base_or_head_moved(system, moved):
    (a, _), repo, jobs, pool = system
    if moved == "head":
        repo.git("checkout", "-b", "teeny-tiny/7-1")
        (repo.path / "README.md").write_text("branch\n")
        repo.git("add", "README.md")
        repo.git("commit", "-m", "Branch change")
        branch_sha = repo.git("rev-parse", "HEAD")
        repo.git("checkout", "main")
    a.sync()
    if moved == "head":
        with a.store.lock(7) as c:
            ticket = a.store.ticket(c, 7)
            ticket.update(branch="teeny-tiny/7-1", head_sha=branch_sha)
            a.save(c, ticket)
    start_worker(a, jobs)
    fail_with_checkpoint(a, jobs, pool, max(jobs.started))
    with pool.connection() as c:
        assert a.store.ticket(c, 7)["resume"]["checkpoint"]["index"] == 1
    if moved == "base":
        (repo.path / "README.md").write_text("moved base\n")
        repo.git("add", "README.md")
        repo.git("commit", "-m", "Move base")
    else:
        repo.git("checkout", "teeny-tiny/7-1")
        (repo.path / "README.md").write_text("moved head\n")
        repo.git("add", "README.md")
        repo.git("commit", "-m", "Move head")
        new_sha = repo.git("rev-parse", "HEAD")
        repo.git("checkout", "main")
        with a.store.lock(7) as c:
            ticket = a.store.ticket(c, 7)
            ticket["head_sha"] = new_sha
            a.save(c, ticket)
    a.action("retry", 7, {}, "alex")
    start_worker(a, jobs)
    new_key = max(jobs.started)
    with pool.connection() as c:
        job = a.store.job(c, 7)
        stored = a.store.ticket(c, 7)
    assert "resume" not in stored
    assert job["task"].get("checkpoint") is None
    assert job["checkpoint"] is None and job["progress"] is None
    gate = create_gate(pool, {})
    response = gate.test_client().get(
        "/task", headers={"Authorization": "Bearer " + jobs.token(*new_key)})
    assert response.status_code == 200 and response.json["checkpoint"] is None


def test_stop_clears_saved_resume(system):
    (a, _), _, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    fail_with_checkpoint(a, jobs, pool, max(jobs.started))
    a.action("retry", 7, {}, "alex")
    a.action("stop", 7, {}, "alex")
    with pool.connection() as c:
        assert "resume" not in a.store.ticket(c, 7)
    assert a.state()["tickets"][0]["status"] == "stopped"


def test_stop_blocks_pre_stop_comment_restart(system):
    (a, _), gh, jobs, _ = system
    a.sync()
    start_worker(a, jobs)
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        assert ticket["status"] == "running" and ticket["run"] == 1
        ticket["last_comment"] = 0
        a.save(c, ticket)
    pre = dict(id=600, body="@demo restart", user=dict(login="alex", type="User"),
               created_at="2026-01-01T00:02:00Z")
    gh.entries = [pre]
    a.action("stop", 7, {}, "alex")
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "stopped" and ticket["run"] == 1
    post = dict(id=601, body="@demo again", user=dict(login="alex", type="User"),
                created_at="2099-01-01T00:00:00Z")
    gh.entries = [pre, post]
    a.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    start_worker(a, jobs)
    ticket = a.state()["tickets"][0]
    assert ticket["run"] == 2


def test_stop_blocks_pre_stop_comment_after_moved_pr_head(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("first\n")})
    repo.entries = [dict(id=500, body="@demo follow up", user=dict(login="alex", type="User"),
                         created_at="2099-01-01T00:00:01Z")]
    a.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    a.action("stop", 7, {}, "alex")
    pre = dict(id=600, body="@demo restart", user=dict(login="alex", type="User"),
               created_at="2026-01-01T00:02:00Z")
    repo.entries = [pre]
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket["last_comment"] = 0
        a.save(c, ticket)
    repo.git("checkout", repo.branch)
    (repo.path / "README.md").write_text("moved\n")
    repo.git("add", "README.md")
    repo.git("commit", "-m", "Move head")
    repo.git("checkout", "main")
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open" and ticket["run"] == 1
    post = dict(id=601, body="@demo again", user=dict(login="alex", type="User"),
                created_at="2099-01-01T00:00:00Z")
    repo.entries = [pre, post]
    a.sync()
    assert a.state()["tickets"][0]["status"] == "queued"


def test_stop_blocks_pre_stop_comment_after_retry_run_completes(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    a.action("stop", 7, {}, "alex")
    a.action("retry", 7, {}, "alex")
    assert a.state()["tickets"][0]["stopped_at"] > 0
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("first\n")})
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open" and ticket["run"] == 2
    pre = dict(id=600, body="@demo restart", user=dict(login="alex", type="User"),
               created_at="2026-01-01T00:02:00Z")
    repo.entries = [pre]
    with a.store.lock(7) as c:
        stored = a.store.ticket(c, 7)
        stored["last_comment"] = 0
        a.save(c, stored)
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open" and ticket["run"] == 2
    post = dict(id=601, body="@demo again", user=dict(login="alex", type="User"),
                created_at="2099-01-01T00:00:00Z")
    repo.entries = [pre, post]
    a.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    start_worker(a, jobs)
    assert a.state()["tickets"][0]["run"] == 3


def test_stop_blocks_pre_stop_review_and_inline_comment(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("first\n")})
    repo.entries = [dict(id=500, body="@demo follow up", user=dict(login="alex", type="User"),
                         created_at="2099-01-01T00:00:01Z")]
    a.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    a.action("stop", 7, {}, "alex")
    repo.entries = []
    pre_review = {"id": 501, "state": "CHANGES_REQUESTED", "body": "Pre stop review.",
                  "submitted_at": "2026-01-01T00:03:00Z", "user": {"login": "alex", "type": "User"}}
    pre_inline = {"id": 502, "pull_request_review_id": 501, "path": "README.md", "line": 1,
                  "diff_hunk": "@@ -1 +1 @@", "body": "@demo pre stop inline",
                  "created_at": "2026-01-01T00:03:01Z", "user": {"login": "alex", "type": "User"}}
    repo.reviews = lambda number: [pre_review]
    repo.review_comments = lambda number: []
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket["last_comment"] = 0
        a.save(c, ticket)
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "stopped" and ticket["run"] == 1
    repo.reviews = lambda number: []
    repo.review_comments = lambda number: [pre_inline]
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket["last_comment"] = 0
        a.save(c, ticket)
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "stopped" and ticket["run"] == 1
    post_review = {"id": 601, "state": "CHANGES_REQUESTED", "body": "Post stop review.",
                   "submitted_at": "2099-01-01T00:03:00Z", "user": {"login": "alex", "type": "User"}}
    repo.reviews = lambda number: [pre_review, post_review]
    repo.review_comments = lambda number: []
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["kind"] == "message"
    assert "Post stop review." in ticket["request"]
    a.action("stop", 7, {}, "alex")
    post_inline = {"id": 602, "pull_request_review_id": 601, "path": "README.md", "line": 1,
                   "diff_hunk": "@@ -1 +1 @@", "body": "@demo post stop inline",
                   "created_at": "2099-01-01T00:03:01Z", "user": {"login": "alex", "type": "User"}}
    repo.reviews = lambda number: [pre_review, post_review]
    repo.review_comments = lambda number: [pre_inline, post_inline]
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["kind"] == "message"
    assert "@demo post stop inline" in ticket["request"]


def test_close_clears_saved_resume(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("first\n")})
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open"
    with a.store.lock(7) as c:
        stored = a.store.ticket(c, 7)
        stored["resume"] = dict(branch=stored["branch"], head=stored["head_sha"], default_sha="x",
                                checkpoint=dict(index=1))
        a.save(c, stored)
    repo.close = lambda number, sha: None
    a.action("close", 7, {"sha": ticket["head_sha"]}, "alex")
    with pool.connection() as c:
        stored = a.store.ticket(c, 7)
    assert stored["status"] == "closed" and "resume" not in stored


def test_closed_ticket_retry_resets_state_and_opens_fresh_pr(system):
    (a, b), repo, jobs, pool = system
    old_branch = "teeny-tiny/7-1"
    repo.branch = old_branch
    repo.git("checkout", "-b", old_branch)
    repo.created = True
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open" and ticket["pr_number"] == 9
    old_sha = ticket["head_sha"]
    repo.merged = 1
    closed_pull = dict(number=9, state="closed", head=dict(ref=old_branch, sha=old_sha),
                       base=dict(ref="main"), html_url="https://example.test/9", ci="passed", mergeable=True)
    repo.pulls = lambda: [closed_pull]
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "closed" and ticket["pr_number"] == 9
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t.update(cost_usd=1.25, conflict=True, ci="failed", ci_url="https://ci/9", behind=True, mergeable=False,
                 resume=dict(branch=old_branch, head=old_sha, default_sha="x", checkpoint=dict(index=1)),
                 auto_repairs=[["9", old_sha]], approval=dict(sha=old_sha, actor="alex", pr=9, at=1))
        t["messages"].append(dict(at=1, who="person", name="alex", text="prior"))
        a.save(c, t)
    a.action("retry", 7, {}, "alex")
    with pool.connection() as c:
        t = a.store.ticket(c, 7)
    assert t["status"] == "queued" and t["kind"] == "work"
    for key in ("pr_number", "pr_url", "branch", "head_sha", "conflict", "ci", "ci_url",
                "behind", "mergeable", "resume", "auto_repairs", "approval"):
        assert key not in t
    assert t["cost_usd"] == 1.25 and any(m.get("text") == "prior" for m in t["messages"])
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and "pr_number" not in ticket
    a.action("stop", 7, {}, "alex")
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "stopped" and "pr_number" not in ticket
    a.action("retry", 7, {}, "alex")
    start_worker(a, jobs)
    with pool.connection() as c:
        t = a.store.ticket(c, 7)
    new_branch = t["branch"]
    assert new_branch != old_branch and t["kind"] == "work"
    prs = {9: closed_pull}

    def find_pull(branch):
        return next((p for p in prs.values() if p["head"]["ref"] == branch), None)

    def create_pull(branch, base, title, body):
        assert base == "main"
        p = dict(number=10, state="open", head=dict(ref=branch, sha=repo.git("rev-parse", branch)),
                 base=dict(ref=base), html_url="https://example.test/10", ci="passed", mergeable=True)
        prs[10] = p
        return p

    repo.find_pull = find_pull
    repo.create_pull = create_pull
    repo.pulls = lambda: list(prs.values())
    repo.pr = lambda number: prs[number]
    finish_pr(a, jobs, pool, {"README.md": encode("fresh\n")})
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open" and ticket["pr_number"] == 10
    assert ticket["branch"] == new_branch and ticket["pr_url"].endswith("/10")
    assert ticket["head_sha"] != old_sha
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open" and ticket["pr_number"] == 10


def test_closed_ticket_message_replies_on_issue_and_queues_work(system):
    (a, _), repo, _, pool = system
    old_branch = "teeny-tiny/7-1"
    repo.branch = old_branch
    repo.git("checkout", "-b", old_branch)
    repo.created = True
    a.sync()
    ticket = a.state()["tickets"][0]
    old_sha = ticket["head_sha"]
    repo.merged = 1
    repo.pulls = lambda: [dict(number=9, state="closed", head=dict(ref=old_branch, sha=old_sha),
                               base=dict(ref="main"), html_url="https://example.test/9", ci="passed", mergeable=True)]
    a.sync()
    assert a.state()["tickets"][0]["status"] == "closed"
    calls = []
    repo.comment = lambda number, body, marker, token=None: calls.append((number, body, marker)) or {"id": 55}
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t.update(cost_usd=0.5, pr_url="https://example.test/9", branch=old_branch, head_sha=old_sha,
                 conflict=True, ci="failed", ci_url="x", behind=True, mergeable=False,
                 resume=dict(x=1), auto_repairs=[[9]], approval=dict(sha=old_sha))
        t["messages"].append(dict(at=1, who="person", name="alex", text="old"))
        a.save(c, t)
    a.action("message", 7, {"id": "m1", "text": "Start over."}, "alex")
    assert calls and calls[0][0] == 7 and "Start over." in calls[0][1]
    with pool.connection() as c:
        t = a.store.ticket(c, 7)
    assert t["status"] == "queued" and t["kind"] == "work" and t["request"] == "Start over."
    for key in ("pr_number", "pr_url", "branch", "head_sha", "conflict", "ci", "ci_url",
                "behind", "mergeable", "resume", "auto_repairs", "approval"):
        assert key not in t
    assert t["cost_usd"] == 0.5 and any(m["text"] == "old" for m in t["messages"])
    assert t["messages"][-1]["text"] == "Start over."



@pytest.mark.parametrize("reason", ["new_commit", "expired", "failed_checks"])
def test_waiting_approval_cannot_survive_invalidating_event(system, reason, monkeypatch):
    (a, b), gh, _, _ = system
    gh.branch = "teeny-tiny/7-1"
    gh.git("branch", gh.branch)
    gh.created = True
    checks = "running"
    gh.pr = lambda n: dict(gh.pull(), ci=checks, mergeable=True)
    a.sync()
    a.action("merge", 7, {"sha": gh.pull()["head"]["sha"]}, "alex")
    checks = "passed"
    if reason == "new_commit":
        gh.git("checkout", gh.branch)
        gh.git("commit", "--allow-empty", "-m", "Unreviewed")
    elif reason == "expired":
        import time
        monkeypatch.setattr("factory.engine.now", lambda: int(time.time()) + 86401)
    else:
        checks = "failed"
    b.sync()
    checks = "passed"
    a.sync()
    assert gh.merged == 0
    assert a.state()["tickets"][0]["status"] == "pr_open"


@pytest.mark.parametrize("limit", ["deadline", "idle", "replacements"])
def test_run_limits_are_terminal_across_replicas(system, limit):
    (a, b), _, jobs, pool = system
    a.sync()
    for _ in range(4):
        a.tick()
    if limit == "replacements":
        for attempt in range(1, 5):
            key = max(jobs.started)
            assert key[1] == attempt
            jobs.started[key] = "ended"
            b.tick()
            a.tick()
        assert len(jobs.started) == 4
    else:
        if limit == "idle":
            key = next(iter(jobs.started))
            gate = create_gate(pool, {}).test_client()
            gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(*key)
            assert gate.get("/task").status_code == 200
        with pool.connection() as c:
            if limit == "idle":
                c.execute("UPDATE jobs SET touched=touched-1801, contacted=contacted-1801")
            else:
                c.execute("UPDATE jobs SET deadline=0")
        b.tick()
        assert not jobs.started
    a.tick()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "failed" and ticket["failure"]
    with pool.connection() as c:
        assert not a.store.job(c, 7)


def test_external_merge_closing_issue_updates_cached_ticket(system):
    (a, b), gh, jobs, _ = system
    gh.branch = "teeny-tiny/7-1"
    gh.git("branch", gh.branch)
    gh.created = True
    a.sync()
    assert a.state()["tickets"][0]["status"] == "pr_open"
    gh.issues = lambda label: []
    gh.merged = 1
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "merged" and ticket["group"] == "done"
    assert not ticket["can_merge"] and ticket["messages"][0]["text"] == "A small change."
    assert not jobs.started and gh.merged == 1


def test_cold_start_default_model(system):
    (a, _), _, _, _ = system
    assert a.settings()["default_model"] == "deepseek/deepseek-v4.1-flash"


def test_settings_concurrency_requires_at_least_one(system):
    (a, _), _, _, _ = system
    assert a.settings()["max_concurrent"] == 3
    for value in ("4", "10", "20"):
        a.action("settings", None, {"max_concurrent": value}, "alex")
        assert a.settings()["max_concurrent"] == int(value)
    for value in ("0", "-1"):
        with pytest.raises(ValueError, match="Enter a whole number of at least one."):
            a.action("settings", None, {"max_concurrent": value}, "alex")



def test_step_labels_persist_and_filter_run_plan(system):
    (a, _), repo, jobs, pool = system
    issue = repo.issues("teeny-tiny")[0]
    repo.issues = lambda label: [dict(issue, labels=[" BUG ", "bug", "teeny-tiny"])]
    repo.workflow = lambda: """workflow:
  - name: Triage
    do: Read
    read_only: true
    labels: [bug, " ci-failure "]
    model: cpa/triage
  - name: Plan
    do: Plan
    read_only: true
  - name: Replicate
    do: Repro
    labels: [documentation]
    model: cpa/repro
  - name: Implement
    do: Edit
check: test -f README.md
"""
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["labels"] == ["BUG", "teeny-tiny"]
    start_worker(a, jobs)
    with pool.connection() as c:
        task = a.store.job(c, 7)["task"]
    assert [s["name"] for s in task["steps"]] == ["Triage", "Plan", "Implement", "Check"]
    assert a.state()["tickets"][0]["models"] == ["cpa/triage", a.settings()["default_model"]]
    assert [s["name"] for s in a.settings()["workflow_steps"]] == [
        "Triage", "Plan", "Replicate", "Implement"]


def test_slack_created_ticket_keeps_labels_for_first_run(system):
    (a, _), repo, jobs, pool = system
    repo.workflow = lambda: """workflow:
  - name: Triage
    do: Read
    read_only: true
    labels: [teeny-tiny]
  - name: Implement
    do: Edit
check: test -f README.md
"""
    repo.create_issue = lambda title, body, labels, marker: dict(
        number=11, title=title, body=body, html_url="https://test/11",
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        user=dict(login=repo.login, type="Bot"), labels=labels)
    a.sync()
    n = a.handle_slack(dict(login="alex", channel="C1", ts="1.1", text="Do thing", mentioned=True))
    ticket = next(t for t in a.state()["tickets"] if t["number"] == n)
    assert ticket["labels"] == ["teeny-tiny"]
    start_worker(a, jobs)
    with pool.connection() as c:
        task = a.store.job(c, n)["task"]
    assert [s["name"] for s in task["steps"]] == ["Triage", "Implement", "Check"]


def test_eval_run_filters_steps_when_ticket_has_labels(system):
    (a, _), repo, jobs, pool = system
    repo.workflow = lambda: "check: test -f README.md\n"
    a.sync()
    case = a.eval_case({"ticket": 7, "held_out_files": {}}, "alex")
    wf = """workflow:
  - name: Triage
    do: Read
    read_only: true
    labels: [bug]
  - name: Plan
    do: Plan
    read_only: true
"""
    suite = a.eval_suite({"cases": [case["id"]], "variants": [{"model": "cpa/candidate", "workflow": wf}],
                          "spend_limit_usd": 1.0}, "alex")
    n = suite["runs"][0]
    with a.store.lock(n) as c:
        t = a.store.ticket(c, n)
        t["labels"] = ["BUG"]
        a.advance(c, t)
        assert [s["name"] for s in t["steps"]] == ["Triage", "Plan", "Check"]


def test_workflow_steps_come_from_repository_yaml_and_snapshot(system):
    (a, b), repo, _, pool = system
    repo.workflow = lambda: """timeout: 2h
check: test -f README.md
workflow:
  - name: Plan
    do: Read
    read_only: true
  - name: Plan review
    do: Review
    read_only: true
    model: cpa/review
  - name: Implement
    do: Build
"""
    a.sync()
    a.action("stop", 7, {}, "alex")
    with pool.connection() as c:
        saved = a.store.get("settings", {}, c=c)
        saved["custom_steps"] = [dict(name="Custom", do="Old")]
        a.store.put(c, "settings", saved)
    settings = a.settings()
    assert "workflow_custom" not in settings
    assert [s["name"] for s in settings["workflow_steps"]] == ["Plan", "Plan review", "Implement"]
    assert settings["workflow_steps"][1]["model"] == "cpa/review"
    revision = settings["workflow_revision"]
    with pytest.raises(ValueError, match="changed"):
        a.action("settings", None, dict(default_model="cpa/base", workflow_revision="stale"), "alex")
    a.action("settings", None, dict(default_model="cpa/base", workflow_revision=revision), "alex")
    with pool.connection() as c:
        assert "custom_steps" not in a.store.get("settings", {}, c=c)
    a.action("retry", 7, {}, "alex")
    b.tick()
    b.tick()
    with pool.connection() as c:
        task = a.store.job(c, 7)["task"]
    assert task["default_model"] == "cpa/base"
    assert task["steps"][1]["model"] == "cpa/review"
    assert task["timeout"] == 7200 and task["check"] == "test -f README.md"
    with pool.connection() as c:
        assert a.store.job(c, 7)["task"] == task
    a.action("stop", 7, {}, "alex")
    assert a.state()["tickets"][0]["models"] == ["cpa/base", "cpa/review"]


def test_missing_setup_reports_unconfigured_requirements(system):
    (a, _), _, _, _ = system
    base = dict(tickets="github", code="github", github={"configured": True},
                linear={"configured": False}, jira={"configured": False}, model={"configured": True})

    def with_status(**changes):
        a.providers = SimpleNamespace(status=lambda: base | changes, model_config=lambda c=None: (None, None))

    assert a.state()["missing_setup"] == []
    with_status(github={"configured": False})
    assert a.state()["missing_setup"] == ["tickets", "code"]
    with_status(tickets="linear")
    assert a.state()["missing_setup"] == ["tickets"]
    with_status(code="bitbucket", bitbucket={"configured": False})
    assert a.state()["missing_setup"] == ["code"]
    with_status(model={"configured": False})
    assert a.state()["missing_setup"] == ["model"]
    with_status(tickets="both", linear={"configured": True}, github={"configured": False})
    assert a.state()["missing_setup"] == ["tickets", "code"]
    with_status(tickets="both", linear={"configured": True})
    assert a.state()["missing_setup"] == []

    def broken():
        raise AttributeError("provider status unavailable")

    a.providers = SimpleNamespace(status=broken, model_config=lambda c=None: (None, None))
    assert a.state()["missing_setup"] == ["tickets", "code", "model"]
    a.providers = SimpleNamespace(status=lambda: (_ for _ in ()).throw(KeyError("tickets")),
                                  model_config=lambda c=None: (None, None))
    assert a.state()["missing_setup"] == ["tickets", "code", "model"]


def test_provider_save_serializes_with_claim_and_rejects_stale_workflow(system, monkeypatch):
    import socket

    from factory.providers import Providers

    (a, b), repo, _, pool = system
    original_resolve = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host == "provider.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original_resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    first = Providers(pool, "provider-secret-" * 3, {}, None, None)
    second = Providers(pool, "provider-secret-" * 3, {}, None, None)
    a.providers, b.providers = first, second
    version, _ = first.read()
    first.update(dict(provider="model", action="connect", version=str(version),
                      base_url="https://provider.test/v1", key="old-key", model="openai/gpt-4.1"))
    repo.workflow = lambda: """timeout: 2h
check: test -f README.md
workflow:
  - name: Plan
    do: Read
    read_only: true
  - name: Implement
    do: Build
    model: anthropic/claude-3.5-sonnet
"""
    a.sync()
    a.action("stop", 7, {}, "alex")
    a.action("settings", None, dict(workflow_revision=a.settings()["workflow_revision"],
                                    default_model="openai/gpt-4.1"), "alex")
    stale_revision = a.settings()["workflow_revision"]
    a.action("retry", 7, {}, "alex")
    version, _ = first.read()
    entered, release = Event(), Event()
    original_settings = b.settings

    def paused(c=None):
        if c is not None:
            entered.set()
            assert release.wait(5)
        return original_settings(c)

    b.settings = paused
    claim_errors = []

    def claim():
        try:
            b.tick()
        except Exception as exc:
            claim_errors.append(exc)

    claim_thread = Thread(target=claim, daemon=True)
    claim_thread.start()
    assert entered.wait(5)
    saving, saved = Event(), Event()
    save_errors = []

    def save():
        saving.set()
        try:
            first.update(dict(provider="model", action="save", version=str(version),
                              base_url="https://provider.test/v1", key="new-key"))
        except Exception as exc:
            save_errors.append(exc)
        finally:
            saved.set()

    save_thread = Thread(target=save, daemon=True)
    save_thread.start()
    assert saving.wait(5)
    assert not saved.wait(0.2)
    release.set()
    claim_thread.join(5)
    save_thread.join(5)
    assert not claim_thread.is_alive() and not save_thread.is_alive()
    assert not claim_errors and not save_errors
    with pool.connection() as c:
        ticket = b.store.ticket(c, 7)
        route = c.execute("SELECT model_route FROM jobs WHERE ticket=7").fetchone()["model_route"]
    assert ticket["status"] == "running"
    assert ticket["task"]["default_model"] == "openai/gpt-4.1"
    assert ticket["task"]["steps"][1]["model"] == "anthropic/claude-3.5-sonnet"
    assert ticket["models"] == ["openai/gpt-4.1", "anthropic/claude-3.5-sonnet"]
    assert second.read()[0] == version + 1 and second.model()["key"] == "new-key"
    assert second.model()["model"] == "openai/gpt-4.1"
    assert second.route(route) == {"base_url": "https://provider.test/v1", "key": "old-key"}
    a.action("stop", 7, {}, "alex")
    version, _ = second.read()
    first.update(dict(provider="model", action="save", version=str(version),
                      base_url="https://provider.test/v1", key="rotated-key"))
    assert second.model()["key"] == "rotated-key" and second.read()[0] == version + 1
    assert second.model()["model"] == "openai/gpt-4.1"
    repo.workflow = lambda: "timeout: 3h\ncheck: test -f README.md"
    a.sync()
    with pytest.raises(ValueError, match="changed"):
        a.action("settings", None, dict(workflow_revision=stale_revision,
                                        default_model="openai/gpt-4.1"), "alex")
    a.action("settings", None, dict(workflow_revision=a.settings()["workflow_revision"],
                                    default_model="openai/gpt-4.1"), "alex")
    assert [s["name"] for s in a.settings()["workflow_steps"]] == ["Plan", "Implement"]


def test_running_job_keeps_models_and_route_while_model_settings_save(system, monkeypatch):
    import socket

    from factory.providers import Providers

    (a, _), _, _, pool = system
    original_resolve = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host.endswith(".test"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original_resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    providers = Providers(pool, "provider-secret-" * 3, {}, None, None)
    a.providers = providers
    version, _ = providers.read()
    providers.update(dict(provider="model", action="connect", version=str(version),
                          base_url="https://old.test/v1", key="old-key", model="openai/gpt-4.1"))
    a.sync()
    a.tick()
    a.tick()
    with pool.connection() as c:
        task = a.store.job(c, 7)["task"]
    assert task["default_model"] == "openai/gpt-4.1"
    version, _ = providers.read()
    providers.update(dict(provider="model", action="save", version=str(version),
                          base_url="https://new.test/v1", key="new-key"))
    default = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"
    a.action("settings", None, dict(default_model=default,
                                    workflow_revision=a.settings()["workflow_revision"]), "alex")
    with pool.connection() as c:
        job = a.store.job(c, 7)
        route = c.execute("SELECT model_route FROM jobs WHERE ticket=7").fetchone()["model_route"]
    assert job["task"] == task
    assert a.state()["tickets"][0]["models"] == ["openai/gpt-4.1"]
    assert providers.route(route) == {"base_url": "https://old.test/v1", "key": "old-key"}
    assert a.settings()["default_model"] == default
    assert providers.model()["model"] == default and providers.model()["key"] == "new-key"


def test_queued_ticket_picks_up_model_changes_on_claim(system, monkeypatch):
    import socket

    from factory.providers import Providers

    (a, b), repo, _, pool = system
    original_resolve = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host.endswith(".test"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original_resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    providers = Providers(pool, "provider-secret-" * 3, {}, None, None)
    a.providers = b.providers = providers
    version, _ = providers.read()
    providers.update(dict(provider="model", action="connect", version=str(version),
                          base_url="https://old.test/v1", key="old-key"))
    default = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"
    repo.workflow = lambda: f"""workflow:
  - name: Plan
    do: Read
    read_only: true
    model: {default}
  - name: Implement
    do: Build
    model: openai/gpt-4.1
"""
    a.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    version, _ = providers.read()
    providers.update(dict(provider="model", action="save", version=str(version),
                          base_url="https://new.test/v1", key="new-key"))
    a.action("settings", None, dict(workflow_revision=a.settings()["workflow_revision"],
                                    default_model=default), "alex")
    assert providers.model()["model"] == default and providers.model()["key"] == "new-key"
    b.tick()
    b.tick()
    with pool.connection() as c:
        job = a.store.job(c, 7)
        route = c.execute("SELECT model_route FROM jobs WHERE ticket=7").fetchone()["model_route"]
    assert job["task"]["default_model"] == default
    assert job["task"]["steps"][0]["model"] == default
    assert job["task"]["steps"][1]["model"] == "openai/gpt-4.1"
    assert route is None


def test_multi_label_and_bounded_repair(system):
    (a,b), repo, _, _ = system
    repo.labels = lambda: ["bug", "teeny-tiny"]
    a.ticket_source = b.ticket_source = "github"
    for source, labels in [("linear", ["bug"]), ("github", ["made-up"])]:
        with pytest.raises(ValueError):
            a.action("settings", None, dict(label_source=source, labels=labels), "alex")
    a.action("settings", None, dict(label_source="github", labels=repo.labels(), repair_ci="true"), "alex")
    assert b.settings()["labels"] == repo.labels()
    a.sync()
    with a.store.lock(7) as c:
        t = a.store.ticket(c,7)
        t.update(status="pr_open",run=1,pr_number=9,head_sha="abc",published_sha="abc")
        a.save(c,t)
    p = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1",sha="abc"),
             base=dict(ref="main"),html_url="https://example.test/9",ci="failed")
    repo.pulls = lambda:[p]
    repo.pr = lambda n:p
    b.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    with a.store.lock(7) as c:
        t = a.store.ticket(c,7)
        t.update(status="failed")
        a.save(c,t)
    a.sync()
    assert a.state()["tickets"][0]["status"] != "queued"


def test_removed_start_label_stops_queued_ticket_before_claim(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    repo.issues = lambda label: []
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "stopped" and ticket["dismissed"]
    assert ticket["summary"] == "Start label removed."
    a.action("dismiss", None, {"tickets": [7]}, "alex")
    assert a.state()["tickets"][0]["summary"] == "Cleared by you."
    a.action("undo", None, {"tickets": [7]}, "alex")
    assert a.state()["tickets"][0]["summary"] == "Start label removed."
    a.action("dismiss", None, {"tickets": [7]}, "alex")
    assert ticket["group"] == "done" and ticket["ended_at"] > 0
    a.tick()
    assert not jobs.started
    with pool.connection() as c:
        assert not a.store.job(c, 7)


def test_running_label_removal_confirms_label_and_preserves_pr_tickets(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    real = repo.issues
    calls = []

    def transient(label):
        calls.append(label)
        return [] if len(calls) == 1 else real(label)

    repo.issues = transient
    a.sync()
    with a.store.lock(7) as c:
        assert a.store.ticket(c, 7)["status"] == "running"
    assert len(calls) == 2 and jobs.started
    repo.issues = real
    key = next(iter(jobs.started))
    gate = create_gate(pool, {}).test_client()
    gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(*key)
    assert gate.get("/task").status_code == 200
    a.tick()
    assert any(step["state"] == "live" for step in a.state()["tickets"][0]["steps"])
    now = int(time.time())
    with a.store.lock(8) as c:
        a.store.save(c, dict(number=8, title="PR ticket", body="", created_at=now, updated_at=now,
                             status="running", started_by="alex", run=1, pr_number=9, ci="running",
                             mergeable=True, head_sha="abc", summary="", steps=[], messages=[]))
    repo.issues = lambda label: []
    a.sync()
    tickets = {t["number"]: t for t in a.state()["tickets"]}
    ticket = tickets[7]
    assert ticket["status"] == "stopped" and ticket["dismissed"]
    assert ticket["summary"] == "Start label removed."
    assert all(step["state"] != "live" for step in ticket["steps"])
    assert not jobs.started
    with pool.connection() as c:
        assert not a.store.job(c, 7)
    pr_ticket = tickets[8]
    assert pr_ticket["status"] == "running" and pr_ticket["pr_number"] == 9
    assert pr_ticket["ci"] == "running" and pr_ticket["mergeable"] is True
    assert not pr_ticket.get("dismissed") and pr_ticket["summary"] == ""


def test_relabel_restarts_removed_ticket_only_for_authorized_actor(system):
    (a, b), repo, jobs, _ = system
    issue = repo.issues("teeny-tiny")[0]
    a.sync()
    repo.issues = lambda label: []
    a.sync()
    assert a.state()["tickets"][0]["status"] == "stopped"
    repo.issues = lambda label: [dict(issue, label_actor="stranger")]
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "stopped" and ticket["dismissed"]
    assert ticket["summary"] == "Start label removed."
    a.tick()
    assert not jobs.started
    repo.issues = lambda label: [dict(issue, label_actor="alex", label_id=2)]
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and not ticket["dismissed"]
    assert ticket["summary"] == "" and ticket["started_by"] == "alex"
    start_worker(a, jobs)


def test_output_uses_ticket_run_numbers_even_with_other_jobs_and_paging(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    with pool.connection() as c:
        c.execute("ALTER TABLE jobs ALTER COLUMN id RESTART WITH 19")
    for _ in range(4):
        a.tick()
    client = create_gate(pool, {}).test_client()
    client.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + jobs.token(19, 1)
    for text in ["Planning", "Reviewing"]:
        assert client.post("/log", json=dict(kind="say", text=text)).status_code == 200
    first = next(row for row in a.output(7,0) if row["text"] == "Planning")
    assert first["run"] == 1
    assert a.output(7,first["seq"])[0]["run"] == 1


def queue_ticket(node, number, kind, updated_at):
    with node.store.lock(number) as c:
        node.store.save(c, dict(number=number, title=f"Ticket {number}", body="Change",
                                created_at=updated_at, updated_at=updated_at, status="queued",
                                started_by="alex", run=0, request="", kind=kind,
                                steps=[], messages=[]))


def claimed_ticket(pool):
    with pool.connection() as c:
        row = c.execute("SELECT ticket FROM jobs").fetchone()
    return row["ticket"] if row else None


def test_queued_conflict_repair_precedes_older_work(system):
    (a, _), _, _, pool = system
    a.action("settings", None, {"max_concurrent": 1}, "alex")
    queue_ticket(a, 5, "work", 100)
    queue_ticket(a, 44, "conflict", 200)
    a.tick()
    assert claimed_ticket(pool) == 44


def test_queued_ci_repair_precedes_older_work(system):
    (a, _), _, _, pool = system
    a.action("settings", None, {"max_concurrent": 1}, "alex")
    queue_ticket(a, 5, "work", 100)
    queue_ticket(a, 44, "ci", 200)
    a.tick()
    assert claimed_ticket(pool) == 44


def test_queued_conflict_repair_precedes_ci_repair(system):
    (a, _), _, _, pool = system
    a.action("settings", None, {"max_concurrent": 1}, "alex")
    queue_ticket(a, 44, "ci", 100)
    queue_ticket(a, 45, "conflict", 200)
    a.tick()
    assert claimed_ticket(pool) == 45


def test_queued_tickets_same_tier_keep_updated_at_order(system):
    (a, _), _, _, pool = system
    a.action("settings", None, {"max_concurrent": 1}, "alex")
    queue_ticket(a, 5, "work", 200)
    queue_ticket(a, 9, "work", 100)
    a.tick()
    assert claimed_ticket(pool) == 9


def test_queued_tickets_same_tier_keep_number_order(system):
    (a, _), _, _, pool = system
    a.action("settings", None, {"max_concurrent": 1}, "alex")
    queue_ticket(a, 8, "work", 100)
    queue_ticket(a, 7, "work", 100)
    a.tick()
    assert claimed_ticket(pool) == 7


def test_authorized_imported_conflict_uses_current_factory_pr_only(system):
    (a,b), repo, _, _ = system
    a.action("settings", None, {"repair_conflicts":"true"}, "alex")
    p = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1",sha="abc"),
             base=dict(ref="main"),html_url="https://example.test/9",ci="passed",mergeable_state="dirty")
    repo.pulls = lambda:[p]
    repo.pr = lambda n:p
    issue = repo.issues("teeny-tiny")[0]
    repo.issues = lambda label:[dict(issue,label_actor="stranger")]
    a.sync()
    assert b.state()["tickets"][0]["status"] == "pr_open"
    repo.issues = lambda label:[issue]
    b.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    assert a.state()["tickets"][0]["kind"] == "conflict"


def reset_pr_open(node, **fields):
    with node.store.lock(7) as c:
        t = node.store.ticket(c, 7)
        t.update(status="pr_open", **fields)
        node.save(c, t)


def test_auto_conflict_repair_dedups_state_and_caps(system):
    (a, b), repo, _, _ = system
    a.action("settings", None, {"repair_conflicts": "true"}, "alex")
    a.sync()
    p = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="abc"),
             base=dict(ref="main", sha="base-1"), html_url="https://example.test/9",
             ci="passed", mergeable_state="dirty")
    repo.pulls = lambda: [p]
    repo.pr = lambda n: p
    reset_pr_open(a)
    b.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    assert a.state()["tickets"][0]["kind"] == "conflict"
    reset_pr_open(a)
    b.sync()
    assert a.state()["tickets"][0]["status"] == "pr_open"
    p = dict(p, base=dict(ref="main", sha="base-2"))
    b.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    assert len(a.state()["tickets"][0]["auto_repairs"]) == 2


def test_auto_ci_repair_dedups_head_and_caps(system):
    (a, b), repo, _, _ = system
    a.action("settings", None, {"repair_ci": "true"}, "alex")
    a.sync()
    p = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="head-1"),
             base=dict(ref="main", sha="base-1"), html_url="https://example.test/9",
             ci="failed", failed_checks=["tests"])
    repo.pulls = lambda: [p]
    repo.pr = lambda n: p
    reset_pr_open(a)
    b.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    assert a.state()["tickets"][0]["kind"] == "ci"
    reset_pr_open(a)
    b.sync()
    assert a.state()["tickets"][0]["status"] == "pr_open"
    p = dict(p, head=dict(ref="teeny-tiny/7-1", sha="head-2"))
    b.sync()
    assert a.state()["tickets"][0]["status"] == "queued"
    assert len(a.state()["tickets"][0]["auto_repairs"]) == 2


def test_branch_update_preserves_ownership_and_rejects_external_head(system):
    (a, b), repo, _, _ = system
    a.action("settings", None, {"repair_ci": "true"}, "alex")
    a.sync()
    pull = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="updated-head"),
                base=dict(ref="main", sha="base-1"), html_url="https://example.test/9",
                ci="failed", failed_checks=["tests"])
    repo.pulls = lambda: [pull]
    repo.pr = lambda n: pull
    repo.commits = lambda branch=None: [dict(
        sha="updated-head", parents=[{"sha": "published-head"}, {"sha": "base-1"}],
        author=dict(login="web-flow", type="User"), committer=dict(login="web-flow", type="User"))]
    reset_pr_open(a, run=1, pr_number=9, head_sha="published-head",
                  published_sha="published-head", started_by="alex")
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["kind"] == "ci"

    external = dict(pull, head=dict(ref="teeny-tiny/7-1", sha="external-head"))
    repo.pulls = lambda: [external]
    repo.pr = lambda n: external
    repo.commits = lambda branch=None: [dict(
        sha="external-head", parents=[{"sha": "published-head"}, {"sha": "base-1"}],
        author=dict(login="stranger", type="User"), committer=dict(login="stranger", type="User"))]
    reset_pr_open(a, run=1, pr_number=9, head_sha="published-head",
                  published_sha="published-head", started_by="alex")
    b.sync()
    assert a.state()["tickets"][0]["status"] == "pr_open"


def test_auto_repair_stops_at_five_attempts(system):
    (a, _), repo, _, _ = system
    a.action("settings", None, {"repair_conflicts": "true"}, "alex")
    a.sync()
    for i in range(6):
        p = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="abc"),
                 base=dict(ref="main", sha=f"base-{i}"), html_url="https://example.test/9",
                 ci="passed", mergeable_state="dirty")
        repo.pulls = lambda: [p]
        repo.pr = lambda n: p
        reset_pr_open(a)
        a.sync()
        expected = "queued" if i < 5 else "pr_open"
        assert a.state()["tickets"][0]["status"] == expected
    assert len(a.state()["tickets"][0]["auto_repairs"]) == 5


def test_auto_repair_stops_at_spend_limit(system):
    (a, b), repo, _, _ = system
    a.action("settings", None, {"repair_conflicts": "true", "spend_limit_usd": 2}, "alex")
    a.sync()
    p = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="abc"),
             base=dict(ref="main", sha="base-1"), html_url="https://example.test/9",
             ci="passed", mergeable_state="dirty")
    repo.pulls = lambda: [p]
    repo.pr = lambda n: p
    reset_pr_open(a, cost_usd=2)
    b.sync()
    assert a.state()["tickets"][0]["status"] == "pr_open"
    assert not a.state()["tickets"][0].get("auto_repairs")


def test_sync_reconciles_tracked_pulls_without_label(system):
    (a, b), repo, _, _ = system
    a.sync()
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket.update(status="pr_open", run=1, pr_number=9, head_sha="a" * 40,
                      published_sha="a" * 40, approval=dict(sha="a" * 40, actor="alex", pr=9, at=1))
        a.save(c, ticket)
    calls = []

    def current(number, state="open", ci="running"):
        calls.append(number)
        return dict(number=9, state=state, merged_at="2026-01-01T00:00:00Z" if state == "merged" else None,
                    head=dict(ref="teeny-tiny/7-1", sha="a" * 40), base=dict(ref="main"),
                    html_url="https://example.test/9", ci=ci, mergeable=True)

    repo.issues = lambda label: []
    repo.pulls = lambda: []
    repo.pr = lambda number: current(number)
    b.sync()
    assert calls == [9]
    assert a.state()["tickets"][0]["status"] == "waiting_ci"
    assert a.state()["tickets"][0]["ci"] == "running"
    repo.pr = lambda number: current(number, state="closed", ci="passed")
    b.sync()
    assert calls == [9, 9]
    assert a.state()["tickets"][0]["status"] == "closed"
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        assert "approval" not in ticket
        ticket.update(status="pr_open", approval=dict(sha="a" * 40, actor="alex", pr=9, at=1))
        a.save(c, ticket)
    repo.pr = lambda number: current(number, state="merged", ci="passed")
    b.sync()
    assert calls == [9, 9, 9]
    assert a.state()["tickets"][0]["status"] == "merged"
    with a.store.lock(7) as c:
        assert "approval" not in a.store.ticket(c, 7)

    # An open PR already refreshed through the active issue label is not fetched twice.
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket.update(status="pr_open", approval=dict(sha="a" * 40, actor="alex", pr=9, at=1))
        a.save(c, ticket)
    repo.issues = lambda label: repo.__class__.issues(repo, label)
    repo.pulls = lambda: [dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="a" * 40),
                              base=dict(ref="main"), html_url="https://example.test/9")]
    calls.clear()
    repo.pr = lambda number: current(number, ci="passed")
    b.sync()
    assert calls == [9]
    assert a.state()["tickets"][0]["status"] == "pr_open"


def test_pending_reservation_stays_out_of_displayed_spend(system, monkeypatch):
    from contextlib import nullcontext

    import httpx

    nodes, _, jobs, pool = system
    node = nodes[0]
    node.sync()
    for _ in range(4):
        node.tick()
    job_id, attempt = next(iter(jobs.started))
    grant = jobs.token(job_id, attempt)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=0.184, reserved=0.006")
    node.tick()
    ticket = node.state()["tickets"][0]
    assert ticket["cost_usd"] == pytest.approx(0.184)
    assert f"${ticket['cost_usd']:.2f}" == "$0.18"

    def fake_stream(self, method, url, **kwargs):
        if method == "GET":
            return nullcontext(httpx.Response(200, json={"data": [{
                "id": "deepseek/deepseek-v4.1-flash",
                "pricing": {"prompt": "0", "completion": "0.000006"}}]}))
        return nullcontext(httpx.Response(200, json={"choices": [], "usage": {"cost": 0.0001}}))

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)
    gate = create_gate(pool, {"TF_MODEL_KEY": "gate-key",
                              "TF_MODEL_UPSTREAM": "https://openrouter.ai/api/v1"}).test_client()
    gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + grant
    reply = gate.post("/v1/chat/completions", json={
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "settle"}],
        "max_tokens": 1000,
    })
    assert reply.status_code == 200
    with pool.connection() as c:
        row = c.execute("SELECT spent,reserved FROM jobs").fetchone()
    assert row["spent"] == pytest.approx(0.1841)
    assert row["reserved"] == pytest.approx(0.006)
    node.tick()
    ticket = node.state()["tickets"][0]
    assert ticket["cost_usd"] == pytest.approx(0.1841)
    assert f"${ticket['cost_usd']:.2f}" == "$0.18"


def test_starter_github_identity_tracks_verified_sources(system):
    (a, _), repo, _, _ = system
    issue = repo.issues("teeny-tiny")[0]
    repo.issues = lambda label: [dict(issue, label_actor_id=101, comments=0)]
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["started_by"] == "alex" and ticket["started_by_id"] == 101

    a.action("stop", 7, {}, "alex")
    a.action("retry", 7, {}, "alex")
    ticket = a.state()["tickets"][0]
    assert ticket["started_by"] == "alex" and "started_by_id" not in ticket

    a.action("stop", 7, {}, "alex")
    a.action("retry", 7, {}, "alex", github_id=202)
    assert a.state()["tickets"][0]["started_by_id"] == 202

    a.action("stop", 7, {}, "alex")
    repo.issues = lambda label: [dict(issue, label_actor_id=101, comments=1)]
    comments = [dict(id=500, body="@demo pick this up", user=dict(login="alex", type="User", id=303),
                     created_at="2099-01-01T00:01:00Z")]
    repo.comments = lambda number: comments if number == 7 else []
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["started_by"] == "alex"
    assert ticket["started_by_id"] == 303

    a.action("stop", 7, {}, "alex")
    comments[:] = [dict(comments[0], id=501, user=dict(login="alex", type="User"))]
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["started_by"] == "alex"
    assert "started_by_id" not in ticket


def test_auto_repair_preserves_verified_starter_identity(system):
    (a, b), repo, _, _ = system
    issue = repo.issues("teeny-tiny")[0]
    repo.issues = lambda label: [dict(issue, label_actor_id=404, comments=0)]
    a.action("settings", None, {"repair_ci": "true"}, "alex")
    a.sync()
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        assert ticket["started_by"] == "alex" and ticket["started_by_id"] == 404
        ticket.update(status="pr_open", run=1, pr_number=9, head_sha="abc", published_sha="abc")
        a.save(c, ticket)
    pull = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="abc"),
                base=dict(ref="main"), html_url="https://example.test/9", ci="failed")
    repo.pulls = lambda: [pull]
    repo.pr = lambda number: pull
    b.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["kind"] == "ci"
    assert ticket["started_by"] == "alex" and ticket["started_by_id"] == 404



def test_timeout_settings_save_apply_and_yaml_override(system):
    (a, b), repo, _, pool = system
    repo.workflow = lambda: "timeout: 1h\ncheck: test -f README.md"
    a.sync()
    a.action("stop", 7, {}, "alex")
    for key in ("check_timeout_s", "step_timeout_s"):
        for bad in ("0", "-1", "86401", "abc", "1.5", True):
            with pytest.raises(ValueError, match="86400"):
                a.action("settings", None, {key: bad}, "alex")
    a.action("settings", None, {"check_timeout_s": "1200", "step_timeout_s": "2400"}, "alex")
    assert b.settings()["check_timeout_s"] == 1200 and b.settings()["step_timeout_s"] == 2400
    a.action("retry", 7, {}, "alex")
    b.tick()
    b.tick()
    with pool.connection() as c:
        task = a.store.job(c, 7)["task"]
    assert task["check_timeout"] == 1200 and task["step_timeout"] == 2400
    a.action("stop", 7, {}, "alex")
    repo.workflow = lambda: "timeout: 1h\ncheck_timeout: 15m\nstep_timeout: 30m\ncheck: test -f README.md"
    a.sync()
    a.action("retry", 7, {}, "alex")
    b.tick()
    b.tick()
    with pool.connection() as c:
        task = a.store.job(c, 7)["task"]
    assert task["check_timeout"] == 900 and task["step_timeout"] == 1800


def test_finish_persists_impact_review_and_proof_of_work(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    key = max(jobs.started)
    response = create_gate(pool, {}).test_client().post(
        "/result",
        json=dict(
            status="pr", summary="Done", files={"README.md": encode("new\n")},
            tested=["ran `pytest`: passed"], checks=["pytest"], impact="high",
            impact_reasons=["Protected path changed: deploy/k8s.yaml"],
            review={"verdict": "revise", "findings": ["Needs a test"], "model": "cpa/reviewer"},
        ),
        headers={"Authorization": "Bearer " + jobs.token(*key)},
    )
    assert response.status_code == 200
    a.tick()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "pr_open"
    assert ticket["impact"] == "high"
    assert ticket["impact_reasons"] == ["Protected path changed: deploy/k8s.yaml"]
    assert ticket["review"] == {"verdict": "revise", "findings": ["Needs a test"], "model": "cpa/reviewer"}
    body = repo.pr_body
    assert "Proof of work" in body
    assert "Impact: **high**" in body
    assert "pytest" in body
    assert "Reviewer: **revise** (cpa/reviewer)" in body
    assert "Needs a test" in body


def test_review_and_inline_comments_queue_once(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("first\n")})
    review = {
        "id": 501, "state": "CHANGES_REQUESTED", "body": "Please fix both files.",
        "submitted_at": "2026-01-01T00:03:00Z", "user": {"login": "alex", "type": "User"},
    }
    comments = [
        {"id": 502, "pull_request_review_id": 501, "path": "README.md", "line": 1,
         "diff_hunk": "@@ -1 +1 @@\n-old\n+new", "body": "Rename this heading.",
         "created_at": "2026-01-01T00:03:01Z", "user": {"login": "alex", "type": "User"}},
        {"id": 503, "pull_request_review_id": 501, "path": "factory/x.py", "original_line": 2,
         "diff_hunk": "@@ -1,2 +1,2 @@", "body": "Handle this case.",
         "created_at": "2026-01-01T00:03:02Z", "user": {"login": "alex", "type": "User"}},
    ]
    repo.reviews = lambda number: [review]
    repo.review_comments = lambda number: comments
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["kind"] == "message"
    assert ticket["started_by"] == "alex"
    for expected in ("Please fix both files.", "README.md:1", "Rename this heading.",
                     "factory/x.py:2", "Handle this case.", "@@ -1 +1 @@"):
        assert expected in ticket["request"]
    assert len(jobs.started) == 1
    a.action("stop", 7, {}, "alex")
    a.sync()
    assert a.state()["tickets"][0]["status"] == "stopped"


def test_unauthorized_and_bot_reviews_do_not_queue(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("first\n")})
    repo.reviews = lambda number: [
        {"id": 601, "state": "CHANGES_REQUESTED", "body": "No", "submitted_at": "2026-01-01T00:03:00Z",
         "user": {"login": "mallory", "type": "User"}},
        {"id": 602, "state": "CHANGES_REQUESTED", "body": "Bot", "submitted_at": "2026-01-01T00:03:00Z",
         "user": {"login": "demo[bot]", "type": "Bot"}},
    ]
    repo.review_comments = lambda number: [
        {"id": 603, "pull_request_review_id": 601, "path": "README.md", "line": 1, "body": "@demo hi",
         "created_at": "2026-01-01T00:03:01Z", "user": {"login": "mallory", "type": "User"}},
        {"id": 604, "pull_request_review_id": 602, "path": "README.md", "line": 1, "body": "@demo bot",
         "created_at": "2026-01-01T00:03:02Z", "user": {"login": "demo[bot]", "type": "Bot"}},
    ]
    a.sync()
    assert a.state()["tickets"][0]["status"] == "pr_open"
    assert len(jobs.started) == 1


def test_inline_mention_queues_followup_and_publish_comments_sha(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("first\n")})
    repo.reviews = lambda number: [
        {"id": 701, "state": "COMMENTED", "body": "Review note.", "submitted_at": "2026-01-01T00:03:00Z",
         "user": {"login": "alex", "type": "User"}},
    ]
    repo.review_comments = lambda number: [
        {"id": 702, "pull_request_review_id": 701, "path": "README.md", "line": 1,
         "diff_hunk": "@@ -1 +1 @@", "body": "@demo please adjust this.",
         "created_at": "2026-01-01T00:03:01Z", "user": {"login": "alex", "type": "User"}},
    ]
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "queued" and ticket["kind"] == "message"
    assert "@demo please adjust this." in ticket["request"]
    calls = []
    repo.comment = lambda number, body, marker=None: calls.append((number, body, marker)) or {"id": 900}
    start_worker(a, jobs)
    finish_pr(a, jobs, pool, {"README.md": encode("second\n")})
    sha = repo.pull()["head"]["sha"]
    assert len(calls) == 1
    number, body, marker = calls[0]
    assert number == 9 and sha in body and "Done" in body and sha in marker
    a.sync()
    assert len(calls) == 1


def test_low_auto_merge_merges_only_low_impact_bound_to_head_and_base(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    for bad in ("high", "auto", ""):
        with pytest.raises(ValueError):
            a.action("settings", None, {"auto_merge_level": bad}, "alex")
    assert a.settings()["auto_merge_level"] == "off"
    for level in ("shadow", "low_medium", "off"):
        a.action("settings", None, {"auto_merge_level": level}, "alex")
        assert a.settings()["auto_merge_level"] == level
    a.action("settings", None, {"auto_merge_level": "low"}, "alex")
    start_worker(a, jobs)
    finish_result(a, jobs, pool, {"README.md": encode("low\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "approve", "findings": []})
    sha = repo.pull()["head"]["sha"]
    calls = []
    original = repo.merge

    def merge(number, sha, base=None):
        calls.append((number, sha, base))
        return original(number, sha, base=base)

    repo.merge = merge
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "merged" and ticket["merged_by"] == "factory-auto"
    assert calls == [(9, sha, "main")]
    with pool.connection() as c:
        rows = c.execute("SELECT kind, data FROM decision_events WHERE kind='auto_merge'").fetchall()
    assert len(rows) == 1 and rows[0]["data"]["head_sha"] == sha and rows[0]["data"]["base"] == "main"



def test_auto_merge_eligibility_blocks_and_then_merges(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    a.action("settings", None, {"auto_merge_level": "low"}, "alex")
    start_worker(a, jobs)
    finish_result(a, jobs, pool, {"README.md": encode("x\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "revise", "findings": []})
    state = {"ci": "passed"}
    repo.pr = lambda number: dict(repo.pull(), ci=state["ci"], mergeable=True)
    repo.reviews = lambda number: []
    a.sync()
    assert repo.merged == 0
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t["review"] = {"verdict": "approve", "findings": []}
        a.save(c, t)
    repo.reviews = lambda number: [{"id": 0, "state": "CHANGES_REQUESTED", "body": "Fix",
                                    "submitted_at": "2026-01-01T00:00:00Z", "user": {"login": "alex", "type": "User"}}]
    a.sync()
    assert repo.merged == 0
    repo.reviews = lambda number: []
    state["ci"] = "failed"
    a.sync()
    assert repo.merged == 0
    state["ci"] = "passed"
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t["tested"] = []
        a.save(c, t)
    a.sync()
    assert repo.merged == 0
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t["tested"] = ["ran `pytest`: passed"]
        a.save(c, t)
    a.sync()
    assert repo.merged == 1 and a.state()["tickets"][0]["merged_by"] == "factory-auto"


def test_behind_auto_merge_updates_branch_once_then_merges_after_ci(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    a.action("settings", None, {"auto_merge_level": "low"}, "alex")
    start_worker(a, jobs)
    finish_result(a, jobs, pool, {"README.md": encode("low\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "approve", "findings": []})
    old, branch, updates = repo.pull()["head"]["sha"], repo.branch, []
    repo.update_branch = lambda number, sha: updates.append((number, sha))
    state = {"pull": dict(number=9, state="open", head=dict(ref=branch, sha=old),
                          base=dict(ref="main", sha="base-1"), html_url="https://example.test/9",
                          ci="passed", mergeable=False, mergeable_state="behind")}
    repo.pulls = lambda: [state["pull"]]
    repo.pr = lambda number: state["pull"]
    a.sync()
    ticket = a.state()["tickets"][0]
    assert updates == [(9, old)] and repo.merged == 0
    assert ticket["status"] == "pr_open" and ticket["branch_updates"] == [[9, old, "base-1"]]
    a.sync()
    assert updates == [(9, old)] and repo.merged == 0

    updated = "b" * 40
    repo.commits = lambda branch=None: [dict(
        sha=updated, parents=[{"sha": old}, {"sha": "base-1"}],
        author=dict(login="alex", type="User"), committer=dict(login="alex", type="User"))]
    state["pull"] = dict(state["pull"], head=dict(ref=branch, sha=updated),
                         mergeable=True, mergeable_state="clean")
    a.sync()
    ticket = a.state()["tickets"][0]
    assert updates == [(9, old)]
    assert repo.merged == 1 and ticket["status"] == "merged" and ticket["merged_by"] == "factory-auto"


def test_shadow_records_would_auto_merge_and_human_decisions_across_interfaces(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    a.action("settings", None, {"auto_merge_level": "shadow"}, "alex")
    start_worker(a, jobs)
    finish_result(a, jobs, pool, {"README.md": encode("x\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "approve", "findings": []})
    repo.comment = lambda *args: {"id": 500}
    with a.store.lock(8) as c:
        stamp = int(time.time())
        a.store.save(c, dict(number=8, title="Question", body="Which?", created_at=stamp,
                             updated_at=stamp, status="question", question="Which?", started_by="alex",
                             run=0, messages=[]))
        a.store.bind_slack_thread(c, "C1", "100.1", 8)
    assert a.handle_slack(dict(login="alex", channel="C1", ts="100.2", thread_ts="100.1", text="Use A.")) == 8
    repo.reviews = lambda number: [{"id": 77, "state": "APPROVED", "body": "Looks good",
                                    "submitted_at": "2026-01-01T00:00:00Z", "user": {"login": "alex", "type": "User"}}]
    a.sync()
    ticket = next(t for t in a.state()["tickets"] if t["number"] == 7)
    assert repo.merged == 0 and ticket["status"] == "pr_open"
    with pool.connection() as c:
        rows = c.execute("SELECT data FROM decision_events WHERE kind='shadow'").fetchall()
    assert len(rows) == 1 and rows[0]["data"]["would_auto_merge"] is True
    a.action("merge", 7, {"sha": ticket["head_sha"]}, "alex")
    state = a.state()
    assert state["north_star"]["shadow_agreement_streak"] == 1
    assert state["north_star"]["decisions_per_merged_pr"] == 4.0
    with pool.connection() as c:
        rows = [(r["kind"], r["interface"], r["actor"]) for r in c.execute(
            "SELECT kind, interface, actor FROM decision_events ORDER BY id")]
    assert ("answer", "slack", "alex") in rows
    assert ("review", "github", "alex") in rows
    assert ("review", "engine", "factory") in rows
    assert ("merge", "web", "alex") in rows


@pytest.mark.parametrize("reference", ["pr", "sha"])
def test_revert_demotes_to_shadow_notifies_and_is_idempotent(system, reference):
    (a, _), repo, jobs, pool = system
    a.slack = True
    a.sync()
    a.action("settings", None, {"auto_merge_level": "low"}, "alex")
    start_worker(a, jobs)
    finish_result(a, jobs, pool, {"README.md": encode("x\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "approve", "findings": []})
    a.sync()
    ticket = a.state()["tickets"][0]
    assert ticket["status"] == "merged"
    repo.git("checkout", "main")
    message = "Revert auto merge (#9)" if reference == "pr" else f"Revert commit {ticket['head_sha']}"
    repo.git("commit", "--allow-empty", "-m", message)
    a.sync()
    state = a.state()
    assert state["auto_merge_level"] == "shadow"
    assert state["north_star"]["circuit_breaker"] == "tripped"
    with pool.connection() as c:
        events = c.execute("SELECT data FROM decision_events WHERE kind='circuit_breaker'").fetchall()
        alerts = c.execute("SELECT ticket, payload FROM slack_runs WHERE run=0").fetchall()
    assert len(events) == 1 and events[0]["data"]["pr_number"] == 9
    assert len(alerts) == 1 and "revert" in alerts[0]["payload"]["summary"].lower()
    a.sync()
    with pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM decision_events WHERE kind='circuit_breaker'").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) AS n FROM slack_runs WHERE run=0").fetchone()["n"] == 1
    a.action("settings", None, {"auto_merge_level": "off"}, "alex")
    repo.git("commit", "--allow-empty", "-m", "Revert again (#9)")
    a.sync()
    assert a.settings()["auto_merge_level"] == "off"
    with pool.connection() as c:
        row = c.execute("SELECT data FROM decision_events WHERE kind='circuit_breaker' ORDER BY id DESC LIMIT 1").fetchone()
    assert row and row["data"]["demoted"] is False


def test_north_star_quality_metrics_and_idempotent_sync(system):
    (a, _), repo, jobs, pool = system
    empty = a.state()["north_star"]
    assert empty["first_try_ci_pass_rate"] == 0.0
    assert empty["auto_repair_count"] == 0
    assert empty["review_revision_rate"] == 0.0
    assert empty["cost_per_merged_pr"] == 0.0

    a.action("settings", None, {"repair_ci": "true"}, "alex")
    a.sync()
    pull = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="head-1"),
                base=dict(ref="main", sha="base-1"), html_url="https://example.test/9",
                ci="failed", failed_checks=["tests"])
    repo.pulls = lambda: [pull]
    repo.pr = lambda number: pull
    reset_pr_open(a, run=1, pr_number=9, head_sha="head-1", published_sha="head-1", started_by="alex")
    a.sync()
    ticket = next(t for t in a.state()["tickets"] if t["number"] == 7)
    assert ticket["status"] == "queued" and ticket["kind"] == "ci"
    metrics = a.state()["north_star"]
    assert metrics["auto_repair_count"] == 1
    assert metrics["first_try_ci_pass_rate"] == 0.0

    reset_pr_open(a, run=1, pr_number=9, head_sha="head-1", published_sha="head-1", started_by="alex")
    a.sync()
    assert next(t for t in a.state()["tickets"] if t["number"] == 7)["status"] == "pr_open"
    assert a.state()["north_star"]["auto_repair_count"] == 1

    pull = dict(pull, head=dict(ref="teeny-tiny/7-1", sha="head-2"), ci="passed")
    reset_pr_open(a, run=1, pr_number=9, head_sha="head-2", published_sha="head-2", started_by="alex")
    a.sync()
    with pool.connection() as c:
        rows = c.execute("SELECT event_key, data FROM decision_events WHERE kind='ci_result' ORDER BY id").fetchall()
    assert [(r["data"]["first_try"], r["data"]["passed"]) for r in rows] == [(True, False), (False, True)]

    review = {"id": 501, "state": "CHANGES_REQUESTED", "body": "Fix it",
              "submitted_at": "2026-01-01T00:03:00Z", "user": {"login": "alex", "type": "User"}}
    repo.reviews = lambda number: [review]
    reset_pr_open(a, run=1, pr_number=9, head_sha="head-2", published_sha="head-2", started_by="alex")
    a.sync()
    assert a.state()["north_star"]["review_revision_rate"] == 1.0
    reset_pr_open(a, run=1, pr_number=9, head_sha="head-2", published_sha="head-2", started_by="alex")
    a.sync()
    assert a.state()["north_star"]["review_revision_rate"] == 1.0

    with pool.connection() as c:
        a.store.save(c, dict(number=8, title="Fallback cost", body="", created_at=1, updated_at=1,
                             status="merged", run=1, cost_usd=1.5, messages=[]))
        a.store.save(c, dict(number=9, title="Recorded cost", body="", created_at=1, updated_at=1,
                             status="merged", run=1, cost_usd=99.0, messages=[]))
        a.store.record_decision(c, "ci_result", "ci_result:8:1:sha-a", 8, data=dict(
            run=1, pr_number=10, head_sha="sha-a", status="passed", passed=True, first_try=True))
        a.store.record_decision(c, "review", "decision:review:github:10:70", 9, "github", "alex",
                                dict(state="APPROVED", pr_number=10, head_sha="sha-b"))
        a.store.record_decision(c, "pr", "run:900:pr", 9, data=dict(status="pr", spend=2.5))
    metrics = a.state()["north_star"]
    assert metrics["first_try_ci_pass_rate"] == pytest.approx(1 / 3)
    assert metrics["auto_repair_count"] == 1
    assert metrics["review_revision_rate"] == 0.5
    assert metrics["cost_per_merged_pr"] == pytest.approx(2.0)
    assert metrics["merged_prs"] == 2

    def event_counts():
        with pool.connection() as c:
            return {r["kind"]: r["n"] for r in c.execute(
                "SELECT kind, count(*) AS n FROM decision_events GROUP BY kind")}
    before = event_counts()
    reset_pr_open(a, run=1, pr_number=9, head_sha="head-2", published_sha="head-2", started_by="alex")
    a.sync()
    reset_pr_open(a, run=1, pr_number=9, head_sha="head-2", published_sha="head-2", started_by="alex")
    a.sync()
    assert event_counts() == before


def test_eval_case_promotion_pins_merged_base_and_captures_tests(system):
    (a, _), repo, jobs, pool = system
    branch = "teeny-tiny/7-19"
    repo.git("checkout", "-b", branch)
    head = repo.main(**{"tests/new_test.py": "assert True\n"})
    repo.git("checkout", "main")
    base = repo.git("rev-parse", "HEAD")
    repo.git("merge", "--no-ff", branch, "-m", "Merge")
    merge = repo.git("rev-parse", "HEAD")
    a.sync()
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t.update(status="merged", pr_number=9, branch=branch, head_sha=head)
        a.store.save(c, t)
    repo.pr = lambda n: {"number": 9, "state": "closed", "merged": True, "merge_commit_sha": merge,
                         "head": {"ref": branch, "sha": head}, "base": {"ref": "main", "sha": base}}
    case = a.eval_case({"ticket": 7}, "alex")
    assert case["base_sha"] == base and set(case["held_out_files"]) == {"tests/new_test.py"}
    updated = a.update_eval_case(case["id"], {"prompt": "Updated", "enabled": False}, "alex")
    assert updated["prompt"] == "Updated" and updated["enabled"] is False


def test_eval_suite_queues_behind_live_work_and_runs_without_side_effects(system, tmp_path):
    (a, _), repo, jobs, pool = system
    a.sync()
    case = a.eval_case({"ticket": 7, "prompt": "Do thing", "expected_outcome": "pr",
                        "check_override": "test -f tests/held.py",
                        "held_out_files": {"tests/held.py": encode("held\n")}}, "alex")
    workflow_text = """workflow:
  - name: Plan
    do: Read
    read_only: true
  - name: Implement
    do: Do
  - name: PR Review
    do: Review
    review: true
check: test -f README.md
"""
    suite = a.eval_suite({"cases": [case["id"]], "variants": [{"model": "cpa/candidate", "workflow": workflow_text}],
                          "spend_limit_usd": 2.0}, "alex")
    n = suite["runs"][0]
    assert n > 1_000_000_000_000
    assert a.store.active().index(7) < a.store.active().index(n)
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t.update(status="stopped")
        a.store.save(c, t)
    repo.create_pull = lambda *args: pytest.fail("eval must not open a PR")
    repo.comment = lambda *args, **kwargs: pytest.fail("eval must not comment")
    a.publisher.publish = lambda *args, **kwargs: pytest.fail("eval must not publish")
    start_worker(a, jobs)
    run_gate_worker(create_gate(pool, {}), jobs, max(jobs.started), tmp_path)
    a.tick()
    with a.store.lock(n) as c:
        row = a.store.ticket(c, n)
        assert row["status"] == "pr" and row["outcome_ok"] is True
        assert row["repo_check_passed"] is False and row["held_out_passed"] is True
        assert row["changed_files"] >= 1 and row["changed_lines"] >= 1 and row["duration_s"] >= 0
    assert all(t["number"] != n for t in a.state()["tickets"])
    results = a.eval_suite_results(suite["id"])
    metrics = results["variants"][0]["metrics"]
    assert metrics["outcome_pass_rate"] == 1.0 and metrics["repo_check_pass_rate"] == 0.0
    assert metrics["held_out_pass_rate"] == 1.0 and metrics["review_approve_rate"] == 1.0


def test_eval_case_validates_held_out_paths_and_content(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    with pytest.raises(ValueError):
        a.eval_case({"ticket": 7, "held_out_files": {"../evil.py": encode("x\n")}}, "alex")
    with pytest.raises(ValueError):
        a.eval_case({"ticket": 7, "held_out_files": {"tests/held.py": "not base64!"}}, "alex")
    case = a.eval_case({"ticket": 7}, "alex")
    with pytest.raises(ValueError):
        a.update_eval_case(case["id"], {"held_out_files": {"tests/held.py": "abc"}}, "alex")


def test_eval_suite_cost_per_pass_is_none_without_passes(system):
    (a, _), repo, jobs, pool = system
    with a.store.lock(-6) as c:
        a.store.put(c, "eval_suites", [{"id": 1, "cases": [1], "variants": [{"model": "cpa/m", "workflow": ""}],
                                        "spend_limit_usd": 1.0, "runs": [99], "created_at": 1}])
        a.store.save(c, {"number": 99, "kind": "eval", "status": "failed", "outcome_ok": False,
                         "eval": {"suite_id": 1, "case_id": 1, "variant": 0}})
    metrics = a.eval_suite_results(1)["variants"][0]["metrics"]
    assert metrics["cost_per_pass_usd"] is None


def test_eval_case_explicit_base_validates_reachability_and_skips_cross_merge_held_out(system):
    (a, _), repo, jobs, pool = system
    branch = "teeny-tiny/7-19"
    repo.git("checkout", "-b", branch)
    head = repo.main(**{"tests/new_test.py": "assert True\n"})
    repo.git("checkout", "main")
    base = repo.git("rev-parse", "HEAD")
    repo.git("merge", "--no-ff", branch, "-m", "Merge")
    merge = repo.git("rev-parse", "HEAD")
    a.sync()
    with a.store.lock(7) as c:
        t = a.store.ticket(c, 7)
        t.update(status="merged", pr_number=9, branch=branch, head_sha=head)
        a.store.save(c, t)
    repo.pr = lambda n: {"number": 9, "state": "closed", "merged": True, "merge_commit_sha": merge,
                         "head": {"ref": branch, "sha": head}, "base": {"ref": "main", "sha": base}}
    case = a.eval_case({"ticket": 7, "base_sha": base}, "alex")
    assert case["base_sha"] == base and case["held_out_files"] == {}
    with pytest.raises(ValueError, match="not reachable"):
        a.eval_case({"ticket": 7, "base_sha": "0" * 40}, "alex")


def test_eval_suite_allocates_synthetic_ticket_numbers_above_real_issues(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    case = a.eval_case({"ticket": 7, "prompt": "Do thing", "held_out_files": {}}, "alex")
    variants = [{"model": "cpa/a", "workflow": ""}, {"model": "cpa/b", "workflow": ""}]
    first = a.eval_suite({"cases": [case["id"]], "variants": variants, "spend_limit_usd": 2.0}, "alex")
    second = a.eval_suite({"cases": [case["id"]], "variants": variants, "spend_limit_usd": 2.0}, "alex")
    assert all(n > 1_000_000_000_000 for n in first["runs"])
    assert second["runs"][0] > first["runs"][-1]


def test_eval_suite_empty_workflow_variant_uses_default_workflow(system):
    (a, _), repo, jobs, pool = system
    repo.workflow = lambda: """workflow:
  - name: Live Production
    do: Production step
check: test -f README.md
"""
    a.sync()
    case = a.eval_case({"ticket": 7, "prompt": "Do thing", "held_out_files": {}}, "alex")
    suite = a.eval_suite({"cases": [case["id"]], "variants": [{"model": "cpa/candidate", "workflow": ""}],
                          "spend_limit_usd": 1.0}, "alex")
    n = suite["runs"][0]
    with a.store.lock(n) as c:
        t = a.store.ticket(c, n)
        a.advance(c, t)
        a.store.save(c, t)
    assert [s["name"] for s in t["steps"]] == ["Plan", "Implement", "Check"]
    assert t["task"]["check"] == ""


def test_followup_preserves_impact_floor_and_accumulates_run_history(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    key = max(jobs.started)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=1.5 WHERE id=%s", (key[0],))
    finish_result(a, jobs, pool, {"README.md": encode("first\n")}, impact="high",
                  tested=["ran `pytest`: passed"], review={"verdict": "approve", "findings": []})
    t = next(t for t in a.state()["tickets"] if t["number"] == 7)
    first_sha = t["head_sha"]
    assert t["first_published_sha"] == first_sha
    assert t["total_cost_usd"] == pytest.approx(1.5)
    first_history = t["run_history"][0]
    assert first_history["run"] == 1 and first_history["status"] == "pr"
    assert first_history["cost_usd"] == pytest.approx(1.5) and first_history["impact"] == "high"
    assert first_history["verdict"] == "approve"
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        a.queue(c, ticket, "alex", "Follow up", "work")
        a.save(c, ticket)
    assert ticket["prior_impact"] == "high" and "impact" not in ticket
    start_worker(a, jobs)
    with pool.connection() as c:
        task = c.execute("SELECT task FROM jobs WHERE ticket=7").fetchone()["task"]
    assert task["prior_impact"] == "high"
    key = max(jobs.started)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=0.5 WHERE id=%s", (key[0],))
    finish_result(a, jobs, pool, {"README.md": encode("second\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "revise", "findings": []})
    t = next(t for t in a.state()["tickets"] if t["number"] == 7)
    assert t["impact"] == "high" and t["prior_impact"] == "high"
    assert t["first_published_sha"] == first_sha and t["published_sha"] == t["head_sha"] != first_sha
    assert t["cost_usd"] == pytest.approx(0.5) and t["total_cost_usd"] == pytest.approx(2.0)
    assert len(t["run_history"]) == 2 and t["run_history"][0] == first_history
    assert t["run_history"][1]["run"] == 2 and t["run_history"][1]["impact"] == "high"
    assert t["run_history"][1]["verdict"] == "revise"
    assert a.state()["north_star"]["review_revision_rate"] == 1.0


@pytest.mark.parametrize("mode", ["timeout", "error"])
def test_failed_and_timed_out_runs_accumulate_spend_and_history(system, mode, monkeypatch):
    (a, _), _, jobs, pool = system
    a.sync()
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        ticket.update(total_cost_usd=1.0, impact="medium", review={"verdict": "approve"})
        a.save(c, ticket)
    start_worker(a, jobs)
    key = max(jobs.started)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=0.75 WHERE id=%s", (key[0],))
    if mode == "timeout":
        with pool.connection() as c:
            c.execute("UPDATE jobs SET deadline=0 WHERE id=%s", (key[0],))
    else:
        def boom(*args, **kwargs):
            raise ValueError("worker failed")
        monkeypatch.setattr(a.cluster, "status", boom)
    a.tick()
    ticket = next(t for t in a.state()["tickets"] if t["number"] == 7)
    assert ticket["status"] == "failed"
    assert ticket["total_cost_usd"] == pytest.approx(1.75)
    entry = ticket["run_history"][-1]
    assert entry["run"] == 1 and entry["status"] == "failed"
    assert entry["cost_usd"] == pytest.approx(0.75)
    assert entry["impact"] == "medium" and entry["verdict"] == "approve"
    assert entry["started_at"] and entry["ended_at"]


@pytest.mark.parametrize("mode", ["timeout", "error"])
def test_eval_failed_runs_accumulate_spend_and_history(system, mode, monkeypatch):
    (a, _), _, jobs, pool = system
    a.sync()
    case = a.eval_case({"ticket": 7, "prompt": "Do thing", "held_out_files": {}}, "alex")
    suite = a.eval_suite({"cases": [case["id"]], "variants": [{"model": "cpa/candidate", "workflow": ""}],
                          "spend_limit_usd": 1.0}, "alex")
    n = suite["runs"][0]
    start_worker(a, jobs)
    key = max(jobs.started)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=0.4, deadline=0 WHERE id=%s", (key[0],))
    if mode == "error":
        def boom(*args, **kwargs):
            raise ValueError("eval worker failed")
        monkeypatch.setattr(a.cluster, "status", boom)
    a.tick()
    with a.store.lock(n) as c:
        ticket = a.store.ticket(c, n)
    assert ticket["status"] == "failed"
    assert ticket["cost_usd"] == pytest.approx(0.4) and ticket["total_cost_usd"] == pytest.approx(0.4)
    entry = ticket["run_history"][-1]
    assert entry["run"] == 1 and entry["status"] == "failed" and entry["cost_usd"] == pytest.approx(0.4)
    assert entry["started_at"] and entry["ended_at"]


def test_internal_review_approve_and_revise_rates(system):
    (a, _), _, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    key = max(jobs.started)
    finish_result(a, jobs, pool, {"README.md": encode("first\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "approve", "findings": []})
    assert a.state()["north_star"]["review_revision_rate"] == 0.0
    with pool.connection() as c:
        rows = c.execute("SELECT kind, data FROM decision_events WHERE kind IN ('review', 'review_revision') ORDER BY id").fetchall()
    assert [(r["kind"], r["data"]["pr_number"], r["data"]["review_id"]) for r in rows] == [("review", 9, key[0])]
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        a.queue(c, ticket, "alex", "Follow up", "work")
        a.save(c, ticket)
    start_worker(a, jobs)
    finish_result(a, jobs, pool, {"README.md": encode("second\n")}, impact="low",
                  tested=["ran `pytest`: passed"], review={"verdict": "revise", "findings": []})
    assert a.state()["north_star"]["review_revision_rate"] == 1.0


def test_auto_repair_logs_upcoming_run_and_uses_cumulative_spend(system):
    (a, _), repo, _, pool = system
    a.action("settings", None, {"repair_ci": "true", "spend_limit_usd": 2}, "alex")
    a.sync()
    pull = dict(number=9, state="open", head=dict(ref="teeny-tiny/7-1", sha="head-1"),
                base=dict(ref="main", sha="base-1"), html_url="https://example.test/9",
                ci="failed", failed_checks=["tests"])
    repo.pulls = lambda: [pull]
    repo.pr = lambda number: pull
    reset_pr_open(a, run=1, pr_number=9, head_sha="head-1", published_sha="head-1",
                  first_published_sha="head-1", started_by="alex")
    a.sync()
    with pool.connection() as c:
        row = c.execute("SELECT data FROM decision_events WHERE kind='auto_repair' ORDER BY id DESC LIMIT 1").fetchone()
    assert row["data"]["run"] == 2
    reset_pr_open(a, run=2, pr_number=9, head_sha="head-2", published_sha="head-2", started_by="alex")
    pull["head"]["sha"] = "head-2"
    pull["ci"] = "passed"
    a.sync()
    with pool.connection() as c:
        rows = c.execute("SELECT data FROM decision_events WHERE kind='ci_result' ORDER BY id").fetchall()
    assert rows[-1]["data"]["first_try"] is False and rows[-1]["data"]["passed"] is True
    assert a.state()["north_star"]["first_try_ci_pass_rate"] == 0.0
    pull["ci"] = "failed"
    pull["head"]["sha"] = "head-3"
    reset_pr_open(a, run=2, pr_number=9, head_sha="head-3", published_sha="head-3",
                  cost_usd=0, total_cost_usd=2, started_by="alex")
    a.sync()
    ticket = next(t for t in a.state()["tickets"] if t["number"] == 7)
    assert ticket["status"] == "pr_open" and [9, "head-3"] not in ticket["auto_repairs"]


def test_eval_cost_per_pass_counts_only_validated_passes(system):
    (a, _), repo, _, pool = system
    with a.store.lock(-6) as c:
        a.store.put(c, "eval_suites", [{"id": 1, "cases": [1], "variants": [{"model": "cpa/m", "workflow": ""}],
                                        "spend_limit_usd": 1.0, "runs": [99, 100, 101, 102], "created_at": 1}])
        base = {"kind": "eval", "eval": {"suite_id": 1, "case_id": 1, "variant": 0}}
        for n, kw in [(99, dict(outcome_ok=True, repo_check_passed=True, held_out_passed=True, cost_usd=2.0)),
                      (100, dict(outcome_ok=True, repo_check_passed=True, held_out_passed=False, cost_usd=1.0,
                                 eval={"suite_id": 1, "case_id": 1, "variant": 0, "held_out_files": {"tests/x.py": "eA=="}})),
                      (101, dict(outcome_ok=True, repo_check_passed=False, held_out_passed=True, cost_usd=1.0)),
                      (102, dict(outcome_ok=False, repo_check_passed=True, held_out_passed=True, cost_usd=1.0))]:
            a.store.save(c, dict(base, number=n, status="pr", **kw))
    metrics = a.eval_suite_results(1)["variants"][0]["metrics"]
    assert metrics["outcome_pass_rate"] == 0.75
    assert metrics["cost_per_pass_usd"] == pytest.approx(5.0)


def test_sync_failures_are_logged_and_counted_per_ticket(system, caplog, monkeypatch):
    (a, _), repo, _, _ = system
    a.sync()
    def boom(*args, **kwargs):
        raise ValueError("sync boom")
    monkeypatch.setattr(a, "refresh", boom)
    with caplog.at_level("WARNING"):
        a.sync()
        a.sync()
    ticket = next(t for t in a.state()["tickets"] if t["number"] == 7)
    assert ticket["sync_error_count"] == 2
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "ticket 7" in r.getMessage()]
    assert len(warnings) >= 2 and all("ValueError" in message for message in warnings)


def test_eval_events_do_not_pollute_review_revision_rate(system):
    (a, _), repo, _, pool = system
    a.sync()
    with pool.connection() as c:
        a.store.save(c, dict(number=1_000_000_000_001, kind="eval", status="pr", run=1,
                             review={"verdict": "revise"}, cost_usd=0, messages=[]))
        a.store.record_decision(c, "review_revision", "review_revision:internal:eval",
                                1_000_000_000_001, data=dict(pr_number=99, review_id=1, head_sha="sha"))
        a.store.record_decision(c, "review_revision", "review_revision:no-pr", 7, data={})
    metrics = a.state()["north_star"]
    assert metrics["review_revision_rate"] == 0.0


def test_sync_label_and_cancel_failures_are_logged_and_counted(system, caplog, monkeypatch):
    (a, _), repo, _, _ = system
    a.sync()
    with a.store.lock(50) as c:
        a.store.save(c, {"number": 50, "title": "Queued", "body": "", "created_at": 1, "updated_at": 1,
                         "status": "queued", "run": 1, "kind": "work", "messages": []})
    calls = {"n": 0}
    def fail_label(label):
        calls["n"] += 1
        if calls["n"] > 1:
            raise ValueError("label boom")
        return []
    monkeypatch.setattr(repo, "issues", fail_label)
    with caplog.at_level("WARNING"):
        a.sync()
    with a.store.lock(50) as c:
        assert a.store.ticket(c, 50)["sync_error_count"] == 1
    assert any("ticket 50" in r.getMessage() and "ValueError" in r.getMessage() for r in caplog.records)
    monkeypatch.setattr(repo, "issues", lambda label: [])
    def cancel_boom(c, t):
        raise RuntimeError("cancel boom")
    monkeypatch.setattr(a, "_cancel_job", cancel_boom)
    with caplog.at_level("WARNING"):
        a.sync()
    with a.store.lock(50) as c:
        assert a.store.ticket(c, 50)["sync_error_count"] == 2
    assert any("ticket 50" in r.getMessage() and "RuntimeError" in r.getMessage() for r in caplog.records)


def test_review_lessons_persist_dedupe_promote_and_dismiss(system):
    (a, _), repo, jobs, pool = system
    a.sync()
    start_worker(a, jobs)
    finish_result(a, jobs, pool, {"README.md": encode("new\n")},
                  review={"verdict": "approve", "findings": [], "lessons": ["  Keep   tests focused ", "", "Keep tests focused"]})
    lessons = a.lessons()
    assert len(lessons) == 1
    lesson = lessons[0]
    assert lesson["source"] == "review" and lesson["ticket"] == 7 and lesson["status"] == "pending"
    assert lesson["text"] == "Keep tests focused" and lesson["target_step"] == ""
    manual = a.create_lesson({"text": "Use  explicit errors", "ticket": "7", "target_step": "PR Review"}, "alex")
    assert manual["source"] == "manual" and manual["ticket"] == 7 and manual["target_step"] == "PR Review"
    with pytest.raises(ValueError):
        a.create_lesson({"text": " keep TESTS focused "}, "alex")
    updated = a.update_lesson(manual["id"], {"text": "Use explicit errors", "target_step": "Implement"}, "alex")
    assert updated["text"] == "Use explicit errors" and updated["target_step"] == "Implement"
    calls = []
    repo.create_issue = lambda title, body, labels, marker: calls.append((title, body, labels, marker)) or dict(
        number=55, html_url="https://test/55", title=title, body=body, labels=labels)
    promoted = a.promote_lesson(manual["id"], "alex")
    assert promoted["status"] == "promoted" and promoted["issue_number"] == 55
    assert promoted["issue_url"] == "https://test/55"
    assert "tiny-factory.yaml" in calls[0][1] and "tf:lesson:" in calls[0][3]
    assert a.promote_lesson(manual["id"], "alex") == promoted and len(calls) == 1
    dismissed = a.update_lesson(lesson["id"], {"status": "dismissed"}, "alex")
    assert dismissed["status"] == "dismissed"


def test_lesson_grouping_batch_promotion_and_labels(system):
    (a, _), repo, jobs, pool = system
    with a.store.lock(-6) as c:
        a.store.put(c, "settings", {"start_labels": {"both": ["bug", "teeny-tiny"]}})
    a._append_lessons(["Always parse YAML with the real parser in review tests"], 7, "review")
    a._append_lessons(["Parse YAML with the real parser in review tests"], 8, "review")
    a._append_lessons(["Keep pull requests small and focused"], 9, "review")
    grouped = next(x for x in a.lessons() if "YAML" in x["text"])
    assert grouped["count"] == 2 and grouped["tickets"] == [7, 8]
    assert len([x for x in a.lessons() if x["status"] == "pending"]) == 2
    calls = []
    def create_issue(title, body, labels, marker):
        with a.store.lock(-6):
            pass
        calls.append((title, body, labels, marker))
        return dict(number=77, html_url="https://test/77", title=title, body=body, labels=labels)
    repo.create_issue = create_issue
    other = a.create_lesson({"text": "Write concise commit messages"}, "alex")
    promoted = a.promote_lessons([grouped["id"], other["id"]], "alex")
    assert len(promoted) == 2 and len(calls) == 1
    title, body, labels, marker = calls[0]
    assert labels == ["teeny-tiny"]
    assert marker == f"<!-- tf:lesson:{grouped['id']},{other['id']} -->"
    assert grouped["text"] in body and other["text"] in body
    marked = {x["id"]: x for x in a.lessons()}
    assert all(marked[i]["status"] == "promoted" and marked[i]["issue_number"] == 77
               and marked[i]["issue_url"] == "https://test/77" for i in (grouped["id"], other["id"]))
    third = a.create_lesson({"text": "Run focused tests before the full suite"}, "alex")
    a.promote_lessons([third["id"]], "alex", "bug")
    assert calls[-1][2] == ["bug"]
    fourth = a.create_lesson({"text": "Use explicit errors in helpers"}, "alex")
    with pytest.raises(ValueError, match="label"):
        a.promote_lessons([fourth["id"]], "alex", "missing")
    with a.store.lock(-6) as c:
        a.store.put(c, "settings", {"start_labels": {"both": ["bug"]}})
    fifth = a.create_lesson({"text": "Keep diffs minimal and readable"}, "alex")
    a.promote_lessons([fifth["id"]], "alex")
    assert calls[-1][2] == ["bug"]


def test_answer_lesson_capture(system):
    from factory.domain import extract_answer_lesson

    assert extract_answer_lesson("Use option 1") == ""
    assert extract_answer_lesson("Lesson:   Keep diffs small") == "Keep diffs small"
    assert extract_answer_lesson("Remember: Run codegen first") == "Run codegen first"
    assert extract_answer_lesson("Rule: Check boundaries") == "Check boundaries"
    assert extract_answer_lesson("always: Pass --context") == "Always: Pass --context"
    assert extract_answer_lesson("NEVER: Force push main") == "Never: Force push main"
    assert extract_answer_lesson("Remember:   ") == ""

    def post_question(question, **extra):
        key = max(jobs.started)
        resp = create_gate(pool, {}).test_client().post(
            "/result", json=dict(status="question", summary="Need input", question=question, files={}, **extra),
            headers={"Authorization": "Bearer " + jobs.token(*key)})
        assert resp.status_code == 200
        a.tick()

    (a, _), repo, jobs, pool = system
    repo.comment = lambda *args: {"id": 500}
    a.sync()
    start_worker(a, jobs)
    post_question("Which approach?")
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        assert ticket["status"] == "question", ticket
    a.action("answer", 7, {"text": "Use option 1", "id": "k1"}, "alex", "tok")
    assert a.lessons() == []

    start_worker(a, jobs)
    post_question("Any rule?")
    a.action("answer", 7, {"text": "Lesson: Keep PRs under 100 lines", "id": "k2"}, "alex", "tok")
    lessons = a.lessons()
    assert len(lessons) == 1
    assert lessons[0]["source"] == "answer"
    assert lessons[0]["ticket"] == 7
    assert lessons[0]["status"] == "pending"
    assert lessons[0]["text"] == "Keep PRs under 100 lines"

    start_worker(a, jobs)
    post_question("Repeat?")
    a.action("answer", 7, {"text": "Remember: keep prs under 100 lines", "id": "k3"}, "alex", "tok")
    assert len(a.lessons()) == 1


def test_intake_triage_dedupe_approve_and_dismiss(system):
    (a, b), repo, jobs, pool = system
    created = []

    def fake_create(title, body, labels, marker):
        for item in created:
            if marker in item["body"]:
                return item
        num = 80 + len(created)
        issue = dict(number=num, title=title, body=f"{body}\n\n{marker}", html_url=f"https://test/{num}",
                     created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                     user=dict(login=repo.login, type="Bot"), labels=labels)
        created.append(issue)
        return issue

    repo.create_issue = fake_create
    posted = []
    repo.comment = lambda target, body, marker, token=None: posted.append((target, body)) or dict(id=len(posted))
    a.sync()
    for args in (("", "e1", "T", "B", "ops"), ("bad slug", "e1", "T", "B", "ops"),
                 ("ops", "", "T", "B", "ops"), ("ops", "bad-->id", "T", "B", "ops"),
                 ("ops", "e1", "   ", "B", "ops")):
        with pytest.raises(ValueError):
            a.intake(*args)
    with pytest.raises(ValueError, match="triage or queue"):
        a.intake("ops", "e1", "T", "B", "ops", mode="auto")

    # Triage mode creates ticket in question state with structured decision options and no worker launched.
    long_title = "Alert " + "x" * 150
    res = a.intake("pagerduty", "inc-42", long_title, "CPU 100%", "alerts")
    assert res["created"] is True and res["duplicate"] is False
    t = res["ticket"]
    assert t["title"] == long_title[:120] and len(t["title"]) == 120
    assert t["status"] == "question" and t["group"] == "needs" and t["can_answer"] is True
    assert "1. **Approve and queue (Recommended)**" in t["question"]
    assert "2. Dismiss" in t["question"]
    assert "<!-- tf:intake:pagerduty:inc-42 -->" in created[0]["body"]
    a.tick()
    assert not jobs.started

    # Idempotent replay on second replica returns duplicate=True without calling create_issue again.
    dup = b.intake("pagerduty", "inc-42", "Changed title", "Body", "alerts")
    assert dup["created"] is False and dup["duplicate"] is True
    assert dup["ticket"]["number"] == t["number"] and len(created) == 1

    # Answering "2. Dismiss" stops and dismisses without launching a worker.
    dismissed = a.action("answer", t["number"], {"id": "ans-dismiss", "text": "2. Dismiss"}, "alex")["ticket"]
    assert dismissed["status"] == "stopped" and dismissed["dismissed"] is True and dismissed["group"] == "done"
    a.tick()
    assert not jobs.started

    # Second triage ticket answered with "dismiss" text also dismisses cleanly.
    res2 = a.intake("meeting", "mtg-7", "Discuss retry", "Notes", "sync")
    d2 = a.action("answer", res2["ticket"]["number"], {"id": "ans-d2", "text": "dismiss"}, "alex")["ticket"]
    assert d2["status"] == "stopped" and d2["dismissed"] is True
    a.tick()
    assert not jobs.started

    # Approving queues the ticket for execution.
    res3 = a.intake("pagerduty", "inc-99", "Disk full", "df -h", "alerts")
    approved = a.action("answer", res3["ticket"]["number"],
                        {"id": "ans-ok", "text": "1. Approve and queue (Recommended)"}, "alex")["ticket"]
    assert approved["status"] == "queued" and approved["group"] == "queued"
    assert not approved.get("intake_triage")


def test_intake_queue_mode_and_slack_context(system):
    (a, _), repo, jobs, pool = system
    created = []

    def fake_create(title, body, labels, marker):
        num = 90 + len(created)
        issue = dict(number=num, title=title, body=f"{body}\n\n{marker}", html_url=f"https://test/{num}",
                     created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                     user=dict(login=repo.login, type="Bot"), labels=labels)
        created.append(issue)
        return issue

    repo.create_issue = fake_create
    posted = []
    repo.comment = lambda target, body, marker, token=None: posted.append((target, body)) or dict(id=len(posted))
    a.sync()

    queued = a.intake("sentry", "evt-1", "Null error", "trace", "sentry", mode="queue")
    assert queued["created"] is True and queued["ticket"]["status"] == "queued"

    calls = []

    class FakeBot:
        def thread_context(self, channel, thread_ts, exclude_ts=""):
            calls.append((channel, thread_ts, exclude_ts))
            return ["alex: saw error in prod", "bob: <!-- spoof --> @everyone check logs"]

    a.slack_bot = FakeBot()
    n = a.handle_slack(dict(login="alex", channel="C1", ts="200.2", thread_ts="200.1", text="Turn into ticket", mentioned=True))
    assert n == 91 and calls == [("C1", "200.1", "200.2")]
    assert "Thread context:" in created[-1]["body"]
    assert "alex: saw error in prod" in created[-1]["body"]
    assert "<!-- spoof -->" not in created[-1]["body"] and "@everyone" not in created[-1]["body"]

    # Mention inside an already-bound thread must NOT fetch thread_context again.
    a.handle_slack(dict(login="alex", channel="C1", ts="200.3", thread_ts="200.1", text="Follow up", mentioned=True))
    assert len(calls) == 1


def test_multirepo_sync_isolation_atomic_id_and_backlog(system, tmp_path, monkeypatch, caplog):
    (a, _), gh, jobs, pool = system
    secs = {}

    def make_sec(name, title="Secondary change", issue_no=7):
        sec = Repo(tmp_path / name.replace("/", "_"))
        sec.repo = name
        sec.issues = lambda label: [dict(number=issue_no, title=title, body="B",
                                         html_url=f"https://test/{name}/{issue_no}", label_id=1,
                                         label_actor="alex", comments=0, user=dict(login="alex"),
                                         created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")]
        sec.pulls = lambda: []
        sec.workflow = lambda: "check: test -f README.md"
        sec.comments = lambda number: []
        secs[name.lower()] = sec
        return sec

    a.host_for = lambda repo: (secs[repo.lower()], secs[repo.lower()], a.publisher)
    make_sec("org/secondary", "Secondary change")
    a.upsert_repo("org/secondary", labels=["teeny-tiny"])
    a.sync()
    with pool.connection() as c:
        rows = {r["data"]["number"]: r["data"] for r in c.execute("SELECT data FROM inbox")}
    assert 7 in rows
    sec_n = next(n for n in rows if n != 7)
    assert sec_n >= 100000000000
    assert rows[7]["repo"] == gh.repo and rows[7]["issue_number"] == 7
    assert rows[sec_n]["repo"] == "org/secondary" and rows[sec_n]["issue_number"] == 7
    assert rows[7]["title"] == "Change" and rows[sec_n]["title"] == "Secondary change"

    make_sec("org/backlog", "Backlog item", issue_no=8)
    a.upsert_repo("org/backlog", labels=["teeny-tiny"])
    a.import_existing = True
    a.sync()
    backlog_n = a.store.resolve_ticket(a.repo, "org/backlog", 8)
    with pool.connection() as c:
        backlog = a.store.ticket(c, backlog_n)
    assert backlog["repo"] == "org/backlog" and backlog["issue_number"] == 8
    assert backlog["status"] == "stopped" and "Imported existing ticket" in backlog["summary"]

    make_sec("org/atomic", "Atomic item", issue_no=9)
    a.upsert_repo("org/atomic", labels=["teeny-tiny"])
    a.import_existing = False
    original_reverts = a._sync_reverts

    def late_boom(c):
        raise RuntimeError("late sync failure")

    monkeypatch.setattr(a, "_sync_reverts", late_boom)
    with pytest.raises(RuntimeError, match="late sync failure"):
        a.sync()
    atomic_n = a.store.resolve_ticket(a.repo, "org/atomic", 9)
    assert atomic_n >= 100000000000
    monkeypatch.setattr(a, "_sync_reverts", original_reverts)
    a.sync()
    with pool.connection() as c:
        mappings = c.execute("SELECT number FROM repo_tickets WHERE repo='org/atomic' AND issue_number=9").fetchall()
        atomic_ticket = a.store.ticket(c, atomic_n)
    assert [r["number"] for r in mappings] == [atomic_n]
    assert atomic_ticket["repo"] == "org/atomic" and atomic_ticket["number"] == atomic_n

    broken = make_sec("org/broken", "Broken item", issue_no=10)

    def broken_workflow():
        raise RuntimeError("secondary workflow boom")

    broken.workflow = broken_workflow
    a.upsert_repo("org/broken", labels=["teeny-tiny"])
    with caplog.at_level("WARNING"):
        a.sync()
    assert any("org/broken" in r.getMessage() for r in caplog.records)
    with pool.connection() as c:
        assert a.store.ticket(c, 7)["repo"] == gh.repo
    original_issues = gh.issues

    def primary_boom(label):
        raise ValueError("primary boom")

    gh.issues = primary_boom
    before = a.store.get("synced")
    with pytest.raises(ValueError, match="primary boom"):
        a.sync()
    assert a.store.get("synced") == before
    gh.issues = original_issues


def test_multirepo_execution_routing_and_reverts(system, tmp_path):
    (a, _), gh, jobs, pool = system
    sec = Repo(tmp_path / "secondary")
    sec.path.mkdir(parents=True)
    sec.repo = "org/secondary"
    sec.git("init", "-b", "main")
    sec.main(**{"README.md": "original\n"})
    sec.issues = lambda label: [dict(number=7, title="Secondary change", body="B",
                                     html_url="https://test/sec/7", label_id=1, label_actor="alex", comments=0,
                                     user=dict(login="alex"), created_at="2026-01-01T00:00:00Z",
                                     updated_at="2026-01-01T00:00:00Z")]
    sec.pulls = lambda: []
    sec.workflow = lambda: "workflow:\n  - name: Solo\n    do: Do secondary work\ncheck: test -f README.md"
    sec.comments = lambda number: []
    sec.reviews = lambda number: []
    sec.review_comments = lambda number: []
    sec_pub = Publisher(sec)
    a.host_for = lambda repo: (sec, sec, sec_pub)
    a.upsert_repo("org/secondary", agent_image="worker:secondary", labels=["teeny-tiny"])
    a.sync()
    with pool.connection() as c:
        rows = {r["number"]: r["data"] for r in c.execute("SELECT number, data FROM inbox")}
    sec_n = next(n for n in rows if n != 7)
    start_worker(a, jobs, count=4)
    with pool.connection() as c:
        tasks = {r["ticket"]: r["task"] for r in c.execute("SELECT ticket, task FROM jobs")}
    assert tasks[7]["issue_number"] == 7 and "repo" not in tasks[7]
    assert tasks[7]["worker_image"] == "worker:v1"
    assert tasks[sec_n]["issue_number"] == 7 and tasks[sec_n]["repo"] == "org/secondary"
    assert tasks[sec_n]["worker_image"] == "worker:secondary"
    assert any(s.get("name") == "Solo" for s in tasks[sec_n]["steps"])

    with pool.connection() as c:
        sec_job = c.execute("SELECT id FROM jobs WHERE ticket=%s", (sec_n,)).fetchone()["id"]
    key = (sec_job, 1)
    assert key in jobs.started
    gate = create_gate(pool, {}).test_client()
    resp = gate.post("/result", json=dict(status="pr", summary="Done", files={"README.md": encode("secondary\n")}),
                     headers={"Authorization": "Bearer " + jobs.token(*key)})
    assert resp.status_code == 200
    a.tick()
    with pool.connection() as c:
        ticket = a.store.ticket(c, sec_n)
    assert ticket["status"] in ("pr_open", "waiting_ci")
    assert sec.created and "Closes #7" in sec.pr_body and f"Closes #{sec_n}" not in sec.pr_body

    sec.issues = lambda label: []
    sec.pr = lambda number: dict(sec._make_pull(), state="closed", merged=True, merged_at="2026-01-01T00:00:00Z",
                                 ci="passed", mergeable=True)
    a.sync()
    with pool.connection() as c:
        assert a.store.ticket(c, sec_n)["status"] in ("closed", "merged")

    cancel_n = a.store.resolve_ticket(a.repo, "org/secondary", 8)
    with a.store.lock(cancel_n) as c:
        a.store.save(c, dict(number=cancel_n, repo="org/secondary", issue_number=8, title="Queued secondary",
                             body="", created_at=1, updated_at=1, status="queued", run=1, kind="work",
                             messages=[]))
    a.sync()
    with pool.connection() as c:
        cancelled = a.store.ticket(c, cancel_n)
    assert cancelled["status"] == "stopped" and cancelled["summary"] == "Start label removed."

    a.action("settings", None, {"auto_merge_level": "low"}, "alex")
    with a.store.lock(sec_n) as c:
        ticket = a.store.ticket(c, sec_n)
        ticket.update(status="merged", merged_by="factory-auto", pr_number=9, head_sha="a" * 40)
        a.save(c, ticket)
    gh.git("commit", "--allow-empty", "-m", "Revert auto merge (#9)")
    sec.commits = lambda stop_sha=None: []
    with a.store.lock(-1) as c:
        a._sync_reverts(c)
    assert a.store.get("circuit_breaker") is None and a.settings()["auto_merge_level"] == "low"
    sec.commits = lambda stop_sha=None: [dict(sha="deadbeef", message="Revert auto merge (#9)")]
    with a.store.lock(-1) as c:
        a._sync_reverts(c)
    assert a.store.get("circuit_breaker") is not None
    assert a.store.get("commit_high_water:org/secondary") == "deadbeef"
    assert a.settings()["auto_merge_level"] == "shadow"


def test_multirepo_revocation_blocks_all_paths(system):
    from psycopg.types.json import Jsonb

    (a, _), gh, jobs, pool = system
    calls = {"host_for": 0, "comments": 0, "publish": 0, "create": 0}

    class Sec:
        repo = "org/secondary"
        login = "sec[bot]"

        def issues(self, label):
            return []

        def comments(self, number):
            calls["comments"] += 1
            return []

        def pulls(self):
            return []

        def workflow(self):
            return "check: true"

        def create_issue(self, title, body, labels, marker):
            calls["create"] += 1
            return dict(number=50, title=title, body=f"{body}\n\n{marker}", html_url="https://sec/50",
                        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                        user=dict(login=self.login, type="Bot"), labels=labels)

        def comment(self, *args, **kwargs):
            calls["comments"] += 1
            return dict(id=1)

    class Pub:
        def prepare(self, *args, **kwargs):
            calls["publish"] += 1
            return b"", {}

        def publish(self, *args, **kwargs):
            calls["publish"] += 1
            return {}

    sec, pub = Sec(), Pub()

    def host_for(repo):
        calls["host_for"] += 1
        return sec, sec, pub

    a.host_for = host_for
    a.upsert_repo("org/secondary", labels=["teeny-tiny"])
    a.upsert_repo("org/locked", labels=["teeny-tiny"])
    sec_n = a.store.resolve_ticket(a.repo, "org/secondary", 7)
    queued_n = a.store.resolve_ticket(a.repo, "org/secondary", 8)
    with a.store.lock(sec_n) as c:
        a.store.save(c, dict(number=sec_n, repo="org/secondary", issue_number=7, title="Secondary", body="",
                             created_at=1, updated_at=1, status="pr_open", run=1, pr_number=9,
                             head_sha="a" * 40, messages=[]))
        a.store.bind_slack_thread(c, "C1", "200.1", sec_n)
    with a.store.lock(queued_n) as c:
        a.store.save(c, dict(number=queued_n, repo="org/secondary", issue_number=8, title="Queued", body="",
                             created_at=1, updated_at=1, status="queued", run=1, kind="work", messages=[]))
    lesson = a.create_lesson({"text": "Secondary lesson", "ticket": str(sec_n)}, "alex")
    with a.store.lock(-1) as c:
        for key in ("synced:org/secondary", "workflow:org/secondary", "base:org/secondary",
                    "commit_high_water:org/secondary"):
            a.store.put(c, key, "x")

    locked_n = a.store.resolve_ticket(a.repo, "org/locked", 7)
    with a.store.lock(locked_n) as c:
        a.store.save(c, dict(number=locked_n, repo="org/locked", issue_number=7, title="Locked", body="",
                             created_at=1, updated_at=1, status="pr_open", run=1, pr_number=10,
                             head_sha="b" * 40, messages=[]))
    with a.store.lock(locked_n):
        with pytest.raises(BlockingIOError):
            a.delete_repo("org/locked")
    assert a.store.repo_config("org/locked") is not None
    assert a.delete_repo("org/locked") is True
    assert a.store.repo_config("org/locked") is None

    assert a.delete_repo("org/secondary") is True
    assert a.store.repo_config("org/secondary") is None
    with pool.connection() as c:
        keys = {r["key"] for r in c.execute("SELECT key FROM meta WHERE key LIKE %s", ("%org/secondary",))}
        queued = a.store.ticket(c, queued_n)
    assert not keys
    assert queued["status"] == "stopped" and queued["summary"] == "Repository removed."
    calls["host_for"] = 0
    calls["comments"] = calls["publish"] = calls["create"] = 0

    with pytest.raises(ValueError, match="no longer registered"):
        a.action("merge", sec_n, {"sha": "a" * 40}, "alex")
    assert calls["host_for"] == 0

    late_n = 900000000002
    with a.store.lock(late_n) as c:
        a.store.save(c, dict(number=late_n, repo="org/secondary", issue_number=9, title="Late", body="",
                             created_at=1, updated_at=1, status="queued", run=1, kind="work", messages=[]))
    a.tick()
    with pool.connection() as c:
        late = a.store.ticket(c, late_n)
    assert late["status"] == "stopped" and late["summary"] == "Repository removed."

    finish_n = 900000000003
    with a.store.lock(finish_n) as c:
        a.store.save(c, dict(number=finish_n, repo="org/secondary", issue_number=10, title="Finish", body="",
                             created_at=1, updated_at=1, status="running", run=1, messages=[]))
        c.execute("INSERT INTO jobs(ticket,result,task,meta,source) VALUES(%s,%s,%s,%s,%s)",
                  (finish_n, Jsonb({"status": "pr", "summary": "Done", "files": {}}),
                   Jsonb({"title": "Finish", "auto_ci": False}), Jsonb({}), b"src"))
        ticket = a.store.ticket(c, finish_n)
        job = a.store.job(c, finish_n)
        a.finish(c, ticket, job)
        a.save(c, ticket)
    with pool.connection() as c:
        finished = a.store.ticket(c, finish_n)
    assert finished["status"] == "stopped" and finished["summary"] == "Repository removed."
    assert calls["publish"] == 0 and calls["comments"] == 0

    refresh_n = 900000000004
    with a.store.lock(refresh_n) as c:
        a.store.save(c, dict(number=refresh_n, repo="org/secondary", issue_number=11, title="Refresh", body="",
                             created_at=1, updated_at=1, status="pr_open", run=1, pr_number=12,
                             head_sha="c" * 40, messages=[]))
    issue = dict(number=11, title="Refresh", body="", html_url="https://sec/11", comments=1,
                 created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    a.refresh(issue, None, a.settings(), False, repo="org/secondary", internal_number=refresh_n,
              host=sec, tracker=sec)
    assert calls["comments"] == 0 and calls["host_for"] == 0

    with pytest.raises(ValueError, match="no longer registered"):
        a.promote_lesson(lesson["id"], "alex")
    assert calls["create"] == 0 and calls["host_for"] == 0

    assert a.handle_slack(dict(login="alex", channel="C1", ts="200.2", thread_ts="200.1", text="hello")) is None
    assert calls["comments"] == 0 and calls["host_for"] == 0
    with pool.connection() as c:
        assert c.execute("SELECT 1 FROM deliveries WHERE id='slack:C1:200.2'").fetchone() is not None

    stop_n = 900000000005
    with a.store.lock(stop_n) as c:
        a.store.save(c, dict(number=stop_n, repo="org/secondary", issue_number=13, title="Stop", body="",
                             created_at=1, updated_at=1, status="queued", run=1, kind="work", messages=[]))
    stopped = a.action("stop", stop_n, {}, "alex")["ticket"]
    assert stopped["status"] == "stopped" and calls["host_for"] == 0
    merge_n = 900000000006
    with a.store.lock(merge_n) as c:
        a.store.save(c, dict(number=merge_n, repo="org/secondary", issue_number=14, title="Cancel", body="",
                             created_at=1, updated_at=1, status="merging", run=1, pr_number=15,
                             head_sha="d" * 40, approval=dict(sha="d" * 40, actor="alex", pr=15,
                                                               base="main", at=1), messages=[]))
    cancelled = a.action("cancel_merge", merge_n, {"sha": "d" * 40}, "alex")["ticket"]
    assert cancelled["status"] == "waiting_ci" and calls["host_for"] == 0


def test_multirepo_intake(system):
    (a, _), gh, jobs, pool = system
    sec_calls = []

    class Sec:
        login = "sec[bot]"

        def create_issue(self, title, body, labels, marker):
            sec_calls.append(labels)
            num = 7 + len(sec_calls) - 1
            return dict(number=num, title=title, body=f"{body}\n\n{marker}", html_url=f"https://sec/{num}",
                        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                        user=dict(login=self.login, type="Bot"), labels=labels)

    sec = Sec()
    a.host_for = lambda repo: (sec, sec, a.publisher)
    a.upsert_repo("org/secondary", labels=["sec-label"])
    with pytest.raises(ValueError, match="valid repository"):
        a.intake("ops", "x", "T", "B", "actor", repo=123)
    with pytest.raises(ValueError, match="not registered"):
        a.intake("ops", "x", "T", "B", "actor", repo="org/unknown")
    res = a.intake("ops", "dup", "Secondary", "Body", "actor", repo="org/secondary")
    assert res["created"] is True
    ticket = res["ticket"]
    assert ticket["number"] >= 100000000000 and ticket["repo"] == "org/secondary" and ticket["issue_number"] == 7
    assert sec_calls == [["sec-label"]]
    dup = a.intake("ops", "dup", "Secondary again", "Body", "actor", repo="org/secondary")
    assert dup["created"] is False and dup["duplicate"] is True and len(sec_calls) == 1
    primary_calls = []

    def primary_create(title, body, labels, marker):
        primary_calls.append(labels)
        num = 80 + len(primary_calls)
        return dict(number=num, title=title, body=f"{body}\n\n{marker}", html_url=f"https://test/{num}",
                    created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                    user=dict(login=gh.login, type="Bot"), labels=labels)

    gh.create_issue = primary_create
    prim = a.intake("ops", "dup", "Primary same id", "Body", "actor")
    assert prim["created"] is True and prim["ticket"]["number"] == 81
    assert prim["ticket"]["repo"] == gh.repo and prim["ticket"]["issue_number"] == 81
    assert len(primary_calls) == 1
    a.ticket_source = "linear"
    with pytest.raises(ValueError, match="Secondary repository intake requires GitHub Issues."):
        a.intake("ops", "lin-sec", "T", "B", "actor", repo="org/secondary")
    ext_calls = []

    class Ext:
        source = "linear"
        login = "linear[bot]"

        def create_issue(self, title, body, labels, marker):
            ext_calls.append(labels)
            return dict(number=77, title=title, body=f"{body}\n\n{marker}", html_url="https://linear/77",
                        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
                        user=dict(login=self.login, type="Bot"), labels=labels)

    a.external = Ext()
    lin = a.intake("ops", "lin-primary", "Linear", "Body", "actor")
    assert lin["created"] is True and lin["ticket"]["number"] == 77
    assert lin["ticket"]["repo"] == gh.repo and lin["ticket"]["issue_number"] == 77
    assert ext_calls == [["teeny-tiny"]]


def test_multirepo_eval_rejection_and_lesson_promotion(system):
    (a, _), gh, jobs, pool = system
    created = []

    class Sec:
        login = "sec[bot]"

        def create_issue(self, title, body, labels, marker):
            created.append((title, labels, marker))
            return dict(number=55, html_url="https://sec/55", title=title, body=body, labels=labels)

    sec = Sec()
    a.host_for = lambda repo: (sec, sec, a.publisher)
    a.upsert_repo("org/secondary", labels=["sec-label"])
    n = a.store.resolve_ticket(a.repo, "org/secondary", 7)
    with a.store.lock(n) as c:
        a.store.save(c, dict(number=n, repo="org/secondary", issue_number=7, title="Secondary", body="",
                             created_at=1, updated_at=1, status="pr_open", run=1,
                             branch=f"teeny-tiny/{n}-1", messages=[]))
    with pytest.raises(ValueError, match="Eval cases are only supported for the primary repository."):
        a.eval_case({"ticket": str(n)})
    sec_lesson = a.create_lesson({"text": "Keep secondary tidy", "ticket": str(n)}, "alex")
    assert sec_lesson["repo"] == "org/secondary"
    prim_lesson = a.create_lesson({"text": "Keep secondary tidy"}, "alex")
    assert prim_lesson["repo"] == gh.repo
    with pytest.raises(ValueError, match="already queued"):
        a.create_lesson({"text": " keep SECONDARY tidy ", "ticket": str(n)}, "alex")
    a._append_lessons(["From secondary review"], n, "review")
    appended = next(x for x in a.lessons() if x["text"] == "From secondary review")
    assert appended["repo"] == "org/secondary"
    promoted = a.promote_lesson(sec_lesson["id"], "alex")
    assert promoted["status"] == "promoted" and promoted["issue_number"] == 55
    assert created and created[0][1] == ["sec-label"] and "tf:lesson:" in created[0][2]


def test_engine_posts_pickup_comment_with_link(system):
    (a, _), repo, jobs, pool = system
    calls = []

    def comment(number, body, marker, token=None):
        calls.append(dict(number=number, body=body, marker=marker))
        return dict(id=900 + len(calls))

    repo.comment = comment
    a.public = "https://factory.test"
    a.sync()
    start_worker(a, jobs)
    assert len(calls) == 1
    call = calls[0]
    assert call["number"] == 7
    assert "<!-- tf:pickup:1 -->" in call["body"]
    assert "https://factory.test/t/7" in call["body"]
    with a.store.lock(7) as c:
        assert a.store.ticket(c, 7)["status"] == "running"


def test_engine_pickup_comment_dedup_and_error_isolation(system):
    (a, _), repo, jobs, pool = system
    calls = []

    def comment(number, body, marker, token=None):
        calls.append(dict(number=number, body=body, marker=marker))
        raise RuntimeError("comment API unavailable")

    repo.comment = comment
    a.sync()
    start_worker(a, jobs)
    assert len(calls) == 1
    with a.store.lock(7) as c:
        ticket = a.store.ticket(c, 7)
        assert ticket["status"] == "running" and not ticket.get("failure")
    a.tick()
    assert len(calls) == 1


def test_engine_pickup_comment_without_public_url(system):
    (a, _), repo, jobs, pool = system
    calls = []

    def comment(number, body, marker, token=None):
        calls.append(dict(number=number, body=body, marker=marker))
        return dict(id=900 + len(calls))

    repo.comment = comment
    a.sync()
    case = a.eval_case({"ticket": 7, "held_out_files": {}}, "alex")
    suite = a.eval_suite({"cases": [case["id"]], "variants": [{"model": "cpa/candidate", "workflow": ""}],
                          "spend_limit_usd": 1.0}, "alex")
    n = suite["runs"][0]
    start_worker(a, jobs)
    assert len(calls) == 1
    call = calls[0]
    assert call["number"] == 7
    assert "<!-- tf:pickup:1 -->" in call["body"]
    assert "Track progress" not in call["body"] and "http" not in call["body"]
    assert all(call["number"] != n for call in calls)
    with a.store.lock(n) as c:
        assert a.store.ticket(c, n)["status"] == "running"
