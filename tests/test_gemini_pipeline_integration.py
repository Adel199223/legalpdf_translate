"""Offline integration tests across Gemini 4 Neon stages and OpenAI compatibility."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from legalpdf_translate import metadata_autofill, ocr_engine, ocr_text_transport
from legalpdf_translate.accounting_policy import (
    gemini_accounting_policy,
    ordinary_accounting_policy,
    with_semantic_review_policy,
)
from legalpdf_translate.checkpoint import ordinary_semantic_audit_recipe
from legalpdf_translate.cost_guardrails import PricingSnapshot
from legalpdf_translate.gemini_client import GeminiInteractionsClient
from legalpdf_translate.ordinary_layout_accounting import (
    GEMINI_MODEL,
    GEMINI_PAGE_CEILING,
    MODEL as OPENAI_LAYOUT_MODEL,
    OrdinaryLayoutAccounting,
    PAGE_CEILING as OPENAI_PAGE_CEILING,
    layout_accounting_policy,
    verified_page_ceiling_for_provider,
)
from legalpdf_translate.ordinary_layout_contracts import LayoutSuggestionPolicy
from legalpdf_translate.semantic_review_billing import (
    GEMINI_MODEL as SEMANTIC_GEMINI_MODEL,
    GEMINI_POLICY,
    response_billing_evidence,
    strict_limits,
    usage_evidence,
)
from legalpdf_translate.semantic_review_model_policy import (
    GEMINI_VERSION,
    fresh_semantic_review_model_policy,
    validate_policy,
)
from legalpdf_translate.types import (
    OcrApiProvider,
    OcrEnginePolicy,
    OcrMode,
    RunConfig,
    TargetLang,
)
from legalpdf_translate.usage_accounting import DispatchAccounting, accounting_context
from legalpdf_translate.workflow_semantic_audit import fresh_recipe


def test_historical_openai_accounting_policy_and_layout_ceiling_unchanged() -> None:
    openai_policy = ordinary_accounting_policy()
    args = openai_policy.accounting_arguments(today=date(2026, 10, 15))
    assert args["pricing_snapshot"]["snapshot_id"] == "openai_public_standard_2026_10_15"
    layout_args = layout_accounting_policy().accounting_arguments(today=date(2026, 10, 9))
    assert layout_args["pricing_snapshot"]["snapshot_id"] == "layout_standard_2026_10_09"
    assert verified_page_ceiling_for_provider("gemini") == GEMINI_PAGE_CEILING
    gemini_args = gemini_accounting_policy().accounting_arguments()
    assert gemini_args["pricing_snapshot"]["snapshot_id"] == "gemini_public_standard_2026_11_28"


def test_gemini_semantic_review_policy_and_billing_evidence(tmp_path: Path) -> None:
    sem_policy = fresh_semantic_review_model_policy(primary_model="gemini-4-neon")
    assert sem_policy == {"version": GEMINI_VERSION, "model": SEMANTIC_GEMINI_MODEL}
    assert validate_policy(sem_policy) == sem_policy
    assert strict_limits({"semantic_review_billing_policy": GEMINI_POLICY}) is True

    # OpenAI default preserved when no primary_model supplied
    assert fresh_semantic_review_model_policy() == {
        "version": "dedicated_semantic_review_model_v1",
        "model": "gpt-6-astra",
    }

    extended = with_semantic_review_policy(gemini_accounting_policy(), sem_policy)
    args = extended.accounting_arguments()
    assert "gemini:semantic_audit:gemini-4-neon" in args["dispatch_limits"]

    # Raw usage admission & response evidence check (omitted service_tier defaults to "default")
    journal_dir = tmp_path / "journal"
    (journal_dir / "provider_responses").mkdir(parents=True)
    raw_body = json.dumps(
        {
            "id": "int-raw-1",
            "model": "gemini-4-neon",
            "status": "completed",
            "usage": {
                "total_input_tokens": 2000,
                "total_output_tokens": 300,
                "total_thought_tokens": 100,
                "total_cached_tokens": 0,
                "total_tokens": 2400,
            },
        }
    ).encode("utf-8")
    resp_path = (journal_dir / "provider_responses" / ("a" * 32)).with_suffix(".json")
    resp_path.write_bytes(raw_body)
    ev = {
        "path": f"provider_responses/{'a' * 32}.json",
        "sha256": hashlib.sha256(raw_body).hexdigest(),
        "bytes": len(raw_body),
        "json_status": "available",
    }
    _, billing_res = response_billing_evidence(
        journal_dir,
        ev,
        max_output_tokens=65536,
        response_id="int-raw-1",
        actual_model="gemini-4-neon",
        actual_service_tier="default",
        policy=GEMINI_POLICY,
    )
    assert billing_res["status"] == "available"


def test_fresh_recipe_for_gemini_validates_in_checkpoint() -> None:
    cfg = RunConfig(
        pdf_path=Path("sample.pdf"),
        output_dir=Path("out"),
        target_lang=TargetLang.AR,
        ocr_mode=OcrMode.AUTO,
        ocr_engine=OcrEnginePolicy.LOCAL_THEN_API,
        ocr_api_provider=OcrApiProvider.GEMINI,
    )
    from legalpdf_translate.ordinary_auto_layout import frozen_automatic_layout_policy
    from legalpdf_translate.checkpoint import sha256_of_text

    auto_pol = frozen_automatic_layout_policy()
    recipe = fresh_recipe(cfg, "gemini-4-neon", auto_pol, context_text="ctx", context_hash=sha256_of_text("ctx"))
    assert recipe["model"] == "gemini-4-neon"
    assert recipe["semantic_review_model_policy"]["model"] == "gemini-4-neon"
    assert recipe["ocr_text_transport_policy"] == "gemini_ocr_text_envelope_v1"

    validated = ordinary_semantic_audit_recipe(
        {
            "ordinary_semantic_audit_recipe": recipe,
            "ordinary_auto_layout_policy": auto_pol,
            "image_mode": "auto",
            "ocr_engine": "local_then_api",
            "strip_bidi_controls": True,
            "primary_assembly_recipe": {
                "version": "terminal_source_bound_folio_v4",
                "ordinary_auto_layout_policy": auto_pol,
            },
        }
    )
    assert validated is not None
    assert validated["model"] == "gemini-4-neon"


def test_layout_provider_factory_returns_gemini_client_for_gemini_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    client = OrdinaryLayoutAccounting.provider(
        None,
        LayoutSuggestionPolicy(GEMINI_MODEL, str(GEMINI_PAGE_CEILING), str(GEMINI_PAGE_CEILING), effort="xhigh"),
    )
    assert isinstance(client, GeminiInteractionsClient)
    assert client.model == "gemini-4-neon"

    monkeypatch.setenv("OPENAI_API_KEY", "oai-key")
    oai = OrdinaryLayoutAccounting.provider(
        None,
        LayoutSuggestionPolicy(OPENAI_LAYOUT_MODEL, str(OPENAI_PAGE_CEILING), str(OPENAI_PAGE_CEILING)),
    )
    assert oai.model == "gpt-5.2"


def test_gemini_ocr_engine_and_metadata_autofill_use_interactions(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, object]] = []

    class _FakeInteractions:
        def create(self, **kwargs):
            seen.append(kwargs)
            return SimpleNamespace(
                id="int-ocr-1",
                model=kwargs["model"],
                status="completed",
                output_text='{"case_city":"Beja","case_number":"12/25.0T9BJA"}',
                usage=SimpleNamespace(
                    total_input_tokens=80,
                    total_output_tokens=20,
                    total_thought_tokens=10,
                    total_cached_tokens=0,
                    total_tokens=110,
                ),
            )

    monkeypatch.setattr(ocr_engine.genai, "Client", lambda **kw: SimpleNamespace(interactions=_FakeInteractions()))
    engine = ocr_engine.GeminiApiOcrEngine(
        api_key="gem-key",
        model=ocr_engine.GEMINI_OCR_DEFAULT_MODEL,
        helper_thinking_level="high",
    )
    ocr_res = engine.ocr_image(b"\x89PNG\r\n\x1a\nfake")
    assert ocr_res.engine == "api"
    assert seen[0]["store"] is False
    assert seen[0]["model"] == ocr_engine.GEMINI_OCR_DEFAULT_MODEL
    assert seen[0]["generation_config"]["thinking_level"] == "high"

    monkeypatch.setattr(metadata_autofill, "resolve_ocr_api_key", lambda cfg: "gem-key")
    monkeypatch.setattr(
        metadata_autofill.GeminiInteractionsClient,
        "create_page_response",
        lambda self, **kw: SimpleNamespace(raw_output='{"case_city": "Moura", "case_number": "99/25.1"}'),
    )
    cfg = metadata_autofill.MetadataAutofillConfig(
        ocr_api_provider=OcrApiProvider.GEMINI,
        ocr_api_model="gemini-4-neon",
        helper_thinking_level="medium",
    )
    extracted = metadata_autofill._ai_extract_json("Extract metadata", config=cfg)
    assert extracted == {"case_city": "Moura", "case_number": "99/25.1"}


def test_legacy_pre_gemini_settings_upgrade_to_gemini_priority_once(tmp_path: Path) -> None:
    from legalpdf_translate.user_settings import load_gui_settings_from_path, load_joblog_settings_from_path

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "settings_schema_version": 9,
                "ocr_api_provider": "openai",
                "ocr_api_provider_default": "openai",
                "ocr_api_key_env_name": "OPENAI_API_KEY",
                "default_effort": "high",
                "default_effort_policy": "adaptive",
                "effort": "high",
                "effort_policy": "adaptive",
            }
        ),
        encoding="utf-8",
    )

    loaded_gui = load_gui_settings_from_path(settings_file)
    assert loaded_gui["translation_provider"] == "gemini"
    assert loaded_gui["translation_model"] == "gemini-4-neon"
    assert loaded_gui["default_effort"] == "xhigh"
    assert loaded_gui["effort"] == "xhigh"
    assert loaded_gui["default_effort_policy"] == "fixed_xhigh"
    assert loaded_gui["effort_policy"] == "fixed_xhigh"
    assert loaded_gui["allow_xhigh_escalation"] is True
    assert loaded_gui["ocr_api_provider"] == "gemini"
    assert loaded_gui["ocr_api_provider_default"] == "gemini"
    assert loaded_gui["ocr_api_key_env_name"] == "GEMINI_API_KEY"

    loaded_joblog = load_joblog_settings_from_path(settings_file)
    assert loaded_joblog["ocr_api_provider"] == "gemini"
    assert loaded_joblog["ocr_api_key_env_name"] == "GEMINI_API_KEY"


def test_explicit_v10_openai_preference_stays_preserved(tmp_path: Path) -> None:
    from legalpdf_translate.user_settings import load_gui_settings_from_path, load_joblog_settings_from_path

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "settings_schema_version": 10,
                "translation_provider": "openai",
                "translation_model": "gpt-5.2",
                "ocr_api_provider": "openai",
                "ocr_api_provider_default": "openai",
                "ocr_api_key_env_name": "OPENAI_API_KEY",
            }
        ),
        encoding="utf-8",
    )

    loaded_gui = load_gui_settings_from_path(settings_file)
    assert loaded_gui["translation_provider"] == "openai"
    assert loaded_gui["translation_model"] == "gpt-5.2"
    assert loaded_gui["ocr_api_provider"] == "openai"
    assert loaded_gui["ocr_api_key_env_name"] == "OPENAI_API_KEY"

    loaded_joblog = load_joblog_settings_from_path(settings_file)
    assert loaded_joblog["ocr_api_provider"] == "openai"
    assert loaded_joblog["ocr_api_key_env_name"] == "OPENAI_API_KEY"


def test_metadata_autofill_defaults_to_gemini_provider() -> None:
    cfg = metadata_autofill.metadata_config_from_settings({})
    assert cfg.ocr_api_provider == OcrApiProvider.GEMINI
    assert cfg.ocr_api_key_env_name == "GEMINI_API_KEY"


def test_run_glossary_builder_lemma_client_uses_gemini_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from legalpdf_translate import power_tools_service

    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{}", encoding="utf-8")
    outputs_dir = tmp_path / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    fake_pdf = tmp_path / "sample.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(
        power_tools_service,
        "_builder_pages_from_pdf",
        lambda path: [
            (path.stem, page_idx, "Tribunal Judicial de Beja\nMinistério Público\nDespacho de acusação penal\n")
            for page_idx in range(1, 6)
        ],
    )
    created: list[dict[str, object]] = []
    sentinel_client = object()

    def _fake_create_client(**kwargs):
        created.append(kwargs)
        return sentinel_client

    monkeypatch.setattr(power_tools_service, "create_translation_client", _fake_create_client)
    monkeypatch.setattr(
        power_tools_service,
        "batch_normalize_lemmas",
        lambda terms, *, client, effort, cache: SimpleNamespace(
            mapping={},
            api_calls=0,
            cache_hits=0,
            cache_misses=0,
            failures=0,
            fallback_to_surface=True,
            wall_seconds=0.0,
        ),
    )

    result = power_tools_service.run_glossary_builder(
        settings_path=settings_file,
        outputs_dir=outputs_dir,
        source_mode="pdfs",
        run_dirs=[],
        pdf_paths=[str(fake_pdf)],
        target_lang="EN",
        mode="full_text",
        lemma_enabled=True,
        lemma_effort="high",
    )

    assert result["status"] == "ok"
    assert created == [{"provider": "gemini", "model": "gemini-4-neon"}]


def test_gemini_standard_service_tier_prices_without_mismatch(tmp_path: Path) -> None:
    policy = gemini_accounting_policy()
    accounting = DispatchAccounting(
        tmp_path / "accounting",
        run_identity={"case": "test"},
        **policy.accounting_arguments(),
    )
    limits = accounting.request_limits("gemini", "translation", "gemini-4-neon")
    ticket = accounting.begin(
        provider="gemini",
        requested_model="gemini-4-neon",
        purpose="translation",
        page_number=1,
        request_hash="a" * 64,
        requested_service_tier="default",
        billing_scope="gemini_developer_api",
        currency="USD",
        route="interactions.create",
        base_url="https://generativelanguage.googleapis.com",
        bounds={**limits, "image_count": 1, "input_bytes": 1024},
        attempt=1,
    )
    event = accounting.finish(
        ticket,
        outcome="succeeded",
        usage={"input_tokens": 1000, "output_tokens": 500, "reasoning_tokens": 0, "total_tokens": 1500},
        response_id="resp-std-1",
        actual_model="gemini-4-neon",
        actual_service_tier="standard",
        actual_billing_scope="gemini_developer_api",
        currency="USD",
    )
    assert event["cost_status"] == "available"
    assert event["cost_usd"] is not None
    summary = accounting.summary()
    assert summary["coverage_status"] == "complete"
    assert summary["cost_usd"] is not None


def test_gemini_layout_policy_accepts_default_and_standard_service_tiers(tmp_path: Path) -> None:
    from legalpdf_translate.ordinary_layout_accounting import gemini_layout_accounting_policy

    policy = gemini_layout_accounting_policy()
    accounting = DispatchAccounting(
        tmp_path / "layout_accounting",
        run_identity={"case": "layout-tier-test"},
        **policy.accounting_arguments(),
    )
    limits = accounting.request_limits("gemini", "layout_suggestion", "gemini-4-neon")
    assert set(limits["allowed_actual_service_tiers"]) == {"default", "standard"}
    ticket = accounting.begin(
        provider="gemini",
        requested_model="gemini-4-neon",
        purpose="layout_suggestion",
        page_number=1,
        request_hash="b" * 64,
        requested_service_tier="default",
        billing_scope="gemini_developer_api",
        currency="USD",
        route="interactions.create",
        base_url="https://generativelanguage.googleapis.com",
        bounds={**limits, "image_count": 1, "input_bytes": 1024},
        attempt=1,
    )
    event = accounting.finish(
        ticket,
        outcome="succeeded",
        usage={"input_tokens": 1000, "output_tokens": 200, "reasoning_tokens": 0, "total_tokens": 1200},
        response_id="resp-layout-std-1",
        actual_model="gemini-4-neon",
        actual_service_tier="standard",
        actual_billing_scope="gemini_developer_api",
        currency="USD",
    )
    from decimal import Decimal

    assert event["cost_status"] == "available"
    assert Decimal(str(event["cost_usd"])) == Decimal("0.006")
    summary = accounting.summary()
    assert summary["coverage_status"] == "complete"
    assert Decimal(str(summary["cost_usd"])) == Decimal("0.006")


def test_build_translation_config_defaults_gemini_decisions_advisory_to_true_and_honors_false(tmp_path: Path) -> None:
    from legalpdf_translate.translation_service import build_translation_config

    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{}", encoding="utf-8")
    source_pdf = tmp_path / "source.pdf"
    source_pdf.write_bytes(b"%PDF-1.4")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    cfg_default = build_translation_config(
        form_values={"source_path": str(source_pdf), "output_dir": str(out_dir), "target_lang": "AR"},
        settings_path=settings_file,
    )
    assert cfg_default.gemini_decisions_advisory_enabled is True

    cfg_false = build_translation_config(
        form_values={
            "source_path": str(source_pdf),
            "output_dir": str(out_dir),
            "target_lang": "AR",
            "gemini_decisions_advisory_enabled": False,
        },
        settings_path=settings_file,
    )
    assert cfg_false.gemini_decisions_advisory_enabled is False


def test_gemini_selective_adaptive_retry_escalation_respects_policy_and_flag(tmp_path: Path) -> None:
    from legalpdf_translate.types import EffortPolicy, ReasoningEffort, RunConfig, TargetLang, TranslationApiProvider
    from legalpdf_translate.workflow import TranslationWorkflow

    wf = TranslationWorkflow(gui_settings={"translation_provider": "gemini"})

    cfg_adaptive_escalate = RunConfig(
        pdf_path=tmp_path / "dummy.pdf",
        output_dir=tmp_path,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.HIGH,
        effort_policy=EffortPolicy.ADAPTIVE,
        allow_xhigh_escalation=True,
        translation_provider=TranslationApiProvider.GEMINI,
    )
    for reason in (
        "empty_structural_body",
        "incomplete_source_coverage",
        "incomplete_source_identifiers",
        "incomplete_visual_page_coverage",
        "numbered_sequence_gap",
        "invalid_structural_json",
        "invalid_structural_schema",
    ):
        assert (
            wf._resolve_retry_effort(
                config=cfg_adaptive_escalate,
                retry_reason=reason,
                attempt1_effort=ReasoningEffort.HIGH,
            )
            == ReasoningEffort.XHIGH
        )
    assert (
        wf._resolve_retry_effort(
            config=cfg_adaptive_escalate,
            retry_reason="ar_token_violation",
            attempt1_effort=ReasoningEffort.HIGH,
        )
        == ReasoningEffort.HIGH
    )

    cfg_adaptive_no_escalate = RunConfig(
        pdf_path=tmp_path / "dummy.pdf",
        output_dir=tmp_path,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.HIGH,
        effort_policy=EffortPolicy.ADAPTIVE,
        allow_xhigh_escalation=False,
        translation_provider=TranslationApiProvider.GEMINI,
    )
    assert (
        wf._resolve_retry_effort(
            config=cfg_adaptive_no_escalate,
            retry_reason="incomplete_source_coverage",
            attempt1_effort=ReasoningEffort.HIGH,
        )
        == ReasoningEffort.HIGH
    )

    cfg_fixed_high = RunConfig(
        pdf_path=tmp_path / "dummy.pdf",
        output_dir=tmp_path,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.HIGH,
        effort_policy=EffortPolicy.FIXED_HIGH,
        allow_xhigh_escalation=True,
        translation_provider=TranslationApiProvider.GEMINI,
    )
    assert (
        wf._resolve_retry_effort(
            config=cfg_fixed_high,
            retry_reason="incomplete_source_coverage",
            attempt1_effort=ReasoningEffort.HIGH,
        )
        == ReasoningEffort.HIGH
    )


def test_structural_completeness_exhaustion_fails_cleanly_without_qualified_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fitz
    from legalpdf_translate import gemini_structural_runner
    from legalpdf_translate.workflow import TranslationWorkflow
    from legalpdf_translate.translation_service import _load_run_failure_context
    from legalpdf_translate.types import (
        BudgetExceedPolicy,
        EffortPolicy,
        ImageMode,
        OcrMode,
        ReasoningEffort,
        RunConfig,
        TargetLang,
        TranslationApiProvider,
    )

    pdf_path = tmp_path / "dense_three_page.pdf"
    doc = fitz.open()
    for pno in range(1, 4):
        page = doc.new_page()
        body = (
            f"Processo n.º 99/25.0ZZTST página {pno}. "
            "O Ministério Público deduz acusação nos termos dos artigos 196.º e 312.º do CPP. " * 10
        )
        page.insert_textbox(fitz.Rect(50, 72, 540, 760), body, fontsize=10)
    doc.save(pdf_path)
    doc.close()

    call_log: list[tuple[int, str]] = []

    def _fake_interactions_create(*, input, generation_config, **_kwargs):  # noqa: A002
        prompt_text = str(input[0]["text"])
        effort = str((generation_config or {}).get("thinking_level", ""))
        if "PAGE 1 OF 3" in prompt_text:
            pno = 1
            raw = json.dumps(
                {
                    "page_archetype": "despacho",
                    "document_starts_here": True,
                    "regions": [
                        {
                            "kind": "flow_block",
                            "flow_items": [
                                {
                                    "item_type": "paragraph",
                                    "text": (
                                        "القضية [[99/25.0ZZTST]] صفحة [[1]]. "
                                        "النيابة العامة توجه الاتهام وفق المادتين [[196]] و [[312]] من قانون الإجراءات الجنائية [[CPP]]. " * 10
                                    ),
                                }
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            )
        elif "PAGE 2 OF 3" in prompt_text:
            pno = 2
            # Always truncate severely so both HIGH (attempt 1) and XHIGH (attempt 2) fail completeness
            raw = json.dumps(
                {
                    "page_archetype": "despacho",
                    "document_starts_here": False,
                    "continuation_from_previous": True,
                    "regions": [{"kind": "flow_block", "flow_items": [{"text": "القضية [[99/25.0ZZTST]]"}]}],
                },
                ensure_ascii=False,
            )
        else:
            pno = 3
            raise AssertionError("Page 3 must not be dispatched after page 2 hard completeness failure")
        call_log.append((pno, effort))
        return SimpleNamespace(
            id=f"fake-{pno}-{len(call_log)}",
            model="gemini-4-neon",
            status="completed",
            service_tier="default",
            errors=[],
            output_text=raw,
            usage=SimpleNamespace(
                total_input_tokens=500,
                total_output_tokens=120,
                total_thought_tokens=80,
                total_cached_tokens=0,
                total_tokens=620,
            ),
        )

    from legalpdf_translate.gemini_client import GeminiInteractionsClient

    fake_client = GeminiInteractionsClient(
        model="gemini-4-neon",
        sdk_client=SimpleNamespace(
            base_url="https://generativelanguage.googleapis.com",
            interactions=SimpleNamespace(create=_fake_interactions_create),
        ),
        max_transport_retries=0,
        pre_call_jitter_seconds=0.0,
    )

    monkeypatch.setenv("LEGALPDF_TRANSLATION_PROTOCOL", "gemini_structural_v1")
    monkeypatch.setattr(gemini_structural_runner, "_estimate_scanned_body_ink_row_ratio", lambda *_a, **_kw: None)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    wf = TranslationWorkflow(
        client=fake_client,
        gui_settings={"translation_provider": "gemini", "gemini_decisions_advisory_enabled": False},
    )
    summary = wf.run(
        RunConfig(
            pdf_path=pdf_path,
            output_dir=out_dir,
            target_lang=TargetLang.AR,
            effort=ReasoningEffort.HIGH,
            effort_policy=EffortPolicy.ADAPTIVE,
            allow_xhigh_escalation=True,
            image_mode=ImageMode.OFF,
            ocr_mode=OcrMode.OFF,
            workers=1,
            resume=False,
            page_breaks=True,
            keep_intermediates=True,
            translation_provider=TranslationApiProvider.GEMINI,
            translation_model="gemini-4-neon",
            gemini_decisions_advisory_enabled=False,
        )
    )

    assert summary.success is False
    assert summary.exit_code == 3
    assert summary.error == "compliance_failure"
    assert summary.output_docx is None
    assert summary.failed_page == 2
    assert summary.completed_pages == 1
    assert summary.partial_docx is not None and summary.partial_docx.is_file()
    assert call_log == [(1, "high"), (2, "high"), (2, "xhigh")]

    assert summary.run_summary_path is not None
    summary_payload = json.loads(summary.run_summary_path.read_text(encoding="utf-8"))
    assert summary_payload["run_status"] == "compliance_failure"
    assert summary_payload["failure_context"]["error"] == "compliance_failure"
    assert summary_payload["failure_context"]["attempt2_effort"] == "xhigh"
    assert "escalated retry" in summary_payload["failure_context"]["message"].lower()

    ui_failure = _load_run_failure_context(summary.run_summary_path)
    assert ui_failure["error"] == "compliance_failure"
    assert ui_failure["page_number"] == 2
    assert ui_failure["validator_defect_reason"] != ""
    assert "escalated retry" in str(ui_failure["message"]).lower()

    # Budget block check: tiny BLOCK cap halts before exceeding limit
    out_dir_budget = tmp_path / "out_budget"
    out_dir_budget.mkdir()
    wf_budget = TranslationWorkflow(
        client=fake_client,
        gui_settings={"translation_provider": "gemini", "gemini_decisions_advisory_enabled": False},
    )
    budget_summary = wf_budget.run(
        RunConfig(
            pdf_path=pdf_path,
            output_dir=out_dir_budget,
            target_lang=TargetLang.AR,
            effort=ReasoningEffort.HIGH,
            effort_policy=EffortPolicy.ADAPTIVE,
            allow_xhigh_escalation=True,
            image_mode=ImageMode.OFF,
            ocr_mode=OcrMode.OFF,
            workers=1,
            resume=False,
            translation_provider=TranslationApiProvider.GEMINI,
            translation_model="gemini-4-neon",
            gemini_decisions_advisory_enabled=False,
            budget_cap_usd=0.0001,
            budget_on_exceed=BudgetExceedPolicy.BLOCK,
        )
    )
    assert budget_summary.success is False
    assert budget_summary.exit_code == 1
    assert budget_summary.output_docx is None
    assert budget_summary.error == "budget_cap_exceeded"
    assert len(call_log) == 3
    assert budget_summary.run_summary_path is not None
    assert json.loads(budget_summary.run_summary_path.read_text(encoding="utf-8"))["run_status"] == "budget_blocked"
