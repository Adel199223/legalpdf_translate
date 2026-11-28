from __future__ import annotations

from types import SimpleNamespace

import pytest

import legalpdf_translate.ocr_engine as ocr_engine
from legalpdf_translate.ocr_engine import (
    ApiOcrEngine,
    GeminiApiOcrEngine,
    LocalThenApiEngine,
    OcrEngineConfig,
    OcrResult,
    build_ocr_engine,
    resolve_ocr_api_key,
    resolve_ocr_api_key_source,
    test_ocr_provider_connection,
)
from legalpdf_translate.types import OcrApiProvider, OcrEnginePolicy


def _clear_openai_ocr_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)


def test_api_policy_missing_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_openai_ocr_env(monkeypatch)
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.API,
        api_model="gpt-4o-mini",
        api_key_env_name="DEEPSEEK_API_KEY",
    )
    with pytest.raises(ValueError, match="OCR API key is not configured"):
        build_ocr_engine(config)


def test_api_policy_with_env_key_builds_api_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.API,
        api_model="gpt-4o-mini",
        api_key_env_name="DEEPSEEK_API_KEY",
    )
    engine = build_ocr_engine(config)
    assert isinstance(engine, ApiOcrEngine)


def test_api_policy_with_openai_default_env_still_builds_api_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.API,
        api_model="gpt-4o-mini",
        api_key_env_name="DEEPSEEK_API_KEY",
    )
    engine = build_ocr_engine(config)
    assert isinstance(engine, ApiOcrEngine)


def test_local_then_api_without_key_disables_api_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    _clear_openai_ocr_env(monkeypatch)
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.LOCAL_THEN_API,
        api_model="gpt-4o-mini",
        api_key_env_name="DEEPSEEK_API_KEY",
    )
    engine = build_ocr_engine(config)
    assert isinstance(engine, LocalThenApiEngine)
    assert engine.api_engine is None


def test_local_then_api_with_key_enables_api_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.LOCAL_THEN_API,
        api_model="gpt-4o-mini",
        api_key_env_name="DEEPSEEK_API_KEY",
    )
    engine = build_ocr_engine(config)
    assert isinstance(engine, LocalThenApiEngine)
    assert engine.api_engine is not None


def test_stored_ocr_key_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: "stored-key")
    config = OcrEngineConfig(api_key_env_name="DEEPSEEK_API_KEY")
    resolved = ocr_engine._resolve_api_key(config)
    assert resolved == "stored-key"


def test_local_then_api_uses_api_only_when_local_is_unusable() -> None:
    class _LocalUnusable:
        def ocr_image(self, image_bytes: bytes, lang_hint: str | None = None) -> OcrResult:
            _ = image_bytes, lang_hint
            return OcrResult(
                text="",
                engine="local",
                failed_reason="local OCR result below acceptance threshold (score=0.0500, pass=pass_b_sparse)",
                chars=0,
                quality_score=0.05,
                selected_pass="pass_b_sparse",
                attempts=[],
            )

    class _ApiGood:
        def ocr_image(self, image_bytes: bytes, lang_hint: str | None = None) -> OcrResult:
            _ = image_bytes, lang_hint
            return OcrResult(text="api result", engine="api", failed_reason=None, chars=10, quality_score=0.7)

    routed = LocalThenApiEngine(local_engine=_LocalUnusable(), api_engine=_ApiGood())  # type: ignore[arg-type]
    result = routed.ocr_image(b"x", lang_hint="pt_latin_default")
    assert result.engine == "api"
    assert result.chars > 0


def test_api_engine_constructs_openai_with_bounded_retry_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class _FakeOpenAI:
        def __init__(self, *, api_key: str, base_url: str | None = None, max_retries: int = 99) -> None:
            captured["api_key"] = api_key
            captured["base_url"] = base_url
            captured["max_retries"] = max_retries
            self.responses = object()

    monkeypatch.setattr(ocr_engine, "OpenAI", _FakeOpenAI)

    engine = ApiOcrEngine(
        api_key="test-key",
        base_url="https://example.invalid/v1",
        model="gpt-test",
        timeout_seconds=240.0,
    )

    assert captured == {
        "api_key": "test-key",
        "base_url": "https://example.invalid/v1",
        "max_retries": 0,
    }
    assert engine._timeout_seconds == pytest.approx(240.0)

def test_gemini_api_policy_builds_gemini_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.API,
        api_provider=OcrApiProvider.GEMINI,
        api_model="gemini-3.1-flash-lite-preview",
        api_key_env_name="GEMINI_API_KEY",
    )
    engine = build_ocr_engine(config)
    assert isinstance(engine, GeminiApiOcrEngine)


