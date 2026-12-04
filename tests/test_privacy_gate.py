from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tooling import privacy_gate as pg  # noqa: E402


def test_scan_text_lines_blocks_real_secrets_iban_nif_and_non_synthetic_nuipc() -> None:
    fake_google_key = "AIza" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789a"
    findings = pg.scan_text_lines(
        "tests/new_sample.py",
        "\n".join([
            f'KEY = "{fake_google_key}"',
            "IBAN = 'PT50" + "111122223333444455556'",
            "NIF: 199999996",
            "case = '123/26.0REALX'",
            "ok_case = '123/26.0TSTXX'",
        ]),
        strict_nuipc=True,
    )
    rules = {item["rule"] for item in findings}
    assert "google_api_key" in rules
    assert "pt_iban" in rules
    assert "pt_nif" in rules
    assert "real_nuipc_suffix_in_diff" in rules
    # Synthetic TSTXX line is not flagged.
    nuipc_hits = [item for item in findings if item["rule"] == "real_nuipc_suffix_in_diff"]
    assert len(nuipc_hits) == 1
    assert nuipc_hits[0]["line"] == 4


def test_repo_tracked_files_pass_privacy_gate() -> None:
    result = pg.run_privacy_gate(ROOT, outgoing=False)
    assert result["status"] == "ok", result["findings"]


def test_outgoing_commit_scan_catches_real_nuipc_in_new_diff(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True)
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "sample_test.py").write_text("CASE = '10/26.0TSTXX'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=tmp_path, check=True)

    (tests_dir / "sample_test.py").write_text("CASE = '10/26.0T8BJA'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "leak case"], cwd=tmp_path, check=True, capture_output=True)

    res = pg.run_privacy_gate(tmp_path, outgoing=True)
    assert res["status"] == "blocked"
    assert res["checked_commits"] == 1
    assert any(item["rule"] == "real_nuipc_suffix_in_diff" for item in res["findings"])
