"""Vanilla domain, policy and adapter-normalization tests.

Pure in-process checks only: no database, network, subprocess or browser.
Integration counterparts stay in their feature test files.
"""
import json
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest

from factory.engine import Engine
from factory.github import GitHub
from factory.linear import Linear
from factory.slack import SlackBot


def test_declined_work_is_done_and_retryable():
    from factory.domain import view
    declined = view({"number": 96, "status": "no_pr"})
    assert declined["group"] == "done"
    assert declined["can_retry"] and not declined["can_dismiss"]
def test_valid_model_accepts_multi_segment_ids():
    from factory.domain import valid_model

    for value in ("accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast",
                  "openai/gpt-4.1", "deepseek-chat", "a" * 160):
        assert valid_model(value)
    for value in ("", "/foo", "foo/", "foo//bar", "bad model", "foo/ bar",
                  "foo@bar", "a" * 161, None, 4):
        assert not valid_model(value)
def test_classify_impact_boundaries_protected_ci_and_zero_checks():
    from factory.worker import _classify_impact, _validate_review

    assert _classify_impact(["src/app.py"], 150, 0, 1) == (
        "low", ["1 changed files and 150 changed lines within limits; 1 check(s) passed."])
    assert _classify_impact(["f1", "f2", "f3", "f4", "f5"], 0, 0, 1)[0] == "low"
    assert _classify_impact(["f1", "f2", "f3", "f4", "f5", "f6"], 0, 0, 1)[0] == "high"
    assert _classify_impact(["src/app.py"], 151, 0, 1)[0] == "high"
    assert _classify_impact(["src/app.py"], 100, 51, 1)[0] == "high"
    for path in (".github/workflows/ci.yml", "deploy/k8s.yaml", "Dockerfile", "src/auth.py",
                 "config/secret.txt", "db/migration/001.sql", "db/schema.json"):
        assert _classify_impact([path], 0, 0, 1)[0] == "high"
    assert _classify_impact(["tests/test_app.py"], 0, 0, 1, kind="ci")[0] == "high"
    assert _classify_impact(["src/app.py"], 0, 0, 1, kind="ci")[0] == "low"
    assert _classify_impact(["src/app.py"], 1, 0, 0)[0] == "high"
    assert _classify_impact(["src/app.py"], 1, 0, [])[0] == "high"
    assert _classify_impact(["custom/x.py"], 1, 0, 1, extra_protected=("custom/",))[0] == "high"
    assert _classify_impact(["src/app.py"], 1, 0, 1, extra_protected=("custom/",))[0] == "low"
    assert _validate_review({"verdict": "approve", "impact": "low", "findings": []}) == {
        "verdict": "approve", "impact": "low", "findings": []}
    for bad in ({"verdict": "ok", "impact": "low", "findings": []},
                {"verdict": "approve", "impact": "huge", "findings": []},
                {"verdict": "approve", "impact": "low", "findings": "none"},
                {"verdict": "approve", "impact": "low"}):
        with pytest.raises(ValueError):
            _validate_review(bad)
def test_workflow_review_model_and_pr_review_step():
    from factory.domain import workflow

    plan = workflow("review_model: cpa/reviewer\nworkflow:\n  - name: Plan\n    do: Read\n    read_only: true\n  - name: PR Review\n    do: Review\n")
    assert plan["review_model"] == "cpa/reviewer"
    review = next(step for step in plan["steps"] if step["name"] == "PR Review")
    assert review["read_only"] is True and review["review"] is True and review["model"] == "cpa/reviewer"
    assert plan["steps"][-1]["name"] == "Check"
    auto = workflow("review_model: cpa/reviewer")
    assert any(step["name"] == "PR Review" and step["model"] == "cpa/reviewer" for step in auto["steps"])
    plain = workflow("")
    assert not any(step["name"] == "PR Review" for step in plain["steps"])
    assert "review_model" in plain and plain["review_model"] == ""
def test_workflow_check_and_step_timeouts_parse_validate_and_clamp():
    from factory.domain import workflow

    plan = workflow("timeout: 1h\ncheck_timeout: 20m\nstep_timeout: 45m")
    assert plan["check_timeout"] == 1200 and plan["step_timeout"] == 2700
    clamped = workflow("timeout: 5m")
    assert clamped["check_timeout"] == 300 and clamped["step_timeout"] == 300
    defaults = workflow("")
    assert defaults["check_timeout"] == 600 and defaults["step_timeout"] == 900
    for bad in ("check_timeout: 0s", "check_timeout: 25h", "step_timeout: nope",
                "step_timeout: -1m", "check_timeout: 1d"):
        with pytest.raises(ValueError):
            workflow(bad)