def test_local_then_api_with_gemini_key_enables_gemini_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.LOCAL_THEN_API,
        api_provider=OcrApiProvider.GEMINI,
        api_model="gemini-3-flash-preview",
        api_key_env_name="GEMINI_API_KEY",
    )
    engine = build_ocr_engine(config)
    assert isinstance(engine, LocalThenApiEngine)
    assert isinstance(engine.api_engine, GeminiApiOcrEngine)


def test_openai_ocr_uses_stored_translation_key_fallback_when_dedicated_key_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.setattr(ocr_engine, "get_openai_key", lambda: "stored-openai-key")
    _clear_openai_ocr_env(monkeypatch)
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.API,
        api_provider=OcrApiProvider.OPENAI,
        api_model="gpt-4o-mini",
        api_key_env_name="OPENAI_API_KEY",
    )

    assert resolve_ocr_api_key_source(config) == ("stored", "openai_api_key_fallback")
    assert resolve_ocr_api_key(config) == "stored-openai-key"


def test_test_ocr_provider_connection_uses_gemini_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def _fake_gemini_post_json(*, api_key: str, model: str, base_url: str | None, payload: dict[str, object]):
        captured["api_key"] = api_key
        captured["model"] = model
        captured["base_url"] = base_url
        captured["payload"] = payload
        return {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}

    monkeypatch.setattr(ocr_engine, "_gemini_post_json", _fake_gemini_post_json)

    test_ocr_provider_connection(
        OcrEngineConfig(
            policy=OcrEnginePolicy.API,
            api_provider=OcrApiProvider.GEMINI,
            api_model="gemini-3.1-flash-lite-preview",
            api_key_env_name="GEMINI_API_KEY",
        ),
        api_key="gem-key",
    )

    assert captured["api_key"] == "gem-key"
    assert captured["model"] == "gemini-3.1-flash-lite-preview"


def test_test_ocr_provider_connection_uses_openai_minimum_output_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _FakeResponses:
        def create(self, **kwargs: object) -> object:
            captured.update(kwargs)
            return SimpleNamespace(output_text="OK")

    class _FakeOpenAI:
        def __init__(self, *, api_key: str, base_url: str | None = None, max_retries: int = 99) -> None:
            assert max_retries == 0
            captured["api_key"] = api_key
            captured["base_url"] = base_url
            self.responses = _FakeResponses()

    monkeypatch.setattr(ocr_engine, "OpenAI", _FakeOpenAI)

    test_ocr_provider_connection(
        OcrEngineConfig(
            policy=OcrEnginePolicy.API,
            api_provider=OcrApiProvider.OPENAI,
            api_model="gpt-4o-mini",
            api_key_env_name="OPENAI_API_KEY",
        ),
        api_key="ocr-key",
    )

    assert captured["api_key"] == "ocr-key"
    assert captured["max_output_tokens"] == 16


def test_gemini_media_resolution_uses_pdf_medium_and_image_high(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_payloads: list[dict[str, object]] = []

    def _fake_gemini_post_json(*, api_key: str, model: str, base_url: str | None, payload: dict[str, object]):
        _ = api_key, model, base_url
        captured_payloads.append(payload)
        return {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}

    monkeypatch.setattr(ocr_engine, "_gemini_post_json", _fake_gemini_post_json)
    engine = GeminiApiOcrEngine(api_key="gem-key", model="gemini-3.1-flash-lite-preview")

    engine.ocr_image(b"pdf-bytes", lang_hint="PT", source_type="pdf")
    engine.ocr_image(b"img-bytes", lang_hint="PT", source_type="image")

    assert captured_payloads[0]["generationConfig"]["mediaResolution"] == "MEDIUM"
    assert captured_payloads[1]["generationConfig"]["mediaResolution"] == "HIGH"


def test_gemini_ocr_passes_image_detail_high_and_recitation_stops_cloud_resubmission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    seen_calls: list[dict[str, object]] = []

    class _RecitationError(RuntimeError):
        status_code = 400
        body = {"error": {"message": "Request blocked due to recitation.", "code": "recitation"}}

    def _fake_create(**kwargs: object):
        seen_calls.append(kwargs)
        raise _RecitationError("Error code: 400 - recitation")

    config = OcrEngineConfig(
        policy=OcrEnginePolicy.API,
        api_provider=OcrApiProvider.GEMINI,
        api_model="gemini-4-neon",
        api_key_env_name="GEMINI_API_KEY",
    )
    engine = build_ocr_engine(config)
    assert isinstance(engine, GeminiApiOcrEngine)
    engine._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=_fake_create),
    )

    result = engine.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT", source_type="pdf")
    assert result.chars == 0
    assert result.fatal_stop is False
    assert [c["model"] for c in seen_calls] == ["gemini-4-neon"]
    assert seen_calls[0]["input"][1]["resolution"] == "high"
    assert [a["status"] for a in (result.attempts or [])] == ["blocked_recitation"]


