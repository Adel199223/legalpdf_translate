"""Comprehensive synthetic fixtures for Phase B translation completeness and safety hardening."""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from docx import Document
import fitz
import pytest

from legalpdf_translate import gemini_structural_runner, workflow as workflow_module
from legalpdf_translate.gemini_structural_schema import (
    PageStructuralDocument,
    StructuralValidationError,
    parse_and_validate_structural_page,
)
from legalpdf_translate.interpretation_service import save_interpretation_row
from legalpdf_translate.joblog_flow import build_seed_from_run
from legalpdf_translate.prompt_builder import build_language_retry_prompt, build_retry_prompt
from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx
from legalpdf_translate.translation_audit import assess_legal_completeness_signals
from legalpdf_translate.translation_service import (
    save_translation_row,
    translation_job_docx_path,
)
from legalpdf_translate.types import ImageMode, OcrMode, PageStatus, ReasoningEffort, RunConfig, TargetLang, TranslationApiProvider
from legalpdf_translate.workflow import TranslationWorkflow
from legalpdf_translate.workflow_components.quality_risk import build_quality_risk_summary


def _wrap_structural_en(lines: list[str], *, archetype: str = "despacho") -> str:
    return json.dumps(
        {
            "page_archetype": archetype,
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": line} for line in lines],
                }
            ],
        },
        ensure_ascii=False,
    )


def _docx_all_text(docx_path: Path) -> str:
    doc = Document(docx_path)
    chunks: list[str] = []
    for p in doc.paragraphs:
        if p.text.strip():
            chunks.append(p.text.strip())
    for t in doc.tables:
        for r in t.rows:
            for c in r.cells:
                for p in c.paragraphs:
                    if p.text.strip():
                        chunks.append(p.text.strip())
    for sec in doc.sections:
        for part in (sec.first_page_header, sec.header, sec.first_page_footer, sec.footer):
            for p in part.paragraphs:
                if p.text.strip():
                    chunks.append(p.text.strip())
            for t in part.tables:
                for r in t.rows:
                    for c in r.cells:
                        for p in c.paragraphs:
                            if p.text.strip():
                                chunks.append(p.text.strip())
    return "\n".join(chunks)


