"""Unit and integration tests for Jira Cloud, Bitbucket Cloud and hexagonal ports."""
import base64
import hashlib
import hmac
import json
import socket
import subprocess
from types import SimpleNamespace

import pytest
import requests
from requests import HTTPError, Response

from factory.bitbucket import Bitbucket
from factory.engine import Engine
from factory.hooks import hooks
from factory.jira import JiraTracker
from factory.main import provider_store, refresh_providers
from factory.providers import InvalidSetup
from factory.publish import Publisher
from factory.store import Store
from test_engine import Jobs, finish_pr, finish_result, start_worker, system  # noqa: F401
from test_publish import encode
from test_vanilla_jira import FakeBBCloud, FakeJiraClient  # noqa: F401









def test_jira_and_bitbucket_end_to_end_with_real_git_and_engine(tmp_path, pg_uri):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "core.hooksPath=/dev/null", *args],
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"},
        ).decode().strip()

    git("init", "-b", "main")
    (tmp_path / "README.md").write_text("hello\n")
    (tmp_path / "tiny-factory.yaml").write_text("check: test -f README.md\n")
    git("add", ".")
    git("commit", "-m", "Initial")

    cloud = FakeBBCloud("org/project", user={"uuid": "{bot}", "nickname": "factory[bot]"})
    cloud.workflow_yaml = "check: test -f README.md\n"
    orig_create = cloud._create_pr

    def create_with_real_sha(title, source_branch, destination_branch=None, description=None):
        cloud.commits[source_branch] = git("rev-parse", source_branch)
        pr = orig_create(title, source_branch, destination_branch, description)
        pr._statuses = [{"name": "ci", "state": "SUCCESSFUL"}]
        return pr

    orig_get_pr = cloud._get_pr

    def get_with_real_sha(pr_id):
        pr = orig_get_pr(pr_id)
        branch = pr.data["source"]["branch"]["name"]
        pr.data["source"]["commit"]["hash"] = git("rev-parse", branch)
        return pr

    cloud.repo_obj.pullrequests.create = create_with_real_sha
    cloud.repo_obj.pullrequests.get = get_with_real_sha
    bb = Bitbucket("org/project", "bb-token", username="bot@org.com", client=cloud)
    bb.git_remote = lambda: (str(tmp_path), "", "main")

    jclient = FakeJiraClient(me="bot-acc", project="RD")
    jira = JiraTracker("https://org.atlassian.net", "bot@org.com", "jira-tok", "RD", {"dev-acc": "alex"}, client=jclient)

    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    with ConnectionPool(pg_uri, kwargs={"row_factory": dict_row}) as pool:
        cfg = dict(TF_REPO="org/project", TF_ALLOWED_LOGINS="alex")
        jobs = Jobs()
        engine = Engine(Store(pool), None, bb, Publisher(bb), jobs, cfg, external=jira)
        engine.ticket_source = "jira"
        engine.sync()
        jclient.issues_data.append({
            "id": "501",
            "key": "RD-501",
            "fields": {
                "summary": "Update readme",
                "description": "Add a line.",
                "labels": ["teeny-tiny"],
                "creator": {"accountId": "dev-acc", "displayName": "Alex"},
                "created": "2026-01-01T00:00:00+0000",
                "updated": "2026-01-01T00:00:00+0000",
            },
            "changelog": {"histories": []},
        })
        engine.sync()
        ticket = engine.state()["tickets"][0]
        n = ticket["number"]
        assert ticket["identifier"] == "RD-501" and ticket["status"] == "queued"
        start_worker(engine, jobs)
        # First commit edits bitbucket-pipelines.yml -> must hold CI with [skip ci].
        finish_pr(engine, jobs, pool, {"bitbucket-pipelines.yml": encode("pipelines: {}\n")})
        ticket = engine.state()["tickets"][0]
        assert "[skip ci]" in git("log", "-1", "--pretty=%B", ticket["branch"])
        # Second commit edits README.md -> cumulative diff still touches bitbucket-pipelines.yml -> keeps [skip ci]!
        engine.action("message", n, {"id": "m1", "text": "Also update readme"}, "alex")
        start_worker(engine, jobs)
        finish_result(engine, jobs, pool, {"README.md": encode("hello\nworld\n")}, impact="low")
        ticket = engine.state()["tickets"][0]
        assert "[skip ci]" in git("log", "-1", "--pretty=%B", ticket["branch"])
        assert ticket["status"] == "pr_open" and ticket["pr_number"] == 1
        assert any(path.endswith("/pullrequests/1") for path, _ in cloud.puts)
        assert "## Proof of work" in cloud.prs[1].data["description"]
        assert "Impact: **low**" in cloud.prs[1].data["description"]
        engine.action("close", n, {"sha": ticket["head_sha"]}, "alex")
        assert engine.state()["tickets"][0]["can_reopen"] is False
        cloud.prs[1].data["state"] = "OPEN"
        engine.sync()
        ticket = engine.state()["tickets"][0]
        engine.action("merge", n, {"sha": ticket["head_sha"]}, "alex")
        assert engine.state()["tickets"][0]["status"] == "merged" and cloud.prs[1].is_merged


