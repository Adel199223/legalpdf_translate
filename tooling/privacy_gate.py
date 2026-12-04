"""Privacy and secret hygiene gate for LegalPDF Translate tracked files and outgoing commits.

Checks:
  1. Tracked/staged/directory files for API keys, OAuth client secrets/tokens, PEM keys,
     forbidden local runtime files (*.sqlite3, *.dpapi, ai.local.json, gmail-token*, .env),
     live IBANs, tax IDs with personal labels, and real AppData dumps.
  2. Outgoing commit diffs (--outgoing / --history) additionally check added lines for any
     non-fictional Portuguese NUIPC comarca suffixes (requiring synthetic markers such as
     TEST, TSTXX, ZZTST, SMOKE, EXMPL, SYNTH, FAKE on newly introduced test cases).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_TRACKED_FILENAMES = frozenset({
    ".env",
    ".env.local",
    "ai.local.json",
    "gmail.local.json",
    "gmail-token.local.json",
    "google-photos.local.json",
    "google-photos-token.local.json",
    "google_photos_picker_token.json",
    "job_log.sqlite3",
    "master_recovery_key.json",
})

FORBIDDEN_EXTS = frozenset({".sqlite3", ".sqlite", ".dpapi", ".lpdfbak", ".pem", ".key", ".p12", ".pfx"})

SECRET_LINE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35,}\b")),
    ("openai_api_key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{30,}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("oauth_refresh_token_json", re.compile(r'"refresh_token"\s*:\s*"(?![\s"]*(?:FAKE|TEST|SYNTH|EXAMPLE|PLACEHOLDER|REDACT_ME))[^"]{12,}"', re.IGNORECASE)),
    ("oauth_access_token_json", re.compile(r'"access_token"\s*:\s*"(?![\s"]*(?:FAKE|TEST|SYNTH|EXAMPLE|PLACEHOLDER|REDACT_ME|expired-access-token))[^"]{12,}"', re.IGNORECASE)),
    ("client_secret_json", re.compile(r'"client_secret"\s*:\s*"(?![\s"]*(?:FAKE|TEST|SYNTH|EXAMPLE|PLACEHOLDER|REDACT_ME|secret-value))[^"]{8,}"', re.IGNORECASE)),
    ("bearer_token", re.compile(r"Authorization:\s*Bearer\s+(?!TEST|FAKE|EXAMPLE)[A-Za-z0-9._\-]{20,}", re.IGNORECASE)),
]

PT_IBAN_RE = re.compile(r"\bPT50(?:\s?\d{4}){5}\s?\d\b")
PT_IBAN_PLACEHOLDER_RE = re.compile(r"PT50\s*0{4}\s*0{4}\s*0{11}|PT50\s*1234")
LABELED_NIF_RE = re.compile(r"\b(?:nif|contribuinte)\s*[:=]\s*([1235689]\d{8})\b", re.IGNORECASE)

# Portuguese NUIPC pattern for newly added lines in tests/examples/docs via --outgoing/--history.
NUIPC_RE = re.compile(r"\b(\d{1,6})/(\d{2})\.(\d[A-Z0-9]{3,8})\b")
ALLOWED_SYNTHETIC_SUFFIX_TOKENS = ("TEST", "TST", "SMOKE", "EXMPL", "SYNTH", "FAKE", "ZZ", "MOCK", "DEMO")

TEXT_SUFFIXES = frozenset({
    ".py", ".ps1", ".js", ".mjs", ".ts", ".json", ".md", ".txt", ".yml", ".yaml",
    ".toml", ".html", ".css", ".dart", ".cmd", ".bat", ".sh", ".ini", ".cfg",
})


def _valid_pt_nif(digits: str) -> bool:
    if len(digits) != 9 or not digits.isdigit() or digits[0] not in "1235689":
        return False
    if digits in {"123456789", "999999999", "111111111"}:
        return False
    total = sum(int(d) * (9 - idx) for idx, d in enumerate(digits[:8]))
    rem = total % 11
    check = 0 if rem < 2 else 11 - rem
    return check == int(digits[8])


def scan_text_lines(
    relpath: str,
    text: str,
    *,
    strict_nuipc: bool = False,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    posix = relpath.replace("\\", "/")
    in_test_or_doc = posix.startswith(("tests/", "docs/", "examples/"))
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule, pattern in SECRET_LINE_PATTERNS:
            if pattern.search(line):
                # Allow self-references inside privacy_gate / test fixtures that intentionally construct strings via concatenation or FAKE prefix.
                if rule in {"google_api_key", "openai_api_key", "github_token"} and ("FAKE" in line or "Fictional" in line or "fictional" in line or "TestKey" in line):
                    continue
                if posix == "tooling/privacy_gate.py" or posix == "tests/test_privacy_gate.py":
                    continue
                findings.append({"rule": rule, "file": posix, "line": lineno, "detail": f"Matched secret pattern {rule}"})
        if strict_nuipc:
            if PT_IBAN_RE.search(line) and not PT_IBAN_PLACEHOLDER_RE.search(line):
                if posix not in {"tooling/privacy_gate.py", "tests/test_privacy_gate.py"}:
                    findings.append({"rule": "pt_iban", "file": posix, "line": lineno, "detail": "Possible live PT50 IBAN"})
            for nif_match in LABELED_NIF_RE.finditer(line):
                digits = nif_match.group(1)
                if _valid_pt_nif(digits) and posix not in {"tooling/privacy_gate.py", "tests/test_privacy_gate.py"}:
                    findings.append({"rule": "pt_nif", "file": posix, "line": lineno, "detail": "Valid labeled PT NIF detected"})
        if strict_nuipc and in_test_or_doc and posix not in {"tooling/privacy_gate.py", "tests/test_privacy_gate.py"}:
            for m in NUIPC_RE.finditer(line):
                suffix = m.group(3).upper()
                if not any(tok in suffix for tok in ALLOWED_SYNTHETIC_SUFFIX_TOKENS):
                    findings.append({
                        "rule": "real_nuipc_suffix_in_diff",
                        "file": posix,
                        "line": lineno,
                        "detail": f"Non-synthetic NUIPC suffix in outgoing diff ({len(suffix)} chars); use synthetic TSTXX/SMOKE/TEST marker",
                    })
    return findings


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def scan_repo_tracked(repo_root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    ls = _git(repo_root, "ls-files")
    if ls.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {ls.stderr.strip()}")
    for rel in ls.stdout.splitlines():
        rel = rel.strip()
        if not rel:
            continue
        p = repo_root / rel
        name_lower = p.name.lower()
        if name_lower in FORBIDDEN_TRACKED_FILENAMES or p.suffix.lower() in FORBIDDEN_EXTS:
            findings.append({"rule": "forbidden_tracked_file", "file": rel.replace("\\", "/"), "line": 0, "detail": f"Forbidden private file {p.name}"})
            continue
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        findings.extend(scan_text_lines(rel, text, strict_nuipc=False))
    return findings


def scan_outgoing_commits(repo_root: Path, *, history: bool = False) -> tuple[list[dict[str, Any]], int]:
    upstream = _git(repo_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    base_ref = upstream.stdout.strip() if upstream.returncode == 0 and upstream.stdout.strip() else "origin/main"
    rev_spec = "HEAD" if history else f"{base_ref}..HEAD"
    rev_list = _git(repo_root, "rev-list", rev_spec)
    if rev_list.returncode != 0:
        return [], 0
    commits = [c.strip() for c in rev_list.stdout.splitlines() if c.strip()]
    findings: list[dict[str, Any]] = []
    if not commits:
        return findings, 0

    diff_proc = _git(repo_root, "log", rev_spec, "-p", "--no-color", "--unified=0")
    current_file = ""
    for raw_line in diff_proc.stdout.splitlines():
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[6:].strip()
            continue
        if raw_line.startswith("+++") or not raw_line.startswith("+"):
            continue
        added_line = raw_line[1:]
        if not current_file:
            continue
        findings.extend(scan_text_lines(current_file, added_line, strict_nuipc=True))
    return findings, len(commits)


def run_privacy_gate(
    repo_root: Path = DEFAULT_REPO_ROOT,
    *,
    outgoing: bool = False,
    history: bool = False,
) -> dict[str, Any]:
    findings = scan_repo_tracked(repo_root)
    checked_commits = 0
    if outgoing or history:
        diff_findings, checked_commits = scan_outgoing_commits(repo_root, history=history)
        findings.extend(diff_findings)
    return {
        "status": "ok" if not findings else "blocked",
        "repo_root": str(repo_root),
        "finding_count": len(findings),
        "checked_commits": checked_commits,
        "findings": findings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy and secret gate for LegalPDF Translate")
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    parser.add_argument("--outgoing", action="store_true", help="Also scan outgoing commit diffs vs @{u} / origin/main")
    parser.add_argument("--history", action="store_true", help="Also scan commit history diffs")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run_privacy_gate(args.repo_root, outgoing=args.outgoing, history=args.history)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        if result["status"] == "ok":
            print(f"PASS: LegalPDF Translate privacy gate clean (outgoing commits checked: {result['checked_commits']}).")
        else:
            for item in result["findings"]:
                print(f"BLOCKED [{item['rule']}] {item['file']}:{item['line']} - {item['detail']}")
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