def test_workflow_step_labels_validate_normalize_and_filter():
    from factory.domain import select_steps, workflow

    plan = workflow("""workflow:
  - name: Triage
    do: Read
    read_only: true
    labels: [" Bug ", "Bug", "ci-failure"]
  - name: Plan
    do: Plan
    read_only: true
  - name: Replicate
    do: Repro
    labels: [documentation]
  - name: Implement
    do: Edit
""")
    steps = plan["steps"]
    assert steps[0]["labels"] == ["Bug", "ci-failure"]
    assert [s["name"] for s in select_steps(steps, ["bug"])] == [
        "Triage", "Plan", "Implement", "Check"]
    assert [s["name"] for s in select_steps(steps, ["DOCUMENTATION", "bug"])] == [
        "Triage", "Plan", "Replicate", "Implement", "Check"]
    assert [s["name"] for s in select_steps(steps, [])] == ["Plan", "Implement", "Check"]
    with pytest.raises(ValueError, match="No workflow steps match this ticket's labels."):
        select_steps([steps[0], steps[-1]], ["docs"])
    for bad in ("labels: []", "labels: bug", "labels: [bug, 1]", "labels: [' ']", "labels: null"):
        with pytest.raises(ValueError):
            workflow(f"workflow:\n  - name: Plan\n    do: Plan\n    {bad}\n")
def test_auto_merge_impact_policy():
    engine = Engine.__new__(Engine)
    engine.tracker = SimpleNamespace(login="demo[bot]")
    base = dict(status="pr_open", mergeable=True, ci="passed", tested=["ran `pytest`: passed"])
    assert engine._eligible(dict(base, impact="low"), "shadow", []) is True
    assert engine._eligible(dict(base, impact="medium"), "low", []) is False
    assert engine._eligible(dict(base, impact="high"), "low", []) is False
    assert engine._eligible(dict(base, impact="medium"), "low_medium", []) is True
    assert engine._eligible(dict(base, impact="high"), "low_medium", []) is False
    assert engine._eligible(dict(base, impact="low"), "off", []) is False
def test_closed_ticket_state_exposes_retry_and_message():
    from factory.domain import view
    ticket = {"number": 8, "status": "closed", "pr_number": 9}
    closed = view(ticket)
    assert closed["can_retry"] and closed["can_message"] and closed["can_reopen"]
    assert view(ticket, can_reopen=False)["can_reopen"] is False
    merged = view(dict(ticket, status="merged"))
    assert not merged["can_retry"] and not merged["can_message"]
def _blocks_text(blocks):
    parts = []
    for b in blocks:
        if "text" in b:
            parts.append(b["text"]["text"])
        for el in b.get("elements", []):
            parts.append(el.get("text", ""))
    return "\n".join(parts)
def test_limit_card_asks_before_retry():
    bot = SlackBot("test", "test", "testing", {"one": "alex"})
    for reason in ["Spending limit reached.", "The agent reached its time or idle limit."]:
        _, blocks = bot.render_run(dict(status="failed", failure=reason, ticket=7))
        text = _blocks_text(blocks)
        assert "retry" in text and "limits" in text and reason in text
def test_invalid_pem():
    gh = GitHub("owner/project", 42, "private")
    with pytest.raises(ValueError) as error:
        _ = gh.login
    assert "private" not in str(error.value)
    gh._client.close()
def test_domain_member_user_and_comment_dedupe():
    from factory.domain import dedupe_comment, member_user

    users = {"u1": "alex"}
    assert member_user(users, "u1", "Name", True, "factory[bot]") == {"login": "alex", "type": "User"}
    assert member_user(users, "bot", "Name", True, "factory[bot]") == {"login": "factory[bot]", "type": "Bot"}
    assert member_user(users, "x", "Name", False, "factory[bot]") == {"login": "Name", "type": "Unmapped"}
    assert member_user(users, "u1", "Name", extra={"uuid": "{u1}"}) == {
        "login": "alex", "type": "User", "uuid": "{u1}"}
    marker = "<!-- tf:test -->"
    bot = {"user": {"login": "factory[bot]", "type": "Bot"}, "body": "hi\n\n" + marker}
    assert dedupe_comment([bot], "hi", marker, "factory[bot]", True) == (bot, "hi")
    assert dedupe_comment([], "hi", marker, "factory[bot]", True) == (None, "hi\n\n" + marker)
    assert dedupe_comment([], "hi\n\n" + marker, marker, "factory[bot]", True) == (None, "hi\n\n" + marker)
    human = {"user": {"login": "factory[bot]", "type": "User"}, "body": marker}
    assert dedupe_comment([human], "hi", marker, "factory[bot]", True) == (None, "hi\n\n" + marker)
    assert dedupe_comment([human], "hi", marker, "factory[bot]", False) == (human, "hi")
    called = []
    with pytest.raises(ValueError, match="marker"):
        dedupe_comment(lambda: called.append(True), "hi", "   ", "factory[bot]")
    assert not called