def test_local_windows_ocr_engine_and_fallback_when_api_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    from legalpdf_translate import ordinary_windows_ocr_worker

    monkeypatch.setattr(ocr_engine, "windows_local_ocr_available", lambda: True)
    monkeypatch.setattr(
        ordinary_windows_ocr_worker,
        "recognize_png",
        lambda _png, *, language="pt-PT": (
            {"text": "Tribunal Judicial da Comarca de Beja", "words": []},
            {"text": "Processo n.º 10/26.8PBBJA", "words": []},
        ),
    )
    win_engine = ocr_engine.LocalWindowsOcrEngine()
    win_res = win_engine.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert win_res.engine == "local"
    assert win_res.chars > 0
    assert win_res.selected_pass == "windows_ocr_pt_pt"
    assert win_res.attempts and win_res.attempts[0]["provider"] == "windows_ocr"

    ar_res = win_engine.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="AR")
    assert ar_res.engine == "local"
    assert ar_res.chars > 0

    monkeypatch.setattr(ordinary_windows_ocr_worker, "recognize_png", lambda _png, *, language="pt-PT": ())
    empty_res = win_engine.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="AR")
    assert empty_res.chars == 0
    assert "empty" in str(empty_res.failed_reason or "").lower()

    monkeypatch.setattr(
        ordinary_windows_ocr_worker,
        "recognize_png",
        lambda _png, *, language="pt-PT": ({"text": "Tribunal Judicial da Comarca de Beja", "words": []},),
    )

    class _LocalMissing:
        def ocr_image(self, image_bytes: bytes, lang_hint: str | None = None, **_kwargs) -> OcrResult:
            _ = image_bytes, lang_hint
            return OcrResult(text="", engine="local", failed_reason="tesseract missing", chars=0)

    class _ApiBlocked:
        def ocr_image(self, image_bytes: bytes, lang_hint: str | None = None, **_kwargs) -> OcrResult:
            _ = image_bytes, lang_hint
            return OcrResult(
                text="",
                engine="api",
                failed_reason="provider_recitation_blocked",
                chars=0,
                attempts=[{"pass": "gemini_single_pass", "status": "blocked_recitation", "reason": "provider_recitation_blocked"}],
            )

    routed = LocalThenApiEngine(
        local_engine=_LocalMissing(),  # type: ignore[arg-type]
        api_engine=_ApiBlocked(),  # type: ignore[arg-type]
        local_fallback_engine=win_engine,
    )
    fallback_res = routed.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert fallback_res.engine == "local"
    assert fallback_res.chars > 0
    assert [a["status"] for a in (fallback_res.attempts or [])] == ["blocked_recitation", "ok"]


