"""Vanilla worker unit tests: pure helpers and monkeypatched process seams.

The subprocess and loopback-HTTP worker journeys stay in test_worker.py.
"""
import io
import json
import tarfile
import time

import pytest

GRANT = "secret-grant-token-987654321"


def test_openrouter_model_ids_are_preserved_with_factory_provider(tmp_path):
    from factory.worker import write_opencode_config

    cfg_path = write_opencode_config(
        tmp_path / "home", "http://internal/", GRANT,
        ["openai/gpt-4.1", "cpa/legacy-plan", "anthropic/claude-3.5-sonnet", "cpa/openai/gpt-4.1"],
    )
    cfg = json.loads(cfg_path.read_text())
    assert set(cfg["provider"]) == {"factory"}
    provider = cfg["provider"]["factory"]
    assert provider["name"] == "Factory"
    assert provider["options"]["baseURL"] == "http://internal/v1"
    assert set(provider["models"]) == {
        "openai/gpt-4.1", "cpa/legacy-plan", "anthropic/claude-3.5-sonnet", "cpa/openai/gpt-4.1"
    }
    assert all("thinking" not in entry.get("options", {}) for entry in provider["models"].values())
def test_opencode_timeout_default_override_and_deadline_cap(tmp_path, monkeypatch):
    from factory import worker

    seen = []

    def fake_run(cmd, cwd, env, timeout_s, client, name, on_line=None, should_finish=None, idle_grace_s=None):
        seen.append(timeout_s)
        if on_line:
            on_line(json.dumps({"type": "text", "part": {"type": "text", "text": json.dumps({"decision": "build"})}}))
            on_line(json.dumps({"type": "step_finish", "part": {"reason": "stop"}}))
        return 0, "", ""

    monkeypatch.setattr(worker, "run_process", fake_run)
    monkeypatch.delenv("TF_AGENT_OPENCODE_TIMEOUT_MS", raising=False)
    client = type("Client", (), {"grant": "", "log": lambda self, *args: None})()
    worker.call_opencode(client, tmp_path, tmp_path, "m", "p", "planner")
    assert seen[-1] == 1800.0
    monkeypatch.setenv("TF_AGENT_OPENCODE_TIMEOUT_MS", "45000")
    worker.call_opencode(client, tmp_path, tmp_path, "m", "p", "planner")
    assert seen[-1] == 45.0
    monkeypatch.delenv("TF_AGENT_OPENCODE_TIMEOUT_MS", raising=False)
    worker.call_opencode(client, tmp_path, tmp_path, "m", "p", "planner", deadline=time.time() + 3600)
    assert seen[-1] == 1800.0
    worker.call_opencode(client, tmp_path, tmp_path, "m", "p", "planner", deadline=time.time() + 5)
    assert 0 < seen[-1] <= 5
def test_extract_json_prefers_control_object_and_requires_key():
    from factory.worker import _check_early, extract_json

    text = '{"port": 8080} then {"decision": "question", "question": "Use A or B?"}'
    assert extract_json(text, "decision") == {"decision": "question", "question": "Use A or B?"}
    assert extract_json('{"decision": "build"} {"note": 1}', "decision") == {"decision": "build"}
    assert extract_json('{"a": 1} {"b": 2}', "decision") == {"b": 2}
    assert extract_json('{"a": 1} {"b": 2}') == {"b": 2}
    with pytest.raises(RuntimeError, match="missing decision"):
        _check_early({}, "decision", "build", "planner")
    with pytest.raises(RuntimeError, match="missing outcome"):
        _check_early({"outcome": "  "}, "outcome", "pr", "implementer")
