from __future__ import annotations

from pathlib import Path
import json
import re
import subprocess

import fitz
import pytest
from docx import Document

import legalpdf_translate.word_automation as word_automation


class _FakePopen:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: str = "OK",
        stderr: str = "",
        pid: int = 4242,
        timeout_exc: subprocess.TimeoutExpired | None = None,
        trailing_outputs: list[tuple[str, str]] | None = None,
    ) -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.pid = pid
        self._timeout_exc = timeout_exc
        self._trailing_outputs = list(trailing_outputs or [])
        self._communicate_calls = 0
        self._running = True
        self.kill_calls = 0

    def communicate(self, timeout: float | None = None):
        self._communicate_calls += 1
        if self._timeout_exc is not None and self._communicate_calls == 1:
            raise self._timeout_exc
        self._running = False
        if self._communicate_calls > 1 and self._trailing_outputs:
            return self._trailing_outputs.pop(0)
        return (self._stdout, self._stderr)

    def poll(self):
        return None if self._running else self.returncode

    def kill(self) -> None:
        self.kill_calls += 1
        self._running = False
        self.returncode = -9


def _write_docx(path: Path) -> None:
    document = Document()
    document.add_paragraph("Synthetic requerimento de honorários.")
    document.save(path)


def _write_pdf(path: Path, text: str = "Synthetic honorarios PDF") -> None:
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), text)
        document.save(path)


def _script_path(script: str, variable: str) -> Path | None:
    match = re.search(rf"^\${variable} = '(.*)'$", script, re.MULTILINE)
    return Path(match.group(1).replace("''", "'")) if match else None


def _record_pdf_helper(
    monkeypatch,
    *,
    state_overrides: dict | None = None,
    create_pdf: bool = True,
    process: _FakePopen | None = None,
) -> list[dict]:
    """Model the -File helper protocol without launching PowerShell or Word."""
    calls: list[dict] = []
    process = process or _FakePopen()

    def _launch(command, **kwargs):
        assert "-File" in command
        assert "-Command" not in command
        script_file = Path(command[command.index("-File") + 1])
        assert script_file.read_bytes().startswith(b"\xef\xbb\xbf")
        script = script_file.read_text(encoding="utf-8-sig")
        state_path = _script_path(script, "statePath")
        assert state_path is not None
        state = {
            "status": "succeeded",
            "phase": "complete",
            "cleanup_status": "confirmed",
            "helper_pid": process.pid,
            "helper_start_ticks": "123",
            "ownership": "proven",
        }
        state.update(state_overrides or {})
        state_path.write_text(json.dumps(state), encoding="utf-8")
        source = _script_path(script, "target")
        target = _script_path(script, "pdfPath")
        if target is not None and create_pdf:
            _write_pdf(target)
        calls.append({"command": command, "kwargs": kwargs, "source": source, "target": target})
        return process

    monkeypatch.setattr(word_automation.subprocess, "Popen", _launch)
    return calls


def test_build_open_powershell_command_uses_exact_resolved_path(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "arabic doc's.docx"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    monkeypatch.setattr(
        word_automation,
        "_resolve_winword_path",
        lambda: r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
    )

    command = word_automation._build_powershell_command(docx_path, align_right_and_save=False)

    assert command is not None
    assert "-Sta" in command
    script = command[-1]
    assert str(docx_path.resolve()).replace("'", "''") in script
    assert "$dq = [string][char]34" in script
    assert "Replace(([char]34)" not in script
    assert "Start-Process -FilePath $winwordExe -ArgumentList @('/w'" in script
    assert "FindWordWindow" in script
    assert "SnapshotWordWindows" in script
    assert "if (excluded.Contains(hwnd)) return true;" in script
    assert "FindWordWindow($targetStem, $targetName, [bool]$targetHasZoneId, $existingHwnds)" in script
    assert "UIAutomationClient" in script
    assert "PeekMessage" in script
    assert "LockSetForegroundWindow" in script
    assert "IsWindow" in script
    assert "SetActiveWindow" in script
    assert ":Zone.Identifier" in script
    assert "SetFocus" in script
    assert "for ($attempt = 0; $attempt -lt 6; $attempt++)" in script
    assert "SetForegroundWindow" in script
    assert "SwitchToThisWindow" in script
    assert "SetWindowPos" in script
    assert "AddSeconds(22.0)" in script
    assert "New-Object -ComObject Word.Application" not in script
    assert "ParagraphFormat.Alignment = 2" not in script


def test_open_word_powershell_script_compiles_csharp_helper_in_ps51(tmp_path: Path) -> None:
    if not word_automation._is_windows_host():
        pytest.skip("Windows-only PowerShell 5.1 C# compilation verification.")
    powershell = word_automation._resolve_powershell_path()
    if powershell is None:
        pytest.skip("powershell.exe is unavailable.")

    docx_path = tmp_path / "arabic doc's (test).docx"
    docx_path.write_bytes(b"docx")
    script = word_automation._build_word_open_powershell_script(docx_path)
    match = re.search(r"Add-Type -TypeDefinition @'\r?\n(.*?)\r?\n'@", script, re.DOTALL)
    assert match is not None
    cs_path = tmp_path / "window_helper.cs"
    cs_path.write_text(match.group(1), encoding="utf-8")

    ps_compile = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "Add-Type -AssemblyName UIAutomationClient",
            f"Add-Type -Path '{word_automation._quote_powershell_single(str(cs_path))}'",
            "$null = [LegalPdfWordFocus.WindowHelper]::IsWindow([IntPtr]::Zero)",
            "Write-Output 'COMPILED'",
        ]
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", ps_compile],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert completed.stdout.strip() == "COMPILED"


