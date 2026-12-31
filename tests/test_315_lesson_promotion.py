"""Regression coverage for #315 single-lesson promotion parsing."""
from unittest.mock import Mock

import pytest
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from factory.web import create_app

ORIGIN = {"Origin": "https://factory.test"}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path_factory.mktemp("pg315"), cleanup_mode="delete") as postgres:
        yield postgres.get_uri()


@pytest.fixture
def web(tmp_path, server):
    (tmp_path / "team-logins").write_text("write:member:pass\n")
    config = dict(TF_SECRETS_DIR=str(tmp_path), TF_ORIGINS=ORIGIN["Origin"], TF_REPO="org/project")
    engine = Mock()
    engine.state.return_value = {"tickets": []}
    engine.settings.return_value = {"repo": "org/project"}
    with ConnectionPool(server, kwargs={"row_factory": dict_row}) as pool:
        client = create_app(engine, pool, config).test_client()
        with pool.connection() as conn:
            conn.execute("TRUNCATE web_sessions,web_oauth,web_attempts,web_audit,web_tokens")
        yield client, engine


def login(client, name):
    response = client.post("/login", data=dict(username=name, password="pass"), headers=ORIGIN)
    assert response.status_code == 303
    return client.get("/api/state").json["csrf"]


def test_315_single_lesson_promotion_accepts_scalar_id(web):
    client, engine = web
    csrf = login(client, "write")
    engine.promote_lessons.return_value = [{"id": 9, "status": "promoted"}]
    response = client.post("/api/lessons/promote", headers=ORIGIN, data={"csrf": csrf, "ids": "9"})
    assert response.status_code == 200 and response.json["lessons"][0]["id"] == 9
    assert engine.promote_lessons.call_args.args == ([9], "write", "")


@pytest.mark.parametrize("ids", ["abc", "9,abc", "[9,", "[]", "9.5", '"9"'])
def test_315_single_lesson_promotion_rejects_invalid_ids(web, ids):
    client, engine = web
    csrf = login(client, "write")
    response = client.post("/api/lessons/promote", headers=ORIGIN, data={"csrf": csrf, "ids": ids})
    assert response.status_code == 400
    engine.promote_lessons.assert_not_called()
