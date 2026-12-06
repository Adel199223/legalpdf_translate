"""Tests for v2 checkpoint compatibility fingerprint and conservative resume checks."""

from __future__ import annotations

from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import legalpdf_translate.workflow as workflow_module
from legalpdf_translate.checkpoint import (
    CHECKPOINT_COMPATIBILITY_VERSION,
    build_run_paths,
    compute_glossary_compatibility_digest,
    compute_prompt_addendum_digest,
    ensure_run_dirs,
    load_run_state,
    mark_page_done,
    new_run_state,
    resume_incompatibility_reason,
    save_run_state_atomic,
    settings_fingerprint,
    sha256_of_text,
)
from legalpdf_translate.glossary import GlossaryEntry, serialize_project_glossaries_payload
from legalpdf_translate.types import ImageMode, PageStatus, ReasoningEffort, RunConfig, TargetLang, TranslationApiProvider
from legalpdf_translate.workflow import TranslationWorkflow, _PageOutcome


def _make_config(
    tmp_path: Path,
    pdf: Path,
    *,
    provider: TranslationApiProvider = TranslationApiProvider.GEMINI,
    model: str | None = "gemini-3.8-flash",
    glossary_file: Path | None = None,
) -> RunConfig:
    outdir = tmp_path / "out"
    outdir.mkdir(exist_ok=True)
    return RunConfig(
        pdf_path=pdf,
        output_dir=outdir,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.HIGH,
        translation_provider=provider,
        translation_model=model,
        image_mode=ImageMode.OFF,
        glossary_file=glossary_file,
        max_pages=2,
        workers=1,
        resume=True,
        page_breaks=True,
        keep_intermediates=True,
    )


def test_v2_compatibility_fingerprint_ignores_ui_settings_and_detects_material_changes(tmp_path: Path) -> None:
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    config = _make_config(tmp_path, pdf)
    paths = build_run_paths(config.output_dir, config.pdf_path, config.target_lang)

    entries = [
        GlossaryEntry(source_text="Tribunal Judicial", preferred_translation="المحكمة القضائية", match_mode="exact", source_lang="PT", tier=1),
        GlossaryEntry(source_text="Arguido", preferred_translation="المتهم", match_mode="exact", source_lang="PT", tier=2),
    ]
    g_digest = compute_glossary_compatibility_digest(entries=entries, enabled_tiers=[1, 2])
    a_digest = compute_prompt_addendum_digest("Keep formal register.")

    fp = settings_fingerprint(
        config,
        translation_protocol="gemini_structural_v1",
        translation_provider="gemini",
        translation_model="gemini-3.8-flash",
        glossary_digest=g_digest,
        prompt_addendum_digest=a_digest,
        quality_review_policy="gemini_structural_v1",
    )
    assert fp["checkpoint_compatibility_version"] == CHECKPOINT_COMPATIBILITY_VERSION
    assert fp["translation_provider"] == "gemini"
    assert fp["translation_model"] == "gemini-3.8-flash"
    assert fp["translation_protocol"] == "gemini_structural_v1"
    assert fp["glossary_digest"] == g_digest
    assert fp["prompt_addendum_digest"] == a_digest
    assert fp["quality_review_policy"] == "gemini_structural_v1"

    state = new_run_state(
        config=config,
        paths=paths,
        pdf_fingerprint=sha256_of_text("pdf"),
        context_hash=sha256_of_text(None),
        total_pages=2,
        selected_pages=[1, 2],
        translation_protocol="gemini_structural_v1",
        translation_provider="gemini",
        translation_model="gemini-3.8-flash",
        glossary_digest=g_digest,
        prompt_addendum_digest=a_digest,
        quality_review_policy="gemini_structural_v1",
    )

    base_args = {
        "config": config,
        "paths": paths,
        "pdf_fingerprint": sha256_of_text("pdf"),
        "context_hash": sha256_of_text(None),
        "selection_start_page": 1,
        "selection_end_page": 2,
        "selection_page_count": 2,
        "max_pages_effective": 2,
        "translation_protocol": "gemini_structural_v1",
        "translation_provider": "gemini",
        "translation_model": "gemini-3.8-flash",
        "glossary_digest": g_digest,
        "prompt_addendum_digest": a_digest,
        "quality_review_policy": "gemini_structural_v1",
    }
    assert resume_incompatibility_reason(state, **base_args) is None

    # 1. Model change
    assert "translation model mismatch" in str(
        resume_incompatibility_reason(state, **{**base_args, "translation_model": "gemini-4-neon"})
    )
    # 2. Provider change
    assert "translation provider mismatch" in str(
        resume_incompatibility_reason(state, **{**base_args, "translation_provider": "openai"})
    )
    # 3. Protocol change
    assert "translation protocol mismatch" in str(
        resume_incompatibility_reason(state, **{**base_args, "translation_protocol": "legacy_text_v1"})
    )
    # 4. Glossary entries change (even if glossary_file path unchanged)
    edited_digest = compute_glossary_compatibility_digest(
        entries=[GlossaryEntry(source_text="Tribunal Judicial", preferred_translation="محكمة أخرى", match_mode="exact", source_lang="PT", tier=1)],
        enabled_tiers=[1, 2],
    )
    assert "glossary content or tiers mismatch" in str(
        resume_incompatibility_reason(state, **{**base_args, "glossary_digest": edited_digest})
    )
    # 5. Enabled glossary tiers change
    tiers_digest = compute_glossary_compatibility_digest(entries=entries, enabled_tiers=[1])
    assert "glossary content or tiers mismatch" in str(
        resume_incompatibility_reason(state, **{**base_args, "glossary_digest": tiers_digest})
    )
    # 6. Prompt addendum change
    addendum2 = compute_prompt_addendum_digest("Changed prompt addendum")
    assert "prompt addendum mismatch" in str(
        resume_incompatibility_reason(state, **{**base_args, "prompt_addendum_digest": addendum2})
    )
    # 7. Quality-review policy change
    assert "quality review policy mismatch" in str(
        resume_incompatibility_reason(state, **{**base_args, "quality_review_policy": "ordinary_semantic_audit_v1"})
    )