def test_open_word_powershell_script_parses_and_quotes_cleanly_in_powershell(tmp_path: Path) -> None:
    if not word_automation._is_windows_host():
        pytest.skip("Windows-only PowerShell 5.1 syntax verification.")
    powershell = word_automation._resolve_powershell_path()
    if powershell is None:
        pytest.skip("powershell.exe is unavailable.")

    docx_path = tmp_path / "arabic doc's (test).docx"
    docx_path.write_bytes(b"docx")
    script = word_automation._build_word_open_powershell_script(docx_path)
    ps1_path = tmp_path / "open_word_syntax_check.ps1"
    ps1_path.write_text(script, encoding="utf-8-sig")

    resolved = str(docx_path.resolve())
    ps_check = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            f"$scriptFile = '{word_automation._quote_powershell_single(str(ps1_path))}'",
            "$tokens = $null",
            "$errors = $null",
            "$ast = [System.Management.Automation.Language.Parser]::ParseFile($scriptFile, [ref]$tokens, [ref]$errors)",
            "if ($null -eq $ast -or $errors.Count -gt 0) {",
            "    $errors | ForEach-Object { Write-Error $_.Message }",
            "    exit 1",
            "}",
            f"$target = '{word_automation._quote_powershell_single(resolved)}'",
            "$dq = [string][char]34",
            "$quotedArg = $dq + $target.Replace($dq, ('\\' + $dq)) + $dq",
            "Write-Output $quotedArg",
        ]
    )
    completed = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", ps_check],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert completed.stdout.strip() == f'"{resolved}"'


def test_open_docx_in_word_tracks_foreground_background_and_not_visible_states(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "arabic.docx"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )

    monkeypatch.setattr(
        word_automation.subprocess,
        "Popen",
        lambda *args, **kwargs: _FakePopen(
            returncode=0,
            stdout=(
                "LEGALPDF_WORD_HELPER_OWNER:app_owned\n"
                "LEGALPDF_WORD_HELPER_PID:4242\n"
                "LEGALPDF_WORD_WINDOW_FOUND:true\n"
                "LEGALPDF_WORD_FOREGROUND:false\n"
                "LEGALPDF_WORD_ACTIVATION_STATE:opened_background\n"
                "LEGALPDF_WORD_PHASE:complete\n"
                "OK\n"
            ),
            stderr="",
        ),
    )
    bg_result = word_automation.open_docx_in_word(docx_path)
    assert bg_result.ok is True
    assert bg_result.window_found is True
    assert bg_result.foreground_verified is False
    assert bg_result.activation_state == "opened_background"
    assert "background" in bg_result.message.lower()

    monkeypatch.setattr(
        word_automation.subprocess,
        "Popen",
        lambda *args, **kwargs: _FakePopen(
            returncode=2,
            stdout=(
                "LEGALPDF_WORD_WINDOW_FOUND:false\n"
                "LEGALPDF_WORD_FOREGROUND:false\n"
                "LEGALPDF_WORD_ACTIVATION_STATE:not_visible\n"
                "LEGALPDF_WORD_PHASE:window_not_visible\n"
            ),
            stderr="Microsoft Word did not display a visible window for arabic.docx.",
        ),
    )
    hidden_result = word_automation.open_docx_in_word(docx_path)
    assert hidden_result.ok is False
    assert hidden_result.failure_code == "window_not_visible"
    assert hidden_result.window_found is False
    assert hidden_result.foreground_verified is False
    assert hidden_result.activation_state == "not_visible"


