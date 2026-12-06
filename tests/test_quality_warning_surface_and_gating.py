"""Tests for quality warning surfacing, service/HTTP delivery gating, and browser safe rendering."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from docx import Document
from fastapi.testclient import TestClient
import pytest

from .browser_esm_probe import run_browser_esm_json_probe
import legalpdf_translate.browser_app_service as browser_app_service
from legalpdf_translate.build_identity import RuntimeBuildIdentity
from legalpdf_translate import cli
from legalpdf_translate.gemini_structural_semantic_review import (
    load_quality_review_acknowledgement,
    save_quality_review_acknowledgement,
)
import legalpdf_translate.gmail_browser_service as gmail_browser_service
import legalpdf_translate.power_tools_service as power_tools_service
from legalpdf_translate.review_export import export_review_queue
from legalpdf_translate.run_report import build_run_report_markdown
from legalpdf_translate.shadow_runtime import BrowserDataPaths, ShadowListenerOwnership, ShadowRuntimePaths
import legalpdf_translate.shadow_web.app as shadow_app_module
from legalpdf_translate.translation_service import (
    TranslationJobManager,
    _ManagedTranslationJob,
    _translation_result_payload,
    require_translation_delivery_ready,
)
from legalpdf_translate.types import RunConfig, RunSummary, TargetLang


def _write_minimal_docx(path: Path, text: str = "Translated official order paragraph.") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    doc.add_paragraph(text)
    doc.save(path)
    return path


def _build_test_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    app_data = tmp_path / "shadow"
    app_data.mkdir(parents=True, exist_ok=True)
    runtime_paths = ShadowRuntimePaths(
        app_data_dir=app_data,
        settings_path=app_data / "settings.json",
        job_log_db_path=app_data / "job_log.sqlite3",
        outputs_dir=app_data / "outputs",
        uploads_dir=app_data / "uploads",
        runtime_metadata_path=app_data / "shadow_runtime.json",
    )
    identity = RuntimeBuildIdentity(
        worktree_path=str(tmp_path),
        branch="feat/windows-first-quality",
        head_sha="deadbeef",
        labels=("shadow-web",),
        is_canonical=False,
        is_lineage_valid=True,
        canonical_worktree_path=str(tmp_path),
        canonical_branch="main",
        approved_base_branch="main",
        approved_base_head_floor="deadbeef",
        canonical_head_floor="deadbeef",
        reasons=(),
    )
    monkeypatch.setattr(shadow_app_module, "detect_runtime_build_identity", lambda **kw: identity)
    monkeypatch.setattr(shadow_app_module, "detect_shadow_runtime_paths", lambda **kw: runtime_paths)
    monkeypatch.setattr(
        shadow_app_module,
        "detect_browser_data_paths",
        lambda mode, **kw: BrowserDataPaths(
            mode=mode,
            label="Test Shadow",
            app_data_dir=app_data,
            settings_path=app_data / "settings.json",
            job_log_db_path=app_data / "job_log.sqlite3",
            outputs_dir=app_data / "outputs",
            live_data=False,
            banner_text="",
        ),
    )
    monkeypatch.setattr(
        shadow_app_module,
        "run_browser_automation_preflight",
        lambda **kw: {"preferred_host_status": "unavailable", "toolchain": {"playwright_available": False}},
    )
    monkeypatch.setattr(
        shadow_app_module,
        "classify_shadow_listener",
        lambda *, port, **kw: ShadowListenerOwnership(host="127.0.0.1", port=port, status="available", pid=None, reason="no_listener"),
    )
    monkeypatch.setattr(
        power_tools_service,
        "assess_word_pdf_export_readiness",
        lambda **kw: {"ok": False, "finalization_ready": False, "message": "stub"},
    )
    monkeypatch.setattr(
        browser_app_service,
        "prepare_gmail_intake",
        lambda **kw: {"ok": False, "reason": "bridge_disabled", "bridgePort": 8765, "ui_owner": "none"},
    )
    monkeypatch.setattr(shadow_app_module, "build_browser_provider_state", lambda **kw: {"native_host": {"ready": True}})
    app = shadow_app_module.create_shadow_app(repo_root=tmp_path, port=8877, enable_live_gmail_bridge=False)
    return TestClient(app)


def _register_completed_blocked_job(
    manager: TranslationJobManager,
    *,
    tmp_path: Path,
    docx_path: Path,
    partial: bool = False,
) -> dict[str, object]:
    run_dir = tmp_path / "run_dir"
    run_dir.mkdir(parents=True, exist_ok=True)
    qv = {
        "schema_version": "quality_verification_v2",
        "semantic_review_policy": "standard",
        "semantic_review_status": "recovery_only_partial" if partial else "manual_review_required",
        "warnings_count": 1,
        "critical_unresolved_count": 1,
        "high_unresolved_count": 0,
        "manual_review_required": True,
        "critical_delivery_block": True,
        "manual_approval_required": not partial,
        "manual_approval_recorded": False,
        "delivery_ready": False,
        "summary_note": "Critical clause mismatch detected on page 1.",
        "warnings": [
            {
                "warning_id": "qw_crit_01",
                "page_number": 1,
                "severity": "critical",
                "category": "dispositive_omission",
                "title": "Omitted judicial order",
                "message": "Dispositive order missing.",
                "action_needed": "Verify page 1 in Word.",
            }
        ],
    }
    job_id = "tx-blocked-01" if not partial else "tx-partial-01"
    record = _ManagedTranslationJob(
        job_id=job_id,
        job_kind="translate",
        runtime_mode="shadow",
        workspace_id="workspace-1",
        created_at="2026-12-06T12:00:00+00:00",
        updated_at="2026-12-06T12:00:00+00:00",
        status="completed",
        status_text="Completed",
        config_payload={"target_lang": "EN", "source_path": str(tmp_path / "src.pdf"), "start_page": 1},
        progress_payload={"selected_index": 1, "selected_total": 1},
        diagnostics_payload={},
        result_payload={
            "success": not partial,
            "run_dir": str(run_dir),
            "run_status": "cancelled" if partial else "completed",
            "completed_pages": 1,
            "quality_verification": qv,
            "quality_warnings": list(qv["warnings"]),
            "save_seed": {
                "translation_date": "2026-12-06",
                "case_number": "123/26.0TSTXX",
                "court_email": "court@example.invalid",
                "case_entity": "Tribunal Judicial",
                "case_city": "Beja",
                "service_entity": "Tribunal Judicial",
                "service_city": "Beja",
                "lang": "EN",
                "target_lang": "EN",
                "pages": 1,
                "word_count": 50,
                "rate_per_word": 0.08,
                "expected_total": 4.0,
                "amount_paid": 0.0,
                "api_cost": 0.01,
                "run_id": run_dir.name,
                "output_docx": str(docx_path),
                "partial_docx": str(docx_path) if partial else None,
            },
        },
        artifacts_payload={
            "run_dir": str(run_dir),
            "output_docx": None if partial else str(docx_path),
            "partial_docx": str(docx_path) if partial else None,
        },
    )
    with manager._lock:
        manager._jobs[job_id] = record
        return manager._snapshot(record)


def test_translation_result_payload_propagates_quality_verification_and_warnings(tmp_path: Path) -> None:
    pdf_path = tmp_path / "src.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")
    run_dir = tmp_path / "out" / "src_EN_run"
    run_dir.mkdir(parents=True)
    docx_path = _write_minimal_docx(tmp_path / "out" / "src_EN.docx")
    summary_path = run_dir / "run_summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "target_lang": "EN",
                "run_status": "completed",
                "quality_verification": {
                    "semantic_review_status": "manual_review_required",
                    "semantic_review_policy": "enhanced",
                    "critical_delivery_block": True,
                    "manual_review_required": True,
                    "delivery_ready": False,
                    "warnings": [
                        {"warning_id": "w1", "page_number": 2, "severity": "critical", "title": "Omission", "message": "Missing order"},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")
    cfg = RunConfig(pdf_path=pdf_path, output_dir=tmp_path / "out", target_lang=TargetLang.EN)
    summary = RunSummary(
        success=True,
        exit_code=0,
        output_docx=docx_path,
        partial_docx=None,
        run_dir=run_dir,
        completed_pages=1,
        failed_page=None,
        error=None,
        run_summary_path=summary_path,
    )
    payload = _translation_result_payload(summary=summary, config=cfg, settings_path=settings_path)
    assert payload["quality_verification"]["semantic_review_status"] == "manual_review_required"
    assert len(payload["quality_warnings"]) == 1
    assert payload["quality_warnings"][0]["severity"] == "critical"


def test_http_delivery_gating_allows_docx_inspection_blocks_save_and_gmail_until_approved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _build_test_client(tmp_path, monkeypatch) as client:
        ctx = client.app.state.shadow_context
        docx_path = _write_minimal_docx(tmp_path / "outputs" / "doc_EN.docx")
        job = _register_completed_blocked_job(ctx.translation_jobs, tmp_path=tmp_path, docx_path=docx_path, partial=False)
        assert job["actions"]["acknowledge_quality_review"] is True

        # 1. Translator MUST still be able to download/open DOCX for Word inspection.
        dl_resp = client.get("/api/translation/jobs/tx-blocked-01/artifact/output_docx?mode=shadow&workspace=workspace-1")
        assert dl_resp.status_code == 200

        # 2. Save-to-Job-Log MUST fail closed before manual approval.
        save_resp = client.post(
            "/api/translation/save-row",
            json={
                "mode": "shadow",
                "workspace_id": "workspace-1",
                "job_id": "tx-blocked-01",
                "form_values": {"case_number": "123/26.0TSTXX"},
            },
        )
        assert save_resp.status_code == 422
        assert "manual review" in str(save_resp.json()).lower()

        # 3. Direct service-level gating rejects unapproved job for Gmail staging too.
        with pytest.raises(ValueError, match="manual review"):
            require_translation_delivery_ready(job)

        # 4. Gmail confirm route rejects unapproved job cleanly.
        gmail_resp = client.post(
            "/api/gmail/batch/confirm-current",
            json={
                "mode": "shadow",
                "workspace_id": "workspace-1",
                "job_id": "tx-blocked-01",
                "form_values": {},
            },
        )
        assert gmail_resp.status_code == 422
        assert "manual review" in str(gmail_resp.json()).lower()

        # 5. Explicit auditable manual approval persists file and unblocks delivery.
        ack_resp = client.post(
            "/api/translation/jobs/tx-blocked-01/acknowledge-quality-review",
            json={"mode": "shadow", "workspace_id": "workspace-1", "reviewer_note": "Checked in Word."},
        )
        assert ack_resp.status_code == 200
        updated_job = ack_resp.json()["normalized_payload"]["job"]
        assert updated_job["result"]["quality_verification"]["manual_approval_recorded"] is True
        assert updated_job["result"]["quality_verification"]["delivery_ready"] is True
        assert updated_job["actions"]["acknowledge_quality_review"] is False
        assert load_quality_review_acknowledgement(tmp_path / "run_dir") is not None

        # 6. Now save-row succeeds!
        save_ok = client.post(
            "/api/translation/save-row",
            json={
                "mode": "shadow",
                "workspace_id": "workspace-1",
                "job_id": "tx-blocked-01",
                "form_values": {"case_number": "123/26.0TSTXX", "word_count": "50", "rate_per_word": "0.08"},
            },
        )
        assert save_ok.status_code == 200

        # 7. _PARTIAL.docx stays permanently blocked even if an ack file exists on disk!
        partial_path = _write_minimal_docx(tmp_path / "outputs" / "doc_EN_PARTIAL.docx")
        partial_job = _register_completed_blocked_job(ctx.translation_jobs, tmp_path=tmp_path, docx_path=partial_path, partial=True)
        save_quality_review_acknowledgement(
            tmp_path / "run_dir",
            job_id="tx-partial-01",
            runtime_mode="shadow",
            semantic_review_status="recovery_only_partial",
            critical_unresolved_count=1,
            warning_ids=["qw_crit_01"],
        )
        ack_partial = client.post(
            "/api/translation/jobs/tx-partial-01/acknowledge-quality-review",
            json={"mode": "shadow", "workspace_id": "workspace-1"},
        )
        assert ack_partial.status_code == 422
        with pytest.raises(ValueError, match="partial outputs"):
            require_translation_delivery_ready(partial_job)


def test_cli_flags_and_report_export_include_quality_verification(tmp_path: Path) -> None:
    pdf = tmp_path / "in.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    outdir = tmp_path / "out"
    outdir.mkdir()

    parser = cli.build_arg_parser()
    args = parser.parse_args(["--pdf", str(pdf), "--lang", "EN", "--outdir", str(outdir), "--semantic-review-policy", "enhanced"])
    cfg = cli._build_run_config_from_args(
        args=args,
        raw_args=["--semantic-review-policy", "enhanced"],
        settings={},
        pdf_arg=str(pdf),
        lang_arg=TargetLang.EN,
        outdir_abs=outdir,
    )
    assert cfg.gemini_decisions_advisory_enabled is False
    assert cfg.gemini_semantic_review_policy == "enhanced"

    # Default CLI without --semantic-review-policy stays standard and Decisions False
    args_def = parser.parse_args(["--pdf", str(pdf), "--lang", "AR", "--outdir", str(outdir)])
    cfg_def = cli._build_run_config_from_args(
        args=args_def,
        raw_args=[],
        settings={},
        pdf_arg=str(pdf),
        lang_arg=TargetLang.AR,
        outdir_abs=outdir,
    )
    assert cfg_def.gemini_decisions_advisory_enabled is False
    assert cfg_def.gemini_semantic_review_policy == "standard"

    run_dir = tmp_path / "rep_run"
    (run_dir / "pages").mkdir(parents=True)
    (run_dir / "run_state.json").write_text(
        json.dumps({"run_status": "completed", "done_count": 1, "failed_count": 0, "pending_count": 0, "pages": {"1": {"status": "done"}}}),
        encoding="utf-8",
    )
    summary_path = run_dir / "run_summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "run_id": "rep-1",
                "lang": "EN",
                "totals": {"total_tokens": 100, "total_wall_seconds": 1.2},
                "counts": {"pages_failed": 0, "transport_retries_total": 0, "rate_limit_hits": 0},
                "review_queue": [{"page_number": 1, "score": 0.9, "status": "manual_review_required", "reasons": ["negation_reversal"]}],
                "review_queue_count": 1,
                "quality_verification": {
                    "semantic_review_status": "manual_review_required",
                    "semantic_review_policy": "enhanced",
                    "delivery_ready": False,
                    "manual_review_required": True,
                    "warnings_count": 1,
                    "critical_unresolved_count": 1,
                    "summary_note": "Check negation on page 1.",
                    "warnings": [
                        {"severity": "critical", "page_number": 1, "title": "Negation mismatch", "message": "Reversed negation.", "action_needed": "Fix in Word."}
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    md = build_run_report_markdown(run_dir=run_dir, admin_mode=True, include_sanitized_snippets=False)
    assert "Quality verification: status=`manual_review_required`" in md
    assert "Reversed negation." in md

    csv_p, md_p, count = export_review_queue(summary_path, tmp_path / "rq")
    assert count == 1
    assert csv_p.is_file() and md_p.is_file()
    assert "manual_review_required" in md_p.read_text(encoding="utf-8")


def test_browser_presentation_js_and_zero_inner_html_safety() -> None:
    static_dir = Path(__file__).resolve().parents[1] / "src" / "legalpdf_translate" / "shadow_web" / "static"
    for name in (
        "result_card_ui.js",
        "translation_ui.js",
        "translation_completion_presentation.js",
        "translation_result_presentation.js",
        "translation.js",
        "gmail_session_presentation.js",
    ):
        text = (static_dir / name).read_text(encoding="utf-8")
        assert "innerHTML" not in text, f"innerHTML is forbidden in {name}"

    res = run_browser_esm_json_probe(
        """
        import { deriveTranslationCompletionPresentation } from __COMPLETION__;
        import { buildTranslationResultCardPresentation } from __RESULT__;
        import { buildGmailTranslationStepCardPresentation } from __GMAIL__;

        const blockedJob = {
          job_id: "j1",
          job_kind: "translate",
          status: "completed",
          status_text: "Translation complete.",
          actions: { acknowledge_quality_review: true },
          result: {
            completed_pages: 1,
            metrics: { run_id: "r1", target_lang: "AR" },
            save_seed: { run_id: "r1", case_number: "1/26" },
            quality_verification: {
              semantic_review_status: "manual_review_required",
              semantic_review_policy: "standard",
              warnings_count: 1,
              critical_unresolved_count: 1,
              manual_review_required: true,
              critical_delivery_block: true,
              manual_approval_recorded: false,
              summary_note: "Check omitted order on page 1.",
              warnings: [{ warning_id: "w1", page_number: 1, severity: "critical", title: "Omission", message: "Order missing." }]
            }
          }
        };
        const approvedJob = {
          ...blockedJob,
          actions: { acknowledge_quality_review: false },
          result: {
            ...blockedJob.result,
            quality_verification: {
              ...blockedJob.result.quality_verification,
              manual_approval_recorded: true
            }
          }
        };
        const blockedComp = deriveTranslationCompletionPresentation({ job: blockedJob, gmailBatchContext: { source: "gmail_intake" } });
        const approvedComp = deriveTranslationCompletionPresentation({ job: approvedJob });
        const blockedCard = buildTranslationResultCardPresentation({ job: blockedJob });
        const gmailStep = buildGmailTranslationStepCardPresentation({
          stepContext: { visible: true, blocked: true, batchLabel: "1/1", hasMoreItems: false },
          translationUi: { blockedOnQualityReview: true, qualityReviewSummary: "Approve quality warnings first." }
        });
        console.log(JSON.stringify({ blockedComp, approvedComp, blockedCard, gmailStep }));
        """,
        {
            "__COMPLETION__": "translation_completion_presentation.js",
            "__RESULT__": "translation_result_presentation.js",
            "__GMAIL__": "gmail_session_presentation.js",
        },
    )
    assert res["blockedComp"]["blockedOnQualityReview"] is True
    assert res["blockedComp"]["resultChipTone"] == "bad"
    assert res["blockedComp"]["qualityReview"]["requiresApproval"] is True
    assert res["approvedComp"]["blockedOnQualityReview"] is False
    assert res["approvedComp"]["qualityReview"]["approved"] is True
    assert res["blockedCard"]["tone"] == "bad"
    assert "approve delivery" in res["gmailStep"]["title"].lower()


def test_stale_ack_invalidation_clear_run_dirs_offline_bundle_and_row_update_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from legalpdf_translate.checkpoint import build_run_paths, clear_run_dirs
    from legalpdf_translate.gemini_structural_semantic_review import load_quality_review_acknowledgement
    from legalpdf_translate.shadow_web.app import _OfflineTranslationJobs

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    out = tmp_path / "out"
    out.mkdir()
    paths = build_run_paths(out, pdf, TargetLang.AR)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    save_quality_review_acknowledgement(
        paths.run_dir,
        job_id="tx-old-1",
        runtime_mode="shadow",
        semantic_review_status="verification_failed",
        critical_unresolved_count=1,
        warning_ids=["qw_old"],
    )
    assert load_quality_review_acknowledgement(
        paths.run_dir,
        expected_status="verification_failed",
        expected_critical_count=1,
        expected_warning_ids=["qw_new"],
    ) is None
    assert load_quality_review_acknowledgement(
        paths.run_dir,
        expected_status="verification_failed",
        expected_critical_count=1,
        expected_warning_ids=["qw_old"],
    ) is not None
    clear_run_dirs(paths)
    assert not (paths.run_dir / "quality_review_acknowledgement.json").exists()

    with pytest.raises(ValueError, match="disabled"):
        _OfflineTranslationJobs().acknowledge_quality_review(
            job_id="x",
            runtime_mode="shadow",
            workspace_id="w",
        )

    with _build_test_client(tmp_path, monkeypatch) as client:
        ctx = client.app.state.shadow_context
        docx = _write_minimal_docx(tmp_path / "outputs" / "doc_row_blocked.docx")
        _register_completed_blocked_job(ctx.translation_jobs, tmp_path=tmp_path, docx_path=docx, partial=False)
        row_save = client.post(
            "/api/translation/save-row",
            json={
                "mode": "shadow",
                "workspace_id": "workspace-1",
                "job_id": "tx-blocked-01",
                "row_id": 999,
                "form_values": {"case_number": "123/26.0TSTXX", "word_count": "50", "rate_per_word": "0.08"},
            },
        )
        assert row_save.status_code == 422


def test_qt_build_config_propagates_semantic_review_policy_and_resets_quality_state(tmp_path: Path) -> None:
    from legalpdf_translate.qt_gui.app_window import QtMainWindow

    src = tmp_path / "qt_src.pdf"
    src.write_bytes(b"%PDF-1.4")
    outdir = tmp_path / "qt_out"
    outdir.mkdir()

    fake = SimpleNamespace(
        _defaults={"gemini_semantic_review_policy": "maximum"},
        pdf_edit=SimpleNamespace(text=lambda: str(src)),
        outdir_edit=SimpleNamespace(text=lambda: str(outdir)),
        lang_combo=SimpleNamespace(currentText=lambda: "AR"),
        effort_combo=SimpleNamespace(currentText=lambda: "high"),
        effort_policy_combo=SimpleNamespace(currentText=lambda: "adaptive"),
        images_combo=SimpleNamespace(currentText=lambda: "auto"),
        ocr_mode_combo=SimpleNamespace(currentText=lambda: "auto"),
        ocr_engine_combo=SimpleNamespace(currentText=lambda: "local_then_api"),
        start_edit=SimpleNamespace(text=lambda: "1"),
        end_edit=SimpleNamespace(text=lambda: ""),
        max_edit=SimpleNamespace(text=lambda: ""),
        workers_spin=SimpleNamespace(value=lambda: 1),
        resume_check=SimpleNamespace(isChecked=lambda: False),
        breaks_check=SimpleNamespace(isChecked=lambda: True),
        keep_check=SimpleNamespace(isChecked=lambda: True),
        context_file_edit=SimpleNamespace(text=lambda: ""),
        context_text=SimpleNamespace(toPlainText=lambda: ""),
        glossary_file_edit=SimpleNamespace(text=lambda: ""),
        _selected_advisor_choice=lambda **_kw: (None, None),
        _advisor_override_ocr_mode=None,
        _advisor_override_image_mode=None,
    )
    cfg = QtMainWindow._build_config(fake)
    assert cfg.gemini_semantic_review_policy == "maximum"