def test_workflow_resume_blocks_glossary_or_model_change_and_preserves_done_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    glossary_path = tmp_path / "glossary.json"
    g1 = [GlossaryEntry(source_text="Arguido", preferred_translation="المتهم", match_mode="exact", source_lang="PT", tier=1)]
    import json
    glossary_path.write_text(json.dumps(serialize_project_glossaries_payload({"AR": g1}), ensure_ascii=False), encoding="utf-8")

    config = _make_config(tmp_path, pdf, glossary_file=glossary_path)
    paths = build_run_paths(config.output_dir, config.pdf_path, config.target_lang)
    ensure_run_dirs(paths)
    page1_file = paths.pages_dir / "page_0001.txt"
    page1_file.write_text("صفحة مكتملة سابقة", encoding="utf-8")

    monkeypatch.setattr(workflow_module, "load_environment", lambda: None)
    monkeypatch.setattr(workflow_module, "get_page_count", lambda _pdf: 2)
    monkeypatch.setattr(workflow_module, "sha256_of_file", lambda _pdf: sha256_of_text("pdf"))

    g1_digest = compute_glossary_compatibility_digest(entries=g1, enabled_tiers=[1, 2])
    a_digest = compute_prompt_addendum_digest("Addendum v1")
    state = new_run_state(
        config=config,
        paths=paths,
        pdf_fingerprint=sha256_of_text("pdf"),
        context_hash=sha256_of_text(None),
        total_pages=2,
        selected_pages=[1, 2],
        translation_protocol="gemini_structural_v1",
        translation_provider="gemini",
        translation_model="gemini-3.8-flash",
        glossary_digest=g1_digest,
        prompt_addendum_digest=a_digest,
        quality_review_policy="gemini_structural_v1:semantic_standard:v1",
    )
    mark_page_done(state, 1, image_used=False, retry_used=False, usage={})
    save_run_state_atomic(paths.run_state_path, state)

    # Same UI-only setting change + same model/glossary/addendum -> resumes cleanly!
    gui_same = {
        "ui_theme": "light_minimal",
        "ui_scale": 1.25,
        "personal_glossaries_by_lang": {},
        "enabled_glossary_tiers_by_target_lang": {"AR": [1, 2]},
        "prompt_addendum_by_lang": {"AR": "Addendum v1"},
        "translation_provider": "gemini",
        "translation_model": "gemini-3.8-flash",
    }

    def _fake_process_page(self, *, client, config, paths, instructions, context_text, page_number, total_pages, ocr_engine):  # type: ignore[no-untyped-def]
        if page_number == 2:
            (paths.pages_dir / "page_0002.txt").write_text("الصفحة الثانية", encoding="utf-8")
            return _PageOutcome(status=PageStatus.DONE, image_used=False, retry_used=False, usage={}, error=None)
        raise AssertionError("Page 1 should have been skipped cleanly on compatible resume")

    monkeypatch.setattr(TranslationWorkflow, "_process_page", _fake_process_page)
    monkeypatch.setattr(workflow_module, "assemble_docx", lambda *_a, **_k: config.output_dir / "out.docx")
    # Ensure structural output assembler isn't required if legacy txt pages are assembled in mock test
    monkeypatch.setattr("legalpdf_translate.gemini_structural_runner.structural_pages_available", lambda *_a: False)

    stub_gemini_client = SimpleNamespace(provider="gemini", model="gemini-3.8-flash")
    wf_ok = TranslationWorkflow(client=stub_gemini_client, translation_protocol="gemini_structural_v1", gui_settings=gui_same)
    res = wf_ok.run(config)
    assert res.success is True
    assert page1_file.read_text(encoding="utf-8") == "صفحة مكتملة سابقة"

    # Now mark page 2 pending again to test incompatible resume with edited glossary at same path
    state_edit = load_run_state(paths.run_state_path)
    assert state_edit is not None
    state_edit.pages["2"]["status"] = PageStatus.PENDING.value
    state_edit.done_count = 1
    state_edit.pending_count = 1
    save_run_state_atomic(paths.run_state_path, state_edit)

    # Edit the glossary file at the SAME path on disk
    g2 = [GlossaryEntry(source_text="Arguido", preferred_translation="الظنين", match_mode="exact", source_lang="PT", tier=1)]
    glossary_path.write_text(
        json.dumps(serialize_project_glossaries_payload({"AR": g2}), ensure_ascii=False),
        encoding="utf-8",
    )
    wf_blocked = TranslationWorkflow(
        client=stub_gemini_client,
        translation_protocol="gemini_structural_v1",
        gui_settings=gui_same,
    )
    wf_blocked._translation_provider = "gemini"
    wf_blocked._translation_model = "gemini-3.8-flash"
    with pytest.raises(ValueError, match="glossary content or tiers mismatch"):
        wf_blocked.run(config)
    # Completed page file must NOT be discarded!
    assert page1_file.is_file()
    assert page1_file.read_text(encoding="utf-8") == "صفحة مكتملة سابقة"

    # Restoring original glossary + switching semantic review policy also triggers checkpoint incompatibility
    glossary_path.write_text(
        json.dumps(serialize_project_glossaries_payload({"AR": g1}), ensure_ascii=False),
        encoding="utf-8",
    )
    cfg_policy_changed = replace(
        _make_config(tmp_path, pdf, glossary_file=glossary_path),
        gemini_semantic_review_policy="enhanced",
    )
    wf_policy_blocked = TranslationWorkflow(
        client=stub_gemini_client,
        translation_protocol="gemini_structural_v1",
        gui_settings=gui_same,
    )
    with pytest.raises(ValueError, match="quality review policy mismatch"):
        wf_policy_blocked.run(cfg_policy_changed)
    assert page1_file.is_file()