@pytest.mark.parametrize(("role", "key", "bad", "good"), [
    ("planner", "decision", "fix", "build"),
    ("implementer", "outcome", "fixed", "pr"),
    ("reviewer", "verdict", "approved", "approve"),
])
def test_call_opencode_retries_invalid_enum_once_then_fails(tmp_path, monkeypatch, role, key, bad, good):
    from factory import worker

    allowed = {
        "decision": ("build", "question", "no_pr"),
        "outcome": ("pr", "question", "no_pr", "continue"),
        "verdict": ("approve", "revise", "escalate"),
    }[key]
    prompts, replies = [], []

    def fake_run(cmd, cwd, env, timeout_s, client, name, on_line=None, should_finish=None, idle_grace_s=None):
        prompts.append(cmd[-1])
        value = replies.pop(0)
        if on_line:
            on_line(json.dumps({"type": "text", "part": {"type": "text", "text": json.dumps({key: value})}}))
            on_line(json.dumps({"type": "step_finish", "part": {"reason": "stop"}}))
        return 0, "", ""

    monkeypatch.setattr(worker, "run_process", fake_run)
    client = type("Client", (), {"grant": "", "base_url": "", "log": lambda self, *args: None})()
    replies[:] = [bad, good]
    assert worker.call_opencode(client, tmp_path, tmp_path, "m", "p", role)[key] == good
    assert len(prompts) == 2
    assert key in prompts[1] and "|".join(allowed) in prompts[1]
    replies[:] = [bad, bad]
    with pytest.raises(RuntimeError, match=f"invalid {key}"):
        worker.call_opencode(client, tmp_path, tmp_path, "m", "p", role)
    assert len(prompts) == 4
def test_map_event_formats_decision_json_and_strips_worker_paths():
    from factory import worker

    for data, expected in [
        ({"decision": "build", "summary": "plan ready", "plan": "edit"}, "plan ready"),
        ({"decision": "question", "summary": "need clarity", "question": "Which port?"}, "Which port?"),
        ({"decision": "no_pr", "reason": "already done"}, "already done"),
        ({"outcome": "pr", "summary": "added new.txt"}, "added new.txt"),
        ({"verdict": "revise", "summary": "Fix tests", "findings": []}, "Fix tests"),
    ]:
        texts = []
        event = {"type": "text", "part": {"type": "text", "text": json.dumps(data)}}
        assert worker._map_event(event, texts, {}) == ("say", expected)
        assert json.loads(texts[0]) == data

    for part, expected in [
        ({"tool": "edit", "state": {"input": {"filePath": "/tmp/tf-worker-pt8xkuds/repo/factory/engine.py"}}},
         ("edit", "Edited factory/engine.py")),
        ({"tool": "read", "state": {"input": {"filePath": "/work/repo/web/static/detail.js"}}},
         ("read", "Read web/static/detail.js")),
        ({"tool": "bash", "state": {"input": {"command": "cd /tmp/tf-worker-pt8xkuds/repo && pytest -q"}}},
         ("run", "Ran pytest -q")),
    ]:
        assert worker._map_event({"type": "tool_use", "part": part}, [], {}) == expected
def test_read_source_meta_rejects_malformed_and_duplicate_metadata():
    from factory import worker

    def raw_archive(members, pax=None):
        buf = io.BytesIO()
        kw = {"format": tarfile.PAX_FORMAT, "pax_headers": pax} if pax is not None else {}
        with tarfile.open(fileobj=buf, mode="w:gz", **kw) as tf:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    with pytest.raises(ValueError, match="Invalid source metadata"):
        worker.read_source_meta(raw_archive([(".tiny-factory-meta.json", b"{bad")]))
    with pytest.raises(ValueError, match="Ambiguous source metadata"):
        worker.read_source_meta(raw_archive([
            (".tiny-factory-meta.json", b'{"prior_impact":"low"}'),
            (".tiny-factory-meta.json", b'{"prior_impact":"high"}'),
        ]))
    with pytest.raises(ValueError, match="Invalid source metadata"):
        worker.read_source_meta(raw_archive([("app.txt", b"x")], pax={"tiny-factory-meta": "not-json"}))
    with pytest.raises(ValueError, match="Invalid source metadata"):
        worker.read_source_meta(raw_archive([("app.txt", b"x")], pax={"tiny-factory-meta": "[]"}))
