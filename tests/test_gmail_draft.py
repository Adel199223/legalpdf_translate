from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from docx import Document

from legalpdf_translate.gmail_draft import (
    GmailPrereqStatus,
    build_gmail_batch_reply_request,
    build_honorarios_gmail_body,
    build_honorarios_gmail_request,
    build_honorarios_gmail_subject,
    build_manual_interpretation_gmail_request,
    build_manual_interpretation_honorarios_gmail_subject,
    build_interpretation_gmail_reply_request,
    build_interpretation_honorarios_gmail_body,
    create_gmail_draft_via_gog,
    assess_gmail_draft_prereqs,
    validate_translated_docx_artifacts_for_gmail_draft,
)
from legalpdf_translate.user_profile import default_primary_profile


def _profile(**overrides: str):
    profile = default_primary_profile(email="adel@example.com")
    for key, value in overrides.items():
        setattr(profile, key, value)
    return profile


def _write_docx(path: Path, *paragraphs: str) -> None:
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    document.save(path)


def test_build_honorarios_gmail_subject_uses_case_number() -> None:
    assert (
        build_honorarios_gmail_subject("109/26.0PBBJA")
        == "Tradução e requerimento de honorários - Processo 109/26.0PBBJA"
    )


def test_build_manual_interpretation_honorarios_gmail_subject_uses_case_number() -> None:
    assert (
        build_manual_interpretation_honorarios_gmail_subject("109/26.0PBBJA")
        == "Requerimento de honorários - Processo 109/26.0PBBJA"
    )


def test_build_honorarios_gmail_body_includes_phone_when_present() -> None:
    profile = _profile(phone_number="+351912345678")

    body = build_honorarios_gmail_body(profile, translation_count=1)

    assert body.endswith(f"Atenciosamente,\n{profile.document_name}\n+351912345678\n")


def test_build_honorarios_gmail_body_omits_phone_when_blank() -> None:
    profile = _profile(phone_number="")

    body = build_honorarios_gmail_body(profile, translation_count=1)

    assert body.endswith(f"Atenciosamente,\n{profile.document_name}\n")
    assert "+351" not in body


def test_build_honorarios_gmail_request_uses_exact_body_and_attachments(tmp_path: Path) -> None:
    translated = tmp_path / "translated.docx"
    honorarios = tmp_path / "honorarios.pdf"
    translated.write_bytes(b"a")
    honorarios.write_bytes(b"b")
    profile = _profile(phone_number="+351912345678")

    request = build_honorarios_gmail_request(
        gog_path=tmp_path / "gog.exe",
        account_email="adel.belghali@gmail.com",
        to_email="beja.judicial@tribunais.org.pt",
        case_number="109/26.0PBBJA",
        translation_docx=translated,
        honorarios_pdf=honorarios,
        profile=profile,
    )

    assert request.account_email == "adel.belghali@gmail.com"
    assert request.to_email == "beja.judicial@tribunais.org.pt"
    assert request.subject == "Tradução e requerimento de honorários - Processo 109/26.0PBBJA"
    assert request.body == (
        "Bom dia,\n\n"
        "Envio em anexo a tradução solicitada e o requerimento de honorários.\n\n"
        "Estou à disposição para quaisquer esclarecimentos adicionais que se façam necessários.\n\n"
        f"Atenciosamente,\n{profile.document_name}\n+351912345678\n"
    )
    assert request.reply_to_message_id is None
    assert request.attachments == (translated.resolve(), honorarios.resolve())


def test_build_honorarios_gmail_request_requires_existing_attachments(tmp_path: Path) -> None:
    translated = tmp_path / "translated.docx"
    translated.write_bytes(b"a")
    missing = tmp_path / "missing.pdf"

    with pytest.raises(ValueError, match="Honorários PDF not found"):
        build_honorarios_gmail_request(
            gog_path=tmp_path / "gog.exe",
            account_email="adel.belghali@gmail.com",
            to_email="beja.judicial@tribunais.org.pt",
            case_number="109/26.0PBBJA",
            translation_docx=translated,
            honorarios_pdf=missing,
            profile=_profile(),
        )


