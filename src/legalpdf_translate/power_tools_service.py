"""Shared browser power-tools services for glossary, calibration, and diagnostics."""

from __future__ import annotations

from datetime import UTC, datetime
import inspect
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from .checkpoint import (
    parse_effort,
    parse_effort_policy,
    parse_image_mode,
    parse_ocr_engine_policy,
    parse_ocr_mode,
)
from .glossary import (
    GlossaryEntry,
    build_consistency_glossary_markdown,
    load_project_glossaries,
    merge_glossary_scopes,
    normalize_enabled_tiers_by_target_lang,
    normalize_glossaries,
    save_project_glossaries,
    serialize_glossaries,
    supported_target_langs,
)
from .glossary_builder import (
    GlossaryBuilderSuggestion,
    build_glossary_builder_markdown,
    build_lemma_grouped_stats,
    compute_selection_delta,
    compute_selection_metadata,
    create_builder_stats,
    finalize_builder_suggestions,
    serialize_glossary_builder_suggestions,
    suggestions_to_glossary_entries,
    update_builder_stats_from_page,
)
from .config import (
    DEFAULT_GEMINI_HELPER_THINKING_LEVEL,
    DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    DEFAULT_TRANSLATION_PROVIDER,
    GEMINI_MODEL,
    normalize_gemini_semantic_review_policy,
)
from .gemini_client import normalize_gemini_thinking_level
from .gmail_draft import (
    assess_gmail_draft_prereqs,
    default_gmail_reconnect_manager,
    resolve_gog_path,
)
from .gmail_focus_host import (
    clear_native_host_diagnostics_cache,
    inspect_edge_native_host,
    maybe_ensure_edge_native_host_registered,
    peek_edge_native_host_cache,
)
from .gmail_window_trace import arm_next_cold_start_window_trace, latest_window_trace_status
from .lemma_normalizer import LemmaCache, batch_normalize_lemmas
from .ocr_engine import (
    GEMINI_OCR_FALLBACK_MODELS,
    GEMINI_OCR_RECOMMENDED_MODELS,
    OPENAI_OCR_RECOMMENDED_MODELS,
    OcrEngineConfig,
    candidate_ocr_api_env_names,
    default_ocr_api_base_url,
    default_ocr_api_env_name,
    default_ocr_api_model,
    local_ocr_available,
    normalize_ocr_api_provider,
    resolve_ocr_api_key_source,
    test_ocr_provider_connection,
    windows_local_ocr_available,
)
from .openai_client import (
    OpenAIResponsesClient,
    is_openai_auth_failure,
    resolve_openai_key_with_source,
    run_translation_auth_test,
)
from .output_paths import require_writable_output_dir
from .provider_client import (
    create_translation_client,
    default_translation_model,
    is_provider_auth_failure,
    normalize_translation_provider,
    provider_display_name,
    resolve_provider_translation_model,
    resolve_translation_key_with_source,
    run_provider_auth_test,
)
from .run_report import build_run_report_markdown
from .secrets_store import (
    delete_gemini_key,
    delete_ocr_key,
    delete_openai_key,
    get_gemini_key,
    get_ocr_key,
    get_openai_key,
    set_gemini_key,
    set_ocr_key,
    set_openai_key,
)
from .shadow_runtime import BrowserDataPaths
from .types import OcrApiProvider, OcrEnginePolicy, RunConfig, TargetLang
from .user_settings import (
    app_data_dir_from_settings_path,
    load_gui_settings_from_path,
    load_joblog_settings_from_path,
    save_gui_settings_to_path,
    save_joblog_settings_to_path,
)
from .word_automation import (
    assess_word_pdf_export_readiness,
    checking_word_pdf_export_readiness_payload,
    clear_word_pdf_export_readiness_cache,
    peek_word_pdf_export_readiness_cache,
    warm_word_pdf_export_readiness_async,
)

_ORIG_ASSESS_GMAIL_DRAFT_PREREQS = assess_gmail_draft_prereqs
_ORIG_ASSESS_WORD_PDF_EXPORT_READINESS = assess_word_pdf_export_readiness
_ORIG_INSPECT_EDGE_NATIVE_HOST = inspect_edge_native_host
_GMAIL_PREREQ_CACHE_TTL_SECONDS = 30.0
_GMAIL_PREREQ_CACHE_LOCK = threading.Lock()
_GMAIL_PREREQ_CACHE: dict[tuple[str, str], tuple[float, Any]] = {}
_NATIVE_HOST_WARMUP_LOCK = threading.Lock()
_NATIVE_HOST_WARMUP_ACTIVE: set[str] = set()

_GLOSSARY_TITLE_DEFAULT = "AI Glossary"
_DEBUG_BUNDLE_PREFIX = "browser_debug_bundle"
_RUN_REPORT_PREFIX = "browser_run_report"
_BROWSER_FAILURE_REPORT_PREFIX = "browser_failure_report"
_GMAIL_FINALIZATION_REPORT_PREFIX = "gmail_finalization_report"
_GLOSSARY_BUILDER_PREFIX = "glossary_builder"
_POWER_TOOLS_SUBDIR = "power_tools"
_BROWSER_REPORT_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{8,}\b"),
)
_BROWSER_REPORT_FORBIDDEN_KEYS = {
    "authorization",
    "api_key",
    "openai_api_key",
    "gemini_api_key",
    "ocr_api_key",
    "translation_key",
    "ocr_key",
}


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _word_pdf_cache_scope_token(settings_path: Path) -> str:
    return str(settings_path.expanduser().resolve())


def _clear_word_pdf_export_cache_for_settings(*, settings_path: Path) -> int:
    scope_token = _word_pdf_cache_scope_token(settings_path)
    removed = clear_word_pdf_export_readiness_cache(scope_prefix=f"provider_state::{scope_token}")
    removed += clear_word_pdf_export_readiness_cache(scope_prefix=f"gmail_batch_finalization::{scope_token}")
    return removed


def _safe_path_text(path: Path | None) -> str:
    if path is None:
        return ""
    return str(path.expanduser().resolve())


def run_calibration_audit(*args, **kwargs):
    from .calibration_audit import run_calibration_audit as _run_calibration_audit

    return _run_calibration_audit(*args, **kwargs)


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    output: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        resolved = path.expanduser().resolve()
        key = str(resolved).casefold()
        if key in seen:
            continue
        seen.add(key)
        output.append(resolved)
    return output


def _power_tools_output_dir(outputs_dir: Path) -> Path:
    target = outputs_dir.expanduser().resolve() / _POWER_TOOLS_SUBDIR
    target.mkdir(parents=True, exist_ok=True)
    return target


def _timestamp_slug() -> str:
    return datetime.now(UTC).strftime("%Y%m%d_%H%M%S")


def _sanitize_browser_report_text(value: str) -> str:
    cleaned = value
    for pattern in _BROWSER_REPORT_SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    if len(cleaned) > 4000:
        return f"{cleaned[:3997]}..."
    return cleaned


