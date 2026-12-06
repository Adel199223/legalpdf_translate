"""Synthetic data-only regression tests for .agents/hooks/guard_command.py & hooks.json."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HOOK_PATH = _REPO_ROOT / ".agents" / "hooks" / "guard_command.py"
_HOOKS_JSON_PATH = _REPO_ROOT / ".agents" / "hooks.json"

_SPEC = importlib.util.spec_from_file_location("legalpdf_guard_command", _HOOK_PATH)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)


def _run_hook_stdin(raw_stdin: str) -> tuple[int, dict]:
    import sys

    proc = subprocess.run(
        [sys.executable, str(_HOOK_PATH)],
        input=raw_stdin,
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout.strip())


@pytest.mark.parametrize(
    "cmd",
    [
        'gmail readonly search "is:unread" --max 5',
        "gmail readonly drafts --json",
        "gmail readonly download-attachment m1 a1 ./out.pdf",
        'gmail mutate create-draft --to "user@example.com" --subject "S" --body "B"',
        "gmail --version",
        "gmail --help",
        "gmail mutate send --help",
        "pytest -q tests/test_cloud_ops.py",
        "git status --short",
    ],
)
def test_allowed_commands(cmd: str) -> None:
    res = guard.inspect_command(cmd)
    assert res["decision"] == "allow", f"{cmd} -> {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        'gmail mutate send --to "a@example.com" --subject "s" --body "b"',
        "gmail mutate send-draft r-123",
        'gmail mutate send-with-attachment --to "a@example.com" --subject "s" --body "b" --file x.pdf',
        'gmail mutate reply --message m-1 --body "ok"',
        "gmail mutate forward m-1 a@example.com",
        'gmail mutate react --message m-1 --emoji "👍"',
        'gmail mutate create-reaction --message m-1 --emoji "👍"',
        "gmail mutate trash m-1",
        "gmail mutate delete-draft r-1",
        "gmail mutate delete-label L1",
        "gmail mutate delete-reaction --id r-1",
        "gmail mutate unreact --id r-1",
        # Bare legacy alias forms
        'gmail send --to "a@example.com" --subject "s" --body "b"',
        "gmail create-reaction --message m-1",
        "gmail unreact --id r-1",
        # Wrapper / shell indirection bypasses
        'cmd /c "gmail mutate send --to a@b"',
        'cmd.exe /c gmail mutate trash m-1',
        'bash -c -- "gmail mutate send --to a@b"',
        'env -S "gmail mutate reply --message m-1 --body hi"',
        "exec gmail mutate delete-draft r-9",
        "echo m-1 | xargs -n 1 gmail mutate trash",
        'eval "gmail mutate forward m-1 a@b"',
        "& gmail mutate send --to a@b",
        "& { gmail mutate delete-draft r-1 }",
        'Invoke-Command -ScriptBlock { gmail mutate trash m-1 }',
        "gmail --unknown-flag val mutate send",
        "echo $(gmail mutate send --to a@b)",
        "echo `gmail mutate trash m-1`",
        'bash -ce "gmail mutate send --to a@b"',
        'powershell -Command "&" gmail mutate send --to a@b',
        # PowerShell UTF-16LE -EncodedCommand wrapping a prohibited send
        "powershell.exe -EncodedCommand "
        + base64.b64encode('gmail mutate send --to "a@b"'.encode("utf-16-le")).decode("ascii"),
    ],
)
def test_denied_gmail_commands_and_wrappers(cmd: str) -> None:
    res = guard.inspect_command(cmd)
    assert res["decision"] == "deny", f"{cmd} -> {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        "gmail mutate archive m-1",
        "gmail mutate update-draft r-1 --body updated",
        "gmail mutate batch-modify m-1 --add-labels L1",
        "gmail mutate thread-modify t-1 --add STARRED",
        "gmail mutate filter-apply f-1",
        "gmail mutate mark-read m-1",
        "gmail mutate brand-new-future-action m-1",
        "gmail unknown-top-action arg1",
        "gmail --unknown-flag foo mutate update-draft r-1",
        "powershell.exe -EncodedCommand NOT_VALID_BASE64!!!",
        'powershell -Command "iex (\'gmai\' + \'l mutate \' + $x)"',
    ],
)
def test_ask_gmail_and_ambiguous_commands(cmd: str) -> None:
    res = guard.inspect_command(cmd)
    assert res["decision"] == "ask", f"{cmd} -> {res}"


def test_ps_env_chain_linear_no_redos() -> None:
    adversarial = ("$env:X=1" * 4000) + " gmail mutate send"
    t0 = time.monotonic()
    res = guard.inspect_command(adversarial)
    elapsed = time.monotonic() - t0
    assert res["decision"] == "deny"
    assert elapsed < 0.5


def test_fail_closed_on_malformed_or_unknown_stdin() -> None:
    for raw in [
        "",
        "   ",
        "{not valid json",
        "[]",
        "{}",
        json.dumps({"toolCall": {"name": "run_command", "args": {}}}),
        json.dumps({"unexpectedRoot": {"CommandLine": "pytest"}}),
    ]:
        rc, out = _run_hook_stdin(raw)
        assert rc == 0, raw
        assert out["decision"] == "ask", f"{raw!r} -> {out}"

    # Non-run_command tool is allowed cleanly
    rc, out = _run_hook_stdin(json.dumps({"toolCall": {"name": "read_file", "args": {"Path": "README.md"}}}))
    assert rc == 0
    assert out["decision"] == "allow"

    # Standard Antigravity run_command payload works end-to-end
    rc, out = _run_hook_stdin(
        json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "gmail mutate send"}}})
    )
    assert rc == 0
    assert out["decision"] == "deny"


def test_hooks_json_cross_platform_command_runs_on_windows_worktree() -> None:
    cfg = json.loads(_HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    hook_cmd = cfg["legalpdf-gmail-send-guard"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "python3" in hook_cmd and "py -3" in hook_cmd and ".." in hook_cmd
    if os.name == "nt":
        agents_dir = _REPO_ROOT / ".agents"
        for cmd_line, expected in [
            ("pytest -q tests/test_cloud_ops.py", "allow"),
            ("gmail mutate send", "deny"),
        ]:
            proc = subprocess.run(
                ["cmd", "/c", hook_cmd],
                cwd=agents_dir,
                input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd_line}}}),
                text=True,
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert json.loads(proc.stdout.strip())["decision"] == expected