def test_legacy_v1_checkpoint_with_done_pages_uses_conservative_resume_policy(tmp_path: Path) -> None:
    pdf = tmp_path / "legacy.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    config = _make_config(tmp_path, pdf)
    paths = build_run_paths(config.output_dir, config.pdf_path, config.target_lang)
    ensure_run_dirs(paths)
    done_file = paths.pages_dir / "page_0001.txt"
    done_file.write_text("legacy completed page", encoding="utf-8")

    # Legacy checkpoint without v2 fields
    legacy_state = new_run_state(
        config=config,
        paths=paths,
        pdf_fingerprint=sha256_of_text("pdf"),
        context_hash=sha256_of_text(None),
        total_pages=2,
        selected_pages=[1, 2],
        translation_protocol="gemini_structural_v1",
    )
    mark_page_done(legacy_state, 1, image_used=False, retry_used=False, usage={})
    save_run_state_atomic(paths.run_state_path, legacy_state)

    reason = resume_incompatibility_reason(
        legacy_state,
        config=config,
        paths=paths,
        pdf_fingerprint=sha256_of_text("pdf"),
        context_hash=sha256_of_text(None),
        selection_start_page=1,
        selection_end_page=2,
        selection_page_count=2,
        max_pages_effective=2,
        translation_protocol="gemini_structural_v1",
        translation_provider="gemini",
        translation_model="gemini-3.8-flash",
        glossary_digest=compute_glossary_compatibility_digest(),
        prompt_addendum_digest=compute_prompt_addendum_digest(""),
        quality_review_policy="gemini_structural_v1",
    )
    assert reason is not None
    assert "legacy checkpoint lacks translation compatibility fingerprint" in reason
    assert done_file.is_file()

    # When zero pages are completed yet, conservative upgrade is allowed without blocking
    legacy_empty = new_run_state(
        config=config,
        paths=paths,
        pdf_fingerprint=sha256_of_text("pdf"),
        context_hash=sha256_of_text(None),
        total_pages=2,
        selected_pages=[1, 2],
        translation_protocol="gemini_structural_v1",
    )
    assert (
        resume_incompatibility_reason(
            legacy_empty,
            config=config,
            paths=paths,
            pdf_fingerprint=sha256_of_text("pdf"),
            context_hash=sha256_of_text(None),
            selection_start_page=1,
            selection_end_page=2,
            selection_page_count=2,
            max_pages_effective=2,
            translation_protocol="gemini_structural_v1",
            translation_provider="gemini",
            translation_model="gemini-3.8-flash",
            glossary_digest=compute_glossary_compatibility_digest(),
            prompt_addendum_digest=compute_prompt_addendum_digest(""),
            quality_review_policy="gemini_structural_v1",
        )
        is None
    )