def _sanitize_browser_report_value(value: Any) -> Any:
    if isinstance(value, str):
        return _sanitize_browser_report_text(value)
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for key, nested in value.items():
            key_text = str(key)
            if key_text.strip().casefold() in _BROWSER_REPORT_FORBIDDEN_KEYS:
                continue
            output[key_text] = _sanitize_browser_report_value(nested)
        return output
    if isinstance(value, list):
        return [_sanitize_browser_report_value(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_browser_report_value(item) for item in value]
    return value


def _normalize_browser_failure_context(raw_context: object) -> dict[str, Any]:
    if isinstance(raw_context, str):
        cleaned = raw_context.strip()
        if cleaned == "":
            return {}
        try:
            raw_context = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError("Browser failure context must be valid JSON.") from exc
    if raw_context in (None, ""):
        return {}
    if not isinstance(raw_context, dict):
        raise ValueError("Browser failure context must be an object.")
    sanitized = _sanitize_browser_report_value(raw_context)
    return sanitized if isinstance(sanitized, dict) else {}


def _build_browser_failure_report_markdown(
    *,
    context: dict[str, Any],
    settings_path: Path,
) -> str:
    gui = load_gui_settings_from_path(settings_path)
    runtime_summary = {
        "generated_at": _utc_now_iso(),
        "report_kind": "browser_failure_report",
        "runtime_mode": str(context.get("runtime_mode", "") or ""),
        "workspace_id": str(context.get("workspace_id", "") or ""),
        "active_view": str(context.get("active_view", "") or ""),
        "build_sha": str(context.get("build_sha", "") or ""),
        "asset_version": str(context.get("asset_version", "") or ""),
        "ui_theme": str(gui.get("ui_theme", "") or ""),
    }
    selected_attachments = [
        item for item in context.get("attachments", [])
        if isinstance(item, dict) and item.get("selected")
    ]
    lines = [
        "# Browser Failure Report",
        "",
        "## Runtime",
        "```json",
        json.dumps(runtime_summary, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Workflow Context",
        "```json",
        json.dumps(
            {
                "kind": str(context.get("kind", "") or "browser_failure"),
                "operation": str(context.get("operation", "") or ""),
                "workflow_kind": str(context.get("workflow_kind", "") or ""),
                "focused_attachment_id": str(context.get("focused_attachment_id", "") or ""),
                "build_identity": context.get("build_identity", {}),
                "message": context.get("message", {}),
                "preview_state": context.get("preview_state", {}),
            },
            ensure_ascii=False,
            indent=2,
        ),
        "```",
        "",
        "## Selected Attachments",
        "```json",
        json.dumps(selected_attachments, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Failure",
        "```json",
        json.dumps(context.get("error", {}), ensure_ascii=False, indent=2),
        "```",
        "",
        "## Full Captured Context",
        "```json",
        json.dumps(context, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)


def _normalize_gmail_finalization_context(raw_context: object) -> dict[str, Any]:
    return _normalize_browser_failure_context(raw_context)


def _build_gmail_finalization_report_markdown(
    *,
    context: dict[str, Any],
    settings_path: Path,
) -> str:
    gui = load_gui_settings_from_path(settings_path)
    runtime_summary = {
        "generated_at": _utc_now_iso(),
        "report_kind": "gmail_finalization_report",
        "runtime_mode": str(context.get("runtime_mode", "") or ""),
        "workspace_id": str(context.get("workspace_id", "") or ""),
        "active_view": str(context.get("active_view", "") or ""),
        "build_sha": str(context.get("build_sha", "") or ""),
        "asset_version": str(context.get("asset_version", "") or ""),
        "ui_theme": str(gui.get("ui_theme", "") or ""),
    }
    lines = [
        "# Gmail Finalization Report",
        "",
        "## Runtime",
        "```json",
        json.dumps(runtime_summary, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Session",
        "```json",
        json.dumps(
            {
                "kind": str(context.get("kind", "") or "gmail_finalization"),
                "operation": str(context.get("operation", "") or ""),
                "status": str(context.get("status", "") or ""),
                "finalization_state": str(context.get("finalization_state", "") or ""),
                "retry_available": bool(context.get("retry_available")),
                "session": context.get("session", {}),
            },
            ensure_ascii=False,
            indent=2,
        ),
        "```",
        "",
        "## Word Readiness",
        "```json",
        json.dumps(context.get("word_pdf_export", {}), ensure_ascii=False, indent=2),
        "```",
        "",
        "## Export Outcome",
        "```json",
        json.dumps(
            {
                "actual_export": context.get("actual_export", {}),
                "outcome": context.get("outcome", {}),
            },
            ensure_ascii=False,
            indent=2,
        ),
        "```",
        "",
        "## Full Captured Context",
        "```json",
        json.dumps(context, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)


def _default_project_glossary_path(settings_path: Path) -> Path:
    return app_data_dir_from_settings_path(settings_path) / "browser_project_glossary.json"


def _load_project_glossaries_safe(project_glossary_path: Path | None) -> tuple[dict[str, list[GlossaryEntry]], dict[str, object]]:
    if project_glossary_path is None:
        return normalize_glossaries({}, supported_target_langs()), {
            "configured_path": "",
            "resolved_path": "",
            "loaded": False,
            "error": "",
        }
    try:
        loaded = load_project_glossaries(project_glossary_path)
        return loaded, {
            "configured_path": str(project_glossary_path),
            "resolved_path": _safe_path_text(project_glossary_path),
            "loaded": project_glossary_path.exists(),
            "error": "",
        }
    except ValueError as exc:
        return normalize_glossaries({}, supported_target_langs()), {
            "configured_path": str(project_glossary_path),
            "resolved_path": _safe_path_text(project_glossary_path),
            "loaded": False,
            "error": str(exc),
        }


def _configured_project_glossary_path(
    *,
    settings_path: Path,
    settings_payload: dict[str, object],
) -> Path | None:
    configured = str(settings_payload.get("glossary_file_path", "") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return None


def _serialize_suggestions(rows: list[GlossaryBuilderSuggestion]) -> list[dict[str, object]]:
    payload = serialize_glossary_builder_suggestions(rows)
    for row, source in zip(payload, rows, strict=False):
        row["header_hits"] = int(source.header_hits)
    return payload


def _normalize_json_mapping(value: object, *, field: str) -> dict[str, object]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned == "":
            return {}
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} must be valid JSON.") from exc
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"{field} must be a JSON object.")


def _dedupe_text_values(values: list[object]) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for raw in values:
        cleaned = str(raw or "").strip()
        if cleaned == "":
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        output.append(cleaned)
    return output


def _normalize_string_list(value: object) -> list[str]:
    if isinstance(value, list):
        return _dedupe_text_values(value)
    if isinstance(value, str):
        return _dedupe_text_values(value.splitlines())
    return []


def _settings_form_payload(settings_path: Path) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    joblog = load_joblog_settings_from_path(settings_path)
    translation_provider = normalize_translation_provider(
        gui.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER)
    )
    translation_model = (
        str(gui.get("translation_model", "") or "").strip()
        or default_translation_model(translation_provider)
    )
    return {
        "ui_theme": str(gui.get("ui_theme", "dark_futuristic") or "dark_futuristic"),
        "translation_provider": translation_provider.value,
        "translation_model": translation_model,
        "helper_thinking_level": normalize_gemini_thinking_level(
            gui.get("helper_thinking_level", DEFAULT_GEMINI_HELPER_THINKING_LEVEL),
            default=DEFAULT_GEMINI_HELPER_THINKING_LEVEL,
        ),
        "gemini_decisions_advisory_enabled": bool(gui.get("gemini_decisions_advisory_enabled", False)),
        "gemini_semantic_review_policy": normalize_gemini_semantic_review_policy(
            gui.get("gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
            default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
        ),
        "default_lang": str(gui.get("default_lang", "EN") or "EN"),
        "default_effort": str(gui.get("default_effort", "xhigh") or "xhigh"),
        "default_effort_policy": str(gui.get("default_effort_policy", "fixed_xhigh") or "fixed_xhigh"),
        "default_images_mode": str(gui.get("default_images_mode", "off") or "off"),
        "default_outdir": str(gui.get("default_outdir", "") or ""),
        "default_workers": int(gui.get("default_workers", 3) or 3),
        "default_resume": bool(gui.get("default_resume", True)),
        "default_keep_intermediates": bool(gui.get("default_keep_intermediates", True)),
        "default_page_breaks": bool(gui.get("default_page_breaks", True)),
        "ocr_mode_default": str(gui.get("ocr_mode_default", "auto") or "auto"),
        "ocr_engine_default": str(gui.get("ocr_engine_default", "local_then_api") or "local_then_api"),
        "ocr_api_provider": str(gui.get("ocr_api_provider", gui.get("ocr_api_provider_default", "gemini")) or "gemini"),
        "ocr_api_provider_default": str(gui.get("ocr_api_provider_default", "gemini") or "gemini"),
        "ocr_api_base_url": str(gui.get("ocr_api_base_url", "") or ""),
        "ocr_api_model": str(gui.get("ocr_api_model", "") or ""),
        "ocr_api_key_env_name": str(gui.get("ocr_api_key_env_name", "") or ""),
        "gmail_gog_path": str(gui.get("gmail_gog_path", "") or ""),
        "gmail_account_email": str(gui.get("gmail_account_email", "") or ""),
        "gmail_intake_bridge_enabled": bool(gui.get("gmail_intake_bridge_enabled", False)),
        "gmail_intake_port": int(gui.get("gmail_intake_port", 8765) or 8765),
        "allow_xhigh_escalation": bool(gui.get("allow_xhigh_escalation", True)),
        "diagnostics_admin_mode": bool(gui.get("diagnostics_admin_mode", True)),
        "diagnostics_include_sanitized_snippets": bool(gui.get("diagnostics_include_sanitized_snippets", False)),
        "diagnostics_verbose_metadata_logs": bool(gui.get("diagnostics_verbose_metadata_logs", False)),
        "diagnostics_show_cost_summary": bool(gui.get("diagnostics_show_cost_summary", True)),
        "perf_max_transport_retries": int(gui.get("perf_max_transport_retries", 4) or 4),
        "perf_backoff_cap_seconds": float(gui.get("perf_backoff_cap_seconds", 12.0) or 12.0),
        "perf_timeout_text_seconds": int(gui.get("perf_timeout_text_seconds", 180) or 180),
        "perf_timeout_image_seconds": int(gui.get("perf_timeout_image_seconds", 300) or 300),
        "metadata_ai_enabled": bool(joblog.get("metadata_ai_enabled", True)),
        "metadata_photo_enabled": bool(joblog.get("metadata_photo_enabled", True)),
        "service_equals_case_by_default": bool(joblog.get("service_equals_case_by_default", True)),
        "default_rate_per_word": dict(joblog.get("default_rate_per_word", {})),
    }


def _stored_translation_key_available() -> bool:
    try:
        return bool(get_openai_key())
    except RuntimeError:
        return False


def _stored_gemini_key_available() -> bool:
    try:
        return bool(get_gemini_key())
    except RuntimeError:
        return False


def _stored_ocr_key_available() -> bool:
    try:
        return bool(get_ocr_key())
    except RuntimeError:
        return False


def _resolve_ocr_api_key_source_for_browser(
    config: OcrEngineConfig,
) -> tuple[str, str] | None:
    try:
        stored_ocr_key = get_ocr_key()
    except RuntimeError:
        stored_ocr_key = None
    if stored_ocr_key:
        return ("stored", "ocr_api_key")
    provider = normalize_ocr_api_provider(config.api_provider)
    if provider == OcrApiProvider.OPENAI:
        try:
            shared_openai_key = get_openai_key()
        except RuntimeError:
            shared_openai_key = None
        if shared_openai_key:
            return ("stored", "openai_api_key_fallback")
    elif provider == OcrApiProvider.GEMINI:
        try:
            shared_gemini_key = get_gemini_key()
        except RuntimeError:
            shared_gemini_key = None
        if shared_gemini_key:
            return ("stored", "gemini_api_key_fallback")
    return resolve_ocr_api_key_source(config)


def _provider_state_response(
    *,
    settings_path: Path,
    status: str = "ok",
    message: str,
    normalized_payload: dict[str, object] | None = None,
    provider_state: dict[str, object] | None = None,
) -> dict[str, object]:
    resolved_provider_state = (
        provider_state
        if provider_state is not None
        else _call_provider_state_respecting_signature(
            settings_path=settings_path,
            run_native_host_self_test=False,
            allow_word_canary_probe=False,
        )
    )
    payload = {"provider_state": resolved_provider_state}
    if normalized_payload:
        payload.update(normalized_payload)
    payload["message"] = message
    return {
        "status": status,
        "normalized_payload": payload,
        "diagnostics": {
            "provider_state": resolved_provider_state,
        },
    }


def _clear_gmail_draft_prereqs_cache() -> None:
    with _GMAIL_PREREQ_CACHE_LOCK:
        _GMAIL_PREREQ_CACHE.clear()


def _cached_assess_gmail_draft_prereqs(*, gog_path: str, account_email: str):
    if assess_gmail_draft_prereqs is not _ORIG_ASSESS_GMAIL_DRAFT_PREREQS:
        return assess_gmail_draft_prereqs(
            configured_gog_path=gog_path,
            configured_account_email=account_email,
        )
    key = (str(gog_path or "").strip().casefold(), str(account_email or "").strip().casefold())
    now = time.monotonic()
    with _GMAIL_PREREQ_CACHE_LOCK:
        cached = _GMAIL_PREREQ_CACHE.get(key)
        if cached is not None and (now - cached[0]) < _GMAIL_PREREQ_CACHE_TTL_SECONDS:
            return cached[1]
    prereqs = assess_gmail_draft_prereqs(
        configured_gog_path=gog_path,
        configured_account_email=account_email,
    )
    with _GMAIL_PREREQ_CACHE_LOCK:
        _GMAIL_PREREQ_CACHE[key] = (time.monotonic(), prereqs)
    return prereqs


def _warm_native_host_self_test_async(*, base_dir: Path, runtime_path: Path) -> None:
    if inspect_edge_native_host is not _ORIG_INSPECT_EDGE_NATIVE_HOST:
        return
    if str(os.environ.get("PYTEST_CURRENT_TEST", "") or "").strip():
        return
    key = str(base_dir.expanduser().resolve()).casefold()
    with _NATIVE_HOST_WARMUP_LOCK:
        if key in _NATIVE_HOST_WARMUP_ACTIVE:
            return
        _NATIVE_HOST_WARMUP_ACTIVE.add(key)

    def _worker() -> None:
        try:
            inspect_edge_native_host(
                base_dir=base_dir,
                preferred_python_executable=runtime_path,
                runtime_path=runtime_path,
                run_self_test=True,
            )
        except Exception:  # noqa: BLE001
            pass
        finally:
            with _NATIVE_HOST_WARMUP_LOCK:
                _NATIVE_HOST_WARMUP_ACTIVE.discard(key)

    threading.Thread(target=_worker, name="native-host-self-test-warmup", daemon=True).start()


def _native_host_state_payload(
    settings_path: Path,
    *,
    run_self_test: bool = True,
    force_refresh: bool = False,
) -> dict[str, object]:
    current_runtime = Path(sys.executable).expanduser().resolve()
    base_dir = app_data_dir_from_settings_path(settings_path)
    if inspect_edge_native_host is _ORIG_INSPECT_EDGE_NATIVE_HOST:
        if not run_self_test and not force_refresh:
            cached = peek_edge_native_host_cache(
                base_dir=base_dir,
                runtime_path=current_runtime,
                run_self_test=True,
            )
            if cached is not None:
                return cached
            result = inspect_edge_native_host(
                base_dir=base_dir,
                preferred_python_executable=current_runtime,
                runtime_path=current_runtime,
                run_self_test=False,
            )
            if bool(result.get("host_exists")) and bool(result.get("manifest_matches_expected")):
                _warm_native_host_self_test_async(base_dir=base_dir, runtime_path=current_runtime)
            return result
        return inspect_edge_native_host(
            base_dir=base_dir,
            preferred_python_executable=current_runtime,
            runtime_path=current_runtime,
            run_self_test=run_self_test,
            force_refresh=force_refresh,
        )
    return inspect_edge_native_host(
        base_dir=base_dir,
        preferred_python_executable=current_runtime,
        runtime_path=current_runtime,
    )


def document_runtime_state_payload() -> dict[str, object]:
    try:
        import fitz  # noqa: F401

        return {
            "status": "native_ready",
            "native_pdf_available": True,
            "browser_pdf_bundle_supported": True,
            "reason": "",
            "message": "Native PDF helpers and browser PDF staging are available.",
        }
    except Exception as exc:  # noqa: BLE001
        message = str(exc) or "Native PDF helpers are unavailable in this runtime."
        lowered = message.casefold()
        reason = (
            "native_pdf_runtime_blocked"
            if "application control policy" in lowered or "blocked this file" in lowered
            else "native_pdf_runtime_unavailable"
        )
        return {
            "status": "browser_bundle_only",
            "native_pdf_available": False,
            "browser_pdf_bundle_supported": True,
            "reason": reason,
            "message": "Native PDF helpers are unavailable in this runtime, but browser PDF staging remains available.",
            "details": message,
        }


def _provider_state_payload(
    settings_path: Path,
    *,
    run_native_host_self_test: bool = True,
    allow_word_canary_probe: bool = True,
) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    provider = normalize_ocr_api_provider(gui.get("ocr_api_provider", gui.get("ocr_api_provider_default", "gemini")))
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.LOCAL_THEN_API,
        api_provider=provider,
        api_base_url=str(gui.get("ocr_api_base_url", "") or "") or None,
        api_model=str(gui.get("ocr_api_model", "") or "") or None,
        api_key_env_name=str(gui.get("ocr_api_key_env_name", "") or "") or default_ocr_api_env_name(provider),
        helper_thinking_level=normalize_gemini_thinking_level(
            gui.get("helper_thinking_level", DEFAULT_GEMINI_HELPER_THINKING_LEVEL),
            default=DEFAULT_GEMINI_HELPER_THINKING_LEVEL,
        ),
    )
    stored_openai_key = _stored_translation_key_available()
    stored_gemini_key = _stored_gemini_key_available()
    stored_ocr_key = _stored_ocr_key_available()
    source = _resolve_ocr_api_key_source_for_browser(config)
    if source is None:
        source_payload: dict[str, object] = {"kind": "missing", "name": ""}
    else:
        source_payload = {"kind": source[0], "name": source[1]}
    prereqs = _cached_assess_gmail_draft_prereqs(
        gog_path=str(gui.get("gmail_gog_path", "") or ""),
        account_email=str(gui.get("gmail_account_email", "") or ""),
    )
    word_scope = f"provider_state::{_word_pdf_cache_scope_token(settings_path)}"
    if allow_word_canary_probe or (assess_word_pdf_export_readiness is not _ORIG_ASSESS_WORD_PDF_EXPORT_READINESS):
        word = assess_word_pdf_export_readiness(
            cache_scope=word_scope,
            export_timeout_seconds=45.0,
        )
    else:
        word = peek_word_pdf_export_readiness_cache(cache_scope=word_scope)
        if word is None:
            if not str(os.environ.get("PYTEST_CURRENT_TEST", "") or "").strip():
                warm_word_pdf_export_readiness_async(
                    cache_scope=word_scope,
                    export_timeout_seconds=45.0,
                )
            word = checking_word_pdf_export_readiness_payload()
    active_translation_provider = normalize_translation_provider(
        gui.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER)
    )
    active_translation_model = (
        str(gui.get("translation_model", "") or "").strip()
        or default_translation_model(active_translation_provider)
    )
    translation_key, translation_source = resolve_translation_key_with_source(
        active_translation_provider.value,
        allow_gemini_ocr_fallback=True,
    )
    if translation_source is None:
        translation_source_payload: dict[str, object] = {"kind": "missing", "name": ""}
    else:
        translation_source_payload = translation_source.to_payload()
    stored_translation_key = (
        stored_gemini_key if active_translation_provider.value == "gemini" else stored_openai_key
    )
    native_host_state = (
        _native_host_state_payload(settings_path, run_self_test=run_native_host_self_test)
        if _native_host_state_payload is _ORIG_NATIVE_HOST_STATE_PAYLOAD
        else _native_host_state_payload(settings_path)
    )
    return {
        "translation": {
            "provider": active_translation_provider.value,
            "model": active_translation_model,
            "helper_thinking_level": config.helper_thinking_level,
            "gemini_decisions_advisory_enabled": bool(gui.get("gemini_decisions_advisory_enabled", False)),
            "gemini_semantic_review_policy": normalize_gemini_semantic_review_policy(
                gui.get("gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
                default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
            ),
            "credentials_configured": translation_key is not None,
            "stored_credential_configured": stored_translation_key,
            "gemini_stored_credential_configured": stored_gemini_key,
            "openai_stored_credential_configured": stored_openai_key,
            "ocr_fallback_configured": stored_ocr_key,
            "effective_credential_source": translation_source_payload,
            "auth_test_supported": True,
        },
        "ocr": {
            "provider": provider.value,
            "default_model": default_ocr_api_model(provider),
            "configured_model": str(gui.get("ocr_api_model", "") or "") or default_ocr_api_model(provider),
            "configured_env_name": config.api_key_env_name,
            "env_candidates": list(candidate_ocr_api_env_names(config)),
            "stored_credential_configured": stored_ocr_key,
            "translation_fallback_configured": bool(
                (provider == OcrApiProvider.OPENAI and stored_openai_key)
                or (provider == OcrApiProvider.GEMINI and stored_gemini_key)
            ),
            "effective_credential_source": source_payload,
            "local_available": local_ocr_available(),
            "windows_local_available": windows_local_ocr_available(),
            "recommended_models": list(
                GEMINI_OCR_RECOMMENDED_MODELS
                if provider == OcrApiProvider.GEMINI
                else OPENAI_OCR_RECOMMENDED_MODELS
            ),
            "fallback_models": list(GEMINI_OCR_FALLBACK_MODELS) if provider == OcrApiProvider.GEMINI else [],
            "api_configured": source is not None,
            "auth_test_supported": True,
            "base_url": str(gui.get("ocr_api_base_url", "") or "") or default_ocr_api_base_url(provider),
        },
        "gmail_draft": {
            "ready": bool(prereqs.ready),
            "message": prereqs.message,
            "gog_path": _safe_path_text(prereqs.gog_path),
            "account_email": str(prereqs.account_email or ""),
            "accounts": list(prereqs.accounts),
        },
        "word_pdf_export": {
            **dict(word),
        },
        "document_runtime": document_runtime_state_payload(),
        "native_host": native_host_state,
    }


_ORIG_NATIVE_HOST_STATE_PAYLOAD = _native_host_state_payload


def build_browser_provider_state(
    *,
    settings_path: Path,
    run_native_host_self_test: bool = True,
    allow_word_canary_probe: bool = True,
) -> dict[str, object]:
    if _provider_state_payload is _ORIG_PROVIDER_STATE_PAYLOAD:
        return _provider_state_payload(
            settings_path,
            run_native_host_self_test=run_native_host_self_test,
            allow_word_canary_probe=allow_word_canary_probe,
        )
    return _provider_state_payload(settings_path)


_ORIG_PROVIDER_STATE_PAYLOAD = _provider_state_payload
_ORIG_BUILD_BROWSER_PROVIDER_STATE = build_browser_provider_state


def _call_provider_state_respecting_signature(
    *,
    settings_path: Path,
    run_native_host_self_test: bool,
    allow_word_canary_probe: bool,
) -> dict[str, object]:
    if build_browser_provider_state is _ORIG_BUILD_BROWSER_PROVIDER_STATE:
        return build_browser_provider_state(
            settings_path=settings_path,
            run_native_host_self_test=run_native_host_self_test,
            allow_word_canary_probe=allow_word_canary_probe,
        )
    return build_browser_provider_state(settings_path=settings_path)


def _latest_run_dirs(outputs_dir: Path, *, limit: int = 20) -> list[dict[str, object]]:
    root = outputs_dir.expanduser().resolve()
    if not root.exists():
        return []
    candidates: list[Path] = []
    for marker in ("run_summary.json", "run_state.json", "calibration_report.json"):
        for path in root.rglob(marker):
            candidates.append(path.parent)
    unique_dirs = _dedupe_paths(candidates)
    unique_dirs.sort(
        key=lambda path: path.stat().st_mtime if path.exists() else 0.0,
        reverse=True,
    )
    items: list[dict[str, object]] = []
    for path in unique_dirs[: max(1, int(limit))]:
        items.append(
            {
                "run_dir": _safe_path_text(path),
                "name": path.name,
                "has_run_summary": (path / "run_summary.json").exists(),
                "has_run_state": (path / "run_state.json").exists(),
                "has_run_events": (path / "run_events.jsonl").exists(),
                "has_calibration_report": (path / "calibration_report.json").exists(),
                "modified_at_iso": datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).replace(microsecond=0).isoformat(),
            }
        )
    return items


def build_power_tools_bootstrap(
    *,
    data_paths: BrowserDataPaths,
    runtime_metadata_path: Path | None = None,
    provider_state: dict[str, object] | None = None,
    run_native_host_self_test: bool = True,
    allow_word_canary_probe: bool = True,
) -> dict[str, object]:
    settings_path = data_paths.settings_path
    gui = load_gui_settings_from_path(settings_path)
    project_path = _configured_project_glossary_path(settings_path=settings_path, settings_payload=gui)
    project_glossaries, project_meta = _load_project_glossaries_safe(project_path)
    personal_glossaries = normalize_glossaries(
        gui.get("personal_glossaries_by_lang", gui.get("glossaries_by_lang")),
        supported_target_langs(),
    )
    enabled_tiers = normalize_enabled_tiers_by_target_lang(
        gui.get("enabled_glossary_tiers_by_target_lang"),
        supported_target_langs(),
    )
    prompt_addendum = gui.get("prompt_addendum_by_lang") if isinstance(gui.get("prompt_addendum_by_lang"), dict) else {}
    resolved_provider_state = (
        dict(provider_state)
        if provider_state is not None
        else _call_provider_state_respecting_signature(
            settings_path=settings_path,
            run_native_host_self_test=run_native_host_self_test,
            allow_word_canary_probe=allow_word_canary_probe,
        )
    )
    return {
        "settings_admin": {
            "form_values": _settings_form_payload(settings_path),
            "provider_state": resolved_provider_state,
        },
        "power_tools": {
            "glossary": {
                "personal_glossaries_by_lang": serialize_glossaries(personal_glossaries),
                "project_glossaries_by_lang": serialize_glossaries(project_glossaries),
                "project_glossary_path": project_meta["resolved_path"] or _safe_path_text(_default_project_glossary_path(settings_path)),
                "project_glossary_status": project_meta,
                "enabled_tiers_by_target_lang": {
                    lang: list(enabled_tiers.get(lang, [1, 2]))
                    for lang in supported_target_langs()
                },
                "prompt_addendum_by_lang": {
                    lang: str(prompt_addendum.get(lang, "") or "")
                    for lang in supported_target_langs()
                },
            },
            "glossary_builder": {
                "defaults": {
                    "source_mode": str(gui.get("study_glossary_corpus_source", "run_folders") or "run_folders"),
                    "target_lang": str(gui.get("default_lang", "EN") or "EN"),
                    "mode": "full_text",
                    "lemma_enabled": False,
                    "lemma_effort": str(gui.get("openai_reasoning_effort_lemma", "high") or "high"),
                    "run_dirs": list(gui.get("study_glossary_last_run_dirs", []) or []),
                    "pdf_paths": list(gui.get("study_glossary_pdf_paths", []) or []),
                },
                "latest_run_dirs": _latest_run_dirs(data_paths.outputs_dir, limit=25),
                "last_result": None,
            },
            "calibration": {
                "defaults": {
                    "pdf_path": "",
                    "output_dir": _safe_path_text(data_paths.outputs_dir),
                    "target_lang": str(gui.get("default_lang", "EN") or "EN"),
                    "sample_pages": int(gui.get("calibration_sample_pages_default", 5) or 5),
                    "user_seed": str(gui.get("calibration_user_seed", "") or ""),
                    "include_excerpts": bool(gui.get("calibration_enable_excerpt_storage", False)),
                    "excerpt_max_chars": int(gui.get("calibration_excerpt_max_chars", 200) or 200),
                },
                "last_result": None,
            },
            "diagnostics": {
                "runtime_metadata_path": _safe_path_text(runtime_metadata_path),
                "latest_run_dirs": _latest_run_dirs(data_paths.outputs_dir, limit=25),
                "outputs_root": _safe_path_text(data_paths.outputs_dir),
                "default_bundle_path": _safe_path_text(
                    _power_tools_output_dir(data_paths.outputs_dir) / f"{_DEBUG_BUNDLE_PREFIX}_{_timestamp_slug()}.zip"
                ),
                "default_report_path": _safe_path_text(
                    _power_tools_output_dir(data_paths.outputs_dir) / f"{_RUN_REPORT_PREFIX}_{_timestamp_slug()}.md"
                ),
                "latest_window_trace": latest_window_trace_status(data_paths.app_data_dir),
            },
        },
    }


_ORIG_BUILD_POWER_TOOLS_BOOTSTRAP = build_power_tools_bootstrap


def save_browser_settings(*, settings_path: Path, values: dict[str, object]) -> dict[str, object]:
    from .pricing import nonnegative_decimal

    rates = dict(load_joblog_settings_from_path(settings_path)["default_rate_per_word"])
    if "default_rate_per_word" in values:
        supplied_rates = values["default_rate_per_word"]
        if not isinstance(supplied_rates, dict) or set(supplied_rates) - {"EN", "FR", "AR"}:
            raise ValueError("Default rates must map EN, FR and AR to nonnegative numbers.")
        for language, rate in supplied_rates.items():
            rates[language] = float(nonnegative_decimal(rate, f"{language} rate/word"))
    provider_text = str(values.get("ocr_api_provider", "gemini") or "gemini")
    provider = normalize_ocr_api_provider(provider_text, default=OcrApiProvider.GEMINI)
    ocr_env = str(values.get("ocr_api_key_env_name", "") or "").strip() or default_ocr_api_env_name(provider)
    translation_provider = normalize_translation_provider(
        values.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER)
    )
    translation_model = resolve_provider_translation_model(
        translation_provider,
        values.get("translation_model", ""),
    )
    helper_thinking_level = normalize_gemini_thinking_level(
        values.get("helper_thinking_level", DEFAULT_GEMINI_HELPER_THINKING_LEVEL),
        default=DEFAULT_GEMINI_HELPER_THINKING_LEVEL,
    )
    default_lang = str(values.get("default_lang", "EN") or "EN").strip().upper()
    default_effort = str(values.get("default_effort", "xhigh") or "xhigh").strip().lower()
    default_effort_policy = str(values.get("default_effort_policy", "fixed_xhigh") or "fixed_xhigh").strip().lower()
    default_images_mode = str(values.get("default_images_mode", "off") or "off").strip().lower()
    default_workers = int(values.get("default_workers", 3) or 3)
    default_resume = bool(values.get("default_resume", True))
    default_keep_intermediates = bool(values.get("default_keep_intermediates", True))
    default_page_breaks = bool(values.get("default_page_breaks", True))
    ocr_mode_default = str(values.get("ocr_mode_default", "auto") or "auto").strip().lower()
    ocr_engine_default = str(values.get("ocr_engine_default", "local_then_api") or "local_then_api").strip().lower()
    gui_values = {
        "ui_theme": str(values.get("ui_theme", "dark_futuristic") or "dark_futuristic"),
        "translation_provider": translation_provider.value,
        "translation_model": translation_model,
        "helper_thinking_level": helper_thinking_level,
        "gemini_decisions_advisory_enabled": bool(values.get("gemini_decisions_advisory_enabled", False)),
        "gemini_semantic_review_policy": normalize_gemini_semantic_review_policy(
            values.get("gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
            default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
        ),
        "default_lang": default_lang,
        "last_lang": default_lang,
        "default_effort": default_effort,
        "effort": default_effort,
        "default_effort_policy": default_effort_policy,
        "effort_policy": default_effort_policy,
        "default_images_mode": default_images_mode,
        "image_mode": default_images_mode,
        "default_outdir": str(values.get("default_outdir", "") or "").strip(),
        "default_workers": default_workers,
        "workers": default_workers,
        "default_resume": default_resume,
        "resume": default_resume,
        "default_keep_intermediates": default_keep_intermediates,
        "keep_intermediates": default_keep_intermediates,
        "default_page_breaks": default_page_breaks,
        "page_breaks": default_page_breaks,
        "ocr_mode_default": ocr_mode_default,
        "ocr_mode": ocr_mode_default,
        "ocr_engine_default": ocr_engine_default,
        "ocr_engine": ocr_engine_default,
        "ocr_api_provider": provider.value,
        "ocr_api_provider_default": str(values.get("ocr_api_provider_default", provider.value) or provider.value).strip().lower(),
        "ocr_api_base_url": str(values.get("ocr_api_base_url", "") or "").strip(),
        "ocr_api_model": str(values.get("ocr_api_model", "") or "").strip(),
        "ocr_api_key_env_name": ocr_env,
        "gmail_gog_path": str(values.get("gmail_gog_path", "") or "").strip(),
        "gmail_account_email": str(values.get("gmail_account_email", "") or "").strip(),
        "gmail_intake_bridge_enabled": bool(values.get("gmail_intake_bridge_enabled", False)),
        "gmail_intake_port": int(values.get("gmail_intake_port", 8765) or 8765),
        "allow_xhigh_escalation": bool(values.get("allow_xhigh_escalation", True)),
        "diagnostics_admin_mode": bool(values.get("diagnostics_admin_mode", True)),
        "diagnostics_include_sanitized_snippets": bool(values.get("diagnostics_include_sanitized_snippets", False)),
        "diagnostics_verbose_metadata_logs": bool(values.get("diagnostics_verbose_metadata_logs", False)),
        "diagnostics_show_cost_summary": bool(values.get("diagnostics_show_cost_summary", True)),
        "perf_max_transport_retries": int(values.get("perf_max_transport_retries", 4) or 4),
        "perf_backoff_cap_seconds": float(values.get("perf_backoff_cap_seconds", 12.0) or 12.0),
        "perf_timeout_text_seconds": int(values.get("perf_timeout_text_seconds", 180) or 180),
        "perf_timeout_image_seconds": int(values.get("perf_timeout_image_seconds", 300) or 300),
    }
    previous_gui = load_gui_settings_from_path(settings_path)
    save_gui_settings_to_path(settings_path, gui_values)
    joblog_values = {
        "metadata_ai_enabled": bool(values.get("metadata_ai_enabled", True)),
        "metadata_photo_enabled": bool(values.get("metadata_photo_enabled", True)),
        "service_equals_case_by_default": bool(values.get("service_equals_case_by_default", True)),
        "default_rate_per_word": rates,
        "ocr_mode": gui_values["ocr_mode_default"],
        "ocr_engine": gui_values["ocr_engine_default"],
        "ocr_api_provider": gui_values["ocr_api_provider"],
        "ocr_api_base_url": gui_values["ocr_api_base_url"],
        "ocr_api_model": gui_values["ocr_api_model"],
        "ocr_api_key_env_name": gui_values["ocr_api_key_env_name"],
    }
    save_joblog_settings_to_path(settings_path, joblog_values)
    word_or_gmail_changed = any(
        previous_gui.get(key) != gui_values.get(key)
        for key in (
            "gmail_gog_path",
            "gmail_account_email",
            "gmail_intake_bridge_enabled",
            "gmail_intake_port",
        )
    )
    gmail_bridge_changed = any(
        previous_gui.get(key) != gui_values.get(key)
        for key in (
            "gmail_intake_bridge_enabled",
            "gmail_intake_port",
        )
    )
    if word_or_gmail_changed:
        _clear_word_pdf_export_cache_for_settings(settings_path=settings_path)
        _clear_gmail_draft_prereqs_cache()
    provider_state = _call_provider_state_respecting_signature(
        settings_path=settings_path,
        run_native_host_self_test=False,
        allow_word_canary_probe=False,
    )
    return {
        "status": "ok",
        "normalized_payload": {
            "saved": True,
            "form_values": _settings_form_payload(settings_path),
        },
        "diagnostics": {
            "provider_state": provider_state,
            "gmail_bridge_changed": gmail_bridge_changed,
        },
    }


def run_settings_preflight(*, settings_path: Path) -> dict[str, object]:
    return {
        "status": "ok",
        "normalized_payload": build_browser_provider_state(settings_path=settings_path),
        "diagnostics": {},
    }


def run_word_pdf_export_test(*, settings_path: Path) -> dict[str, object]:
    _clear_word_pdf_export_cache_for_settings(settings_path=settings_path)
    readiness = assess_word_pdf_export_readiness(
        cache_scope=f"provider_state::{_word_pdf_cache_scope_token(settings_path)}",
        export_timeout_seconds=45.0,
        force_refresh=True,
    )
    provider_state = _call_provider_state_respecting_signature(
        settings_path=settings_path,
        run_native_host_self_test=False,
        allow_word_canary_probe=False,
    )
    provider_state["word_pdf_export"] = dict(readiness)
    launch_ok = bool(dict(readiness.get("launch_preflight") or {}).get("ok"))
    status = "ok" if bool(readiness.get("finalization_ready")) else ("unavailable" if not launch_ok else "failed")
    message = str(readiness.get("message") or "").strip()
    if status == "ok":
        message = message or "Word PDF export canary passed. Gmail batch finalization is ready."
    elif status == "unavailable":
        message = message or "Microsoft Word could not be started for PDF export."
    else:
        message = message or "Word PDF export canary failed. Gmail batch finalization is not ready yet."
    return _provider_state_response(
        settings_path=settings_path,
        status=status,
        message=message,
        normalized_payload={
            "word_pdf_export": dict(readiness),
            "finalization_ready": bool(readiness.get("finalization_ready")),
        },
        provider_state=provider_state,
    )


def run_native_host_test(*, settings_path: Path) -> dict[str, object]:
    clear_native_host_diagnostics_cache()
    native_host = _native_host_state_payload(settings_path, run_self_test=True, force_refresh=True)
    status = "ok" if native_host.get("ready") else "unavailable" if native_host.get("repairable") else "failed"
    provider_state = _call_provider_state_respecting_signature(
        settings_path=settings_path,
        run_native_host_self_test=False,
        allow_word_canary_probe=False,
    )
    provider_state["native_host"] = native_host
    return _provider_state_response(
        settings_path=settings_path,
        status=status,
        message=str(native_host.get("message", "") or "Edge native host diagnostics refreshed."),
        normalized_payload={
            "native_host": native_host,
        },
        provider_state=provider_state,
    )


def arm_browser_window_trace(
    *,
    settings_path: Path,
    duration_seconds: float = 15.0,
    sample_interval_ms: int = 200,
) -> dict[str, object]:
    base_dir = app_data_dir_from_settings_path(settings_path)
    payload = arm_next_cold_start_window_trace(
        base_dir=base_dir,
        duration_seconds=duration_seconds,
        sample_interval_ms=sample_interval_ms,
    )
    return {
        "status": "ok",
        "normalized_payload": payload,
        "diagnostics": {
            "latest_window_trace": latest_window_trace_status(base_dir),
        },
    }


def repair_browser_native_host(*, settings_path: Path) -> dict[str, object]:
    clear_native_host_diagnostics_cache()
    current_runtime = Path(sys.executable).expanduser().resolve()
    result = maybe_ensure_edge_native_host_registered(
        base_dir=app_data_dir_from_settings_path(settings_path),
        preferred_python_executable=current_runtime,
        runtime_path=current_runtime,
    )
    clear_native_host_diagnostics_cache()
    native_host = _native_host_state_payload(settings_path, run_self_test=True, force_refresh=True)
    status = "ok" if native_host.get("ready") else "unavailable" if native_host.get("repairable") else "failed"
    provider_state = _call_provider_state_respecting_signature(
        settings_path=settings_path,
        run_native_host_self_test=False,
        allow_word_canary_probe=False,
    )
    provider_state["native_host"] = native_host
    if native_host.get("ready"):
        message = "Edge native host registration is ready for cold-start launches."
    elif result.ok:
        message = str(native_host.get("message", "") or "Edge native host repair needs attention.")
    else:
        message = str(native_host.get("message", "") or result.reason or "Edge native host repair failed.")
    return _provider_state_response(
        settings_path=settings_path,
        status=status,
        message=message,
        normalized_payload={
            "native_host": native_host,
            "repair_result": {
                "ok": bool(result.ok),
                "changed": bool(result.changed),
                "manifest_path": str(result.manifest_path or ""),
                "executable_path": str(result.executable_path or ""),
                "reason": str(result.reason or ""),
            },
        },
        provider_state=provider_state,
    )


def run_ocr_provider_test(*, settings_path: Path) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    provider = normalize_ocr_api_provider(gui.get("ocr_api_provider", gui.get("ocr_api_provider_default", "gemini")))
    config = OcrEngineConfig(
        policy=OcrEnginePolicy.LOCAL_THEN_API,
        api_provider=provider,
        api_base_url=str(gui.get("ocr_api_base_url", "") or "") or None,
        api_model=str(gui.get("ocr_api_model", "") or "") or None,
        api_key_env_name=str(gui.get("ocr_api_key_env_name", "") or "") or default_ocr_api_env_name(provider),
        helper_thinking_level=normalize_gemini_thinking_level(
            gui.get("helper_thinking_level", DEFAULT_GEMINI_HELPER_THINKING_LEVEL),
            default=DEFAULT_GEMINI_HELPER_THINKING_LEVEL,
        ),
    )
    source = _resolve_ocr_api_key_source_for_browser(config)
    if source is None:
        env_candidates = ", ".join(candidate_ocr_api_env_names(config))
        fallback_text = (
            "stored OpenAI translation key fallback, "
            if provider == OcrApiProvider.OPENAI
            else "stored Gemini translation key fallback, "
            if provider == OcrApiProvider.GEMINI
            else ""
        )
        return _provider_state_response(
            settings_path=settings_path,
            status="unavailable",
            message=(
                "OCR credentials are not configured. "
                f"Checked the stored OCR key, {fallback_text}and env var(s): {env_candidates}."
            ).replace(", and", " and"),
            normalized_payload={
                "provider": provider.value,
                "source": None,
            },
        )
    source_name = (
        "stored OpenAI translation key fallback"
        if source == ("stored", "openai_api_key_fallback")
        else "stored Gemini translation key fallback"
        if source == ("stored", "gemini_api_key_fallback")
        else "stored OCR key"
        if source[0] == "stored"
        else f"env {source[1]}"
    )
    try:
        test_ocr_provider_connection(config)
    except Exception as exc:  # noqa: BLE001
        status_code = getattr(exc, "status_code", None)
        exception_class = type(exc).__name__
        if is_provider_auth_failure(
            provider.value,
            exception_class=exception_class,
            status_code=status_code,
            message=str(exc),
        ):
            provider_label = "Gemini" if provider == OcrApiProvider.GEMINI else "OpenAI"
            if source[1] in {"openai_api_key_fallback", "gemini_api_key_fallback"}:
                message = (
                    f"{provider_label} OCR authentication failed while using the stored {provider_label} translation-key fallback. "
                    "Save a valid translation or OCR key in Browser Settings, then test again."
                )
            else:
                message = f"{provider_label} OCR authentication failed. Save or update the OCR key in Browser Settings, then test again."
            return _provider_state_response(
                settings_path=settings_path,
                status="failed",
                message=message,
                normalized_payload={
                    "provider": provider.value,
                    "source": {"kind": source[0], "name": source[1]},
                    "status": "unauthorized",
                    "status_code": status_code,
                    "exception_class": exception_class,
                },
            )
        failure_detail = f"HTTP {status_code}" if status_code else exception_class
        return _provider_state_response(
            settings_path=settings_path,
            status="failed",
            message=f"OCR provider test failed for {provider.value} via {source_name} ({failure_detail}).",
            normalized_payload={
                "provider": provider.value,
                "source": {"kind": source[0], "name": source[1]},
                "status": "error",
                "status_code": status_code,
                "exception_class": exception_class,
            },
        )
    return _provider_state_response(
        settings_path=settings_path,
        message=f"OCR provider test passed for {provider.value} via {source_name}.",
        normalized_payload={
            "provider": provider.value,
            "source": {"kind": source[0], "name": source[1]},
        },
    )


def run_gmail_draft_preflight(*, settings_path: Path, force_refresh: bool = False) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    prereqs = assess_gmail_draft_prereqs(
        configured_gog_path=str(gui.get("gmail_gog_path", "") or ""),
        configured_account_email=str(gui.get("gmail_account_email", "") or ""),
        check_live_auth=True,
        allow_background_probe=False,
        force_refresh=force_refresh,
    )
    reconnect = default_gmail_reconnect_manager().snapshot()
    auth_state = str(getattr(prereqs, "auth_state", "unknown") or "unknown")
    return {
        "status": "ok" if prereqs.ready else "unavailable",
        "normalized_payload": {
            "ready": bool(prereqs.ready),
            "auth_state": auth_state,
            "reconnect_recommended": bool(getattr(prereqs, "reconnect_recommended", False)),
            "auth_checked_at": str(getattr(prereqs, "auth_checked_at", "") or ""),
            "message": prereqs.message,
            "gog_path": _safe_path_text(prereqs.gog_path),
            "account_email": str(prereqs.account_email or ""),
            "accounts": list(prereqs.accounts),
            "reconnect": reconnect,
        },
        "diagnostics": {},
    }


def start_gmail_oauth_reconnect(
    *,
    settings_path: Path,
    account_email: str = "",
) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    configured_gog = str(gui.get("gmail_gog_path", "") or "")
    configured_email = account_email.strip() or str(gui.get("gmail_account_email", "") or "").strip()
    prereqs = assess_gmail_draft_prereqs(
        configured_gog_path=configured_gog,
        configured_account_email=configured_email,
        check_live_auth=False,
    )
    gog_path = prereqs.gog_path or resolve_gog_path(configured_gog_path=configured_gog)
    if gog_path is None:
        return {
            "status": "unavailable",
            "normalized_payload": {
                "ok": False,
                "started": False,
                "status": "unavailable",
                "message": "Windows gog.exe not found. Configure Gmail helper path in Settings first.",
            },
            "diagnostics": {},
        }
    target_email = configured_email or str(prereqs.account_email or "").strip()
    if not target_email and len(prereqs.accounts) == 1:
        target_email = prereqs.accounts[0]
    if not target_email:
        return {
            "status": "failed",
            "normalized_payload": {
                "ok": False,
                "started": False,
                "status": "failed",
                "message": "Set a Gmail account email before starting Google OAuth reconnect.",
            },
            "diagnostics": {},
        }
    reconnect_result = default_gmail_reconnect_manager().start(
        gog_path=gog_path,
        account_email=target_email,
    )
    return {
        "status": "ok",
        "normalized_payload": reconnect_result,
        "diagnostics": {},
    }


def cancel_gmail_oauth_reconnect() -> dict[str, object]:
    reconnect_result = default_gmail_reconnect_manager().cancel()
    return {
        "status": "ok",
        "normalized_payload": reconnect_result,
        "diagnostics": {},
    }


def run_translation_provider_test(*, settings_path: Path) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    provider = normalize_translation_provider(gui.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER))
    model = str(gui.get("translation_model", "") or "").strip() or default_translation_model(provider)
    result = run_provider_auth_test(provider.value, model=model)
    status = "ok" if result.ok else ("unavailable" if result.status == "missing" else "failed")
    message = result.message
    provider_label = provider_display_name(provider)
    if status == "failed" and result.status == "unauthorized":
        message = f"{provider_label} authentication failed. Save a valid key in Browser Settings, test it, then start the translation again."
    return _provider_state_response(
        settings_path=settings_path,
        status=status,
        message=message,
        normalized_payload={
            "provider": provider.value,
            "model": model,
            **result.to_payload(),
        },
    )


def save_browser_translation_key(
    *,
    settings_path: Path,
    key: object,
    provider: object | None = None,
) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    resolved_provider = normalize_translation_provider(
        provider if provider not in (None, "") else gui.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER)
    )
    provider_label = provider_display_name(resolved_provider)
    cleaned = str(key or "").strip()
    if cleaned == "":
        raise ValueError(f"{provider_label} API key cannot be empty.")
    if resolved_provider.value == "gemini":
        set_gemini_key(cleaned)
        if not get_gemini_key():
            raise RuntimeError("Secure credential storage is unavailable on this system.")
    else:
        set_openai_key(cleaned)
        if not get_openai_key():
            raise RuntimeError("Secure credential storage is unavailable on this system.")
    _clear_word_pdf_export_cache_for_settings(settings_path=settings_path)
    return _provider_state_response(
        settings_path=settings_path,
        message=f"Saved the {provider_label} translation key to secure app storage for this machine. Run Test Translation Auth to confirm it.",
        normalized_payload={"saved": True, "provider": resolved_provider.value},
    )


def clear_browser_translation_key(
    *,
    settings_path: Path,
    provider: object | None = None,
) -> dict[str, object]:
    gui = load_gui_settings_from_path(settings_path)
    resolved_provider = normalize_translation_provider(
        provider if provider not in (None, "") else gui.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER)
    )
    provider_label = provider_display_name(resolved_provider)
    if resolved_provider.value == "gemini":
        delete_gemini_key()
    else:
        delete_openai_key()
    _clear_word_pdf_export_cache_for_settings(settings_path=settings_path)
    return _provider_state_response(
        settings_path=settings_path,
        message=f"Cleared the stored {provider_label} translation key from secure app storage for this machine.",
        normalized_payload={"cleared": True, "provider": resolved_provider.value},
    )