def test_build_honorarios_gmail_request_requires_pdf_attachment(tmp_path: Path) -> None:
    translated = tmp_path / "translated.docx"
    wrong_honorarios = tmp_path / "honorarios.docx"
    translated.write_bytes(b"a")
    wrong_honorarios.write_bytes(b"b")

    with pytest.raises(ValueError, match=r"Honorários PDF must be a \.pdf file"):
        build_honorarios_gmail_request(
            gog_path=tmp_path / "gog.exe",
            account_email="adel.belghali@gmail.com",
            to_email="beja.judicial@tribunais.org.pt",
            case_number="109/26.0PBBJA",
            translation_docx=translated,
            honorarios_pdf=wrong_honorarios,
            profile=_profile(),
        )


@pytest.mark.parametrize(
    ("translation_count", "expected_opening"),
    [
        (1, "Envio em anexo a tradução solicitada e o requerimento de honorários."),
        (2, "Envio em anexo as traduções solicitadas e o requerimento de honorários."),
        (3, "Envio em anexo as traduções solicitadas e o requerimento de honorários."),
    ],
)
@pytest.mark.parametrize("phone_number", ["", "+351912345678"])
def test_build_gmail_batch_reply_request_reuses_subject_reply_id_and_all_attachments(
    tmp_path: Path, translation_count: int, expected_opening: str, phone_number: str
) -> None:
    translations = tuple(tmp_path / f"translated-{index}.docx" for index in range(translation_count))
    honorarios = tmp_path / "honorarios.pdf"
    for translation in translations:
        translation.write_bytes(b"a")
    honorarios.write_bytes(b"c")
    profile = _profile(phone_number=phone_number)

    request = build_gmail_batch_reply_request(
        gog_path=tmp_path / "gog.exe",
        account_email="adel.belghali@gmail.com",
        to_email="beja.judicial@tribunais.org.pt",
        subject="Original Gmail subject",
        reply_to_message_id="msg-123",
        translated_docxs=translations,
        honorarios_pdf=honorarios,
        profile=profile,
    )

    assert request.subject == "Original Gmail subject"
    assert request.reply_to_message_id == "msg-123"
    expected_signature = f"Atenciosamente,\n{profile.document_name}\n"
    if phone_number:
        expected_signature += f"{phone_number}\n"
    assert request.body == (
        f"Bom dia,\n\n{expected_opening}\n\n"
        "Estou à disposição para quaisquer esclarecimentos adicionais que se façam necessários.\n\n"
        + expected_signature
    )
    assert request.attachments == tuple(path.resolve() for path in translations) + (honorarios.resolve(),)


def test_build_interpretation_gmail_reply_request_attaches_only_honorarios(tmp_path: Path) -> None:
    honorarios = tmp_path / "honorarios.pdf"
    honorarios.write_bytes(b"%PDF-1.7")
    profile = _profile(phone_number="+351912345678")

    request = build_interpretation_gmail_reply_request(
        gog_path=tmp_path / "gog.exe",
        account_email="adel.belghali@gmail.com",
        to_email="beja.judicial@tribunais.org.pt",
        subject="Original Gmail subject",
        reply_to_message_id="msg-123",
        honorarios_pdf=honorarios,
        profile=profile,
    )

    assert request.subject == "Original Gmail subject"
    assert request.reply_to_message_id == "msg-123"
    assert request.body == build_interpretation_honorarios_gmail_body(profile)
    assert request.body.split("\n\n")[1] == (
        "Segue em anexo o requerimento de honorários referente ao serviço de interpretação."
    )
    assert request.attachments == (honorarios.resolve(),)
    assert "notificação" not in request.body.casefold()

def test_build_interpretation_gmail_reply_request_requires_honorarios_pdf(tmp_path: Path) -> None:
    missing = tmp_path / "honorarios.pdf"
    with pytest.raises(ValueError, match="Honorários PDF not found"):
        build_interpretation_gmail_reply_request(
            gog_path=tmp_path / "gog.exe",
            account_email="adel.belghali@gmail.com",
            to_email="beja.judicial@tribunais.org.pt",
            subject="Original Gmail subject",
            reply_to_message_id="msg-123",
            honorarios_pdf=missing,
            profile=_profile(),
        )


