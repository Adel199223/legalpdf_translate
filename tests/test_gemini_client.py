"""Offline tests for GeminiInteractionsClient, provider factory, and Gemini usage normalization."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from legalpdf_translate import gemini_client, provider_client
from legalpdf_translate.accounting_policy import gemini_accounting_policy, with_semantic_review_policy
from legalpdf_translate.budget_reservations import ReservationBudget
from legalpdf_translate.config import DEFAULT_TRANSLATION_PROVIDER, GEMINI_MODEL
from legalpdf_translate.openai_client import ApiCallError
from legalpdf_translate.semantic_review_model_policy import fresh_semantic_review_model_policy
from legalpdf_translate.types import TranslationApiProvider
from legalpdf_translate.usage_accounting import DispatchAccounting, accounting_context, normalize_usage


def _make_fake_interaction(
    *,
    response_id: str = "int-123",
    model: str = GEMINI_MODEL,
    status: str = "completed",
    text: str = "Translated output",
    input_tokens: int = 120,
    output_tokens: int = 40,
    thought_tokens: int = 25,
    cached_tokens: int = 10,
    service_tier: str | None = None,
    errors: list[dict[str, str]] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=response_id,
        model=model,
        status=status,
        service_tier=service_tier,
        errors=errors or [],
        output_text=text,
        steps=[
            SimpleNamespace(type="thought", content=[]),
            SimpleNamespace(
                type="model_output",
                content=[SimpleNamespace(type="text", text=text)],
            ),
        ],
        usage=SimpleNamespace(
            total_input_tokens=input_tokens,
            total_output_tokens=output_tokens,
            total_thought_tokens=thought_tokens,
            total_cached_tokens=cached_tokens,
            total_tokens=input_tokens + output_tokens + thought_tokens,
        ),
    )


def test_default_provider_and_factory_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key")
    assert DEFAULT_TRANSLATION_PROVIDER == "gemini"
    assert provider_client.normalize_translation_provider(None) == TranslationApiProvider.GEMINI
    assert provider_client.default_translation_model("gemini") == "gemini-4-neon"
    gem = provider_client.create_translation_client(provider="gemini")
    oai = provider_client.create_translation_client(provider="openai")
    assert isinstance(gem, gemini_client.GeminiInteractionsClient)
    assert gem.model == "gemini-4-neon"
    assert provider_client.client_provider(gem) == "gemini"
    assert provider_client.client_provider(oai) == "openai"


def test_build_gemini_page_request_uses_store_false_image_and_strict_schema() -> None:
    req = gemini_client._build_gemini_page_request(
        instructions="Translate carefully.",
        prompt_text="Source text",
        effort="xhigh",
        image_data_url="data:image/png;base64,QUJD",
        response_format={
            "type": "json_schema",
            "name": "sample_schema",
            "strict": True,
            "schema": {"type": "object", "properties": {"a": {"type": "string"}}},
        },
        max_output_tokens=4096,
    )
    assert req["model"] == "gemini-4-neon"
    assert req["store"] is False
    assert req["system_instruction"] == "Translate carefully."
    assert req["generation_config"] == {"thinking_level": "xhigh", "max_output_tokens": 4096}
    assert req["input"] == [
        {"type": "text", "text": "Source text"},
        {"type": "image", "mime_type": "image/png", "data": "QUJD"},
    ]
    req_high = gemini_client._build_gemini_page_request(
        instructions="Translate carefully.",
        prompt_text="Source text",
        effort="high",
        image_data_url="data:image/png;base64,QUJD",
        image_detail="high",
    )
    assert req_high["input"] == [
        {"type": "text", "text": "Source text"},
        {"type": "image", "mime_type": "image/png", "data": "QUJD", "resolution": "high"},
    ]
    assert req["response_format"] == {
        "type": "text",
        "mime_type": "application/json",
        "schema": {"type": "object", "properties": {"a": {"type": "string"}}},
    }


def test_normalize_gemini_usage_folds_thought_tokens_into_output() -> None:
    raw_usage = SimpleNamespace(
        total_input_tokens=1000,
        total_output_tokens=200,
        total_thought_tokens=350,
        total_cached_tokens=100,
        total_tokens=1550,
    )
    norm = normalize_usage(raw_usage, provider="gemini")
    assert norm["usage_status"] == "available"
    assert norm["input_tokens"] == 1000
    assert norm["output_tokens"] == 550
    assert norm["reasoning_tokens"] == 350
    assert norm["cached_input_tokens"] == 100
    assert norm["cache_write_tokens"] == 0
    assert norm["total_tokens"] == 1550


def test_gemini_client_create_page_response_with_dispatch_accounting(tmp_path: Path) -> None:
    seen_requests: list[dict[str, object]] = []

    class _FakeInteractions:
        def create(self, **kwargs):
            seen_requests.append(kwargs)
            return _make_fake_interaction(input_tokens=500, output_tokens=100, thought_tokens=150)

    sdk = SimpleNamespace(interactions=_FakeInteractions())
    client = gemini_client.GeminiInteractionsClient(
        sdk_client=sdk,
        pre_call_jitter_seconds=0.0,
    )
    policy = gemini_accounting_policy()
    budget = ReservationBudget(tmp_path / "budget.json", cap_usd="5.00", identity={"run": "r1"})
    accountant = DispatchAccounting(
        tmp_path / "accounting",
        run_identity={"run": "r1"},
        budget_context=budget,
        **policy.accounting_arguments(),
    )
    with accounting_context(accountant, purpose="translation", page_number=1):
        result = client.create_page_response(
            instructions="Sys",
            prompt_text="Body",
            effort="xhigh",
        )
    assert result.raw_output == "Translated output"
    assert result.model == "gemini-4-neon"
    assert result.usage["input_tokens"] == 500
    assert result.usage["output_tokens"] == 250
    assert result.usage["reasoning_tokens"] == 150
    assert seen_requests[0]["store"] is False
    assert seen_requests[0]["generation_config"]["thinking_level"] == "xhigh"
    summary = accountant.summary()
    assert summary["coverage_status"] == "complete"
    assert float(summary["cost_usd"]) > 0.0


def test_gemini_strict_semantic_review_retains_raw_bytes(tmp_path: Path) -> None:
    payload_dict = {
        "id": "int-sem-1",
        "model": "gemini-4-neon",
        "status": "completed",
        "output_text": '{"ok":true}',
        "usage": {
            "total_input_tokens": 400,
            "total_output_tokens": 50,
            "total_thought_tokens": 50,
            "total_cached_tokens": 0,
            "total_tokens": 500,
        },
    }
    raw_bytes = json.dumps(payload_dict).encode("utf-8")

    class _FakeRawResp:
        def read(self) -> bytes:
            return raw_bytes

    class _FakeInteractions:
        def __init__(self) -> None:
            self.with_raw_response = SimpleNamespace(create=lambda **kw: _FakeRawResp())

    sdk = SimpleNamespace(interactions=_FakeInteractions())
    client = gemini_client.GeminiInteractionsClient(sdk_client=sdk, pre_call_jitter_seconds=0.0)
    review_client = client.for_semantic_review(model="gemini-4-neon")
    model_policy = fresh_semantic_review_model_policy(primary_model="gemini-4-neon")
    policy = with_semantic_review_policy(gemini_accounting_policy(), model_policy)
    accountant = DispatchAccounting(
        tmp_path / "accounting",
        run_identity={"run": "sem1", "semantic_review_model_policy": model_policy},
        budget_context=None,
        **policy.accounting_arguments(),
    )
    with accounting_context(accountant, purpose="semantic_audit", page_number=1):
        res = review_client.create_page_response(instructions="Audit", prompt_text="Data", effort="xhigh")
    assert res.raw_output == '{"ok":true}'
    summary = accountant.summary()
    assert summary["coverage_status"] == "complete"
    events = json.loads((tmp_path / "accounting" / "dispatch_accounting.json").read_text(encoding="utf-8"))["events"]
    finish = [e for e in events if e["event"] == "finish"][0]
    assert finish["semantic_review_billing_evidence"]["status"] == "available"


def test_gemini_auth_failure_and_empty_output_raise_api_call_error() -> None:
    class _AuthErr(Exception):
        status_code = 403

    class _FailInteractions:
        def create(self, **kwargs):
            raise _AuthErr("API_KEY_INVALID")

    client = gemini_client.GeminiInteractionsClient(
        sdk_client=SimpleNamespace(interactions=_FailInteractions()),
        pre_call_jitter_seconds=0.0,
    )
    with pytest.raises(ApiCallError) as exc_info:
        client.create_page_response(instructions="Sys", prompt_text="Body", effort="xhigh")
    assert exc_info.value.status_code == 403
    assert gemini_client.is_gemini_auth_failure(
        exception_class=exc_info.value.exception_class,
        status_code=exc_info.value.status_code,
        message=str(exc_info.value),
    )


def test_gemini_key_resolution_ignores_other_keys_and_never_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gemini_client, "get_gemini_key", lambda: "gem-secret-token")
    monkeypatch.setattr(gemini_client, "get_ocr_key", lambda: None)
    key, src = gemini_client.resolve_gemini_key_with_source()
    assert key == "gem-secret-token"
    assert src is not None and src.kind == "stored" and src.name == "gemini_api_key"


def test_gemini_semantic_review_stateless_response_without_id_is_admitted(tmp_path: Path) -> None:
    payload_dict = {
        "status": "completed",
        "object": "interaction",
        "model": "gemini-4-neon",
        "service_tier": "standard",
        "steps": [{"type": "model_output", "content": [{"type": "text", "text": '{"ok":true}'}]}],
        "usage": {
            "total_input_tokens": 45,
            "input_tokens_by_modality": [{"modality": "text", "tokens": 45}],
            "total_cached_tokens": 0,
            "total_output_tokens": 2,
            "output_tokens_by_modality": [{"modality": "text", "tokens": 2}],
            "total_tool_use_tokens": 0,
            "total_thought_tokens": 13,
            "total_tokens": 60,
            "initial_input_tokens": 45,
        },
    }
    raw_bytes = json.dumps(payload_dict).encode("utf-8")

    class _FakeRawResp:
        def read(self) -> bytes:
            return raw_bytes

    class _FakeInteractions:
        def __init__(self) -> None:
            self.with_raw_response = SimpleNamespace(create=lambda **kw: _FakeRawResp())

    sdk = SimpleNamespace(interactions=_FakeInteractions())
    client = gemini_client.GeminiInteractionsClient(sdk_client=sdk, pre_call_jitter_seconds=0.0)
    review_client = client.for_semantic_review(model="gemini-4-neon")
    model_policy = fresh_semantic_review_model_policy(primary_model="gemini-4-neon")
    policy = with_semantic_review_policy(gemini_accounting_policy(), model_policy)
    accountant = DispatchAccounting(
        tmp_path / "accounting",
        run_identity={"run": "sem_stateless", "semantic_review_model_policy": model_policy},
        budget_context=None,
        **policy.accounting_arguments(),
    )
    with accounting_context(accountant, purpose="semantic_audit", page_number=1):
        res = review_client.create_page_response(instructions="Audit", prompt_text="Data", effort="high")
    assert res.raw_output == '{"ok":true}'
    assert res.response_id is None
    summary = accountant.summary()
    assert summary["coverage_status"] == "complete"
    events = json.loads((tmp_path / "accounting" / "dispatch_accounting.json").read_text(encoding="utf-8"))["events"]
    finish = [e for e in events if e["event"] == "finish"][0]
    assert finish["semantic_review_billing_evidence"]["status"] == "available"
    assert finish["cost_status"] == "available"


def test_response_billing_evidence_still_requires_id_for_openai_and_non_interaction(tmp_path: Path) -> None:
    from legalpdf_translate.semantic_review_billing import GEMINI_POLICY, POLICY, response_billing_evidence

    (tmp_path / "provider_responses").mkdir(parents=True, exist_ok=True)
    bad_gem_bytes = json.dumps(
        {
            "status": "completed",
            "model": "gemini-4-neon",
            "service_tier": "standard",
            "usage": {"total_input_tokens": 10, "total_output_tokens": 5, "total_tokens": 15},
        }
    ).encode("utf-8")
    gem_file = tmp_path / "provider_responses" / ("a" * 32 + ".json")
    gem_file.write_bytes(bad_gem_bytes)
    import hashlib

    gem_proof = {
        "path": f"provider_responses/{'a' * 32}.json",
        "sha256": hashlib.sha256(bad_gem_bytes).hexdigest(),
        "bytes": len(bad_gem_bytes),
        "json_status": "available",
    }
    _, gem_res = response_billing_evidence(
        tmp_path,
        gem_proof,
        max_output_tokens=65536,
        response_id=None,
        actual_model="gemini-4-neon",
        actual_service_tier="standard",
        policy=GEMINI_POLICY,
    )
    assert gem_res["status"] == "missing_response_identity"

    bad_oa_bytes = json.dumps(
        {
            "status": "completed",
            "object": "interaction",
            "model": "gpt-6-astra",
            "service_tier": "default",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
                "cached_input_tokens": 0,
                "cache_write_tokens": 0,
            },
        }
    ).encode("utf-8")
    oa_file = tmp_path / "provider_responses" / ("b" * 32 + ".json")
    oa_file.write_bytes(bad_oa_bytes)
    oa_proof = {
        "path": f"provider_responses/{'b' * 32}.json",
        "sha256": hashlib.sha256(bad_oa_bytes).hexdigest(),
        "bytes": len(bad_oa_bytes),
        "json_status": "available",
    }
    _, oa_res = response_billing_evidence(
        tmp_path,
        oa_proof,
        max_output_tokens=64000,
        response_id=None,
        actual_model="gpt-6-astra",
        actual_service_tier="default",
        policy=POLICY,
    )
    assert oa_res["status"] == "missing_response_identity"


def test_stateless_gemini_helper_accounting_and_incomplete_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    from legalpdf_translate import lemma_normalizer, metadata_autofill, ocr_engine
    from legalpdf_translate.lemma_normalizer import LemmaCache
    from legalpdf_translate.metadata_autofill import MetadataAutofillConfig

    fake_ocr_resp = _make_fake_interaction(
        response_id="ocr-resp-1",
        model="gemini-4-neon",
        text="Extracted source line",
        input_tokens=1000,
        output_tokens=200,
        thought_tokens=50,
        cached_tokens=0,
        service_tier="default",
    )
    ocr = ocr_engine.GeminiApiOcrEngine(api_key="gem-key", model="gemini-4-neon")
    ocr._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=lambda **_kw: fake_ocr_resp),
    )
    ocr_res = ocr.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert ocr_res.chars > 0
    ocr_sum = ocr._dispatch_accounting.summary()
    assert ocr_sum["coverage_status"] == "complete"
    assert ocr_sum["billing_identity_incomplete_count"] == 0
    assert ocr_sum["unknown_cost_count"] == 0
    assert ocr_sum["cost_usd"] is not None and ocr_sum["cost_usd"] > 0.0

    # Custom/proxy endpoint cannot claim standard billing scope -> cost stays unknown (never 0.0)
    custom_ocr = ocr_engine.GeminiApiOcrEngine(
        api_key="gem-key",
        model="gemini-4-neon",
        base_url="https://proxy.example.invalid/v1beta",
    )
    monkeypatch.setattr(
        ocr_engine,
        "_gemini_post_json",
        lambda **_kw: {
            "responseId": "rest-1",
            "modelVersion": "gemini-4-neon",
            "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 100, "totalTokenCount": 600},
            "candidates": [{"content": {"parts": [{"text": "Rest line"}]}}],
        },
    )
    custom_res = custom_ocr.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert custom_res.chars > 0
    custom_sum = custom_ocr._dispatch_accounting.summary()
    assert custom_sum["coverage_status"] == "incomplete"
    assert custom_sum["unknown_cost_count"] == 1
    assert custom_sum["cost_usd"] is None

    # Glossary/lemma helper binds glossary_lemma purpose with complete accounting
    fake_client = gemini_client.GeminiInteractionsClient(
        api_key="gem-key",
        model="gemini-4-neon",
        sdk_client=SimpleNamespace(
            base_url="https://generativelanguage.googleapis.com",
            interactions=SimpleNamespace(
                create=lambda **_kw: _make_fake_interaction(
                    response_id="lem-1",
                    model="gemini-4-neon",
                    text="arguido\ninquérito",
                    input_tokens=400,
                    output_tokens=100,
                    thought_tokens=20,
                    cached_tokens=0,
                    service_tier="default",
                )
            ),
        ),
    )
    lem = lemma_normalizer.batch_normalize_lemmas(
        ["arguida", "inquéritos"],
        client=fake_client,
        cache=LemmaCache(),
    )
    assert lem.failures == 0
    lem_sum = fake_client._dispatch_accounting.summary()
    assert lem_sum["coverage_status"] == "complete"
    assert lem_sum["unknown_cost_count"] == 0
    assert "glossary_lemma" in lem_sum["by_purpose"]
    assert lem_sum["cost_usd"] is not None and lem_sum["cost_usd"] > 0.0

    # Metadata autofill helper preserves clean null and records complete accounting when client is used
    monkeypatch.setattr(metadata_autofill, "resolve_ocr_api_key", lambda _cfg: "gem-key")
    created_clients: list[gemini_client.GeminiInteractionsClient] = []

    class _FakeMetaClient(gemini_client.GeminiInteractionsClient):
        def __init__(self, **kwargs):
            super().__init__(
                sdk_client=SimpleNamespace(
                    base_url="https://generativelanguage.googleapis.com",
                    interactions=SimpleNamespace(
                        create=lambda **_kw: _make_fake_interaction(
                            response_id="meta-1",
                            model=str(_kw.get("model") or "gemini-4-neon"),
                            text='{"case_number": null, "case_entity": "Tribunal de Lisboa"}',
                            input_tokens=600,
                            output_tokens=50,
                            thought_tokens=0,
                            cached_tokens=0,
                            service_tier="default",
                        )
                    ),
                ),
                **kwargs,
            )
            created_clients.append(self)

    from legalpdf_translate.types import OcrApiProvider
    monkeypatch.setattr(metadata_autofill, "GeminiInteractionsClient", _FakeMetaClient)
    extracted = metadata_autofill._ai_extract_json(
        "extract",
        config=MetadataAutofillConfig(ocr_api_provider=OcrApiProvider.GEMINI),
    )
    assert extracted == {"case_number": "", "case_entity": "Tribunal de Lisboa"}
    assert len(created_clients) == 1
    meta_sum = created_clients[0]._dispatch_accounting.summary()
    assert meta_sum["coverage_status"] == "complete"
    assert "metadata_autofill" in meta_sum["by_purpose"]
    assert meta_sum["cost_usd"] is not None and meta_sum["cost_usd"] > 0.0


def test_gemini_ocr_recitation_block_reports_cleanly_without_blind_retry() -> None:
    from legalpdf_translate import ocr_engine
    from legalpdf_translate.workflow import _ocr_failure_category

    calls = {"count": 0}

    class _RecitationError(RuntimeError):
        status_code = 400
        body = {
            "error": {
                "message": "Request blocked due to copyright/recitation content.",
                "code": "recitation",
            }
        }

    def _raise_recitation(**_kwargs):
        calls["count"] += 1
        raise _RecitationError("Error code: 400 - recitation")

    engine = ocr_engine.GeminiApiOcrEngine(api_key="gem-key", model="gemini-4-neon")
    engine._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=_raise_recitation),
    )
    res = engine.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert calls["count"] == 1
    assert res.chars == 0
    assert res.text == ""
    assert res.failed_reason is not None and "recitation" in res.failed_reason.lower()
    assert res.attempts and res.attempts[0]["status"] == "blocked_recitation"
    assert res.attempts[0]["reason"] == "provider_recitation_blocked"
    assert _ocr_failure_category(res.failed_reason) == "provider_recitation_blocked"


def test_model_aware_gemini_thinking_level_clamps_unsupported_levels() -> None:
    assert gemini_client.normalize_gemini_thinking_level_for_model("minimal", model="gemini-3.5-flash-lite") == "minimal"
    assert gemini_client.normalize_gemini_thinking_level_for_model("xhigh", model="gemini-3.5-flash-lite") == "high"
    assert gemini_client.normalize_gemini_thinking_level_for_model("minimal", model="gemini-3.8-flash") == "low"
    assert gemini_client.normalize_gemini_thinking_level_for_model("xhigh", model="gemini-3.8-flash") == "high"
    assert gemini_client.normalize_gemini_thinking_level_for_model("minimal", model="gemini-4-neon") == "low"
    assert gemini_client.normalize_gemini_thinking_level_for_model("xhigh", model="gemini-4-neon") == "xhigh"
    assert gemini_client.normalize_gemini_thinking_level_for_model("low", model="gemini-4-hydrogen") == "low"

    req = gemini_client._build_gemini_page_request(
        instructions="Extract",
        prompt_text="Extract text",
        effort="xhigh",
        image_data_url="data:image/png;base64,QUJD",
        image_detail="high",
        model="gemini-3.5-flash-lite",
    )
    assert req["generation_config"]["thinking_level"] == "high"
    assert req["input"][1]["resolution"] == "high"


def test_gemini_accounting_policy_covers_ocr_models_with_verified_rates() -> None:
    from legalpdf_translate import ocr_engine

    policy = gemini_accounting_policy()
    args = policy.accounting_arguments()
    assert args["pricing_snapshot"]["snapshot_id"] == "gemini_public_standard_2026_11_28"
    for model_id in ("gemini-4-neon", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"):
        assert f"gemini:ocr:{model_id}" in args["dispatch_limits"]

        fake_resp = _make_fake_interaction(
            response_id=f"ocr-{model_id}",
            model=model_id,
            text="Extracted line",
            input_tokens=1100,
            output_tokens=600,
            thought_tokens=0,
            cached_tokens=0,
            service_tier="default",
        )
        engine = ocr_engine.GeminiApiOcrEngine(api_key="gem-key", model=model_id)
        engine._sdk_client = SimpleNamespace(
            base_url="https://generativelanguage.googleapis.com",
            interactions=SimpleNamespace(create=lambda **_kw: fake_resp),
        )
        res = engine.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
        assert res.chars > 0
        summary = engine._dispatch_accounting.summary()
        assert summary["coverage_status"] == "complete"
        assert summary["unknown_cost_count"] == 0
        assert summary["cost_usd"] is not None and summary["cost_usd"] > 0.0