def save_browser_gemini_key(*, settings_path: Path, key: object) -> dict[str, object]:
    return save_browser_translation_key(settings_path=settings_path, key=key, provider="gemini")


def clear_browser_gemini_key(*, settings_path: Path) -> dict[str, object]:
    return clear_browser_translation_key(settings_path=settings_path, provider="gemini")


def save_browser_ocr_key(*, settings_path: Path, key: object) -> dict[str, object]:
    cleaned = str(key or "").strip()
    if cleaned == "":
        raise ValueError("OCR API key cannot be empty.")
    set_ocr_key(cleaned)
    if not get_ocr_key():
        raise RuntimeError("Secure credential storage is unavailable on this system.")
    _clear_word_pdf_export_cache_for_settings(settings_path=settings_path)
    return _provider_state_response(
        settings_path=settings_path,
        message="Saved the OCR API key to secure app storage for this machine. Run Test OCR Provider to confirm it.",
        normalized_payload={"saved": True},
    )


def clear_browser_ocr_key(*, settings_path: Path) -> dict[str, object]:
    delete_ocr_key()
    _clear_word_pdf_export_cache_for_settings(settings_path=settings_path)
    return _provider_state_response(
        settings_path=settings_path,
        message="Cleared the stored OCR API key from secure app storage for this machine.",
        normalized_payload={"cleared": True},
    )