def test_build_manual_interpretation_gmail_request_uses_pdf_only(tmp_path: Path) -> None:
    honorarios = tmp_path / "honorarios.pdf"
    honorarios.write_bytes(b"%PDF-1.7")
    profile = _profile(phone_number="+351912345678")

    request = build_manual_interpretation_gmail_request(
        gog_path=tmp_path / "gog.exe",
        account_email="adel.belghali@gmail.com",
        to_email="beja.judicial@tribunais.org.pt",
        case_number="109/26.0PBBJA",
        honorarios_pdf=honorarios,
        profile=profile,
    )

    assert request.subject == "Requerimento de honorários - Processo 109/26.0PBBJA"
    assert request.reply_to_message_id is None
    assert request.body == build_interpretation_honorarios_gmail_body(profile)
    assert request.body.split("\n\n")[1] == (
        "Segue em anexo o requerimento de honorários referente ao serviço de interpretação."
    )
    assert request.attachments == (honorarios.resolve(),)


def test_build_gmail_batch_reply_request_requires_reply_id_and_translations(tmp_path: Path) -> None:
    honorarios = tmp_path / "honorarios.pdf"
    honorarios.write_bytes(b"c")

    with pytest.raises(ValueError, match="original Gmail message ID"):
        build_gmail_batch_reply_request(
            gog_path=tmp_path / "gog.exe",
            account_email="adel.belghali@gmail.com",
            to_email="beja.judicial@tribunais.org.pt",
            subject="Original Gmail subject",
            reply_to_message_id="",
            translated_docxs=(tmp_path / "translated-1.docx",),
            honorarios_pdf=honorarios,
            profile=_profile(),
        )

    with pytest.raises(ValueError, match="At least one translated DOCX"):
        build_gmail_batch_reply_request(
            gog_path=tmp_path / "gog.exe",
            account_email="adel.belghali@gmail.com",
            to_email="beja.judicial@tribunais.org.pt",
            subject="Original Gmail subject",
            reply_to_message_id="msg-123",
            translated_docxs=(),
            honorarios_pdf=honorarios,
            profile=_profile(),
        )


def test_build_gmail_batch_reply_request_rejects_duplicate_attachment_paths(tmp_path: Path) -> None:
    translated_one = tmp_path / "translated-1.docx"
    translated_two = tmp_path / "translated-2.docx"
    honorarios = tmp_path / "honorarios.pdf"
    translated_one.write_bytes(b"a")
    translated_two.write_bytes(b"b")
    honorarios.write_bytes(b"c")

    with pytest.raises(ValueError, match="Duplicate Gmail draft attachment paths"):
        build_gmail_batch_reply_request(
            gog_path=tmp_path / "gog.exe",
            account_email="adel.belghali@gmail.com",
            to_email="beja.judicial@tribunais.org.pt",
            subject="Original Gmail subject",
            reply_to_message_id="msg-123",
            translated_docxs=(translated_one, translated_two, translated_one),
            honorarios_pdf=honorarios,
            profile=_profile(),
        )


def test_validate_translated_docx_artifacts_rejects_honorarios_like_translation(tmp_path: Path) -> None:
    translated = tmp_path / "translated.docx"
    honorarios = tmp_path / "honorarios.pdf"
    _write_docx(
        translated,
        "Venho por este meio requerer o pagamento dos honorários devidos.",
        "Total de palavras traduzidas: 264.",
        "O Pagamento deverá ser efetuado para o seguinte IBAN: PT50003506490000832760029",
    )
    honorarios.write_bytes(b"%PDF-1.7")

    with pytest.raises(ValueError, match="contaminated with honorários content"):
        validate_translated_docx_artifacts_for_gmail_draft(
            translated_docxs=(translated,),
            honorarios_pdf=honorarios,
        )


def test_validate_translated_docx_artifacts_requires_honorarios_pdf(tmp_path: Path) -> None:
    translated = tmp_path / "translated.docx"
    honorarios = tmp_path / "honorarios.docx"
    _write_docx(translated, "Documento traduzido em árabe.")
    honorarios.write_bytes(b"docx")

    with pytest.raises(ValueError, match=r"Honorários PDF must be a \.pdf file"):
        validate_translated_docx_artifacts_for_gmail_draft(
            translated_docxs=(translated,),
            honorarios_pdf=honorarios,
        )


