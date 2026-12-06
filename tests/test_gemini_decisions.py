"""Offline tests for the opt-in advisory Gemini Decisions API module."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from legalpdf_translate import gemini_decisions
from legalpdf_translate.accounting_policy import gemini_accounting_policy
from legalpdf_translate.budget_reservations import ReservationBudget
from legalpdf_translate.usage_accounting import DispatchAccounting
from legalpdf_translate.workflow_components.ocr_advisor import build_ocr_image_advisor
from legalpdf_translate.workflow_components.quality_risk import build_quality_risk_summary


def _make_choice_response(choice: str, confidence: float, probabilities: dict[str, float], input_tokens: int = 150):
    return SimpleNamespace(
        answers={"route": SimpleNamespace(choice=choice, confidence=confidence, probabilities=probabilities)},
        usage=SimpleNamespace(
            total_input_tokens=input_tokens,
            total_output_tokens=0,
            total_thought_tokens=0,
            total_tokens=input_tokens,
        ),
    )


def _make_qa_response(noul: float, noul_conf: float, triage: str, triage_conf: float, input_tokens: int = 200):
    return SimpleNamespace(
        answers={
            "noul_risk": SimpleNamespace(noul=noul, confidence=noul_conf),
            "triage": SimpleNamespace(
                choice=triage,
                confidence=triage_conf,
                probabilities={"pass": 0.1, "spot_check": triage_conf, "priority_review": 0.05},
            ),
        },
        usage=SimpleNamespace(
            total_input_tokens=input_tokens,
            total_tokens=input_tokens,
        ),
    )


def test_decisions_disabled_by_default_makes_zero_calls() -> None:
    calls: list[object] = []

    class _BoomDecisions:
        def create(self, **kwargs):
            calls.append(kwargs)
            raise AssertionError("Decisions API must not be called when disabled")

    res1 = evaluate = gemini_decisions.evaluate_page_routing_advisory(
        signal_summary={"pages": 2},
        enabled=False,
        sdk_client=SimpleNamespace(decisions=_BoomDecisions()),
    )
    res2 = gemini_decisions.evaluate_visual_qa_advisory(
        qa_summary={"quality_risk_score": 0.1},
        enabled=False,
        sdk_client=SimpleNamespace(decisions=_BoomDecisions()),
    )
    assert res1["status"] == "disabled" and res1["enabled"] is False
    assert res2["status"] == "disabled" and res2["enabled"] is False
    assert calls == []

    # Advisor and quality risk default hooks also make zero calls when disabled.
    advisor = build_ocr_image_advisor(
        rows=[{"extracted_text_chars": 500, "newline_to_char_ratio": 0.05}],
        target_lang="EN",
        current_ocr_mode="auto",
        current_image_mode="off",
        source="analyze_report",
    )
    risk = build_quality_risk_summary([(1, {"status": "done"})], target_lang="EN")
    assert "decisions_advisory" not in advisor
    assert "decisions_advisory" not in risk


def test_decisions_page_routing_advisory_and_confidence_abstention(tmp_path: Path) -> None:
    policy = gemini_accounting_policy()
    budget = ReservationBudget(tmp_path / "budget.json", cap_usd="1.00", identity={"run": "d1"})
    accountant = DispatchAccounting(
        tmp_path / "accounting",
        run_identity={"run": "d1"},
        budget_context=budget,
        **policy.accounting_arguments(),
    )

    sdk_ok = SimpleNamespace(
        decisions=SimpleNamespace(
            create=lambda **kw: _make_choice_response("attach_image", 0.88, {"attach_image": 0.88}, input_tokens=50000)
        )
    )
    advisory = gemini_decisions.evaluate_page_routing_advisory(
        signal_summary={"pages": 3, "image_candidate_ratio": 0.6},
        enabled=True,
        sdk_client=sdk_ok,
        accountant=accountant,
    )
    assert advisory["status"] == "ok"
    assert advisory["recommendation"] == "attach_image"
    assert advisory["advisory_only"] is True
    assert advisory["overrides_deterministic"] is False
    summary = accountant.summary()
    assert summary["coverage_status"] == "complete"
    assert float(summary["cost_usd"]) == pytest.approx(0.005)

    # Low confidence abstains cleanly
    sdk_low = SimpleNamespace(
        decisions=SimpleNamespace(
            create=lambda **kw: _make_choice_response("api_ocr_recommended", 0.42, {"api_ocr_recommended": 0.42})
        )
    )
    abstained = gemini_decisions.evaluate_page_routing_advisory(
        signal_summary={"pages": 1},
        enabled=True,
        sdk_client=sdk_low,
    )
    assert abstained["status"] == "abstained"
    assert abstained["recommendation"] is None
    assert abstained["raw_choice"] == "api_ocr_recommended"


def test_decisions_visual_qa_fail_open_on_error() -> None:
    class _BrokenDecisions:
        def create(self, **kwargs):
            raise RuntimeError("network down")

    res = gemini_decisions.evaluate_visual_qa_advisory(
        qa_summary={"quality_risk_score": 0.75},
        enabled=True,
        sdk_client=SimpleNamespace(decisions=_BrokenDecisions()),
    )
    assert res["status"] == "unavailable"
    assert res["triage"] is None
    assert res["overrides_deterministic"] is False


def test_decisions_visual_qa_attaches_additive_only_metadata() -> None:
    sdk = SimpleNamespace(
        decisions=SimpleNamespace(
            create=lambda **kw: _make_qa_response(0.81, 0.85, "spot_check", 0.82)
        )
    )
    risk = build_quality_risk_summary(
        [(1, {"status": "done", "fidelity_review_required": True})],
        target_lang="AR",
        decisions_advisory_enabled=True,
        decisions_sdk_client=sdk,
    )
    assert risk["review_queue_count"] == 1
    assert risk["decisions_advisory"]["status"] == "ok"
    assert risk["decisions_advisory"]["triage"] == "spot_check"
    assert risk["decisions_advisory"]["overrides_deterministic"] is False


def test_decisions_abstains_when_choice_confidence_low_even_with_high_noul_confidence() -> None:
    sdk_qa = SimpleNamespace(
        decisions=SimpleNamespace(create=lambda **kw: _make_qa_response(0.96, 0.96, "spot_check", 0.45))
    )
    qa_res = gemini_decisions.evaluate_visual_qa_advisory(
        qa_summary={"quality_risk_score": 0.2},
        enabled=True,
        sdk_client=sdk_qa,
    )
    assert qa_res["status"] == "abstained"
    assert qa_res["triage"] is None
    assert qa_res["choice_confidence"] == pytest.approx(0.45)

    sdk_par = SimpleNamespace(
        decisions=SimpleNamespace(
            create=lambda **kw: SimpleNamespace(
                usage=SimpleNamespace(total_input_tokens=100, total_tokens=100),
                answers=[
                    SimpleNamespace(noul=0.05, confidence=0.95),
                    SimpleNamespace(choice="minor_differences", confidence=0.52),
                ],
            )
        )
    )
    par_res = gemini_decisions.evaluate_structural_parity_advisory(
        structural_summary={"page_count": 2},
        enabled=True,
        sdk_client=sdk_par,
    )
    assert par_res["status"] == "abstained"
    assert par_res["parity_triage"] is None
    assert par_res["choice_confidence"] == pytest.approx(0.52)


def test_decisions_strict_schema_rejects_positional_bleed_missing_noul_and_malformed_values() -> None:
    # 1. Missing key in dict MUST NOT fall back positionally to another key's answer!
    sdk_missing_triage = SimpleNamespace(
        decisions=SimpleNamespace(
            create=lambda **kw: SimpleNamespace(
                answers={"noul_risk": {"noul": 0.92, "confidence": 0.92}},
                usage=SimpleNamespace(total_input_tokens=50, total_tokens=50),
            )
        )
    )
    res_partial = gemini_decisions.evaluate_visual_qa_advisory(
        qa_summary={"quality_risk_score": 0.1},
        enabled=True,
        sdk_client=sdk_missing_triage,
    )
    assert res_partial["status"] == "partial"
    assert res_partial["answer_status"] == "partial"
    assert res_partial["missing_answers"] == ["triage"]
    assert res_partial["triage"] is None
    assert res_partial["noul"] == pytest.approx(0.92)

    # 2. Missing noul must stay None (NEVER coerce to 0.0!) and mark status != "ok"
    sdk_missing_noul = SimpleNamespace(
        decisions=SimpleNamespace(
            create=lambda **kw: SimpleNamespace(
                answers={
                    "parity_severity": {"confidence": 0.90},
                    "triage": {"choice": "aligned", "confidence": 0.90},
                },
                usage=SimpleNamespace(total_input_tokens=50, total_tokens=50),
            )
        )
    )
    res_malformed_noul = gemini_decisions.evaluate_structural_parity_advisory(
        structural_summary={"page_count": 1},
        enabled=True,
        sdk_client=sdk_missing_noul,
    )
    assert res_malformed_noul["status"] == "malformed"
    assert res_malformed_noul["answer_status"] == "malformed"
    assert res_malformed_noul["malformed_answers"] == ["parity_severity"]
    assert res_malformed_noul["noul"] is None
    assert res_malformed_noul["parity_triage"] is None

    # 3. Invalid choice, bool confidence, NaN, out-of-range float all fail closed
    for bad_route_answer in (
        {"choice": "invented_route", "confidence": 0.95},
        {"choice": "text_only", "confidence": True},
        {"choice": "text_only", "confidence": float("nan")},
        {"choice": "text_only", "confidence": 1.5},
    ):
        sdk_bad = SimpleNamespace(
            decisions=SimpleNamespace(
                create=lambda bad=bad_route_answer, **kw: SimpleNamespace(
                    answers={"route": bad},
                    usage=SimpleNamespace(total_input_tokens=40, total_tokens=40),
                )
            )
        )
        r = gemini_decisions.evaluate_page_routing_advisory(
            signal_summary={"pages": 1},
            enabled=True,
            sdk_client=sdk_bad,
        )
        assert r["status"] == "malformed"
        assert r["recommendation"] is None

    # 4. Valid negative noul (< 0.5) vs positive noul (>= 0.5) are preserved distinctly
    sdk_neg = SimpleNamespace(
        decisions=SimpleNamespace(
            create=lambda **kw: _make_qa_response(0.12, 0.88, "priority_review", 0.85)
        )
    )
    res_neg = gemini_decisions.evaluate_visual_qa_advisory(
        qa_summary={"quality_risk_score": 0.8},
        enabled=True,
        sdk_client=sdk_neg,
    )
    assert res_neg["status"] == "ok"
    assert res_neg["noul"] == pytest.approx(0.12)
    assert res_neg["triage"] == "priority_review"


def test_default_gemini_workflow_makes_zero_decisions_api_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fitz
    from legalpdf_translate import workflow as workflow_module
    from legalpdf_translate.gemini_client import GeminiInteractionsClient
    from legalpdf_translate.types import ImageMode, OcrMode, ReasoningEffort, RunConfig, TargetLang, TranslationApiProvider
    from legalpdf_translate.user_settings import load_gui_settings_from_path
    from legalpdf_translate.workflow import TranslationWorkflow

    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{}", encoding="utf-8")
    loaded_defaults = load_gui_settings_from_path(settings_file)
    assert loaded_defaults["gemini_decisions_advisory_enabled"] is False

    pdf_path = tmp_path / "sample.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Tribunal Judicial de Teste Processo 999/26.0TSTXX")
    doc.save(pdf_path)
    doc.close()

    decision_calls: list[object] = []
    monkeypatch.setattr(
        gemini_decisions,
        "_create_decisions_client",
        lambda *_a, **_k: decision_calls.append("called") or (_ for _ in ()).throw(AssertionError("Must not call Decisions API by default")),
    )
    monkeypatch.setattr(workflow_module, "load_environment", lambda: None)

    raw_doc = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "District Court Test Proceeding 999/26.0TSTXX."}]}],
        }
    )

    def _fake_create(*, input, generation_config, **_kwargs):
        return SimpleNamespace(
            id="resp-zero-dec",
            model="gemini-4-neon",
            status="completed",
            service_tier="default",
            errors=[],
            output_text=raw_doc,
            usage=SimpleNamespace(total_input_tokens=100, total_output_tokens=60, total_thought_tokens=10, total_cached_tokens=0, total_tokens=160),
        )

    client = GeminiInteractionsClient(
        model="gemini-4-neon",
        sdk_client=SimpleNamespace(
            base_url="https://generativelanguage.googleapis.com",
            interactions=SimpleNamespace(create=_fake_create),
        ),
        max_transport_retries=0,
        pre_call_jitter_seconds=0.0,
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    wf = TranslationWorkflow(client=client, gui_settings=loaded_defaults)
    summary = wf.run(
        RunConfig(
            pdf_path=pdf_path,
            output_dir=out_dir,
            target_lang=TargetLang.EN,
            effort=ReasoningEffort.HIGH,
            translation_provider=TranslationApiProvider.GEMINI,
            translation_model="gemini-4-neon",
            image_mode=ImageMode.OFF,
            ocr_mode=OcrMode.OFF,
            workers=1,
            resume=False,
        )
    )
    assert summary.success is True
    assert decision_calls == []
    assert wf._last_structural_advisory is None
    assert summary.run_summary_path is not None
    payload = json.loads(summary.run_summary_path.read_text(encoding="utf-8"))
    assert "structural_parity_advisory" not in payload
    assert "decisions_advisory" not in payload