def save_glossary_workspace(
    *,
    settings_path: Path,
    personal_glossaries_payload: object,
    project_glossaries_payload: object,
    enabled_tiers_payload: object,
    prompt_addendum_payload: object,
    project_glossary_path_text: object,
) -> dict[str, object]:
    langs = supported_target_langs()
    personal = normalize_glossaries(personal_glossaries_payload, langs)
    project = normalize_glossaries(project_glossaries_payload, langs)
    enabled = normalize_enabled_tiers_by_target_lang(enabled_tiers_payload, langs)
    prompt_addendum = _normalize_json_mapping(prompt_addendum_payload, field="Prompt addendum")
    project_text = str(project_glossary_path_text or "").strip()
    project_path = Path(project_text).expanduser().resolve() if project_text else _default_project_glossary_path(settings_path)
    save_project_glossaries(project_path, project)
    save_gui_settings_to_path(
        settings_path,
        {
            "personal_glossaries_by_lang": serialize_glossaries(personal),
            "glossaries_by_lang": serialize_glossaries(personal),
            "enabled_glossary_tiers_by_target_lang": {
                lang: list(enabled.get(lang, [1, 2]))
                for lang in langs
            },
            "prompt_addendum_by_lang": {
                lang: str(prompt_addendum.get(lang, "") or "")
                for lang in langs
            },
            "glossary_file_path": str(project_path),
        },
    )
    return {
        "status": "ok",
        "normalized_payload": {
            "saved": True,
            "project_glossary_path": _safe_path_text(project_path),
            "personal_counts": {lang: len(personal.get(lang, [])) for lang in langs},
            "project_counts": {lang: len(project.get(lang, [])) for lang in langs},
        },
        "diagnostics": {},
    }


