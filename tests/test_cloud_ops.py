"""End-to-end synthetic tests for LegalPDF Cloud Operations."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import fitz
import pytest
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pypdf import PdfReader

from legalpdf_translate import cli as cli_module
from legalpdf_translate import cloud_ops
from legalpdf_translate.cloud_ops import (
    OP_MAGIC,
    SNAPSHOT_MAGIC,
    CloudOpsError,
    acquire_session_lock,
    cleanup_session,
    decrypt_with_key,
    drive_sync,
    encrypt_blob,
    export_snapshot,
    generate_trip_key,
    hydrate_session,
    reconcile_return,
    release_session_lock,
    reserve_pending_op,
    resolve_pending_op,
    run_cloud_honorarios,
    run_cloud_translate,
    sanitize_translate_settings,
    validate_key_file_path,
)
from legalpdf_translate.honorarios_mount import resolve_honorarios_repo_root
from legalpdf_translate.joblog_db import open_job_log
from legalpdf_translate.ocr_engine import OcrResult
from legalpdf_translate.openai_client import ApiCallResult
from legalpdf_translate.shadow_web.app import create_shadow_app, offline_browser_app_services
from legalpdf_translate.types import RunSummary, TargetLang
from legalpdf_translate.workflow import TranslationWorkflow


class _FakeOcrEngine:
    def ocr_image(
        self,
        image_bytes: bytes,
        lang_hint: str | None = None,
        *,
        source_type: str = "pdf",
    ) -> OcrResult:
        return OcrResult(
            text="Tribunal Judicial da Comarca Exemplo\nProcesso n.º 101/26.0SYNTH\nNotificação ao intérprete.",
            engine="api",
            failed_reason=None,
            chars=84,
            quality_score=0.95,
        )


class _FakeTranslationClient:
    provider = "gemini"
    model = "gemini-3.8-flash"

    def __init__(self, target_lang: TargetLang) -> None:
        self.target_lang = target_lang
        self.calls: list[dict[str, Any]] = []

    def local_credential_preflight(self) -> tuple[bool, str]:
        return True, ""

    def create_page_response(
        self,
        *,
        instructions: str,
        prompt_text: str,
        effort: str,
        image_data_url: str | None = None,
        image_detail: str = "low",
        timeout_seconds: float | None = None,
    ) -> ApiCallResult:
        self.calls.append(
            {
                "instructions": instructions,
                "prompt_text": prompt_text,
                "effort": effort,
                "has_image": bool(image_data_url),
            }
        )
        if self.target_lang == TargetLang.AR:
            raw = (
                "```\n"
                "المحكمة القضائية للدائرة النموذجية\n"
                "ملف رقم 101/26.0SYNTH\n"
                "إخطار قانوني للمترجم المحلف بشأن جلسة الاستماع النموذجية.\n"
                "```"
            )
        elif self.target_lang == TargetLang.EN:
            raw = (
                "```\n"
                "Judicial Court of Example District\n"
                "Case No. 101/26.0SYNTH\n"
                "Official synthetic notification for the sworn interpreter regarding the scheduled hearing.\n"
                "```"
            )
        else:
            raw = (
                "```\n"
                "Tribunal Judiciaire du District Exemple\n"
                "Dossier n° 101/26.0SYNTH\n"
                "Notification officielle synthétique pour l'interprète assermenté concernant l'audience.\n"
                "```"
            )
        return ApiCallResult(
            raw_output=raw,
            usage={
                "input_tokens": 120,
                "output_tokens": 60,
                "reasoning_tokens": 20,
                "total_tokens": 200,
            },
            response_id=f"fake-resp-{len(self.calls)}",
            model=self.model,
            effort=effort,
        )


def _create_digital_pdf(path: Path, pages: list[list[str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    for lines in pages:
        page = doc.new_page(width=595, height=842)
        y = 72
        for line in lines:
            page.insert_text((50, y), line, fontsize=11)
            y += 18
    doc.save(str(path))
    doc.close()
    return path


def _create_raster_image(path: Path, text_lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (900, 1200), color="white")
    draw = ImageDraw.Draw(img)
    y = 80
    for line in text_lines:
        draw.text((60, y), line, fill="black")
        y += 40
    img.save(str(path), format="JPEG")
    return path


def _create_scanned_pdf(path: Path, tmp_dir: Path, text_lines: list[str]) -> Path:
    img_path = _create_raster_image(tmp_dir / "scan_page.jpg", text_lines)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(fitz.Rect(30, 30, 565, 812), filename=str(img_path))
    doc.save(str(path))
    doc.close()
    return path


def test_encryption_roundtrip_wrong_key_and_recovery_key_refusal(tmp_path: Path) -> None:
    key_a = generate_trip_key()
    key_b = generate_trip_key()
    snap_path = tmp_path / "snap.lpdfcld"
    summary = export_snapshot(
        output_path=snap_path,
        key_material=key_a,
        synthetic_test=True,
    )
    assert summary["synthetic_test"] is True
    blob = snap_path.read_bytes()
    assert blob.startswith(SNAPSHOT_MAGIC)
    decrypted = decrypt_with_key(blob, expected_magic=SNAPSHOT_MAGIC, key_material=key_a)
    assert len(decrypted) > 100
    with pytest.raises(CloudOpsError):
        decrypt_with_key(blob, expected_magic=SNAPSHOT_MAGIC, key_material=key_b)

    for forbidden in (
        tmp_path / "master_recovery_key.json",
        tmp_path / "LegalPDF-Recovery-Key" / "trip.key",
        tmp_path / "LegalPDF-Backups" / "trip.key",
    ):
        with pytest.raises(CloudOpsError):
            validate_key_file_path(forbidden)


def test_snapshot_strips_secrets_oauth_and_windows_paths(tmp_path: Path) -> None:
    raw = {
        "translation_provider": "gemini",
        "translation_model": "gemini-3.8-flash",
        "openai_api_key": "dummy-secret-value-not-allowed",
        "ocr_api_key": "dummy-ocr-secret-value",
        "gmail_oauth_token": "dummy-oauth-token",
        "last_outdir": r"C:\Users\ExampleUser\Documents\Translations",
        "default_outdir": r"C:\Users\ExampleUser\Desktop\Out",
        "default_workers": 2,
        "personal_glossaries_by_lang": {
            "AR": [{"source_text": "Auto de Notificação", "preferred_translation": "محضر إخطار", "tier": 1}]
        },
    }
    cleaned = sanitize_translate_settings(raw)
    assert "openai_api_key" not in cleaned
    assert "ocr_api_key" not in cleaned
    assert "gmail_oauth_token" not in cleaned
    assert "last_outdir" not in cleaned
    assert "default_outdir" not in cleaned
    assert cleaned["personal_glossaries_by_lang"]["AR"][0]["source_text"] == "Auto de Notificação"

    t_appdata = tmp_path / "win_appdata" / "LegalPDFTranslate"
    t_appdata.mkdir(parents=True)
    (t_appdata / "settings.json").write_text(json.dumps(raw), encoding="utf-8")
    with closing(open_job_log(t_appdata / "job_log.sqlite3")) as conn:
        conn.execute(
            """
            INSERT INTO job_runs (
                completed_at, translation_date, job_type, case_number, target_lang, run_id,
                pages, word_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("2026-10-10T10:00:00Z", "2026-10-10", "Translation", "101/26.0SYNTH", "AR", "seed-run-1", 1, 200),
        )
        conn.commit()

    h_root = tmp_path / "win_honorarios"
    (h_root / "data").mkdir(parents=True)
    (h_root / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (h_root / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")

    key = generate_trip_key()
    snap = tmp_path / "snap.lpdfcld"
    export_snapshot(
        output_path=snap,
        key_material=key,
        translate_appdata_dir=t_appdata,
        honorarios_root=h_root,
    )
    runtime = tmp_path / "cloud_runtime"
    hydrate_session(runtime_dir=runtime, snapshot_path=snap, ops_dir=None, key_material=key)
    hydrated_settings = json.loads((runtime / "appdata" / "LegalPDFTranslate" / "settings.json").read_text(encoding="utf-8"))
    assert "openai_api_key" not in hydrated_settings
    assert "last_outdir" not in hydrated_settings


def test_cli_start_page_and_end_page_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_path = _create_digital_pdf(tmp_path / "sample.pdf", [["Page 1"], ["Page 2"]])
    outdir = tmp_path / "out"
    outdir.mkdir()
    captured: dict[str, Any] = {}

    class _FakeWorkflow:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self, config: Any) -> RunSummary:
            captured["config"] = config
            return RunSummary(
                success=True,
                exit_code=0,
                output_docx=outdir / "dummy.docx",
                partial_docx=None,
                run_dir=outdir,
                completed_pages=1,
                failed_page=None,
            )

    monkeypatch.setattr(cli_module, "TranslationWorkflow", _FakeWorkflow)
    monkeypatch.setattr(cli_module, "require_writable_output_dir_text", lambda _: outdir)
    monkeypatch.setattr(cli_module, "load_gui_settings", lambda: {"glossary_file_path": ""})

    code = cli_module.main(
        [
            "--pdf",
            str(pdf_path),
            "--lang",
            "AR",
            "--outdir",
            str(outdir),
            "--start-page",
            "2",
            "--end-page",
            "2",
        ]
    )
    assert code == 0
    assert captured["config"].start_page == 2
    assert captured["config"].end_page == 2


def test_cloud_translate_digital_scanned_jpeg_multipage_and_glossary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-test-gemini-key")
    key = generate_trip_key()
    snap = tmp_path / "snapshot.lpdfcld"
    export_snapshot(output_path=snap, key_material=key, synthetic_test=True)

    runtime = tmp_path / "runtime"
    ops_dir = tmp_path / "ops"
    deliverables = tmp_path / "deliverables"
    hydrate_session(runtime_dir=runtime, snapshot_path=snap, ops_dir=None, key_material=key)

    # Verify personal glossary preservation in hydrated runtime settings
    settings_file = runtime / "appdata" / "LegalPDFTranslate" / "settings.json"
    settings_data = json.loads(settings_file.read_text(encoding="utf-8"))
    settings_data["personal_glossaries_by_lang"] = {
        "AR": [
            {
                "source": "Auto de Notificação Sintético",
                "target": "محضر إخطار نموذجي",
                "match_type": "exact",
                "tier": 1,
            }
        ]
    }
    settings_data["default_workers"] = 1
    settings_file.write_text(json.dumps(settings_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 1) Digital Portuguese 2-page PDF with start_page=2 -> AR
    two_page_pdf = _create_digital_pdf(
        tmp_path / "two_page_pt.pdf",
        [
            ["Primeira página ignorada", "Conteúdo exclusivo da primeira página."],
            [
                "Segunda página traduzida",
                "Auto de Notificação Sintético no Processo n.º 101/26.0SYNTH.",
                "Comarca Exemplo para intérprete ajuramentado.",
            ],
        ],
    )
    ar_client = _FakeTranslationClient(TargetLang.AR)
    ar_res = run_cloud_translate(
        runtime_dir=runtime,
        input_path=two_page_pdf,
        target_lang=TargetLang.AR,
        outdir=tmp_path / "out_ar",
        ops_dir=ops_dir,
        deliverables_dir=deliverables,
        key_material=key,
        start_page=2,
        end_page=2,
        workers=1,
        workflow_factory=lambda: TranslationWorkflow(
            client=ar_client,
            environment_loader=lambda: None,
            ocr_engine_factory=lambda *a, **kw: _FakeOcrEngine(),
        ),
    )
    assert ar_res["status"] == "completed"
    assert ar_res["ooxml_validation"]["rtl_verified"] is True
    assert ar_res["ooxml_validation"]["has_bidi"] is True
    assert ar_res["ooxml_validation"]["has_rtl"] is True
    assert ar_res["ooxml_validation"]["leaked_placeholders"] is False
    assert Path(ar_res["deliverable_docx"]).is_file()
    assert len(ar_client.calls) == 1
    assert "Primeira página ignorada" not in ar_client.calls[0]["prompt_text"]
    assert "Segunda página traduzida" in ar_client.calls[0]["prompt_text"]
    assert "محضر إخطار نموذجي" in ar_client.calls[0]["prompt_text"]
    ar_doc_text = "\n".join(p.text for p in Document(ar_res["output_docx"]).paragraphs)
    assert "ملف رقم" in ar_doc_text
    assert "101/26.0SYNTH" in ar_doc_text
    assert "[[" not in ar_doc_text

    # 2) Scanned image PDF -> EN
    scanned_pdf = _create_scanned_pdf(
        tmp_path / "scanned_pt.pdf",
        tmp_path,
        ["Tribunal Judicial", "Processo 101/26.0SYNTH", "Mandado digitalizado."],
    )
    en_client = _FakeTranslationClient(TargetLang.EN)
    en_res = run_cloud_translate(
        runtime_dir=runtime,
        input_path=scanned_pdf,
        target_lang=TargetLang.EN,
        outdir=tmp_path / "out_en",
        ops_dir=ops_dir,
        deliverables_dir=deliverables,
        key_material=key,
        workers=1,
        workflow_factory=lambda: TranslationWorkflow(
            client=en_client,
            environment_loader=lambda: None,
            ocr_engine_factory=lambda *a, **kw: _FakeOcrEngine(),
        ),
    )
    assert en_res["status"] == "completed"
    assert Path(en_res["deliverable_docx"]).is_file()

    # 3) JPEG image -> FR
    jpg_input = _create_raster_image(
        tmp_path / "photo_notice.jpg",
        ["Tribunal Exemplo", "Processo 101/26.0SYNTH", "Notificação fotográfica."],
    )
    fr_client = _FakeTranslationClient(TargetLang.FR)
    fr_res = run_cloud_translate(
        runtime_dir=runtime,
        input_path=jpg_input,
        target_lang=TargetLang.FR,
        outdir=tmp_path / "out_fr",
        ops_dir=ops_dir,
        deliverables_dir=deliverables,
        key_material=key,
        workers=1,
        workflow_factory=lambda: TranslationWorkflow(
            client=fr_client,
            environment_loader=lambda: None,
            ocr_engine_factory=lambda *a, **kw: _FakeOcrEngine(),
        ),
    )
    assert fr_res["status"] == "completed"
    assert Path(fr_res["deliverable_docx"]).is_file()
    op_files = list(ops_dir.glob("*.lpdfop"))
    assert len(op_files) == 3
    assert op_files[0].read_bytes().startswith(OP_MAGIC)


def test_cross_session_persistence_duplicate_gate_and_idempotent_return_reconcile(tmp_path: Path) -> None:
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None and honorarios_repo.is_dir()

    key = generate_trip_key()
    snap = tmp_path / "snap.lpdfcld"
    export_snapshot(
        output_path=snap,
        key_material=key,
        honorarios_root=tmp_path / "seed_hon_unused",
        synthetic_test=True,
    )
    ops_dir = tmp_path / "cloud_ops"
    deliverables_dir = tmp_path / "cloud_deliverables"

    # Empty snapshot gate must refuse Honorários prepare unless explicitly confirmed
    empty_rt = tmp_path / "empty_runtime"
    empty_state = hydrate_session(runtime_dir=empty_rt, snapshot_path=None, ops_dir=None, key_material=key)
    assert empty_state["empty_duplicate_state_warning"] is True
    intake_json = tmp_path / "intake.json"
    intake_json.write_text(
        json.dumps(
            {
                "case_number": "101/26.0SYNTH",
                "service_date": "2026-10-15",
                "service_date_source": "user_confirmed",
                "addressee": "Exmo. Sr. Procurador da República\nExample Court",
                "payment_entity": "Example Court",
                "service_entity": "Example Court",
                "service_entity_type": "court",
                "entities_differ": False,
                "service_place": "Example Court",
                "claim_interpreting": True,
                "claim_transport": False,
                "closing_city": "Example City",
                "closing_date": "2026-10-16",
                "recipient_email": "court@" + "tribunais.org.pt",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CloudOpsError, match="confirm-empty-duplicate-state"):
        run_cloud_honorarios(
            subcommand="prepare",
            runtime_dir=empty_rt,
            cli_args=["--intake", str(intake_json)],
            honorarios_repo=honorarios_repo,
        )

    # Session 1: Hydrate, run Translate + Honorários prepare & record-cloud-op
    session1 = tmp_path / "session1"
    hydrate_session(runtime_dir=session1, snapshot_path=snap, ops_dir=ops_dir, key_material=key, honorarios_repo=honorarios_repo)

    pt_pdf = _create_digital_pdf(
        tmp_path / "doc_pt.pdf",
        [["Processo n.º 101/26.0SYNTH", "Tribunal Judicial da Comarca Exemplo", "Documento sintético para tradução."]],
    )
    t_res = run_cloud_translate(
        runtime_dir=session1,
        input_path=pt_pdf,
        target_lang=TargetLang.AR,
        outdir=tmp_path / "s1_translate_out",
        ops_dir=ops_dir,
        deliverables_dir=deliverables_dir,
        key_material=key,
        workers=1,
        workflow_factory=lambda: TranslationWorkflow(
            client=_FakeTranslationClient(TargetLang.AR),
            environment_loader=lambda: None,
            ocr_engine_factory=lambda *a, **kw: _FakeOcrEngine(),
        ),
    )

    h_prep = run_cloud_honorarios(
        subcommand="prepare",
        runtime_dir=session1,
        cli_args=["--intake", str(intake_json)],
        deliverables_dir=deliverables_dir,
        honorarios_repo=honorarios_repo,
    )
    assert h_prep["status"] == "prepared"
    assert h_prep["draft_only"] is True
    assert h_prep["send_allowed"] is False
    pdf_path = Path(h_prep["deliverable_pdfs"][0])
    assert "101/26.0SYNTH" in " ".join(page.extract_text() or "" for page in PdfReader(str(pdf_path)).pages)

    h_rec = run_cloud_honorarios(
        subcommand="record-cloud-op",
        runtime_dir=session1,
        cli_args=["--payload", h_prep["handoffs"][0]["payload_path"]],
        ops_dir=ops_dir,
        deliverables_dir=deliverables_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert h_rec["status"] == "recorded"

    # Session 2: brand-new runtime hydrated from snapshot + ops_dir must detect duplicate
    session2 = tmp_path / "session2"
    hydrate_session(runtime_dir=session2, snapshot_path=snap, ops_dir=ops_dir, key_material=key, honorarios_repo=honorarios_repo)
    h_dup = run_cloud_honorarios(
        subcommand="prepare",
        runtime_dir=session2,
        cli_args=["--intake", str(intake_json)],
        honorarios_repo=honorarios_repo,
    )
    assert h_dup["status"] == "blocked"

    # Reconcile back into isolated synthetic Windows runtime: dry-run -> apply -> repeat apply
    win_t_appdata = tmp_path / "win_canonical" / "appdata"
    win_h_root = tmp_path / "win_canonical" / "honorarios"
    (win_h_root / "data").mkdir(parents=True)
    (win_h_root / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (win_h_root / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    with closing(open_job_log(win_t_appdata / "job_log.sqlite3")) as conn:
        pass

    dry = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=win_t_appdata,
        honorarios_root=win_h_root,
        deliverables_dir=deliverables_dir,
        deliverables_dest=tmp_path / "win_deliverables",
        apply=False,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert dry["status"] == "dry_run"
    assert dry["pending_ops"] == 2
    assert dry["applied"] is False
    assert not (tmp_path / "win_deliverables").exists()

    applied = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=win_t_appdata,
        honorarios_root=win_h_root,
        deliverables_dir=deliverables_dir,
        deliverables_dest=tmp_path / "win_deliverables",
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert applied["status"] == "applied"
    assert applied["translate_rows_inserted"] == 1
    assert (tmp_path / "win_deliverables" / "translate" / Path(t_res["output_docx"]).name).is_file()
    assert (tmp_path / "win_deliverables" / "honorarios" / pdf_path.name).is_file()
    with closing(open_job_log(win_t_appdata / "job_log.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 1
    assert len(json.loads((win_h_root / "data" / "duplicate-index.json").read_text(encoding="utf-8"))) == 1
    assert len(json.loads((win_h_root / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))) == 1

    # Idempotent repeat
    repeat = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=win_t_appdata,
        honorarios_root=win_h_root,
        deliverables_dir=deliverables_dir,
        deliverables_dest=tmp_path / "win_deliverables",
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert repeat["pending_ops"] == 0
    assert repeat["already_reconciled_count"] == 2
    assert repeat["translate_rows_inserted"] == 0

    # Conflict 1: tampered deliverable SHA-256 on un-reconciled target
    tampered_deliv = tmp_path / "tampered_deliverables"
    tampered_deliv.mkdir(parents=True)
    for item in deliverables_dir.rglob("*"):
        if item.is_file():
            rel = item.relative_to(deliverables_dir)
            dst = tampered_deliv / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(b"TAMPERED_BYTES")
    conflict_sha = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "conflict_win_t",
        honorarios_root=tmp_path / "conflict_win_h",
        deliverables_dir=tampered_deliv,
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert conflict_sha["status"] == "conflict"
    assert conflict_sha["applied"] is False

    # Conflict 2: refuse downgrading existing `sent` Gmail entry
    sent_h = tmp_path / "sent_win_h"
    (sent_h / "data").mkdir(parents=True)
    (sent_h / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    sent_entry = dict(h_rec["draft_log_entries"][0])
    sent_entry["status"] = "sent"
    (sent_h / "data" / "gmail-draft-log.json").write_text(
        json.dumps([sent_entry]),
        encoding="utf-8",
    )
    conflict_sent = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "sent_win_t",
        honorarios_root=sent_h,
        deliverables_dir=deliverables_dir,
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert conflict_sent["status"] == "conflict"
    assert conflict_sent["applied"] is False


def test_unified_cloud_fastapi_mount_health_and_draft_only(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None
    services = offline_browser_app_services(state_root=tmp_path / "offline")
    app = create_shadow_app(
        repo_root=repo_root,
        port=8877,
        enable_live_gmail_bridge=False,
        services=services,
        honorarios_enabled=True,
        honorarios_repo_root=honorarios_repo,
    )
    with TestClient(app, base_url="http://127.0.0.1:8877") as client:
        t_health = client.get("/api/runtime/ready")
        assert t_health.status_code == 200
        h_health = client.get("/honorarios/api/health")
        assert h_health.status_code == 200
        mount = client.get("/api/honorarios/mount-status?mode=shadow").json()["normalized_payload"]["honorarios"]
        assert mount["mounted"] is True
        assert mount["draft_only"] is True
        assert mount["send_allowed"] is False


def test_drive_sync_safety_boundaries(tmp_path: Path) -> None:
    with pytest.raises(CloudOpsError, match="isolated from LegalPDF-Encrypted-Backups"):
        drive_sync(direction="pull", local_root=tmp_path, drive_folder="LegalPDF-Encrypted-Backups")

    commands_seen: list[list[str]] = []

    def _mock_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands_seen.append(cmd)
        if "search" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "folder-1", "name": cmd[3]}]), stderr="")
        if "ls" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res = drive_sync(
        direction="pull",
        local_root=tmp_path / "cloud_drive",
        drive_folder=cloud_ops.CLOUD_DRIVE_ROOT_FOLDER,
        dry_run=True,
        runner=_mock_runner,
    )
    assert res["status"] == "ok"
    assert commands_seen
    for cmd in commands_seen:
        joined = " ".join(cmd)
        assert "share" not in joined
        assert "LegalPDF-Encrypted-Backups" not in joined
        assert "delete" not in joined


def test_cloud_ops_cli_outputs_clean_json(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "tooling" / "legalpdf_cloud_ops.py"
    snap = tmp_path / "cli_snap.lpdfcld"
    key = generate_trip_key()
    env_key = key
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "export-snapshot",
            "--output",
            str(snap),
            "--synthetic-test",
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**dict(**__import__("os").environ), "LEGALPDF_CLOUD_OPS_KEY": env_key},
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["synthetic_test"] is True
    assert snap.is_file()


def test_gdrive_rate_limit_retry_upload_verification_and_snapshot_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cloud_ops.shutil, "which", lambda name: "/usr/bin/gdrive" if name == "gdrive" else None)
    attempts: dict[str, int] = {"upload": 0}
    sleeps: list[float] = []

    def _retry_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["readonly", "search"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "folder-id", "name": cmd[4]}]), stderr="")
        if cmd[1:3] == ["readonly", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[1:3] == ["mutate", "upload"]:
            attempts["upload"] += 1
            if attempts["upload"] == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="googleapi: Error 403: rateLimitExceeded")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": "file-123", "name": Path(cmd[3]).name}), stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    stage = tmp_path / "stage"
    (stage / "ops").mkdir(parents=True)
    (stage / "ops" / "op_1.lpdfop").write_bytes(b"encrypted-op")
    res = drive_sync(
        direction="push",
        local_root=stage,
        runner=_retry_runner,
        sleep_fn=sleeps.append,
    )
    assert res["persisted"] is True
    assert attempts["upload"] == 2
    assert sleeps == [1.0]
    assert res["verified_uploads"][0]["file_id"] == "file-123"

    def _failing_upload_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["readonly", "search"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "folder-id", "name": cmd[4]}]), stderr="")
        if cmd[1:3] == ["readonly", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[1:3] == ["mutate", "upload"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal upload permission error")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with pytest.raises(CloudOpsError, match="mutate upload"):
        drive_sync(direction="push", local_root=stage, runner=_failing_upload_runner, sleep_fn=lambda _s: None)


def test_session_locks_pending_reservations_stale_snapshot_corrupt_ops_and_cleanup(tmp_path: Path) -> None:
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None
    key = generate_trip_key()
    stale_snap = tmp_path / "stale.lpdfcld"
    export_snapshot(
        output_path=stale_snap,
        key_material=key,
        synthetic_test=True,
        created_at="2020-01-01T00:00:00Z",
    )

    locks_dir = tmp_path / "locks"
    pending_dir = tmp_path / "pending"
    ops_dir = tmp_path / "ops"
    deliverables_dir = tmp_path / "deliverables"

    # 1) Single-active-session lock blocks second concurrent session until released
    acquire_session_lock(locks_dir, key_material=key, session_id="sess-A")
    with pytest.raises(CloudOpsError, match="active LegalPDF Cloud Operations session lock"):
        acquire_session_lock(locks_dir, key_material=key, session_id="sess-B")

    # 2) Stale snapshot gate blocks prepare until confirmed
    rt_stale = tmp_path / "rt_stale"
    hyd_stale = hydrate_session(
        runtime_dir=rt_stale,
        snapshot_path=stale_snap,
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        locks_dir=locks_dir,
        session_id="sess-A",
        max_snapshot_age_days=14,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert hyd_stale["snapshot_stale_warning"] is True
    intake_json = tmp_path / "intake.json"
    intake_json.write_text(
        json.dumps(
            {
                "case_number": "102/26.0SYNTH",
                "service_date": "2026-10-18",
                "service_date_source": "user_confirmed",
                "addressee": "Exmo. Sr. Procurador da República\nExample Court",
                "payment_entity": "Example Court",
                "service_entity": "Example Court",
                "service_entity_type": "court",
                "entities_differ": False,
                "service_place": "Example Court",
                "claim_interpreting": True,
                "claim_transport": False,
                "closing_city": "Example City",
                "closing_date": "2026-10-19",
                "recipient_email": "court@" + "tribunais.org.pt",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CloudOpsError, match="stale"):
        run_cloud_honorarios(
            subcommand="prepare",
            runtime_dir=rt_stale,
            cli_args=["--intake", str(intake_json)],
            key_material=key,
            honorarios_repo=honorarios_repo,
        )

    # 3) Release lock -> fresh session with fresh snapshot reserves pending op before prepare
    release_session_lock(locks_dir, key_material=key, session_id="sess-A")
    acquire_session_lock(locks_dir, key_material=key, session_id="sess-B")

    fresh_snap = tmp_path / "fresh.lpdfcld"
    export_snapshot(output_path=fresh_snap, key_material=key, synthetic_test=True)
    rt_b = tmp_path / "rt_b"
    hydrate_session(
        runtime_dir=rt_b,
        snapshot_path=fresh_snap,
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        locks_dir=locks_dir,
        session_id="sess-B",
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    prep = run_cloud_honorarios(
        subcommand="prepare",
        runtime_dir=rt_b,
        cli_args=["--intake", str(intake_json)],
        pending_dir=pending_dir,
        locks_dir=locks_dir,
        session_id="sess-B",
        deliverables_dir=deliverables_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    pend_id = prep["pending_operation_id"]
    assert pend_id.startswith("pend-")

    # Simulate crash BEFORE record-cloud-op: next session C sees unresolved pending op and refuses prepare
    rt_c = tmp_path / "rt_c"
    hyd_c = hydrate_session(
        runtime_dir=rt_c,
        snapshot_path=fresh_snap,
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        locks_dir=locks_dir,
        session_id="sess-B",
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert pend_id in hyd_c["unresolved_pending_ops"]
    with pytest.raises(CloudOpsError, match="Unresolved interrupted Honorários reservation"):
        run_cloud_honorarios(
            subcommand="prepare",
            runtime_dir=rt_c,
            cli_args=["--intake", str(intake_json)],
            key_material=key,
            honorarios_repo=honorarios_repo,
        )

    # Resolving or recording the pending op clears the gate and preserves distinct cloud_delivery_stage
    rec = run_cloud_honorarios(
        subcommand="record-cloud-op",
        runtime_dir=rt_b,
        cli_args=["--payload", prep["handoffs"][0]["payload_path"], "--delivery-stage", "drafted"],
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        deliverables_dir=deliverables_dir,
        pending_operation_id=pend_id,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert rec["cloud_delivery_stage"] == "drafted"
    hyd_after = hydrate_session(
        runtime_dir=tmp_path / "rt_after",
        snapshot_path=fresh_snap,
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert hyd_after["unresolved_pending_ops"] == []

    # 4) Identical duplicate op file is deduplicated; conflicting duplicate op_id fails closed
    op_file = Path(rec["op_record_path"])
    dup_copy = ops_dir / f"op_99999999T000000Z_{rec['operation_id']}_copy.lpdfop"
    dup_copy.write_bytes(op_file.read_bytes())
    assert len(cloud_ops._load_op_records(ops_dir, key_material=key)) == 1
    tampered_payload = json.loads(decrypt_with_key(op_file.read_bytes(), expected_magic=OP_MAGIC, key_material=key).decode("utf-8"))
    tampered_payload["cloud_delivery_stage"] = "submitted"
    dup_copy.write_bytes(
        encrypt_blob(json.dumps(tampered_payload).encode("utf-8"), magic=OP_MAGIC, key_material=key)
    )
    with pytest.raises(CloudOpsError, match="Conflicting duplicate cloud operation ID"):
        cloud_ops._load_op_records(ops_dir, key_material=key)
    dup_copy.unlink()

    # 5) Corrupted op file fails closed
    corrupt_op = ops_dir / "op_99999999T000001Z_corrupt.lpdfop"
    corrupt_op.write_bytes(b"not-valid-cipher")
    with pytest.raises(CloudOpsError):
        cloud_ops._load_op_records(ops_dir, key_material=key)
    corrupt_op.unlink()

    # 6) Missing expected deliverable blocks reconcile_return
    missing_deliv = tmp_path / "empty_deliverables"
    missing_deliv.mkdir()
    rec_missing = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t_miss",
        honorarios_root=tmp_path / "win_h_miss",
        deliverables_dir=missing_deliv,
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert rec_missing["status"] == "conflict"
    assert rec_missing["applied"] is False

    # 7) cleanup_session removes plaintext directories cleanly
    cleaned = cleanup_session(rt_b)
    assert cleaned["status"] == "cleaned"
    assert not (rt_b / "appdata").exists()
    assert not (rt_b / "honorarios").exists()
    assert not (rt_b / "hydration_state.json").exists()


def test_gdrive_plain_text_output_and_snapshot_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cloud_ops.shutil, "which", lambda name: "/usr/bin/gdrive" if name == "gdrive" else None)
    folders_created: list[str] = []
    cmds: list[list[str]] = []

    def _text_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(cmd)
        if cmd[1:3] == ["readonly", "search"]:
            name = cmd[4]
            if name == "LegalPDF-Cloud-Ops":
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            if name == "snapshot":
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "snap-dir-id", "name": "snapshot"}]), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[1:3] == ["mutate", "mkdir"]:
            name = cmd[3]
            folders_created.append(name)
            return subprocess.CompletedProcess(cmd, 0, stdout=f"Created folder: {name} (ID: dir_{name})\n", stderr="")
        if cmd[1:3] == ["readonly", "ls"]:
            folder_id = cmd[3]
            if folder_id == "snap-dir-id":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"id": "existing-snap-file-id", "name": "cloud_ops_snapshot.lpdfcloud"}]),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[1:3] == ["mutate", "update"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="Updated file\n", stderr="")
        if cmd[1:3] == ["mutate", "upload"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"Uploaded: {Path(cmd[3]).name} (ID: file_new_123)\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    stage = tmp_path / "stage_text"
    (stage / "snapshot").mkdir(parents=True)
    (stage / "snapshot" / "cloud_ops_snapshot.lpdfcloud").write_bytes(b"new-snap")
    res = drive_sync(direction="push", local_root=stage, runner=_text_runner, sleep_fn=lambda _s: None)
    assert res["persisted"] is True
    assert "LegalPDF-Cloud-Ops" in folders_created
    assert "inbox" in folders_created
    assert any(c[1:3] == ["mutate", "update"] and c[3] == "existing-snap-file-id" for c in cmds)
    assert res["verified_uploads"] == [{"path": "snapshot/cloud_ops_snapshot.lpdfcloud", "file_id": "existing-snap-file-id"}]


def test_cli_strips_double_dash_and_cleanup_removes_out_prefixed_dirs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rt = tmp_path / "rt_clean"
    for name in ("appdata", "honorarios", "out_ar", "out_scan", "meta"):
        (rt / name).mkdir(parents=True)
    (rt / "hydration_state.json").write_text("{}", encoding="utf-8")

    code = cloud_ops.main(["honorarios-status", "--runtime-dir", str(rt), "--"])
    assert code == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["draft_only"] is True
    assert status_out["send_allowed"] is False

    cleaned = cleanup_session(rt)
    assert "out_ar" in cleaned["removed"]
    assert "out_scan" in cleaned["removed"]
    assert not (rt / "out_ar").exists()
    assert not (rt / "out_scan").exists()


def test_drive_sync_caches_folders_skips_unchanged_and_supports_scoped_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloud_ops.shutil, "which", lambda name: "/usr/bin/gdrive" if name == "gdrive" else None)
    commands: list[list[str]] = []

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        if cmd[1:3] == ["readonly", "search"]:
            name = cmd[4]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": f"dir_{name}", "name": name}]), stderr="")
        if cmd[1:3] == ["readonly", "ls"]:
            fid = cmd[3]
            if fid == "dir_snapshot":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {
                                "id": "file_snap",
                                "name": "cloud_ops_snapshot.lpdfcloud",
                                "size": "12",
                                "modifiedTime": "2026-12-05T10:00:00Z",
                                "md5Checksum": "abc123",
                            }
                        ]
                    ),
                    stderr="",
                )
            if fid == "dir_deliverables":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {
                                "id": "file_deliv",
                                "name": "out.pdf",
                                "size": "7",
                                "modifiedTime": "2026-12-05T10:00:00Z",
                                "md5Checksum": "deliv1",
                            }
                        ]
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[1:3] == ["readonly", "download"]:
            out_path = Path(cmd[cmd.index("--out") + 1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"payload-data")
            return subprocess.CompletedProcess(cmd, 0, stdout="Downloaded", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    stage = tmp_path / "cached_drive"
    first = drive_sync(direction="pull", local_root=stage, state_only=True, runner=_runner, sleep_fn=lambda _s: None)
    assert first["subfolders"] == ["snapshot", "ops", "pending", "locks"]
    assert first["transferred_files"] == ["snapshot/cloud_ops_snapshot.lpdfcloud"]
    assert (stage / "snapshot" / "cloud_ops_snapshot.lpdfcloud").is_file()
    assert not any(c[1:3] == ["readonly", "ls"] and c[3] == "dir_deliverables" for c in commands)

    commands.clear()
    second = drive_sync(direction="pull", local_root=stage, state_only=True, runner=_runner, sleep_fn=lambda _s: None)
    assert not any(c[1:3] == ["readonly", "search"] for c in commands)
    assert not any(c[1:3] == ["readonly", "download"] for c in commands)
    assert second["skipped_cached_count"] == 1
    assert second["transferred_count"] == 0

    commands.clear()
    (stage / "locks" / "lock_test.lpdflock").write_bytes(b"lock-bytes")
    scoped_push = drive_sync(
        direction="push",
        local_root=stage,
        subfolders=["locks"],
        dry_run=True,
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert scoped_push["subfolders"] == ["locks"]
    assert scoped_push["transferred_files"] == ["locks/lock_test.lpdf" + "lock"]
    assert not any(c[1:3] == ["readonly", "search"] for c in commands)


def test_synthetic_vs_production_isolation_blocks_contamination(tmp_path: Path) -> None:
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None
    key = generate_trip_key()

    # Build a synthetic op record
    synth_snap = tmp_path / "synth.lpdfcld"
    export_snapshot(output_path=synth_snap, key_material=key, synthetic_test=True, honorarios_root=honorarios_repo)
    ops_dir = tmp_path / "ops"
    synth_rt = tmp_path / "synth_rt"
    hydrate_session(runtime_dir=synth_rt, snapshot_path=synth_snap, ops_dir=ops_dir, key_material=key, honorarios_repo=honorarios_repo)

    pt_pdf = _create_digital_pdf(tmp_path / "synthetic_notice.pdf", [["Processo 999/26.0SYNTH"]])
    run_cloud_translate(
        runtime_dir=synth_rt,
        input_path=pt_pdf,
        target_lang=TargetLang.AR,
        outdir=tmp_path / "synth_out",
        ops_dir=ops_dir,
        deliverables_dir=tmp_path / "deliverables",
        key_material=key,
        workers=1,
        workflow_factory=lambda: TranslationWorkflow(
            client=_FakeTranslationClient(TargetLang.AR),
            environment_loader=lambda: None,
            ocr_engine_factory=lambda *a, **kw: _FakeOcrEngine(),
        ),
    )

    # Create a non-synthetic (production-flagged) snapshot
    t_app = tmp_path / "prod_t"
    t_app.mkdir()
    (t_app / "settings.json").write_text('{"translation_provider": "gemini"}', encoding="utf-8")
    h_root = tmp_path / "prod_h"
    (h_root / "data").mkdir(parents=True)
    (h_root / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (h_root / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    prod_snap = tmp_path / "prod.lpdfcld"
    export_snapshot(
        output_path=prod_snap,
        key_material=key,
        translate_appdata_dir=t_app,
        honorarios_root=h_root,
        synthetic_test=False,
    )

    with pytest.raises(CloudOpsError, match="Refusing to replay synthetic test operation"):
        hydrate_session(
            runtime_dir=tmp_path / "prod_rt",
            snapshot_path=prod_snap,
            ops_dir=ops_dir,
            key_material=key,
            honorarios_repo=honorarios_repo,
        )

    blocked = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=t_app,
        honorarios_root=h_root,
        deliverables_dir=tmp_path / "deliverables",
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=False,
    )
    assert blocked["status"] == "conflict"
    assert blocked["applied"] is False
    assert any("synthetic test operation" in msg for msg in blocked["conflicts"])


def test_honorarios_manual_sent_status_update_persists_and_reconciles_safely(tmp_path: Path) -> None:
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None
    key = generate_trip_key()
    snap = tmp_path / "snap.lpdfcld"
    export_snapshot(output_path=snap, key_material=key, synthetic_test=True, honorarios_root=honorarios_repo)

    ops_dir = tmp_path / "ops"
    pending_dir = tmp_path / "pending"
    deliverables_dir = tmp_path / "deliverables"
    rt1 = tmp_path / "rt1"
    hydrate_session(
        runtime_dir=rt1,
        snapshot_path=snap,
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )

    intake_json = tmp_path / "intake.json"
    intake_json.write_text(
        json.dumps(
            {
                "case_number": "117/26.0SYNTH",
                "service_date": "2026-11-10",
                "service_date_source": "user_confirmed",
                "addressee": "Exmo. Sr. Procurador da República\nExample Court",
                "payment_entity": "Example Court",
                "service_entity": "Example Court",
                "service_entity_type": "court",
                "entities_differ": False,
                "service_place": "Example Court",
                "claim_interpreting": True,
                "claim_transport": False,
                "closing_city": "Example City",
                "closing_date": "2026-11-11",
                "recipient_email": "court@" + "tribunais.org.pt",
            }
        ),
        encoding="utf-8",
    )
    prep = run_cloud_honorarios(
        subcommand="prepare",
        runtime_dir=rt1,
        cli_args=["--intake", str(intake_json)],
        pending_dir=pending_dir,
        deliverables_dir=deliverables_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    rec = run_cloud_honorarios(
        subcommand="record-cloud-op",
        runtime_dir=rt1,
        cli_args=["--payload", prep["handoffs"][0]["payload_path"], "--delivery-stage", "generated"],
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        deliverables_dir=deliverables_dir,
        pending_operation_id=prep["pending_operation_id"],
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert rec["cloud_delivery_stage"] == "generated"

    # Never infer sent without explicit --user-confirmed-sent
    with pytest.raises(CloudOpsError, match="--user-confirmed-sent"):
        run_cloud_honorarios(
            subcommand="mark-delivery-status",
            runtime_dir=rt1,
            cli_args=["--case-number", "117/26.0SYNTH", "--stage", "manual_sent"],
            ops_dir=ops_dir,
            key_material=key,
            honorarios_repo=honorarios_repo,
        )

    # Mark drafted first (stays unsent), then explicit user-confirmed manual_sent
    upd_draft = run_cloud_honorarios(
        subcommand="mark-delivery-status",
        runtime_dir=rt1,
        cli_args=["--case-number", "117/26.0SYNTH", "--stage", "drafted"],
        ops_dir=ops_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert upd_draft["cloud_delivery_stage"] == "drafted"
    assert upd_draft["ledger_status"] == "active"

    upd_sent = run_cloud_honorarios(
        subcommand="mark-delivery-status",
        runtime_dir=rt1,
        cli_args=[
            "--case-number",
            "117/26.0SYNTH",
            "--stage",
            "manual_sent",
            "--user-confirmed-sent",
            "--sent-date",
            "2026-11-12",
        ],
        ops_dir=ops_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert upd_sent["cloud_delivery_stage"] == "manual_sent"
    assert upd_sent["ledger_status"] == "sent"
    assert upd_sent["user_confirmed_sent"] is True

    # Fresh session hydrates updated sent status cleanly
    rt2 = tmp_path / "rt2"
    hyd2 = hydrate_session(
        runtime_dir=rt2,
        snapshot_path=snap,
        ops_dir=ops_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    assert hyd2["ops_replayed"] == 3
    rt2_log = json.loads((rt2 / "honorarios" / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))
    assert len(rt2_log) == 1
    assert rt2_log[0]["status"] == "sent"
    assert rt2_log[0]["sent_date"] == "2026-11-12"

    # Tampered manual_sent op without user_confirmed_sent=True fails reconcile-return closed
    spoof_path = ops_dir / "op_99999999T000000Z_hon-spoof.lpdfop"
    spoof_path.write_bytes(
        cloud_ops.encrypt_blob(
            json.dumps(
                {
                    "schema_version": 1,
                    "operation_id": "hon-spoof",
                    "created_at": "2026-11-12T10:00:00Z",
                    "module": "honorarios",
                    "action": "status_update",
                    "cloud_delivery_stage": "manual_sent",
                    "user_confirmed_sent": False,
                    "duplicate_index_entries": [],
                    "draft_log_entries": [],
                    "deliverables": [],
                }
            ).encode("utf-8"),
            magic=OP_MAGIC,
            key_material=key,
        )
    )
    conflict = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t",
        honorarios_root=tmp_path / "win_h",
        deliverables_dir=deliverables_dir,
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert conflict["status"] == "conflict"
    spoof_path.unlink()

    # Clean reconcile applies into Windows ledgers preserving sent status and zero duplicates on repeat
    win_h = tmp_path / "win_h"
    (win_h / "data").mkdir(parents=True)
    (win_h / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (win_h / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    applied = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t",
        honorarios_root=win_h,
        deliverables_dir=deliverables_dir,
        deliverables_dest=tmp_path / "win_deliv",
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert applied["status"] == "applied"
    win_log = json.loads((win_h / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))
    assert len(win_log) == 1
    assert win_log[0]["status"] == "sent"
    assert win_log[0]["sent_date"] == "2026-11-12"

    repeat = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t",
        honorarios_root=win_h,
        deliverables_dir=deliverables_dir,
        deliverables_dest=tmp_path / "win_deliv",
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert repeat["pending_ops"] == 0
    assert len(json.loads((win_h / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))) == 1


def test_gmail_guard_intake_reply_draft_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cloud_ops.shutil, "which", lambda name: "/opt/antigravity/bin/gmail" if name == "gmail" else None)

    for forbidden in (
        ["mutate", "send", "--to", "x@example.invalid"],
        ["mutate", "send-draft", "r-1"],
        ["mutate", "reply", "--message", "m-1"],
        ["mutate", "forward", "m-1", "x@example.invalid"],
        ["mutate", "trash", "m-1"],
        ["mutate", "delete-draft", "r-1"],
        ["mutate", "archive", "m-1"],
        ["mutate", "update-draft", "r-1"],
        ["send", "--to", "x@example.invalid"],
    ):
        with pytest.raises(CloudOpsError, match="Forbidden Gmail CLI operation"):
            cloud_ops._run_gmail(forbidden, runner=lambda *_a, **_k: pytest.fail("must not spawn subprocess"))

    pdf_bytes = _create_digital_pdf(tmp_path / "source_src.pdf", [["Notificação Processo 201/26.0SYNTH"]]).read_bytes()
    docx_path = tmp_path / "translated_AR.docx"
    docx_path.write_bytes(b"PK\x03\x04synthetic-docx-content")

    drafts_store: list[dict[str, Any]] = []
    called_envs: list[dict[str, str]] = []
    called_cmds: list[list[str]] = []

    def _runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        called_cmds.append(cmd)
        called_envs.append(dict(kwargs.get("env") or {}))
        assert cmd[1:3] == ["--legacy-mode", "banned"]
        sub = cmd[3:]
        if sub[:2] == ["readonly", "search"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"messages": [{"id": "msg-intake-1"}]}), stderr="")
        if sub[:2] == ["readonly", "get"] and sub[2] == "msg-intake-1":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "msg-intake-1",
                        "threadId": "thr-intake-1",
                        "labelIds": ["INBOX"],
                        "payload": {
                            "headers": [
                                {"name": "From", "value": "Tribunal Exemplo <court@example.invalid>"},
                                {"name": "To", "value": "translator@example.invalid"},
                                {"name": "Subject", "value": "Pedido de Tradução 201/26.0SYNTH"},
                                {"name": "Date", "value": "Sun, 06 Dec 2026 09:00:00 +0000"},
                            ],
                            "parts": [
                                {
                                    "filename": "notificacao_201.pdf",
                                    "mimeType": "application/pdf",
                                    "body": {"attachmentId": "att-pdf-1", "size": len(pdf_bytes)},
                                }
                            ],
                        },
                    }
                ),
                stderr="",
            )
        if sub[:2] == ["readonly", "download-attachment"]:
            out_file = Path(sub[4])
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(pdf_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout="Downloaded", stderr="")
        if sub[:2] == ["readonly", "drafts"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"drafts": [{"id": d["id"]} for d in drafts_store]}),
                stderr="",
            )
        if sub[:2] == ["readonly", "get-draft"]:
            did = sub[2]
            match = next((d for d in drafts_store if d["id"] == did), None)
            if not match:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="404 Not Found")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(match), stderr="")
        if sub[:2] == ["mutate", "create-draft"]:
            body_file = Path(sub[sub.index("--body-file") + 1])
            body_text = body_file.read_text(encoding="utf-8")
            assert "Bom dia," in body_text
            assert "Envio em anexo a tradução solicitada." in body_text
            assert "Synthetic Translator Name" in body_text
            att_name = Path(sub[sub.index("--file") + 1]).name
            draft_obj = {
                "id": "r-reply-1",
                "message": {
                    "id": "m-reply-1",
                    "threadId": "thr-intake-1",
                    "labelIds": ["DRAFT"],
                    "payload": {
                        "headers": [
                            {"name": "To", "value": "court@example.invalid"},
                            {"name": "Subject", "value": "Re: Pedido de Tradução 201/26.0SYNTH"},
                        ],
                        "parts": [{"filename": att_name, "body": {"size": docx_path.stat().st_size}}],
                    },
                },
            }
            drafts_store.append(draft_obj)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(draft_obj), stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    rt = tmp_path / "rt_gmail"
    (rt / "honorarios" / "config").mkdir(parents=True)
    (rt / "honorarios" / "config" / "profile.json").write_text(
        json.dumps({"name": "Synthetic Translator Name"}), encoding="utf-8"
    )

    listed = cloud_ops.gmail_intake_list(query="has:attachment", max_results=5, runner=_runner, sleep_fn=lambda _s: None)
    assert listed["count"] == 1
    assert listed["messages"][0]["attachments"][0]["is_translatable"] is True
    assert all(env.get("AGY_UNATTENDED") == "1" for env in called_envs)

    downloaded = cloud_ops.gmail_download_attachment(
        runtime_dir=rt,
        message_id="msg-intake-1",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert Path(downloaded["local_path"]).is_file()
    assert downloaded["sha256"] == cloud_ops._sha256_bytes(pdf_bytes)

    reply1 = cloud_ops.gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=docx_path,
        message_id="msg-intake-1",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert reply1["status"] == "created"
    assert reply1["reused_existing_draft"] is False
    assert reply1["draft_id"] == "r-reply-1"
    assert reply1["verified_attachments"] == [docx_path.name]

    # Retry must reuse existing draft instead of calling create-draft again
    create_count_before = sum(1 for c in called_cmds if c[3:5] == ["mutate", "create-draft"])
    reply2 = cloud_ops.gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=docx_path,
        message_id="msg-intake-1",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    create_count_after = sum(1 for c in called_cmds if c[3:5] == ["mutate", "create-draft"])
    assert create_count_after == create_count_before
    assert reply2["status"] == "reused_existing_draft"
    assert reply2["reused_existing_draft"] is True
    assert reply2["draft_id"] == "r-reply-1"

    cleaned = cleanup_session(rt)
    assert "gmail_intake" in cleaned["removed"]
    assert not (rt / "gmail_intake").exists()

    # Verify stale/rotated attachmentId still succeeds when --filename is supplied OR on a single-PDF message
    downloaded_with_stale_id_and_name = cloud_ops.gmail_download_attachment(
        runtime_dir=rt,
        message_id="msg-intake-1",
        attachment_id="rotated-stale-att-id",
        filename="notificacao_201.pdf",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert Path(downloaded_with_stale_id_and_name["local_path"]).is_file()

    downloaded_single_pdf_rotated = cloud_ops.gmail_download_attachment(
        runtime_dir=rt,
        message_id="msg-intake-1",
        attachment_id="rotated-stale-att-id",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert downloaded_single_pdf_rotated["filename"] == "notificacao_201.pdf"
    assert Path(downloaded_single_pdf_rotated["local_path"]).is_file()
    cleanup_session(rt)


def test_gmail_honorarios_draft_dedup_sent_verification_and_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloud_ops.shutil, "which", lambda name: "/opt/antigravity/bin/gmail" if name == "gmail" else None)
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None
    key = generate_trip_key()
    snap = tmp_path / "snap.lpdfcld"
    export_snapshot(output_path=snap, key_material=key, synthetic_test=True, honorarios_root=honorarios_repo)

    ops_dir = tmp_path / "ops"
    pending_dir = tmp_path / "pending"
    deliverables_dir = tmp_path / "deliverables"
    rt1 = tmp_path / "rt1"
    hydrate_session(
        runtime_dir=rt1,
        snapshot_path=snap,
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )

    def _prepare_case(case_no: str, date_str: str) -> dict[str, Any]:
        intake_path = tmp_path / f"{case_no.replace('/', '_')}.json"
        intake_path.write_text(
            json.dumps(
                {
                    "case_number": case_no,
                    "service_date": date_str,
                    "service_date_source": "user_confirmed",
                    "addressee": "Exmo. Sr. Procurador da República\nExample Court",
                    "payment_entity": "Example Court",
                    "service_entity": "Example Court",
                    "service_entity_type": "court",
                    "entities_differ": False,
                    "service_place": "Example Court",
                    "claim_interpreting": True,
                    "claim_transport": False,
                    "closing_city": "Example City",
                    "closing_date": date_str,
                    "recipient_email": "court@" + "tribunais.org.pt",
                }
            ),
            encoding="utf-8",
        )
        res_prep = run_cloud_honorarios(
            subcommand="prepare",
            runtime_dir=rt1,
            cli_args=["--intake", str(intake_path)],
            pending_dir=pending_dir,
            deliverables_dir=deliverables_dir,
            key_material=key,
            honorarios_repo=honorarios_repo,
        )
        assert res_prep["status"] == "prepared", res_prep
        return res_prep

    prep_verified = _prepare_case("211/26.0SYNTH", "2026-11-20")
    prep_ambig = _prepare_case("212/26.0SYNTH", "2026-11-21")
    prep_draft = _prepare_case("213/26.0SYNTH", "2026-11-22")
    prep_missing = _prepare_case("214/26.0SYNTH", "2026-11-23")
    prep_gen_only = _prepare_case("215/26.0SYNTH", "2026-11-24")

    # Record prep_gen_only without creating a Gmail draft yet (generated_pdf_only)
    run_cloud_honorarios(
        subcommand="record-cloud-op",
        runtime_dir=rt1,
        cli_args=["--payload", prep_gen_only["handoffs"][0]["payload_path"], "--delivery-stage", "generated"],
        ops_dir=ops_dir,
        pending_dir=pending_dir,
        deliverables_dir=deliverables_dir,
        pending_operation_id=prep_gen_only["pending_operation_id"],
        key_material=key,
        honorarios_repo=honorarios_repo,
    )

    drafts_db: dict[str, dict[str, Any]] = {}
    sent_db: dict[str, tuple[dict[str, Any], dict[str, bytes]]] = {}
    create_calls = 0

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal create_calls
        sub = cmd[3:]
        if sub[:2] == ["readonly", "drafts"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"drafts": [{"id": did} for did in drafts_db]}),
                stderr="",
            )
        if sub[:2] == ["readonly", "get-draft"]:
            did = sub[2]
            if did not in drafts_db:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="404 Not Found")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(drafts_db[did]), stderr="")
        if sub[:2] == ["mutate", "create-draft"]:
            create_calls += 1
            to_val = sub[sub.index("--to") + 1]
            subj_val = sub[sub.index("--subject") + 1]
            att_path = Path(sub[sub.index("--file") + 1])
            did = f"r-real-{create_calls}"
            mid = f"m-real-{create_calls}"
            tid = f"t-real-{create_calls}"
            draft_obj = {
                "id": did,
                "message": {
                    "id": mid,
                    "threadId": tid,
                    "labelIds": ["DRAFT"],
                    "payload": {
                        "headers": [
                            {"name": "To", "value": to_val},
                            {"name": "Subject", "value": subj_val},
                        ],
                        "parts": [{"filename": att_path.name, "body": {"size": att_path.stat().st_size}}],
                    },
                },
            }
            drafts_db[did] = draft_obj
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(draft_obj), stderr="")
        if sub[:2] == ["readonly", "search"]:
            rows = [{"id": mid} for mid in sent_db]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"messages": rows}), stderr="")
        if sub[:2] == ["readonly", "get"]:
            mid = sub[2]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(sent_db[mid][0]), stderr="")
        if sub[:2] == ["readonly", "download-attachment"]:
            mid, att_id, out_path = sub[2], sub[3], Path(sub[4])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(sent_db[mid][1][att_id])
            return subprocess.CompletedProcess(cmd, 0, stdout="Downloaded", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    created_drafts: list[dict[str, Any]] = []
    for prep in (prep_verified, prep_ambig, prep_draft, prep_missing):
        res = cloud_ops.gmail_create_honorarios_draft(
            runtime_dir=rt1,
            payload_path=Path(prep["handoffs"][0]["payload_path"]),
            ops_dir=ops_dir,
            pending_dir=pending_dir,
            deliverables_dir=deliverables_dir,
            pending_operation_id=prep["pending_operation_id"],
            key_material=key,
            honorarios_repo=honorarios_repo,
            runner=_runner,
            sleep_fn=lambda _s: None,
        )
        assert res["status"] == "created"
        assert res["draft_id"].startswith("r-real-")
        assert res["draft_only"] is True
        assert res["send_allowed"] is False
        created_drafts.append(res)

    # Retrying gmail_create_honorarios_draft must reuse existing draft and not duplicate!
    retried = cloud_ops.gmail_create_honorarios_draft(
        runtime_dir=rt1,
        payload_path=Path(prep_verified["handoffs"][0]["payload_path"]),
        ops_dir=ops_dir,
        deliverables_dir=deliverables_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert retried["status"] == "reused_existing_draft"
    assert retried["reused_existing_draft"] is True
    assert retried["draft_id"] == created_drafts[0]["draft_id"]
    assert create_calls == 4

    # Simulate Gmail state before verification:
    # 1) prep_verified sent with EXACT PDF bytes
    ver_pdf_path = Path(prep_verified["items"][0]["pdf_path"])
    drafts_db.pop(created_drafts[0]["draft_id"])
    sent_db["sent-exact-211"] = (
        {
            "id": "sent-exact-211",
            "threadId": created_drafts[0]["thread_id"],
            "labelIds": ["SENT"],
            "internalDate": str(int(1795600000 * 1000)),
            "payload": {
                "headers": [
                    {"name": "To", "value": "court@tribunais.org.pt"},
                    {"name": "Subject", "value": prep_verified["items"][0]["subject"]},
                ],
                "parts": [
                    {
                        "filename": ver_pdf_path.name,
                        "mimeType": "application/pdf",
                        "body": {"attachmentId": "att-sent-211", "size": ver_pdf_path.stat().st_size},
                    }
                ],
            },
        },
        {"att-sent-211": ver_pdf_path.read_bytes()},
    )
    # 2) prep_ambig sent metadata match ONLY (different PDF bytes -> ambiguous)
    ambig_pdf_path = Path(prep_ambig["items"][0]["pdf_path"])
    drafts_db.pop(created_drafts[1]["draft_id"])
    sent_db["sent-ambig-212"] = (
        {
            "id": "sent-ambig-212",
            "threadId": created_drafts[1]["thread_id"],
            "labelIds": ["SENT"],
            "internalDate": str(int(1795600100 * 1000)),
            "payload": {
                "headers": [
                    {"name": "To", "value": "court@tribunais.org.pt"},
                    {"name": "Subject", "value": prep_ambig["items"][0]["subject"]},
                ],
                "parts": [
                    {
                        "filename": ambig_pdf_path.name,
                        "mimeType": "application/pdf",
                        "body": {"attachmentId": "att-ambig-212", "size": 12},
                    }
                ],
            },
        },
        {"att-ambig-212": b"%PDF-altered"},
    )
    # 3) prep_draft still sits in drafts_db (`existing_gmail_draft`)
    # 4) prep_missing vanished from drafts_db with NO Sent email (`missing_draft_unverified`)
    drafts_db.pop(created_drafts[3]["draft_id"])

    verified = cloud_ops.gmail_verify_sent(
        runtime_dir=rt1,
        apply=True,
        ops_dir=ops_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    by_case = {item["case_number"]: item for item in verified["items"]}
    assert by_case["211/26.0SYNTH"]["verification_state"] == "independently_verified_sent"
    assert by_case["211/26.0SYNTH"]["sent_message_id"] == "sent-exact-211"
    assert by_case["212/26.0SYNTH"]["verification_state"] == "ambiguous_sent_candidate"
    assert by_case["212/26.0SYNTH"]["ask_user_confirmation"] is True
    assert by_case["213/26.0SYNTH"]["verification_state"] == "existing_gmail_draft"
    assert by_case["214/26.0SYNTH"]["verification_state"] == "missing_draft_unverified"
    assert by_case["215/26.0SYNTH"]["verification_state"] == "generated_pdf_only"
    assert verified["counts"]["independently_verified_sent"] == 1
    assert verified["counts"]["ambiguous_sent_candidate"] == 1
    assert verified["counts"]["existing_gmail_draft"] == 1
    assert verified["counts"]["missing_draft_unverified"] == 1
    assert verified["counts"]["generated_pdf_only"] == 1

    # Fresh session hydrates exact verified_sent status while keeping ambiguous/missing drafts active (not sent)
    rt2 = tmp_path / "rt2"
    hydrate_session(
        runtime_dir=rt2,
        snapshot_path=snap,
        ops_dir=ops_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    rt2_log = {row["case_number"]: row for row in json.loads((rt2 / "honorarios" / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))}
    assert rt2_log["211/26.0SYNTH"]["status"] == "sent"
    assert rt2_log["211/26.0SYNTH"]["verification_method"] == "gmail_sent_exact_attachments"
    assert rt2_log["212/26.0SYNTH"]["status"] == "active"
    assert rt2_log["214/26.0SYNTH"]["status"] == "active"

    # Reconcile back into isolated Windows storage idempotently
    win_h = tmp_path / "win_h_gmail"
    (win_h / "data").mkdir(parents=True)
    (win_h / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (win_h / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    rec_applied = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t_gmail",
        honorarios_root=win_h,
        deliverables_dir=deliverables_dir,
        deliverables_dest=tmp_path / "win_deliv_gmail",
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert rec_applied["status"] == "applied"
    win_log = {row["case_number"]: row for row in json.loads((win_h / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))}
    assert win_log["211/26.0SYNTH"]["status"] == "sent"
    assert win_log["211/26.0SYNTH"]["sent_message_id"] == "sent-exact-211"
    assert win_log["212/26.0SYNTH"]["status"] == "active"
    assert win_log["214/26.0SYNTH"]["status"] == "active"
    repeat_rec = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t_gmail",
        honorarios_root=win_h,
        deliverables_dir=deliverables_dir,
        deliverables_dest=tmp_path / "win_deliv_gmail",
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert repeat_rec["pending_ops"] == 0


def test_gmail_hardening_no_mutate_retry_claimed_ambiguous_and_deliverable_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify non-idempotent mutate calls are not retried, claimed Sent messages are ambiguous, and drive_sync updates changed deliverables."""
    monkeypatch.setattr(
        cloud_ops.shutil,
        "which",
        lambda name: f"/opt/antigravity/bin/{name}" if name in {"gmail", "gdrive"} else None,
    )
    key = generate_trip_key()
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None

    # 1. mutate create-draft must NOT retry blindly on 502 (prevents duplicate drafts)
    mutate_attempts = 0

    def _mutate_502_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal mutate_attempts
        mutate_attempts += 1
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 502 Bad Gateway")

    proc = cloud_ops._run_gmail(["mutate", "create-draft", "--to", "a@example.com"], runner=_mutate_502_runner, sleep_fn=lambda _s: None)
    assert proc.returncode == 1
    assert mutate_attempts == 1

    # 2. gmail_verify_sent requires --ops-dir with --apply
    rt = tmp_path / "rt"
    (rt / "honorarios" / "data").mkdir(parents=True)
    (rt / "honorarios" / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    with pytest.raises(CloudOpsError, match="--ops-dir is required"):
        cloud_ops.gmail_verify_sent(runtime_dir=rt, apply=True)

    # 3. Single exact-hash Sent match already claimed by an earlier record reports ambiguous_sent_candidate (not missing_draft_unverified)
    shared_bytes = b"%PDF-1.4 shared synthetic bytes"
    shared_sha = cloud_ops._sha256_bytes(shared_bytes)
    (rt / "honorarios" / "data" / "gmail-draft-log.json").write_text(
        json.dumps(
            [
                {
                    "draft_id": "r-claimed",
                    "case_number": "301/26.0SYNTH",
                    "service_date": "2026-12-01",
                    "recipient": "court@tribunais.org.pt",
                    "status": "sent",
                    "verification_method": "gmail_sent_exact_attachments",
                    "sent_message_id": "sent-shared-1",
                    "pdf_sha256": shared_sha,
                    "pdf": "301.pdf",
                },
                {
                    "draft_id": "r-second",
                    "case_number": "302/26.0SYNTH",
                    "service_date": "2026-12-01",
                    "recipient": "court@tribunais.org.pt",
                    "status": "active",
                    "pdf_sha256": shared_sha,
                    "pdf": "301.pdf",
                },
            ]
        ),
        encoding="utf-8",
    )

    def _claimed_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[3:]
        if sub[:2] == ["readonly", "search"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "sent-shared-1"}]), stderr="")
        if sub[:2] == ["readonly", "get"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "sent-shared-1",
                        "threadId": "thr-shared",
                        "labelIds": ["SENT"],
                        "internalDate": str(int(1795600000 * 1000)),
                        "payload": {
                            "headers": [
                                {"name": "To", "value": "court@tribunais.org.pt"},
                                {"name": "Subject", "value": "Requerimento de honorários"},
                            ],
                            "parts": [{"filename": "301.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-1", "size": len(shared_bytes)}}],
                        },
                    }
                ),
                stderr="",
            )
        if sub[:2] == ["readonly", "download-attachment"]:
            out_p = Path(sub[4])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(shared_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    res = cloud_ops.gmail_verify_sent(
        runtime_dir=rt,
        case_number="302/26.0SYNTH",
        runner=_claimed_runner,
        sleep_fn=lambda _s: None,
    )
    assert res["items"][0]["verification_state"] == "ambiguous_sent_candidate"
    assert res["items"][0]["ask_user_confirmation"] is True

    # 4. drive_sync push updates changed deliverables instead of silently skipping by filename
    drive_local = tmp_path / "drive_local"
    (drive_local / "deliverables").mkdir(parents=True)
    deliv_file = drive_local / "deliverables" / "doc_AR.docx"
    deliv_file.write_bytes(b"v1-docx-content")
    updates: list[str] = []
    remote_size = len(b"v1-docx-content")

    def _drive_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal remote_size
        sub = cmd[1:]
        if sub[:2] == ["readonly", "search"]:
            name_q = sub[3] if len(sub) > 3 else ""
            if "deliverables" in sub:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "deliv-1", "name": "deliverables", "mimeType": "application/vnd.google-apps.folder"}]), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "root-1", "name": name_q or "LegalPDF-Cloud-Ops", "mimeType": "application/vnd.google-apps.folder"}]), stderr="")
        if sub[:2] == ["readonly", "ls"]:
            fid = sub[2]
            if fid == "root-1":
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "deliv-1", "name": "deliverables", "mimeType": "application/vnd.google-apps.folder"}]), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "file-1", "name": "doc_AR.docx", "size": str(remote_size)}]), stderr="")
        if sub[:2] == ["mutate", "update"]:
            updates.append(sub[2])
            remote_size = Path(sub[3]).stat().st_size
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": "file-1"}), stderr="")
        raise AssertionError(f"Unexpected gdrive cmd: {cmd}")

    # Fresh session lacking md5Checksum and .drive_sync_state.json must NOT blindly skip on filename+size alone;
    # warm session with matching .drive_sync_state.json skips unchanged files; modified file (even same length!) triggers update.
    cloud_ops.drive_sync(local_root=drive_local, direction="push", subfolders=["deliverables"], runner=_drive_runner, sleep_fn=lambda _s: None)
    assert updates == ["file-1"]  # fresh session updates rather than trusting filename+size alone
    cloud_ops.drive_sync(local_root=drive_local, direction="push", subfolders=["deliverables"], runner=_drive_runner, sleep_fn=lambda _s: None)
    assert updates == ["file-1"]  # warm session with sync state skips unchanged bytes safely
    deliv_file.write_bytes(b"v2-regenerated-longer-docx-content")
    cloud_ops.drive_sync(local_root=drive_local, direction="push", subfolders=["deliverables"], runner=_drive_runner, sleep_fn=lambda _s: None)
    assert updates == ["file-1", "file-1"]  # modified deliverable updated on Drive

    # 5. reconcile_return requires --deliverables-dir when applying ops that reference deliverables
    ops_dir = tmp_path / "ops_req"
    cloud_ops._write_op_record(
        ops_dir,
        {
            "schema_version": 1,
            "operation_id": "tr-req-deliv",
            "created_at": cloud_ops._utc_now_iso(),
            "module": "translate",
            "synthetic_test": True,
            "output_docx_filename": "doc_AR.docx",
            "output_docx_sha256": cloud_ops._sha256_bytes(b"abc"),
            "reconciled_job_row": {"run_id": "r1", "target_lang": "AR"},
        },
        key_material=key,
    )
    win_h = tmp_path / "win_h_req"
    (win_h / "data").mkdir(parents=True)
    (win_h / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (win_h / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    miss_deliv = cloud_ops.reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t_req",
        honorarios_root=win_h,
        deliverables_dir=None,
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert miss_deliv["status"] == "conflict"
    assert any("--deliverables-dir is required" in c for c in miss_deliv["conflicts"])


def test_cloud_ops_wires_semantic_review_policy_surfaces_and_blocks_unapproved_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    assert "gemini_semantic_review_policy" in cloud_ops.TRANSLATE_SETTINGS_ALLOWLIST

    files, _ = cloud_ops._synthetic_snapshot_files()
    synth_settings = json.loads(files["translate/settings.json"].decode("utf-8"))
    assert synth_settings["settings_schema_version"] == 11
    assert synth_settings["gemini_semantic_review_policy"] == "standard"

    cfg = cloud_ops._build_run_config_from_settings(
        settings={**synth_settings, "gemini_semantic_review_policy": "maximum"},
        input_path=tmp_path / "doc.pdf",
        outdir=tmp_path / "out",
        target_lang=TargetLang.AR,
    )
    assert cfg.gemini_semantic_review_policy == "maximum"

    rt = tmp_path / "rt"
    (rt / "appdata" / "LegalPDFTranslate").mkdir(parents=True)
    (rt / "appdata" / "LegalPDFTranslate" / "settings.json").write_text(
        json.dumps({"gemini_semantic_review_policy": "enhanced"}),
        encoding="utf-8",
    )
    src_pdf = tmp_path / "src_sem.pdf"
    src_pdf.write_bytes(b"%PDF-1.4")
    outdir = tmp_path / "out_sem"
    outdir.mkdir()
    docx = outdir / "src_sem_AR.docx"
    docx.write_bytes(b"fake-docx")
    run_dir = outdir / "src_sem_AR_run"
    run_dir.mkdir()
    run_summary_path = run_dir / "run_summary.json"
    run_summary_path.write_text(
        json.dumps(
            {
                "run_id": "run-sem-block-1",
                "selected_pages_count": 1,
                "quality_verification": {
                    "semantic_review_status": "verification_failed",
                    "critical_unresolved_count": 1,
                    "critical_delivery_block": True,
                    "delivery_ready": False,
                    "warnings": [{"warning_id": "qw_crit_1", "severity": "critical"}],
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        cloud_ops,
        "validate_docx_structure",
        lambda *_a, **_kw: {"word_count": 42, "rtl_verified": True},
    )

    class _FakeWF:
        def run(self, run_cfg: RunConfig):
            assert run_cfg.gemini_semantic_review_policy == "enhanced"
            return SimpleNamespace(
                success=True,
                exit_code=0,
                error=None,
                failed_page=None,
                output_docx=docx,
                partial_docx=None,
                run_summary_path=run_summary_path,
                run_dir=run_dir,
                completed_pages=1,
            )

    result = cloud_ops.run_cloud_translate(
        runtime_dir=rt,
        input_path=src_pdf,
        target_lang=TargetLang.AR,
        outdir=outdir,
        workflow_factory=lambda: _FakeWF(),
    )
    assert result["critical_delivery_block"] is True
    assert result["delivery_ready"] is False
    assert result["quality_verification"]["semantic_review_status"] == "verification_failed"

    def _never_called_gmail(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("Gmail CLI must never be called when critical delivery is blocked")

    with pytest.raises(cloud_ops.CloudOpsError, match="blocked draft delivery"):
        cloud_ops.gmail_create_translate_reply_draft(
            runtime_dir=rt,
            docx_path=docx,
            to="court@tribunais.org.pt",
            subject="Traducao",
            runner=_never_called_gmail,
        )

    # Explicit override proceeds cleanly
    drafted = {"calls": 0}

    def _ok_gmail(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        drafted["calls"] += 1
        if "drafts" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if "create-draft" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"draft_id": "r-ov1", "message_id": "m-ov1"}), stderr="")
        if "get-draft" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "r-ov1",
                        "message": {
                            "id": "m-ov1",
                            "threadId": "t-ov1",
                            "payload": {
                                "headers": [
                                    {"name": "To", "value": "court@tribunais.org.pt"},
                                    {"name": "Subject", "value": "Traducao"},
                                ],
                                "parts": [{"filename": docx.name, "body": {"size": docx.stat().st_size}}],
                            },
                        },
                    }
                ),
                stderr="",
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    res_override = cloud_ops.gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=docx,
        to="court@tribunais.org.pt",
        subject="Traducao",
        run_summary_path=run_summary_path,
        allow_critical_quality_override=True,
        runner=_ok_gmail,
        sleep_fn=lambda _s: None,
    )
    assert res_override["status"] == "created"
    assert drafted["calls"] >= 2