def test_review_normalization_truncates_and_skips_bot_duplicates():
    from factory.domain import normalize_review, normalize_review_comment, review_comment_text, thread

    review = normalize_review({
        "id": 8, "state": "changes_requested", "body": "x" * 5000,
        "user": {"login": "alex", "type": "User"}, "submitted_at": "2026-01-01T00:00:00Z",
    })
    assert review["state"] == "CHANGES_REQUESTED"
    assert len(review["body"]) == 4000 and review["body"].endswith("...")
    comment = normalize_review_comment({
        "id": 9, "path": "a.py", "original_line": 4, "diff_hunk": "y" * 2000,
        "body": "fix", "user": {"login": "alex", "type": "User"},
        "created_at": "2026-01-01T00:00:00Z", "pull_request_review_id": 8,
    })
    assert comment["line"] == 4 and len(comment["diff_hunk"]) == 1200
    assert "a.py:4" in review_comment_text(comment)
    issue = {
        "number": 7, "body": "Ticket", "created_at": "2026-01-01T00:00:00Z",
        "user": {"login": "alex", "type": "User"},
    }
    bot_review = dict(review, id=10, user={"login": "factory[bot]", "type": "Bot"})
    messages = thread(issue, [], "factory[bot]", [bot_review], [])
    assert all(message["text"] != review["body"] for message in messages)
def test_linear_personal_account_retry_dedup_and_negative_cases():
    issue_id = "issue-dedup"
    owner_id = "brian-id"
    other_id = "teammate-id"
    comments = []
    creates = []
    now = "2026-01-01T00:00:00Z"

    def respond(request):
        data = json.loads(request.content)
        variables = data["variables"]
        doc = data["query"]
        if "viewer" in doc:
            result = {"viewer": {"id": owner_id}}
        elif "commentCreate" in doc:
            payload = variables["input"]
            creates.append(payload)
            comments.append(dict(id=payload["id"], user={"id": owner_id, "displayName": "Brian"},
                                 body=payload["body"], createdAt=now))
            result = {"commentCreate": {"success": True, "comment": comments[-1]}}
        else:
            page = dict(nodes=comments, pageInfo=dict(hasNextPage=False, endCursor=None))
            result = {"issue": {"comments": page}}
        return httpx.Response(200, json={"data": result})

    linear = Linear("personal-key", "SHOP", {owner_id: "alex", other_id: "bob"},
                    httpx.Client(transport=httpx.MockTransport(respond)))

    # Human owner comment quoting marker with non-matching UUID must not be treated as Bot or deduplicate.
    marker = "<!-- tf:run:7:question -->"
    comments.append(dict(id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                         user={"id": owner_id, "displayName": "Brian"},
                         body=f"Quoting {marker}", createdAt=now))
    # Another user with matching UUID5 must still not be treated as Bot.
    comments.append(dict(id=str(uuid5(NAMESPACE_URL, issue_id + marker)),
                         user={"id": other_id, "displayName": "Bob"},
                         body=f"Other {marker}", createdAt=now))
    # Owner comment with missing id fails closed to User.
    comments.append(dict(user={"id": owner_id, "displayName": "Brian"},
                         body=f"No id {marker}", createdAt=now))

    # Direct comments() call lazily loads viewer and classifies all three as User, never Bot.
    initial = linear.comments(issue_id)
    assert [c["user"] for c in initial] == [
        {"login": "alex", "type": "User"},
        {"login": "bob", "type": "User"},
        {"login": "alex", "type": "User"},
    ]

    # Posting factory comment creates once despite quoted markers, and retry deduplicates without a second mutation.
    first = linear.comment(issue_id, "@factory echo", marker)
    second = linear.comment(issue_id, "@factory echo", marker)
    assert len(creates) == 1
    assert creates[0]["id"] == str(uuid5(NAMESPACE_URL, issue_id + marker))
    assert first["user"] == {"login": "factory[bot]", "type": "Bot"}
    assert second == first

    with pytest.raises(ValueError):
        linear.comment(issue_id, "hello", "   ")