def export_glossary_markdown(
    *,
    outputs_dir: Path,
    personal_glossaries_payload: object,
    project_glossaries_payload: object,
    enabled_tiers_payload: object,
    title: str = _GLOSSARY_TITLE_DEFAULT,
) -> dict[str, object]:
    langs = supported_target_langs()
    personal = normalize_glossaries(personal_glossaries_payload, langs)
    project = normalize_glossaries(project_glossaries_payload, langs)
    enabled = normalize_enabled_tiers_by_target_lang(enabled_tiers_payload, langs)
    merged = merge_glossary_scopes(project, personal, supported_langs=langs)
    markdown = build_consistency_glossary_markdown(
        merged,
        enabled_tiers_by_lang=enabled,
        generated_at_iso=_utc_now_iso(),
        title=title.strip() or _GLOSSARY_TITLE_DEFAULT,
    )
    target = _power_tools_output_dir(outputs_dir) / f"consistency_glossary_{_timestamp_slug()}.md"
    target.write_text(markdown, encoding="utf-8")
    return {
        "status": "ok",
        "normalized_payload": {
            "markdown_path": _safe_path_text(target),
            "title": title.strip() or _GLOSSARY_TITLE_DEFAULT,
            "preview": markdown[:4000],
        },
        "diagnostics": {},
    }


