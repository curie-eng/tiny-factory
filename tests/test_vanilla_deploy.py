"""Vanilla deploy size-budget tests run in-process against tmp_path trees.

The ship-script shell journeys stay in test_deploy.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_size_budget_exempts_self_test_dockerfile_only(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_size", ROOT / "deploy/check-size.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    counted = [
        "deploy/agent/Dockerfile.self-test",
        "deploy/k8s.yaml",
        "deploy/Dockerfile",
        "deploy/agent/Dockerfile",
        "deploy/ship.sh",
        "deploy/teardown.sh",
    ]
    expected = 0
    for rel in counted:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = 5 if rel.endswith("self-test") else 2
        path.write_text("".join(f"# {rel} {i}\n" for i in range(lines)))
        if rel != "deploy/agent/Dockerfile.self-test":
            expected += lines
    monkeypatch.setattr(module.subprocess, "check_output",
                        lambda *args, **kwargs: "\0".join(counted + [""]).encode())
    totals = module.count(tmp_path)
    assert totals["deploy"] == expected
def test_long_line_ratchet_threshold_and_boundary(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_size", ROOT / "deploy/check-size.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "factory").mkdir()
    (tmp_path / "factory/lines.py").write_text(
        "# " + "x" * 138 + "\n"   # 140 characters, allowed
        "# " + "x" * 139 + "\n"   # 141 characters, counted
        "value = 1\n", encoding="utf-8")
    assert module.LONG_LINE_LIMIT == 140
    assert module.LONG_LINE_BASELINE == 344
    assert module.long_line_violations(tmp_path) == ["factory/lines.py:2"]