def test_ordinary_ar_legacy_run_is_resume_compatible_and_analyze_respects_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from legalpdf_translate.checkpoint import is_resume_compatible
    from legalpdf_translate.ordinary_auto_layout import frozen_automatic_layout_policy

    pdf = tmp_path / "ar_ord.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    outdir = tmp_path / "out_ord"
    outdir.mkdir()
    cfg = RunConfig(
        pdf_path=pdf,
        output_dir=outdir,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.HIGH,
        translation_provider=TranslationApiProvider.OPENAI,
        translation_model="gpt-5.6-sol",
        image_mode=ImageMode.OFF,
        max_pages=1,
        workers=1,
        resume=False,
        page_breaks=True,
        keep_intermediates=True,
    )
    monkeypatch.setattr(workflow_module, "load_environment", lambda: None)
    monkeypatch.setattr(workflow_module, "get_page_count", lambda _pdf: 1)
    monkeypatch.setattr(workflow_module, "sha256_of_file", lambda _pdf: sha256_of_text("pdf"))
    monkeypatch.setattr(workflow_module, "assemble_docx", lambda *_a, **_k: outdir / "out.docx")
    monkeypatch.setattr(
        TranslationWorkflow,
        "_process_page",
        lambda self, **kw: (
            (kw["paths"].pages_dir / "page_0001.txt").write_text("ملف\nترجمة مكتملة.", encoding="utf-8")
            or True
        )
        and _PageOutcome(status=PageStatus.DONE, image_used=False, retry_used=False, usage={}, error=None),
    )

    # Fresh ordinary AR legacy_text_v1 run with frozen_automatic_layout_policy MUST NOT raise NameError
    stub_openai = SimpleNamespace(provider="openai", model="gpt-5.6-sol")
    wf = TranslationWorkflow(
        client=stub_openai,
        translation_protocol="legacy_text_v1",
        ordinary_auto_layout_policy=frozen_automatic_layout_policy(),
        gui_settings={"translation_provider": "openai", "translation_model": "gpt-5.6-sol"},
    )
    res = wf.run(cfg)
    # Ordinary semantic audit requires a live client in real runs, so without a stubbed
    # response run() stops cleanly AFTER saving v2 checkpoint metadata in run_state.json.
    paths = build_run_paths(cfg.output_dir, cfg.pdf_path, cfg.target_lang)
    state = load_run_state(paths.run_state_path)
    assert state is not None
    assert state.settings["checkpoint_compatibility_version"] == 2
    assert state.settings["quality_review_policy"] == "ordinary_semantic_audit_v1"
    v2_kw = wf._checkpoint_v2_compat_kwargs(cfg, selected_page_count=1)
    assert is_resume_compatible(
        state,
        config=cfg,
        paths=paths,
        pdf_fingerprint=sha256_of_text("pdf"),
        context_hash=sha256_of_text(None),
        selection_start_page=1,
        selection_end_page=1,
        selection_page_count=1,
        max_pages_effective=1,
        ordinary_auto_layout_policy=frozen_automatic_layout_policy(),
        primary_recipe=state.settings.get("primary_assembly_recipe"),
        semantic_recipe=state.settings.get("ordinary_semantic_audit_recipe"),
        semantic_qualification=state.settings.get("ordinary_semantic_audit_qualification"),
        **v2_kw,
    )

    # analyze() with OpenAI config MUST NOT invoke Gemini Decisions API even when advisory enabled
    decisions_calls: list[dict] = []
    monkeypatch.setattr(
        "legalpdf_translate.workflow.build_ocr_image_advisor",
        lambda **kw: (decisions_calls.append(kw) or {"recommended_ocr_mode": "auto", "recommended_image_mode": "auto", "recommendation_reasons": []}),
    )
    monkeypatch.setattr(
        "legalpdf_translate.workflow.extract_ordered_page_text",
        lambda *_a, **_k: SimpleNamespace(text="Texto normal português completo para tradução.", extraction_failed=False, fragmented=False, newline_to_char_ratio=0.05, block_count=1, two_column_detected=False),
    )
    wf_default = TranslationWorkflow()  # client=None -> default _translation_provider="gemini"
    cfg_analyze = RunConfig(
        pdf_path=pdf,
        output_dir=outdir,
        target_lang=TargetLang.AR,
        translation_provider=TranslationApiProvider.OPENAI,
        gemini_decisions_advisory_enabled=True,
    )
    wf_default.analyze(cfg_analyze)
    assert len(decisions_calls) == 1
    assert decisions_calls[0]["decisions_advisory_enabled"] is False