def test_validate_translated_docx_artifacts_accepts_distinct_clean_files(tmp_path: Path) -> None:
    translated = tmp_path / "translated.docx"
    honorarios = tmp_path / "honorarios.pdf"
    _write_docx(translated, "هذه ترجمة عربية سليمة.")
    honorarios.write_bytes(b"%PDF-1.7")

    validated = validate_translated_docx_artifacts_for_gmail_draft(
        translated_docxs=(translated,),
        honorarios_pdf=honorarios,
    )

    assert validated == (translated.resolve(),)


def test_assess_gmail_prereqs_autodetects_single_account(monkeypatch, tmp_path: Path) -> None:
    gog_path = tmp_path / "gog.exe"
    gog_path.write_bytes(b"")

    def _fake_run(gog: Path, args: list[str]):
        if args[:3] == ["auth", "credentials", "list"]:
            return {"clients": [{"client": "default"}]}
        if args[:2] == ["auth", "list"]:
            return {
                "accounts": [
                    {"email": "adel.belghali@gmail.com", "services": ["gmail"]},
                ]
            }
        raise AssertionError(args)

    monkeypatch.setattr("legalpdf_translate.gmail_draft._is_windows", lambda: True)
    monkeypatch.setattr("legalpdf_translate.gmail_draft.resolve_gog_path", lambda configured_gog_path="": gog_path)
    monkeypatch.setattr("legalpdf_translate.gmail_draft._run_gog_json", _fake_run)

    status = assess_gmail_draft_prereqs()

    assert status.ready is True
    assert status.gog_path == gog_path
    assert status.account_email == "adel.belghali@gmail.com"


def test_assess_gmail_prereqs_requires_explicit_account_when_multiple(monkeypatch, tmp_path: Path) -> None:
    gog_path = tmp_path / "gog.exe"
    gog_path.write_bytes(b"")

    def _fake_run(gog: Path, args: list[str]):
        if args[:3] == ["auth", "credentials", "list"]:
            return {"clients": [{"client": "default"}]}
        if args[:2] == ["auth", "list"]:
            return {
                "accounts": [
                    {"email": "adel.belghali@gmail.com", "services": ["gmail"]},
                    {"email": "other@example.com", "services": ["gmail"]},
                ]
            }
        raise AssertionError(args)

    monkeypatch.setattr("legalpdf_translate.gmail_draft._is_windows", lambda: True)
    monkeypatch.setattr("legalpdf_translate.gmail_draft.resolve_gog_path", lambda configured_gog_path="": gog_path)
    monkeypatch.setattr("legalpdf_translate.gmail_draft._run_gog_json", _fake_run)

    status = assess_gmail_draft_prereqs()

    assert status.ready is False
    assert "Multiple Gmail accounts" in status.message
    assert status.accounts == ("adel.belghali@gmail.com", "other@example.com")


