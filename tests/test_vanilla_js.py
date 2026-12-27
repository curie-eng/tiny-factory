"""Vanilla frontend module-structure tests parsed from source text.

Execution of the JS helpers under Node stays in test_app_js.py, and the
Check workflow still runs node --check over every static module.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "web/static"

EXPECTED_EXPORTS = {
    "state": ["init", "h", "extLink", "repoLink", "baseBranch", "hideDiscardBar"],
    "inbox": ["renderInbox", "ticketRef", "trackerName"],
    "detail": ["applyWorkOpen", "selectThreadTab", "sendAnswer"],
    "admin": ["loadSettings", "renderAdmin", "clearSettingsErrors", "setAdminDirty"],
}


def exported_names(text):
    names = set(re.findall(r"export\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)", text))
    for group in re.findall(r"export\s*\{([^}]*)\}", text):
        for item in group.split(","):
            item = item.strip()
            if item:
                names.add(item.split(" as ")[-1].strip())
    return names


def test_app_js_is_split_into_native_es_modules():
    for module, expected in EXPECTED_EXPORTS.items():
        path = STATIC / f"{module}.js"
        assert path.is_file(), module
        names = exported_names(path.read_text(encoding="utf-8"))
        for key in expected:
            assert key in names, f"{module}.{key} is not exported"
