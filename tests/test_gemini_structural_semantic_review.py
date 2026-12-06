"""Tests for independent Gemini semantic verification and v10->v11 settings migration."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import fitz
import pytest

import legalpdf_translate.gemini_structural_semantic_review as gssr
import legalpdf_translate.user_settings as user_settings
import legalpdf_translate.workflow as workflow_module
from legalpdf_translate.accounting_policy import gemini_accounting_policy
from legalpdf_translate.gemini_client import GeminiInteractionsClient
from legalpdf_translate.openai_client import ApiCallError, ApiCallResult
from legalpdf_translate.types import ImageMode, OcrMode, ReasoningEffort, RunConfig, TargetLang
from legalpdf_translate.usage_accounting import current_accounting_binding
from legalpdf_translate.workflow import TranslationWorkflow


def _create_pdf(path: Path, pages: list[str]) -> None:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((64, 72), text)
    doc.save(path)
    doc.close()


def _structural_payload(body_lines: list[str], *, lang: str = "EN") -> dict[str, object]:
    font_pref = "arial_12_5" if lang == "AR" else "times_12"
    align = "right" if lang == "AR" else "left"
    return {
        "schema_version": "gemini_structural_v1",
        "page_archetype": "despacho",
        "document_starts_here": True,
        "continuation_from_previous": False,
        "margins_pt": {"left": 54.0, "right": 54.0, "top": 48.0, "bottom": 48.0},
        "font_preference": font_pref,
        "header_stationery": {"present": False},
        "footer_stationery": {"present": False},
        "regions": [
            {
                "kind": "flow_block",
                "flow_items": [
                    {
                        "item_type": "paragraph",
                        "text": line,
                        "align": align,
                        "size_role": "body",
                    }
                    for line in body_lines
                ],
            }
        ],
    }


def _inventory_json() -> str:
    return json.dumps(
        {
            "critical_legal_facts": ["Dispositive judicial order", "Case 100/26.0TSTXX"],
            "obligations_and_deadlines": ["Within 10 days"],
            "negations_and_exceptions": ["Nothing except statutory costs"],
            "dispositive_orders": ["Order to pay 1250,00 EUR"],
            "parties_and_roles": ["Arguido"],
            "dates_amounts_identifiers": ["100/26.0TSTXX", "1250,00 €"],
            "enumerated_items": ["a)", "b)", "c)"],
            "peripheral_items": [],
            "source_legibility_ok": True,
            "source_coverage_notes": [],
        },
        ensure_ascii=False,
    )


def _clean_stage2_json() -> str:
    return json.dumps(
        {
            "findings": [],
            "patches": [],
            "requires_manual_review": False,
            "summary": "All clauses verified accurately.",
        },
        ensure_ascii=False,
    )


def _clean_stage3_json() -> str:
    return json.dumps(
        {
            "verified_clean": True,
            "remaining_findings": [],
            "manual_review_required": False,
            "summary": "Independent verification passed.",
        },
        ensure_ascii=False,
    )


def _make_scripted_gemini_client(
    *,
    structural_by_page: dict[int, dict[str, object]],
    stage2_by_page: dict[int, dict[str, object]] | None = None,
    stage3_by_page: dict[int, dict[str, object]] | None = None,
    raise_on_semantic: Exception | None = None,
    raw_semantic_override: str | None = None,
) -> type[GeminiInteractionsClient]:
    class _ScriptedGemini(GeminiInteractionsClient):
        def __init__(self) -> None:
            super().__init__(api_key="fake-gem-key", model="gemini-4-neon", max_transport_retries=0)
            self.calls: list[dict[str, object]] = []

        def create_page_response(self, **kwargs):
            rf_name = str((kwargs.get("response_format") or {}).get("name") or "")
            prompt = str(kwargs.get("prompt_text") or "")
            binding = current_accounting_binding()
            self.calls.append(
                {
                    "rf_name": rf_name,
                    "prompt_text": prompt,
                    "instructions": str(kwargs.get("instructions") or ""),
                    "image_data_url": kwargs.get("image_data_url"),
                    "accounting_purpose": getattr(binding, "purpose", None),
                }
            )
            page_num = 1
            for token in ("PAGE 2", "Page 2"):
                if token in prompt:
                    page_num = 2
                    break

            if rf_name == "gemini_structural_v1":
                payload = structural_by_page.get(page_num) or structural_by_page[1]
                return ApiCallResult(
                    raw_output=json.dumps(payload, ensure_ascii=False),
                    usage={"input_tokens": 120, "output_tokens": 90, "reasoning_tokens": 20, "total_tokens": 230},
                    response_id=f"struct-{len(self.calls)}",
                    response_status="completed",
                    model="gemini-4-neon",
                    effort=str(kwargs.get("effort") or "high"),
                )

            if raise_on_semantic is not None:
                raise raise_on_semantic
            if raw_semantic_override is not None:
                return ApiCallResult(
                    raw_output=raw_semantic_override,
                    usage={"input_tokens": 60, "output_tokens": 40, "reasoning_tokens": 10, "total_tokens": 110},
                    response_id=f"sem-raw-{len(self.calls)}",
                    response_status="completed",
                    model="gemini-4-neon",
                    effort=str(kwargs.get("effort") or "high"),
                )

            if rf_name == "semantic_source_inventory_v1":
                raw = _inventory_json()
            elif rf_name == "semantic_comparison_v1":
                raw = json.dumps(
                    (stage2_by_page or {}).get(page_num) or json.loads(_clean_stage2_json()),
                    ensure_ascii=False,
                )
            elif rf_name == "semantic_final_verify_v1":
                raw = json.dumps(
                    (stage3_by_page or {}).get(page_num) or json.loads(_clean_stage3_json()),
                    ensure_ascii=False,
                )
            else:
                raise AssertionError(f"Unexpected response_format: {rf_name}")

            return ApiCallResult(
                raw_output=raw,
                usage={"input_tokens": 80, "output_tokens": 45, "reasoning_tokens": 15, "total_tokens": 140},
                response_id=f"sem-{len(self.calls)}",
                response_status="completed",
                model="gemini-4-neon",
                effort=str(kwargs.get("effort") or "high"),
            )

    return _ScriptedGemini


def _patch_offline_workflow_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gem-key")
    monkeypatch.setattr(workflow_module, "load_environment", lambda: None)
    monkeypatch.setattr(workflow_module, "load_gui_settings", lambda: {"translation_provider": "gemini"})
    monkeypatch.setattr(
        workflow_module,
        "run_translation_auth_test",
        lambda *a, **k: SimpleNamespace(
            ok=True,
            status="ok",
            message="ok",
            credential_source=SimpleNamespace(kind="env", name="GEMINI_API_KEY"),
            status_code=200,
            exception_class="",
        ),
    )


def test_settings_v10_to_v11_migration_resets_legacy_decisions_and_defaults_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert user_settings.SETTINGS_SCHEMA_VERSION == 11
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(user_settings, "settings_path", lambda: settings_file)
    settings_file.write_text(
        json.dumps(
            {
                "settings_schema_version": 10,
                "gemini_decisions_advisory_enabled": True,
                "default_lang": "AR",
            }
        ),
        encoding="utf-8",
    )

    loaded_v10 = user_settings.load_gui_settings()
    assert loaded_v10["gemini_decisions_advisory_enabled"] is False
    assert loaded_v10["gemini_semantic_review_policy"] == "standard"

    settings_file.write_text(
        json.dumps(
            {
                "settings_schema_version": 11,
                "gemini_decisions_advisory_enabled": True,
                "gemini_semantic_review_policy": "enhanced",
                "default_lang": "AR",
            }
        ),
        encoding="utf-8",
    )
    loaded_v11 = user_settings.load_gui_settings()
    assert loaded_v11["gemini_decisions_advisory_enabled"] is True
    assert loaded_v11["gemini_semantic_review_policy"] == "enhanced"


_LOW_RISK_SOURCE = (
    "Processo n. 10/26.0TSTXX.\n"
    "Certidão de remessa de expediente administrativo relativo à\n"
    "tramitação regular dos autos, contendo identificação completa\n"
    "das partes e indicação da secção competente da secretaria\n"
    "judicial para efeitos de registo e arquivo no processo."
)
_LOW_RISK_EN = (
    "Case No. 10/26.0TSTXX. Certificate of transmission of administrative\n"
    "correspondence regarding the regular course of the proceedings,\n"
    "containing complete identification of the parties and the competent\n"
    "registry section for filing purposes."
)


@pytest.mark.parametrize(
    ("policy", "source_text", "expected_stages", "expected_status"),
    [
        ("standard", _LOW_RISK_SOURCE, ["semantic_comparison_v1"], "verification_completed"),
        ("standard", "Processo n. 10/26.0TSTXX.\nPelo exposto, condeno o arguido no prazo de 10 dias.", ["semantic_source_inventory_v1", "semantic_comparison_v1"], "verification_completed"),
        ("enhanced", _LOW_RISK_SOURCE, ["semantic_source_inventory_v1", "semantic_comparison_v1"], "verification_completed"),
        ("maximum", _LOW_RISK_SOURCE, ["semantic_source_inventory_v1", "semantic_comparison_v1", "semantic_final_verify_v1"], "verification_completed"),
        ("fast_structural_only", _LOW_RISK_SOURCE, [], "verification_intentionally_skipped"),
    ],
)
def test_adaptive_semantic_review_policies_dispatch_expected_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    source_text: str,
    expected_stages: list[str],
    expected_status: str,
) -> None:
    _patch_offline_workflow_env(monkeypatch)
    pdf = tmp_path / "sample.pdf"
    outdir = tmp_path / "out"
    outdir.mkdir()
    _create_pdf(pdf, [source_text])

    client_cls = _make_scripted_gemini_client(
        structural_by_page={1: _structural_payload([_LOW_RISK_EN], lang="EN")}
    )
    client = client_cls()
    cfg = RunConfig(
        pdf_path=pdf,
        output_dir=outdir,
        target_lang=TargetLang.EN,
        effort=ReasoningEffort.HIGH,
        image_mode=ImageMode.OFF,
        ocr_mode=OcrMode.OFF,
        workers=1,
        resume=False,
        gemini_decisions_advisory_enabled=False,
        gemini_semantic_review_policy=policy,
    )
    summary = TranslationWorkflow(
        client=client,
        gui_settings={"translation_provider": "gemini", "gemini_decisions_advisory_enabled": False},
        accounting_policy=gemini_accounting_policy(),
    ).run(cfg)

    assert summary.success is True
    sem_stages = [c["rf_name"] for c in client.calls if str(c["rf_name"]).startswith("semantic_")]
    assert sem_stages == expected_stages
    payload = json.loads(summary.run_summary_path.read_text(encoding="utf-8"))
    qv = payload["quality_verification"]
    assert qv["semantic_review_status"] == expected_status
    assert qv["semantic_review_policy"] == policy
    # Prompt independence: reassuring quality_risk_score wording never appears in semantic prompts.
    for c in client.calls:
        if str(c["rf_name"]).startswith("semantic_"):
            assert "quality_risk_score" not in str(c["prompt_text"])
            assert "passed validation" not in str(c["prompt_text"]).lower()


@pytest.mark.parametrize(
    ("lang", "source_page", "initial_slot", "patched_slot", "finding_cat"),
    [
        (
            TargetLang.EN,
            "Processo 100/26.0TSTXX.\nPelo exposto, condeno ao pagamento de 1250,00 € no prazo de 10 dias.\n",
            "Case 100/26.0TSTXX. Acquitted of paying 1250,00 € within 10 days.",
            "Case 100/26.0TSTXX. Therefore, I order payment of 1250,00 € within 10 days.",
            "dispositive_omission",
        ),
        (
            TargetLang.FR,
            "Processo 200/26.0TSTXX.\nNão há lugar a aplicação da medida.\na) Primeiro.\nb) Segundo.\nc) Terceiro.",
            "Procès 200/26.0TSTXX. Il y a lieu d'appliquer la mesure.\na) Premier.\nb) Deuxième.",
            "Procès 200/26.0TSTXX. Il n'y a pas lieu d'appliquer la mesure.\na) Premier.\nb) Deuxième.\nc) Troisième.",
            "negation_reversal",
        ),
        (
            TargetLang.AR,
            "Processo [[300/26.0TSTXX]].\nPelo exposto, absolvo o arguido.\nMontante [[1250,00 €]].",
            "القضية \u2066[[300/26.0TSTXX]]\u2069. بناءً عليه، يُدان المتهم. المبلغ \u2066[[1250,00 €]]\u2069.",
            "القضية \u2066[[300/26.0TSTXX]]\u2069. وبناءً عليه، تقرر المحكمة براءة المتهم. المبلغ \u2066[[1250,00 €]]\u2069.",
            "negation_reversal",
        ),
    ],
)
def test_injected_semantic_defects_detected_patched_verified_and_rendered_in_docx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lang: TargetLang,
    source_page: str,
    initial_slot: str,
    patched_slot: str,
    finding_cat: str,
) -> None:
    _patch_offline_workflow_env(monkeypatch)
    pdf = tmp_path / f"defect_{lang.value}.pdf"
    outdir = tmp_path / "out"
    outdir.mkdir()
    _create_pdf(pdf, [source_page])

    stage2_payload = {
        "findings": [
            {
                "severity": "critical",
                "category": finding_cat,
                "slot_id": "r0.flow[0]",
                "title": "Critical legal meaning mismatch",
                "message": "Detected legal defect in translated paragraph.",
                "source_excerpt": source_page[:80],
                "translation_excerpt": initial_slot[:80],
                "action_needed": "Verify corrected clause in Word.",
            }
        ],
        "patches": [
            {
                "slot_id": "r0.flow[0]",
                "corrected_text": patched_slot,
                "reason": "Restore accurate legal order/negation/items/amount",
                "finding_index": 0,
            }
        ],
        "requires_manual_review": False,
        "summary": "Applied targeted semantic correction.",
    }
    client_cls = _make_scripted_gemini_client(
        structural_by_page={1: _structural_payload([initial_slot], lang=lang.value)},
        stage2_by_page={1: stage2_payload},
    )
    client = client_cls()
    cfg = RunConfig(
        pdf_path=pdf,
        output_dir=outdir,
        target_lang=lang,
        effort=ReasoningEffort.HIGH,
        image_mode=ImageMode.OFF,
        ocr_mode=OcrMode.OFF,
        workers=1,
        resume=False,
        gemini_decisions_advisory_enabled=False,
        gemini_semantic_review_policy="standard",
    )
    summary = TranslationWorkflow(
        client=client,
        gui_settings={"translation_provider": "gemini"},
        accounting_policy=gemini_accounting_policy(),
    ).run(cfg)

    assert summary.success is True
    assert summary.output_docx is not None and summary.output_docx.is_file()
    payload = json.loads(summary.run_summary_path.read_text(encoding="utf-8"))
    qv = payload["quality_verification"]
    assert qv["semantic_review_status"] == "verification_completed_with_corrections"
    assert qv["corrections_applied_count"] == 1
    assert qv["pages_corrected"] == 1
    assert qv["delivery_ready"] is True
    # Tokens from semantic calls must be included in run_summary totals and accounting_context purpose bound cleanly.
    assert payload["totals"]["total_tokens"] == 230 + (140 * len([c for c in client.calls if str(c["rf_name"]).startswith("semantic_")]))
    sem_purposes = {c["accounting_purpose"] for c in client.calls if str(c["rf_name"]).startswith("semantic_")}
    assert sem_purposes & {"semantic_inventory", "semantic_correction", "semantic_audit", "semantic_verification"}
    with ZipFile(summary.output_docx) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")
    expected_probe = (
        "1250,00" if lang == TargetLang.EN else ("Troisième" if lang == TargetLang.FR else "براءة المتهم")
    )
    assert expected_probe in doc_xml


def test_fail_closed_when_patch_breaks_ar_locked_token_or_api_errors_or_ocr_lacks_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_offline_workflow_env(monkeypatch)

    # Case 1: AR patch drops [[300/26.0TSTXX]] -> rejected by parse_and_validate_structural_page, original page preserved, critical_delivery_block=True
    pdf1 = tmp_path / "ar_patch_break.pdf"
    out1 = tmp_path / "out1"
    out1.mkdir()
    _create_pdf(pdf1, ["Processo 300/26.0TSTXX.\nPelo exposto, condeno."])
    broken_patch = {
        "findings": [
            {
                "severity": "critical",
                "category": "dispositive_omission",
                "slot_id": "r0.flow[0]",
                "title": "Omission detected",
                "message": "Needs fix",
                "source_excerpt": "Pelo exposto",
                "translation_excerpt": "broken",
                "action_needed": "Fix in Word.",
            }
        ],
        "patches": [
            {
                "slot_id": "r0.flow[0]",
                "corrected_text": "بناءً عليه، تمت الإدانة بدون رقم القضية.",
                "reason": "Drops token accidentally",
                "finding_index": 0,
            }
        ],
        "requires_manual_review": False,
        "summary": "Attempted patch",
    }
    c1 = _make_scripted_gemini_client(
        structural_by_page={1: _structural_payload(["القضية \u2066[[300/26.0TSTXX]]\u2069 بناءً عليه، تقرر."], lang="AR")},
        stage2_by_page={1: broken_patch},
    )()
    res1 = TranslationWorkflow(client=c1, gui_settings={"translation_provider": "gemini"}).run(
        RunConfig(
            pdf_path=pdf1,
            output_dir=out1,
            target_lang=TargetLang.AR,
            effort=ReasoningEffort.HIGH,
            image_mode=ImageMode.OFF,
            ocr_mode=OcrMode.OFF,
            workers=1,
            resume=False,
        )
    )
    assert res1.success is True and res1.output_docx is not None
    p1 = json.loads(res1.run_summary_path.read_text(encoding="utf-8"))
    assert p1["quality_verification"]["semantic_review_status"] == "manual_review_required"
    assert p1["quality_verification"]["critical_delivery_block"] is True
    assert p1["quality_verification"]["delivery_ready"] is False
    assert any(w["category"] == "verification_error" and w["correction_attempted"] and not w["correction_succeeded"] for w in p1["quality_verification"]["warnings"])
    with ZipFile(res1.output_docx) as zf:
        assert "300/26.0TSTXX" in zf.read("word/document.xml").decode("utf-8")

    # Case 2: API failure or truncated JSON during semantic review -> verification_failed, DOCX still available, delivery blocked
    pdf2 = tmp_path / "api_fail.pdf"
    out2 = tmp_path / "out2"
    out2.mkdir()
    _create_pdf(pdf2, ["Processo 400/26.0TSTXX.\nNotificação."])
    c2 = _make_scripted_gemini_client(
        structural_by_page={1: _structural_payload(["Case 400/26.0TSTXX Notification."], lang="EN")},
        raise_on_semantic=ApiCallError(
            "upstream timeout",
            status_code=504,
            exception_class="TimeoutError",
            transport_retries_count=0,
            last_backoff_seconds=0.0,
            total_backoff_seconds=0.0,
            rate_limit_hit=False,
        ),
    )()
    res2 = TranslationWorkflow(client=c2, gui_settings={"translation_provider": "gemini"}).run(
        RunConfig(pdf_path=pdf2, output_dir=out2, target_lang=TargetLang.EN, image_mode=ImageMode.OFF, ocr_mode=OcrMode.OFF, workers=1, resume=False)
    )
    assert res2.success is True and res2.output_docx is not None
    p2 = json.loads(res2.run_summary_path.read_text(encoding="utf-8"))
    assert p2["quality_verification"]["semantic_review_status"] == "verification_failed"
    assert p2["quality_verification"]["critical_delivery_block"] is True
    assert p2["quality_verification"]["delivery_ready"] is False

    c3 = _make_scripted_gemini_client(
        structural_by_page={1: _structural_payload(["Case 400/26.0TSTXX Notification."], lang="EN")},
        raw_semantic_override="{truncated json",
    )()
    out3 = tmp_path / "out3"
    out3.mkdir()
    res3 = TranslationWorkflow(client=c3, gui_settings={"translation_provider": "gemini"}).run(
        RunConfig(pdf_path=pdf2, output_dir=out3, target_lang=TargetLang.EN, image_mode=ImageMode.OFF, ocr_mode=OcrMode.OFF, workers=1, resume=False)
    )
    p3 = json.loads(res3.run_summary_path.read_text(encoding="utf-8"))
    assert p3["quality_verification"]["semantic_review_status"] == "verification_failed"
    assert p3["quality_verification"]["critical_delivery_block"] is True

    # Case 3: Partial/sparse OCR without image grounding -> verification_incomplete (never verification_completed!)
    pages_dir = tmp_path / "partial_ocr_run" / "pages"
    pages_dir.mkdir(parents=True)
    run_dir = pages_dir.parent
    (pages_dir / "page_0001.structural.json").write_text(
        json.dumps(_structural_payload(["Fragment"], lang="EN")),
        encoding="utf-8",
    )
    (pages_dir / "page_0001.txt").write_text("Fragment", encoding="utf-8")
    (pages_dir / "page_0001.source.txt").write_text("Curto", encoding="utf-8")
    fake_state = SimpleNamespace(pages={"1": {"ocr_partial_coverage_suspect": True, "ocr_used": True}})
    missing_pdf = tmp_path / "does_not_exist.pdf"
    sem_res = gssr.run_gemini_structural_semantic_review(
        client=c2,
        config=RunConfig(pdf_path=missing_pdf, output_dir=tmp_path, target_lang=TargetLang.EN),
        paths=SimpleNamespace(run_dir=run_dir, pages_dir=pages_dir),
        run_state=fake_state,
        selected_pages=[1],
    )
    assert sem_res.status == "verification_incomplete"
    assert sem_res.pages_incomplete == 1
    assert sem_res.api_calls_count == 0
    assert any(w["category"] == "ocr_partial_coverage" for w in sem_res.warnings)


def test_provenance_cache_reuse_and_invalidation_on_glossary_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_offline_workflow_env(monkeypatch)
    pdf = tmp_path / "prov.pdf"
    outdir = tmp_path / "out"
    outdir.mkdir()
    _create_pdf(pdf, [_LOW_RISK_SOURCE])

    pages_dir = outdir / "prov_EN_run" / "pages"
    pages_dir.mkdir(parents=True)
    run_dir = pages_dir.parent
    (pages_dir / "page_0001.structural.json").write_text(
        json.dumps(_structural_payload(["Case 10/26.0TSTXX. Administrative record dispatch certificate."], lang="EN")),
        encoding="utf-8",
    )
    (pages_dir / "page_0001.txt").write_text("Case 10/26.0TSTXX. Administrative record dispatch certificate.", encoding="utf-8")
    (pages_dir / "page_0001.source.txt").write_text(_LOW_RISK_SOURCE, encoding="utf-8")

    client = _make_scripted_gemini_client(
        structural_by_page={1: _structural_payload(["Case 500/26.0TSTXX. Brief text."], lang="EN")}
    )()
    cfg = RunConfig(pdf_path=pdf, output_dir=outdir, target_lang=TargetLang.EN, resume=True, gemini_semantic_review_policy="standard")
    state = SimpleNamespace(pages={"1": {}})

    res1 = gssr.run_gemini_structural_semantic_review(
        client=client,
        config=cfg,
        paths=SimpleNamespace(run_dir=run_dir, pages_dir=pages_dir),
        run_state=state,
        selected_pages=[1],
        glossary_digest="digest-v1",
    )
    assert res1.status == "verification_completed"
    assert res1.api_calls_count == 1
    assert (run_dir / "semantic_review" / "page_0001.review.json").is_file()

    # Identical provenance reuses verified cache -> 0 new API calls
    res2 = gssr.run_gemini_structural_semantic_review(
        client=client,
        config=cfg,
        paths=SimpleNamespace(run_dir=run_dir, pages_dir=pages_dir),
        run_state=state,
        selected_pages=[1],
        glossary_digest="digest-v1",
    )
    assert res2.status == "verification_completed"
    assert res2.api_calls_count == 0
    assert res2.pages[1].get("reused_from_cache") is True

    # Changed glossary digest invalidates SHA-256 provenance -> triggers fresh semantic verification
    res3 = gssr.run_gemini_structural_semantic_review(
        client=client,
        config=cfg,
        paths=SimpleNamespace(run_dir=run_dir, pages_dir=pages_dir),
        run_state=state,
        selected_pages=[1],
        glossary_digest="digest-v2",
    )
    assert res3.status == "verification_completed"
    assert res3.api_calls_count == 1


def test_stage3_empty_findings_unverified_rejects_patch_and_restores_backup(tmp_path: Path) -> None:
    source_text = "Processo 123/26.0TSTXX em Testville com texto suficiente para passar a validação estrutural da página inteira sem erro."
    pdf = tmp_path / "src.pdf"
    _create_pdf(pdf, [source_text])
    outdir = tmp_path / "out"
    outdir.mkdir()
    run_dir = outdir / "src_AR_run"
    pages_dir = run_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    body_text = "الملف [[123/26.0TSTXX]] في [[Testville]] مع نص إضافي كافٍ لقبول الصفحة."
    (pages_dir / "page_0001.structural.json").write_text(
        json.dumps(_structural_payload([body_text], lang="AR"), ensure_ascii=False),
        encoding="utf-8",
    )
    (pages_dir / "page_0001.txt").write_text(body_text, encoding="utf-8")
    (pages_dir / "page_0001.source.txt").write_text(source_text, encoding="utf-8")
    primary_before = (pages_dir / "page_0001.structural.json").read_text(encoding="utf-8")

    class _Stage3RejectClient:
        def create_page_response(self, *, response_format=None, **_kw):
            name = (response_format or {}).get("name")
            if name == "semantic_source_inventory_v1":
                raw = json.dumps({"critical_legal_facts": ["Fact"], "source_legibility_ok": True})
            elif name == "semantic_comparison_v1":
                raw = json.dumps(
                    {
                        "verified_clean": False,
                        "findings": [
                            {
                                "severity": "critical",
                                "category": "meaning_distortion",
                                "slot_id": "r0.flow[0]",
                                "title": "Omission",
                                "message": "Missing deadline clause.",
                            }
                        ],
                        "patches": [
                            {
                                "slot_id": "r0.flow[0]",
                                "corrected_text": "الملف [[123/26.0TSTXX]] في [[Testville]] مع أجل جديد.",
                                "reason": "Add missing clause",
                                "finding_index": 0,
                            }
                        ],
                        "requires_manual_review": False,
                        "summary": "Patched.",
                    }
                )
            else:
                raw = json.dumps(
                    {
                        "verified_clean": False,
                        "remaining_findings": [],
                        "manual_review_required": True,
                        "summary": "Verifier did not clear page despite empty findings list.",
                    }
                )
            return SimpleNamespace(raw_output=raw, usage={"input_tokens": 50, "output_tokens": 20})

    cfg = RunConfig(pdf_path=pdf, output_dir=outdir, target_lang=TargetLang.AR, gemini_semantic_review_policy="enhanced")
    res = gssr.run_gemini_structural_semantic_review(
        client=_Stage3RejectClient(),
        config=cfg,
        paths=SimpleNamespace(run_dir=run_dir, pages_dir=pages_dir),
        run_state=SimpleNamespace(pages={"1": {"status": "done", "visual_ink_row_ratio": 0.1}}),
        selected_pages=[1],
    )
    assert res.corrections_applied_count == 0
    assert res.pages_corrected == 0
    assert res.status == "manual_review_required"
    assert (pages_dir / "page_0001.structural.json").read_text(encoding="utf-8") == primary_before


def test_ocr_used_without_image_and_error_usage_accounting(tmp_path: Path) -> None:
    pdf = tmp_path / "missing_ocr.pdf"
    outdir = tmp_path / "out"
    outdir.mkdir()
    run_dir = outdir / "ocr_AR_run"
    pages_dir = run_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    src1 = "Texto extraído por OCR com mais de quarenta caracteres no processo 123/26.0TSTXX em Testville."
    body1 = "نص مترجم للملف [[123/26.0TSTXX]] في [[Testville]]."
    (pages_dir / "page_0001.structural.json").write_text(
        json.dumps(_structural_payload([body1], lang="AR"), ensure_ascii=False),
        encoding="utf-8",
    )
    (pages_dir / "page_0001.txt").write_text(body1, encoding="utf-8")
    (pages_dir / "page_0001.source.txt").write_text(src1, encoding="utf-8")

    class _NoCallClient:
        def create_page_response(self, **_kw):
            raise AssertionError("No API call expected when OCR image is unavailable")

    cfg = RunConfig(pdf_path=pdf, output_dir=outdir, target_lang=TargetLang.AR, gemini_semantic_review_policy="standard")
    res = gssr.run_gemini_structural_semantic_review(
        client=_NoCallClient(),
        config=cfg,
        paths=SimpleNamespace(run_dir=run_dir, pages_dir=pages_dir),
        run_state=SimpleNamespace(pages={"1": {"status": "done", "ocr_used": True, "ocr_partial_coverage_suspect": False}}),
        selected_pages=[1],
    )
    assert res.status == "verification_incomplete"
    assert res.pages_incomplete == 1

    # ApiCallError carrying attempt_usage accumulates tokens even on failure
    class _UsageErrorClient:
        def create_page_response(self, **_kw):
            err = ApiCallError(
                "timeout after partial retry",
                status_code=504,
                exception_class="TimeoutError",
                transport_retries_count=1,
                last_backoff_seconds=0.1,
                total_backoff_seconds=0.1,
                rate_limit_hit=False,
            )
            err.attempt_usage = [{"input_tokens": 110, "output_tokens": 25}, {"input_tokens": 120, "output_tokens": 0}]
            raise err

    src2 = "Comunicação judicial digital ordinária no processo 123/26.0TSTXX sem OCR em Testville com conteúdo extenso."
    body2 = "إخطار رقمي في الملف [[123/26.0TSTXX]] في [[Testville]]."
    (pages_dir / "page_0002.structural.json").write_text(
        json.dumps(_structural_payload([body2], lang="AR"), ensure_ascii=False),
        encoding="utf-8",
    )
    (pages_dir / "page_0002.txt").write_text(body2, encoding="utf-8")
    (pages_dir / "page_0002.source.txt").write_text(src2, encoding="utf-8")
    res_err = gssr.run_gemini_structural_semantic_review(
        client=_UsageErrorClient(),
        config=cfg,
        paths=SimpleNamespace(run_dir=run_dir, pages_dir=pages_dir),
        run_state=SimpleNamespace(pages={"2": {"status": "done", "ocr_used": False}}),
        selected_pages=[2],
    )
    assert res_err.status == "verification_failed"
    assert res_err.api_calls_count == 2
    assert res_err.input_tokens == 230
    assert res_err.output_tokens == 25