def _builder_pages_from_run_dir(run_dir: Path) -> list[tuple[str, int, str]]:
    from .pdf_text_order import extract_ordered_page_text

    run_state_path = run_dir / "run_state.json"
    if not run_state_path.exists():
        return []
    try:
        payload = json.loads(run_state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict):
        return []
    page_numbers: list[int] = []
    pages_payload = payload.get("pages")
    if isinstance(pages_payload, dict):
        for raw in pages_payload.keys():
            try:
                page_number = int(str(raw))
            except ValueError:
                continue
            if page_number > 0:
                page_numbers.append(page_number)
    if not page_numbers:
        start = int(payload.get("selection_start_page", 1) or 1)
        end = int(payload.get("selection_end_page", start) or start)
        page_numbers = list(range(start, end + 1))
    pdf_path_text = str(payload.get("pdf_path", "") or "").strip()
    pdf_path = Path(pdf_path_text).expanduser().resolve() if pdf_path_text else None
    rows: list[tuple[str, int, str]] = []
    for page_number in sorted(set(page_numbers)):
        page_text = ""
        page_path = run_dir / "pages" / f"page_{page_number:04d}.txt"
        if page_path.exists():
            try:
                page_text = page_path.read_text(encoding="utf-8")
            except OSError:
                page_text = ""
        if page_text.strip() == "" and pdf_path is not None and pdf_path.exists():
            try:
                ordered = extract_ordered_page_text(pdf_path, page_number - 1)
                if not ordered.extraction_failed:
                    page_text = str(ordered.text or "")
            except Exception:
                page_text = ""
        if page_text.strip():
            rows.append((run_dir.name, page_number, page_text))
    return rows


