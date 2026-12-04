from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tooling.select_validation import select_validation  # noqa: E402


def test_docs_only_skips_heavy_pytest() -> None:
    plan = select_validation(["AGENTS.md", "docs/assistant/VALIDATION.md"], repo_root=ROOT)
    assert plan["tier"] == "docs_only"
    assert plan["run_full"] is False
    assert plan["test_files"] == []
    assert plan["run_docs_validator"] is True


def test_compatibility_manifest_only_never_triggers_full_translate_suite() -> None:
    plan = select_validation(["docs/assistant/runtime/UNIFIED_COMPATIBILITY.json"], repo_root=ROOT)
    assert plan["tier"] == "docs_only"
    assert plan["run_full"] is False
    assert plan["test_files"] == []
    assert plan["run_docs_validator"] is True
    assert plan["run_privacy_gate"] is True


def test_shadow_web_and_backup_select_targeted_suites() -> None:
    plan = select_validation(
        ["src/legalpdf_translate/shadow_web/static/app.js", "tooling/legalpdf_backup.py"],
        repo_root=ROOT,
    )
    assert plan["tier"] == "targeted"
    assert plan["run_full"] is False
    assert "tests/test_honorarios_mount.py" in plan["test_files"]
    assert "tests/test_legalpdf_backup.py" in plan["test_files"]
    assert "tests/test_privacy_gate.py" in plan["test_files"]


def test_core_workflow_triggers_full_tier() -> None:
    plan = select_validation(["src/legalpdf_translate/workflow.py"], repo_root=ROOT)
    assert plan["tier"] == "full"
    assert plan["run_full"] is True
