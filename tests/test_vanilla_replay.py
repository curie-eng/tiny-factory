"""Vanilla replay-fixture and live-eval scoring tests.

No database or subprocess grader execution: pure data, budget and
trace-export checks. Replay and grader integration stays in test_replay.py.
"""
import json
import re
from pathlib import Path

import pytest

import live_evals

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "replays"


def test_replay_fixtures_are_sanitized_jsonl():
    files = sorted(FIXTURES.glob("*.jsonl"))
    assert len(files) >= 6
    names = {path.name for path in files}
    for required in (
        "quoted_plan.jsonl",
        "tool_logs_plan.jsonl",
        "malformed_plan_bad.jsonl",
        "question_plan.jsonl",
        "no_pr_plan.jsonl",
        "conflict_plan.jsonl",
        "review_revise.jsonl",
        "invalid_outcome_fixed_implement.jsonl",
        "invalid_outcome_completed_implement.jsonl",
        "repaired_outcome_implement.jsonl",
        "check_repair_plan.jsonl",
        "check_repair_implement.jsonl",
        "check_repair_fix.jsonl",
        "conflict_review_approve.jsonl",
        "dirty_no_pr_plan.jsonl",
        "dirty_no_pr_implement.jsonl",
        "quality_review_plan.jsonl",
        "quality_review_packed_implement.jsonl",
        "quality_review_silent_implement.jsonl",
        "quality_review_revise.jsonl",
        "quality_review_clean_implement.jsonl",
        "quality_review_approve.jsonl",
    ):
        assert required in names
    secret = re.compile(r"(?i)\b(bearer\s+|gh[pousr]_|github_pat_|sk-)[\w.~-]+")
    for path in files:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert lines, path
        for line in lines:
            assert isinstance(json.loads(line), dict), (path, line)
        assert not secret.search(path.read_text(encoding="utf-8")), path
def test_live_eval_scenarios_are_frozen_and_complete():
    assert len(live_evals.SCENARIOS) == 4
    names = [scenario["name"] for scenario in live_evals.SCENARIOS]
    assert len(names) == len(set(names))
    assert set(names) == {
        "feature_form_validation", "line_reduction_refactor",
        "ci_failure_repair", "review_catch",
    }
    for scenario in live_evals.SCENARIOS:
        assert scenario["title"] and scenario["body"]
        assert len(scenario["files"]) >= 3
        assert scenario["workflow"]
        assert scenario["hidden_tests"]
        assert set(scenario["hidden_tests"]).isdisjoint(scenario["files"])
        assert scenario["style_files"]
        assert set(scenario["style_files"]) <= set(scenario["files"])
        assert scenario["expected_outcome"] == "pr"
        assert scenario["expected_impact"] in ("low", "medium", "high")
        assert scenario["expect_check"] is True
    by_name = {scenario["name"]: scenario for scenario in live_evals.SCENARIOS}
    assert {"app.py", "web/static/app.js", "web/static/style.css"} <= set(
        by_name["feature_form_validation"]["files"]
    )
    assert "report.py" in by_name["line_reduction_refactor"]["files"]
    assert "tests/test_pricing.py" in by_name["ci_failure_repair"]["files"]
    assert "review_model" in by_name["review_catch"]["workflow"]
    assert "api.example.invalid" in by_name["review_catch"]["files"]["client.py"]
def test_live_eval_requires_explicit_opt_in_and_valid_cap():
    env = {}
    config, reason = live_evals.live_config(env)
    assert config is None and "TF_LIVE_EVAL" in reason
    env = {"TF_LIVE_EVAL": "1"}
    config, reason = live_evals.live_config(env)
    assert config is None and "TF_LIVE_MODEL" in reason
    env.update(TF_LIVE_MODEL="m", TF_LIVE_UPSTREAM="https://example.invalid/v1/", TF_LIVE_KEY="k")
    for bad in (None, "", "abc", "0", "-1", "nan", "inf"):
        env.pop("TF_LIVE_MAX_USD", None)
        if bad is not None:
            env["TF_LIVE_MAX_USD"] = bad
        config, reason = live_evals.live_config(env)
        assert config is None and "TF_LIVE_MAX_USD" in reason
    env["TF_LIVE_MAX_USD"] = "1.25"
    config, reason = live_evals.live_config(env)
    assert reason == ""
    assert config["max_usd"] == 1.25
    assert config["model"] == "m" and config["key"] == "k"
    assert live_evals.opt_in_enabled(env) is True
    assert live_evals.opt_in_enabled({}) is False
def test_live_eval_budget_cap_is_enforced():
    budget = live_evals.Budget(1.0)
    budget.charge(0.4)
    budget.charge(0.5)
    assert abs(budget.remaining() - 0.1) < 1e-9
    with pytest.raises(live_evals.BudgetExceeded):
        budget.charge(0.2)
    assert abs(budget.spent - 0.9) < 1e-9
    budget.charge(0.1)
    with pytest.raises(live_evals.BudgetExceeded):
        budget.enforce(0.001)
    with pytest.raises(ValueError):
        live_evals.Budget("0")
def test_live_eval_scoring_and_sanitized_trace_export(tmp_path):
    scenario = live_evals.SCENARIOS[0]
    good = live_evals.score_run(scenario, {
        "status": "pr", "impact": "low", "first_try_check_passed": True,
        "hidden_grader_passed": True, "style_clean": True,
        "spent_usd": 0.25, "elapsed_seconds": 12.5,
    })
    assert good["passed"] is True
    assert good["outcome_accuracy"] == 1.0
    assert good["impact_accuracy"] == 1.0
    bad = live_evals.score_run(scenario, {
        "status": "failed", "impact": "high", "first_try_check_passed": False,
        "hidden_grader_passed": False, "style_clean": False,
        "spent_usd": 0.5, "elapsed_seconds": 7.5,
    })
    assert bad["passed"] is False
    assert bad["outcome_accuracy"] == 0.0
    assert bad["impact_accuracy"] == 0.0
    summary = live_evals.summarize_scores([good, bad])
    assert summary == {
        "runs": 2,
        "outcome_accuracy": 0.5,
        "first_try_check_pass_rate": 0.5,
        "hidden_grader_pass_rate": 0.5,
        "style_clean_rate": 0.5,
        "impact_accuracy": 0.5,
        "total_usd": 0.75,
        "total_seconds": 20.0,
        "passed": False,
    }
    assert live_evals.first_try_check_passed(["Ran ls", "Ran `pytest`: passed"]) is True
    assert live_evals.first_try_check_passed(["Ran `pytest`: failed", "Ran `pytest`: passed"]) is False
    assert live_evals.first_try_check_passed([], expect_check=False) is True

    api_key = "sk" + "-live-secret"
    gh_key = "gh" + "p_" + "abcdef123456"
    bearer = "Bearer " + "token123"
    records = {
        "sample.jsonl": (
            json.dumps({"type": "text", "text": f"live-secret {api_key} {gh_key} {bearer} grant-123"}) + "\n"
            + json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n"
        )
    }
    paths = live_evals.export_sanitized_traces(records, tmp_path / "traces", secrets=["live-secret", "grant-123"])
    assert len(paths) == 1 and paths[0].name == "sample.jsonl"
    exported = paths[0].read_text(encoding="utf-8")
    for secret in ("live-secret", api_key, gh_key, "token123", "grant-123"):
        assert secret not in exported
    assert exported.count("[redacted]") >= 4
    assert "sk-" not in exported
    lines = exported.splitlines()
    assert json.loads(lines[-1]) == {"type": "step_finish", "part": {"reason": "stop"}}
    for line in lines:
        assert isinstance(json.loads(line), dict)