def test_jira_issue_labels_are_normalized():
    client = FakeJiraClient(me="user-acc", project="RD")
    client.issues_data.append({
        "id": "777", "key": "RD-777",
        "fields": {"summary": "Labeled", "description": "Text",
                   "labels": [" teeny-tiny ", "teeny-tiny", "bug"],
                   "creator": {"accountId": "user-acc"},
                   "created": "2026-01-01T00:00:00+0000", "updated": "2026-01-01T00:00:00+0000"},
        "changelog": {"histories": []},
    })
    jira = JiraTracker("https://org.atlassian.net", "bot@org.com", "tok", "RD",
                       {"user-acc": "alex"}, client=client)
    rows = list(jira.issues("teeny-tiny"))
    assert rows[0]["labels"] == ["teeny-tiny", "bug"]
    assert rows[0]["label_actor"] == "alex"


def test_jira_create_issue_returns_normalized_labels():
    client = FakeJiraClient(me="user-acc", project="RD")
    jira = JiraTracker("https://org.atlassian.net", "bot@org.com", "tok", "RD",
                       {"user-acc": "alex"}, client=client)
    marker = "<!-- tf:local:slack:C1:1.1 -->"
    created = jira.create_issue("New", "Body", [" teeny-tiny ", "teeny-tiny", "bug"], marker)
    assert created["labels"] == ["teeny-tiny", "bug"]
    found = jira.create_issue("New", "Body", ["other"], marker)
    assert found["number"] == created["number"]
    assert found["labels"] == ["teeny-tiny", "bug"]


