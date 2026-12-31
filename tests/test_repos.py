"""Repository management API coverage."""
import json
from unittest.mock import Mock

import pytest
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from factory.web import create_app

ORIGIN = {"Origin": "https://factory.test"}


@pytest.fixture
def web(tmp_path, pg_uri):
    (tmp_path / "admin-login").write_text("root:pass\n")
    config = dict(TF_SECRETS_DIR=str(tmp_path), TF_ORIGINS=ORIGIN["Origin"], TF_REPO="org/project")
    engine = Mock()
    engine.repo = "org/project"
    engine.state.return_value = {"tickets": []}
    engine.settings.return_value = {"repo": "org/project"}
    engine.repos.return_value = [{"repo": "org/other", "agent_image": "", "labels": ["bug"]}]
    with ConnectionPool(pg_uri, kwargs={"row_factory": dict_row}) as pool:
        client = create_app(engine, pool, config).test_client()
        yield client, engine


def login(client):
    response = client.post("/login", data=dict(username="root", password="pass"), headers=ORIGIN)
    assert response.status_code == 303
    return client.get("/api/state").json["csrf"]


def test_repos_list_and_create(web):
    client, engine = web
    csrf = login(client)
    listed = client.get("/api/repos")
    assert listed.status_code == 200
    assert listed.json == {"ok": True, "primary": "org/project", "repos": engine.repos.return_value}
    row = {"repo": "org/new", "agent_image": "", "labels": ["bug"]}
    engine.upsert_repo.return_value = (row, True)
    created = client.post("/api/repos", headers=ORIGIN, data={
        "csrf": csrf, "repo": "org/new", "agent_image": "", "labels": json.dumps(["bug"])})
    assert created.status_code == 201 and created.json["repo"] == row and created.json["created"] is True
    engine.upsert_repo.assert_called_once_with("org/new", "", ["bug"])


@pytest.mark.parametrize("labels", ["not-json", "{}", '[""]', "[1]"])
def test_repos_rejects_invalid_labels(web, labels):
    client, engine = web
    csrf = login(client)
    response = client.post("/api/repos", headers=ORIGIN, data={
        "csrf": csrf, "repo": "org/new", "labels": labels})
    assert response.status_code == 400 and response.json["error"] == "Invalid labels."
    engine.upsert_repo.assert_not_called()


def test_repos_delete_route_only_accepts_post(web):
    client, engine = web
    csrf = login(client)
    engine.delete_repo.return_value = True
    assert client.delete("/api/repos/org/other", headers=ORIGIN).status_code == 404
    response = client.post("/api/repos/delete", headers=ORIGIN, data={"csrf": csrf, "repo": "org/other"})
    assert response.status_code == 200 and response.json["ok"] is True
    engine.delete_repo.assert_called_once_with("org/other")
    engine.delete_repo.return_value = False
    missing = client.post("/api/repos/delete", headers=ORIGIN, data={"csrf": csrf, "repo": "org/other"})
    assert missing.status_code == 404 and missing.json["error"] == "Repository not found."