def test_create_gmail_draft_via_gog_builds_expected_command(monkeypatch, tmp_path: Path) -> None:
    gog_path = tmp_path / "gog.exe"
    translated = tmp_path / "translated.docx"
    honorarios = tmp_path / "honorarios.pdf"
    translated.write_bytes(b"a")
    honorarios.write_bytes(b"b")

    captured: dict[str, object] = {}

    def _fake_run_capture(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        body_path = Path(cmd[cmd.index("--body-file") + 1])
        captured["body"] = body_path.read_text(encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, '{"draftId":"123"}', "")

    monkeypatch.setattr("legalpdf_translate.gmail_draft._run_capture", _fake_run_capture)

    request = build_honorarios_gmail_request(
        gog_path=gog_path,
        account_email="adel.belghali@gmail.com",
        to_email="beja.judicial@tribunais.org.pt",
        case_number="109/26.0PBBJA",
        translation_docx=translated,
        honorarios_pdf=honorarios,
        profile=_profile(phone_number="+351912345678"),
    )
    result = create_gmail_draft_via_gog(request)

    assert result.ok is True
    assert result.payload == {"draftId": "123"}
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert cmd[:4] == [str(gog_path), "gmail", "drafts", "create"]
    assert "--account" in cmd
    assert "--to" in cmd
    assert "--subject" in cmd
    assert cmd.count("--attach") == 2
    assert captured["body"] == build_honorarios_gmail_body(
        _profile(phone_number="+351912345678"), translation_count=1
    )


def test_create_gmail_draft_via_gog_includes_reply_to_message_id(monkeypatch, tmp_path: Path) -> None:
    gog_path = tmp_path / "gog.exe"
    translated = tmp_path / "translated.docx"
    honorarios = tmp_path / "honorarios.pdf"
    translated.write_bytes(b"a")
    honorarios.write_bytes(b"b")

    captured: dict[str, object] = {}

    def _fake_run_capture(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, '{"draftId":"123"}', "")

    monkeypatch.setattr("legalpdf_translate.gmail_draft._run_capture", _fake_run_capture)

    request = build_gmail_batch_reply_request(
        gog_path=gog_path,
        account_email="adel.belghali@gmail.com",
        to_email="beja.judicial@tribunais.org.pt",
        subject="Original Gmail subject",
        reply_to_message_id="msg-123",
        translated_docxs=(translated,),
        honorarios_pdf=honorarios,
        profile=_profile(phone_number="+351912345678"),
    )
    result = create_gmail_draft_via_gog(request)

    assert result.ok is True
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert "--reply-to-message-id" in cmd
    assert cmd[cmd.index("--reply-to-message-id") + 1] == "msg-123"


def test_validate_gog_command_args_blocks_send_and_unrestricted_auth() -> None:
    from legalpdf_translate.gmail_draft import (
        build_gmail_reconnect_command,
        validate_gog_command_args,
    )

    for bad_args in (
        ["gmail", "send", "--to", "a@b.com"],
        ["gmail", "drafts", "send", "draft-1"],
        ["gmail", "drafts", "create", "--send"],
        ["gmail", "drafts", "create", "--reply-all", "--send-now"],
        ["drive", "list"],
        ["auth", "add", "a@b.com", "--services", "gmail"],
        ["auth", "add", "a@b.com", "--services", "gmail", "--gmail-scope", "full", "--gmail-no-send"],
        ["auth", "add", "a@b.com", "--services", "gmail,drive", "--gmail-scope", "readonly", "--gmail-no-send"],
    ):
        with pytest.raises((ValueError, PermissionError)):
            validate_gog_command_args(bad_args)

    validate_gog_command_args(["gmail", "labels", "list", "--account", "a@b.com", "--json"])
    validate_gog_command_args(["gmail", "drafts", "create", "--to", "a@b.com", "--account", "a@b.com"])
    reconnect_cmd = build_gmail_reconnect_command(Path("C:/tools/gog.exe"), "adel@example.com")
    assert "--gmail-no-send" in reconnect_cmd
    assert reconnect_cmd[reconnect_cmd.index("--gmail-scope") + 1] == "readonly"


def test_probe_gmail_account_auth_caches_and_classifies_expired_token(monkeypatch, tmp_path: Path) -> None:
    from legalpdf_translate.gmail_draft import (
        invalidate_gmail_auth_cache,
    )

    gog_path = tmp_path / "gog.exe"
    gog_path.write_bytes(b"")
    invalidate_gmail_auth_cache()
    probe_calls = {"count": 0}
    responses = [
        subprocess.CompletedProcess(["gog"], 1, "", 'oauth2: cannot fetch token: 400 Bad Request {"error":"invalid_grant"}'),
        subprocess.CompletedProcess(["gog"], 0, '{"labels":[]}', ""),
    ]

    def _fake_run_gog_json(_gog: Path, args: list[str]):
        if args[:3] == ["auth", "credentials", "list"]:
            return {"clients": [{"client": "default"}]}
        if args[:2] == ["auth", "list"]:
            return {"accounts": [{"email": "adel@example.com", "services": ["gmail"]}]}
        raise AssertionError(args)

    def _fake_capture(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        probe_calls["count"] += 1
        return responses.pop(0)

    monkeypatch.setattr("legalpdf_translate.gmail_draft._is_windows", lambda: True)
    monkeypatch.setattr("legalpdf_translate.gmail_draft.resolve_gog_path", lambda configured_gog_path="": gog_path)
    monkeypatch.setattr("legalpdf_translate.gmail_draft._run_gog_json", _fake_run_gog_json)
    monkeypatch.setattr("legalpdf_translate.gmail_draft._run_capture_with_timeout", _fake_capture)

    s1 = assess_gmail_draft_prereqs(
        configured_gog_path=str(gog_path),
        configured_account_email="adel@example.com",
        check_live_auth=True,
        allow_background_probe=False,
    )
    assert s1.ready is False
    assert s1.auth_state == "expired"
    assert s1.reconnect_recommended is True
    assert probe_calls["count"] == 1

    # Second call within TTL hits cache without re-running subprocess
    s2 = assess_gmail_draft_prereqs(
        configured_gog_path=str(gog_path),
        configured_account_email="adel@example.com",
        check_live_auth=True,
        allow_background_probe=False,
    )
    assert s2.ready is False
    assert s2.auth_state == "expired"
    assert probe_calls["count"] == 1

    invalidate_gmail_auth_cache("adel@example.com")
    s3 = assess_gmail_draft_prereqs(
        configured_gog_path=str(gog_path),
        configured_account_email="adel@example.com",
        check_live_auth=True,
        allow_background_probe=False,
    )
    assert s3.ready is True
    assert s3.auth_state == "verified"
    assert probe_calls["count"] == 2
    invalidate_gmail_auth_cache()


def test_gmail_reconnect_manager_starts_least_privilege_command_once(monkeypatch, tmp_path: Path) -> None:
    from legalpdf_translate.gmail_draft import GmailReconnectManager

    gog_path = tmp_path / "gog.exe"
    gog_path.write_bytes(b"")
    launched: list[list[str]] = []

    class _FakeProc:
        def wait(self, timeout=None) -> int:
            return 0

    def _fake_popen(cmd, **_kwargs):
        launched.append(list(cmd))
        return _FakeProc()

    monkeypatch.setattr("legalpdf_translate.gmail_draft.subprocess.Popen", _fake_popen)
    monkeypatch.setattr("legalpdf_translate.gmail_draft.threading.Thread", lambda *a, **kw: type("T", (), {"start": lambda self: None})())

    manager = GmailReconnectManager()
    first = manager.start(gog_path=gog_path, account_email="adel@example.com")
    assert first["ok"] is True
    assert first["started"] is True
    assert first["running"] is True
    assert len(launched) == 1
    assert "--gmail-no-send" in launched[0]
    assert "--gmail-scope" in launched[0]

    second = manager.start(gog_path=gog_path, account_email="adel@example.com")
    assert second["ok"] is True
    assert second["started"] is False
    assert second["already_running"] is True
    assert len(launched) == 1


def test_gmail_reconnect_manager_handles_cancel_failure_and_success(monkeypatch, tmp_path: Path) -> None:
    from legalpdf_translate.gmail_draft import GmailReconnectManager

    gog_path = tmp_path / "gog.exe"
    gog_path.write_bytes(b"")

    class _ImmediateThread:
        def __init__(self, target=None, **_kwargs):
            self._target = target

        def start(self) -> None:
            if self._target is not None:
                self._target()

    # 1. Cancel running reconnect terminates process cleanly
    class _HangingProc:
        def __init__(self) -> None:
            self.terminated = False
            self.returncode = None

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 1

        def communicate(self, timeout=None):
            return ("", "")

    proc_hang = _HangingProc()
    monkeypatch.setattr("legalpdf_translate.gmail_draft.subprocess.Popen", lambda *_a, **_kw: proc_hang)
    monkeypatch.setattr("legalpdf_translate.gmail_draft.threading.Thread", lambda *a, **kw: type("T", (), {"start": lambda self: None})())
    mgr_cancel = GmailReconnectManager()
    mgr_cancel.start(gog_path=gog_path, account_email="adel@example.com")
    cancelled = mgr_cancel.cancel()
    assert cancelled["running"] is False
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancelled"] is True
    assert proc_hang.terminated is True

    # 2. Failed exit code sets failed status
    class _FailProc:
        returncode = 2

        def communicate(self, timeout=None):
            return ("", "user cancelled")

    monkeypatch.setattr("legalpdf_translate.gmail_draft.subprocess.Popen", lambda *_a, **_kw: _FailProc())
    monkeypatch.setattr("legalpdf_translate.gmail_draft.threading.Thread", _ImmediateThread)
    mgr_fail = GmailReconnectManager()
    mgr_fail.start(gog_path=gog_path, account_email="adel@example.com")
    snap_fail = mgr_fail.snapshot()
    assert snap_fail["running"] is False
    assert snap_fail["status"] == "failed"

    # 3. Post-auth probe failure keeps failed status
    class _OkProc:
        returncode = 0

        def communicate(self, timeout=None):
            return ("ok", "")

    monkeypatch.setattr("legalpdf_translate.gmail_draft.subprocess.Popen", lambda *_a, **_kw: _OkProc())
    monkeypatch.setattr(
        "legalpdf_translate.gmail_draft.probe_gmail_account_auth",
        lambda *_a, **_kw: (False, "Still invalid", True),
    )
    mgr_probe_fail = GmailReconnectManager()
    mgr_probe_fail.start(gog_path=gog_path, account_email="adel@example.com")
    assert mgr_probe_fail.snapshot()["status"] == "failed"

    # 4. Success transitions to succeeded and invalidates auth cache
    invalidated = {"count": 0}
    monkeypatch.setattr(
        "legalpdf_translate.gmail_draft.invalidate_gmail_auth_cache",
        lambda *_a, **_kw: invalidated.__setitem__("count", invalidated["count"] + 1),
    )
    monkeypatch.setattr(
        "legalpdf_translate.gmail_draft.probe_gmail_account_auth",
        lambda *_a, **_kw: (True, "Gmail authentication verified.", False),
    )
    mgr_ok = GmailReconnectManager()
    mgr_ok.start(gog_path=gog_path, account_email="adel@example.com")
    assert mgr_ok.snapshot()["status"] == "succeeded"
    assert invalidated["count"] >= 1


def test_probe_gmail_account_auth_background_checking_and_cache(monkeypatch, tmp_path: Path) -> None:
    from legalpdf_translate.gmail_draft import assess_gmail_draft_prereqs, invalidate_gmail_auth_cache

    gog_path = tmp_path / "gog.exe"
    gog_path.write_bytes(b"")
    invalidate_gmail_auth_cache()
    calls = {"probe": 0}

    def _fake_run_gog_json(_gog: Path, args: list[str]):
        if args[:3] == ["auth", "credentials", "list"]:
            return {"clients": [{"client": "default"}]}
        if args[:2] == ["auth", "list"]:
            return {"accounts": [{"email": "adel@example.com", "services": ["gmail"]}]}
        raise AssertionError(args)

    class _SyncThread:
        def __init__(self, target=None, **_kwargs):
            self._target = target

        def start(self) -> None:
            # Delay execution so initial call observes non-blocking checking state; run manually later
            pass

    monkeypatch.setattr("legalpdf_translate.gmail_draft._run_gog_json", _fake_run_gog_json)
    monkeypatch.setattr(
        "legalpdf_translate.gmail_draft.subprocess.run",
        lambda *_a, **_kw: (
            calls.__setitem__("probe", calls["probe"] + 1),
            subprocess.CompletedProcess(["gog"], 0, '{"labels":[]}', ""),
        )[1],
    )
    monkeypatch.setattr("legalpdf_translate.gmail_draft.threading.Thread", _SyncThread)

    first = assess_gmail_draft_prereqs(
        configured_gog_path=str(gog_path),
        configured_account_email="adel@example.com",
        check_live_auth=True,
        allow_background_probe=True,
    )
    assert first.auth_state == "checking"
    assert calls["probe"] == 0

    second = assess_gmail_draft_prereqs(
        configured_gog_path=str(gog_path),
        configured_account_email="adel@example.com",
        check_live_auth=True,
        allow_background_probe=False,
    )
    assert second.ready is True
    assert second.auth_state == "verified"
    assert calls["probe"] == 1

    third = assess_gmail_draft_prereqs(
        configured_gog_path=str(gog_path),
        configured_account_email="adel@example.com",
        check_live_auth=True,
        allow_background_probe=False,
    )
    assert third.ready is True
    assert calls["probe"] == 1
    invalidate_gmail_auth_cache()