def test_migration_provenance_mixed_host_slack_and_provider_switching(system, monkeypatch):
    (first, second), repo, _, pool = system
    store = first.store

    # 1. Legacy Linear DB rows and meta keys migrate cleanly on Store init.
    with pool.connection() as c:
        c.execute("INSERT INTO inbox VALUES(9001, %s)", (json.dumps({
            "number": 9001, "linear_id": "lin-old", "identifier": "ENG-9", "title": "Old Linear",
            "status": "question", "question": "Hi?", "started_by": "alex", "created_at": 1, "updated_at": 1,
        }),))
        c.execute("INSERT INTO meta VALUES('linear_synced', '123'), ('linear_delayed', 'true') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    Store(pool)
    with store.lock(9001) as c:
        migrated = store.ticket(c, 9001)
    assert migrated["external_id"] == "lin-old" and migrated["external_source"] == "linear" and "linear_id" not in migrated
    assert store.get("external_synced:linear") == 123 and store.get("external_delayed:linear") is True
    assert store.get("linear_synced") is None

    # 2. Switching to Jira refuses replying or Slack-retrying an existing Linear ticket and keeps Jira import protection.
    jira = JiraTracker("https://org.atlassian.net", "bot@org.com", "jtok", "RD", {"u": "alex"}, client=FakeJiraClient())
    first.external, first.ticket_source = jira, "jira"
    with pytest.raises(ValueError, match="disconnected"):
        first.action("answer", 9001, {"id": "a1", "text": "Nope"}, "alex")
    with store.lock(9001) as c:
        t = store.ticket(c, 9001)
        t["status"] = "failed"
        store.save(c, t)
        store.bind_slack_thread(c, "C9", "900.1", 9001)
    assert first.handle_slack(dict(login="alex", channel="C9", ts="900.2", thread_ts="900.1", text="retry")) is None

    # 3. Linear-selected Slack mention does NOT silently fall back to GitHub Issues.
    first.external = SimpleNamespace(source="linear", login="factory[bot]")
    first.ticket_source = "linear"
    with pytest.raises(ValueError, match="cannot create tickets"):
        first.handle_slack(dict(login="alex", channel="C1", ts="9.1", text="Do thing", mentioned=True))

    # 4. Mixed-host (GitHub Issues + Bitbucket Code) replies go to GitHub issue number, NOT Bitbucket PR number.
    bb = Bitbucket("org/project", "bb-tok", username="bot@org.com", client=FakeBBCloud("org/project"))
    posted = []
    repo.comment = lambda num, body, marker, token=None: posted.append(num) or {"id": 88}
    first.tracker, first.host, first.external, first.ticket_source = repo, bb, None, "github"
    with store.lock(7) as c:
        store.save(c, dict(number=7, title="T", body="B", status="pr_open", pr_number=42, head_sha="a" * 40,
                           started_by="alex", created_at=1, updated_at=1))
    first.action("message", 7, {"id": "m2", "text": "Hello"}, "alex")
    assert posted == [7]

    # 5. Webhooks & provider switching + Jira URL change requires new token + Bitbucket+Linear defaults to linear (not both).
    client = hooks(store, "org/project", jira=b"jsec", bitbucket=b"bsec").test_client()

    def post(provider, payload, secret):
        raw = json.dumps(payload).encode()
        sig = "sha256=" + hmac.digest(secret, raw, hashlib.sha256).hex()
        return client.post("/hooks/" + provider, data=raw, headers={"X-Hub-Signature": sig},
                           content_type="application/json").status_code

    assert post("jira", {"issue": {"key": "RD-1"}}, b"bad") == 403
    assert post("jira", {"issue": {"key": "RD-1"}}, b"jsec") == 202
    assert post("bitbucket", {"repository": {"full_name": "other/repo"}}, b"bsec") == 403
    assert post("bitbucket", {"repository": {"full_name": "Org/Project"}}, b"bsec") == 202

    def resolve(host, port, *args, **kwargs):
        ip = "127.0.0.1" if host == "private.atlassian.net" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(JiraTracker, "verify", lambda self: None)
    monkeypatch.setattr(Bitbucket, "verify", lambda self: None)

    # Bitbucket + Linear without GitHub selects tickets='linear' (never 'both') and tracker=None.
    mounted = provider_store(
        pool,
        dict(TF_REPO="org/project", TF_WORKER_SECRET="s" * 32, TF_BITBUCKET_USER="bot@org.com", TF_LINEAR_TEAM="ENG"),
        lambda n: {"bitbucket-token": "btok", "linear-key": "lkey", "linear-users.json": '{"u":"alex"}'}.get(n, ""),
    )
    assert mounted.defaults["code"] == "bitbucket" and mounted.defaults["tickets"] == "linear"
    refresh_providers(second, mounted)
    assert second.tracker is None and isinstance(second.host, Bitbucket)

    cfg = dict(TF_REPO="org/project", TF_WORKER_SECRET="s" * 32)
    p1, p2 = provider_store(pool, cfg, lambda _: ""), provider_store(pool, cfg, lambda _: "")
    with pytest.raises(InvalidSetup, match="atlassian.net"):
        p1.update(dict(provider="jira", version="0", action="connect", base_url="https://evil.test",
                       project="RD", email="bot@org.com", token="jtok", users='{"acc":"alex"}'))
    with pytest.raises(InvalidSetup, match="public addresses"):
        p1.update(dict(provider="jira", version="0", action="connect", base_url="https://private.atlassian.net",
                       project="RD", email="bot@org.com", token="jtok", users='{"acc":"alex"}'))
    p1.update(dict(provider="jira", version="0", action="connect", base_url="https://org.atlassian.net",
                   project="RD", email="bot@org.com", token="jtok", users='{"acc":"alex"}'))
    # Changing Jira base_url without a fresh token must fail before verify().
    with pytest.raises(InvalidSetup, match="new API token"):
        p1.update(dict(provider="jira", version="1", action="test", base_url="https://other.atlassian.net",
                       project="RD", email="bot@org.com", token="", users='{"acc":"alex"}'))
    p1.update(dict(provider="bitbucket", version="1", action="connect", username="bot@org.com", token="btok"))
    p1.update(dict(provider="tickets", version="2", action="select", choice="jira"))
    p1.update(dict(provider="code", version="3", action="select", choice="bitbucket"))
    refresh_providers(second, p2)
    assert isinstance(second.host, Bitbucket) and isinstance(second.publisher.host, Bitbucket)
    assert isinstance(second.external, JiraTracker) and second.ticket_source == "jira"
    assert p2.status()["code"] == "bitbucket" and p2.status()["tickets"] == "jira"