def test_gemini_ocr_fallback_matrix_recitation_ordinary_auth_and_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from legalpdf_translate import ordinary_windows_ocr_worker
    from legalpdf_translate.budget_reservations import BudgetError
    from legalpdf_translate.usage_accounting import DispatchAccountingError

    monkeypatch.setattr(ocr_engine, "get_ocr_key", lambda: None)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(ocr_engine, "windows_local_ocr_available", lambda: True)
    monkeypatch.setattr(
        ordinary_windows_ocr_worker,
        "recognize_png",
        lambda _png, *, language="pt-PT": ({"text": "Tribunal Judicial da Comarca de Beja", "words": []},),
    )

    class _LocalMissing:
        def ocr_image(self, image_bytes: bytes, lang_hint: str | None = None, **_kwargs) -> OcrResult:
            _ = image_bytes, lang_hint
            return OcrResult(text="", engine="local", failed_reason="tesseract missing", chars=0)

    class _RecitationError(RuntimeError):
        status_code = 400
        body = {"error": {"message": "Request blocked due to recitation.", "code": "recitation"}}

    class _AuthError(RuntimeError):
        status_code = 401
        body = {"error": {"message": "API_KEY_INVALID", "status": "UNAUTHENTICATED"}}

    # 1. Recitation rejection stops cloud resubmission and hands off to local Windows OCR under local_then_api
    seen_models: list[str] = []

    def _recitation_primary(**kwargs: object):
        seen_models.append(str(kwargs.get("model") or ""))
        raise _RecitationError("Error code: 400 - recitation")

    config = OcrEngineConfig(
        policy=OcrEnginePolicy.LOCAL_THEN_API,
        api_provider=OcrApiProvider.GEMINI,
        api_model="gemini-3.5-flash-lite",
        api_key_env_name="GEMINI_API_KEY",
    )
    routed = build_ocr_engine(config)
    assert isinstance(routed, LocalThenApiEngine)
    assert isinstance(routed.api_engine, GeminiApiOcrEngine)
    routed.local_engine = _LocalMissing()  # type: ignore[assignment]
    routed.api_engine._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=_recitation_primary),
    )
    rec_res = routed.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert seen_models == ["gemini-3.5-flash-lite"]
    assert rec_res.engine == "local"
    assert rec_res.selected_pass == "windows_ocr_pt_pt"
    assert rec_res.chars > 0
    assert [a["status"] for a in (rec_res.attempts or [])] == ["blocked_recitation", "ok"]

    # 2a. Ordinary extraction error retries bounded same-provider Gemini fallback cleanly
    ordinary_rescue_models: list[str] = []

    def _ordinary_then_success(**kwargs: object):
        model = str(kwargs.get("model") or "")
        ordinary_rescue_models.append(model)
        if model == "gemini-3.5-flash-lite":
            raise RuntimeError("gemini temporary 500 error")
        return SimpleNamespace(
            id="int-2",
            model=model,
            status="completed",
            output_text="Texto extraido por fallback Gemini",
            usage=None,
        )

    routed.api_engine._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=_ordinary_then_success),
    )
    rescue_res = routed.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert ordinary_rescue_models == ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
    assert rescue_res.engine == "api"
    assert rescue_res.selected_pass == "gemini_fallback:gemini-3.8-flash"

    # 2b. Ordinary extraction error across all Gemini models falls back to local Windows OCR
    ordinary_models: list[str] = []

    def _ordinary_fail(**kwargs: object):
        ordinary_models.append(str(kwargs.get("model") or ""))
        raise RuntimeError("gemini temporary 500 error")

    routed.api_engine._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=_ordinary_fail),
    )
    ord_res = routed.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert ordinary_models == ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
    assert ord_res.engine == "local"
    assert ord_res.selected_pass == "windows_ocr_pt_pt"
    assert ord_res.chars > 0

    # 3. Authentication failure stops immediately: no Gemini fallback model and no local fallback
    auth_models: list[str] = []

    def _auth_fail(**kwargs: object):
        auth_models.append(str(kwargs.get("model") or ""))
        raise _AuthError("API key not valid")

    routed.api_engine._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=_auth_fail),
    )
    auth_res = routed.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert auth_models == ["gemini-3.5-flash-lite"]
    assert auth_res.chars == 0
    assert auth_res.fatal_stop is True

    # 4. Hard budget / DispatchAccountingError stops immediately: no fallback models and no local fallback
    budget_models: list[str] = []

    def _budget_fail(**kwargs: object):
        budget_models.append(str(kwargs.get("model") or ""))
        try:
            raise BudgetError("hard cap exceeded")
        except BudgetError as inner:
            raise DispatchAccountingError("Hard-budget reservation failed.") from inner

    routed.api_engine._sdk_client = SimpleNamespace(
        base_url="https://generativelanguage.googleapis.com",
        interactions=SimpleNamespace(create=_budget_fail),
    )
    budget_res = routed.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert budget_models == ["gemini-3.5-flash-lite"]
    assert budget_res.chars == 0
    assert budget_res.fatal_stop is True


def test_openai_ocr_fatal_stop_on_budget_and_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    from legalpdf_translate import ordinary_windows_ocr_worker
    from legalpdf_translate.usage_accounting import DispatchAccountingError

    monkeypatch.setattr(ocr_engine, "windows_local_ocr_available", lambda: True)
    monkeypatch.setattr(
        ordinary_windows_ocr_worker,
        "recognize_png",
        lambda _png, *, language="pt-PT": ({"text": "Should not fall back", "words": []},),
    )

    class _LocalMissing:
        def ocr_image(self, image_bytes: bytes, lang_hint: str | None = None, **_kwargs) -> OcrResult:
            _ = image_bytes, lang_hint
            return OcrResult(text="", engine="local", failed_reason="tesseract missing", chars=0)

    def _budget_openai(**_kwargs):
        raise DispatchAccountingError("Hard-budget reservation failed.")

    monkeypatch.setattr(ocr_engine, "_accounted_openai_create", _budget_openai)
    api = ApiOcrEngine(api_key="test-key", model="gpt-4o-mini")
    routed = LocalThenApiEngine(
        local_engine=_LocalMissing(),  # type: ignore[arg-type]
        api_engine=api,
        local_fallback_engine=ocr_engine.LocalWindowsOcrEngine(),
    )
    res = routed.ocr_image(b"\x89PNG\r\n\x1a\nfakepng", lang_hint="PT")
    assert res.chars == 0
    assert res.fatal_stop is True
    assert res.engine == "api"