def _builder_pages_from_pdf(pdf_path: Path) -> list[tuple[str, int, str]]:
    from .pdf_text_order import extract_ordered_page_text, get_page_count

    rows: list[tuple[str, int, str]] = []
    try:
        page_total = int(get_page_count(pdf_path))
    except Exception:
        return rows
    for page_number in range(1, page_total + 1):
        try:
            ordered = extract_ordered_page_text(pdf_path, page_number - 1)
        except Exception:
            continue
        if ordered.extraction_failed:
            continue
        text = str(ordered.text or "")
        if text.strip():
            rows.append((pdf_path.stem, page_number, text))
    return rows


def run_glossary_builder(
    *,
    settings_path: Path,
    outputs_dir: Path,
    source_mode: str,
    run_dirs: list[str],
    pdf_paths: list[str],
    target_lang: str,
    mode: str,
    lemma_enabled: bool,
    lemma_effort: str,
) -> dict[str, object]:
    selected_mode = str(mode or "full_text").strip().lower()
    if selected_mode not in {"full_text", "headers_only"}:
        raise ValueError("Glossary builder mode must be full_text or headers_only.")
    stats = create_builder_stats()
    pages_scanned = 0
    sources_processed = 0
    source_rows: list[tuple[str, int, str]] = []
    if str(source_mode or "run_folders").strip().lower() == "run_folders":
        for raw in run_dirs:
            rows = _builder_pages_from_run_dir(Path(raw).expanduser().resolve())
            if rows:
                source_rows.extend(rows)
                sources_processed += 1
    else:
        for raw in pdf_paths:
            rows = _builder_pages_from_pdf(Path(raw).expanduser().resolve())
            if rows:
                source_rows.extend(rows)
                sources_processed += 1
    for doc_id, page_number, text in source_rows:
        update_builder_stats_from_page(
            doc_id=doc_id,
            page_number=page_number,
            text=text,
            stats=stats,
            mode=selected_mode,  # type: ignore[arg-type]
        )
        pages_scanned += 1
    surface = finalize_builder_suggestions(stats, target_lang=target_lang.strip().upper() or "EN")
    suggestions = surface
    selection_metadata = compute_selection_metadata(stats, final_count=len(surface))
    lemma_summary: dict[str, object] | None = None
    if lemma_enabled and surface:
        terms = [row.source_term for row in surface if row.occurrences_corpus >= 2]
        if terms:
            cache = LemmaCache(cache_path=app_data_dir_from_settings_path(settings_path) / "lemma_cache.json")
            builder_gui = load_gui_settings_from_path(settings_path)
            lemma_client = create_translation_client(
                provider=builder_gui.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER),
                model=str(builder_gui.get("translation_model", "") or "").strip() or None,
            )
            lemma_result = batch_normalize_lemmas(
                terms,
                client=lemma_client,
                effort=str(lemma_effort or "high").strip().lower() or "high",
                cache=cache,
            )
            if lemma_result.mapping and not lemma_result.fallback_to_surface:
                grouped = build_lemma_grouped_stats(stats, lemma_result.mapping)
                lemma_rows = finalize_builder_suggestions(grouped, target_lang=target_lang.strip().upper() or "EN")
                delta = compute_selection_delta(surface, lemma_rows)
                selection_metadata = compute_selection_metadata(
                    stats,
                    final_count=len(lemma_rows),
                    selection_delta=delta,
                )
                suggestions = lemma_rows
            lemma_summary = {
                "api_calls": int(lemma_result.api_calls),
                "cache_hits": int(lemma_result.cache_hits),
                "cache_misses": int(lemma_result.cache_misses),
                "failures": int(lemma_result.failures),
                "fallback_to_surface": bool(lemma_result.fallback_to_surface),
                "wall_seconds": round(float(lemma_result.wall_seconds), 3),
            }
    artifact_dir = _power_tools_output_dir(outputs_dir) / f"{_GLOSSARY_BUILDER_PREFIX}_{_timestamp_slug()}"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    generated_at = _utc_now_iso()
    serialized = _serialize_suggestions(suggestions)
    (artifact_dir / "glossary_builder_suggestions.json").write_text(
        json.dumps(
            {
                "generated_at_iso": generated_at,
                "target_lang": target_lang.strip().upper() or "EN",
                "source_mode": source_mode,
                "sources_processed": sources_processed,
                "pages_scanned": pages_scanned,
                "selection_metadata": selection_metadata,
                "lemma_summary": lemma_summary,
                "suggestions": serialized,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (artifact_dir / "glossary_builder_suggestions.md").write_text(
        build_glossary_builder_markdown(
            suggestions,
            generated_at_iso=generated_at,
            corpus_label=str(source_mode or "run_folders"),
            total_sources=sources_processed,
            total_pages_scanned=pages_scanned,
        ),
        encoding="utf-8",
    )
    return {
        "status": "ok",
        "normalized_payload": {
            "artifact_dir": _safe_path_text(artifact_dir),
            "sources_processed": sources_processed,
            "pages_scanned": pages_scanned,
            "selection_metadata": selection_metadata,
            "lemma_summary": lemma_summary,
            "suggestions": serialized,
        },
        "diagnostics": {},
    }


def apply_builder_suggestions(
    *,
    settings_path: Path,
    suggestions_payload: object,
    project_glossary_path_text: object,
) -> dict[str, object]:
    if not isinstance(suggestions_payload, list):
        raise ValueError("Builder suggestions must be a JSON array.")
    rows: list[GlossaryBuilderSuggestion] = []
    for raw in suggestions_payload:
        if not isinstance(raw, dict):
            continue
        source_term = str(raw.get("source_term", "") or "").strip()
        suggested_translation = str(raw.get("suggested_translation", "") or "").strip()
        if source_term == "" or suggested_translation == "":
            continue
        rows.append(
            GlossaryBuilderSuggestion(
                source_term=source_term,
                target_lang=str(raw.get("target_lang", "EN") or "EN").strip().upper(),
                occurrences_doc=int(raw.get("occurrences_doc", 0) or 0),
                occurrences_corpus=int(raw.get("occurrences_corpus", 0) or 0),
                df_pages=int(raw.get("df_pages", 0) or 0),
                df_docs=int(raw.get("df_docs", 0) or 0),
                suggested_translation=suggested_translation,
                confidence=float(raw.get("confidence", 0.0) or 0.0),
                recommended_scope="project"
                if str(raw.get("recommended_scope", "personal") or "personal").strip().lower() == "project"
                else "personal",
                header_hits=int(raw.get("header_hits", 0) or 0),
            )
        )
    if not rows:
        raise ValueError("No approved glossary builder suggestions were provided.")
    gui = load_gui_settings_from_path(settings_path)
    langs = supported_target_langs()
    personal = normalize_glossaries(gui.get("personal_glossaries_by_lang", gui.get("glossaries_by_lang")), langs)
    project_path_text = str(project_glossary_path_text or gui.get("glossary_file_path", "") or "").strip()
    project_path = Path(project_path_text).expanduser().resolve() if project_path_text else _default_project_glossary_path(settings_path)
    project, _project_meta = _load_project_glossaries_safe(project_path)
    by_scope: dict[str, list[GlossaryBuilderSuggestion]] = {"personal": [], "project": []}
    for row in rows:
        by_scope[row.recommended_scope].append(row)
    added_personal = suggestions_to_glossary_entries(by_scope["personal"], target_lang=rows[0].target_lang)
    added_project = suggestions_to_glossary_entries(by_scope["project"], target_lang=rows[0].target_lang)
    target_lang = rows[0].target_lang if rows else "EN"
    personal[target_lang] = personal.get(target_lang, []) + added_personal
    project[target_lang] = project.get(target_lang, []) + added_project
    personal = normalize_glossaries(serialize_glossaries(personal), langs)
    project = normalize_glossaries(serialize_glossaries(project), langs)
    save_gui_settings_to_path(
        settings_path,
        {
            "personal_glossaries_by_lang": serialize_glossaries(personal),
            "glossaries_by_lang": serialize_glossaries(personal),
            "glossary_file_path": str(project_path),
        },
    )
    save_project_glossaries(project_path, project)
    return {
        "status": "ok",
        "normalized_payload": {
            "applied_count": len(rows),
            "personal_applied": len(added_personal),
            "project_applied": len(added_project),
            "project_glossary_path": _safe_path_text(project_path),
        },
        "diagnostics": {},
    }


def run_browser_calibration_audit(
    *,
    settings_path: Path,
    pdf_path_text: object,
    output_dir_text: object,
    target_lang: object,
    sample_pages: object,
    user_seed: object,
    include_excerpts: object,
    excerpt_max_chars: object,
) -> dict[str, object]:
    pdf_path = Path(str(pdf_path_text or "").strip()).expanduser().resolve()
    if not pdf_path.exists() or not pdf_path.is_file():
        raise ValueError("Calibration audit PDF path must point to an existing file.")
    gui = load_gui_settings_from_path(settings_path)
    output_dir = require_writable_output_dir(Path(str(output_dir_text or "").strip() or str(pdf_path.parent)))
    lang_code = str(target_lang or gui.get("default_lang", "EN") or "EN").strip().upper()
    if lang_code not in {"EN", "FR", "AR"}:
        raise ValueError("Calibration target language must be EN, FR, or AR.")
    provider = normalize_ocr_api_provider(gui.get("ocr_api_provider", gui.get("ocr_api_provider_default", "gemini")))
    translation_provider = normalize_translation_provider(
        gui.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER)
    )
    translation_model = resolve_provider_translation_model(
        translation_provider,
        gui.get("translation_model", ""),
    )
    helper_thinking_level = normalize_gemini_thinking_level(
        gui.get("helper_thinking_level", DEFAULT_GEMINI_HELPER_THINKING_LEVEL),
        default=DEFAULT_GEMINI_HELPER_THINKING_LEVEL,
    )
    config = RunConfig(
        pdf_path=pdf_path,
        output_dir=output_dir,
        target_lang=TargetLang(lang_code),
        effort=parse_effort(str(gui.get("default_effort", "xhigh") or "xhigh")),
        effort_policy=parse_effort_policy(str(gui.get("default_effort_policy", "fixed_xhigh") or "fixed_xhigh")),
        allow_xhigh_escalation=bool(gui.get("allow_xhigh_escalation", True)),
        translation_provider=translation_provider,
        translation_model=translation_model,
        helper_thinking_level=helper_thinking_level,
        gemini_decisions_advisory_enabled=bool(gui.get("gemini_decisions_advisory_enabled", False)),
        gemini_semantic_review_policy=normalize_gemini_semantic_review_policy(
            gui.get("gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
            default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
        ),
        image_mode=parse_image_mode(str(gui.get("default_images_mode", "off") or "off")),
        start_page=1,
        end_page=None,
        max_pages=None,
        workers=max(1, int(gui.get("default_workers", 3) or 3)),
        resume=True,
        page_breaks=True,
        keep_intermediates=True,
        ocr_mode=parse_ocr_mode(str(gui.get("ocr_mode_default", "auto") or "auto")),
        ocr_engine=parse_ocr_engine_policy(str(gui.get("ocr_engine_default", "local_then_api") or "local_then_api")),
        ocr_api_provider=provider,
        ocr_api_base_url=str(gui.get("ocr_api_base_url", "") or "") or None,
        ocr_api_model=str(gui.get("ocr_api_model", "") or "") or None,
        ocr_api_key_env_name=str(gui.get("ocr_api_key_env_name", "") or "") or default_ocr_api_env_name(provider),
        context_file=None,
        context_text=None,
        glossary_file=None,
        diagnostics_admin_mode=bool(gui.get("diagnostics_admin_mode", True)),
        diagnostics_include_sanitized_snippets=bool(gui.get("diagnostics_include_sanitized_snippets", False)),
    )
    langs = supported_target_langs()
    personal = normalize_glossaries(gui.get("personal_glossaries_by_lang", gui.get("glossaries_by_lang")), langs)
    project_path = _configured_project_glossary_path(settings_path=settings_path, settings_payload=gui)
    project, _meta = _load_project_glossaries_safe(project_path)
    enabled = normalize_enabled_tiers_by_target_lang(gui.get("enabled_glossary_tiers_by_target_lang"), langs)
    prompt_addendum = gui.get("prompt_addendum_by_lang") if isinstance(gui.get("prompt_addendum_by_lang"), dict) else {}
    result = run_calibration_audit(
        config=config,
        personal_glossaries_by_lang=personal,
        project_glossaries_by_lang=project,
        enabled_tiers_by_lang=enabled,
        prompt_addendum_by_lang={lang: str(prompt_addendum.get(lang, "") or "") for lang in langs},
        sample_pages=int(sample_pages or gui.get("calibration_sample_pages_default", 5) or 5),
        user_seed=str(user_seed or gui.get("calibration_user_seed", "") or ""),
        include_excerpts=bool(include_excerpts if include_excerpts is not None else gui.get("calibration_enable_excerpt_storage", False)),
        excerpt_max_chars=int(excerpt_max_chars or gui.get("calibration_excerpt_max_chars", 200) or 200),
    )
    return {
        "status": "ok",
        "normalized_payload": {
            "report": result["report"],
            "suggestions": result["suggestions"],
            "report_json_path": _safe_path_text(result["report_json_path"]),
            "report_md_path": _safe_path_text(result["report_md_path"]),
            "suggestions_json_path": _safe_path_text(result["suggestions_json_path"]),
        },
        "diagnostics": {},
    }


def _sanitized_settings_snapshot(settings_path: Path) -> dict[str, object]:
    snapshot = load_gui_settings_from_path(settings_path)
    snapshot["gmail_intake_bridge_token"] = ""
    return snapshot


def _collect_debug_paths(
    *,
    settings_path: Path,
    outputs_dir: Path,
    runtime_metadata_path: Path | None,
    selected_run_dir: Path | None,
) -> list[Path]:
    paths: list[Path] = []
    if settings_path.exists():
        paths.append(settings_path)
    if runtime_metadata_path is not None and runtime_metadata_path.exists():
        paths.append(runtime_metadata_path)
    run_dirs: list[Path] = []
    if selected_run_dir is not None:
        run_dirs.append(selected_run_dir.expanduser().resolve())
    else:
        for item in _latest_run_dirs(outputs_dir, limit=3):
            run_dir_text = str(item.get("run_dir", "") or "").strip()
            if run_dir_text:
                run_dirs.append(Path(run_dir_text).expanduser().resolve())
    for run_dir in run_dirs:
        for name in (
            "run_state.json",
            "run_summary.json",
            "run_events.jsonl",
            "calibration_report.json",
            "calibration_report.md",
            "calibration_suggestions.json",
            "glossary_builder_suggestions.json",
            "glossary_builder_suggestions.md",
            "gmail_batch_session_report.json",
            "gmail_interpretation_session_report.json",
        ):
            candidate = run_dir / name
            if candidate.exists() and candidate.is_file():
                paths.append(candidate)
    return _dedupe_paths(paths)


def create_browser_debug_bundle(
    *,
    settings_path: Path,
    outputs_dir: Path,
    runtime_metadata_path: Path | None,
    selected_run_dir_text: object,
) -> dict[str, object]:
    selected_run_dir = (
        Path(str(selected_run_dir_text or "").strip()).expanduser().resolve()
        if str(selected_run_dir_text or "").strip()
        else None
    )
    bundle_path = _power_tools_output_dir(outputs_dir) / f"{_DEBUG_BUNDLE_PREFIX}_{_timestamp_slug()}.zip"
    included = _collect_debug_paths(
        settings_path=settings_path,
        outputs_dir=outputs_dir,
        runtime_metadata_path=runtime_metadata_path,
        selected_run_dir=selected_run_dir,
    )
    with ZipFile(bundle_path, mode="w", compression=ZIP_DEFLATED) as archive:
        for path in included:
            archive.write(path, arcname=path.name)
        archive.writestr("settings_snapshot.json", json.dumps(_sanitized_settings_snapshot(settings_path), ensure_ascii=False, indent=2))
    return {
        "status": "ok",
        "normalized_payload": {
            "bundle_path": _safe_path_text(bundle_path),
            "included_files": [path.name for path in included] + ["settings_snapshot.json"],
        },
        "diagnostics": {},
    }


def generate_browser_run_report(
    *,
    settings_path: Path,
    outputs_dir: Path,
    run_dir_text: object,
    browser_failure_context: object | None = None,
    gmail_finalization_context: object | None = None,
) -> dict[str, object]:
    cleaned_run_dir = str(run_dir_text or "").strip()
    if cleaned_run_dir:
        run_dir = Path(cleaned_run_dir).expanduser().resolve()
        if not run_dir.exists() or not run_dir.is_dir():
            raise ValueError("Run report path must point to an existing run directory.")
        gui = load_gui_settings_from_path(settings_path)
        admin_mode = bool(gui.get("diagnostics_admin_mode", True))
        include_snippets = bool(gui.get("diagnostics_include_sanitized_snippets", False))
        markdown = build_run_report_markdown(
            run_dir=run_dir,
            admin_mode=admin_mode,
            include_sanitized_snippets=include_snippets,
        )
        report_path = _power_tools_output_dir(outputs_dir) / f"{_RUN_REPORT_PREFIX}_{_timestamp_slug()}.md"
        report_path.write_text(markdown, encoding="utf-8")
        return {
            "status": "ok",
            "normalized_payload": {
                "report_kind": "run_report",
                "run_dir": _safe_path_text(run_dir),
                "report_path": _safe_path_text(report_path),
                "preview": markdown[:6000],
            },
            "diagnostics": {},
        }

    finalization_context = _normalize_gmail_finalization_context(gmail_finalization_context)
    if finalization_context:
        markdown = _build_gmail_finalization_report_markdown(
            context=finalization_context,
            settings_path=settings_path,
        )
        report_path = _power_tools_output_dir(outputs_dir) / f"{_GMAIL_FINALIZATION_REPORT_PREFIX}_{_timestamp_slug()}.md"
        report_path.write_text(markdown, encoding="utf-8")
        return {
            "status": "ok",
            "normalized_payload": {
                "report_kind": "gmail_finalization_report",
                "run_dir": "",
                "report_path": _safe_path_text(report_path),
                "preview": markdown[:6000],
                "operation": str(finalization_context.get("operation", "") or ""),
                "status_label": str(finalization_context.get("status", "") or ""),
            },
            "diagnostics": {},
        }

    context = _normalize_browser_failure_context(browser_failure_context)
    if not context:
        raise ValueError("Run report generation requires run_dir, browser_failure_context, or gmail_finalization_context.")
    markdown = _build_browser_failure_report_markdown(context=context, settings_path=settings_path)
    report_path = _power_tools_output_dir(outputs_dir) / f"{_BROWSER_FAILURE_REPORT_PREFIX}_{_timestamp_slug()}.md"
    report_path.write_text(markdown, encoding="utf-8")
    return {
        "status": "ok",
        "normalized_payload": {
            "report_kind": "browser_failure_report",
            "run_dir": "",
            "report_path": _safe_path_text(report_path),
            "preview": markdown[:6000],
            "operation": str(context.get("operation", "") or ""),
        },
        "diagnostics": {},
    }


__all__ = [
    "apply_builder_suggestions",
    "build_browser_provider_state",
    "build_power_tools_bootstrap",
    "clear_browser_ocr_key",
    "clear_browser_translation_key",
    "create_browser_debug_bundle",
    "document_runtime_state_payload",
    "export_glossary_markdown",
    "generate_browser_run_report",
    "repair_browser_native_host",
    "run_browser_calibration_audit",
    "run_glossary_builder",
    "run_gmail_draft_preflight",
    "run_native_host_test",
    "run_ocr_provider_test",
    "run_word_pdf_export_test",
    "run_translation_provider_test",
    "run_settings_preflight",
    "save_browser_settings",
    "save_browser_ocr_key",
    "save_browser_translation_key",
    "save_glossary_workspace",
]