def test_build_align_save_powershell_command_sets_alignment_and_save(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "arabic.docx"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )

    command = word_automation._build_powershell_command(docx_path, align_right_and_save=True)

    assert command is not None
    assert "-Sta" in command
    script = command[-1]
    assert "$doc.Range().ParagraphFormat.Alignment = 2" in script
    assert "$doc.Save()" in script


def test_build_pdf_export_powershell_script_uses_docx_and_pdf_paths(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "honorarios doc's.docx"
    pdf_path = tmp_path / "honorarios out.pdf"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    monkeypatch.setattr(
        word_automation,
        "_resolve_winword_path",
        lambda: r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
    )

    script = word_automation._build_pdf_export_powershell_script(docx_path, pdf_path)
    assert str(docx_path.resolve()).replace("'", "''") in script
    assert str(pdf_path.resolve()).replace("'", "''") in script
    assert "$doc.ExportAsFixedFormat(" in script
    assert "$pdfPath, 17, $false" in script
    assert "$doc.Close(0)" in script
    assert "$word.Quit(0)" in script
    assert "Invoke-Com 'export_pdf'" in script
    assert "LEGALPDF_WORD_HELPER_PID:" in script
    assert "GetActiveObject" not in script
    assert "New-Object -ComObject" not in script
    assert "Start-Process" not in script
    assert "$word.Hwnd" not in script
    assert "$bootstrapWindow.Hwnd" in script
    assert "AccessibleObjectFromWindow" in script
    assert '[LegalPdfWord.DirectProcess]::StartHidden($wordExecutable)' in script
    assert 'new StringBuilder("\\\"" + executable + "\\\" /w")' in script
    assert r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE" in script
    assert "Assert-StartedProcess 'cleanup_quit_identity'" in script
    assert "Invoke-Com 'close_bootstrap_document'" not in script
    assert script.index("Assert-StartedProcess 'cleanup_quit_identity'") < script.index("Invoke-Com 'quit_word'")
    assert script.index("Assert-BootstrapUnchanged 'cleanup_bootstrap'") < script.index("Invoke-Com 'quit_word'")
    assert "if ($remainingCount -ne 1) { Fail-Safe 'cleanup_ambiguous' }" in script
    assert "Assert-StagedDocument 'cleanup_document_identity'" in script
    assert "$doc.Activate" not in script


def test_build_pdf_preflight_powershell_script_requires_owned_instance(monkeypatch) -> None:
    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    monkeypatch.setattr(
        word_automation,
        "_resolve_winword_path",
        lambda: r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
    )

    script = word_automation._build_pdf_preflight_powershell_script()
    assert "$mode = 'preflight'" in script
    assert "New-Object -ComObject" not in script
    assert "[LegalPdfWord.DirectProcess]::StartHidden($wordExecutable)" in script
    assert "CreateProcessW(executable, command" in script
    assert "startup.dwFlags = 0x00000001" in script
    assert "startup.wShowWindow = 0" in script
    assert "UseShellExecute" not in script
    assert r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE" in script
    assert "AccessibleObjectFromWindow" in script
    assert "$bootstrapWindow.Hwnd" in script
    assert "$word.Hwnd" not in script
    assert "$word.Quit(0)" in script
    assert "Set-Phase 'launch_word'" in script
    assert "GetActiveObject" not in script
    assert "$state.ownership -eq 'proven'" in script
    assert "Assert-StartedProcess 'cleanup_quit_identity'" in script


def test_open_docx_in_word_reports_subprocess_failure(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "arabic.docx"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    monkeypatch.setattr(
        word_automation.subprocess,
        "Popen",
        lambda *args, **kwargs: _FakePopen(returncode=1, stdout="", stderr="boom"),
    )

    result = word_automation.open_docx_in_word(docx_path)

    assert result.ok is False
    assert result.action == "open"
    assert result.message == "boom"
    assert result.command[0].endswith("powershell.exe")


def test_align_right_and_save_docx_in_word_reports_success(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "arabic.docx"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    monkeypatch.setattr(
        word_automation.subprocess,
        "Popen",
        lambda *args, **kwargs: _FakePopen(returncode=0, stdout="OK", stderr=""),
    )

    result = word_automation.align_right_and_save_docx_in_word(docx_path)

    assert result.ok is True
    assert result.action == "align_right_and_save"
    assert result.message == "Word document aligned right and saved."


def test_export_docx_to_pdf_in_word_reports_success(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "honorarios.docx"
    pdf_path = tmp_path / "honorarios.pdf"
    _write_docx(docx_path)
    source_bytes = docx_path.read_bytes()

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    calls = _record_pdf_helper(monkeypatch)

    result = word_automation.export_docx_to_pdf_in_word(docx_path, pdf_path)

    assert result.ok is True
    assert result.action == "export_pdf"
    assert result.message == "Word document exported to PDF."
    assert result.command[0].endswith("powershell.exe")
    assert result.cleanup_succeeded is True
    assert len(calls) == 1
    assert "-Sta" in calls[0]["command"]
    assert calls[0]["source"] != docx_path
    assert calls[0]["target"] != pdf_path
    assert calls[0]["kwargs"]["stdout"] == subprocess.DEVNULL
    assert calls[0]["kwargs"]["stderr"] == subprocess.PIPE
    assert result.stdout == result.stderr == ""
    with fitz.open(pdf_path) as document:
        assert document.page_count == 1
        assert "Synthetic honorarios PDF" in document[0].get_text()
    assert docx_path.read_bytes() == source_bytes


def test_probe_word_pdf_export_support_classifies_com_launch_failure(monkeypatch) -> None:
    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    _record_pdf_helper(
        monkeypatch,
        state_overrides={"status": "failed", "phase": "launch_word", "primary_hresult": "0x80080005",
                         "failure_code": "com_launch_failed", "cleanup_status": "ambiguous"},
        process=_FakePopen(returncode=1),
    )

    result = word_automation.probe_word_pdf_export_support()

    assert result.ok is False
    assert result.action == "pdf_preflight"
    assert result.failure_code == "com_launch_failed"
    assert result.message == "Microsoft Word could not be started for PDF export."
    assert "0x80080005" in result.details
    assert "Failure code: com_launch_failed" in result.details


def test_probe_word_pdf_export_support_does_not_expose_raw_powershell_com_failure(monkeypatch) -> None:
    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    _record_pdf_helper(
        monkeypatch,
        state_overrides={"status": "failed", "phase": "launch_word", "primary_hresult": "0x80080005",
                         "failure_code": "com_launch_failed", "cleanup_status": "ambiguous"},
        process=_FakePopen(
            returncode=1,
            stdout="synthetic-private-document-content",
            stderr=(
                "New-Object : Retrieving the COM class factory for component with CLSID "
                "{000209FF-0000-0000-C000-000000000046} failed due to the following error: "
                "80080005 Server execution failed (Exception from HRESULT: 0x80080005 "
                "(CO_E_SERVER_EXEC_FAILURE)).\n"
                "    + CategoryInfo          : ResourceUnavailable: (:) [New-Object], COMException\n"
                "    + FullyQualifiedErrorId : NoCOMClassIdentified,Microsoft.PowerShell.Commands.NewObjectCommand"
                "\nC:\\private-synthetic-document.docx"
            ),
        ),
    )

    result = word_automation.probe_word_pdf_export_support()

    assert result.ok is False
    assert result.failure_code == "com_launch_failed"
    assert result.message == "Microsoft Word could not be started for PDF export."
    assert "0x80080005" in result.details
    assert "private-synthetic" not in str(result)
    assert "synthetic-private" not in str(result)
    assert "New-Object" not in result.details
    assert result.stdout == result.stderr == ""


def test_probe_word_pdf_export_support_classifies_timeout(monkeypatch) -> None:
    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    timeout = subprocess.TimeoutExpired(
        cmd=["powershell.exe"],
        timeout=8,
        output=f"{word_automation._WORD_HELPER_PID_PREFIX}3131\n{word_automation._WORD_PHASE_PREFIX}launch_word",
        stderr="Word.Application launch timed out",
    )
    process = _FakePopen(timeout_exc=timeout, pid=3131)
    calls = _record_pdf_helper(
        monkeypatch,
        state_overrides={"status": "running", "phase": "launch_word", "cleanup_status": "not_started"},
        process=process,
    )
    monkeypatch.setattr(
        word_automation,
        "_terminate_windows_process_tree",
        lambda pid: pytest.fail("PDF timeout must not kill a process tree"),
    )
    monkeypatch.setattr("legalpdf_translate.word_pdf_control._identity_gone", lambda *args: False)
    # Simulate unresolved Word activation independently of this host's current
    # processes. A Word-free machine legitimately permits a later safe retry.
    monkeypatch.setattr("legalpdf_translate.word_pdf_control._no_word_processes", lambda: False)

    result = word_automation.probe_word_pdf_export_support()

    assert result.ok is False
    assert result.failure_code == "timeout"
    assert result.message == "Word PDF export timed out."
    assert result.failure_phase == "launch_word"
    assert result.helper_pid == 3131
    assert result.cleanup_attempted is True
    assert result.cleanup_succeeded is False
    assert process.kill_calls == 1
    assert "Cleanup attempted: yes" in result.details
    assert "Owned helper stopped: yes" in result.details
    assert "Word.Application launch timed out" not in result.details
    retry = word_automation.probe_word_pdf_export_support()
    assert retry.ok is False
    assert retry.failure_code == "cleanup_unconfirmed"
    assert len(calls) == 1


def test_export_docx_to_pdf_in_word_reports_missing_output_file_as_export_failure(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "honorarios.docx"
    pdf_path = tmp_path / "honorarios.pdf"
    _write_docx(docx_path)

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(
        word_automation,
        "_resolve_powershell_path",
        lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    _record_pdf_helper(monkeypatch, create_pdf=False)

    result = word_automation.export_docx_to_pdf_in_word(docx_path, pdf_path)

    assert result.ok is False
    assert result.failure_code == "verification_failed"
    assert result.failure_phase == "verify_artifacts"
    assert "original DOCX and any previous PDF were preserved" in result.details
    assert not pdf_path.exists()


@pytest.mark.parametrize("fresh_pdf_written", [False, True])
def test_failed_pdf_export_preserves_previous_output_and_invalidates_readiness(
    tmp_path: Path, monkeypatch, fresh_pdf_written: bool,
) -> None:
    docx_path = tmp_path / "honorários d'Água.docx"
    pdf_path = docx_path.with_suffix(".pdf")
    _write_docx(docx_path)
    _write_pdf(pdf_path, "Previous reviewed PDF")
    original_docx = docx_path.read_bytes()
    original_pdf = pdf_path.read_bytes()
    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(word_automation, "_resolve_powershell_path", lambda: "powershell.exe")
    calls = _record_pdf_helper(
        monkeypatch,
        create_pdf=fresh_pdf_written,
        state_overrides={"cleanup_status": "ambiguous"} if fresh_pdf_written else None,
    )
    word_automation._WORD_READINESS_CACHE["synthetic-cached-ready"] = (0, {"ok": True})

    result = word_automation.export_docx_to_pdf_in_word(docx_path, pdf_path)

    assert result.ok is False
    assert result.failure_code == ("cleanup_unconfirmed" if fresh_pdf_written else "verification_failed")
    assert len(calls) == 1
    assert docx_path.read_bytes() == original_docx
    assert pdf_path.read_bytes() == original_pdf
    assert "synthetic-cached-ready" not in word_automation._WORD_READINESS_CACHE


def test_open_docx_in_word_is_unsupported_off_windows(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "arabic.docx"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: False)

    result = word_automation.open_docx_in_word(docx_path)

    assert result.ok is False
    assert result.message == "Word automation is available only on Windows."


def test_export_docx_to_pdf_in_word_is_unsupported_off_windows(tmp_path: Path, monkeypatch) -> None:
    docx_path = tmp_path / "honorarios.docx"
    pdf_path = tmp_path / "honorarios.pdf"
    docx_path.write_bytes(b"docx")

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: False)

    result = word_automation.export_docx_to_pdf_in_word(docx_path, pdf_path)

    assert result.ok is False
    assert result.action == "export_pdf"
    assert result.message == "Word automation is available only on Windows."


def test_run_word_pdf_export_canary_verifies_pdf_pages_and_expected_text(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        word_automation,
        "export_docx_to_pdf_in_word",
        lambda docx_path, pdf_path, **kwargs: (
            _write_pdf(pdf_path, "Word PDF export canary"),
            word_automation.WordAutomationResult(ok=True, action="export_pdf", message="ok", elapsed_ms=25, helper_pid=8181),
        )[1],
    )

    result = word_automation.run_word_pdf_export_canary(temp_root=tmp_path)

    assert result.ok is True
    assert result.action == "pdf_export_canary"
    assert result.message == "Word PDF export canary passed."
    assert result.helper_pid == 8181
    assert "PDF pages and expected canary text verified" in result.details


@pytest.mark.parametrize("header_only", [False, True])
def test_run_word_pdf_export_canary_rejects_missing_evidence(tmp_path: Path, monkeypatch, header_only: bool) -> None:
    def _fake_export(docx_path: Path, pdf_path: Path, **kwargs):
        if header_only:
            pdf_path.write_bytes(b"%PDF-1.7\n")
        else:
            _write_pdf(pdf_path, "Unrelated document without canary text")
        return word_automation.WordAutomationResult(ok=True, action="export_pdf", message="ok")

    monkeypatch.setattr(word_automation, "export_docx_to_pdf_in_word", _fake_export)

    result = word_automation.run_word_pdf_export_canary(temp_root=tmp_path)

    assert result.ok is False
    assert result.action == "pdf_export_canary"
    assert result.failure_code == "verification_failed"
    assert result.failure_phase == "verify_pdf_content"


def test_successful_export_canary_preserves_confirmed_cleanup_metadata(tmp_path: Path, monkeypatch) -> None:
    def _fake_export(docx_path: Path, pdf_path: Path, **kwargs):
        _write_pdf(pdf_path, "Word PDF export canary")
        return word_automation.WordAutomationResult(
            ok=True,
            action="export_pdf",
            message="Word document exported to PDF.",
            details="Phase: complete\nWord cleanup: confirmed",
            elapsed_ms=25,
            helper_pid=8181,
            cleanup_attempted=True,
            cleanup_succeeded=True,
            cleanup_details="Owned Word instance exit confirmed.",
        )

    monkeypatch.setattr(word_automation, "export_docx_to_pdf_in_word", _fake_export)
    result = word_automation.run_word_pdf_export_canary(temp_root=tmp_path)

    assert result.ok is True
    assert result.action == "pdf_export_canary"
    assert result.cleanup_attempted is True
    assert result.cleanup_succeeded is True
    assert result.cleanup_details == "Owned Word instance exit confirmed."
    assert "Word cleanup: confirmed" in result.details
    assert "PDF pages and expected canary text verified." in result.details
    serialized = word_automation.serialize_word_automation_result(result)
    assert serialized["cleanup_attempted"] is True
    assert serialized["cleanup_succeeded"] is True
    assert serialized["cleanup_details"] == result.cleanup_details


def test_run_word_pdf_export_canary_tolerates_cleanup_retry(tmp_path: Path, monkeypatch) -> None:
    cleanup_calls = {"count": 0}

    def _fake_export(docx_path: Path, pdf_path: Path, **kwargs):
        _write_pdf(pdf_path, "Word PDF export canary")
        return word_automation.WordAutomationResult(
            ok=True,
            action="export_pdf",
            message="ok",
            elapsed_ms=12,
        )

    def _fake_rmtree(_path: Path) -> None:
        cleanup_calls["count"] += 1
        if cleanup_calls["count"] == 1:
            raise PermissionError("locked")

    monkeypatch.setattr(word_automation, "export_docx_to_pdf_in_word", _fake_export)
    monkeypatch.setattr(word_automation.shutil, "rmtree", _fake_rmtree)
    monkeypatch.setattr(word_automation.time, "sleep", lambda _seconds: None)

    result = word_automation.run_word_pdf_export_canary(temp_root=tmp_path)

    assert result.ok is True
    assert cleanup_calls["count"] == 2


def test_assess_word_pdf_export_readiness_reports_launch_vs_canary(monkeypatch) -> None:
    calls = {"launch": 0, "canary": 0}
    monkeypatch.setattr(
        word_automation,
        "probe_word_pdf_export_support",
        lambda **kwargs: calls.__setitem__("launch", calls["launch"] + 1)
        or word_automation.WordAutomationResult(ok=True, action="pdf_preflight", message="Launch ready"),
    )
    monkeypatch.setattr(
        word_automation,
        "run_word_pdf_export_canary",
        lambda **kwargs: calls.__setitem__("canary", calls["canary"] + 1)
        or word_automation.WordAutomationResult(ok=False, action="pdf_export_canary", message="Export timed out", failure_code="timeout", failure_phase="export_pdf"),
    )

    payload = word_automation.assess_word_pdf_export_readiness(cache_scope="test-scope", force_refresh=True)

    assert payload["ok"] is False
    assert payload["finalization_ready"] is False
    assert payload["launch_preflight"]["ok"] is True
    assert payload["export_canary"]["ok"] is False
    assert payload["failure_code"] == "timeout"
    assert payload["failure_phase"] == "export_pdf"
    assert calls == {"launch": 1, "canary": 1}


@pytest.mark.parametrize("timeout_override", [None, 25.0])
def test_probe_word_pdf_export_support_allows_bounded_slow_startup(monkeypatch, timeout_override) -> None:
    observed_timeouts = []

    class SlowStartupProcess(_FakePopen):
        def communicate(self, timeout=None):
            observed_timeouts.append(timeout)
            # Model a 20-second startup without sleeping or launching Word.
            if self.kill_calls == 0 and timeout < 20.0:
                raise subprocess.TimeoutExpired(cmd=["synthetic-word-helper"], timeout=timeout)
            return super().communicate(timeout=timeout)

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(word_automation, "_resolve_powershell_path", lambda: "synthetic-powershell.exe")
    monkeypatch.setattr(word_automation.time, "perf_counter", lambda: 100.0)
    process = SlowStartupProcess()
    calls = _record_pdf_helper(monkeypatch, process=process)

    kwargs = {} if timeout_override is None else {"timeout_seconds": timeout_override}
    result = word_automation.probe_word_pdf_export_support(**kwargs)

    assert result.ok is True
    assert result.cleanup_succeeded is True
    assert observed_timeouts == [45.0 if timeout_override is None else timeout_override]
    assert process.kill_calls == 0
    assert len(calls) == 1


@pytest.mark.parametrize("required_seconds", [20.0, 46.0])
def test_readiness_keeps_slow_startup_bounded_and_skips_canary_on_failure(monkeypatch, required_seconds) -> None:
    calls = []

    def launch(*, timeout_seconds):
        calls.append(("launch", timeout_seconds))
        ready = timeout_seconds >= required_seconds
        return word_automation.WordAutomationResult(
            ok=ready,
            action="pdf_preflight",
            message="Synthetic startup completed" if ready else "Synthetic startup deadline expired",
            failure_code="" if ready else "timeout",
            cleanup_attempted=True,
            cleanup_succeeded=ready,
        )

    def canary(*, timeout_seconds, temp_root):
        calls.append(("canary", timeout_seconds))
        return word_automation.WordAutomationResult(
            ok=True, action="pdf_export_canary", message="Synthetic canary passed",
            cleanup_attempted=True, cleanup_succeeded=True,
        )

    monkeypatch.setattr(word_automation, "probe_word_pdf_export_support", launch)
    monkeypatch.setattr(word_automation, "run_word_pdf_export_canary", canary)
    payload = word_automation.assess_word_pdf_export_readiness(
        cache_scope=f"bounded-slow-startup-{required_seconds}", force_refresh=True,
    )

    assert payload["finalization_ready"] is (required_seconds <= 45.0)
    assert payload["launch_preflight"]["cleanup_succeeded"] is (required_seconds <= 45.0)
    assert calls == ([("launch", 45.0), ("canary", 45.0)] if required_seconds <= 45.0 else [("launch", 45.0)])
    if required_seconds > 45.0:
        assert payload["failure_code"] == "timeout"
        assert payload["export_canary"]["ok"] is False
        assert payload["export_canary"]["cleanup_succeeded"] is False


def test_assess_word_pdf_export_readiness_uses_cache(monkeypatch) -> None:
    calls = {"launch": 0, "canary": 0}
    monkeypatch.setattr(
        word_automation,
        "probe_word_pdf_export_support",
        lambda **kwargs: calls.__setitem__("launch", calls["launch"] + 1)
        or word_automation.WordAutomationResult(ok=True, action="pdf_preflight", message="Launch ready"),
    )
    monkeypatch.setattr(
        word_automation,
        "run_word_pdf_export_canary",
        lambda **kwargs: calls.__setitem__("canary", calls["canary"] + 1)
        or word_automation.WordAutomationResult(ok=True, action="pdf_export_canary", message="Canary ready"),
    )

    first = word_automation.assess_word_pdf_export_readiness(cache_scope="cache-scope", force_refresh=True)
    second = word_automation.assess_word_pdf_export_readiness(cache_scope="cache-scope")

    assert first["finalization_ready"] is True
    assert second["used_cache"] is True
    assert calls == {"launch": 1, "canary": 1}


def test_clear_word_pdf_export_readiness_cache_supports_prefix_invalidation() -> None:
    word_automation.clear_word_pdf_export_readiness_cache()
    word_automation._WORD_READINESS_CACHE.update(  # noqa: SLF001
        {
            "provider_state::a": (1.0, {"ok": True}),
            "gmail_batch_finalization::a::session": (1.0, {"ok": True}),
            "provider_state::b": (1.0, {"ok": False}),
        }
    )

    removed = word_automation.clear_word_pdf_export_readiness_cache(scope_prefix="provider_state::a")

    assert removed == 1
    assert "provider_state::a" not in word_automation._WORD_READINESS_CACHE  # noqa: SLF001
    assert "gmail_batch_finalization::a::session" in word_automation._WORD_READINESS_CACHE  # noqa: SLF001
    assert "provider_state::b" in word_automation._WORD_READINESS_CACHE  # noqa: SLF001

    word_automation.clear_word_pdf_export_readiness_cache()


def test_assess_word_pdf_export_readiness_coalesces_concurrent_calls(monkeypatch) -> None:
    import threading
    import time

    word_automation.clear_word_pdf_export_readiness_cache()
    calls = {"launch": 0, "canary": 0}

    def _slow_launch(**_kwargs):
        calls["launch"] += 1
        time.sleep(0.1)
        return word_automation.WordAutomationResult(ok=True, action="pdf_preflight", message="Launch ready")

    def _slow_canary(**_kwargs):
        calls["canary"] += 1
        time.sleep(0.05)
        return word_automation.WordAutomationResult(ok=True, action="pdf_export_canary", message="Canary ready")

    monkeypatch.setattr(word_automation, "probe_word_pdf_export_support", _slow_launch)
    monkeypatch.setattr(word_automation, "run_word_pdf_export_canary", _slow_canary)

    results: list[dict[str, object]] = []
    errors: list[BaseException] = []

    def _worker():
        try:
            results.append(word_automation.assess_word_pdf_export_readiness(cache_scope="concurrent-scope"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    assert len(results) == 2
    assert calls == {"launch": 1, "canary": 1}
    assert any(r["used_cache"] is False for r in results)
    assert any(r["used_cache"] is True for r in results)
    word_automation.clear_word_pdf_export_readiness_cache()


def test_save_browser_settings_preserves_word_cache_on_non_word_changes(tmp_path: Path, monkeypatch) -> None:
    from legalpdf_translate import power_tools_service

    settings_file = tmp_path / "shadow" / "settings.json"
    cleared: list[str] = []
    monkeypatch.setattr(
        power_tools_service,
        "_clear_word_pdf_export_cache_for_settings",
        lambda *, settings_path: cleared.append(str(settings_path)) or 1,
    )
    monkeypatch.setattr(power_tools_service, "build_browser_provider_state", lambda **_kwargs: {})

    power_tools_service.save_browser_settings(
        settings_path=settings_file,
        values={"default_lang": "AR", "default_effort": "high", "default_effort_policy": "adaptive"},
    )
    assert cleared == []

    power_tools_service.save_browser_settings(
        settings_path=settings_file,
        values={"default_lang": "AR", "gmail_gog_path": r"C:\tools\gog.exe"},
    )
    assert len(cleared) == 1


def test_word_pdf_readiness_peek_and_checking_payload(monkeypatch) -> None:
    scope = "test-peek-checking-scope"
    word_automation.clear_word_pdf_export_readiness_cache()
    assert word_automation.peek_word_pdf_export_readiness_cache(cache_scope=scope) is None

    monkeypatch.setattr(word_automation, "_is_windows_host", lambda: True)
    monkeypatch.setattr(word_automation, "_resolve_powershell_path", lambda: Path("powershell.exe"))
    monkeypatch.setattr(word_automation, "_resolve_winword_path", lambda: Path("WINWORD.EXE"))

    checking = word_automation.checking_word_pdf_export_readiness_payload()
    assert checking["status"] == "checking"
    assert checking["pending"] is True
    assert checking["finalization_ready"] is False
    assert checking["launch_preflight"]["status"] == "checking"

    monkeypatch.setattr(word_automation, "_resolve_winword_path", lambda: None)
    unavailable = word_automation.checking_word_pdf_export_readiness_payload()
    assert unavailable["status"] == "checking"
    assert unavailable["launch_preflight"]["status"] == "unavailable"

    monkeypatch.setattr(
        word_automation,
        "probe_word_pdf_export_support",
        lambda **_kw: word_automation.WordAutomationResult(ok=True, action="pdf_preflight", message="Launch ready"),
    )
    monkeypatch.setattr(
        word_automation,
        "run_word_pdf_export_canary",
        lambda **_kw: word_automation.WordAutomationResult(ok=True, action="pdf_export_canary", message="Canary ready"),
    )
    fresh = word_automation.assess_word_pdf_export_readiness(cache_scope=scope)
    assert fresh["finalization_ready"] is True
    assert fresh["used_cache"] is False

    peeked = word_automation.peek_word_pdf_export_readiness_cache(cache_scope=scope)
    assert peeked is not None
    assert peeked["finalization_ready"] is True
    assert peeked["used_cache"] is True
    word_automation.clear_word_pdf_export_readiness_cache()