def test_item9_12_synthetic_completeness_fixtures_en_and_ar() -> None:
    # 1. Judicial decision with omitted final order -> completeness signal + manual_review queue
    src_disp = (
        "Relatório do processo 100/26.0TSTXX instaurado contra o arguido.\n"
        "A instrução decorreu com observância das formalidades legais.\n"
        "Pelo exposto, julgo a acusação procedente, condeno o arguido e notifique-se as partes."
    )
    tgt_disp_omitted = (
        "Report on proceedings 100/26.0TSTXX brought against the defendant. "
        "The preliminary investigation was conducted in accordance with legal formalities."
    )
    sig_1 = assess_legal_completeness_signals(src_disp, tgt_disp_omitted, target_lang="EN")
    assert "possible_dispositive_omission" in sig_1["signals"]
    qr_1 = build_quality_risk_summary([(1, {"status": "done", "completeness_signals": sig_1["signals"]})], target_lang="EN")
    assert qr_1["review_queue_count"] == 1
    assert qr_1["review_queue"][0]["recommended_action"] == "manual_review"

    # 2. Document with omitted lettered subsection c) -> hard rejected by numbered_sequence_gap
    raw_gap = _wrap_structural_en(
        [
            "a) First verified finding of the judicial proceeding in full detail.",
            "b) Second verified finding of the judicial proceeding in full detail.",
            "d) Fourth verified finding of the judicial proceeding in full detail.",
        ]
    )
    with pytest.raises(StructuralValidationError) as exc_2:
        parse_and_validate_structural_page(
            raw_gap,
            lang=TargetLang.EN,
            source_text="a) Primeiro.\nb) Segundo.\nc) Terceiro.\nd) Quarto.",
        )
    assert exc_2.value.code == "numbered_sequence_gap"

    # 3. Translation reversing a legally significant negation -> completeness signal + manual_review queue
    src_neg = "Nestes termos, o tribunal julga o pedido improcedente e o arguido não fica obrigado a comparecer."
    tgt_neg_reversed = "Accordingly, the court finds that the defendant is obligated to appear at the hearing."
    sig_3 = assess_legal_completeness_signals(src_neg, tgt_neg_reversed, target_lang="EN")
    assert "possible_negation_or_exception_drop" in sig_3["signals"]
    qr_3 = build_quality_risk_summary([(1, {"status": "done", "completeness_signals": sig_3["signals"]})], target_lang="EN")
    assert qr_3["review_queue_count"] == 1
    assert qr_3["review_queue"][0]["recommended_action"] == "manual_review"

    # 4. Page missing one of several case references -> hard rejected
    src_cases = "Apenso aos autos 101/26.0TSTXX e relacionado com o processo 202/26.0TSTXX."
    raw_missing_case = _wrap_structural_en(["Joined to proceedings 101/26.0TSTXX without further references."])
    with pytest.raises(StructuralValidationError) as exc_4:
        parse_and_validate_structural_page(raw_missing_case, lang=TargetLang.EN, source_text=src_cases)
    assert exc_4.value.code == "incomplete_source_identifiers"
    assert "202/26.0TSTXX" in exc_4.value.details.get("missing_values", [])

    # 5. Changed statutory article number -> hard rejected
    src_art = "Nos termos do artigo 196.º e artigo 312.º do Código de Processo Penal."
    raw_bad_art = _wrap_structural_en(["Pursuant to Article 196 and Article 999 of the Code of Criminal Procedure."])
    with pytest.raises(StructuralValidationError) as exc_5:
        parse_and_validate_structural_page(raw_bad_art, lang=TargetLang.EN, source_text=src_art)
    assert exc_5.value.code == "incomplete_source_identifiers"
    assert "312" in exc_5.value.details.get("missing_legal_articles", [])

    # 6. Changed Portuguese written date -> hard rejected
    src_date = "Emitido em 15 de março de 2026 no Tribunal da Comarca."
    raw_bad_date = _wrap_structural_en(["Issued on 19 March 2026 at the District Court."])
    with pytest.raises(StructuralValidationError) as exc_6:
        parse_and_validate_structural_page(raw_bad_date, lang=TargetLang.EN, source_text=src_date)
    assert exc_6.value.code == "incomplete_source_identifiers"
    assert "15 de março de 2026" in exc_6.value.details.get("missing_written_dates", [])

    # 7. Changed monetary value (including prefix currency) -> hard rejected; valid localized format passes!
    src_money = "Condenado no pagamento da quantia de € 1.250,00."
    raw_bad_money = _wrap_structural_en(["Ordered to pay the sum of € 1,520.00 to the treasury."])
    with pytest.raises(StructuralValidationError) as exc_7:
        parse_and_validate_structural_page(raw_bad_money, lang=TargetLang.EN, source_text=src_money)
    assert exc_7.value.code == "incomplete_source_identifiers"
    raw_ok_money = _wrap_structural_en(["Ordered to pay the sum of 1,250.00 EUR to the treasury."])
    doc_money_ok, _, _ = parse_and_validate_structural_page(raw_ok_money, lang=TargetLang.EN, source_text=src_money)
    assert doc_money_ok.page_archetype == "despacho"

    # 8. Omitted obligation / deadline -> completeness signal + manual_review
    src_oblig = "O arguido deve comparecer no prazo de 10 dias, sob pena de multa."
    tgt_oblig_dropped = "The defendant was notified of the pending file."
    sig_8 = assess_legal_completeness_signals(src_oblig, tgt_oblig_dropped, target_lang="EN")
    assert "possible_obligation_omission" in sig_8["signals"]

    # 9. Omitted exception clause -> completeness signal + manual_review
    src_exc = "A audiência é pública, salvo decisão fundamentada do juiz em contrário."
    tgt_exc_dropped = "The hearing is open to the public following the judge's ruling."
    sig_9 = assess_legal_completeness_signals(src_exc, tgt_exc_dropped, target_lang="EN")
    assert "possible_negation_or_exception_drop" in sig_9["signals"]

    # 10. Omitted multi-section block despite char count > 0.55 ratio -> completeness signal + manual_review
    src_sections = "\n".join(
        [
            "Primeiro parágrafo detalhado sobre a identificação completa do processo e das partes intervenientes.",
            "Segundo parágrafo detalhado sobre os factos imputados na acusação deduzida pelo Ministério Público.",
            "Terceiro parágrafo detalhado sobre os meios de prova documental e testemunhal apresentados nos autos.",
            "Quarto parágrafo detalhado sobre a qualificação jurídica dos factos segundo a legislação penal vigente.",
            "Quinto parágrafo detalhado sobre o enquadramento das custas judiciais e notificações subsequentes.",
            "Sexto parágrafo detalhado sobre o prazo legal de resposta e comparência obrigatória em juízo.",
        ]
    )
    tgt_two_paras = "\n".join(
        [
            "Detailed English summary covering the identification of the case and parties involved as well as preliminary filings.",
            "Detailed English narrative summarizing the indictment allegations and procedural posture without separate sections.",
        ]
    )
    sig_10 = assess_legal_completeness_signals(src_sections, tgt_two_paras, target_lang="EN")
    assert "possible_section_omission" in sig_10["signals"]

    # 11. Control: Valid concise translation passes schema validation AND produces zero completeness signals!
    src_concise = "Emitido em 15 de março de 2026 nos termos do artigo 196.º, salvo justo impedimento, no prazo de 5 dias. Notifique-se."
    raw_concise = _wrap_structural_en(
        ["Issued on 15 March 2026 under Article 196; unless excused, within 5 days. Notify parties."]
    )
    doc_11, flat_11, _ = parse_and_validate_structural_page(raw_concise, lang=TargetLang.EN, source_text=src_concise)
    assert doc_11.page_archetype == "despacho"
    assert assess_legal_completeness_signals(src_concise, flat_11, target_lang="EN")["signals"] == []

    # 12. Control: Legitimate structural variation with tables/headers passes without false positive
    src_table = "Tribunal Judicial de Teste\nProcesso 303/26.0TSTXX\nData: 10-05-2026\nValor: 500,00 €"
    raw_table = json.dumps(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "header_stationery": {"present": True, "center_institution_lines": ["District Court of Test"]},
            "regions": [
                {
                    "kind": "table",
                    "table_rows": [
                        {
                            "cells": [
                                {"paragraphs": [{"text": "Case 303/26.0TSTXX"}]},
                                {"paragraphs": [{"text": "Date 10-05-2026 | Amount 500.00 EUR"}]},
                            ]
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    doc_12, flat_12, _ = parse_and_validate_structural_page(raw_table, lang=TargetLang.EN, source_text=src_table)
    assert doc_12.page_archetype == "citius_notification"
    assert assess_legal_completeness_signals(src_table, flat_12, target_lang="EN")["signals"] == []


def test_enfr_quality_risk_flags_completeness_and_diagnostic_evidence_drift() -> None:
    for lang in ("EN", "FR"):
        qr = build_quality_risk_summary(
            [
                (
                    1,
                    {
                        "status": "done",
                        "diagnostic_evidence_basis": "source_vs_target_audit_v1",
                        "numeric_mismatches_count": 2,
                        "citation_actionable_missing_count": 1,
                        "completeness_signals": ["possible_dispositive_omission"],
                    },
                )
            ],
            target_lang=lang,
        )
        assert qr["review_queue_count"] == 1
        assert "numeric_mismatch" in qr["review_queue"][0]["reasons"]
        assert "citation_structure_drift" in qr["review_queue"][0]["reasons"]
        assert "completeness:possible_dispositive_omission" in qr["review_queue"][0]["reasons"]


def test_item10_fail_closed_peripheral_audit_and_honest_quality_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "doc.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Tribunal Judicial de Teste\nProcesso 404/26.0TSTXX")
    doc.save(pdf_path)
    doc.close()

    outdir = tmp_path / "out"
    outdir.mkdir()

    def _fake_structural_page(*_a, **kwargs):
        paths = kwargs["paths"]
        pages_dir = paths.pages_dir
        pages_dir.mkdir(parents=True, exist_ok=True)
        ir = PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=True,
            regions=[{"kind": "flow_block", "flow_items": [{"text": "Translated line 404/26.0TSTXX"}]}],
        )
        (pages_dir / "page_0001.structural.json").write_text(ir.model_dump_json(), encoding="utf-8")
        (pages_dir / "page_0001.txt").write_text("Translated line 404/26.0TSTXX", encoding="utf-8")
        return workflow_module._PageOutcome(
            status=PageStatus.DONE,
            image_used=True,
            retry_used=False,
            usage={"total_tokens": 10},
            error=None,
            page_metadata={},
        )

    monkeypatch.setattr(workflow_module, "load_environment", lambda: None)
    monkeypatch.setattr("legalpdf_translate.gemini_structural_runner.execute_structural_page", _fake_structural_page)
    monkeypatch.setattr("legalpdf_translate.translation_audit.audit_structural_bundles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))

    client = SimpleNamespace(provider="gemini", model="gemini-4-neon")
    cfg = RunConfig(
        pdf_path=pdf_path,
        output_dir=outdir,
        target_lang=TargetLang.AR,
        translation_provider=TranslationApiProvider.GEMINI,
        translation_model="gemini-4-neon",
        gemini_decisions_advisory_enabled=False,
        gemini_semantic_review_policy="fast_structural_only",
        image_mode=ImageMode.OFF,
        ocr_mode=OcrMode.OFF,
        workers=1,
        resume=False,
    )
    summary = TranslationWorkflow(client=client, translation_protocol="gemini_structural_v1", gui_settings={"translation_provider": "gemini", "gemini_decisions_advisory_enabled": False}).run(cfg)
    assert summary.success is True
    assert summary.run_summary_path is not None
    payload = json.loads(summary.run_summary_path.read_text(encoding="utf-8"))
    qv = payload["quality_verification"]
    assert qv["translation_protocol"] == "gemini_structural_v1"
    assert qv["semantic_review_status"] == "verification_intentionally_skipped"
    assert qv["structural_validation_performed"] is True
    assert qv["peripheral_audit_status"] == "audit_error"
    assert qv["peripheral_audit_error"] == "RuntimeError"
    assert qv["manual_review_required"] is True
    assert payload["review_queue_count"] == 1
    assert "peripheral_audit_unavailable" in payload["review_queue"][0]["reasons"]


def test_item11_partial_ocr_on_dense_page_does_not_disable_visual_check() -> None:
    short_fragment_json = _wrap_structural_en(["Judicial notification brief line."])
    # 1. Dense scanned page (ink=0.62) + short OCR fragment (40 chars) -> REJECTED!
    with pytest.raises(StructuralValidationError) as exc:
        parse_and_validate_structural_page(
            short_fragment_json,
            lang=TargetLang.EN,
            source_text="Tribunal Judicial Notificação 40 chars",
            visual_ink_row_ratio=0.62,
            source_is_ocr=True,
        )
    assert exc.value.code == "incomplete_visual_page_coverage"

    # 2. Sparse genuine signature/stamp page (ink=0.08) + short OCR -> ACCEPTED
    doc_sparse, _, _ = parse_and_validate_structural_page(
        short_fragment_json,
        lang=TargetLang.EN,
        source_text="Assinatura Presidente",
        visual_ink_row_ratio=0.08,
        source_is_ocr=True,
    )
    assert doc_sparse.page_archetype == "despacho"

    # 3. Dense scanned page + short OCR + complete full-page vision translation (>= 260 compact chars) -> ACCEPTED
    full_vision_json = _wrap_structural_en(
        [
            "Judicial District Court Official Criminal Notification regarding proceedings and summons.",
            "The accused is hereby formally notified to appear before the Criminal Court on the scheduled date to provide statements and submit relevant evidence under applicable criminal procedure.",
            "Failure to attend without lawful justification will result in procedural sanctions as set forth by law.",
        ]
    )
    doc_full, _, _ = parse_and_validate_structural_page(
        full_vision_json,
        lang=TargetLang.EN,
        source_text="Tribunal Judicial Notificação 40 chars",
        visual_ink_row_ratio=0.62,
        source_is_ocr=True,
    )
    assert doc_full.page_archetype == "despacho"


def test_item12_retry_source_and_image_preservation_prompts() -> None:
    lang_prompt = build_language_retry_prompt(TargetLang.EN, "Bad PT leak text", source_text="Texto original PT com data 12-05-2026.")
    assert "<<<BEGIN SOURCE PAGE>>>" in lang_prompt
    assert "Texto original PT com data 12-05-2026." in lang_prompt

    comp_prompt = build_retry_prompt(TargetLang.FR, "Truncated", source_text="Texte source complet.")
    assert "<<<BEGIN SOURCE PAGE>>>" in comp_prompt
    assert "Texte source complet." in comp_prompt

    fmt_only_prompt = build_retry_prompt(TargetLang.FR, "Complete formatting fix")
    assert "<<<BEGIN SOURCE PAGE>>>" not in fmt_only_prompt


def test_item13_continuation_header_and_footer_preserves_novel_metadata_and_suppresses_repeats(tmp_path: Path) -> None:
    b1 = StructuralPageBundle(
        page_number=1,
        document=PageStructuralDocument.model_validate(
            {
                "page_archetype": "despacho",
                "document_starts_here": True,
                "continuation_from_previous": False,
                "header_stationery": {
                    "present": True,
                    "center_institution_lines": ["District Court of Beja", "Local Criminal Section"],
                },
                "footer_stationery": {
                    "present": True,
                    "court_contact_lines": ["Rua Principal, 7800-111 Beja"],
                },
                "regions": [{"kind": "flow_block", "flow_items": [{"text": "First page body paragraph for Case 111/26.0TSTXX."}]}],
            }
        ),
    )
    b2 = StructuralPageBundle(
        page_number=2,
        document=PageStructuralDocument.model_validate(
            {
                "page_archetype": "despacho",
                "document_starts_here": False,
                "continuation_from_previous": True,
                "header_stationery": {
                    "present": True,
                    "center_institution_lines": ["District Court of Beja", "Novel Joined Case Ref 222/26.0TSTXX"],
                    "sub_line": "Urgent Detention Addendum",
                },
                "footer_stationery": {
                    "present": True,
                    "court_contact_lines": ["Rua Principal, 7800-111 Beja", "beja.novo@example.test"],
                },
                "regions": [{"kind": "flow_block", "flow_items": [{"text": "Second page continuation body text."}]}],
            }
        ),
    )
    out = tmp_path / "cont_check.docx"
    assemble_structural_docx([b1, b2], out, lang=TargetLang.EN)
    all_text = _docx_all_text(out)
    assert "District Court of Beja" in all_text
    assert "Novel Joined Case Ref 222/26.0TSTXX" in all_text
    assert "Urgent Detention Addendum" in all_text
    assert "beja.novo@example.test" in all_text
    # Ensure page 1's repeated institution title wasn't duplicated as a body paragraph on page 2
    doc = Document(out)
    body_lines = [p.text for p in doc.paragraphs]
    assert "District Court of Beja" not in body_lines


def test_item14_partial_docx_preserved_for_recovery_but_blocked_from_delivery_and_fees(tmp_path: Path) -> None:
    pages_dir = tmp_path / "run" / "pages"
    pages_dir.mkdir(parents=True)
    (pages_dir / "page_0001.txt").write_text("partial approved page one words", encoding="utf-8")
    partial_path = tmp_path / "sample_EN_20260101_010101_PARTIAL.docx"
    doc = Document()
    doc.add_paragraph("partial approved page one words")
    doc.save(partial_path)

    # 1. Incomplete seed must never compute billable fee or word count from partial_docx
    seed = build_seed_from_run(
        pdf_path=tmp_path / "sample.pdf",
        lang="EN",
        output_docx=None,
        partial_docx=partial_path,
        pages_dir=pages_dir,
        completed_pages=1,
        completed_at="2026-01-01T01:01:01",
        default_rate_per_word=0.10,
    )
    assert seed.partial_docx == partial_path
    assert seed.output_docx is None
    assert seed.word_count == 0
    assert seed.expected_total == 0.0

    # 2. translation_job_docx_path blocks BOTH missing output_docx (with partial_docx fallback) AND _PARTIAL.docx masquerading as output_docx
    bad_job_partial_only = {
        "status": "completed",
        "job_kind": "translate",
        "result": {"save_seed": {"output_docx": None, "partial_docx": str(partial_path)}},
    }
    with pytest.raises(ValueError, match="partial outputs are for recovery only"):
        translation_job_docx_path(bad_job_partial_only)

    bad_job_failed_status = {
        "status": "failed",
        "job_kind": "translate",
        "result": {"save_seed": {"output_docx": None, "partial_docx": str(partial_path)}},
    }
    with pytest.raises(ValueError):
        translation_job_docx_path(bad_job_failed_status)

    bad_job_spoofed = {
        "status": "completed",
        "job_kind": "translate",
        "result": {"save_seed": {"output_docx": str(partial_path), "partial_docx": str(partial_path)}},
    }
    with pytest.raises(ValueError, match="partial outputs are for recovery only"):
        translation_job_docx_path(bad_job_spoofed)

    # 3. save_translation_row and save_interpretation_row never promote partial_docx to translated_docx_path
    db_path = tmp_path / "joblog.sqlite3"
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")
    saved_tr = save_translation_row(
        settings_path=settings_path,
        job_log_db_path=db_path,
        form_values={
            "translation_date": "2026-01-01",
            "word_count": "0",
            "rate_per_word": "0.10",
            "expected_total": "0.00",
        },
        seed_payload={
            "run_id": "run_partial_only",
            "target_lang": "EN",
            "output_docx": None,
            "partial_docx": str(partial_path),
            "pdf_path": str(tmp_path / "sample.pdf"),
            "lang": "EN",
        },
    )
    assert saved_tr["saved_result"]["translated_docx_path"] is None
    assert partial_path.is_file()  # Preserved for recovery!

    from dataclasses import asdict
    from legalpdf_translate.joblog_flow import build_blank_interpretation_seed

    interp_seed_payload = asdict(build_blank_interpretation_seed())
    interp_seed_payload["output_docx"] = None
    interp_seed_payload["partial_docx"] = str(partial_path)
    interp_seed_payload["pdf_path"] = None
    saved_interp = save_interpretation_row(
        settings_path=settings_path,
        job_log_db_path=db_path,
        form_values={
            "case_number": "10/26.0TSTXX",
            "case_entity": "Court",
            "case_city": "Beja",
            "service_date": "2026-01-01",
            "lang": "EN",
            "rate_per_word": "0",
            "expected_total": "50.00",
        },
        seed_payload=interp_seed_payload,
    )
    assert saved_interp["saved_result"]["translated_docx_path"] is None
    assert partial_path.is_file()
