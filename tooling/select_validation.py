"""Change-aware pytest and validator selector for LegalPDF Translate.

Maps modified git paths to the narrowest safe verification set, avoiding unnecessary
full-suite runs on isolated edits while escalating cleanly on shared core changes.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from typing import Any

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]

BROWSER_TESTS = [
    "tests/test_honorarios_mount.py",
    "tests/test_shadow_web_api.py",
    "tests/test_shadow_web_route_state.py",
    "tests/test_translation_browser_state.py",
]

TOOLING_SECURITY_TESTS = [
    "tests/test_legalpdf_backup.py",
    "tests/test_privacy_gate.py",
    "tests/test_select_validation.py",
    "tests/test_test_shards.py",
]

GMAIL_TESTS = [
    "tests/test_gmail_browser_service.py",
    "tests/test_gmail_review_state.py",
    "tests/test_gmail_intake.py",
    "tests/test_gmail_draft.py",
]

FULL_TRIGGER_FILES = frozenset({
    "pyproject.toml",
    "uv.lock",
    "requirements.txt",
    ".python-version",
    "src/legalpdf_translate/workflow.py",
    "src/legalpdf_translate/openai_client.py",
    "src/legalpdf_translate/docx_writer.py",
    "src/legalpdf_translate/ocr_engine.py",
    "src/legalpdf_translate/types.py",
    "src/legalpdf_translate/prompt_builder.py",
    "src/legalpdf_translate/joblog_db.py",
})


def _git_changed_paths(repo_root: Path) -> list[str]:
    paths: set[str] = set()
    status = subprocess.run(
        ["git", "status", "--porcelain=v1", "-uall"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if status.returncode == 0:
        for line in status.stdout.splitlines():
            if len(line) < 4:
                continue
            entry = line[3:].strip()
            if " -> " in entry:
                entry = entry.split(" -> ", 1)[1].strip()
            if entry:
                paths.add(entry.replace("\\", "/"))

    upstream = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    base_ref = upstream.stdout.strip() if upstream.returncode == 0 and upstream.stdout.strip() else "origin/main"
    diff = subprocess.run(
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if diff.returncode == 0:
        for line in diff.stdout.splitlines():
            cleaned = line.strip().replace("\\", "/")
            if cleaned:
                paths.add(cleaned)
    return sorted(paths)


def _is_doc_path(path: str) -> bool:
    posix = path.replace("\\", "/").lstrip("./")
    return (
        posix.endswith(".md")
        or posix in {"AGENTS.md", "APP_KNOWLEDGE.md"}
        or posix.startswith(("docs/", ".agents/"))
    )


def select_validation(
    changed_paths: list[str],
    *,
    repo_root: Path = DEFAULT_REPO_ROOT,
) -> dict[str, Any]:
    normalized = sorted({p.replace("\\", "/").lstrip("./") for p in changed_paths if p and p.strip()})
    if not normalized:
        return {
            "tier": "baseline",
            "reason": "No changed paths detected; running quick baseline browser sanity tier.",
            "changed_paths": [],
            "test_files": list(BROWSER_TESTS),
            "run_full": False,
            "run_compileall": True,
            "run_privacy_gate": True,
            "run_docs_validator": False,
            "run_hygiene_validator": True,
        }

    if all(_is_doc_path(p) or p == "docs/assistant/runtime/UNIFIED_COMPATIBILITY.json" for p in normalized):
        return {
            "tier": "docs_only",
            "reason": "Only documentation or compatibility metadata changed; skipping heavy pytest.",
            "changed_paths": normalized,
            "test_files": [],
            "run_full": False,
            "run_compileall": False,
            "run_privacy_gate": True,
            "run_docs_validator": True,
            "run_hygiene_validator": True,
        }

    run_docs = any(_is_doc_path(p) or p.endswith("UNIFIED_COMPATIBILITY.json") for p in normalized)
    selected_tests: list[str] = []
    run_full = False
    reasons: list[str] = []

    def _add(files: list[str]) -> None:
        for f in files:
            if (repo_root / f).is_file() and f not in selected_tests:
                selected_tests.append(f)

    for path in normalized:
        if path in FULL_TRIGGER_FILES:
            run_full = True
            reasons.append(f"Core module modified: {path}")
            continue
        if path.startswith("tests/") and path.endswith(".py"):
            _add([path])
            continue
        if path in {
            "tooling/legalpdf_backup.py",
            "tooling/privacy_gate.py",
            "tooling/select_validation.py",
            "scripts/scan_secrets.ps1",
            "scripts/validate_dev.ps1",
        }:
            _add(TOOLING_SECURITY_TESTS)
            continue
        if path.startswith("src/legalpdf_translate/shadow_web/") or path in {
            "src/legalpdf_translate/honorarios_mount.py",
            "src/legalpdf_translate/browser_app_service.py",
        }:
            _add(BROWSER_TESTS)
            continue
        if "gmail" in path.lower():
            _add(GMAIL_TESTS)
            continue
        if path == "src/legalpdf_translate/pricing.py":
            _add(["tests/test_pricing.py"])
            continue
        if _is_doc_path(path) or path.endswith(".json"):
            continue
        # Check direct matching test_<stem>.py
        if path.startswith("src/legalpdf_translate/") and path.endswith(".py"):
            stem = Path(path).stem
            candidate = f"tests/test_{stem}.py"
            if (repo_root / candidate).is_file():
                _add([candidate])
            else:
                run_full = True
                reasons.append(f"Unmapped Python module modified: {path}")

    tier = "full" if run_full else ("targeted" if selected_tests else "baseline")
    if not selected_tests and not run_full:
        _add(BROWSER_TESTS)
    return {
        "tier": tier,
        "reason": "; ".join(reasons) if reasons else f"Mapped {len(normalized)} changed path(s) to {len(selected_tests)} targeted test file(s).",
        "changed_paths": normalized,
        "test_files": selected_tests,
        "run_full": run_full,
        "run_compileall": True,
        "run_privacy_gate": True,
        "run_docs_validator": run_docs,
        "run_hygiene_validator": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Select change-aware validation targets for LegalPDF Translate")
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    parser.add_argument("--paths", nargs="*", default=None, help="Explicit changed paths instead of inspecting git")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    paths = _git_changed_paths(args.repo_root) if args.paths is None else list(args.paths)
    plan = select_validation(paths, repo_root=args.repo_root)
    if args.json:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
    else:
        print(f"tier={plan['tier']} tests={len(plan['test_files'])} docs={plan['run_docs_validator']}: {plan['reason']}")
        for test_file in plan["test_files"]:
            print(f"  - {test_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
