"""Regression tests for Browser Settings propagation, provider/model switching, and calibration Gemini fields."""

from __future__ import annotations

from pathlib import Path

from legalpdf_translate import cli, power_tools_service, translation_service
from legalpdf_translate.types import EffortPolicy, ReasoningEffort, RunConfig, RunSummary, TranslationApiProvider


def test_save_browser_settings_syncs_daily_defaults_and_resolves_provider_model(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        power_tools_service,
        "build_browser_provider_state",
        lambda *, settings_path: {"ok": True},
    )
    settings_path = tmp_path / "settings.json"
    outputs_dir = tmp_path / "outputs"
    outputs_dir.mkdir()

    # Start with stale defaults that previously shadowed Daily Defaults
    settings_path.write_text(
        '{"settings_schema_version": 10, "translation_provider": "openai", "translation_model": "gpt-5.2", '
        '"effort": "xhigh", "effort_policy": "fixed_xhigh", "last_lang": "EN"}',
        encoding="utf-8",
    )

    saved = power_tools_service.save_browser_settings(
        settings_path=settings_path,
        values={
            "translation_provider": "gemini",
            "translation_model": "gpt-5.2",  # Stale model from old provider must auto-resolve!
            "default_lang": "AR",
            "default_effort": "high",
            "default_effort_policy": "fixed_high",
            "default_images_mode": "auto",
            "default_workers": 2,
            "default_resume": False,
            "default_keep_intermediates": False,
            "default_page_breaks": False,
            "ocr_mode_default": "off",
            "ocr_engine_default": "local",
        },
    )
    assert saved["status"] == "ok"
    form = saved["normalized_payload"]["form_values"]
    assert form["translation_provider"] == "gemini"
    assert form["translation_model"] == "gemini-4-neon"

    defaults = translation_service.build_translation_defaults(settings_path=settings_path, outputs_dir=outputs_dir)
    assert defaults["translation_provider"] == "gemini"
    assert defaults["translation_model"] == "gemini-4-neon"
    assert defaults["target_lang"] == "AR"
    assert defaults["effort"] == "high"
    assert defaults["effort_policy"] == "fixed_high"
    assert defaults["image_mode"] == "auto"
    assert defaults["workers"] == 2
    assert defaults["resume"] is False
    assert defaults["keep_intermediates"] is False
    assert defaults["page_breaks"] is False
    assert defaults["ocr_mode"] == "off"
    assert defaults["ocr_engine"] == "local"

    # Switching back to openai via translation form or CLI resolves gpt-5.2 instead of gemini-4-neon
    sample_pdf = tmp_path / "doc.pdf"
    sample_pdf.write_bytes(b"%PDF-1.4")
    cfg = translation_service.build_translation_config(
        form_values={
            "source_path": str(sample_pdf),
            "output_dir": str(outputs_dir),
            "target_lang": "EN",
            "translation_provider": "openai",
            "translation_model": "gemini-4-neon",
        },
        settings_path=settings_path,
    )
    assert cfg.translation_provider == TranslationApiProvider.OPENAI
    assert cfg.translation_model == "gpt-5.2"


def test_cli_provider_override_resolves_compatible_model(tmp_path: Path, monkeypatch) -> None:
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    outdir = tmp_path / "out"
    outdir.mkdir()
    captured: dict[str, RunConfig] = {}

    class _FakeWorkflow:
        def __init__(self, **kwargs) -> None:
            _ = kwargs

        def run(self, config: RunConfig) -> RunSummary:
            captured["config"] = config
            return RunSummary(
                success=True,
                exit_code=0,
                output_docx=outdir / "out.docx",
                partial_docx=None,
                run_dir=outdir,
                completed_pages=1,
                failed_page=None,
            )

    monkeypatch.setattr(cli, "TranslationWorkflow", _FakeWorkflow)
    monkeypatch.setattr(cli, "require_writable_output_dir_text", lambda _: outdir)
    monkeypatch.setattr(
        cli,
        "load_gui_settings",
        lambda: {"translation_provider": "gemini", "translation_model": "gemini-4-neon"},
    )
    rc = cli.main(["--pdf", str(pdf), "--lang", "EN", "--outdir", str(outdir), "--provider", "openai"])
    assert rc == 0
    assert captured["config"].translation_provider == TranslationApiProvider.OPENAI
    assert captured["config"].translation_model == "gpt-5.2"


def test_calibration_audit_forwards_gemini_fields(tmp_path: Path, monkeypatch) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        '{"settings_schema_version": 10, "translation_provider": "gemini", "translation_model": "gemini-4-neon", '
        '"helper_thinking_level": "medium", "gemini_decisions_advisory_enabled": true, '
        '"default_effort": "xhigh", "default_effort_policy": "fixed_xhigh", "allow_xhigh_escalation": true}',
        encoding="utf-8",
    )
    pdf = tmp_path / "calib.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    outdir = tmp_path / "out"
    outdir.mkdir()

    seen: dict[str, RunConfig] = {}

    def _fake_calibration(*, config: RunConfig, **kwargs):
        seen["config"] = config
        return {
            "report": {"ok": True},
            "suggestions": {},
            "report_json_path": outdir / "rep.json",
            "report_md_path": outdir / "rep.md",
            "suggestions_json_path": outdir / "sug.json",
        }

    monkeypatch.setattr(power_tools_service, "run_calibration_audit", _fake_calibration)
    res = power_tools_service.run_browser_calibration_audit(
        settings_path=settings_path,
        pdf_path_text=str(pdf),
        output_dir_text=str(outdir),
        target_lang="AR",
        sample_pages=2,
        user_seed="seed",
        include_excerpts=False,
        excerpt_max_chars=120,
    )
    assert res["status"] == "ok"
    cfg = seen["config"]
    assert cfg.translation_provider == TranslationApiProvider.GEMINI
    assert cfg.translation_model == "gemini-4-neon"
    assert cfg.helper_thinking_level == "medium"
    assert cfg.gemini_decisions_advisory_enabled is True
    assert cfg.allow_xhigh_escalation is True
    assert cfg.effort == ReasoningEffort.XHIGH
    assert cfg.effort_policy == EffortPolicy.FIXED_XHIGH
