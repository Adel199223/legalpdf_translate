"""Core page-by-page translation workflow shared by CLI and GUI."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import threading
import time
import uuid
from collections import Counter
from collections.abc import Mapping
from copy import deepcopy
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any, Callable

from .arabic_pre_tokenize import (
    extract_locked_tokens,
    is_portuguese_month_date_token,
    pretokenize_arabic_source,
)
from .checkpoint import (
    RunPaths,
    build_run_paths,
    clear_run_dirs,
    compute_glossary_compatibility_digest,
    compute_prompt_addendum_digest,
    ensure_run_dirs,
    list_completed_pages,
    load_run_state,
    mark_page_done,
    mark_page_failed,
    mark_structured_evidence_purged,
    new_run_state,
    record_final_docx_path,
    recover_structured_commits,
    resume_incompatibility_reason,
    save_run_state_atomic,
    sha256_of_bytes,
    sha256_of_file,
    sha256_of_text,
)
from .config import (
    DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    DEFAULT_TRANSLATION_PROVIDER,
    DEFAULT_TRANSLATION_TIMEOUT_IMAGE_SECONDS,
    DEFAULT_TRANSLATION_TIMEOUT_TEXT_SECONDS,
    GEMINI_MODEL,
    GEMINI_SEMANTIC_REVIEW_MODEL,
    OPENAI_MODEL,
    load_environment,
    normalize_gemini_semantic_review_policy,
)
from .gemini_client import GeminiInteractionsClient
from .provider_client import (
    TranslationClient,
    client_provider,
    create_translation_client,
    default_translation_model,
    is_provider_auth_failure,
    is_translation_client,
    normalize_translation_provider,
    provider_display_name,
    run_provider_auth_test,
)
from .config import IMAGE_MAX_DATA_URL_BYTES_AR, IMAGE_MAX_DATA_URL_BYTES_ENFR
from .cost_guardrails import (
    deterministic_sample_pages,
    estimate_cost_usd,
    estimate_pre_run_tokens,
    evaluate_budget_decision,
    normalize_cost_profile_id,
    resolve_pricing,
)
from .docx_writer import assemble_docx
from .workflow_semantic_audit import SemanticIntegrationError
from .glossary import (
    cap_entries_for_prompt,
    GlossaryEntry,
    detect_source_lang_for_glossary,
    filter_entries_for_prompt,
    format_glossary_for_prompt,
    load_project_glossaries,
    merge_glossary_scopes,
    normalize_enabled_tiers_by_target_lang,
    normalize_glossaries,
    sort_entries_for_prompt,
    supported_target_langs,
)
from .image_io import should_include_image
from .legal_header_glossary import match_legal_header_phrases
from .ocr_engine import (
    OCREngine,
    OcrResult,
    build_ocr_engine,
    default_ocr_api_env_name,
    local_only_ocr_engine_config_from_run_config,
    ocr_engine_config_from_run_config,
)
from .openai_client import (
    ApiCallError,
    OpenAIResponsesClient,
    TranslationAuthTestResult,
    is_openai_auth_failure,
    resolve_openai_key_with_source,
    run_translation_auth_test,
)
from .gemini_client import GeminiInteractionsClient
from .output_paths import require_writable_output_dir
from .page_selection import resolve_page_selection
from .pt_legal_glossary_aliases import build_priority_pt_legal_alias_entries
from .prompt_builder import (
    build_ar_token_retry_prompt,
    build_language_retry_prompt,
    build_page_prompt,
    build_retry_prompt,
)
from .run_report import RunEventCollector
from .resources_loader import load_system_instructions
from .types import (
    AnalyzeSummary,
    BudgetExceedPolicy,
    ImageMode,
    OcrMode,
    PageStatus,
    ReasoningEffort,
    RunConfig,
    RunState,
    RunSummary,
    TargetLang,
)
from .user_settings import load_gui_settings
from .translation_policy import GEMINI_STRUCTURAL_PROTOCOL, resolve_translation_protocol
from .workflow_components.contracts import (
    OutputEvaluation,
    SummarySignalInputs,
)
from .workflow_components.evaluation import (
    evaluate_output as evaluate_workflow_output,
)
from .workflow_components.evaluation import (
    retry_reason_from_evaluation as derive_retry_reason,
)
from .workflow_components.ocr_advisor import (
    build_ocr_image_advisor,
)
from .workflow_components.summary import (
    classify_suspected_cause as classify_summary_cause,
)
from .workflow_components.quality_risk import (
    build_quality_risk_summary,
)
from .source_document import (
    extract_ordered_source_text as extract_ordered_page_text,
    get_source_page_count as get_page_count,
    is_pdf_source,
    is_supported_source_file,
    ocr_source_page_crop_text as ocr_pdf_page_crop_text,
    ocr_source_page_text as ocr_pdf_page_text,
    render_source_page_image_data_url as render_page_image_data_url,
)

MIN_CHARS_REQUIRED = 64
MAX_JUNK_RATIO_REQUIRED = 0.12
HELPFUL_MIN_SIGNAL_COUNT = 2
HELPFUL_EXEMPT_MAX_CHARS = 320
HELPFUL_EXEMPT_MAX_LINES = 20
SIGNAL_FRAGMENTED_MIN_LINES = 24
SIGNAL_FRAGMENTED_MAX_MEDIAN_LINE_LEN = 18
SIGNAL_REPEAT_MIN_RATIO = 0.28
SIGNAL_REPEAT_MIN_LINES = 12
SIGNAL_NEWLINE_MIN_RATIO = 0.22
SIGNAL_NEWLINE_MIN_CHARS = 120
SIGNAL_SHORTLINES_MIN_RATIO = 0.55
SIGNAL_SHORTLINES_MIN_LINES = 16
OCR_SOURCE_PROFILE_PT_LATIN = "pt_latin_default"
OCR_SOURCE_PROFILE_AR_TRACK = "ar_track_default"
OCR_LOCAL_PASS_STRATEGY = "single_pass_baseline"
OCR_API_FALLBACK_POLICY = "required_only_for_paid_fallback"
OCR_TEXT_ONLY_IMAGE_QUALITY_FLOOR = 0.28
_INLINE_AMOUNT_PREFIX_RE = re.compile(
    r"(ascende\s+a|no\s+valor\s+de|quantia\s+de|montante\s+de)",
    re.IGNORECASE,
)
_INLINE_AMOUNT_TAIL_RE = re.compile(
    r"(?:^|[\s(])e\s+[A-Za-zÀ-ÿ-]+(?:\s+[A-Za-zÀ-ÿ-]+){0,6}\s+c[êe]ntimos?\)?\.?$",
    re.IGNORECASE,
)
_INLINE_AMOUNT_VALUE_RE = re.compile(
    r"\d[\d.,]{0,18}(?:\s*(?:€|eur|euros?))?",
    re.IGNORECASE,
)
_INLINE_AMOUNT_WORD_RE = re.compile(
    r"\b(?:euros?|c[êe]ntimos?)\b",
    re.IGNORECASE,
)
_INLINE_GAP_VECTOR_MIN_COUNT = 6
_INLINE_GAP_MIN_WIDTH_RATIO = 0.035
_INLINE_GAP_MAX_VERTICAL_DELTA = 18.0
_INLINE_WRAPPED_LINE_MAX_VERTICAL_DELTA = 32.0


def _is_usable_source_text_value(value: str) -> bool:
    cleaned = value.strip()
    if not cleaned:
        return False
    if len(cleaned) < 24:
        return False
    alpha_num = sum(1 for ch in cleaned if ch.isalnum())
    if alpha_num < max(12, int(len(cleaned) * 0.2)):
        return False
    lines = [line for line in cleaned.splitlines() if line.strip()]
    if lines and len(lines) >= 10:
        short_ratio = sum(1 for line in lines if len(line.strip()) <= 2) / len(lines)
        if short_ratio > 0.75:
            return False
    return True


def _junk_ratio(text: str) -> float:
    cleaned = text.strip()
    if not cleaned:
        return 0.0
    suspicious = 0
    non_whitespace_chars = 0
    for ch in cleaned:
        if not ch.isspace():
            non_whitespace_chars += 1
        if ch == "\uFFFD":
            suspicious += 1
            continue
        code = ord(ch)
        if code < 32 and ch not in ("\n", "\r", "\t"):
            suspicious += 1
    if non_whitespace_chars <= 0:
        return 0.0
    return suspicious / float(non_whitespace_chars)


def classify_extracted_text_quality(text: str) -> dict[str, object]:
    extracted = text or ""
    cleaned = extracted.strip()
    extracted_char_count = len(cleaned)
    lines = [line.strip() for line in extracted.splitlines() if line.strip()]
    line_count = len(lines)
    line_lengths = [len(line) for line in lines]
    median_line_len = float(median(line_lengths)) if line_lengths else 0.0
    newline_ratio = extracted.count("\n") / float(max(1, len(extracted)))

    normalized_lines = [" ".join(line.split()).lower() for line in lines]
    top_line_repeat_ratio = 0.0
    if normalized_lines:
        counts = Counter(normalized_lines)
        top_line_repeat_ratio = max(counts.values()) / float(len(normalized_lines))

    short_line_ratio = 0.0
    if line_count > 0:
        short_line_ratio = sum(1 for line in lines if len(line) <= 2) / float(line_count)

    junk_ratio = _junk_ratio(extracted)
    direct_text_usable = _is_usable_source_text_value(extracted)
    char_too_short = extracted_char_count < MIN_CHARS_REQUIRED
    if char_too_short and direct_text_usable and line_count <= HELPFUL_EXEMPT_MAX_LINES:
        # Keep auto mode conservative on OCR cost: short-but-readable extracts stay direct text.
        char_too_short = False
    ocr_required = (
        char_too_short
        or junk_ratio >= MAX_JUNK_RATIO_REQUIRED
        or not direct_text_usable
    )

    signals: list[str] = []
    if not ocr_required:
        if (
            line_count >= SIGNAL_FRAGMENTED_MIN_LINES
            and median_line_len <= float(SIGNAL_FRAGMENTED_MAX_MEDIAN_LINE_LEN)
        ):
            signals.append("fragmented_lines")
        if line_count >= SIGNAL_REPEAT_MIN_LINES and top_line_repeat_ratio >= SIGNAL_REPEAT_MIN_RATIO:
            signals.append("repetition_dominance")
        if extracted_char_count >= SIGNAL_NEWLINE_MIN_CHARS and newline_ratio >= SIGNAL_NEWLINE_MIN_RATIO:
            signals.append("extreme_newline_ratio")
        if line_count >= SIGNAL_SHORTLINES_MIN_LINES and short_line_ratio >= SIGNAL_SHORTLINES_MIN_RATIO:
            signals.append("many_very_short_lines")

    ocr_helpful = len(signals) >= HELPFUL_MIN_SIGNAL_COUNT
    if not ocr_required and extracted_char_count <= HELPFUL_EXEMPT_MAX_CHARS and line_count <= HELPFUL_EXEMPT_MAX_LINES:
        ocr_helpful = False

    return {
        "extracted_char_count": int(extracted_char_count),
        "line_count": int(line_count),
        "median_line_len": float(median_line_len),
        "newline_ratio": float(newline_ratio),
        "top_line_repeat_ratio": float(top_line_repeat_ratio),
        "junk_ratio": float(junk_ratio),
        "signals": list(signals),
        "ocr_required": bool(ocr_required),
        "ocr_helpful": bool(ocr_helpful),
    }


def _ocr_track_for_target(target_lang: TargetLang) -> str:
    return "ar" if target_lang == TargetLang.AR else "enfr"


def _ocr_source_profile_for_track(track: str) -> str:
    if track == "ar":
        return OCR_SOURCE_PROFILE_AR_TRACK
    return OCR_SOURCE_PROFILE_PT_LATIN


def _ocr_quality_score(extraction_quality: dict[str, object]) -> float:
    extracted_chars = int(extraction_quality.get("extracted_char_count", 0) or 0)
    junk_ratio = float(extraction_quality.get("junk_ratio", 0.0) or 0.0)
    ocr_required = bool(extraction_quality.get("ocr_required", False))
    ocr_helpful = bool(extraction_quality.get("ocr_helpful", False))
    signals = extraction_quality.get("signals", [])
    signal_count = len(signals) if isinstance(signals, list) else 0
    char_score = min(1.0, extracted_chars / 420.0)
    junk_penalty = min(0.7, junk_ratio * 2.5)
    signal_penalty = min(0.24, signal_count * 0.06)
    required_penalty = 0.45 if ocr_required else 0.0
    helpful_penalty = 0.12 if ocr_helpful else 0.0
    score = char_score - junk_penalty - signal_penalty - required_penalty - helpful_penalty
    return round(max(0.0, min(1.0, score)), 4)


def _ocr_failure_category(reason: str | None) -> str:
    lowered = str(reason or "").strip().lower()
    if lowered == "":
        return "none"
    if "not_requested" in lowered:
        return "not_requested"
    if "unavailable" in lowered:
        return "unavailable"
    if "render failed" in lowered:
        return "render_failed"
    if "tesseract execution failed" in lowered or "tesseract exited with code" in lowered:
        return "local_engine_error"
    if "below acceptance threshold" in lowered or "unusable" in lowered:
        return "local_unusable"
    if "empty output" in lowered or "empty_result" in lowered:
        return "empty_result"
    if "recitation" in lowered:
        return "provider_recitation_blocked"
    if "api ocr request failed" in lowered:
        return "api_error"
    if "fallback" in lowered:
        return "fallback_exhausted"
    return "other"


@dataclass(slots=True)
class _InlineGapCandidate:
    prefix_text: str
    suffix_text: str
    prefix_bbox: tuple[float, float, float, float]
    suffix_bbox: tuple[float, float, float, float]
    band_rect: tuple[float, float, float, float]
    gap_width: float
    reasons: tuple[str, ...]


@dataclass(slots=True)
class _ExtractionIntegrityAssessment:
    suspect: bool = False
    reasons: tuple[str, ...] = ()
    vector_gap_count: int = 0
    crop_rect: tuple[float, float, float, float] | None = None
    prefix_text: str = ""
    suffix_text: str = ""


def _normalize_inline_text(text: str) -> str:
    return " ".join(str(text or "").split())


def _block_text(block: object) -> str:
    return str(getattr(block, "text", "") or "")


def _block_bbox(block: object) -> tuple[float, float, float, float]:
    return (
        float(getattr(block, "x0", 0.0) or 0.0),
        float(getattr(block, "y0", 0.0) or 0.0),
        float(getattr(block, "x1", 0.0) or 0.0),
        float(getattr(block, "y1", 0.0) or 0.0),
    )


def _has_amount_value_after_prefix(text: str) -> bool:
    match = _INLINE_AMOUNT_PREFIX_RE.search(text)
    if match is None:
        return False
    trailing = text[match.end() :]
    return bool(_INLINE_AMOUNT_VALUE_RE.search(trailing) or _INLINE_AMOUNT_WORD_RE.search(trailing))


def _looks_like_orphan_amount_tail(text: str) -> bool:
    normalized = _normalize_inline_text(text)
    if normalized == "":
        return False
    if _INLINE_AMOUNT_VALUE_RE.search(normalized):
        return False
    if not _INLINE_AMOUNT_WORD_RE.search(normalized):
        return False
    return bool(_INLINE_AMOUNT_TAIL_RE.search(normalized))


def _build_inline_gap_candidate(ordered: object) -> _InlineGapCandidate | None:
    body_blocks = list(getattr(ordered, "body_blocks", ()) or ())
    if len(body_blocks) < 2:
        return None

    page_width = float(getattr(ordered, "page_width", 0.0) or 0.0)
    best: _InlineGapCandidate | None = None

    for index, prefix_block in enumerate(body_blocks[:-1]):
        prefix_text = _normalize_inline_text(_block_text(prefix_block))
        if not prefix_text or _INLINE_AMOUNT_PREFIX_RE.search(prefix_text) is None:
            continue
        if _has_amount_value_after_prefix(prefix_text):
            continue

        prefix_bbox = _block_bbox(prefix_block)
        for suffix_block in body_blocks[index + 1 : index + 4]:
            suffix_text = _normalize_inline_text(_block_text(suffix_block))
            if not _looks_like_orphan_amount_tail(suffix_text):
                continue

            suffix_bbox = _block_bbox(suffix_block)
            vertical_delta = abs(suffix_bbox[1] - prefix_bbox[1])
            gap_width = max(0.0, suffix_bbox[0] - prefix_bbox[2])
            wrapped_line_gap = suffix_bbox[0] <= prefix_bbox[2] and suffix_bbox[1] >= prefix_bbox[1]
            max_vertical_delta = (
                _INLINE_WRAPPED_LINE_MAX_VERTICAL_DELTA
                if wrapped_line_gap
                else _INLINE_GAP_MAX_VERTICAL_DELTA
            )
            if vertical_delta > max_vertical_delta:
                continue
            if not wrapped_line_gap and page_width > 0.0 and gap_width < (page_width * _INLINE_GAP_MIN_WIDTH_RATIO):
                continue

            band_x1 = max(prefix_bbox[2], suffix_bbox[2]) + 12.0
            band_reasons = ["dangling_amount_clause", "orphan_amount_tail", "adjacent_block_gap"]
            if wrapped_line_gap:
                band_x1 = max(
                    band_x1,
                    (page_width - 12.0) if page_width > 0.0 else band_x1,
                )
                band_reasons.append("wrapped_line_gap")
            candidate = _InlineGapCandidate(
                prefix_text=_block_text(prefix_block),
                suffix_text=_block_text(suffix_block),
                prefix_bbox=prefix_bbox,
                suffix_bbox=suffix_bbox,
                band_rect=(
                    max(0.0, min(prefix_bbox[0], suffix_bbox[0]) - 12.0),
                    max(0.0, min(prefix_bbox[1], suffix_bbox[1]) - 8.0),
                    band_x1,
                    max(prefix_bbox[3], suffix_bbox[3]) + 8.0,
                ),
                gap_width=gap_width,
                reasons=tuple(band_reasons),
            )
            if best is None or candidate.gap_width > best.gap_width:
                best = candidate
            break

    return best


def _count_vector_gap_drawings(
    pdf_path: Path,
    *,
    page_number: int,
    band_rect: tuple[float, float, float, float],
) -> int:
    try:
        import fitz

        with fitz.open(pdf_path) as doc:
            page = doc.load_page(page_number - 1)
            clip = fitz.Rect(*band_rect) & page.rect
            if clip.is_empty or clip.width <= 1 or clip.height <= 1:
                return 0
            count = 0
            for drawing in page.get_drawings():
                rect = drawing.get("rect")
                if rect is None:
                    continue
                draw_rect = fitz.Rect(rect)
                if draw_rect.is_empty or not draw_rect.intersects(clip):
                    continue
                if draw_rect.width > max(clip.width * 0.9, page.rect.width * 0.25):
                    continue
                if draw_rect.height > max(clip.height * 1.5, page.rect.height * 0.1):
                    continue
                count += 1
            return count
    except Exception:
        return 0


def _assess_extraction_integrity(
    *,
    pdf_path: Path,
    page_number: int,
    target_lang: TargetLang,
    ordered: object,
) -> _ExtractionIntegrityAssessment:
    if target_lang not in (TargetLang.EN, TargetLang.FR):
        return _ExtractionIntegrityAssessment()
    if not is_pdf_source(pdf_path):
        return _ExtractionIntegrityAssessment()

    candidate = _build_inline_gap_candidate(ordered)
    if candidate is None:
        return _ExtractionIntegrityAssessment()

    vector_gap_count = _count_vector_gap_drawings(
        pdf_path,
        page_number=page_number,
        band_rect=candidate.band_rect,
    )
    reasons = list(candidate.reasons)
    strong_textual_candidate = "wrapped_line_gap" in reasons
    if vector_gap_count >= _INLINE_GAP_VECTOR_MIN_COUNT:
        reasons.append("vector_gap_cluster")
    if strong_textual_candidate or vector_gap_count >= _INLINE_GAP_VECTOR_MIN_COUNT:
        return _ExtractionIntegrityAssessment(
            suspect=True,
            reasons=tuple(reasons),
            vector_gap_count=vector_gap_count,
            crop_rect=candidate.band_rect,
            prefix_text=str(candidate.prefix_text or ""),
            suffix_text=str(candidate.suffix_text or ""),
        )

    return _ExtractionIntegrityAssessment(
        suspect=False,
        reasons=tuple(reasons),
        vector_gap_count=vector_gap_count,
        crop_rect=candidate.band_rect,
        prefix_text=str(candidate.prefix_text or ""),
        suffix_text=str(candidate.suffix_text or ""),
    )


def _merge_recovered_inline_text(
    extracted_text: str,
    *,
    prefix_text: str,
    suffix_text: str,
    recovered_text: str,
) -> str | None:
    prefix = str(prefix_text or "")
    suffix = str(suffix_text or "")
    if prefix == "" or suffix == "":
        return None

    cleaned_recovered = _normalize_inline_text(recovered_text)
    if cleaned_recovered == "":
        return None
    if _INLINE_AMOUNT_VALUE_RE.search(cleaned_recovered) is None and _INLINE_AMOUNT_WORD_RE.search(cleaned_recovered) is None:
        return None

    start_index = extracted_text.find(prefix)
    if start_index < 0:
        return None
    end_index = extracted_text.find(suffix, start_index + len(prefix))
    if end_index < 0:
        return None
    end_index += len(suffix)

    normalized_prefix = _normalize_inline_text(prefix)
    normalized_suffix = _normalize_inline_text(suffix)
    normalized_recovered = _normalize_inline_text(cleaned_recovered)

    if normalized_prefix and normalized_suffix and normalized_prefix in normalized_recovered and normalized_suffix in normalized_recovered:
        replacement = cleaned_recovered
    else:
        replacement = f"{prefix.rstrip()} {cleaned_recovered.strip()} {suffix.lstrip()}".strip()

    merged = extracted_text[:start_index] + replacement + extracted_text[end_index:]
    if len(_normalize_inline_text(merged)) < len(_normalize_inline_text(extracted_text)):
        return None
    return merged


def _derive_cancel_halt_reason(run_state: RunState) -> str:
    saw_transport_retry = False
    for key in sorted(run_state.pages.keys(), key=lambda item: int(str(item)) if str(item).isdigit() else str(item)):
        page = run_state.pages.get(str(key))
        if not isinstance(page, dict):
            continue
        if not bool(page.get("cancel_requested_before_failure", False)):
            continue
        exception_class = str(page.get("exception_class", "") or "").strip()
        if exception_class == "APITimeoutError":
            return "cancelled_after_request_timeout"
        try:
            transport_retries = int(page.get("transport_retries_count", 0) or 0)
        except Exception:
            transport_retries = 0
        if transport_retries > 0:
            saw_transport_retry = True
    if saw_transport_retry:
        return "cancelled_during_transport_retry"
    return "cancelled_by_user"


def _credential_source_payload(result: TranslationAuthTestResult) -> dict[str, str]:
    source = result.credential_source
    if source is None:
        return {
            "kind": "missing",
            "name": "",
        }
    return source.to_payload()


def _translation_auth_failure_context_from_result(result: TranslationAuthTestResult) -> dict[str, Any]:
    return {
        "scope": "preflight",
        "page_number": None,
        "error": "authentication_failure",
        "status_code": result.status_code,
        "exception_class": result.exception_class or ("AuthenticationError" if result.status == "unauthorized" else ""),
        "retry_reason": "",
        "validator_defect_reason": "",
        "ar_violation_kind": "",
        "ar_violation_samples": [],
        "request_type": "preflight",
        "request_timeout_budget_seconds": 0.0,
        "request_elapsed_before_failure_seconds": 0.0,
        "cancel_requested_before_failure": False,
        "credential_source": _credential_source_payload(result),
        "message": result.message,
    }


class TranslationWorkflow:
    def __init__(
        self,
        *,
        client: OpenAIResponsesClient | None = None,
        log_callback: Callable[[str], None] | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        translation_protocol: str | None = None,
        gui_settings: Mapping[str, Any] | None = None,
        accounting_factory: Callable[..., Any] | None = None,
        accounting_policy: Any | None = None,
        acceptance_continuation: Any | None = None,
        environment_loader: Callable[[], None] | None = None,
        ocr_engine_factory: Callable[..., OCREngine] | None = None,
        reviewed_source_context: Any | None = None,
        ordinary_auto_layout_policy: str | None = None,
    ) -> None:
        # One internal opt-in reaches browser/CLI/queue/Qt without new payloads.
        if reviewed_source_context is not None:
            from .ordinary_reviewed_source import OrdinaryReviewedSourceContext, OrdinaryReviewedSourceError
            if type(reviewed_source_context) is not OrdinaryReviewedSourceContext:
                raise OrdinaryReviewedSourceError("ordinary_source_review_invalid_context")
            if acceptance_continuation is not None or translation_protocol not in (None, "legal_blocks_v2"):
                raise OrdinaryReviewedSourceError("ordinary_source_review_conflicting_context")
            translation_protocol = "legal_blocks_v2"
        requested = resolve_translation_protocol(translation_protocol)
        from .ordinary_auto_layout import valid_automatic_layout_policy
        if ordinary_auto_layout_policy is not None and not valid_automatic_layout_policy(ordinary_auto_layout_policy):
            raise ValueError("Unsupported ordinary automatic layout policy.")
        if ordinary_auto_layout_policy is not None and (requested != "legacy_text_v1" or reviewed_source_context is not None):
            raise ValueError("Ordinary automatic layout requires an ordinary legacy translation run.")
        self._ordinary_auto_layout_policy = ordinary_auto_layout_policy
        self._ordinary_acronym_sources = ()
        self._reviewed_source_context = reviewed_source_context
        self._gui_settings = None if gui_settings is None else deepcopy(dict(gui_settings))
        self._effective_gui_settings: dict[str, Any] = {}
        self._credential_source_payload: dict[str, str] = {"kind": "not_evaluated", "name": ""}
        self._accounting_factory = accounting_factory
        from .accounting_policy import OrdinaryAccountingPolicy, ordinary_accounting_policy
        if accounting_policy is not None and not isinstance(accounting_policy, OrdinaryAccountingPolicy):
            raise TypeError("accounting_policy must be an immutable OrdinaryAccountingPolicy.")
        self._accounting_policy_explicit = accounting_policy is not None
        self._accounting_policy = accounting_policy or ordinary_accounting_policy()
        self._acceptance_continuation = acceptance_continuation
        self._environment_loader = environment_loader
        self._ocr_engine_factory = ocr_engine_factory
        self._dispatch_accounting = None
        self._explicit_translation_protocol = translation_protocol
        self._configured_translation_protocol = requested
        self._translation_protocol = requested
        self._structured_run = None
        self._last_structural_advisory: dict[str, Any] | None = None
        self._last_gemini_semantic_review: Any | None = None
        self._provided_client = client
        self._translation_provider = (
            client_provider(client)
            if is_translation_client(client)
            else DEFAULT_TRANSLATION_PROVIDER
        )
        self._translation_model = (
            client.model
            if is_translation_client(client)
            else default_translation_model(self._translation_provider)
        )
        self._log_callback = log_callback
        self._progress_callback = progress_callback
        self._cancel_event = threading.Event()

        self._last_config: RunConfig | None = None
        self._last_paths: RunPaths | None = None
        self._last_state: RunState | None = None
        self._event_collector: RunEventCollector | None = None
        self._run_stage_timings_ms: dict[str, float] = {}
        self._diagnostics_admin_mode = False
        self._glossary_diagnostics: Any | None = None
        self._ocr_provider_configured = False
        self._ocr_preflight_checked = False
        self._ocr_unavailable_warned = False
        self._ocr_unavailable_lock = threading.Lock()
        self._ocr_engine_lock = threading.Lock()
        self._ocr_required_engine: OCREngine | None = None
        self._ocr_helpful_engine: OCREngine | None = None
        self._ocr_required_engine_checked = False
        self._ocr_helpful_engine_checked = False
        self._prompt_glossaries_by_lang: dict[str, list[GlossaryEntry]] = normalize_glossaries(
            {},
            supported_target_langs(),
        )
        self._enabled_glossary_tiers_by_lang: dict[str, list[int]] = normalize_enabled_tiers_by_target_lang(
            {},
            supported_target_langs(),
        )
        self._prompt_addendum_by_lang: dict[str, str] = {lang: "" for lang in supported_target_langs()}
        self._budget_pre_run_packet: dict[str, Any] | None = None
        self._budget_post_run_packet: dict[str, Any] | None = None
        self._budget_decision: str = "n/a"
        self._budget_decision_reason: str = ""
        self._cost_estimation_status: str = "unavailable"
        self._cost_profile_id: str = "default_local"
        self._budget_cap_usd: float | None = None
        self._advisor_recommendation_applied: bool | None = None
        self._translation_timeout_text_seconds = float(DEFAULT_TRANSLATION_TIMEOUT_TEXT_SECONDS)
        self._translation_timeout_image_seconds = float(DEFAULT_TRANSLATION_TIMEOUT_IMAGE_SECONDS)

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self, config: RunConfig) -> RunSummary:
        config = self._normalize_config(config)
        self._validate_config(config)
        if self._reviewed_source_context is not None and not config.keep_intermediates:
            from .ordinary_reviewed_source import OrdinaryReviewedSourceError
            raise OrdinaryReviewedSourceError("ordinary_source_review_requires_retained_evidence")
        if self._reviewed_source_context is not None:
            from .source_document import source_has_browser_pdf_bundle
            if not source_has_browser_pdf_bundle(config.pdf_path):
                from .ordinary_reviewed_source import OrdinaryReviewedSourceError
                raise OrdinaryReviewedSourceError("ordinary_source_review_full_browser_source_required")
        paths = build_run_paths(config.output_dir, config.pdf_path, config.target_lang,
                                gmail_batch_context=config.gmail_batch_context)
        output_preprobed = config.resume is False and not os.path.lexists(paths.run_dir)
        if output_preprobed:
            # A denied fresh-run probe must not leave a run directory or lock.
            # Existing runs, including source-review claims, keep their locked
            # evidence-before-probe path below.
            self._require_writable_run_output_dir(config.output_dir)
        with self._run_workspace_scope(config, create=True) as (root, retained_state):
            if output_preprobed and (retained_state is not None
                    or {entry.name for entry in root.iterdir()} != {".run_workspace.lock"}):
                raise ValueError("New run folder was populated during output preflight; preserve it and resume or choose another output folder.")
            if retained_state is not None and config.resume:
                ordinary_identity = (self._reviewed_source_context.identity
                                     if self._reviewed_source_context is not None else None)
                if retained_state.settings.get("ordinary_source_review") != ordinary_identity:
                    from .ordinary_reviewed_source import OrdinaryReviewedSourceError
                    raise OrdinaryReviewedSourceError("ordinary_source_review_resume_context_changed")
            if output_preprobed:
                return self._run_locked(config, output_preprobed=True)
            return self._run_locked(config)

    def _run_locked(self, config: RunConfig, *, output_preprobed: bool = False) -> RunSummary:
        run_started_perf = time.perf_counter()
        self._translation_protocol = self._configured_translation_protocol
        self._structured_run = None
        self._last_structural_advisory = None
        self._cancel_event.clear()
        self._dispatch_accounting = None
        self._credential_source_payload = {"kind": "not_evaluated", "name": ""}
        self._last_config = None
        self._last_paths = None
        self._last_state = None
        self._event_collector = None
        self._run_stage_timings_ms = {}
        self._ocr_provider_configured = False
        self._ocr_preflight_checked = False
        self._ocr_unavailable_warned = False
        self._ocr_required_engine = None
        self._ocr_helpful_engine = None
        self._ocr_required_engine_checked = False
        self._ocr_helpful_engine_checked = False
        self._budget_pre_run_packet = None
        self._budget_post_run_packet = None
        self._budget_decision = "n/a"
        self._budget_decision_reason = ""
        self._cost_estimation_status = "unavailable"
        self._cost_profile_id = "default_local"
        self._budget_cap_usd = None
        self._advisor_recommendation_applied = None
        self._last_gemini_semantic_review = None
        self._translation_timeout_text_seconds = float(DEFAULT_TRANSLATION_TIMEOUT_TEXT_SECONDS)
        self._translation_timeout_image_seconds = float(DEFAULT_TRANSLATION_TIMEOUT_IMAGE_SECONDS)

        self._cost_profile_id = normalize_cost_profile_id(config.cost_profile_id)
        self._budget_cap_usd = config.budget_cap_usd
        self._advisor_recommendation_applied = (
            config.advisor_recommendation_applied
            if isinstance(config.advisor_recommendation_applied, bool)
            else None
        )
        gui_settings = load_gui_settings() if self._gui_settings is None else deepcopy(self._gui_settings)
        if is_translation_client(self._provided_client):
            self._translation_provider = client_provider(self._provided_client)
            self._translation_model = self._provided_client.model
        elif self._provided_client is not None:
            self._translation_provider = client_provider(self._provided_client)
            self._translation_model = str(
                getattr(self._provided_client, "model", "") or default_translation_model(self._translation_provider)
            )
        elif config.translation_provider is not None:
            self._translation_provider = normalize_translation_provider(config.translation_provider).value
            self._translation_model = (
                (config.translation_model or "").strip()
                or str(gui_settings.get("translation_model", "") or "").strip()
                or default_translation_model(self._translation_provider)
            )
        else:
            raw_provider = gui_settings.get("translation_provider")
            if raw_provider:
                self._translation_provider = normalize_translation_provider(raw_provider).value
            elif self._accounting_policy_explicit and self._gui_settings is not None:
                self._translation_provider = "openai"
            else:
                self._translation_provider = DEFAULT_TRANSLATION_PROVIDER
            self._translation_model = (
                (config.translation_model or "").strip()
                or str(gui_settings.get("translation_model", "") or "").strip()
                or default_translation_model(self._translation_provider)
            )
        self._hydrate_request_settings(config=config, gui_settings=gui_settings)
        self._last_config = config
        self._diagnostics_admin_mode = bool(config.diagnostics_admin_mode)

        if self._reviewed_source_context is None:
            started = time.perf_counter()
            (self._environment_loader if self._environment_loader is not None else load_environment)()
            self._run_stage_timings_ms["load_environment"] = round((time.perf_counter() - started) * 1000.0, 3)
        if not config.keep_intermediates:
            self._log(
                "keep_intermediates is OFF: pages/images will be deleted after successful export; "
                "resume/rebuild will not be available."
            )
        context_text, context_hash = self._resolve_context(config)

        started = time.perf_counter()
        total_pages = get_page_count(config.pdf_path)
        self._run_stage_timings_ms["get_page_count"] = round((time.perf_counter() - started) * 1000.0, 3)
        started = time.perf_counter()
        selected_pages = resolve_page_selection(
            total_pages,
            config.start_page,
            config.end_page,
            config.max_pages,
        )
        self._run_stage_timings_ms["resolve_page_selection"] = round((time.perf_counter() - started) * 1000.0, 3)
        if not selected_pages:
            raise ValueError("No pages selected for translation.")
        selection_start_page = selected_pages[0]
        selection_end_page = selected_pages[-1]
        selection_page_count = len(selected_pages)
        max_pages_effective = selection_page_count

        pdf_fingerprint = sha256_of_file(config.pdf_path)
        paths, existing_state = self._resolve_paths_for_run(config)
        ordinary_source_identity = (self._reviewed_source_context.identity
                                    if self._reviewed_source_context is not None else None)
        if (existing_state is not None and config.resume
                and existing_state.settings.get("ordinary_source_review") != ordinary_source_identity):
            from .ordinary_reviewed_source import OrdinaryReviewedSourceError
            raise OrdinaryReviewedSourceError("ordinary_source_review_resume_context_changed")
        if (
            self._explicit_translation_protocol is None
            and "LEGALPDF_TRANSLATION_PROTOCOL" not in os.environ
            and self._reviewed_source_context is None
            and self._acceptance_continuation is None
            and self._ordinary_auto_layout_policy is None
        ):
            if config.resume and existing_state is not None:
                saved_proto = str(existing_state.settings.get("translation_protocol") or "legacy_text_v1")
                if saved_proto == GEMINI_STRUCTURAL_PROTOCOL:
                    self._translation_protocol = GEMINI_STRUCTURAL_PROTOCOL
            elif self._translation_provider == "gemini":
                if self._provided_client is None or isinstance(self._provided_client, GeminiInteractionsClient):
                    self._translation_protocol = GEMINI_STRUCTURAL_PROTOCOL
        if self._translation_protocol == "legal_blocks_v2":
            from .new_translation_blocks import NewTranslationBlocks
            self._structured_run = NewTranslationBlocks(self, config, selected_pages,
                source_hash=pdf_fingerprint, context_hash=context_hash)
            # Reject mismatched/edited/incomplete evidence before artifact writes,
            # authentication or any extraction/OCR/translation request.
            if existing_state is not None:
                reason = resume_incompatibility_reason(existing_state, config=config, paths=paths,
                    pdf_fingerprint=pdf_fingerprint, context_hash=context_hash,
                    selection_start_page=selection_start_page, selection_end_page=selection_end_page,
                    selection_page_count=selection_page_count, max_pages_effective=max_pages_effective,
                    **self._checkpoint_v2_compat_kwargs(
                        config,
                        selected_page_count=selection_page_count,
                    ),
                    protocol_identity=self._structured_run.identity,
                    ordinary_source_review=ordinary_source_identity)
                if reason:
                    raise ValueError(f"Structured checkpoint is incompatible: {reason}")
                recovered = recover_structured_commits(existing_state, paths, protocol_identity=self._structured_run.identity)
                self._require_writable_run_output_dir(config.output_dir)
                if recovered:
                    save_run_state_atomic(paths.run_state_path, existing_state)
        if self._reviewed_source_context is not None:
            # Actual reviewed source and resume identity have passed before any
            # credential loading, accountant construction or authentication.
            started = time.perf_counter()
            (self._environment_loader if self._environment_loader is not None else load_environment)()
            self._run_stage_timings_ms["load_environment"] = round((time.perf_counter() - started) * 1000.0, 3)
        if not output_preprobed and (self._structured_run is None or existing_state is None):
            self._require_writable_run_output_dir(config.output_dir)
        ensure_run_dirs(paths)
        self._last_paths = paths
        self._event_collector = RunEventCollector(run_dir=paths.run_dir, enabled=self._diagnostics_admin_mode)
        self._record_event(
            event_type="run_started",
            stage="run",
            details={
                "run_id": paths.run_started_at,
                "pdf_name": config.pdf_path.name,
                "target_lang": config.target_lang.value,
                "selection_start_page": selection_start_page,
                "selection_end_page": selection_end_page,
                "selection_page_count": selection_page_count,
                "max_pages_effective": max_pages_effective,
                "resume": bool(config.resume),
                "image_mode": config.image_mode.value,
                "ocr_mode": config.ocr_mode.value,
                "ocr_engine": config.ocr_engine.value,
                "keep_intermediates": bool(config.keep_intermediates),
                "strip_bidi_controls": bool(config.strip_bidi_controls),
            },
        )

        run_state = self._load_or_initialize_run_state(
            config=config,
            paths=paths,
            existing_state=existing_state,
            pdf_fingerprint=pdf_fingerprint,
            context_hash=context_hash,
            context_text=context_text,
            total_pages=total_pages,
            selected_pages=selected_pages,
            selection_start_page=selection_start_page,
            selection_end_page=selection_end_page,
            selection_page_count=selection_page_count,
            max_pages_effective=max_pages_effective,
        )
        self._initialize_dispatch_accounting(config=config, paths=paths, run_state=run_state,
            resuming_existing=bool(config.resume and existing_state is not None))
        run_state.run_status = "running"
        run_state.final_docx_path_abs = None
        run_state.failure_context = {}
        run_state.finished_at = None
        save_run_state_atomic(paths.run_state_path, run_state)
        self._last_state = run_state

        from .checkpoint import ordinary_semantic_audit_recipe
        semantic_recipe = ordinary_semantic_audit_recipe(run_state.settings)
        self._record_event(
            event_type="run_state_ready",
            stage="checkpoint",
            details={
                "run_state_path": str(paths.run_state_path),
                "done_count": int(run_state.done_count),
                "failed_count": int(run_state.failed_count),
                "pending_count": int(run_state.pending_count),
            },
        )

        self._glossary_diagnostics = None
        if self._diagnostics_admin_mode:
            from .glossary_diagnostics import GlossaryDiagnosticsAccumulator
            self._glossary_diagnostics = GlossaryDiagnosticsAccumulator(total_pages=selection_page_count)
            self._glossary_diagnostics.set_cg_entries(
                self._prompt_glossaries_by_lang.get(config.target_lang.value, [])
            )

        if self._structured_run is not None:
            instructions = self._structured_run.instructions
        elif self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL:
            from .gemini_structural_schema import build_structural_system_instructions
            instructions = build_structural_system_instructions(config.target_lang)
        else:
            instructions = load_system_instructions(config.target_lang)
        self._system_instructions_text = instructions

        if self._diagnostics_admin_mode:
            from .translation_diagnostics import (
                emit_run_config_event,
                system_instructions_hash as _si_hash,
            )
            _gl_entries = self._prompt_glossaries_by_lang.get(config.target_lang.value, [])
            _gl_tiers = str(self._enabled_glossary_tiers_by_lang.get(config.target_lang.value, [1, 2]))
            emit_run_config_event(
                self._event_collector,
                model=self._translation_model,
                system_instructions_hash=_si_hash(instructions),
                image_mode=config.image_mode.value,
                ocr_mode=config.ocr_mode.value,
                strip_bidi_controls=config.strip_bidi_controls,
                effort_policy=config.effort_policy.value,
                glossary_entries_count=len(_gl_entries),
                glossary_tiers=_gl_tiers,
                target_lang=config.target_lang.value,
                effort_resolved=self._resolve_effort_policy_label(config),
                page_breaks=config.page_breaks,
                workers=config.workers,
                resume=config.resume,
                keep_intermediates=getattr(config, "keep_intermediates", True),
            )

        state_lock = threading.Lock()
        failed_page: int | None = None
        failed_page_metadata: dict[str, Any] = {}
        compliance_failure = False
        authentication_failure = False
        source_unavailable = False
        source_image_unavailable = False
        halt_reason: str | None = None

        thread_local = threading.local()
        provided_client = self._provided_client
        # Reviewed browser jobs defer client construction until source checks.
        # Keep the same saved transport policy as the eager browser constructor.
        ordinary_client_options = ({
            "max_transport_retries": int(4 if gui_settings.get("perf_max_transport_retries", 4) is None
                                         else gui_settings.get("perf_max_transport_retries", 4)),
            "backoff_cap_seconds": float(gui_settings.get("perf_backoff_cap_seconds", 12.0) or 12.0),
        } if self._reviewed_source_context is not None else {})
        if semantic_recipe is not None and provided_client is None:
            ordinary_client_options["model"] = semantic_recipe["model"]

        def _build_default_client():
            timeout_val = max(
                self._translation_timeout_text_seconds,
                self._translation_timeout_image_seconds,
            )
            if self._translation_provider == "gemini":
                gemini_options = dict(ordinary_client_options)
                gemini_options.setdefault("model", self._translation_model)
                return GeminiInteractionsClient(
                    request_timeout_seconds=timeout_val,
                    logger=self._log,
                    **gemini_options,
                )
            return OpenAIResponsesClient(
                request_timeout_seconds=timeout_val,
                logger=self._log,
                **ordinary_client_options,
            )

        def _get_thread_client() -> Any:
            cached = getattr(thread_local, "client", None)
            if is_translation_client(cached):
                return cached
            if provided_client is not None and not is_translation_client(provided_client):
                return provided_client
            if is_translation_client(provided_client):
                client_instance = provided_client.clone(logger=self._log)
            else:
                client_instance = _build_default_client()
            thread_local.client = client_instance
            return client_instance

        def _get_semantic_client():
            client = _get_thread_client()
            if semantic_recipe is not None and "semantic_review_model_policy" in semantic_recipe:
                from .semantic_review_model_policy import effective_model
                if not is_translation_client(client):
                    raise SemanticIntegrationError("dedicated_review_client_required")
                return client.for_semantic_review(model=effective_model(semantic_recipe))
            return client

        pending_pages: list[int] = []
        for page_number in selected_pages:
            if (self._acceptance_continuation is not None
                    and page_number not in self._acceptance_continuation.dispatch_pages):
                continue
            page_state = run_state.pages.get(str(page_number))
            if config.resume and page_state and page_state.get("status") == PageStatus.DONE.value:
                self._log(f"page={page_number} image_used=False retry_used=False status=skipped")
                self._record_event(
                    event_type="page_skipped_resume",
                    stage="page",
                    page_index=page_number,
                    decisions={"reason": "already_done"},
                )
                continue
            pending_pages.append(page_number)

        self._budget_pre_run_packet = self._build_budget_pre_run_packet(
            config=config,
            selected_pages=selected_pages,
            selected_pages_count=selection_page_count,
        )
        raw_primary_est = self._budget_pre_run_packet.get("estimated_cost_usd")
        primary_lower_bound = (
            float(raw_primary_est) if isinstance(raw_primary_est, (int, float)) else None
        )
        if (
            (semantic_recipe is not None and "semantic_review_model_policy" in semantic_recipe)
            or (
                self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL
                and normalize_gemini_semantic_review_policy(config.gemini_semantic_review_policy) != "fast_structural_only"
            )
        ):
            self._budget_pre_run_packet.update(
                estimated_cost_usd=None,
                estimation_status="unavailable",
                estimation_reason="semantic_review_not_forecast",
                pricing_explanation="The primary-only forecast excludes semantic review. "
                "Native dispatch accounting measures the full bill.",
            )
            if primary_lower_bound is not None:
                self._budget_pre_run_packet["primary_only_lower_bound_usd"] = primary_lower_bound
        self._cost_estimation_status = str(self._budget_pre_run_packet.get("estimation_status", "unavailable") or "unavailable")
        pre_run_estimated_cost = self._budget_pre_run_packet.get("estimated_cost_usd")
        if isinstance(pre_run_estimated_cost, (int, float)):
            pre_run_cost_value: float | None = float(pre_run_estimated_cost)
        else:
            pre_run_cost_value = None
        decision_cost_value = pre_run_cost_value
        if (
            decision_cost_value is None
            and primary_lower_bound is not None
            and config.budget_cap_usd is not None
            and primary_lower_bound > float(config.budget_cap_usd)
        ):
            # Adding semantic review can only increase total spend above the primary-only lower bound.
            decision_cost_value = primary_lower_bound
            pre_run_cost_value = primary_lower_bound
        decision = evaluate_budget_decision(
            budget_cap_usd=config.budget_cap_usd,
            estimated_cost_usd=decision_cost_value,
            budget_on_exceed=config.budget_on_exceed,
        )
        self._budget_decision = decision.decision
        self._budget_decision_reason = decision.reason

        self._record_event(
            event_type="run_budget_preflight",
            stage="run",
            counters={
                "selected_pages_count": int(selection_page_count),
                "sample_pages_count": int(self._budget_pre_run_packet.get("sample_pages_count", 0) or 0),
                "estimated_total_tokens": int(self._budget_pre_run_packet.get("estimated_total_tokens", 0) or 0),
            },
            decisions={
                "cost_profile_id": self._cost_profile_id,
                "cost_estimation_status": self._cost_estimation_status,
                "budget_cap_configured": config.budget_cap_usd is not None,
                "budget_on_exceed": config.budget_on_exceed.value,
                "budget_decision": self._budget_decision,
                "budget_decision_reason": self._budget_decision_reason,
            },
            details={
                "estimated_cost_usd": pre_run_cost_value,
                "budget_cap_usd": config.budget_cap_usd,
                "pricing_source": self._budget_pre_run_packet.get("pricing_source"),
                "pricing_explanation": self._budget_pre_run_packet.get("pricing_explanation"),
            },
        )

        if self._budget_decision == "warn":
            self._log(
                "Budget preflight warning: estimated cost exceeds configured cap "
                f"(estimate={pre_run_cost_value}, cap={config.budget_cap_usd}). Continuing by policy."
            )
        elif self._budget_decision == "n/a" and config.budget_cap_usd is not None:
            self._log(
                "Budget preflight unavailable: estimate could not be computed with configured cap; "
                "continuing by policy."
            )
        elif self._budget_decision == "block":
            with state_lock:
                run_state.run_status = "budget_blocked"
                run_state.finished_at = self._utc_now()
                run_state.final_docx_path_abs = None
                run_state.halt_reason = "budget_cap_exceeded"
                save_run_state_atomic(paths.run_state_path, run_state)
            self._last_state = run_state
            self._run_stage_timings_ms["run_total"] = round((time.perf_counter() - run_started_perf) * 1000.0, 3)
            run_summary_path = self._write_run_summary(
                config=config,
                paths=paths,
                run_state=run_state,
            )
            self._record_event(
                event_type="run_budget_blocked",
                stage="run",
                error="budget_cap_exceeded",
                details={
                    "estimated_cost_usd": pre_run_cost_value,
                    "budget_cap_usd": config.budget_cap_usd,
                    "decision_reason": self._budget_decision_reason,
                },
            )
            return RunSummary(
                success=False,
                exit_code=1,
                output_docx=None,
                partial_docx=None,
                run_dir=paths.run_dir,
                completed_pages=0,
                failed_page=None,
                error="budget_cap_exceeded",
                run_summary_path=run_summary_path,
            )

        if pending_pages and self._structured_run is not None:
            self._structured_run.prepare_native_evidence()
        if pending_pages and not self._cancel_event.is_set():
            auth_result: TranslationAuthTestResult | None = None
            if provided_client is None:
                # Resolve once; worker clones must not re-read ambient credentials.
                try:
                    provided_client = _build_default_client()
                except ValueError:
                    provider_label = provider_display_name(self._translation_provider)
                    auth_result = TranslationAuthTestResult(ok=False, status="missing",
                        message=f"{provider_label} translation credentials are not configured.", credential_source=None)
            if provided_client is not None and hasattr(provided_client, "local_credential_preflight"):
                maybe_result = provided_client.local_credential_preflight()
                if isinstance(maybe_result, TranslationAuthTestResult):
                    auth_result = maybe_result
            if auth_result is not None:
                self._credential_source_payload = (auth_result.credential_source.to_payload()
                    if auth_result.credential_source is not None else {"kind": "missing", "name": ""})
            if auth_result is not None and not auth_result.ok and auth_result.status in {"missing", "unauthorized"}:
                authentication_failure = True
                failure_context = _translation_auth_failure_context_from_result(auth_result)
                provider_label = provider_display_name(self._translation_provider)
                halt_reason = f"{provider_label} translation authentication failed before page processing."
                self._log(
                    "translate_auth_preflight "
                    f"status={auth_result.status} "
                    f"credential_source={failure_context['credential_source']} "
                    f"status_code={auth_result.status_code or 'none'} "
                    f"exception_class={auth_result.exception_class or 'none'}"
                )
                self._record_event(
                    event_type="translate_auth_preflight_failed",
                    stage="run",
                    error="authentication_failure",
                    details={
                        "status": auth_result.status,
                        "status_code": auth_result.status_code,
                        "exception_class": auth_result.exception_class,
                        "credential_source": failure_context["credential_source"],
                    },
                )
                with state_lock:
                    run_state.run_status = "authentication_failure"
                    run_state.finished_at = self._utc_now()
                    run_state.final_docx_path_abs = None
                    run_state.halt_reason = halt_reason
                    run_state.failure_context = failure_context
                    save_run_state_atomic(paths.run_state_path, run_state)
                self._last_state = run_state
                self._run_stage_timings_ms["run_total"] = round((time.perf_counter() - run_started_perf) * 1000.0, 3)
                run_summary_path = self._write_run_summary(
                    config=config,
                    paths=paths,
                    run_state=run_state,
                )
                return RunSummary(
                    success=False,
                    exit_code=2,
                    output_docx=None,
                    partial_docx=None,
                    run_dir=paths.run_dir,
                    completed_pages=0,
                    failed_page=None,
                    error="authentication_failure",
                    run_summary_path=run_summary_path,
                )

        if run_state.done_count > 0:
            self._progress(run_state.done_count, selection_page_count, f"Resumed {run_state.done_count} page(s)")

        if pending_pages:
            worker_count = max(1, min(6, config.workers, len(pending_pages)))

            def _run_page_task(page_number: int) -> _PageOutcome | None:
                if self._cancel_event.is_set():
                    return None
                local_client = _get_thread_client()
                self._log(f"Processing PDF page {page_number}")
                self._record_event(
                    event_type="page_started",
                    stage="page",
                    page_index=page_number,
                )
                try:
                    from .usage_accounting import accounting_context
                    with accounting_context(self._dispatch_accounting, purpose="translation", page_number=page_number):
                        return self._process_page(
                            client=local_client,
                            config=config,
                            paths=paths,
                            instructions=instructions,
                            context_text=context_text,
                            page_number=page_number,
                            total_pages=total_pages,
                            ocr_engine=None,
                        )
                except Exception as exc:  # noqa: BLE001
                    exception_class = type(exc).__name__
                    status_code = getattr(exc, "status_code", None)
                    if isinstance(status_code, int):
                        self._log(
                            f"Runtime failure on page {page_number}: "
                            f"exception_class={exception_class} status_code={status_code}"
                        )
                    else:
                        self._log(
                            f"Runtime failure on page {page_number}: exception_class={exception_class}"
                        )
                    self._record_event(
                        event_type="page_runtime_exception",
                        stage="page",
                        page_index=page_number,
                        error=f"exception_class={exception_class}",
                        details={"status_code": status_code if isinstance(status_code, int) else None},
                    )
                    return _PageOutcome(
                        status=PageStatus.FAILED,
                        image_used=False,
                        retry_used=False,
                        usage={},
                        error="runtime_failure",
                    )

            futures: dict[Future[_PageOutcome | None], int] = {}
            next_page_idx = 0
            stop_submitting = False
            submitted_count = 0

            def _submit_next(executor: ThreadPoolExecutor) -> bool:
                nonlocal next_page_idx, submitted_count
                if stop_submitting or self._cancel_event.is_set():
                    return False
                if next_page_idx >= len(pending_pages):
                    return False
                page_number = pending_pages[next_page_idx]
                next_page_idx += 1
                if worker_count > 1 and submitted_count > 0:
                    time.sleep(random.uniform(0.0, 0.12))
                future = executor.submit(_run_page_task, page_number)
                futures[future] = page_number
                submitted_count += 1
                return True

            with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="lpt-page") as executor:
                for _ in range(worker_count):
                    if not _submit_next(executor):
                        break

                while futures:
                    if self._cancel_event.is_set():
                        stop_submitting = True
                        for future in list(futures.keys()):
                            if future.cancel():
                                futures.pop(future, None)
                        if not futures:
                            break

                    done_set, _ = wait(set(futures.keys()), return_when=FIRST_COMPLETED)
                    for future in done_set:
                        page_number = futures.pop(future, None)
                        if page_number is None:
                            continue
                        if future.cancelled():
                            continue

                        outcome = future.result()
                        if outcome is None:
                            continue

                        if outcome.status == PageStatus.DONE:
                            self._log(
                                f"page={page_number} image_used={outcome.image_used} "
                                f"retry_used={outcome.retry_used} status=done"
                            )
                            with state_lock:
                                mark_page_done(
                                    run_state,
                                    page_number,
                                    image_used=outcome.image_used,
                                    retry_used=outcome.retry_used,
                                    usage=outcome.usage,
                                    metadata=outcome.page_metadata,
                                    structured_commit=outcome.structured_commit,
                                )
                                save_run_state_atomic(paths.run_state_path, run_state)
                                done_count = run_state.done_count
                            self._record_event(
                                event_type="page_done",
                                stage="page",
                                page_index=page_number,
                                duration_ms=float((outcome.page_metadata or {}).get("wall_seconds", 0.0) or 0.0)
                                * 1000.0,
                                counters={
                                    "api_calls_count": int((outcome.page_metadata or {}).get("api_calls_count", 0) or 0),
                                    "input_tokens": int((outcome.page_metadata or {}).get("input_tokens", 0) or 0),
                                    "output_tokens": int((outcome.page_metadata or {}).get("output_tokens", 0) or 0),
                                    "reasoning_tokens": int(
                                        (outcome.page_metadata or {}).get("reasoning_tokens", 0) or 0
                                    ),
                                    "total_tokens": int((outcome.page_metadata or {}).get("total_tokens", 0) or 0),
                                    "transport_retries_count": int(
                                        (outcome.page_metadata or {}).get("transport_retries_count", 0) or 0
                                    ),
                                    "backoff_wait_seconds_total": float(
                                        (outcome.page_metadata or {}).get("backoff_wait_seconds_total", 0.0) or 0.0
                                    ),
                                },
                                decisions={
                                    "source_route": str((outcome.page_metadata or {}).get("source_route", "") or ""),
                                    "image_used": bool(outcome.image_used),
                                    "retry_used": bool(outcome.retry_used),
                                },
                            )
                            if self._diagnostics_admin_mode and outcome.page_metadata:
                                self._log(
                                    "page="
                                    f"{page_number} route={outcome.page_metadata.get('source_route', '')} "
                                    f"extract_s={outcome.page_metadata.get('extract_seconds', 0.0)} "
                                    f"ocr_s={outcome.page_metadata.get('ocr_seconds', 0.0)} "
                                    f"translate_s={outcome.page_metadata.get('translate_seconds', 0.0)} "
                                    f"api_calls={outcome.page_metadata.get('api_calls_count', 0)} "
                                    f"tokens={outcome.page_metadata.get('total_tokens', 0)} "
                                    f"cost={outcome.page_metadata.get('estimated_cost', None)}"
                                )
                            self._progress(done_count, selection_page_count, f"Page {page_number} finished")
                        else:
                            self._log(
                                f"page={page_number} image_used={outcome.image_used} "
                                f"retry_used={outcome.retry_used} status=failed"
                            )
                            with state_lock:
                                mark_page_failed(
                                    run_state,
                                    page_number,
                                    image_used=outcome.image_used,
                                    retry_used=outcome.retry_used,
                                    usage=outcome.usage,
                                    error=outcome.error or "unknown_failure",
                                    metadata=outcome.page_metadata,
                                )
                                if failed_page is None:
                                    run_state.halt_reason = (
                                        f"Hard failure at page {page_number}: {outcome.error or 'unknown_failure'}"
                                    )
                                save_run_state_atomic(paths.run_state_path, run_state)
                                done_count = run_state.done_count
                            if failed_page is None:
                                failed_page = page_number
                                failed_page_metadata = dict(outcome.page_metadata or {})
                                compliance_failure = outcome.error == "compliance_failure"
                                authentication_failure = outcome.error == "authentication_failure"
                                source_unavailable = outcome.error == "source_unavailable"
                                source_image_unavailable = outcome.error == "source_image_unavailable"
                                halt_reason = (
                                    f"Hard failure at page {page_number}: {outcome.error or 'unknown_failure'}"
                                )
                                stop_submitting = True
                            self._record_event(
                                event_type="page_failed",
                                stage="page",
                                page_index=page_number,
                                duration_ms=float((outcome.page_metadata or {}).get("wall_seconds", 0.0) or 0.0)
                                * 1000.0,
                                error=outcome.error or "unknown_failure",
                                counters={
                                    "api_calls_count": int((outcome.page_metadata or {}).get("api_calls_count", 0) or 0),
                                    "transport_retries_count": int(
                                        (outcome.page_metadata or {}).get("transport_retries_count", 0) or 0
                                    ),
                                    "backoff_wait_seconds_total": float(
                                        (outcome.page_metadata or {}).get("backoff_wait_seconds_total", 0.0) or 0.0
                                    ),
                                    "total_tokens": int((outcome.page_metadata or {}).get("total_tokens", 0) or 0),
                                },
                                decisions={
                                    "source_route": str((outcome.page_metadata or {}).get("source_route", "") or ""),
                                    "image_used": bool(outcome.image_used),
                                    "retry_used": bool(outcome.retry_used),
                                },
                            )
                            self._progress(done_count, selection_page_count, f"Page {page_number} failed")

                    if not stop_submitting and not self._cancel_event.is_set():
                        while len(futures) < worker_count:
                            if not _submit_next(executor):
                                break

        self._last_state = run_state
        completed_pages = run_state.done_count

        if self._glossary_diagnostics is not None and self._event_collector is not None:
            from .glossary_diagnostics import emit_diagnostics_events
            emit_diagnostics_events(self._glossary_diagnostics, self._event_collector)

        if (failed_page is None and not self._cancel_event.is_set() and run_state.failed_count == 0
                and completed_pages == selection_page_count):
            try:
                from .workflow_semantic_audit import select_pages
                assembly_pages, _audit = select_pages(state=run_state, config=config,
                    run_dir=paths.run_dir, pages_dir=paths.pages_dir,
                    client=_get_semantic_client() if semantic_recipe is not None else None,
                    accountant=self._dispatch_accounting, cancel_check=self._cancel_event.is_set)
            except Exception as exc:  # Preserve the semantic stage separately from DOCX failure.
                error = exc if isinstance(exc, SemanticIntegrationError) else SemanticIntegrationError("operation_failed")
                return self._semantic_failure_summary(config, paths, run_state, error)
            if self._cancel_event.is_set():
                return self._semantic_failure_summary(config, paths, run_state, SemanticIntegrationError("cancelled"))
            try:
                docx_started = time.perf_counter()
                _docx_stats: dict[str, int] = {}
                from .gemini_structural_runner import (
                    assemble_structural_output,
                    load_structural_bundles,
                    structural_pages_available,
                    summarize_structural_run,
                )
                if self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL and structural_pages_available(
                    paths.pages_dir, selected_pages
                ):
                    from .gemini_structural_semantic_review import run_gemini_structural_semantic_review

                    semantic_client_base = _get_thread_client()
                    semantic_client = (
                        semantic_client_base.for_semantic_review(model=GEMINI_SEMANTIC_REVIEW_MODEL)
                        if hasattr(semantic_client_base, "for_semantic_review")
                        else semantic_client_base
                    )
                    lang_key = config.target_lang.value
                    glossary_digest = compute_glossary_compatibility_digest(
                        entries=self._prompt_glossaries_by_lang.get(lang_key, []),
                        enabled_tiers=self._enabled_glossary_tiers_by_lang.get(lang_key, [1, 2]),
                    )
                    semantic_result = run_gemini_structural_semantic_review(
                        client=semantic_client,
                        config=config,
                        paths=paths,
                        run_state=run_state,
                        selected_pages=selected_pages,
                        glossary_digest=glossary_digest,
                        glossary_prompt_builder=lambda pnum, src: self._append_glossary_prompt(
                            "",
                            config.target_lang,
                            source_text=src,
                            page_index=pnum,
                        ),
                        accountant=self._dispatch_accounting,
                        cancel_check=self._cancel_event.is_set,
                        log=self._log,
                        model=GEMINI_SEMANTIC_REVIEW_MODEL,
                    )
                    self._last_gemini_semantic_review = semantic_result
                    if self._cancel_event.is_set() or semantic_result.cancelled:
                        partial_docx = None
                        if completed_pages > 0:
                            try:
                                partial_docx = self.export_partial_docx()
                            except (ValueError, OSError, RuntimeError):
                                partial_docx = None
                        self._run_stage_timings_ms["run_total"] = round(
                            (time.perf_counter() - run_started_perf) * 1000.0,
                            3,
                        )
                        with state_lock:
                            run_state.run_status = "cancelled"
                            run_state.finished_at = self._utc_now()
                            run_state.halt_reason = "cancelled_by_user"
                            save_run_state_atomic(paths.run_state_path, run_state)
                        run_summary_path = self._write_run_summary(
                            config=config,
                            paths=paths,
                            run_state=run_state,
                        )
                        self._record_event(
                            event_type="run_cancelled",
                            stage="semantic_review",
                            details={
                                "completed_pages": int(completed_pages),
                                "halt_reason": "cancelled_by_user",
                            },
                        )
                        return RunSummary(
                            success=False,
                            exit_code=2,
                            output_docx=None,
                            partial_docx=partial_docx,
                            run_dir=paths.run_dir,
                            completed_pages=completed_pages,
                            failed_page=None,
                            error="cancelled",
                            run_summary_path=run_summary_path,
                        )
                    output_docx = assemble_structural_output(
                        run_dir=paths.run_dir,
                        pages_dir=paths.pages_dir,
                        output_path=paths.final_docx_path,
                        page_numbers=selected_pages,
                        lang=config.target_lang,
                        page_breaks=config.page_breaks,
                        strip_bidi_controls=config.strip_bidi_controls,
                        stats=_docx_stats,
                    )
                    if config.gemini_decisions_advisory_enabled and self._translation_provider == "gemini":
                        from .gemini_decisions import evaluate_structural_parity_advisory
                        bundles = load_structural_bundles(
                            run_dir=paths.run_dir,
                            pages_dir=paths.pages_dir,
                            page_numbers=selected_pages,
                        )
                        self._last_structural_advisory = evaluate_structural_parity_advisory(
                            structural_summary=summarize_structural_run(bundles),
                            enabled=True,
                            accountant=self._dispatch_accounting,
                        )
                else:
                    _layout_preparation = self._prepare_docx_layout(config, assembly_pages, paths.frozen_outdir,
                                                                   cancelled=self._cancel_event.is_set)
                    output_docx = assemble_docx(
                        assembly_pages,
                        paths.final_docx_path,
                        lang=config.target_lang,
                        page_breaks=config.page_breaks,
                        strip_bidi_controls=config.strip_bidi_controls,
                        stats=_docx_stats,
                        **self._structured_assembly_options(run_state, assembly_pages),
                    )
                    self._record_docx_layout_review(output_docx, assembly_pages, run_state, _layout_preparation)
                self._run_stage_timings_ms["docx_rebuild"] = round((time.perf_counter() - docx_started) * 1000.0, 3)
                if self._diagnostics_admin_mode:
                    from .translation_diagnostics import emit_docx_write_event
                    emit_docx_write_event(
                        self._event_collector,
                        write_ms=self._run_stage_timings_ms["docx_rebuild"],
                        page_count=completed_pages,
                        paragraph_count=_docx_stats.get("paragraph_count", 0),
                        run_count=_docx_stats.get("run_count", 0),
                    )
            except Exception as exc:  # noqa: BLE001
                self._run_stage_timings_ms["docx_rebuild"] = round((time.perf_counter() - docx_started) * 1000.0, 3)
                self._run_stage_timings_ms["run_total"] = round((time.perf_counter() - run_started_perf) * 1000.0, 3)
                with state_lock:
                    run_state.run_status = "docx_write_failed"
                    run_state.finished_at = self._utc_now()
                    run_state.final_docx_path_abs = None
                    run_state.halt_reason = "docx_write_failed"
                    save_run_state_atomic(paths.run_state_path, run_state)
                run_summary_path = self._write_run_summary(
                    config=config,
                    paths=paths,
                    run_state=run_state,
                )
                self._log(f"DOCX save failed at {paths.final_docx_path}: {exc}")
                self._record_event(
                    event_type="run_failed",
                    stage="run",
                    error="docx_write_failed",
                    details={"attempted_output_docx": str(paths.final_docx_path)},
                )
                return RunSummary(
                    success=False,
                    exit_code=2,
                    output_docx=None,
                    partial_docx=None,
                    run_dir=paths.run_dir,
                    completed_pages=completed_pages,
                    failed_page=None,
                    error="docx_write_failed",
                    attempted_output_docx=paths.final_docx_path,
                    run_summary_path=run_summary_path,
                )

            with state_lock:
                record_final_docx_path(run_state, output_docx)
                run_state.run_status = "completed"
                run_state.finished_at = self._utc_now()
                run_state.halt_reason = None
                save_run_state_atomic(paths.run_state_path, run_state)
            self._run_stage_timings_ms["run_total"] = round((time.perf_counter() - run_started_perf) * 1000.0, 3)
            run_summary_path = self._write_run_summary(
                config=config,
                paths=paths,
                run_state=run_state,
            )
            self._record_event(
                event_type="run_completed",
                stage="run",
                details={
                    "output_docx": str(output_docx),
                    "completed_pages": int(completed_pages),
                },
            )
            if not config.keep_intermediates:
                if run_state.protocol_identity:
                    # Persist the explicit retention choice before deletion. A
                    # crash here must not make missing evidence look reusable.
                    mark_structured_evidence_purged(run_state, list_completed_pages(run_state))
                    save_run_state_atomic(paths.run_state_path, run_state)
                self._cleanup_intermediates(paths)
            return RunSummary(
                success=True,
                exit_code=0,
                output_docx=output_docx,
                partial_docx=None,
                run_dir=paths.run_dir,
                completed_pages=completed_pages,
                failed_page=None,
                error=None,
                attempted_output_docx=output_docx,
                run_summary_path=run_summary_path,
            )

        partial_docx = None
        if completed_pages > 0:
            try:
                partial_docx = self.export_partial_docx()
            except (ValueError, OSError, RuntimeError):
                if self._structured_run is None:
                    raise
                # Preserve the failure report and all evidence even if a corrupt
                # completed page prevents safe partial assembly.
                self._log("Partial document unavailable: saved structured evidence needs review.")

        if (self._acceptance_continuation is not None and failed_page is None
                and not self._cancel_event.is_set() and run_state.failed_count == 0
                and completed_pages < selection_page_count):
            with state_lock:
                run_state.run_status = "paused"
                run_state.finished_at = self._utc_now()
                run_state.halt_reason = "acceptance_phase_complete"
                save_run_state_atomic(paths.run_state_path, run_state)
            run_summary_path = self._write_run_summary(config=config, paths=paths, run_state=run_state)
            return RunSummary(success=False, exit_code=2, output_docx=None,
                partial_docx=partial_docx, run_dir=paths.run_dir, completed_pages=completed_pages,
                failed_page=None, error="acceptance_phase_complete", run_summary_path=run_summary_path)

        if self._cancel_event.is_set():
            self._run_stage_timings_ms["run_total"] = round((time.perf_counter() - run_started_perf) * 1000.0, 3)
            with state_lock:
                run_state.run_status = "cancelled"
                run_state.finished_at = self._utc_now()
                run_state.halt_reason = _derive_cancel_halt_reason(run_state)
                save_run_state_atomic(paths.run_state_path, run_state)
            run_summary_path = self._write_run_summary(
                config=config,
                paths=paths,
                run_state=run_state,
            )
            self._record_event(
                event_type="run_cancelled",
                stage="run",
                details={
                    "completed_pages": int(completed_pages),
                    "halt_reason": str(run_state.halt_reason or "cancelled_by_user"),
                },
            )
            return RunSummary(
                success=False,
                exit_code=2,
                output_docx=None,
                partial_docx=partial_docx,
                run_dir=paths.run_dir,
                completed_pages=completed_pages,
                failed_page=failed_page,
                error="cancelled",
                run_summary_path=run_summary_path,
            )

        failure_error = (
            "authentication_failure"
            if authentication_failure
            else "compliance_failure" if compliance_failure else "source_unavailable" if source_unavailable
            else "source_image_unavailable" if source_image_unavailable else "runtime_failure"
        )
        defect_reason = str(failed_page_metadata.get("validator_defect_reason", "") or "").strip()
        retry_reason = str(failed_page_metadata.get("retry_reason", "") or "").strip()
        attempt2_effort = str(failed_page_metadata.get("attempt2_effort", "") or "").strip()
        if compliance_failure:
            detail_label = defect_reason or retry_reason or "completeness_validation_failed"
            user_failure_message = (
                f"Translation failed completeness/validation checks on page {failed_page} "
                f"even after escalated retry ({detail_label}). Partial output only — do not deliver as complete."
            )
        elif source_unavailable:
            user_failure_message = (
                f"Source content could not be extracted for page {failed_page} "
                "(OCR/text extraction unavailable or blocked)."
            )
        else:
            user_failure_message = halt_reason or run_state.halt_reason or "hard_failure"

        with state_lock:
            run_state.run_status = failure_error
            run_state.finished_at = self._utc_now()
            run_state.halt_reason = halt_reason or run_state.halt_reason or "hard_failure"
            if not run_state.failure_context:
                run_state.failure_context = {
                    "scope": "page",
                    "page_number": failed_page,
                    "error": failure_error,
                    "status_code": failed_page_metadata.get("status_code"),
                    "exception_class": str(failed_page_metadata.get("exception_class", "") or ""),
                    "retry_reason": retry_reason,
                    "validator_defect_reason": defect_reason,
                    "attempt2_effort": attempt2_effort,
                    "ar_violation_kind": str(failed_page_metadata.get("ar_violation_kind", "") or ""),
                    "ar_violation_samples": list(failed_page_metadata.get("ar_violation_samples", []) or []),
                    "ar_token_details": (
                        dict(failed_page_metadata.get("ar_token_details", {}))
                        if isinstance(failed_page_metadata.get("ar_token_details"), dict)
                        else {}
                    ),
                    "request_type": str(failed_page_metadata.get("request_type", "") or ""),
                    "request_timeout_budget_seconds": float(
                        failed_page_metadata.get("request_timeout_budget_seconds", 0.0) or 0.0
                    ),
                    "request_elapsed_before_failure_seconds": float(
                        failed_page_metadata.get("request_elapsed_before_failure_seconds", 0.0) or 0.0
                    ),
                    "cancel_requested_before_failure": bool(
                        failed_page_metadata.get("cancel_requested_before_failure", False)
                    ),
                    "credential_source": dict(self._credential_source_payload),
                    "message": user_failure_message,
                }
            save_run_state_atomic(paths.run_state_path, run_state)
        self._run_stage_timings_ms["run_total"] = round((time.perf_counter() - run_started_perf) * 1000.0, 3)
        run_summary_path = self._write_run_summary(
            config=config,
            paths=paths,
            run_state=run_state,
        )
        self._record_event(
            event_type="run_failed",
            stage="run",
            error=failure_error,
            details={
                "failed_page": failed_page,
                "completed_pages": int(completed_pages),
                "retry_reason": retry_reason,
                "validator_defect_reason": defect_reason,
            },
        )
        return RunSummary(
            success=False,
            exit_code=3 if compliance_failure else 2,
            output_docx=None,
            partial_docx=partial_docx,
            run_dir=paths.run_dir,
            completed_pages=completed_pages,
            failed_page=failed_page,
            error=failure_error,
            run_summary_path=run_summary_path,
        )

    def analyze(self, config: RunConfig) -> AnalyzeSummary:
        config = self._normalize_config(config)
        self._validate_config(config)

        total_pages = get_page_count(config.pdf_path)
        selected_pages = resolve_page_selection(
            total_pages,
            config.start_page,
            config.end_page,
            config.max_pages,
        )
        if not selected_pages:
            raise ValueError("No pages selected for analysis.")

        paths = build_run_paths(
            config.output_dir,
            config.pdf_path,
            config.target_lang,
            gmail_batch_context=config.gmail_batch_context,
        )
        ensure_run_dirs(paths)
        self._last_config = config
        self._last_paths = paths

        rows: list[dict[str, object]] = []
        pages_would_attach_images = 0
        for page_number in selected_pages:
            ordered = extract_ordered_page_text(config.pdf_path, page_number - 1)
            extracted_text = ordered.text
            extraction_quality = classify_extracted_text_quality(extracted_text)
            ocr_required = bool(extraction_quality.get("ocr_required", False))
            ocr_helpful = bool(extraction_quality.get("ocr_helpful", False))
            ocr_request_reason = "not_requested"
            if config.ocr_mode == OcrMode.ALWAYS:
                ocr_request_reason = "required"
            elif config.ocr_mode == OcrMode.AUTO:
                if ocr_required:
                    ocr_request_reason = "required"
                elif ocr_helpful:
                    ocr_request_reason = "helpful"
            would_attach_image = should_include_image(
                config.image_mode,
                extracted_text,
                ordered.extraction_failed,
                ordered.fragmented,
                lang=config.target_lang,
            )
            if would_attach_image:
                pages_would_attach_images += 1
            rows.append(
                {
                    "page_number": page_number,
                    "extracted_text_chars": len(extracted_text),
                    "newline_to_char_ratio": float(ordered.newline_to_char_ratio),
                    "blocks_count": int(ordered.block_count),
                    "two_column_detected": bool(ordered.two_column_detected),
                    "would_attach_image": would_attach_image,
                    "ocr_request_reason": ocr_request_reason,
                    "extraction_quality_signals": [
                        str(item)
                        for item in extraction_quality.get("signals", [])
                        if isinstance(item, str)
                    ],
                    "reason": self._analyze_image_reason(
                        lang=config.target_lang,
                        mode=config.image_mode.value,
                        extraction_failed=ordered.extraction_failed,
                        ordered_text=extracted_text,
                        fragmented=ordered.fragmented,
                        would_attach_image=would_attach_image,
                    ),
                }
            )

        effective_provider = self._resolve_effective_provider(config)
        advisor_recommendation = build_ocr_image_advisor(
            rows=rows,
            target_lang=config.target_lang.value,
            current_ocr_mode=config.ocr_mode.value,
            current_image_mode=config.image_mode.value,
            source="analyze_report",
            decisions_advisory_enabled=bool(
                config.gemini_decisions_advisory_enabled and effective_provider == "gemini"
            ),
        )
        payload = {
            "run_id": paths.run_started_at,
            "pdf_path": str(config.pdf_path),
            "lang": config.target_lang.value,
            "image_mode": config.image_mode.value,
            "selected_pages_count": len(selected_pages),
            "pages_would_attach_images": pages_would_attach_images,
            "recommended_ocr_mode": str(
                advisor_recommendation.get("recommended_ocr_mode", config.ocr_mode.value) or config.ocr_mode.value
            ),
            "recommended_image_mode": str(
                advisor_recommendation.get("recommended_image_mode", config.image_mode.value) or config.image_mode.value
            ),
            "recommendation_reasons": [
                str(item)
                for item in advisor_recommendation.get("recommendation_reasons", [])
                if isinstance(item, str)
            ],
            "confidence": float(advisor_recommendation.get("confidence", 0.5) or 0.5),
            "advisor_track": str(advisor_recommendation.get("advisor_track", "enfr") or "enfr"),
            "pages": rows,
        }
        if "decisions_advisory" in advisor_recommendation:
            payload["decisions_advisory"] = advisor_recommendation["decisions_advisory"]
        analyze_report_path = paths.run_dir / "analyze_report.json"
        tmp_path = analyze_report_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(analyze_report_path)
        return AnalyzeSummary(
            run_dir=paths.run_dir,
            analyze_report_path=analyze_report_path,
            selected_pages_count=len(selected_pages),
            pages_would_attach_images=pages_would_attach_images,
        )

    @contextmanager
    def _run_workspace_scope(self, config: RunConfig, *, create=False, reviewed=False):
        from .run_workspace_lock import run_workspace_slot

        paths = build_run_paths(config.output_dir, config.pdf_path, config.target_lang,
                               gmail_batch_context=config.gmail_batch_context)
        with ExitStack() as stack:
            root = stack.enter_context(run_workspace_slot(paths.run_dir, create=create))
            state = load_run_state(paths.run_state_path)
            if state is not None and state.run_dir_abs:
                retained_root = Path(state.run_dir_abs).expanduser().resolve()
                if retained_root != root:
                    # Normal translation already requires its checkpoint to
                    # match this deterministic run target. Offline rebuild can
                    # follow the retained owner, but must lock both namespaces.
                    if create:
                        raise ValueError("Checkpoint run directory mismatch.")
                    root = stack.enter_context(run_workspace_slot(retained_root))
                    retained_path = root / "run_state.json"
                    if retained_path.exists():
                        retained_state = load_run_state(retained_path)
                        if (retained_state is None
                                or Path(retained_state.run_dir_abs).expanduser().resolve() != root
                                or Path(retained_state.pdf_path).expanduser().resolve() != config.pdf_path
                                or retained_state.lang != config.target_lang.value
                                or retained_state.pdf_fingerprint != state.pdf_fingerprint
                                or retained_state.protocol_identity != state.protocol_identity):
                            raise ValueError("Retained run checkpoint identity differs from its redirect.")
                        state = retained_state
            if reviewed:
                if state is None:
                    raise ValueError("Reviewed formatting requires a readable retained checkpoint.")
                if str(state.run_status or "").strip().lower() == "running":
                    raise ValueError("Retained run is marked running; resolve it before reviewed formatting.")
            yield root, state

    def begin_docx_formatting_review(self, config: RunConfig, *, reviewer_kind: str,
            review_profile: str = "strict_ai_test_v1") -> dict:
        """Acquire a run-bound draft under the same lock used by translation."""
        from .run_docx_formatting import begin_run_formatting_review

        config = self._normalize_config(config)
        self._validate_config(config)
        with self._run_workspace_scope(config, reviewed=True) as (root, state):
            return begin_run_formatting_review(root, config, state, reviewer_kind=reviewer_kind,
                                               review_profile=review_profile)

    def submit_docx_formatting_review(self, config: RunConfig, *, reviewer_kind: str,
            source_review: bytes, source_evidence, source_review_evidence: bytes,
            formatting_manifest: bytes, review_evidence: bytes,
            review_profile: str = "strict_ai_test_v1") -> str:
        """Publish an explicit review revision while holding the run lock."""
        from .run_docx_formatting import submit_run_formatting_review

        config = self._normalize_config(config)
        self._validate_config(config)
        with self._run_workspace_scope(config, reviewed=True) as (root, state):
            return submit_run_formatting_review(root, config, state, reviewer_kind=reviewer_kind,
                source_review=source_review, source_evidence=source_evidence,
                source_review_evidence=source_review_evidence, formatting_manifest=formatting_manifest,
                review_evidence=review_evidence, review_profile=review_profile)

    def rebuild_docx(self, config: RunConfig, *, formatting_revision_id: str | None = None,
                     formatting_review_profile: str = "strict_ai_test_v1") -> Path:
        config = self._normalize_config(config)
        self._validate_config(replace(config, context_file=None, glossary_file=None))
        if formatting_revision_id is None and formatting_review_profile != "strict_ai_test_v1":
            raise ValueError("An explicit formatting revision is required for the selected review profile.")
        with self._run_workspace_scope(config, reviewed=formatting_revision_id is not None) as (_, state):
            from .checkpoint import ordinary_semantic_audit_recipe
            recipe = ordinary_semantic_audit_recipe(state.settings) if state is not None else None
            # A v2/v3 rebuild uses immutable run-owned guidance, never today's files.
            if recipe is None or recipe["version"] == "ordinary_semantic_audit_v1":
                self._validate_config(config)
            return self._rebuild_docx_locked(config, retained_state=state,
                formatting_revision_id=formatting_revision_id, formatting_review_profile=formatting_review_profile)

    def _rebuild_docx_locked(self, config: RunConfig, *, retained_state: RunState | None,
                             formatting_revision_id: str | None = None,
                             formatting_review_profile: str = "strict_ai_test_v1") -> Path:
        base_paths = build_run_paths(
            config.output_dir,
            config.pdf_path,
            config.target_lang,
            gmail_batch_context=config.gmail_batch_context,
        )
        run_state = retained_state
        self._require_rebuild_checkpoint(base_paths.pages_dir, run_state)

        effective_outdir = base_paths.frozen_outdir
        run_started_at = base_paths.run_started_at
        run_dir = base_paths.run_dir
        pages_dir = base_paths.pages_dir
        run_state_path = base_paths.run_state_path

        if run_state is not None:
            if run_state.frozen_outdir_abs:
                effective_outdir = Path(run_state.frozen_outdir_abs).expanduser().resolve()
                if not effective_outdir.is_dir():
                    raise ValueError("Saved output folder is unavailable.")
            if run_state.run_started_at:
                run_started_at = run_state.run_started_at
            if run_state.run_dir_abs:
                run_dir = Path(run_state.run_dir_abs).expanduser().resolve()
                pages_dir = run_dir / "pages"
                run_state_path = run_dir / "run_state.json"

        self._require_rebuild_checkpoint(pages_dir, run_state)

        final_paths = build_run_paths(
            output_dir=effective_outdir,
            pdf_path=config.pdf_path,
            lang=config.target_lang,
            run_started_at=run_started_at,
            gmail_batch_context=config.gmail_batch_context,
        )
        final_paths = replace(final_paths, run_dir=run_dir, pages_dir=pages_dir,
                              images_dir=run_dir / "images", run_state_path=run_state_path)

        page_files = sorted(pages_dir.glob("page_*.txt"))
        if not page_files:
            from . import primary_literal_markup as markup
            retained_primary = (markup.load_context(state=run_state, run_dir=run_dir)
                if run_state is not None else None)
            if retained_primary is None:
                raise ValueError(f"No completed page files found for rebuild: {pages_dir}")

        assembly_options = {}
        if run_state is not None and run_state.protocol_identity:
            from .structured_artifacts import validate_structured_rebuild_page
            completed = list_completed_pages(run_state)
            if any(run_state.pages[str(number)].get("structured_evidence_state") == "purged"
                   for number in completed):
                raise ValueError("Structured evidence was removed by the retention setting; rebuild is unavailable.")
            for number in completed:
                _, edited = validate_structured_rebuild_page(pages_dir, number,
                    expected_commit=run_state.pages[str(number)].get("structured_commit"),
                    protocol_identity=run_state.protocol_identity)
                if edited:
                    run_state.pages[str(number)].update(manual_text_edit=True,
                        layout_review_required=True, fidelity_review_required=True,
                        fidelity_review_status="not_evaluated")
            assembly_options = {"page_numbers": completed,
                                "partial_output": len(completed) < run_state.selection_page_count,
                                "derive_source_continuations": True}
        self._require_writable_run_output_dir(effective_outdir)
        output_docx, layout_records = self._assemble_run_docx(config, pages_dir=pages_dir,
            output_path=final_paths.final_docx_path, output_dir=effective_outdir, run_dir=run_dir,
            run_state=run_state, assembly_options=assembly_options,
            formatting_revision_id=formatting_revision_id, formatting_review_profile=formatting_review_profile)

        if run_state is not None:
            run_state.frozen_outdir_abs = str(effective_outdir)
            run_state.run_dir_abs = str(run_dir)
            run_state.run_started_at = run_started_at
            record_final_docx_path(run_state, output_docx)
            if not run_state.protocol_identity or run_state.done_count == run_state.selection_page_count:
                run_state.run_status = "completed"
            run_state.finished_at = self._utc_now()
            save_run_state_atomic(run_state_path, run_state)

        self._refresh_formatting_summary(run_dir / "run_summary.json", layout_records)

        self._last_config = config
        self._last_paths = final_paths
        self._last_state = run_state
        return output_docx

    @staticmethod
    def _require_rebuild_checkpoint(pages_dir: Path, state: RunState | None) -> None:
        if state is None and any((pages_dir.parent / name).exists()
                                 for name in ("semantic_source", "semantic_audit", "primary_markup")):
            raise SemanticIntegrationError("recipe_missing")
        has_commits = any(pages_dir.glob("page_*.commit.json"))
        has_sidecars = (any(pages_dir.glob("page_*.source_structure.json"))
                        or any(pages_dir.glob("page_*.structure.json")))
        if state is None and (has_commits or has_sidecars):
            raise ValueError("Structured artifacts lack a readable checkpoint; explicit recovery is required.")
        if has_commits and state is not None and not state.protocol_identity:
            raise ValueError("Cannot mix a legacy checkpoint with structured commit evidence.")

    def export_partial_docx(self) -> Path | None:
        if self._last_config is None or self._last_paths is None or self._last_state is None:
            return None
        from .run_workspace_lock import run_workspace_slot

        with run_workspace_slot(self._last_paths.run_dir):
            return self._export_partial_docx_locked()

    def _export_partial_docx_locked(self) -> Path | None:
        completed = list_completed_pages(self._last_state)
        if not completed:
            return None
        from .gemini_structural_runner import assemble_structural_output, structural_pages_available
        if structural_pages_available(self._last_paths.pages_dir, completed):
            return assemble_structural_output(
                run_dir=self._last_paths.run_dir,
                pages_dir=self._last_paths.pages_dir,
                output_path=self._last_paths.partial_docx_path,
                page_numbers=completed,
                lang=self._last_config.target_lang,
                page_breaks=self._last_config.page_breaks,
                strip_bidi_controls=self._last_config.strip_bidi_controls,
            )
        from .checkpoint import ordinary_semantic_audit_recipe
        if ordinary_semantic_audit_recipe(self._last_state.settings) is not None:
            # An explicit primary partial is diagnostic evidence, never an
            # accepted substitute for the missing/failed final audit selection.
            self._log("Unapproved primary partial: whole-document semantic audit has not accepted this output.")
            return assemble_docx(self._last_paths.pages_dir, self._last_paths.partial_docx_path,
                lang=self._last_config.target_lang, page_breaks=self._last_config.page_breaks,
                strip_bidi_controls=self._last_config.strip_bidi_controls,
                page_numbers=completed, partial_output=True)
        layout_preparation = self._prepare_docx_layout(
            self._last_config, self._last_paths.pages_dir, self._last_paths.frozen_outdir,
            cancelled=self._cancel_event.is_set,
        )
        output_docx = assemble_docx(
            self._last_paths.pages_dir,
            self._last_paths.partial_docx_path,
            lang=self._last_config.target_lang,
            page_breaks=self._last_config.page_breaks,
            strip_bidi_controls=self._last_config.strip_bidi_controls,
            **self._structured_assembly_options(self._last_state, self._last_paths.pages_dir, partial=True),
        )
        layout_records = self._record_docx_layout_review(
            output_docx, self._last_paths.pages_dir, self._last_state, layout_preparation,
        )
        self._refresh_formatting_summary(self._last_paths.run_dir / "run_summary.json", layout_records)
        return output_docx

    def _assemble_run_docx(self, config: RunConfig, *, pages_dir: Path, output_path: Path,
            output_dir: Path, run_dir: Path, run_state: RunState | None,
            assembly_options: dict, formatting_revision_id: str | None = None,
            formatting_review_profile: str = "strict_ai_test_v1") -> tuple[Path, dict]:
        """Common offline assembly seam; caller holds the run workspace lock."""
        if run_state is not None:
            from .workflow_semantic_audit import select_pages
            pages_dir, _audit = select_pages(state=run_state, config=config,
                run_dir=run_dir, pages_dir=pages_dir)
        reviewed = None
        declined = ()
        if formatting_revision_id is not None:
            from .run_docx_formatting import prepare_run_docx_formatting, build_run_reviewed_docx
            reviewed = prepare_run_docx_formatting(run_dir, config, run_state,
                revision_id=formatting_revision_id, page_numbers=assembly_options.get("page_numbers"),
                partial_output=assembly_options.get("partial_output", False), review_profile=formatting_review_profile)
            if reviewed.status == "ready":
                output = build_run_reviewed_docx(reviewed, config=config, state=run_state, output_path=output_path)
                records = self._record_docx_layout_review(output, pages_dir, run_state, {},
                    page_numbers=reviewed.selected_pages, reviewed_projection=reviewed.projection,
                    expected_reviewer_kind=reviewed.expected_reviewer_kind)
                return output, records
            declined = reviewed.notice_codes
            self._log("Reviewed formatting was declined: " + ", ".join(declined) + ". Using ordinary DOCX formatting.")
        from .checkpoint import primary_assembly_recipe
        recipe = primary_assembly_recipe(run_state.settings) if run_state is not None else None
        if recipe is not None:
            completed = list_completed_pages(run_state)
            assembly_options = {**assembly_options, **self._primary_folio_options(run_state, config),
                "page_numbers": completed, "partial_output": len(completed) < run_state.selection_page_count}
        from .gemini_structural_runner import assemble_structural_output, structural_pages_available
        target_pages = list(assembly_options.get("page_numbers") or sorted(
            int(p.stem.split("_")[1]) for p in pages_dir.glob("page_*.txt")
            if re.fullmatch(r"page_[0-9]{4,}\.txt", p.name)
        ))
        if structural_pages_available(pages_dir, target_pages):
            output = assemble_structural_output(
                run_dir=run_dir,
                pages_dir=pages_dir,
                output_path=output_path,
                page_numbers=target_pages,
                lang=config.target_lang,
                page_breaks=config.page_breaks,
                strip_bidi_controls=config.strip_bidi_controls,
            )
            return output, (run_state.pages if run_state is not None else {})
        preparation = self._prepare_docx_layout(config, pages_dir, output_dir)
        output = assemble_docx(pages_dir, output_path, lang=config.target_lang,
            page_breaks=config.page_breaks, strip_bidi_controls=config.strip_bidi_controls,
            **assembly_options)
        records = self._record_docx_layout_review(output, pages_dir, run_state, preparation,
            page_numbers=assembly_options.get("page_numbers"), extra_notice_codes=declined)
        return output, records

    def _structured_assembly_options(self, state: RunState, pages_dir: Path, *, partial: bool = False) -> dict:
        from .checkpoint import primary_assembly_recipe
        completed = list_completed_pages(state)
        recipe = primary_assembly_recipe(state.settings)
        folio_options = ({**self._primary_folio_options(state, getattr(self, "_last_config", None)),
                          "page_numbers": completed, "partial_output": partial}
            if recipe is not None else {})
        if not state.protocol_identity:
            return folio_options
        from .structured_artifacts import validate_structured_page
        for number in completed:
            validate_structured_page(pages_dir, number, protocol_identity=state.protocol_identity,
                                     expected_commit=state.pages[str(number)].get("structured_commit"))
        return {**folio_options, "page_numbers": completed, "partial_output": partial, "derive_source_continuations": True}

    @staticmethod
    def _primary_folio_options(state: RunState, config: RunConfig | None) -> dict:
        from .checkpoint import primary_assembly_recipe
        recipe = primary_assembly_recipe(state.settings)
        if recipe is None:
            return {}
        options = {"terminal_folio_policy": recipe["version"]}
        if recipe["version"] in {"terminal_source_bound_folio_v3", "terminal_source_bound_folio_v4"}:
            if config is None:
                raise ValueError("Saved primary folio source is unavailable.")
            source = config.pdf_path.read_bytes()
            if sha256_of_bytes(source) != state.pdf_fingerprint:
                raise ValueError("Saved primary folio source changed.")
            options.update(terminal_folio_source_pdf=source, terminal_folio_source_sha256=state.pdf_fingerprint)
        return options

    def _prepare_docx_layout(
        self, config: RunConfig, pages_dir: Path, output_dir: Path,
        *, cancelled: Callable[[], bool] | None = None,
    ) -> dict:
        # Formatting consumes retained evidence only. In particular this never
        # extracts, OCRs, retranslates or assigns source IDs to plain output lines.
        from .layout_integration import prepare_layout_rebuild

        try:
            return prepare_layout_rebuild(
                pages_dir, config.pdf_path,
                cache_dir=output_dir / ".legalpdf_layout_cache" if config.keep_intermediates else None,
                cancelled=cancelled,
            )
        except (OSError, ValueError, TypeError):
            self._log("Local layout preparation was unavailable; saved text will remain available for manual review.")
            return {"review_required_pages": [int(path.stem.split("_")[1])
                    for path in pages_dir.glob("page_*.txt") if re.fullmatch(r"page_[0-9]{4,}\.txt", path.name)]}

    def _record_docx_layout_review(
        self, output_docx: Path, pages_dir: Path, run_state: RunState | None, preparation: dict,
        *, page_numbers=None, reviewed_projection=None, expected_reviewer_kind="ai_test_review", extra_notice_codes=(),
    ) -> dict:
        from .layout_integration import collect_docx_layout_review

        notices = collect_docx_layout_review(output_docx, pages_dir, preparation,
            page_numbers=page_numbers, reviewed_projection=reviewed_projection,
            expected_reviewer_kind=expected_reviewer_kind)
        if extra_notice_codes:
            from .layout_integration import REVIEWED_PROFILE_NOTICE_CODES
            extra = sorted(set(extra_notice_codes) & REVIEWED_PROFILE_NOTICE_CODES)
            for number in page_numbers or ():
                notices[number] = sorted(set(notices.get(number, ())) | set(extra))
        records = run_state.pages if run_state is not None else {}
        for number, codes in notices.items():
            page = records.setdefault(str(number), {})
            if not isinstance(page, dict):
                continue
            previous = page.get("layout_review_reasons")
            previous = [item for item in previous if isinstance(item, str)] if isinstance(previous, list) else []
            page["layout_review_required"] = True
            page["layout_review_reasons"] = sorted(set(previous + codes))
        if notices:
            self._log(f"DOCX layout requires manual review on {len(notices)} source page(s); "
                      "exact source layout requires matching retained block evidence.")
        return records

    def _refresh_formatting_summary(self, summary_path: Path, page_records: dict) -> None:
        from .layout_integration import merge_layout_review_queue
        from .formatting_support import write_json_atomic

        if not any(isinstance(page, dict) and page.get("layout_review_required") for page in page_records.values()):
            return
        try:
            payload = {}
            if summary_path.exists():
                if summary_path.stat().st_size > 8 * 1024 * 1024:
                    raise ValueError("Historical summary exceeds the local bound.")
                payload = json.loads(summary_path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Historical summary is not an object.")
            # Do not rebuild historical token/cost/model summaries from a new
            # workflow instance. Only the existing manual-review queue changes.
            merge_layout_review_queue(payload, page_records)
            write_json_atomic(summary_path, payload)
        except (OSError, ValueError, TypeError):
            self._log("Historical summary was preserved; consult the DOCX source map for layout review.")

    def _resolve_ocr_engine_for_reason(
        self,
        *,
        config: RunConfig,
        request_reason: str,
        page_number: int,
    ) -> tuple[OCREngine | None, bool]:
        if request_reason not in {"required", "helpful"}:
            return None, False

        policy_value = config.ocr_engine.value if request_reason == "required" else "local"
        ocr_track = _ocr_track_for_target(config.target_lang)
        ocr_source_profile = _ocr_source_profile_for_track(ocr_track)
        checked_now = False
        configured = False
        engine: OCREngine | None = None
        with self._ocr_engine_lock:
            if request_reason == "required" and self._ocr_required_engine_checked:
                engine = self._ocr_required_engine
                configured = engine is not None
            elif request_reason == "helpful" and self._ocr_helpful_engine_checked:
                engine = self._ocr_helpful_engine
                configured = engine is not None
            else:
                engine_config = (
                    ocr_engine_config_from_run_config(config)
                    if request_reason == "required"
                    else local_only_ocr_engine_config_from_run_config(config)
                )
                from .checkpoint import ordinary_semantic_audit_recipe
                saved = ordinary_semantic_audit_recipe(self._last_state.settings) if self._last_state is not None else None
                strict_ocr = saved.get("ocr_text_transport_policy") if saved and request_reason == "required" else None
                if strict_ocr is not None:
                    from .ocr_text_transport import GEMINI_POLICY, POLICY, SUPPORTED_POLICIES, OcrTextTransportError
                    expected_ocr_policy = (
                        GEMINI_POLICY
                        if config.ocr_api_provider.value == "gemini"
                        else POLICY
                    )
                    if strict_ocr not in SUPPORTED_POLICIES or strict_ocr != expected_ocr_policy:
                        raise OcrTextTransportError("unsupported_configuration")
                    engine_config.text_transport_policy = strict_ocr
                try:
                    factory = self._ocr_engine_factory if self._ocr_engine_factory is not None else build_ocr_engine
                    engine = factory(engine_config)
                    configured = True
                    self._ocr_provider_configured = True
                except Exception:
                    if strict_ocr is not None:
                        raise OcrTextTransportError("engine_construction_failed") from None
                    engine = None
                    configured = False
                if request_reason == "required":
                    self._ocr_required_engine = engine
                    self._ocr_required_engine_checked = True
                else:
                    self._ocr_helpful_engine = engine
                    self._ocr_helpful_engine_checked = True
                self._ocr_preflight_checked = True
                checked_now = True

        if checked_now:
            self._record_event(
                event_type="ocr_preflight_checked",
                stage="ocr",
                page_index=page_number,
                decisions={
                    "request_reason": request_reason,
                    "engine_policy": policy_value,
                    "configured": bool(configured),
                    "ocr_track": ocr_track,
                    "ocr_source_profile": ocr_source_profile,
                    "ocr_local_pass_strategy": OCR_LOCAL_PASS_STRATEGY,
                    "ocr_api_fallback_policy": OCR_API_FALLBACK_POLICY,
                },
            )

        return engine, configured

    def _record_ocr_unavailable_event(
        self,
        *,
        request_reason: str,
        page_number: int,
        config: RunConfig,
        source_route_reason: str,
    ) -> None:
        if request_reason == "required":
            warning_message = (
                "OCR required but unavailable: OCR provider not configured for OCR-requested pages; "
                "continuing with direct text route where possible."
            )
            should_warn = False
            with self._ocr_unavailable_lock:
                if not self._ocr_unavailable_warned:
                    self._ocr_unavailable_warned = True
                    should_warn = True
            if should_warn:
                self._log(warning_message)
            self._record_event(
                event_type="ocr_required_but_unavailable",
                stage="ocr",
                page_index=page_number,
                warning=warning_message,
                decisions={
                    "ocr_mode": config.ocr_mode.value,
                    "ocr_engine_policy": config.ocr_engine.value,
                    "source_route_reason": source_route_reason,
                },
            )
            # Compatibility event retained for older tooling/tests; no longer emitted at run start.
            self._record_event(
                event_type="ocr_engine_unavailable",
                stage="ocr",
                page_index=page_number,
                warning=warning_message,
                decisions={
                    "ocr_mode": config.ocr_mode.value,
                    "ocr_engine_policy": config.ocr_engine.value,
                    "source_route_reason": source_route_reason,
                    "compat_alias_for": "ocr_required_but_unavailable",
                },
            )
            return

        self._record_event(
            event_type="ocr_helpful_but_unavailable",
            stage="ocr",
            page_index=page_number,
            decisions={
                "ocr_mode": config.ocr_mode.value,
                "ocr_engine_policy": "local",
                "source_route_reason": source_route_reason,
            },
            details={
                "note": "OCR appears helpful for layout, but local OCR is unavailable; using direct text route.",
            },
        )

    def _process_page(
        self,
        *,
        client: OpenAIResponsesClient,
        config: RunConfig,
        paths: RunPaths,
        instructions: str,
        context_text: str | None,
        page_number: int,
        total_pages: int,
        ocr_engine: OCREngine | None = None,
    ) -> "_PageOutcome":
        _ = ocr_engine
        started_monotonic = time.perf_counter()
        started_at_iso = self._utc_now()
        if self._structured_run is not None and self._structured_run.reviewed_evidence is not None:
            return self._structured_run.translate_reviewed(client=client, paths=paths,
                page_number=page_number, total_pages=total_pages, context_text=context_text,
                started=started_monotonic)
        extract_started = time.perf_counter()
        from .checkpoint import ordinary_semantic_audit_recipe
        saved_audit = ordinary_semantic_audit_recipe(self._last_state.settings) if self._last_state is not None else None
        source_field_options = ({"source_field_policy": saved_audit["source_field_policy"]}
            if saved_audit is not None and saved_audit["version"] in {"ordinary_semantic_audit_v2", "ordinary_semantic_audit_v3"} else {})
        extraction_options = dict(source_field_options)
        page_evidence_policy = saved_audit.get("primary_page_evidence_policy") if saved_audit else None
        if page_evidence_policy is not None:
            extraction_options["primary_page_evidence_policy"] = page_evidence_policy
        if saved_audit is not None and saved_audit["version"] == "ordinary_semantic_audit_v3" and "source_question_row_policy" in saved_audit:
            extraction_options["source_question_row_policy"] = saved_audit["source_question_row_policy"]
        primary_literal_options = ({"literal_wrapper_policy": saved_audit["primary_literal_packaging_version"]}
            if saved_audit is not None and saved_audit["version"] == "ordinary_semantic_audit_v3"
                and "primary_literal_packaging_version" in saved_audit else {})
        inline_join_options = ({"source_inline_address_join_policy": saved_audit["source_inline_address_join_policy"]}
            if saved_audit is not None and "source_inline_address_join_policy" in saved_audit else {})
        ordered = (self._structured_run.ordered_pages[page_number] if self._structured_run is not None
                   else extract_ordered_page_text(config.pdf_path, page_number - 1, **extraction_options))
        extract_seconds = time.perf_counter() - extract_started
        extracted_text = ordered.text
        extraction_quality = classify_extracted_text_quality(extracted_text)
        ocr_quality_score = _ocr_quality_score(extraction_quality)
        extracted_usable = self._is_usable_source_text(extracted_text)
        extracted_lines = int(extraction_quality.get("line_count", 0) or 0)
        extraction_signals = [str(item) for item in extraction_quality.get("signals", []) if isinstance(item, str)]
        ocr_required = bool(extraction_quality.get("ocr_required", False))
        ocr_helpful = bool(extraction_quality.get("ocr_helpful", False))
        integrity_assessment = _assess_extraction_integrity(
            pdf_path=config.pdf_path,
            page_number=page_number,
            target_lang=config.target_lang,
            ordered=ordered,
        )
        ocr_track = _ocr_track_for_target(config.target_lang)
        ocr_source_profile = _ocr_source_profile_for_track(ocr_track)
        ocr_request_reason = "not_requested"
        if config.ocr_mode == OcrMode.ALWAYS:
            ocr_request_reason = "required"
        elif config.ocr_mode == OcrMode.AUTO:
            if ocr_required:
                ocr_request_reason = "required"
            elif ocr_helpful:
                ocr_request_reason = "helpful"
        if integrity_assessment.suspect and config.ocr_mode != OcrMode.OFF:
            ocr_request_reason = "required"
        if (
            self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL
            and config.image_mode != ImageMode.OFF
            and config.ocr_mode != OcrMode.ALWAYS
            and ocr_request_reason == "required"
        ):
            # Multimodal structural pages attach high-res page images directly; avoid slow/blocked API OCR verbatim calls.
            ocr_request_reason = "helpful"

        page_metadata: dict[str, object] = {
            "started_at_iso": started_at_iso,
            "ended_at_iso": "",
            "wall_seconds": 0.0,
            "attempt1_effort": "",
            "attempt2_effort": "",
            "image_mode": config.image_mode.value,
            "image_detail": "",
            "image_bytes": 0,
            "image_width_px": 0,
            "image_height_px": 0,
            "image_format": "",
            "image_compress_steps": 0,
            "extracted_text_chars": len(extracted_text),
            "extracted_text_lines": extracted_lines,
            "extract_seconds": round(extract_seconds, 3),
            "ocr_seconds": 0.0,
            "translate_seconds": 0.0,
            "attempt1_seconds": 0.0,
            "attempt2_seconds": 0.0,
            "api_calls_count": 0,
            "backoff_wait_seconds_total": 0.0,
            "source_route": "",
            "source_route_reason": "",
            "image_decision_reason": "",
            "ocr_requested": False,
            "ocr_request_reason": "not_requested",
            "ocr_used": False,
            "ocr_provider_configured": False,
            "ocr_engine_used": "",
            "ocr_failed_reason": "",
            "ocr_failure_category": "none",
            "ocr_quality_score": float(ocr_quality_score),
            "ocr_candidate_quality_score": 0.0,
            "ocr_selected_pass": "",
            "ocr_attempts_count": 0,
            "ocr_track": ocr_track,
            "ocr_source_profile": ocr_source_profile,
            "ocr_local_pass_strategy": OCR_LOCAL_PASS_STRATEGY,
            "ocr_api_fallback_policy": OCR_API_FALLBACK_POLICY,
            "extraction_quality_signals": [],
            "extraction_integrity_suspect": bool(integrity_assessment.suspect),
            "extraction_integrity_reasons": list(integrity_assessment.reasons),
            "vector_gap_count": int(integrity_assessment.vector_gap_count),
            "visual_recovery_required": bool(integrity_assessment.suspect),
            "visual_recovery_strategy": "none",
            "visual_recovery_used": False,
            "visual_recovery_failed": False,
            "ar_locked_tokens_expected": 0,
            "ar_locked_token_autofix_applied": 0,
            "estimated_cost": None,
            "newline_to_char_ratio": float(ordered.newline_to_char_ratio),
            "ordered_blocks_count": int(ordered.block_count),
            "header_blocks_count": int(ordered.header_blocks_count),
            "footer_blocks_count": int(ordered.footer_blocks_count),
            "barcode_blocks_count": int(ordered.barcode_blocks_count),
            "body_blocks_count": int(ordered.body_blocks_count),
            "two_column_detected": bool(ordered.two_column_detected),
            "compliance_defect_outside_text": False,
            "parser_failed": False,
            "validator_failed": False,
            "validator_defect_reason": "",
            "ar_violation_kind": "",
            "ar_violation_samples": [],
            "ar_token_details": {},
            "retry_reason": "",
            "request_type": "",
            "request_timeout_budget_seconds": 0.0,
            "request_elapsed_before_failure_seconds": 0.0,
            "cancel_requested_before_failure": False,
            "openai_request_id": "",
            "status_code": None,
            "exception_class": "",
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "transport_retries_count": 0,
            "last_backoff_seconds": 0.0,
            "rate_limit_hit": False,
        }
        api_calls_count = 0

        ocr_result = OcrResult(
            text="",
            engine="none",
            failed_reason="ocr_not_requested",
            chars=0,
        )
        ocr_attempted = False
        ocr_provider_configured = False
        ocr_requested = ocr_request_reason in {"required", "helpful"}
        crop_recovery_path = bool(
            integrity_assessment.suspect
            and extracted_usable
            and integrity_assessment.crop_rect is not None
        )
        merged_visual_source_text: str | None = None
        force_visual_grounding = False
        ocr_engine: OCREngine | None = None
        if ocr_requested:
            ocr_engine, ocr_provider_configured = self._resolve_ocr_engine_for_reason(
                config=config,
                request_reason=ocr_request_reason,
                page_number=page_number,
            )
            if ocr_engine is None:
                if ocr_request_reason == "helpful":
                    ocr_requested = False
                    ocr_result.failed_reason = "helpful_unavailable"
                    self._record_ocr_unavailable_event(
                        request_reason="helpful",
                        page_number=page_number,
                        config=config,
                        source_route_reason="ocr_helpful_unavailable",
                    )
                else:
                    ocr_result.failed_reason = "required_unavailable"
                    self._record_ocr_unavailable_event(
                        request_reason="required",
                        page_number=page_number,
                        config=config,
                        source_route_reason="ocr_requested_engine_unavailable",
                    )
        if ocr_requested and ocr_engine is not None:
            ocr_attempted = True
            ocr_started = time.perf_counter()
            def acquire_ocr(operation, *args, **kwargs):
                if saved_audit and saved_audit.get("ocr_text_transport_policy"):
                    from .ocr_text_transport import scope
                    visual_options = ({"visual_source_policy": saved_audit["ocr_visual_source_policy"],
                                       "pdf_path": config.pdf_path} if "ocr_visual_source_policy" in saved_audit else {})
                    with scope(paths.run_dir, page_number, self._last_state.pdf_fingerprint, **visual_options):
                        return operation(*args, **kwargs)
                return operation(*args, **kwargs)
            if crop_recovery_path and integrity_assessment.crop_rect is not None:
                ocr_result = acquire_ocr(ocr_pdf_page_crop_text,
                    config.pdf_path,
                    page_number,
                    integrity_assessment.crop_rect,
                    mode=OcrMode.ALWAYS,
                    engine=ocr_engine,
                    lang_hint=ocr_source_profile,
                )
                merged_visual_source_text = _merge_recovered_inline_text(
                    extracted_text,
                    prefix_text=integrity_assessment.prefix_text,
                    suffix_text=integrity_assessment.suffix_text,
                    recovered_text=ocr_result.text,
                )
                if merged_visual_source_text is None:
                    force_visual_grounding = True
                    ocr_result.failed_reason = ocr_result.failed_reason or "crop_merge_rejected"
            else:
                ocr_result = acquire_ocr(ocr_pdf_page_text,
                    config.pdf_path,
                    page_number,
                    mode=OcrMode.ALWAYS,
                    engine=ocr_engine,
                    prefer_header=False,
                    lang_hint=ocr_source_profile,
                    **({"preserve_structure": True} if self._structured_run is not None else {}),
                )
            page_metadata["ocr_seconds"] = round(time.perf_counter() - ocr_started, 3)
        elif integrity_assessment.suspect:
            force_visual_grounding = True

        ocr_used_for_source = bool(
            merged_visual_source_text is not None
            or (not crop_recovery_path and ocr_result.chars > 0)
        )
        source_text = (
            merged_visual_source_text
            if merged_visual_source_text is not None
            else (ocr_result.text if ocr_used_for_source else extracted_text)
        )
        source_route = "ocr" if ocr_used_for_source else "direct_text"
        source_route_reason = "direct_text_default"
        if merged_visual_source_text is not None:
            source_route_reason = "visual_recovery_crop_merged"
        elif ocr_used_for_source and ocr_result.chars > 0:
            source_route_reason = "ocr_success"
        elif crop_recovery_path and ocr_requested and ocr_attempted:
            source_route_reason = f"visual_recovery_crop_fallback:{ocr_result.failed_reason or 'empty_result'}"
        elif ocr_requested and ocr_attempted:
            source_route_reason = f"ocr_fallback:{ocr_result.failed_reason or 'empty_result'}"
        elif ocr_request_reason == "required" and ocr_engine is None:
            source_route_reason = "ocr_requested_engine_unavailable"
            ocr_result.failed_reason = "required_unavailable"
        elif ocr_request_reason == "helpful" and ocr_engine is None:
            source_route_reason = "ocr_helpful_unavailable"
            ocr_result.failed_reason = "helpful_unavailable"
        elif config.ocr_mode == OcrMode.AUTO and extracted_usable:
            source_route_reason = "direct_text_usable"
        elif config.ocr_mode == OcrMode.OFF:
            source_route_reason = "direct_text_ocr_off"
        page_metadata["source_route"] = source_route
        page_metadata["source_route_reason"] = source_route_reason
        page_metadata["ocr_requested"] = bool(ocr_requested)
        page_metadata["ocr_request_reason"] = ocr_request_reason
        page_metadata["ocr_used"] = bool(ocr_used_for_source)
        page_metadata["ocr_provider_configured"] = bool(ocr_provider_configured)
        page_metadata["ocr_engine_used"] = ocr_result.engine
        page_metadata["ocr_failed_reason"] = ocr_result.failed_reason or ""
        page_metadata["ocr_failure_category"] = _ocr_failure_category(ocr_result.failed_reason)
        page_metadata["ocr_candidate_quality_score"] = float(ocr_result.quality_score or 0.0)
        page_metadata["ocr_selected_pass"] = str(ocr_result.selected_pass or "")
        page_metadata["ocr_attempts_count"] = int(len(ocr_result.attempts or []))
        page_metadata["extraction_quality_signals"] = extraction_signals
        if merged_visual_source_text is not None:
            page_metadata["visual_recovery_strategy"] = "crop_ocr_merge"
        if (
            ocr_used_for_source
            and ocr_result.chars < 260
            and str(config.pdf_path).lower().endswith(".pdf")
        ):
            from .gemini_structural_runner import _estimate_scanned_body_ink_row_ratio

            ink_ratio = _estimate_scanned_body_ink_row_ratio(config.pdf_path, page_number - 1)
            if ink_ratio is not None:
                page_metadata["visual_ink_row_ratio"] = float(ink_ratio)
                if ink_ratio >= 0.25:
                    page_metadata["ocr_partial_coverage_suspect"] = True
                    force_visual_grounding = True

        usage_payload: dict[str, object] = {
            "ocr": {
                "engine": ocr_result.engine,
                "chars": ocr_result.chars,
                "failed_reason": ocr_result.failed_reason,
                "quality_score": float(ocr_result.quality_score or 0.0),
                "selected_pass": str(ocr_result.selected_pass or ""),
                "attempts_count": int(len(ocr_result.attempts or [])),
            }
        }

        self._record_event(
            event_type="page_source_route",
            stage="extract",
            page_index=page_number,
            duration_ms=extract_seconds * 1000.0,
            decisions={
                "route": source_route,
                "reason": source_route_reason,
                "ocr_request_reason": ocr_request_reason,
                "signals": extraction_signals,
                "extracted_char_count": int(extraction_quality.get("extracted_char_count", 0) or 0),
                "line_count": int(extraction_quality.get("line_count", 0) or 0),
                "median_line_len": float(extraction_quality.get("median_line_len", 0.0) or 0.0),
                "ocr_engine": ocr_result.engine,
                "ocr_chars": int(ocr_result.chars),
                "ocr_quality_score": float(ocr_quality_score),
                "ocr_candidate_quality_score": float(ocr_result.quality_score or 0.0),
                "ocr_selected_pass": str(ocr_result.selected_pass or ""),
                "ocr_attempts_count": int(len(ocr_result.attempts or [])),
                "ocr_failure_category": str(page_metadata.get("ocr_failure_category", "")),
                "ocr_track": ocr_track,
                "ocr_source_profile": ocr_source_profile,
                "extraction_integrity_suspect": bool(integrity_assessment.suspect),
                "vector_gap_count": int(integrity_assessment.vector_gap_count),
                "visual_recovery_strategy": str(page_metadata.get("visual_recovery_strategy", "") or ""),
                "ocr_local_pass_strategy": OCR_LOCAL_PASS_STRATEGY,
                "ocr_api_fallback_policy": OCR_API_FALLBACK_POLICY,
            },
        )

        from . import ordinary_ocr_visual_source as visual_source
        source_witness = None
        if (saved_audit and visual_source.KEY in saved_audit and ocr_used_for_source
                and ocr_result.engine == "api" and merged_visual_source_text is None):
            source_text, source_witness = visual_source.acquire(config.pdf_path, page_number, source_text,
                self._last_state.pdf_fingerprint, paths.run_dir, policy=saved_audit[visual_source.KEY])
        glossary_source_text = source_text
        _diag_pkg_token_count = 0
        if self._glossary_diagnostics is not None:
            _diag_pkg_token_count = self._glossary_diagnostics.record_page_pkg_stats(
                page_index=page_number,
                source_text=glossary_source_text,
                doc_id=str(config.pdf_path.stem),
            )
        from . import ordinary_source_acronyms as acronyms
        acronym_rows = ()
        applicable_terminology = []
        glossary_block = None
        expected_ar_tokens: list[str] | None = None
        if config.target_lang == TargetLang.AR and self._structured_run is None:
            source_text = pretokenize_arabic_source(visual_source.prepared_source(source_text, source_witness), **source_field_options)
            if page_evidence_policy == acronyms.POLICY:
                glossary_block = self._append_glossary_prompt("", config.target_lang, source_text=glossary_source_text,
                    page_index=page_number, audit_terminology=applicable_terminology)
                if not ocr_used_for_source and not integrity_assessment.suspect:
                    acronym_rows = acronyms.page_acronyms(glossary_source_text, self._ordinary_acronym_sources,
                                                         page_number, applicable_terminology)
                    source_text = acronyms.wrap_acronyms(source_text, acronym_rows)
            all_tokens = extract_locked_tokens(source_text)
            expected_ar_tokens = [token for token in all_tokens if not is_portuguese_month_date_token(token)]
            page_metadata["ar_locked_tokens_expected"] = int(len(expected_ar_tokens))

        image_used, image_decision_reason = self._resolve_page_image_usage(
            config=config,
            ordered_text=extracted_text,
            source_text=source_text,
            extraction_failed=ordered.extraction_failed,
            fragmented=ordered.fragmented,
            two_column_detected=ordered.two_column_detected,
            ocr_chars=int(len(source_text) if ocr_used_for_source else 0),
            ocr_quality_score=float(ocr_result.quality_score or 0.0),
            force_visual_grounding=bool(
                force_visual_grounding
                and (integrity_assessment.suspect or page_metadata.get("ocr_partial_coverage_suspect"))
            ),
        )
        page_metadata["image_decision_reason"] = image_decision_reason
        if integrity_assessment.suspect:
            if merged_visual_source_text is not None:
                page_metadata["visual_recovery_strategy"] = "crop_ocr_merge"
                page_metadata["visual_recovery_used"] = True
                page_metadata["visual_recovery_failed"] = False
            elif image_used:
                page_metadata["visual_recovery_strategy"] = "image_grounding_fallback"
                page_metadata["visual_recovery_used"] = True
                page_metadata["visual_recovery_failed"] = False
            elif force_visual_grounding:
                page_metadata["visual_recovery_strategy"] = "image_grounding_fallback"
                page_metadata["visual_recovery_used"] = False
                page_metadata["visual_recovery_failed"] = True
        effective_image_text = source_text if ocr_used_for_source else extracted_text
        short_or_failed = ordered.extraction_failed or len(effective_image_text.strip()) < 20
        ordinary_visual_source = bool(self._ordinary_auto_layout_policy and self._structured_run is None)
        image_detail = "low"
        if (
            (self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL and image_used)
            or (ordinary_visual_source and image_used)
            or (short_or_failed and config.image_mode in (ImageMode.AUTO, ImageMode.ALWAYS))
        ):
            image_detail = "high"

        image_data_url = None
        rendered_image = None
        if image_used:
            image_path = paths.images_dir / f"page_{page_number:04d}.jpg" if config.keep_intermediates else None
            image_cap_bytes = self._image_cap_for_lang(config.target_lang)
            try:
                rendered_image = render_page_image_data_url(
                    config.pdf_path,
                    page_number - 1,
                    save_path=image_path,
                    max_data_url_bytes=image_cap_bytes,
                )
                image_data_url = rendered_image.data_url
                if ordinary_visual_source and not image_data_url:
                    raise ValueError("full_page_image_empty")
            except Exception as exc:
                if not ordinary_visual_source:
                    raise
                page_metadata["source_coverage_image_supplied"] = False
                page_metadata["source_coverage_verified"] = False
                page_metadata["source_coverage_basis"] = "required_full_page_image_unavailable"
                page_metadata["image_decision_reason"] = "ordinary_full_page_image_unavailable"
                page_metadata["ended_at_iso"] = self._utc_now()
                page_metadata["wall_seconds"] = round(time.perf_counter() - started_monotonic, 3)
                self._log(f"page={page_number} required full-page image unavailable: {type(exc).__name__}")
                self._record_event(event_type="page_source_image_unavailable", stage="image",
                    page_index=page_number, decisions={"image_mode": config.image_mode.value,
                        "image_attached": False, "reason": "ordinary_full_page_image_unavailable"})
                return _PageOutcome(status=PageStatus.FAILED, image_used=False, retry_used=False,
                    usage=usage_payload, error="source_image_unavailable", page_metadata=page_metadata)
            page_metadata["image_detail"] = image_detail
            page_metadata["image_format"] = rendered_image.image_format
            page_metadata["image_bytes"] = int(rendered_image.encoded_bytes)
            page_metadata["image_width_px"] = int(rendered_image.width_px)
            page_metadata["image_height_px"] = int(rendered_image.height_px)
            page_metadata["image_compress_steps"] = int(rendered_image.compress_steps)
        else:
            page_metadata["image_detail"] = ""
        if ordinary_visual_source:
            page_metadata["source_coverage_image_supplied"] = bool(image_data_url)
            page_metadata["source_coverage_verified"] = False
            page_metadata["source_coverage_basis"] = (
                "full_page_image_with_text_aid" if image_data_url else "extractable_text_only")
        request_type = self._translation_request_type(image_used=image_used)
        request_timeout_budget_seconds = self._translation_request_timeout_seconds(image_used=image_used)
        page_request_started = time.perf_counter()
        page_metadata["request_type"] = request_type
        page_metadata["request_timeout_budget_seconds"] = float(request_timeout_budget_seconds)
        self._log(
            f"page={page_number} request_type={request_type} "
            f"request_timeout_budget_seconds={request_timeout_budget_seconds:.1f}"
        )
        self._record_event(
            event_type="page_image_decision",
            stage="image",
            page_index=page_number,
            decisions={
                "image_mode": config.image_mode.value,
                "image_used": bool(image_used),
                "reason": image_decision_reason,
                "image_detail": image_detail if image_used else "",
                "visual_recovery_required": bool(page_metadata.get("visual_recovery_required", False)),
                "visual_recovery_strategy": str(page_metadata.get("visual_recovery_strategy", "") or ""),
                "request_type": request_type,
                "request_timeout_budget_seconds": float(request_timeout_budget_seconds),
            },
        )

        attempt1_effort = self._resolve_attempt1_effort(
            config=config,
            image_used=image_used,
            ordered_text_chars=len(source_text.strip()),
        )
        page_metadata["attempt1_effort"] = attempt1_effort.value

        if self._structured_run is not None:
            source = self._structured_run.make_source(number=page_number, ordered=ordered, text=source_text,
                ocr_result=ocr_result, ocr_used=ocr_used_for_source, merged=merged_visual_source_text is not None,
                suspect=integrity_assessment.suspect)
            return self._structured_run.translate(client=client, source=source, paths=paths,
                page_number=page_number, total_pages=total_pages, context_text=context_text,
                image_data_url=image_data_url, image_detail=image_detail, effort=attempt1_effort.value,
                metadata=page_metadata, started=started_monotonic,
                source_unusable=(not self._is_usable_source_text(source_text)
                    or (force_visual_grounding and merged_visual_source_text is None)
                    or (ocr_required and not ocr_used_for_source)))
        if self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL:
            from .gemini_structural_runner import execute_structural_page
            return execute_structural_page(
                self,
                client=client,
                config=config,
                paths=paths,
                page_number=page_number,
                total_pages=total_pages,
                source_text=source_text,
                glossary_source_text=glossary_source_text,
                context_text=context_text,
                image_data_url=image_data_url,
                image_detail=image_detail,
                attempt1_effort=attempt1_effort,
                page_metadata=page_metadata,
                usage_payload=usage_payload,
                started_monotonic=started_monotonic,
                page_request_started=page_request_started,
                request_timeout_budget_seconds=request_timeout_budget_seconds,
                expected_ar_tokens=expected_ar_tokens,
            )

        ocr_reason = ocr_result.failed_reason or "none"
        self._log(
            f"page={page_number} ocr_used={ocr_result.engine} ocr_chars={ocr_result.chars} "
            f"ocr_failed_reason={ocr_reason} ocr_selected_pass={ocr_result.selected_pass or 'n/a'} "
            f"ocr_candidate_score={float(ocr_result.quality_score or 0.0):.4f}"
        )

        _prompt_build_t0 = time.perf_counter()
        prompt_text = build_page_prompt(
            lang=config.target_lang,
            page_number=page_number,
            total_pages=total_pages,
            source_text=source_text,
            context_text=context_text,
        )
        if ordinary_visual_source and image_data_url:
            prompt_text += (
                "\n<<<VISUAL SOURCE GUIDANCE>>>\n"
                "The attached image shows the whole source page. Translate all readable text visible on it, "
                "including text drawn as outlines, in images, or in marginal notes. The extracted source text "
                "is an aid and may omit visible text. Include each passage once, preserve verbatim identifiers, "
                "and do not infer illegible content.\n<<<END VISUAL SOURCE GUIDANCE>>>"
            )
            if page_evidence_policy is not None:
                from .ordinary_primary_page_evidence import primary_visual_guidance

                prompt_text += "\n" + primary_visual_guidance(
                    config.pdf_path, page_number, sorted(map(int, self._last_state.pages)), glossary_source_text,
                )
        if glossary_block is None:
            prompt_text = self._append_glossary_prompt(prompt_text, config.target_lang,
                source_text=glossary_source_text, page_index=page_number, audit_terminology=applicable_terminology)
        else:
            prompt_text += glossary_block + acronyms.guidance(acronym_rows)
        prompt_text += visual_source.guidance(source_witness)
        from . import ordinary_source_postal_band as postal_band
        postal_rows = []
        postal_direct = source_route == "direct_text" and not ocr_used_for_source and merged_visual_source_text is None
        if saved_audit and postal_band.KEY in saved_audit and postal_direct:
            postal_rows = postal_band.captured_rows(self._last_state, page_number, source_text, expected_ar_tokens or [])
        from .workflow_semantic_audit import capture_source
        page_metadata.update(capture_source(state=self._last_state, run_dir=paths.run_dir,
            page_number=page_number, source_text=source_text, original_source_text=glossary_source_text,
            expected_ar_tokens=expected_ar_tokens, image_data_url=image_data_url,
            applicable_terminology=applicable_terminology, acronym_rows=acronym_rows, postal_rows=postal_rows, postal_direct=postal_direct,
            text_transport_evidence=ocr_result.text_transport_evidence,
            api_ocr_used=bool(ocr_used_for_source and ocr_result.engine == "api"),
            merged_ocr_source=merged_visual_source_text is not None, source_witness=source_witness))
        prompt_text = self._append_prompt_addendum(prompt_text, config.target_lang)
        page_metadata["prompt_build_ms"] = round((time.perf_counter() - _prompt_build_t0) * 1000.0, 3)

        if self._glossary_diagnostics is not None:
            from .glossary_diagnostics import PageCoverageRecord
            _diag_cg_matches = self._glossary_diagnostics._cg_page_matches.get(page_number, {})
            self._glossary_diagnostics.record_page_coverage(PageCoverageRecord(
                page_index=page_number,
                total_pages=total_pages,
                source_route=source_route,
                char_count=int(page_metadata.get("extracted_text_chars", 0) or 0),
                segment_count=len([ln for ln in glossary_source_text.splitlines() if ln.strip()]),
                pkg_token_count=_diag_pkg_token_count,
                cg_entries_active=self._glossary_diagnostics._cg_page_active_counts.get(page_number, 0),
                cg_matches_count=sum(_diag_cg_matches.values()),
                cg_matched_keys=sorted(_diag_cg_matches.keys())[:10],
            ))

        if self._diagnostics_admin_mode:
            from .translation_diagnostics import compute_prompt_metrics, emit_prompt_compiled_event
            _pm = compute_prompt_metrics(
                prompt_text=prompt_text,
                system_instructions=getattr(self, "_system_instructions_text", ""),
                glossary_source_text=glossary_source_text,
            )
            emit_prompt_compiled_event(self._event_collector, page_index=page_number, metrics=_pm)

        def _record_ar_eval_diagnostics(evaluation: OutputEvaluation, *, attempt: int) -> None:
            if config.target_lang != TargetLang.AR:
                return
            if evaluation.ar_autofix_applied_count > 0:
                page_metadata["ar_locked_token_autofix_applied"] = int(
                    int(page_metadata.get("ar_locked_token_autofix_applied", 0) or 0)
                    + int(evaluation.ar_autofix_applied_count)
                )
                self._record_event(
                    event_type="ar_locked_token_autofix_applied",
                    stage="translate",
                    page_index=page_number,
                    decisions={"attempt": int(attempt)},
                    counters={"applied_count": int(evaluation.ar_autofix_applied_count)},
                )
            if evaluation.ok and evaluation.ar_token_details is not None:
                unexpected_count = int(evaluation.ar_token_details.get("unexpected_count", 0) or 0)
                if unexpected_count > 0:
                    detail_counters = {
                        key: int(value)
                        for key, value in evaluation.ar_token_details.items()
                        if isinstance(value, int)
                    }
                    detail_payload = {
                        "ar_violation_samples": list(evaluation.ar_violation_samples or []),
                    }
                    for key, value in evaluation.ar_token_details.items():
                        if isinstance(value, list) and value:
                            detail_payload[key] = value
                    self._record_event(
                        event_type="ar_locked_token_extra_tokens",
                        stage="translate",
                        page_index=page_number,
                        decisions={"attempt": int(attempt)},
                        counters=detail_counters,
                        details=detail_payload,
                    )
            if evaluation.validator_failed and evaluation.ar_token_details is not None:
                detail_counters = {
                    key: int(value)
                    for key, value in evaluation.ar_token_details.items()
                    if isinstance(value, int)
                }
                detail_payload: dict[str, object] = {
                    "validator_defect_reason": evaluation.defect_reason or "",
                    "ar_violation_kind": str(evaluation.ar_violation_kind or ""),
                    "ar_violation_samples": list(evaluation.ar_violation_samples or []),
                }
                for key, value in evaluation.ar_token_details.items():
                    if not isinstance(value, int) and value not in ({}, [], "", None):
                        detail_payload[key] = value
                event_type = "ar_validation_failure"
                if evaluation.ar_violation_kind == "expected_token_mismatch":
                    event_type = "ar_locked_token_violation"
                elif evaluation.ar_violation_kind == "latin_or_digits_outside_wrapped_tokens":
                    event_type = "ar_outside_token_leakage"
                elif evaluation.ar_violation_kind == "unwrapped_token_marker":
                    event_type = "ar_unwrapped_token_marker"
                self._record_event(
                    event_type=event_type,
                    stage="translate",
                    page_index=page_number,
                    decisions={"attempt": int(attempt)},
                    counters=detail_counters,
                    error=evaluation.defect_reason or "Expected locked token mismatch.",
                    details=detail_payload,
                )

        def _apply_evaluation_metadata(evaluation: OutputEvaluation) -> None:
            page_metadata["parser_failed"] = bool(page_metadata["parser_failed"]) or bool(evaluation.parser_failed)
            page_metadata["validator_failed"] = bool(page_metadata["validator_failed"]) or bool(evaluation.validator_failed)
            page_metadata["compliance_defect_outside_text"] = bool(
                page_metadata["compliance_defect_outside_text"]
            ) or bool(evaluation.outside_text)
            if evaluation.defect_reason:
                page_metadata["validator_defect_reason"] = str(evaluation.defect_reason)
            if config.target_lang != TargetLang.AR:
                return
            if evaluation.ar_violation_kind:
                page_metadata["ar_violation_kind"] = str(evaluation.ar_violation_kind)
            if evaluation.ar_violation_samples:
                page_metadata["ar_violation_samples"] = [str(item) for item in evaluation.ar_violation_samples[:3]]
            if isinstance(evaluation.ar_token_details, dict) and evaluation.ar_token_details:
                page_metadata["ar_token_details"] = dict(evaluation.ar_token_details)

        def _apply_quality_checks_metadata(checks: dict[str, Any]) -> None:
            for key in (
                "numeric_mismatches_count",
                "citation_actionable_missing_count",
                "bidi_actionable_count",
                "raw_citation_mismatches_count",
                "raw_bidi_control_count",
                "citation_mismatches_count",
                "citation_marker_delta_abs",
                "parenthesis_delta_abs",
                "source_citation_marker_count",
                "output_citation_marker_count",
                "source_parenthesis_marker_count",
                "output_parenthesis_marker_count",
                "structure_warnings_count",
                "bidi_warnings_count",
                "bidi_control_count",
                "replacement_char_count",
                "extraction_integrity_warnings_count",
            ):
                page_metadata[key] = int(checks.get(key, 0) or 0)
            page_metadata["diagnostic_evidence_basis"] = str(checks.get("diagnostic_evidence_basis", "") or "")
            page_metadata["numeric_missing_sample"] = [str(item) for item in checks.get("numeric_missing_sample", [])[:3]]
            page_metadata["source_paragraphs"] = int(checks.get("source_paragraphs", 0) or 0)
            page_metadata["output_paragraphs"] = int(checks.get("output_paragraphs", 0) or 0)
            page_metadata["detected_lang"] = str(checks.get("detected_lang", "") or "")
            page_metadata["language_ok"] = bool(checks.get("language_ok", True))
            page_metadata["visual_recovery_strategy"] = str(
                checks.get("visual_recovery_strategy", page_metadata.get("visual_recovery_strategy", "")) or ""
            )
            page_metadata["visual_recovery_used"] = bool(
                checks.get("visual_recovery_used", page_metadata.get("visual_recovery_used", False))
            )
            page_metadata["visual_recovery_failed"] = bool(
                checks.get("visual_recovery_failed", page_metadata.get("visual_recovery_failed", False))
            )

        def _finalize_page_metadata() -> None:
            page_metadata["api_calls_count"] = int(api_calls_count)
            page_metadata["translate_seconds"] = round(
                float(page_metadata.get("attempt1_seconds", 0.0) or 0.0)
                + float(page_metadata.get("attempt2_seconds", 0.0) or 0.0),
                3,
            )
            page_metadata["estimated_cost"] = self._estimate_cost_if_available(
                total_input_tokens=int(page_metadata.get("input_tokens", 0) or 0),
                total_output_tokens=int(page_metadata.get("output_tokens", 0) or 0),
                total_reasoning_tokens=int(page_metadata.get("reasoning_tokens", 0) or 0),
            )
            page_metadata["ended_at_iso"] = self._utc_now()
            page_metadata["wall_seconds"] = round(time.perf_counter() - started_monotonic, 3)

        if self._structured_run is None and not source_text.strip() and image_data_url is None:
            page_metadata["source_route_reason"] = "source_text_and_image_unavailable"
            self._record_event(event_type="page_source_unavailable", stage="extract",
                page_index=page_number,
                decisions={"source_text_chars": 0, "image_attached": False,
                           "ocr_mode": config.ocr_mode.value, "image_mode": config.image_mode.value})
            self._log(f"page={page_number} source_unavailable: no text or attached image")
            _finalize_page_metadata()
            return _PageOutcome(status=PageStatus.FAILED, image_used=False, retry_used=False,
                usage=usage_payload, error="source_unavailable", page_metadata=page_metadata)

        attempt1_started = time.perf_counter()
        try:
            attempt1_timeout = self._remaining_request_budget_seconds(
                started_at=page_request_started,
                total_budget_seconds=request_timeout_budget_seconds,
            )
            initial = client.create_page_response(
                instructions=instructions,
                prompt_text=prompt_text,
                effort=attempt1_effort.value,
                image_data_url=image_data_url,
                image_detail=str(page_metadata["image_detail"] or "low"),
                timeout_seconds=attempt1_timeout,
            )
            page_metadata["attempt1_seconds"] = round(time.perf_counter() - attempt1_started, 3)
            api_calls_count += 1
        except ApiCallError as exc:
            page_metadata["attempt1_seconds"] = round(time.perf_counter() - attempt1_started, 3)
            api_calls_count += 1
            page_metadata["status_code"] = exc.status_code
            page_metadata["exception_class"] = exc.exception_class
            page_metadata["transport_retries_count"] = int(exc.transport_retries_count)
            page_metadata["last_backoff_seconds"] = float(exc.last_backoff_seconds)
            page_metadata["backoff_wait_seconds_total"] = float(exc.total_backoff_seconds)
            page_metadata["rate_limit_hit"] = bool(exc.rate_limit_hit)
            page_metadata["request_elapsed_before_failure_seconds"] = round(
                time.perf_counter() - page_request_started,
                3,
            )
            page_metadata["cancel_requested_before_failure"] = bool(self._cancel_event.is_set())
            self._record_event(
                event_type="api_call_failed",
                stage="translate",
                page_index=page_number,
                duration_ms=float(page_metadata["attempt1_seconds"]) * 1000.0,
                counters={
                    "attempt": 1,
                    "transport_retries_count": int(exc.transport_retries_count),
                    "backoff_wait_seconds_total": float(exc.total_backoff_seconds),
                    "rate_limit_hit": bool(exc.rate_limit_hit),
                    "request_timeout_budget_seconds": float(request_timeout_budget_seconds),
                    "request_elapsed_before_failure_seconds": float(
                        page_metadata["request_elapsed_before_failure_seconds"]
                    ),
                },
                error=exc.exception_class,
                details={"request_type": request_type, "cancel_requested": bool(self._cancel_event.is_set())},
            )
            self._log_failure_context(
                page_number=page_number,
                request_type=request_type,
                request_timeout_budget_seconds=float(request_timeout_budget_seconds),
                request_elapsed_before_failure_seconds=float(
                    page_metadata["request_elapsed_before_failure_seconds"]
                ),
                cancel_requested_before_failure=bool(page_metadata["cancel_requested_before_failure"]),
                error=exc.exception_class,
            )
            _finalize_page_metadata()
            failure_error = (
                "authentication_failure"
                if is_provider_auth_failure(
                    self._translation_provider,
                    exception_class=exc.exception_class,
                    status_code=exc.status_code,
                    message=str(exc),
                )
                else "runtime_failure"
            )
            return _PageOutcome(
                status=PageStatus.FAILED,
                image_used=image_used,
                retry_used=False,
                usage=usage_payload,
                error=failure_error,
                page_metadata=page_metadata,
            )
        usage_payload["attempt_1"] = initial.usage
        page_metadata["openai_request_id"] = initial.response_id or ""
        page_metadata["transport_retries_count"] = int(initial.transport_retries_count)
        page_metadata["last_backoff_seconds"] = float(initial.last_backoff_seconds)
        page_metadata["backoff_wait_seconds_total"] = float(initial.total_backoff_seconds)
        page_metadata["rate_limit_hit"] = bool(initial.rate_limit_hit)
        self._accumulate_usage_totals(page_metadata, initial.usage)
        self._record_event(
            event_type="api_call_done",
            stage="translate",
            page_index=page_number,
            duration_ms=float(page_metadata["attempt1_seconds"]) * 1000.0,
            counters={
                "attempt": 1,
                "input_tokens": int(initial.usage.get("input_tokens", 0) or 0),
                "output_tokens": int(initial.usage.get("output_tokens", 0) or 0),
                "reasoning_tokens": int(initial.usage.get("reasoning_tokens", 0) or 0),
                "total_tokens": int(initial.usage.get("total_tokens", 0) or 0),
                "transport_retries_count": int(initial.transport_retries_count),
                "backoff_wait_seconds_total": float(initial.total_backoff_seconds),
                "rate_limit_hit": bool(initial.rate_limit_hit),
                "model": self._translation_model,
                "effort_used": attempt1_effort.value,
            },
        )
        from . import primary_literal_markup as markup
        markup_state, markup_initial, markup_groups = None, None, []
        if saved_audit is not None and markup.KEY in saved_audit:
            # The page's capture was persisted before dispatch. Its checkpoint
            # metadata is committed by the ordinary outcome, not by this worker.
            markup_state = deepcopy(self._last_state)
            markup_state.pages[str(page_number)].update(page_metadata)
            markup_initial, initial_eval, markup_groups = markup.evaluate_initial(
                initial.raw_output, source_text, expected_ar_tokens or [], page_number, saved_audit, acronym_rows=acronym_rows, source_witness=source_witness, postal_rows=postal_rows)
            markup.retain_initial(state=markup_state, run_dir=paths.run_dir, page=page_number,
                recipe=saved_audit, raw=initial.raw_output, response_id=initial.response_id,
                initial=markup_initial, result=initial_eval, groups=markup_groups)
        else:
            initial_eval = self._evaluate_output(
                initial.raw_output,
                config.target_lang,
                expected_ar_tokens=expected_ar_tokens,
                ar_source_text=source_text,
                **source_field_options,
                **inline_join_options,
                **primary_literal_options,
            )
        from .failed_output_evidence import retain_failed_output
        retain_failed_output(paths.run_dir, keep_intermediates=config.keep_intermediates,
            page=page_number, attempt=1, raw_output=initial.raw_output,
            evaluation=initial_eval, expected_tokens=expected_ar_tokens)
        _record_ar_eval_diagnostics(initial_eval, attempt=1)
        _apply_evaluation_metadata(initial_eval)
        if initial_eval.ok and initial_eval.normalized_text is not None:
            from .translation_diagnostics import run_all_quality_checks, emit_validation_summary_event
            _qc = run_all_quality_checks(
                source_text=glossary_source_text,
                output_text=initial_eval.normalized_text,
                target_lang=config.target_lang.value,
                integrity_context={
                    "extraction_integrity_suspect": page_metadata.get("extraction_integrity_suspect", False),
                    "extraction_integrity_reasons": page_metadata.get("extraction_integrity_reasons", []),
                    "vector_gap_count": page_metadata.get("vector_gap_count", 0),
                    "visual_recovery_strategy": page_metadata.get("visual_recovery_strategy", ""),
                    "visual_recovery_used": page_metadata.get("visual_recovery_used", False),
                    "visual_recovery_failed": page_metadata.get("visual_recovery_failed", False),
                },
            )
            _apply_quality_checks_metadata(_qc)
            if self._diagnostics_admin_mode:
                emit_validation_summary_event(self._event_collector, page_index=page_number, checks=_qc)
            output_path = paths.pages_dir / f"page_{page_number:04d}.txt"
            if markup_state is not None:
                page_metadata[markup.PAGE_HASH] = markup.retain_selection(state=markup_state,
                    run_dir=paths.run_dir, page=page_number, recipe=saved_audit, origin="initial",
                    raw=initial.raw_output, response_id=initial.response_id, normalized=initial_eval.normalized_text)
            output_path.write_text(initial_eval.normalized_text, encoding="utf-8")
            _finalize_page_metadata()
            return _PageOutcome(
                status=PageStatus.DONE,
                image_used=image_used,
                retry_used=False,
                usage=usage_payload,
                error=None,
                page_metadata=page_metadata,
            )

        retry_reason = self._retry_reason_from_evaluation(
            initial_eval,
            lang=config.target_lang,
            fallback_reason=initial_eval.defect_reason,
        )
        page_metadata["retry_reason"] = retry_reason
        if retry_reason == "ar_token_violation" and config.target_lang == TargetLang.AR:
            retry_prompt = build_ar_token_retry_prompt(
                initial.raw_output,
                expected_ar_tokens or [],
                source_text=source_text,
                violation_kind=initial_eval.ar_violation_kind,
                defect_reason=initial_eval.defect_reason,
                token_details=initial_eval.ar_token_details,
                **primary_literal_options,
            )
            if initial_eval.ar_violation_kind == "latin_or_digits_outside_wrapped_tokens":
                page_metadata["retry_prompt_type"] = "ar_wrap_correction"
            else:
                page_metadata["retry_prompt_type"] = "ar_token_correction"
        elif retry_reason == "pt_language_leak":
            retry_prompt = build_language_retry_prompt(
                config.target_lang,
                initial.raw_output,
                source_text=source_text,
            )
            page_metadata["retry_prompt_type"] = "language_correction"
        else:
            needs_source_for_repair = bool(
                not str(initial.raw_output or "").strip()
                or len(str(initial.raw_output or "").strip()) < max(40, len(source_text.strip()) // 3)
                or retry_reason in {"empty_output", "incomplete_output", "compliance_failure"}
            )
            retry_prompt = build_retry_prompt(
                config.target_lang,
                initial.raw_output,
                source_text=source_text if needs_source_for_repair else None,
            )
            page_metadata["retry_prompt_type"] = "formatting_and_completeness" if needs_source_for_repair else "formatting"
        retry_prompt += acronyms.guidance(acronym_rows) + visual_source.guidance(source_witness)
        retry_prompt += postal_band.guidance(postal_rows)
        retry_effort = self._resolve_retry_effort(
            config=config,
            retry_reason=retry_reason,
            attempt1_effort=attempt1_effort,
        )
        page_metadata["attempt2_effort"] = retry_effort.value
        remaining_retry_budget = self._remaining_request_budget_seconds(
            started_at=page_request_started,
            total_budget_seconds=request_timeout_budget_seconds,
        )
        if remaining_retry_budget <= 0.0:
            page_metadata["attempt2_seconds"] = 0.0
            page_metadata["status_code"] = None
            page_metadata["exception_class"] = "APITimeoutError"
            page_metadata["request_elapsed_before_failure_seconds"] = round(
                time.perf_counter() - page_request_started,
                3,
            )
            page_metadata["cancel_requested_before_failure"] = bool(self._cancel_event.is_set())
            self._record_event(
                event_type="api_call_failed",
                stage="translate",
                page_index=page_number,
                duration_ms=0.0,
                counters={
                    "attempt": 2,
                    "transport_retries_count": 0,
                    "backoff_wait_seconds_total": 0.0,
                    "rate_limit_hit": False,
                    "request_timeout_budget_seconds": float(request_timeout_budget_seconds),
                    "request_elapsed_before_failure_seconds": float(
                        page_metadata["request_elapsed_before_failure_seconds"]
                    ),
                },
                error="APITimeoutError",
                details={
                    "request_type": request_type,
                    "cancel_requested": bool(self._cancel_event.is_set()),
                    "reason": "request_budget_exhausted_before_retry",
                },
            )
            self._log_failure_context(
                page_number=page_number,
                request_type=request_type,
                request_timeout_budget_seconds=float(request_timeout_budget_seconds),
                request_elapsed_before_failure_seconds=float(
                    page_metadata["request_elapsed_before_failure_seconds"]
                ),
                cancel_requested_before_failure=bool(page_metadata["cancel_requested_before_failure"]),
                error="APITimeoutError",
            )
            _finalize_page_metadata()
            return _PageOutcome(
                status=PageStatus.FAILED,
                image_used=image_used,
                retry_used=True,
                usage=usage_payload,
                error="runtime_failure",
                page_metadata=page_metadata,
            )
        should_attach_retry_image = bool(
            image_data_url is not None
            and (
                not source_text.strip()
                or page_metadata.get("ocr_partial_coverage_suspect")
                or (
                    ordinary_visual_source
                    and retry_reason in {"empty_output", "pt_language_leak", "ar_token_violation"}
                )
            )
        )
        attempt2_started = time.perf_counter()
        try:
            from .usage_accounting import accounting_context
            with accounting_context(self._dispatch_accounting, purpose="correction", page_number=page_number):
                retry = client.create_page_response(
                    instructions=instructions,
                    prompt_text=retry_prompt,
                    effort=retry_effort.value,
                    image_data_url=image_data_url if should_attach_retry_image else None,
                    **(
                        {"image_detail": image_detail}
                        if should_attach_retry_image and image_detail
                        else {}
                    ),
                    timeout_seconds=remaining_retry_budget,
                )
            page_metadata["attempt2_seconds"] = round(time.perf_counter() - attempt2_started, 3)
            api_calls_count += 1
        except ApiCallError as exc:
            page_metadata["attempt2_seconds"] = round(time.perf_counter() - attempt2_started, 3)
            api_calls_count += 1
            page_metadata["status_code"] = exc.status_code
            page_metadata["exception_class"] = exc.exception_class
            page_metadata["transport_retries_count"] = int(page_metadata["transport_retries_count"]) + int(
                exc.transport_retries_count
            )
            page_metadata["last_backoff_seconds"] = float(exc.last_backoff_seconds)
            page_metadata["backoff_wait_seconds_total"] = float(page_metadata["backoff_wait_seconds_total"]) + float(
                exc.total_backoff_seconds
            )
            page_metadata["rate_limit_hit"] = bool(page_metadata["rate_limit_hit"]) or bool(exc.rate_limit_hit)
            page_metadata["request_elapsed_before_failure_seconds"] = round(
                time.perf_counter() - page_request_started,
                3,
            )
            page_metadata["cancel_requested_before_failure"] = bool(self._cancel_event.is_set())
            self._record_event(
                event_type="api_call_failed",
                stage="translate",
                page_index=page_number,
                duration_ms=float(page_metadata["attempt2_seconds"]) * 1000.0,
                counters={
                    "attempt": 2,
                    "transport_retries_count": int(exc.transport_retries_count),
                    "backoff_wait_seconds_total": float(exc.total_backoff_seconds),
                    "rate_limit_hit": bool(exc.rate_limit_hit),
                    "request_timeout_budget_seconds": float(request_timeout_budget_seconds),
                    "request_elapsed_before_failure_seconds": float(
                        page_metadata["request_elapsed_before_failure_seconds"]
                    ),
                },
                error=exc.exception_class,
                details={"request_type": request_type, "cancel_requested": bool(self._cancel_event.is_set())},
            )
            self._log_failure_context(
                page_number=page_number,
                request_type=request_type,
                request_timeout_budget_seconds=float(request_timeout_budget_seconds),
                request_elapsed_before_failure_seconds=float(
                    page_metadata["request_elapsed_before_failure_seconds"]
                ),
                cancel_requested_before_failure=bool(page_metadata["cancel_requested_before_failure"]),
                error=exc.exception_class,
            )
            _finalize_page_metadata()
            failure_error = (
                "authentication_failure"
                if is_provider_auth_failure(
                    self._translation_provider,
                    exception_class=exc.exception_class,
                    status_code=exc.status_code,
                    message=str(exc),
                )
                else "runtime_failure"
            )
            return _PageOutcome(
                status=PageStatus.FAILED,
                image_used=image_used,
                retry_used=True,
                usage=usage_payload,
                error=failure_error,
                page_metadata=page_metadata,
            )
        usage_payload["attempt_2"] = retry.usage
        if not page_metadata["openai_request_id"]:
            page_metadata["openai_request_id"] = retry.response_id or ""
        page_metadata["transport_retries_count"] = int(page_metadata["transport_retries_count"]) + int(
            retry.transport_retries_count
        )
        page_metadata["last_backoff_seconds"] = float(retry.last_backoff_seconds)
        page_metadata["backoff_wait_seconds_total"] = float(page_metadata["backoff_wait_seconds_total"]) + float(
            retry.total_backoff_seconds
        )
        page_metadata["rate_limit_hit"] = bool(page_metadata["rate_limit_hit"]) or bool(retry.rate_limit_hit)
        self._accumulate_usage_totals(page_metadata, retry.usage)
        self._record_event(
            event_type="api_call_done",
            stage="translate",
            page_index=page_number,
            duration_ms=float(page_metadata["attempt2_seconds"]) * 1000.0,
            counters={
                "attempt": 2,
                "input_tokens": int(retry.usage.get("input_tokens", 0) or 0),
                "output_tokens": int(retry.usage.get("output_tokens", 0) or 0),
                "reasoning_tokens": int(retry.usage.get("reasoning_tokens", 0) or 0),
                "total_tokens": int(retry.usage.get("total_tokens", 0) or 0),
                "transport_retries_count": int(retry.transport_retries_count),
                "backoff_wait_seconds_total": float(retry.total_backoff_seconds),
                "rate_limit_hit": bool(retry.rate_limit_hit),
                "model": self._translation_model,
                "effort_used": retry_effort.value,
            },
        )
        if markup_state is not None:
            try:
                retry_eval = markup.evaluate_compliance(retry.raw_output, initial_eval, markup_initial,
                    markup_groups, source_text, expected_ar_tokens or [], saved_audit, acronym_rows=acronym_rows, source_witness=source_witness, postal_rows=postal_rows)
            except markup.PrimaryMarkupError as exc:
                retry_eval = OutputEvaluation(ok=False, normalized_text=None,
                    defect_reason=exc.code, validator_failed=True)
        else:
            retry_eval = self._evaluate_output(
                retry.raw_output,
                config.target_lang,
                expected_ar_tokens=expected_ar_tokens,
                ar_source_text=source_text,
                primary_normalized_text=initial_eval.normalized_text,
                **source_field_options,
                **inline_join_options,
                **(primary_literal_options if primary_literal_options.get("literal_wrapper_policy") in ("lossless_source_components_v2", "lossless_source_components_v3") else {}),
            )
        retain_failed_output(paths.run_dir, keep_intermediates=config.keep_intermediates,
            page=page_number, attempt=2, raw_output=retry.raw_output,
            evaluation=retry_eval, expected_tokens=expected_ar_tokens,
            primary_normalized_text=initial_eval.normalized_text)
        _record_ar_eval_diagnostics(retry_eval, attempt=2)
        _apply_evaluation_metadata(retry_eval)
        if retry_eval.ok and retry_eval.normalized_text is not None:
            from .translation_diagnostics import run_all_quality_checks, emit_validation_summary_event
            _qc = run_all_quality_checks(
                source_text=glossary_source_text,
                output_text=retry_eval.normalized_text,
                target_lang=config.target_lang.value,
                integrity_context={
                    "extraction_integrity_suspect": page_metadata.get("extraction_integrity_suspect", False),
                    "extraction_integrity_reasons": page_metadata.get("extraction_integrity_reasons", []),
                    "vector_gap_count": page_metadata.get("vector_gap_count", 0),
                    "visual_recovery_strategy": page_metadata.get("visual_recovery_strategy", ""),
                    "visual_recovery_used": page_metadata.get("visual_recovery_used", False),
                    "visual_recovery_failed": page_metadata.get("visual_recovery_failed", False),
                },
            )
            _apply_quality_checks_metadata(_qc)
            if self._diagnostics_admin_mode:
                emit_validation_summary_event(self._event_collector, page_index=page_number, checks=_qc)
            output_path = paths.pages_dir / f"page_{page_number:04d}.txt"
            if markup_state is not None:
                page_metadata[markup.PAGE_HASH] = markup.retain_selection(state=markup_state,
                    run_dir=paths.run_dir, page=page_number, recipe=saved_audit, origin="compliance",
                    raw=retry.raw_output, response_id=retry.response_id, normalized=retry_eval.normalized_text)
            output_path.write_text(retry_eval.normalized_text, encoding="utf-8")
            _finalize_page_metadata()
            return _PageOutcome(
                status=PageStatus.DONE,
                image_used=image_used,
                retry_used=True,
                usage=usage_payload,
                error=None,
                page_metadata=page_metadata,
            )

        defect_reason = retry_eval.defect_reason or initial_eval.defect_reason or "compliance_failure"
        if defect_reason:
            page_metadata["validator_defect_reason"] = str(defect_reason)
        page_metadata["retry_reason"] = self._retry_reason_from_evaluation(
            retry_eval,
            lang=config.target_lang,
            fallback_reason=defect_reason,
        )
        _finalize_page_metadata()
        self._log(f"Compliance failure on page {page_number}: {defect_reason}")
        return _PageOutcome(
            status=PageStatus.FAILED,
            image_used=image_used,
            retry_used=True,
            usage=usage_payload,
            error="compliance_failure",
            page_metadata=page_metadata,
        )

    def _append_glossary_prompt(
        self, prompt_text: str, lang: TargetLang, *, source_text: str, page_index: int | None = None,
        audit_terminology: list | None = None,
    ) -> str:
        entries = self._prompt_glossaries_by_lang.get(lang.value, [])
        priority_entries = [
            GlossaryEntry(
                source_text=match.source_text,
                preferred_translation=match.preferred_translation,
                match_mode="exact",
                source_lang="PT",
                tier=match.tier,
            )
            for match in match_legal_header_phrases(source_text, lang.value)
        ]
        priority_entries.extend(build_priority_pt_legal_alias_entries(source_text, entries))
        if not entries and not priority_entries:
            return prompt_text
        detected_source_lang = detect_source_lang_for_glossary(source_text)
        if priority_entries and detected_source_lang == "AUTO":
            detected_source_lang = "PT"
        enabled_tiers = self._enabled_glossary_tiers_by_lang.get(lang.value, [1, 2])
        allowed_tiers = set(enabled_tiers)
        priority_entries = [entry for entry in priority_entries if int(entry.tier) in allowed_tiers]
        matching_entries = filter_entries_for_prompt(
            entries,
            detected_source_lang=detected_source_lang,
            enabled_tiers=enabled_tiers,
        )
        if priority_entries:
            seen_surface_keys = {
                (
                    entry.source_text.casefold(),
                    entry.preferred_translation.casefold(),
                    entry.source_lang,
                    int(entry.tier),
                )
                for entry in priority_entries
            }
            matching_entries = [
                entry
                for entry in matching_entries
                if (
                    entry.source_text.casefold(),
                    entry.preferred_translation.casefold(),
                    entry.source_lang,
                    int(entry.tier),
                )
                not in seen_surface_keys
            ]
        combined_entries = priority_entries + matching_entries
        if not combined_entries:
            return prompt_text
        sorted_entries = priority_entries + sort_entries_for_prompt(matching_entries)
        capped_entries = cap_entries_for_prompt(
            sorted_entries,
            target_lang=lang.value,
            detected_source_lang=detected_source_lang,
            max_entries=50,
            max_chars=6000,
        )
        if not capped_entries:
            return prompt_text
        if self._glossary_diagnostics is not None and page_index is not None:
            self._glossary_diagnostics.record_page_cg_matches(
                page_index=page_index,
                active_entries=capped_entries,
                source_text=source_text,
            )
        glossary_block = format_glossary_for_prompt(
            lang.value,
            capped_entries,
            detected_source_lang=detected_source_lang,
        )
        if glossary_block == "":
            return prompt_text
        if audit_terminology is not None:
            from .pt_legal_glossary_aliases import source_matches_glossary_entry
            audit_terminology.extend({"source_text": entry.source_text,
                "preferred_translation": entry.preferred_translation, "match_mode": entry.match_mode,
                "source_lang": entry.source_lang, "tier": int(entry.tier)} for entry in capped_entries
                if source_matches_glossary_entry(source_text, entry))
        return f"{prompt_text}\n{glossary_block}"

    def _append_prompt_addendum(self, prompt_text: str, lang: TargetLang) -> str:
        addendum = self._prompt_addendum_by_lang.get(lang.value, "").strip()
        if addendum == "":
            return prompt_text
        return "\n".join(
            [
                prompt_text,
                "<<<BEGIN ADDENDUM>>>",
                addendum,
                "<<<END ADDENDUM>>>",
            ]
        )

    def _evaluate_output(
        self,
        raw_output: str,
        lang: TargetLang,
        *,
        expected_ar_tokens: list[str] | None = None,
        ar_source_text: str | None = None,
        primary_normalized_text: str | None = None,
        source_field_policy: str | None = None,
        literal_wrapper_policy: str | None = None,
        source_inline_address_join_policy: str | None = None,
    ) -> OutputEvaluation:
        options = {"source_field_policy": source_field_policy} if source_field_policy is not None else {}
        if literal_wrapper_policy is not None:
            options["literal_wrapper_policy"] = literal_wrapper_policy
        if source_inline_address_join_policy is not None:
            options["source_inline_address_join_policy"] = source_inline_address_join_policy
        return evaluate_workflow_output(
            raw_output,
            lang,
            expected_ar_tokens=expected_ar_tokens,
            ar_source_text=ar_source_text,
            primary_normalized_text=primary_normalized_text,
            **options,
        )

    def _accumulate_usage_totals(self, page_metadata: dict[str, object], usage: dict[str, Any]) -> None:
        for key in ("input_tokens", "output_tokens", "reasoning_tokens", "total_tokens"):
            current = int(page_metadata.get(key, 0) or 0)
            try:
                increment = int(usage.get(key, 0) or 0)
            except Exception:
                increment = 0
            page_metadata[key] = current + max(0, increment)

    def _retry_reason_from_evaluation(
        self,
        evaluation: OutputEvaluation,
        *,
        lang: TargetLang,
        fallback_reason: str | None,
    ) -> str:
        return derive_retry_reason(
            evaluation,
            lang=lang,
            fallback_reason=fallback_reason,
        )

    def _initialize_dispatch_accounting(self, *, config: RunConfig, paths: RunPaths, run_state: RunState,
                                        resuming_existing: bool = False) -> None:
        """Bind each run generation to one durable journal without resetting history."""
        if self._reviewed_source_context is not None:
            self._structured_run.check_source()
        from .usage_accounting import DispatchAccounting

        from .checkpoint import ordinary_semantic_audit_recipe
        from .semantic_review_model_policy import identity_fields
        saved_semantic = ordinary_semantic_audit_recipe(run_state.settings)
        semantic_identity = identity_fields(saved_semantic) if saved_semantic is not None else {}
        if (semantic_identity and config.budget_cap_usd is not None
                and config.budget_on_exceed == BudgetExceedPolicy.BLOCK):
            raise ValueError("Dedicated semantic review has no verified strict BLOCK reservation envelope.")
        reference = run_state.dispatch_accounting
        if not isinstance(reference, dict):
            raise ValueError("Invalid saved dispatch accounting identity; preserve this run for recovery.")
        if reference:
            identifier = reference.get("id")
            if not isinstance(identifier, str) or re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
                raise ValueError("Invalid saved dispatch accounting identity; preserve this run for recovery.")
            journal_dir = paths.run_dir / "accounting" / identifier
            if not (journal_dir / "dispatch_accounting.json").is_file():
                raise ValueError("Saved dispatch accounting journal is missing; explicit recovery is required.")
        else:
            identifier = uuid.uuid4().hex
            # Old RUNNING/PENDING pages can have an unrecorded paid attempt after
            # a crash. Only a genuinely fresh generation proves no prior calls.
            historical = resuming_existing or any(
                page.get("usage") or page.get("api_calls_count")
                or page.get("status") in {PageStatus.DONE.value, PageStatus.FAILED.value}
                for page in run_state.pages.values() if isinstance(page, dict)
            )
            reference = {"id": identifier, "historical_incomplete": historical}
            journal_dir = paths.run_dir / "accounting" / identifier
        identity = {"accounting_id": identifier, "source_sha256": run_state.pdf_fingerprint,
                    "context_hash": run_state.context_hash, "language": run_state.lang,
                    "protocol": self._translation_protocol,
                    "model": self._translation_model,
                    "protocol_identity": dict(run_state.protocol_identity),
                    "selection": [run_state.selection_start_page, run_state.selection_end_page],
                    "run_started_at": run_state.run_started_at}
        identity.update(semantic_identity)
        arguments = dict(run_dir=journal_dir, run_identity=identity,
                         historical_incomplete=bool(reference.get("historical_incomplete", False)))
        if self._accounting_factory is not None:
            accountant = self._accounting_factory(**arguments)
        else:
            budget = None
            if config.budget_cap_usd is not None and config.budget_on_exceed == BudgetExceedPolicy.BLOCK:
                from .budget_reservations import ReservationBudget
                budget = ReservationBudget(journal_dir / "budget.json", cap_usd=str(config.budget_cap_usd),
                                           identity=identity, create=not bool(run_state.dispatch_accounting))
            accounting_policy = self._accounting_policy
            if not self._accounting_policy_explicit and self._translation_provider == "gemini":
                from .accounting_policy import gemini_accounting_policy
                accounting_policy = gemini_accounting_policy()
            if semantic_identity:
                from .accounting_policy import with_semantic_review_policy
                accounting_policy = with_semantic_review_policy(accounting_policy, semantic_identity["semantic_review_model_policy"])
            accountant = DispatchAccounting(**arguments, budget_context=budget,
                                            **accounting_policy.accounting_arguments())
        if config.budget_cap_usd is not None and config.budget_on_exceed == BudgetExceedPolicy.BLOCK:
            from .budget_reservations import money
            bound_budget = getattr(accountant, "budget_context", None)
            if (not getattr(accountant, "hard_budget", False) or bound_budget is None
                    or money(getattr(bound_budget, "cap_usd", None)) > money(config.budget_cap_usd)):
                raise ValueError("Injected accounting does not enforce the selected BLOCK budget cap.")
        self._dispatch_accounting = accountant
        budget = getattr(accountant, "budget_context", None)
        if self._reviewed_source_context is not None:
            if budget is not None:
                from .budget_reservations import ReservationBudget
                if not isinstance(budget, ReservationBudget):
                    from .ordinary_reviewed_source import OrdinaryReviewedSourceError
                    raise OrdinaryReviewedSourceError("ordinary_source_review_requires_ordinary_accounting")
        else:
            from .acceptance_budget import LegacyAcceptanceBudget
            if isinstance(budget, LegacyAcceptanceBudget):
                from .acceptance_provenance import canonical_run_config
                budget.bind_runtime_context(config=lambda: canonical_run_config(config),
                    preferences=lambda: self._effective_gui_settings)
            if self._acceptance_continuation is not None:
                if (not isinstance(budget, LegacyAcceptanceBudget) or not budget.dispatch_enabled
                        or budget.continuation_identity != self._acceptance_continuation.campaign_identity):
                    raise ValueError("Acceptance continuation requires its matching approved campaign budget.")
        run_state.dispatch_accounting = reference

    def _write_run_summary(
        self,
        *,
        config: RunConfig,
        paths: RunPaths,
        run_state: RunState,
    ) -> Path:
        summary_path = paths.run_dir / "run_summary.json"
        payload = self._build_run_summary_payload(config=config, paths=paths, run_state=run_state)
        from .layout_integration import merge_layout_review_queue
        merge_layout_review_queue(payload, run_state.pages)
        tmp_path = summary_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(summary_path)
        if self._diagnostics_admin_mode:
            from .translation_diagnostics import emit_cost_estimate_event
            # The persisted summary already resolves durable all-call coverage
            # and legacy fallback policy. Diagnostics must not reprice it.
            cost = payload["budget_post_run"]
            emit_cost_estimate_event(
                self._event_collector,
                model=self._translation_model,
                input_tokens=cost.get("input_tokens", 0),
                output_tokens=cost.get("output_tokens", 0),
                reasoning_tokens=cost.get("reasoning_tokens", 0),
                estimated_cost=cost.get("estimated_cost_usd"),
                cost_explanation=cost.get("pricing_explanation", ""),
                cost_estimation_status=payload["cost_estimation_status"],
                dispatch_accounting=payload.get("dispatch_accounting"),
            )
        return summary_path

    def _build_run_summary_payload(
        self,
        *,
        config: RunConfig,
        paths: RunPaths,
        run_state: RunState,
    ) -> dict[str, Any]:
        page_rows: list[tuple[int, dict[str, Any]]] = []
        for key, page in run_state.pages.items():
            try:
                page_number = int(key)
            except ValueError:
                continue
            if isinstance(page, dict):
                page_rows.append((page_number, page))
        page_rows.sort(key=lambda item: item[0])
        failed_rows = [
            (page_number, page)
            for page_number, page in page_rows
            if str(page.get("status", "")).strip().lower() == PageStatus.FAILED.value
        ]

        total_wall_seconds = sum(float(page.get("wall_seconds", 0.0) or 0.0) for _, page in page_rows)
        total_input_tokens = sum(int(page.get("input_tokens", 0) or 0) for _, page in page_rows)
        total_output_tokens = sum(int(page.get("output_tokens", 0) or 0) for _, page in page_rows)
        total_reasoning_tokens = sum(int(page.get("reasoning_tokens", 0) or 0) for _, page in page_rows)
        total_tokens = sum(int(page.get("total_tokens", 0) or 0) for _, page in page_rows)
        from .checkpoint import ordinary_semantic_audit_recipe
        semantic_rollup = None
        if ordinary_semantic_audit_recipe(run_state.settings) is not None:
            from .workflow_semantic_audit import dispatch_rollup
            semantic_rollup = dispatch_rollup(state=run_state, run_dir=paths.run_dir,
                                            accountant=self._dispatch_accounting)
            audit_tokens = semantic_rollup["totals"]
            total_input_tokens += audit_tokens["input_tokens"]
            total_output_tokens += audit_tokens["output_tokens"]
            total_reasoning_tokens += audit_tokens["reasoning_tokens"]
            total_tokens += audit_tokens["total_tokens"]
        gemini_sem_result = self._last_gemini_semantic_review
        if gemini_sem_result is not None:
            total_input_tokens += int(getattr(gemini_sem_result, "input_tokens", 0) or 0)
            total_output_tokens += int(getattr(gemini_sem_result, "output_tokens", 0) or 0)
            total_reasoning_tokens += int(getattr(gemini_sem_result, "reasoning_tokens", 0) or 0)
            total_tokens += int(getattr(gemini_sem_result, "total_tokens", 0) or 0)

        pages_with_images = sum(1 for _, page in page_rows if bool(page.get("image_used", False)))
        pages_with_retries = sum(1 for _, page in page_rows if bool(page.get("retry_used", False)))
        pages_failed = sum(
            1 for _, page in page_rows if str(page.get("status", "")).strip().lower() == PageStatus.FAILED.value
        )
        rate_limit_hits = sum(1 for _, page in page_rows if bool(page.get("rate_limit_hit", False)))
        transport_retries_total = sum(int(page.get("transport_retries_count", 0) or 0) for _, page in page_rows)
        ocr_requested_pages = sum(1 for _, page in page_rows if bool(page.get("ocr_requested", False)))
        ocr_used_pages = sum(
            1
            for _, page in page_rows
            if bool(page.get("ocr_used", False)) or str(page.get("source_route", "")).strip().lower() == "ocr"
        )
        ocr_required_pages = sum(
            1 for _, page in page_rows if str(page.get("ocr_request_reason", "")).strip().lower() == "required"
        )
        ocr_helpful_pages = sum(
            1 for _, page in page_rows if str(page.get("ocr_request_reason", "")).strip().lower() == "helpful"
        )
        ocr_required_unavailable_pages = sum(
            1
            for _, page in page_rows
            if str(page.get("ocr_request_reason", "")).strip().lower() == "required"
            and not bool(page.get("ocr_used", False))
            and (
                "unavailable" in str(page.get("ocr_failed_reason", "")).strip().lower()
                or not bool(page.get("ocr_provider_configured", False))
            )
        )
        ocr_source_profile_values = [
            str(page.get("ocr_source_profile", "") or "").strip()
            for _, page in page_rows
            if str(page.get("ocr_source_profile", "") or "").strip() != ""
        ]
        ocr_local_pass_strategy_values = [
            str(page.get("ocr_local_pass_strategy", "") or "").strip()
            for _, page in page_rows
            if str(page.get("ocr_local_pass_strategy", "") or "").strip() != ""
        ]
        ocr_api_fallback_policy_values = [
            str(page.get("ocr_api_fallback_policy", "") or "").strip()
            for _, page in page_rows
            if str(page.get("ocr_api_fallback_policy", "") or "").strip() != ""
        ]
        ocr_quality_score_values = [
            float(page.get("ocr_quality_score", 0.0) or 0.0)
            for _, page in page_rows
        ]
        ocr_track_enfr_pages = sum(
            1 for _, page in page_rows if str(page.get("ocr_track", "") or "").strip().lower() == "enfr"
        )
        ocr_track_ar_pages = sum(
            1 for _, page in page_rows if str(page.get("ocr_track", "") or "").strip().lower() == "ar"
        )
        ocr_track_enfr_scores = [
            float(page.get("ocr_quality_score", 0.0) or 0.0)
            for _, page in page_rows
            if str(page.get("ocr_track", "") or "").strip().lower() == "enfr"
        ]
        ocr_track_ar_scores = [
            float(page.get("ocr_quality_score", 0.0) or 0.0)
            for _, page in page_rows
            if str(page.get("ocr_track", "") or "").strip().lower() == "ar"
        ]
        ocr_track_enfr_avg = round(
            sum(ocr_track_enfr_scores) / float(len(ocr_track_enfr_scores) or 1),
            4,
        )
        ocr_track_ar_avg = round(
            sum(ocr_track_ar_scores) / float(len(ocr_track_ar_scores) or 1),
            4,
        )
        ocr_track_weighted_score = round(
            (0.60 * ocr_track_enfr_avg) + (0.40 * ocr_track_ar_avg),
            4,
        )
        ocr_source_profile = (
            Counter(ocr_source_profile_values).most_common(1)[0][0]
            if ocr_source_profile_values
            else _ocr_source_profile_for_track(_ocr_track_for_target(config.target_lang))
        )
        ocr_local_pass_strategy = (
            Counter(ocr_local_pass_strategy_values).most_common(1)[0][0]
            if ocr_local_pass_strategy_values
            else OCR_LOCAL_PASS_STRATEGY
        )
        ocr_api_fallback_policy = (
            Counter(ocr_api_fallback_policy_values).most_common(1)[0][0]
            if ocr_api_fallback_policy_values
            else OCR_API_FALLBACK_POLICY
        )
        ocr_quality_score_avg = round(
            sum(ocr_quality_score_values) / float(len(ocr_quality_score_values) or 1),
            4,
        )
        ocr_requested = config.ocr_mode == OcrMode.ALWAYS or ocr_requested_pages > 0
        if config.ocr_mode == OcrMode.OFF:
            ocr_requested = False
        ocr_used = ocr_used_pages > 0
        ocr_provider_configured = bool(self._ocr_provider_configured) if config.ocr_mode != OcrMode.OFF else False
        ocr_preflight_checked = bool(self._ocr_preflight_checked)

        slowest = sorted(page_rows, key=lambda item: float(item[1].get("wall_seconds", 0.0) or 0.0), reverse=True)[:10]
        top_reasoning = sorted(
            page_rows,
            key=lambda item: int(item[1].get("reasoning_tokens", 0) or 0),
            reverse=True,
        )[:10]

        def _row(page_number: int, page: dict[str, Any]) -> dict[str, Any]:
            return {
                "page_number": page_number,
                "wall_seconds": float(page.get("wall_seconds", 0.0) or 0.0),
                "reasoning_tokens": int(page.get("reasoning_tokens", 0) or 0),
                "image_bytes": int(page.get("image_bytes", 0) or 0),
                "retry_used": bool(page.get("retry_used", False)),
            }

        selected_pages_count = int(run_state.selection_page_count or len(page_rows))
        avg_image_bytes = 0.0
        if pages_with_images > 0:
            avg_image_bytes = (
                sum(int(page.get("image_bytes", 0) or 0) for _, page in page_rows if bool(page.get("image_used", False)))
                / float(pages_with_images)
            )

        effort_policy = self._resolve_effort_policy_label(config)
        # Reporting/rebuild is read-only and must never resolve ambient credentials.
        auth_source_payload = dict(self._credential_source_payload)
        if str(run_state.run_status or "").strip().lower() == "authentication_failure":
            suspected_cause = "authentication_failure"
            evidence = ["authentication failure classified from run_status"]
        else:
            suspected_cause, evidence = self._classify_suspected_cause(
                selected_pages_count=selected_pages_count,
                pages_with_images=pages_with_images,
                avg_image_bytes=avg_image_bytes,
                total_reasoning_tokens=total_reasoning_tokens,
                total_tokens=total_tokens,
                effort_policy=effort_policy,
                pages_with_retries=pages_with_retries,
                rate_limit_hits=rate_limit_hits,
                transport_retries_total=transport_retries_total,
            )

        total_cost_estimate = self._estimate_cost_if_available(
            total_input_tokens=total_input_tokens,
            total_output_tokens=total_output_tokens,
            total_reasoning_tokens=total_reasoning_tokens,
        )
        decisions_opt_in = bool(
            config.gemini_decisions_advisory_enabled and self._translation_provider == "gemini"
        )
        structural_peripheral_omissions: list[dict[str, Any]] = []
        structural_peripheral_audit_error = ""
        peripheral_audit_status = "not_applicable"
        quality_page_rows: list[tuple[int, Mapping[str, Any]]] = list(page_rows)
        if self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL:
            try:
                from .gemini_structural_runner import load_structural_bundles, structural_pages_available
                from .source_structural_evidence import extract_source_structural_evidence
                from .translation_audit import audit_structural_bundles

                structural_page_nums = [
                    pnum for pnum, _ in page_rows
                ]
                if structural_pages_available(paths.pages_dir, structural_page_nums):
                    bundles = load_structural_bundles(
                        run_dir=paths.run_dir,
                        pages_dir=paths.pages_dir,
                        page_numbers=structural_page_nums,
                    )
                    src_periph_map = {}
                    if str(config.pdf_path).lower().endswith(".pdf") and config.pdf_path.exists():
                        for pnum in structural_page_nums:
                            src_periph_map[pnum] = extract_source_structural_evidence(config.pdf_path, pnum - 1).peripheral_items
                    bundle_audit = audit_structural_bundles(
                        bundles,
                        source_peripheral_by_page=src_periph_map,
                    )
                    structural_peripheral_omissions = list(bundle_audit.get("peripheral_omissions") or [])
                    peripheral_audit_status = "omissions_found" if structural_peripheral_omissions else "passed"
                    if structural_peripheral_omissions:
                        omissions_by_page: dict[int, list[str]] = {}
                        for entry in structural_peripheral_omissions:
                            ep = int(entry.get("page_number") or 0)
                            ez = str(entry.get("zone") or "")
                            if ep > 0 and ez:
                                omissions_by_page.setdefault(ep, []).append(ez)
                        enriched_rows: list[tuple[int, Mapping[str, Any]]] = []
                        for pnum, page_map in page_rows:
                            zones = omissions_by_page.get(pnum)
                            if zones:
                                updated_map = dict(page_map)
                                updated_map["peripheral_omission_count"] = len(zones)
                                updated_map["peripheral_omitted_zones"] = zones
                                enriched_rows.append((pnum, updated_map))
                            else:
                                enriched_rows.append((pnum, page_map))
                        quality_page_rows = enriched_rows
            except Exception as exc:  # noqa: BLE001
                structural_peripheral_omissions = []
                structural_peripheral_audit_error = type(exc).__name__
                peripheral_audit_status = "audit_error"
                self._record_event(
                    event_type="structural_peripheral_audit_failed",
                    stage="audit",
                    error=structural_peripheral_audit_error,
                )
                quality_page_rows = [
                    (pnum, {**dict(page_map), "peripheral_audit_failed": True})
                    for pnum, page_map in page_rows
                ]
        quality_risk_payload = build_quality_risk_summary(
            quality_page_rows,
            target_lang=config.target_lang.value,
            decisions_advisory_enabled=decisions_opt_in,
            decisions_accountant=self._dispatch_accounting,
        )
        advisor_rows = [page for _, page in page_rows]
        advisor_recommendation = build_ocr_image_advisor(
            rows=advisor_rows,
            target_lang=config.target_lang.value,
            current_ocr_mode=config.ocr_mode.value,
            current_image_mode=config.image_mode.value,
            source="run_summary",
            decisions_advisory_enabled=decisions_opt_in,
            decisions_accountant=self._dispatch_accounting,
        )
        advisor_recommendation_applied = (
            self._advisor_recommendation_applied
            if isinstance(self._advisor_recommendation_applied, bool)
            else None
        )
        self._budget_post_run_packet = self._build_budget_post_run_packet(
            total_input_tokens=total_input_tokens,
            total_output_tokens=total_output_tokens,
            total_reasoning_tokens=total_reasoning_tokens,
        )
        post_status = str(self._budget_post_run_packet.get("estimation_status", "unavailable") or "unavailable")
        cost_estimation_status = str(self._cost_estimation_status or "").strip() or post_status
        dispatch_summary = (self._dispatch_accounting.summary()
                            if self._dispatch_accounting is not None else None)
        if dispatch_summary is not None and dispatch_summary.get("call_count", 0):
            complete = dispatch_summary.get("coverage_status") == "complete"
            total_cost_estimate = float(dispatch_summary["cost_usd"]) if complete else None
            cost_estimation_status = "measured_all_calls" if complete else "incomplete_all_calls"
            dispatch_totals = dispatch_summary.get("totals", {})
            price_metadata = dispatch_summary.get("pricing_snapshot")
            self._budget_post_run_packet.update(
                estimation_status=cost_estimation_status,
                estimation_reason="Durable provider-dispatch accounting; unavailable usage or prices remain unknown.",
                estimated_cost_usd=total_cost_estimate, cap_exceeded=(
                    total_cost_estimate > config.budget_cap_usd
                    if total_cost_estimate is not None and config.budget_cap_usd is not None else None),
                reasoning_tokens_included_in_output=True,
                input_tokens=dispatch_totals.get("input_tokens", 0),
                output_tokens=dispatch_totals.get("output_tokens", 0),
                reasoning_tokens=dispatch_totals.get("reasoning_tokens", 0),
                cached_input_tokens=dispatch_totals.get("cached_input_tokens", 0),
                cache_write_tokens=dispatch_totals.get("cache_write_tokens", 0),
                total_tokens=dispatch_totals.get("total_tokens", 0),
                token_coverage="observed_dispatches_only" if not complete else "all_dispatches",
                pricing_snapshot=price_metadata,
                pricing_source="verified_snapshot" if price_metadata else "unavailable",
                pricing_explanation=("Frozen provider/model price snapshot; see pricing_snapshot."
                                     if price_metadata else "No verified price snapshot; complete cost is unknown."),
            )
        elif run_state.protocol_identity or (dispatch_summary and dispatch_summary.get("historical_incomplete")):
            # Existing aggregate pricing cannot certify all-call cost for this
            # candidate: OCR/auth/cache/uncertain failures are not all metered.
            # Retain provider token evidence, but do not claim measured savings.
            total_cost_estimate = None
            cost_estimation_status = "not_evaluated_all_calls"
            self._budget_post_run_packet.update(
                estimation_status=cost_estimation_status,
                estimation_reason="Structured candidate has translation usage only; all-call cost is not evaluated.",
                estimated_cost_usd=None, cap_exceeded=None,
                total_tokens=total_input_tokens + total_output_tokens,
                reasoning_tokens_included_in_output=True,
            )
        failure_context: dict[str, Any] = {}
        if run_state.failure_context:
            failure_context = dict(run_state.failure_context)
            failure_context.setdefault("credential_source", auth_source_payload)
        elif failed_rows:
            failed_page_number, failed_page = failed_rows[0]
            failure_context = {
                "scope": "page",
                "page_number": int(failed_page_number),
                "error": str(failed_page.get("error", "") or ""),
                "status_code": failed_page.get("status_code"),
                "exception_class": str(failed_page.get("exception_class", "") or ""),
                "retry_reason": str(failed_page.get("retry_reason", "") or ""),
                "validator_defect_reason": str(failed_page.get("validator_defect_reason", "") or ""),
                "ar_violation_kind": str(failed_page.get("ar_violation_kind", "") or ""),
                "ar_violation_samples": [
                    str(item)
                    for item in failed_page.get("ar_violation_samples", [])
                    if str(item or "").strip() != ""
                ],
                "ar_token_details": (
                    dict(failed_page.get("ar_token_details", {}))
                    if isinstance(failed_page.get("ar_token_details"), dict)
                    else {}
                ),
                "request_type": str(failed_page.get("request_type", "") or ""),
                "request_timeout_budget_seconds": float(
                    failed_page.get("request_timeout_budget_seconds", 0.0) or 0.0
                ),
                "request_elapsed_before_failure_seconds": float(
                    failed_page.get("request_elapsed_before_failure_seconds", 0.0) or 0.0
                ),
                "cancel_requested_before_failure": bool(
                    failed_page.get("cancel_requested_before_failure", False)
                ),
                "credential_source": auth_source_payload,
                "message": "",
            }

        from .checkpoint import ordinary_semantic_audit_recipe

        run_semantic_recipe = ordinary_semantic_audit_recipe(run_state.settings)
        run_semantic_qual = run_state.settings.get("ordinary_semantic_audit_qualification")
        if str(run_state.run_status or "") == "semantic_audit_failed":
            semantic_review_status = "failed"
        elif run_semantic_recipe is not None and str(run_state.run_status or "") == "completed":
            semantic_review_status = "performed"
        elif isinstance(run_semantic_qual, Mapping) and run_semantic_qual.get("audit_not_run") == "selected_page_limit":
            semantic_review_status = "skipped_page_limit"
        elif self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL:
            semantic_review_status = "not_applicable_structural_protocol"
        elif config.target_lang != TargetLang.AR:
            semantic_review_status = "not_applicable_language"
        elif run_state.settings.get("ordinary_auto_layout_policy") is None:
            semantic_review_status = "not_applicable_non_browser_run"
        else:
            semantic_review_status = "not_run"

        from .gemini_structural_semantic_review import build_quality_verification_payload

        completeness_signals_by_page: dict[int, list[str]] = {}
        for pnum, page in page_rows:
            sigs = page.get("completeness_signals")
            if isinstance(sigs, list) and sigs:
                completeness_signals_by_page[int(pnum)] = [str(s) for s in sigs if str(s or "").strip()]

        structural_validation_performed = bool(
            self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL and int(run_state.done_count or 0) > 0
        )
        semantic_policy = normalize_gemini_semantic_review_policy(
            getattr(config, "gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
            default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
        )
        has_partial_docx = bool(
            paths.run_dir is not None
            and any(paths.run_dir.glob("*_PARTIAL.docx"))
        )
        quality_verification = build_quality_verification_payload(
            translation_protocol=self._translation_protocol,
            run_status=str(run_state.run_status or ""),
            has_partial_docx=has_partial_docx,
            structural_validation_performed=structural_validation_performed,
            peripheral_audit_status=peripheral_audit_status,
            peripheral_audit_error=structural_peripheral_audit_error or None,
            peripheral_omissions=structural_peripheral_omissions,
            completeness_signals_by_page=completeness_signals_by_page,
            review_queue_count=int(quality_risk_payload.get("review_queue_count", 0) or 0),
            semantic_policy=semantic_policy,
            semantic_review_result=self._last_gemini_semantic_review,
            legacy_semantic_review_status=semantic_review_status,
            run_dir=paths.run_dir,
        )
        existing_review_queue = [
            dict(item)
            for item in (quality_risk_payload.get("review_queue") or [])
            if isinstance(item, Mapping)
        ]
        existing_review_pages = {int(item.get("page_number") or 0) for item in existing_review_queue}
        for warn in quality_verification.get("warnings") or []:
            if not isinstance(warn, Mapping) or warn.get("resolved"):
                continue
            if warn.get("severity") not in {"critical", "high"}:
                continue
            wp = int(warn.get("page_number") or 0)
            if wp > 0 and wp not in existing_review_pages:
                existing_review_pages.add(wp)
                existing_review_queue.append(
                    {
                        "page_number": wp,
                        "score": 1.0 if warn.get("severity") == "critical" else 0.75,
                        "status": str(quality_verification.get("semantic_review_status") or "manual_review_required"),
                        "reasons": [str(warn.get("category") or "semantic_warning")],
                        "recommended_action": str(warn.get("action_needed") or warn.get("message") or ""),
                    }
                )
        existing_review_queue.sort(key=lambda item: (-float(item.get("score", 0.0) or 0.0), int(item.get("page_number") or 0)))
        quality_risk_payload["review_queue"] = existing_review_queue
        quality_risk_payload["review_queue_count"] = len(existing_review_queue)
        if quality_verification.get("critical_unresolved_count", 0) > 0:
            quality_risk_payload["quality_risk_score"] = max(
                float(quality_risk_payload.get("quality_risk_score", 0.0) or 0.0),
                0.85,
            )
        elif quality_verification.get("high_unresolved_count", 0) > 0:
            quality_risk_payload["quality_risk_score"] = max(
                float(quality_risk_payload.get("quality_risk_score", 0.0) or 0.0),
                0.55,
            )

        payload: dict[str, Any] = {
            "run_id": run_state.run_started_at or paths.run_started_at,
            "pdf_path": str(config.pdf_path),
            "lang": config.target_lang.value,
            "run_status": str(run_state.run_status or ""),
            "halt_reason": str(run_state.halt_reason or ""),
            "selected_pages_count": selected_pages_count,
            "effort_policy": effort_policy,
            "image_mode": config.image_mode.value,
            "cost_estimation_status": cost_estimation_status,
            "cost_profile_id": self._cost_profile_id,
            "budget_cap_usd": self._budget_cap_usd,
            "budget_decision": self._budget_decision,
            "budget_decision_reason": self._budget_decision_reason,
            "budget_pre_run": dict(self._budget_pre_run_packet or {}),
            "budget_post_run": dict(self._budget_post_run_packet or {}),
            "pipeline": {
                "image_mode": config.image_mode.value,
                "ocr_mode": config.ocr_mode.value,
                "ocr_engine": config.ocr_engine.value,
                "ocr_requested": bool(ocr_requested),
                "ocr_used": bool(ocr_used),
                "ocr_provider_configured": bool(ocr_provider_configured),
                "ocr_requested_pages": int(ocr_requested_pages),
                "ocr_used_pages": int(ocr_used_pages),
                "ocr_required_pages": int(ocr_required_pages),
                "ocr_helpful_pages": int(ocr_helpful_pages),
                "ocr_required_unavailable_pages": int(ocr_required_unavailable_pages),
                "ocr_preflight_checked": bool(ocr_preflight_checked),
                "ocr_source_profile": ocr_source_profile,
                "ocr_local_pass_strategy": ocr_local_pass_strategy,
                "ocr_api_fallback_policy": ocr_api_fallback_policy,
                "ocr_quality_score_avg": float(ocr_quality_score_avg),
                "ocr_track_enfr_pages": int(ocr_track_enfr_pages),
                "ocr_track_ar_pages": int(ocr_track_ar_pages),
                "ocr_track_weighting": {
                    "enfr": 0.60,
                    "ar": 0.40,
                },
                "ocr_track_quality_packet": {
                    "enfr_avg": float(ocr_track_enfr_avg),
                    "ar_avg": float(ocr_track_ar_avg),
                    "weighted_score": float(ocr_track_weighted_score),
                },
            },
            "totals": {
                "total_wall_seconds": round(total_wall_seconds, 3),
                "total_cost_estimate_if_available": total_cost_estimate,
                "total_input_tokens": total_input_tokens,
                "total_output_tokens": total_output_tokens,
                "total_reasoning_tokens": total_reasoning_tokens,
                "total_tokens": total_tokens,
            },
            "counts": {
                "pages_with_images": pages_with_images,
                "pages_with_retries": pages_with_retries,
                "pages_failed": pages_failed,
                "rate_limit_hits": rate_limit_hits,
                "transport_retries_total": transport_retries_total,
            },
            "top_slowest_pages": [_row(page_number, page) for page_number, page in slowest],
            "top_reasoning_pages": [_row(page_number, page) for page_number, page in top_reasoning],
            "suspected_cause": suspected_cause,
            "evidence": evidence,
            "failure_context": failure_context,
            "advisor_recommendation_applied": advisor_recommendation_applied,
            "advisor_recommendation": dict(advisor_recommendation),
            "quality_risk_score": quality_risk_payload.get("quality_risk_score", 0.0),
            "review_queue_count": quality_risk_payload.get("review_queue_count", 0),
            "review_queue": quality_risk_payload.get("review_queue", []),
            "peripheral_omission_count": len(structural_peripheral_omissions),
            "peripheral_omissions": structural_peripheral_omissions,
            "quality_verification": quality_verification,
            **(
                {"structural_parity_advisory": dict(self._last_structural_advisory)}
                if isinstance(self._last_structural_advisory, Mapping)
                else {}
            ),
            **(
                {"decisions_advisory": quality_risk_payload["decisions_advisory"]}
                if "decisions_advisory" in quality_risk_payload
                else {}
            ),
        }
        if dispatch_summary is not None:
            payload["dispatch_accounting"] = dispatch_summary
        if isinstance(config.gmail_batch_context, dict) and config.gmail_batch_context:
            payload["gmail_batch_context"] = {
                "source": str(config.gmail_batch_context.get("source", "") or ""),
                "session_id": str(config.gmail_batch_context.get("session_id", "") or ""),
                "message_id": str(config.gmail_batch_context.get("message_id", "") or ""),
                "thread_id": str(config.gmail_batch_context.get("thread_id", "") or ""),
                "selected_attachment_filename": str(
                    config.gmail_batch_context.get("selected_attachment_filename", "") or ""
                ),
                "selected_attachment_count": int(
                    config.gmail_batch_context.get("selected_attachment_count", 0) or 0
                ),
                "selected_target_lang": str(
                    config.gmail_batch_context.get("selected_target_lang", "") or ""
                ),
                "selected_start_page": int(
                    config.gmail_batch_context.get("selected_start_page", 0) or 0
                ),
                "gmail_batch_session_report_path": str(
                    config.gmail_batch_context.get("gmail_batch_session_report_path", "") or ""
                ),
            }
        if self._diagnostics_admin_mode:
            api_calls_total = sum(int(page.get("api_calls_count", 0) or 0) for _, page in page_rows)
            if semantic_rollup is not None:
                api_calls_total += semantic_rollup["provider_dispatch_count"]
            if gemini_sem_result is not None:
                api_calls_total += int(getattr(gemini_sem_result, "api_calls_count", 0) or 0)
            backoff_wait_seconds_total = sum(
                float(page.get("backoff_wait_seconds_total", 0.0) or 0.0) for _, page in page_rows
            )
            extract_seconds_total = sum(float(page.get("extract_seconds", 0.0) or 0.0) for _, page in page_rows)
            ocr_seconds_total = sum(float(page.get("ocr_seconds", 0.0) or 0.0) for _, page in page_rows)
            translate_seconds_total = sum(float(page.get("translate_seconds", 0.0) or 0.0) for _, page in page_rows)
            page_rollups = [
                {
                    "page_number": page_number,
                    "status": str(page.get("status", "") or ""),
                    "source_route": str(page.get("source_route", "") or ""),
                    "source_route_reason": str(page.get("source_route_reason", "") or ""),
                    "image_used": bool(page.get("image_used", False)),
                    "image_decision_reason": str(page.get("image_decision_reason", "") or ""),
                    "ocr_requested": bool(page.get("ocr_requested", False)),
                    "ocr_request_reason": str(page.get("ocr_request_reason", "not_requested") or "not_requested"),
                    "ocr_used": bool(page.get("ocr_used", False)),
                    "ocr_provider_configured": bool(page.get("ocr_provider_configured", False)),
                    "ocr_engine_used": str(page.get("ocr_engine_used", "") or ""),
                    "ocr_failed_reason": str(page.get("ocr_failed_reason", "") or ""),
                    "ocr_failure_category": str(page.get("ocr_failure_category", "") or ""),
                    "ocr_quality_score": float(page.get("ocr_quality_score", 0.0) or 0.0),
                    "ocr_candidate_quality_score": float(page.get("ocr_candidate_quality_score", 0.0) or 0.0),
                    "ocr_selected_pass": str(page.get("ocr_selected_pass", "") or ""),
                    "ocr_attempts_count": int(page.get("ocr_attempts_count", 0) or 0),
                    "ocr_track": str(page.get("ocr_track", "") or ""),
                    "ocr_source_profile": str(page.get("ocr_source_profile", "") or ""),
                    "ocr_local_pass_strategy": str(page.get("ocr_local_pass_strategy", "") or ""),
                    "ocr_api_fallback_policy": str(page.get("ocr_api_fallback_policy", "") or ""),
                    "extraction_quality_signals": (
                        list(page.get("extraction_quality_signals", []))
                        if isinstance(page.get("extraction_quality_signals", []), list)
                        else []
                    ),
                    "wall_seconds": float(page.get("wall_seconds", 0.0) or 0.0),
                    "extract_seconds": float(page.get("extract_seconds", 0.0) or 0.0),
                    "ocr_seconds": float(page.get("ocr_seconds", 0.0) or 0.0),
                    "translate_seconds": float(page.get("translate_seconds", 0.0) or 0.0),
                    "api_calls_count": int(page.get("api_calls_count", 0) or 0),
                    "transport_retries_count": int(page.get("transport_retries_count", 0) or 0),
                    "backoff_wait_seconds_total": float(page.get("backoff_wait_seconds_total", 0.0) or 0.0),
                    "rate_limit_hit": bool(page.get("rate_limit_hit", False)),
                    "input_tokens": int(page.get("input_tokens", 0) or 0),
                    "output_tokens": int(page.get("output_tokens", 0) or 0),
                    "reasoning_tokens": int(page.get("reasoning_tokens", 0) or 0),
                    "total_tokens": int(page.get("total_tokens", 0) or 0),
                    "estimated_cost": page.get("estimated_cost"),
                    "exception_class": str(page.get("exception_class", "") or ""),
                    "error": str(page.get("error", "") or ""),
                    "retry_reason": str(page.get("retry_reason", "") or ""),
                    "request_type": str(page.get("request_type", "") or ""),
                    "request_timeout_budget_seconds": float(page.get("request_timeout_budget_seconds", 0.0) or 0.0),
                    "request_elapsed_before_failure_seconds": float(
                        page.get("request_elapsed_before_failure_seconds", 0.0) or 0.0
                    ),
                    "cancel_requested_before_failure": bool(page.get("cancel_requested_before_failure", False)),
                }
                for page_number, page in page_rows
            ]
            payload["diagnostics"] = {
                "schema_version": "admin_diagnostics_v1",
                "stage_timings_ms": dict(self._run_stage_timings_ms),
                "api_calls_total": api_calls_total,
                "backoff_wait_seconds_total": round(backoff_wait_seconds_total, 3),
                "extract_seconds_total": round(extract_seconds_total, 3),
                "ocr_seconds_total": round(ocr_seconds_total, 3),
                "translate_seconds_total": round(translate_seconds_total, 3),
                "events_path": str(paths.run_dir / "run_events.jsonl"),
                "page_rollups": page_rollups,
            }
        if semantic_rollup is not None:
            payload["ordinary_semantic_audit"] = {
                "recipe": ordinary_semantic_audit_recipe(run_state.settings),
                "manifest_path": str(paths.run_dir / "semantic_audit" / "manifest.json"),
                "accounting": semantic_rollup, "human_review_completed": False,
                "visual_coverage": "text_only_configured_image_off"
                    if config.image_mode == ImageMode.OFF else "source_image_available",
            }
        from .checkpoint import ordinary_semantic_audit_qualification
        semantic_qualification = ordinary_semantic_audit_qualification(run_state.settings)
        if semantic_qualification is not None:
            payload["ordinary_semantic_audit"] = {**semantic_qualification, "human_review_completed": False}
        currency = os.getenv("LEGALPDF_COST_CURRENCY", "").strip()
        if currency:
            payload["cost_currency"] = currency.upper()
        return payload

    def _resolve_effort_policy_label(self, config: RunConfig) -> str:
        policy = getattr(config, "effort_policy", None)
        if policy is not None:
            value = getattr(policy, "value", None)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
            if isinstance(policy, str) and policy.strip():
                return policy.strip().lower()
        return "fixed_xhigh" if config.effort == ReasoningEffort.XHIGH else "fixed_high"

    def _resolve_attempt1_effort(
        self,
        *,
        config: RunConfig,
        image_used: bool,
        ordered_text_chars: int,
    ) -> ReasoningEffort:
        policy = self._resolve_effort_policy_label(config)
        if policy == "fixed_high":
            return ReasoningEffort.HIGH
        if policy == "fixed_xhigh":
            return ReasoningEffort.XHIGH

        # Adaptive policy.
        if self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL:
            return (
                ReasoningEffort.HIGH
                if config.target_lang in (TargetLang.EN, TargetLang.FR)
                or config.effort not in (ReasoningEffort.HIGH, ReasoningEffort.XHIGH)
                else config.effort
            )
        if config.target_lang in (TargetLang.EN, TargetLang.FR):
            if (
                config.allow_xhigh_escalation
                and image_used
                and ordered_text_chars < 20
            ):
                return ReasoningEffort.XHIGH
            return ReasoningEffort.HIGH

        # AR adaptive keeps user's selected baseline but can escalate to xhigh per-page.
        base = config.effort if config.effort in (ReasoningEffort.HIGH, ReasoningEffort.XHIGH) else ReasoningEffort.HIGH
        if (
            config.allow_xhigh_escalation
            and image_used
            and ordered_text_chars < 20
        ):
            return ReasoningEffort.XHIGH
        return base

    def _resolve_retry_effort(
        self,
        *,
        config: RunConfig,
        retry_reason: str | None = None,
        attempt1_effort: ReasoningEffort | None = None,
    ) -> ReasoningEffort:
        policy = self._resolve_effort_policy_label(config)
        if policy == "adaptive" and config.target_lang in (TargetLang.EN, TargetLang.FR):
            return ReasoningEffort.HIGH
        if (
            self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL
            or str(getattr(getattr(config, "translation_provider", None), "value", getattr(config, "translation_provider", "")) or "").strip().lower() == "gemini"
        ):
            if (
                policy == "adaptive"
                and config.allow_xhigh_escalation
                and attempt1_effort == ReasoningEffort.HIGH
                and retry_reason
                in {
                    "empty_structural_body",
                    "incomplete_source_coverage",
                    "incomplete_source_identifiers",
                    "incomplete_visual_page_coverage",
                    "numbered_sequence_gap",
                    "invalid_structural_json",
                    "invalid_structural_schema",
                }
            ):
                return ReasoningEffort.XHIGH
            if attempt1_effort in (ReasoningEffort.HIGH, ReasoningEffort.XHIGH):
                return attempt1_effort
            if config.effort in (ReasoningEffort.HIGH, ReasoningEffort.XHIGH):
                return config.effort
            return ReasoningEffort.HIGH
        if config.target_lang == TargetLang.AR and retry_reason == "ar_token_violation":
            if attempt1_effort in (ReasoningEffort.HIGH, ReasoningEffort.XHIGH):
                return attempt1_effort
            if config.effort in (ReasoningEffort.HIGH, ReasoningEffort.XHIGH):
                return config.effort
            return ReasoningEffort.HIGH
        return ReasoningEffort.MEDIUM

    def _translation_request_type(self, *, image_used: bool) -> str:
        return "image_backed" if image_used else "text_only"

    def _translation_request_timeout_seconds(self, *, image_used: bool) -> float:
        if image_used:
            return max(5.0, float(self._translation_timeout_image_seconds))
        return max(5.0, float(self._translation_timeout_text_seconds))

    def _remaining_request_budget_seconds(
        self,
        *,
        started_at: float,
        total_budget_seconds: float,
    ) -> float:
        return max(0.0, float(total_budget_seconds) - (time.perf_counter() - started_at))

    def _classify_suspected_cause(
        self,
        *,
        selected_pages_count: int,
        pages_with_images: int,
        avg_image_bytes: float,
        total_reasoning_tokens: int,
        total_tokens: int,
        effort_policy: str,
        pages_with_retries: int,
        rate_limit_hits: int,
        transport_retries_total: int,
    ) -> tuple[str, list[str]]:
        return classify_summary_cause(
            SummarySignalInputs(
                selected_pages_count=selected_pages_count,
                pages_with_images=pages_with_images,
                avg_image_bytes=avg_image_bytes,
                total_reasoning_tokens=total_reasoning_tokens,
                total_tokens=total_tokens,
                effort_policy=effort_policy,
                pages_with_retries=pages_with_retries,
                rate_limit_hits=rate_limit_hits,
                transport_retries_total=transport_retries_total,
            )
        )

    def _estimate_cost_if_available(
        self,
        *,
        total_input_tokens: int,
        total_output_tokens: int,
        total_reasoning_tokens: int,
    ) -> float | None:
        pricing = resolve_pricing(self._translation_model)
        if pricing.status != "available" or pricing.rates is None:
            return None
        return estimate_cost_usd(
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            reasoning_tokens=total_reasoning_tokens,
            rates=pricing.rates,
        )

    def _build_budget_pre_run_packet(
        self,
        *,
        config: RunConfig,
        selected_pages: list[int],
        selected_pages_count: int,
    ) -> dict[str, Any]:
        sample_pages = deterministic_sample_pages(selected_pages, max_samples=3)
        sampled_char_counts: list[int] = []
        sample_failures: list[str] = []
        reviewed_lane = self._structured_run is not None and self._structured_run.reviewed_evidence is not None
        if reviewed_lane:
            self._structured_run.check_source()
        for page_number in sample_pages:
            try:
                if reviewed_lane:
                    blocks = self._structured_run.reviewed_sources[page_number]["source_structure"]["blocks"]
                    sampled_char_counts.append(len("\n".join(b["text"] for b in blocks).strip()))
                    continue
                ordered = extract_ordered_page_text(config.pdf_path, page_number - 1)
                sampled_char_counts.append(len((ordered.text or "").strip()))
            except Exception as exc:  # noqa: BLE001
                sample_failures.append(f"page={page_number}:{type(exc).__name__}")

        pre_run_tokens = estimate_pre_run_tokens(
            selected_pages_count=selected_pages_count,
            sampled_page_char_counts=sampled_char_counts,
            target_lang=config.target_lang,
            effort_policy=config.effort_policy,
            image_mode=ImageMode.OFF if reviewed_lane else config.image_mode,
            ocr_mode=OcrMode.OFF if reviewed_lane else config.ocr_mode,
        )
        pricing = resolve_pricing(self._translation_model)
        estimated_cost: float | None = None
        estimation_status = "unavailable"
        estimation_reason = "sample_extraction_failed"
        pricing_source = ""
        pricing_explanation = ""
        if pricing.rates is not None:
            pricing_source = pricing.rates.source
            pricing_explanation = pricing.rates.explanation

        if pre_run_tokens is None:
            if not sample_pages:
                estimation_reason = "no_selected_pages"
            elif sampled_char_counts:
                estimation_reason = "insufficient_sample_for_estimate"
            elif sample_failures:
                estimation_reason = "sample_extraction_failed"
            else:
                estimation_reason = "sample_unavailable"
            if pricing.status == "failed":
                estimation_status = "failed"
                estimation_reason = pricing.reason
        elif pricing.status != "available" or pricing.rates is None:
            estimation_status = pricing.status
            estimation_reason = pricing.reason
        else:
            estimation_status = "available"
            estimation_reason = pricing.reason
            estimated_cost = estimate_cost_usd(
                input_tokens=pre_run_tokens.estimated_input_tokens,
                output_tokens=pre_run_tokens.estimated_output_tokens,
                reasoning_tokens=pre_run_tokens.estimated_reasoning_tokens,
                rates=pricing.rates,
            )

        packet: dict[str, Any] = {
            "model": self._translation_model,
            "cost_profile_id": self._cost_profile_id,
            "selected_pages_count": int(selected_pages_count),
            "sample_pages": list(sample_pages),
            "sample_pages_count": int(len(sample_pages)),
            "sampled_page_char_counts": list(sampled_char_counts),
            "sample_failures": list(sample_failures),
            "estimation_status": estimation_status,
            "estimation_reason": estimation_reason,
            "pricing_source": pricing_source,
            "pricing_explanation": pricing_explanation,
            "estimated_cost_usd": estimated_cost,
        }
        if pre_run_tokens is not None:
            packet.update(pre_run_tokens.to_dict())
        else:
            packet.update(
                {
                    "source_tokens_per_page_estimate": None,
                    "prompt_overhead_tokens_per_page": None,
                    "output_multiplier": None,
                    "reasoning_ratio": None,
                    "image_multiplier": None,
                    "ocr_multiplier": None,
                    "estimated_input_tokens": None,
                    "estimated_output_tokens": None,
                    "estimated_reasoning_tokens": None,
                    "estimated_total_tokens": None,
                }
            )
        return packet

    def _build_budget_post_run_packet(
        self,
        *,
        total_input_tokens: int,
        total_output_tokens: int,
        total_reasoning_tokens: int,
    ) -> dict[str, Any]:
        pricing = resolve_pricing(self._translation_model)
        estimated_cost: float | None = None
        pricing_source = ""
        pricing_explanation = ""
        if pricing.rates is not None:
            pricing_source = pricing.rates.source
            pricing_explanation = pricing.rates.explanation
        if pricing.status == "available" and pricing.rates is not None:
            estimated_cost = estimate_cost_usd(
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                reasoning_tokens=total_reasoning_tokens,
                rates=pricing.rates,
            )
        return {
            "model": self._translation_model,
            "cost_profile_id": self._cost_profile_id,
            "estimation_status": pricing.status,
            "estimation_reason": pricing.reason,
            "pricing_source": pricing_source,
            "pricing_explanation": pricing_explanation,
            "budget_cap_usd": self._budget_cap_usd,
            "cap_exceeded": (
                None
                if self._budget_cap_usd is None or estimated_cost is None
                else bool(estimated_cost > self._budget_cap_usd)
            ),
            "input_tokens": int(total_input_tokens),
            "output_tokens": int(total_output_tokens),
            "reasoning_tokens": int(total_reasoning_tokens),
            "total_tokens": int(total_input_tokens + total_output_tokens),
            "reasoning_tokens_included_in_output": True,
            "estimated_cost_usd": estimated_cost,
        }

    def _image_cap_for_lang(self, lang: TargetLang) -> int:
        if lang == TargetLang.AR:
            return IMAGE_MAX_DATA_URL_BYTES_AR
        return IMAGE_MAX_DATA_URL_BYTES_ENFR

    def _resolve_page_image_usage(
        self,
        *,
        config: RunConfig,
        ordered_text: str,
        source_text: str,
        extraction_failed: bool,
        fragmented: bool,
        two_column_detected: bool,
        ocr_chars: int,
        ocr_quality_score: float,
        force_visual_grounding: bool = False,
    ) -> tuple[bool, str]:
        if self._ordinary_auto_layout_policy and config.image_mode == ImageMode.OFF:
            return False, "image_mode_off"
        if self._ordinary_auto_layout_policy and self._structured_run is None:
            return True, "ordinary_full_page_visual_source"
        if force_visual_grounding:
            return True, "visual_recovery_required"
        if config.image_mode == ImageMode.OFF:
            return False, "image_mode_off"
        if config.image_mode == ImageMode.ALWAYS:
            return True, "image_mode_always"
        if self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL and config.image_mode != ImageMode.OFF:
            return True, "structural_full_page_visual"

        ocr_used = ocr_chars > 0
        ocr_text_usable = ocr_used and self._is_usable_source_text(source_text)
        layout_needs_visual_grounding = bool(fragmented or two_column_detected)
        quality_needs_visual_grounding = (
            ocr_used and ocr_text_usable and ocr_quality_score < OCR_TEXT_ONLY_IMAGE_QUALITY_FLOOR
        )

        if ocr_text_usable and not layout_needs_visual_grounding and not quality_needs_visual_grounding:
            return False, "ocr_success_text_sufficient"
        if ocr_text_usable and layout_needs_visual_grounding:
            return True, "ocr_success_layout_needs_image"
        if quality_needs_visual_grounding:
            return True, "ocr_success_quality_low"

        effective_ordered_text = source_text if ocr_used else ordered_text
        effective_extraction_failed = extraction_failed and not ocr_used
        effective_fragmented = bool(fragmented or two_column_detected)
        image_used = should_include_image(
            config.image_mode,
            effective_ordered_text,
            effective_extraction_failed,
            effective_fragmented,
            lang=config.target_lang,
            force_include=force_visual_grounding,
        )
        reason = self._analyze_image_reason(
            lang=config.target_lang,
            mode=config.image_mode.value,
            extraction_failed=effective_extraction_failed,
            ordered_text=effective_ordered_text,
            fragmented=effective_fragmented,
            would_attach_image=image_used,
            force_visual_grounding=force_visual_grounding,
        )
        return image_used, reason

    def _analyze_image_reason(
        self,
        *,
        lang: TargetLang,
        mode: str,
        extraction_failed: bool,
        ordered_text: str,
        fragmented: bool,
        would_attach_image: bool,
        force_visual_grounding: bool = False,
    ) -> str:
        if force_visual_grounding:
            return "visual_recovery_required"
        if mode == "off":
            return "image_mode_off"
        if mode == "always":
            return "image_mode_always"
        if lang in (TargetLang.EN, TargetLang.FR):
            if extraction_failed:
                return "extraction_failed"
            if len(ordered_text.strip()) < 20:
                return "ordered_text_chars_lt_20"
            return "not_needed"
        if extraction_failed:
            return "extraction_failed"
        if ordered_text.strip() == "":
            return "empty_text"
        if len(ordered_text) < 40:
            return "short_text"
        ratio = ordered_text.count("\n") / max(len(ordered_text), 1)
        if ratio > 0.12 and len(ordered_text) < 1500:
            return "newline_ratio_fragmented"
        if fragmented:
            return "fragmented_blocks"
        return "not_needed" if not would_attach_image else "heuristic_triggered"

    def _missing_checkpoint_page_outputs(self, state: RunState, *, run_dir: Path) -> list[int]:
        pages_dir = run_dir / "pages"
        missing_pages: list[int] = []
        for page_key, page_state in state.pages.items():
            if str(page_state.get("status", "")).strip().lower() != PageStatus.DONE.value:
                continue
            try:
                page_number = int(str(page_key))
            except ValueError:
                continue
            page_path = pages_dir / f"page_{page_number:04d}.txt"
            if not page_path.exists():
                missing_pages.append(page_number)
        if missing_pages:
            from . import primary_literal_markup as markup
            retained_primary = markup.load_context(state=state, run_dir=run_dir, completed_only=True)
            if retained_primary is not None:
                markup.local_selection(state=state, run_dir=run_dir)
                missing_pages = [page for page in missing_pages if page not in retained_primary.primary]
        return sorted(missing_pages)

    def _resolve_paths_for_run(self, config: RunConfig) -> tuple[RunPaths, RunState | None]:
        paths = build_run_paths(
            config.output_dir,
            config.pdf_path,
            config.target_lang,
            gmail_batch_context=config.gmail_batch_context,
        )
        existing = load_run_state(paths.run_state_path)
        semantic_evidence = any((paths.run_dir / name).exists()
                                for name in ("semantic_source", "semantic_audit", "primary_markup"))
        if semantic_evidence and (existing is None or not config.resume):
            raise SemanticIntegrationError("preserve_existing_evidence")
        accounting_dir = paths.run_dir / "accounting"
        protected_accounting = bool(config.resume and (
            (existing is not None and existing.dispatch_accounting)
            or (accounting_dir.is_dir() and any(accounting_dir.iterdir()))))
        if protected_accounting and existing is None:
            raise ValueError("Accounting evidence lacks a readable checkpoint; explicit recovery is required.")
        if protected_accounting and existing is not None and not existing.dispatch_accounting:
            raise ValueError("Accounting evidence lacks its saved identity; explicit recovery is required.")
        if config.resume and existing is not None and self._explicit_translation_protocol is None:
            # An environment opt-in affects fresh runs, not saved protocol identity.
            saved_setting_proto = str(existing.settings.get("translation_protocol") or "").strip()
            self._translation_protocol = existing.protocol_identity.get(
                "protocol", saved_setting_proto or "legacy_text_v1"
            )

        if config.resume and existing is not None:
            recorded_auto = existing.settings.get("ordinary_auto_layout_policy")
            if self._ordinary_auto_layout_policy is not None and self._ordinary_auto_layout_policy != recorded_auto:
                raise ValueError("Ordinary automatic layout policy changed on resume.")
            self._ordinary_auto_layout_policy = recorded_auto
            from .checkpoint import ordinary_semantic_audit_recipe
            saved_semantic = ordinary_semantic_audit_recipe(existing.settings)
            if saved_semantic is not None:
                if self._provided_client is not None and self._translation_model != saved_semantic["model"]:
                    raise SemanticIntegrationError("model_changed")
                self._translation_model = saved_semantic["model"]
            from .workflow_semantic_audit import validate_retained_source_pins
            validate_retained_source_pins(state=existing, run_dir=paths.run_dir)
        if self._translation_protocol not in {"legacy_text_v1", "legal_blocks_v2", GEMINI_STRUCTURAL_PROTOCOL}:
            raise ValueError("Checkpoint translation protocol is not supported.")
        has_structured_files = paths.pages_dir.exists() and (
            any(paths.pages_dir.glob("page_*.commit.json")) or
            (existing is None and any(paths.pages_dir.glob("page_*.structure.json"))) or
            (existing is None and any(paths.pages_dir.glob("page_*.source_structure.json"))))
        protected_run = bool(self._translation_protocol == "legal_blocks_v2"
                             or (existing and existing.protocol_identity) or has_structured_files)
        if protected_run:
            if (existing is not None and not existing.protocol_identity
                    and any(paths.pages_dir.glob("page_*.commit.json"))):
                raise ValueError("Cannot mix a legacy checkpoint with structured commit evidence.")
            if not config.resume and (existing or (paths.pages_dir.exists() and any(paths.pages_dir.iterdir()))):
                raise ValueError("Preserve structured run artifacts; choose a separate output folder for a new run.")
            if existing is None and (paths.run_state_path.exists()
                    or (paths.pages_dir.exists() and any(paths.pages_dir.iterdir()))):
                raise ValueError("Structured artifacts lack a readable checkpoint; explicit recovery is required.")
            if existing and self._explicit_translation_protocol is not None:
                saved_protocol = existing.protocol_identity.get("protocol", "legacy_text_v1")
                if self._translation_protocol != saved_protocol:
                    raise ValueError("Cannot mix legacy and structured translation protocols in a saved run.")
        if config.resume and existing is None and paths.run_state_path.exists():
            self._log("Existing run_state.json is unreadable; starting a new run state.")
            self._record_event(
                event_type="checkpoint_unreadable",
                stage="checkpoint",
                warning="Existing run_state.json is unreadable; starting a new run state.",
            )
        if not config.resume or existing is None:
            if (
                existing is not None
                and str(existing.run_status or "").strip().lower() == "running"
                and not str(existing.finished_at or "").strip()
            ):
                self._log("Found abandoned prior run state; starting a new run with resume disabled.")
                self._record_event(
                    event_type="checkpoint_abandoned_prior_run",
                    stage="checkpoint",
                    warning="Found abandoned prior run state; starting a new run with resume disabled.",
                    details={"run_state_path": str(paths.run_state_path)},
                )
            return paths, existing

        if existing.frozen_outdir_abs:
            state_outdir = Path(existing.frozen_outdir_abs).expanduser().resolve()
            if state_outdir != paths.frozen_outdir:
                raise ValueError(
                    "Checkpoint output folder does not match the selected output folder. "
                    "Use New Run (resume disabled)."
                )
        run_started_at = existing.run_started_at or paths.run_started_at
        resolved_paths = build_run_paths(
            output_dir=config.output_dir,
            pdf_path=config.pdf_path,
            lang=config.target_lang,
            run_started_at=run_started_at,
            gmail_batch_context=config.gmail_batch_context,
        )
        missing_page_outputs = self._missing_checkpoint_page_outputs(existing, run_dir=resolved_paths.run_dir)
        if (protected_run or protected_accounting) and missing_page_outputs:
            raise ValueError("Checkpoint output is missing; preserve accounting/structured evidence and recover explicitly.")
        if missing_page_outputs:
            self._log(
                "Checkpoint references completed pages whose saved page files are missing; "
                "starting a new run state."
            )
            self._record_event(
                event_type="checkpoint_resume_missing_page_outputs",
                stage="checkpoint",
                warning=(
                    "Checkpoint references completed pages whose saved page files are missing; "
                    "starting a new run state."
                ),
                details={
                    "missing_pages": missing_page_outputs,
                    "run_dir": str(resolved_paths.run_dir),
                },
            )
            clear_run_dirs(paths)
            return paths, None
        self._record_event(
            event_type="checkpoint_detected",
            stage="checkpoint",
            details={"run_started_at": run_started_at},
        )
        return resolved_paths, existing

    def _resolve_effective_provider(self, config: RunConfig) -> str:
        """Resolve translation provider consistently without relying on stale defaults during analyze()."""
        if is_translation_client(self._provided_client) or self._provided_client is not None:
            return client_provider(self._provided_client)
        if config.translation_provider is not None:
            return normalize_translation_provider(config.translation_provider).value
        gui_settings = load_gui_settings() if self._gui_settings is None else self._gui_settings
        raw_provider = gui_settings.get("translation_provider")
        if raw_provider:
            return normalize_translation_provider(raw_provider).value
        return str(self._translation_provider or DEFAULT_TRANSLATION_PROVIDER)

    def _checkpoint_v2_compat_kwargs(
        self,
        config: RunConfig,
        *,
        selected_page_count: int,
        existing_state: RunState | None = None,
    ) -> dict[str, Any]:
        """Compute identical v2 checkpoint compatibility fields for fresh init and resume preflight."""
        lang_key = config.target_lang.value
        glossary_digest = compute_glossary_compatibility_digest(
            entries=self._prompt_glossaries_by_lang.get(lang_key, []),
            enabled_tiers=self._enabled_glossary_tiers_by_lang.get(lang_key, [1, 2]),
        )
        prompt_addendum_digest = compute_prompt_addendum_digest(
            self._prompt_addendum_by_lang.get(lang_key, "")
        )
        from .ordinary_auto_layout import frozen_automatic_layout_policy

        semantic_eligible_preview = (
            config.target_lang == TargetLang.AR
            and self._structured_run is None
            and self._ordinary_auto_layout_policy == frozen_automatic_layout_policy()
        )
        if self._translation_protocol == GEMINI_STRUCTURAL_PROTOCOL:
            sem_policy = normalize_gemini_semantic_review_policy(
                getattr(config, "gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
                default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
            )
            quality_review_policy = f"gemini_structural_v1:semantic_{sem_policy}:v1"
        elif self._translation_protocol == "legal_blocks_v2":
            quality_review_policy = "legal_blocks_v2"
        elif existing_state is not None:
            existing_settings = existing_state.settings if isinstance(existing_state.settings, dict) else {}
            if existing_settings.get("ordinary_semantic_audit_recipe") is not None:
                quality_review_policy = "ordinary_semantic_audit_v1"
            elif existing_settings.get("ordinary_semantic_audit_qualification") is not None:
                quality_review_policy = "ordinary_semantic_audit_skipped_page_limit"
            else:
                quality_review_policy = "legacy_basic_v1"
        elif semantic_eligible_preview:
            quality_review_policy = (
                "ordinary_semantic_audit_v1"
                if selected_page_count <= 12
                else "ordinary_semantic_audit_skipped_page_limit"
            )
        else:
            quality_review_policy = "legacy_basic_v1"
        return {
            "translation_protocol": self._translation_protocol,
            "translation_provider": self._translation_provider,
            "translation_model": self._translation_model,
            "glossary_digest": glossary_digest,
            "prompt_addendum_digest": prompt_addendum_digest,
            "quality_review_policy": quality_review_policy,
        }

    def _load_or_initialize_run_state(
        self,
        *,
        config: RunConfig,
        paths: RunPaths,
        existing_state: RunState | None,
        pdf_fingerprint: str,
        context_hash: str,
        context_text: str | None,
        total_pages: int,
        selected_pages: list[int],
        selection_start_page: int,
        selection_end_page: int,
        selection_page_count: int,
        max_pages_effective: int,
    ) -> RunState:
        self._ordinary_acronym_sources = ()
        existing = existing_state
        if existing is None:
            existing = load_run_state(paths.run_state_path)

        v2_compat = self._checkpoint_v2_compat_kwargs(
            config,
            selected_page_count=len(selected_pages),
            existing_state=existing if config.resume else None,
        )
        glossary_digest = v2_compat["glossary_digest"]
        prompt_addendum_digest = v2_compat["prompt_addendum_digest"]
        quality_review_policy = v2_compat["quality_review_policy"]

        if config.resume and existing is not None:
            if (
                str(existing.run_status or "").strip().lower() == "running"
                and not str(existing.finished_at or "").strip()
            ):
                self._log("Found abandoned prior run state from a previous session; resuming from saved checkpoint.")
                self._record_event(
                    event_type="checkpoint_resume_from_abandoned_run",
                    stage="checkpoint",
                    warning="Found abandoned prior run state from a previous session; resuming from saved checkpoint.",
                )
            if existing.frozen_outdir_abs:
                frozen_from_state = Path(existing.frozen_outdir_abs).expanduser().resolve()
                if frozen_from_state != paths.frozen_outdir:
                    raise ValueError(
                        "Checkpoint output folder mismatch. Start a new run with resume disabled."
                    )
            if existing.run_dir_abs:
                run_dir_from_state = Path(existing.run_dir_abs).expanduser().resolve()
                if run_dir_from_state != paths.run_dir:
                    raise ValueError(
                        "Checkpoint run directory mismatch. Start a new run with resume disabled."
                    )

            frozen_completed_ordinary_audit = (
                isinstance(existing.settings, dict)
                and existing.settings.get("ordinary_semantic_audit_recipe") is not None
                and int(existing.pending_count or 0) == 0
                and int(existing.failed_count or 0) == 0
                and all(
                    str((existing.pages.get(str(p)) or {}).get("status", "")).strip().lower()
                    == PageStatus.DONE.value
                    for p in selected_pages
                )
            )
            effective_glossary_digest = (
                existing.settings.get("glossary_digest", glossary_digest)
                if frozen_completed_ordinary_audit
                else glossary_digest
            )

            mismatch_reason = resume_incompatibility_reason(
                existing,
                config=config,
                paths=paths,
                pdf_fingerprint=pdf_fingerprint,
                context_hash=context_hash,
                selection_start_page=selection_start_page,
                selection_end_page=selection_end_page,
                selection_page_count=selection_page_count,
                max_pages_effective=max_pages_effective,
                protocol_identity=self._structured_run.identity if self._structured_run else None,
                ordinary_source_review=(self._reviewed_source_context.identity
                    if self._reviewed_source_context is not None else None),
                ordinary_auto_layout_policy=self._ordinary_auto_layout_policy,
                primary_recipe=existing.settings.get("primary_assembly_recipe"),
                semantic_recipe=existing.settings.get("ordinary_semantic_audit_recipe"),
                semantic_qualification=existing.settings.get("ordinary_semantic_audit_qualification"),
                translation_protocol=self._translation_protocol,
                translation_provider=self._translation_provider,
                translation_model=self._translation_model,
                glossary_digest=effective_glossary_digest,
                prompt_addendum_digest=prompt_addendum_digest,
                quality_review_policy=quality_review_policy,
            )
            if mismatch_reason is None:
                from .workflow_semantic_audit import validate_context
                from . import ordinary_source_acronyms as acronyms
                saved = existing.settings.get("ordinary_semantic_audit_recipe") or {}
                if saved.get("primary_page_evidence_policy") == acronyms.POLICY:
                    self._ordinary_acronym_sources = acronyms.read_selection(config.pdf_path, selected_pages,
                                                                            expected_sha256=pdf_fingerprint)
                validate_context(state=existing, run_dir=paths.run_dir,
                    context_text=context_text, context_hash=context_hash)
                existing.frozen_outdir_abs = str(paths.frozen_outdir)
                existing.run_dir_abs = str(paths.run_dir)
                existing.run_started_at = paths.run_started_at
                save_run_state_atomic(paths.run_state_path, existing)
                self._log("Compatible checkpoint found. Resuming from completed pages.")
                self._record_event(
                    event_type="checkpoint_resume_compatible",
                    stage="checkpoint",
                    details={
                        "done_count": int(existing.done_count),
                        "failed_count": int(existing.failed_count),
                        "pending_count": int(existing.pending_count),
                    },
                )
                return existing
            self._record_event(
                event_type="checkpoint_resume_incompatible",
                stage="checkpoint",
                error=mismatch_reason,
            )
            raise ValueError(
                "Checkpoint is incompatible with current run settings: "
                f"{mismatch_reason}. Disable resume or use New Run."
            )

        if self._structured_run is None:
            clear_run_dirs(paths)
        from .ordinary_auto_layout import frozen_automatic_layout_policy
        primary_recipe = ({"version": "terminal_source_bound_folio_v4", "ordinary_auto_layout_policy": self._ordinary_auto_layout_policy}
            if self._ordinary_auto_layout_policy == frozen_automatic_layout_policy() else None)
        from .workflow_semantic_audit import fresh_recipe
        semantic_eligible = (config.target_lang == TargetLang.AR and self._structured_run is None
                and self._ordinary_auto_layout_policy == frozen_automatic_layout_policy())
        semantic_recipe = (fresh_recipe(config, self._translation_model, self._ordinary_auto_layout_policy,
            context_text=context_text, context_hash=context_hash)
            if semantic_eligible and len(selected_pages) <= 12 else None)
        if (semantic_recipe and semantic_recipe.get("primary_page_evidence_policy") == "source_page_occurrences_v1"
                and "primary_literal_markup_policy" in semantic_recipe):
            from . import ordinary_source_acronyms as acronyms
            selection = acronyms.read_selection(config.pdf_path, selected_pages)
            for number, text in selection:
                terms = []
                self._append_glossary_prompt("", config.target_lang, source_text=text, audit_terminology=terms)
                if acronyms.page_acronyms(text, selection, number, terms):
                    semantic_recipe["primary_page_evidence_policy"] = acronyms.POLICY
                    self._ordinary_acronym_sources = selection
                    break
        if semantic_recipe and {"primary_literal_markup_policy", "ocr_text_transport_policy"} <= semantic_recipe.keys():
            from . import ordinary_ocr_visual_source as visual_source
            if visual_source.selection_qualifies(config, selected_pages):
                semantic_recipe[visual_source.KEY] = visual_source.FRESH_POLICY
        if (semantic_recipe and "primary_literal_markup_policy" in semantic_recipe and config.image_mode.value != "off"
                and config.ocr_mode.value != "always"):
            from . import ordinary_source_postal_band as postal_band
            if postal_band.read_selection(config.pdf_path, selected_pages, pdf_fingerprint):
                semantic_recipe[postal_band.KEY] = postal_band.POLICY
        semantic_qualification = ({"version": "ordinary_semantic_audit_v1", "audit_not_run": "selected_page_limit",
            "selected_pages": list(selected_pages), "page_limit": 12}
            if semantic_eligible and len(selected_pages) > 12 else None)
        fresh_v2 = self._checkpoint_v2_compat_kwargs(
            config,
            selected_page_count=len(selected_pages),
        )
        state = new_run_state(
            config=config,
            paths=paths,
            pdf_fingerprint=pdf_fingerprint,
            context_hash=context_hash,
            total_pages=total_pages,
            selected_pages=selected_pages,
            protocol_identity=self._structured_run.identity if self._structured_run else None,
            ordinary_source_review=(self._reviewed_source_context.identity
                if self._reviewed_source_context is not None else None),
            ordinary_auto_layout_policy=self._ordinary_auto_layout_policy,
            primary_recipe=primary_recipe,
            semantic_recipe=semantic_recipe,
            semantic_qualification=semantic_qualification,
            translation_protocol=fresh_v2["translation_protocol"],
            translation_provider=fresh_v2["translation_provider"],
            translation_model=fresh_v2["translation_model"],
            glossary_digest=fresh_v2["glossary_digest"],
            prompt_addendum_digest=fresh_v2["prompt_addendum_digest"],
            quality_review_policy=fresh_v2["quality_review_policy"],
        )
        from .workflow_semantic_audit import capture_context
        capture_context(state=state, run_dir=paths.run_dir, context_text=context_text, context_hash=context_hash)
        save_run_state_atomic(paths.run_state_path, state)
        return state

    def _semantic_failure_summary(self, config, paths, state, error):
        """A failed audit never becomes a layout or DOCX-success observation."""
        cancelled = self._cancel_event.is_set()
        public_error = "cancelled" if cancelled else error.code
        state.run_status = "cancelled" if cancelled else "semantic_audit_failed"
        state.halt_reason = "cancelled_by_user" if cancelled else error.code
        state.finished_at = self._utc_now()
        state.final_docx_path_abs = None
        state.failure_context = {"scope": "semantic_audit", "error": public_error,
                                 "audit_error": error.code,
                                 "message": "Whole-document semantic review is required."}
        save_run_state_atomic(paths.run_state_path, state)
        partial = None
        if state.done_count:
            try:
                partial = self._export_partial_docx_locked()
            except Exception:
                self._log("Unapproved primary partial unavailable; preserved page evidence requires review.")
        summary = self._write_run_summary(config=config, paths=paths, run_state=state)
        self._log(public_error)
        self._record_event(event_type="run_cancelled" if cancelled else "run_failed", stage="semantic_audit", error=public_error)
        return RunSummary(success=False, exit_code=2, output_docx=None, partial_docx=partial,
            run_dir=paths.run_dir, completed_pages=state.done_count, failed_page=None,
            error=public_error, run_summary_path=summary)

    def _normalize_config(self, config: RunConfig) -> RunConfig:
        # Normalization is read-only: a structured checkpoint may still reject
        # this run's identity or saved evidence before any output is touched.
        if not str(config.output_dir).strip():
            raise ValueError("Output folder is required.")
        outdir_abs = config.output_dir.expanduser().resolve()
        if not outdir_abs.exists():
            raise ValueError(f"Output folder does not exist: {outdir_abs}")
        if not outdir_abs.is_dir():
            raise ValueError(f"Output folder is not a directory: {outdir_abs}")
        context_file_abs = config.context_file.expanduser().resolve() if config.context_file else None
        budget_policy = config.budget_on_exceed
        if not isinstance(budget_policy, BudgetExceedPolicy):
            normalized_policy = str(budget_policy or "").strip().lower()
            if normalized_policy == BudgetExceedPolicy.BLOCK.value:
                budget_policy = BudgetExceedPolicy.BLOCK
            else:
                budget_policy = BudgetExceedPolicy.WARN
        return RunConfig(
            pdf_path=config.pdf_path.expanduser().resolve(),
            output_dir=outdir_abs,
            target_lang=config.target_lang,
            effort=config.effort,
            effort_policy=config.effort_policy,
            allow_xhigh_escalation=config.allow_xhigh_escalation,
            translation_provider=config.translation_provider,
            translation_model=config.translation_model,
            helper_thinking_level=config.helper_thinking_level,
            gemini_decisions_advisory_enabled=bool(config.gemini_decisions_advisory_enabled),
            gemini_semantic_review_policy=normalize_gemini_semantic_review_policy(
                getattr(config, "gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
                default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
            ),
            image_mode=config.image_mode,
            start_page=config.start_page,
            end_page=config.end_page,
            max_pages=config.max_pages,
            workers=max(1, min(6, int(config.workers))),
            resume=config.resume,
            page_breaks=config.page_breaks,
            keep_intermediates=config.keep_intermediates,
            ocr_mode=config.ocr_mode,
            ocr_engine=config.ocr_engine,
            ocr_api_provider=config.ocr_api_provider,
            ocr_api_base_url=(config.ocr_api_base_url or "").strip() or None,
            ocr_api_model=(config.ocr_api_model or "").strip() or None,
            ocr_api_key_env_name=(config.ocr_api_key_env_name or "").strip()
            or default_ocr_api_env_name(config.ocr_api_provider),
            context_file=context_file_abs,
            context_text=config.context_text,
            glossary_file=config.glossary_file.expanduser().resolve() if config.glossary_file else None,
            budget_cap_usd=None if config.budget_cap_usd is None else float(config.budget_cap_usd),
            cost_profile_id=normalize_cost_profile_id(config.cost_profile_id),
            budget_on_exceed=budget_policy,
            diagnostics_admin_mode=bool(config.diagnostics_admin_mode),
            diagnostics_include_sanitized_snippets=bool(config.diagnostics_include_sanitized_snippets),
            strip_bidi_controls=bool(config.strip_bidi_controls),
            advisor_recommendation_applied=(
                config.advisor_recommendation_applied
                if isinstance(config.advisor_recommendation_applied, bool)
                else None
            ),
            advisor_recommendation=(
                dict(config.advisor_recommendation)
                if isinstance(config.advisor_recommendation, dict)
                else None
            ),
            gmail_batch_context=(
                dict(config.gmail_batch_context)
                if isinstance(config.gmail_batch_context, dict)
                else None
            ),
        )

    @staticmethod
    def _require_writable_run_output_dir(output_dir: Path) -> None:
        """Probe only accepted run preflight, using an exclusively owned file."""
        import tempfile

        try:
            with tempfile.TemporaryFile(mode="w+b", prefix=".legalpdf_write_test_",
                                        suffix=".tmp", dir=output_dir) as probe:
                probe.write(b"ok")
                probe.flush()
                os.fsync(probe.fileno())
        except OSError as exc:
            raise ValueError(f"Output folder is not writable: {output_dir}") from exc

    def _is_usable_source_text(self, value: str) -> bool:
        return _is_usable_source_text_value(value)

    def _validate_config(self, config: RunConfig) -> None:
        if not config.pdf_path.exists():
            raise FileNotFoundError(f"Source file not found: {config.pdf_path}")
        if not config.pdf_path.is_file():
            raise ValueError(f"Source path must be a file: {config.pdf_path}")
        if not is_supported_source_file(config.pdf_path):
            raise ValueError(
                "Unsupported source file type. Supported types: PDF, PNG, JPG, JPEG, WEBP, BMP, TIF, TIFF."
            )
        if config.target_lang not in (TargetLang.EN, TargetLang.FR, TargetLang.AR):
            raise ValueError("Invalid target language.")
        if config.start_page <= 0:
            raise ValueError("start_page must be >= 1.")
        if config.end_page is not None and config.end_page <= 0:
            raise ValueError("end_page must be >= 1 when provided.")
        if config.end_page is not None and config.start_page > config.end_page:
            raise ValueError("start_page must be <= end_page.")
        if config.max_pages is not None and config.max_pages <= 0:
            raise ValueError("max_pages must be a positive integer when provided.")
        if config.workers < 1 or config.workers > 6:
            raise ValueError("workers must be between 1 and 6.")
        if config.budget_cap_usd is not None and float(config.budget_cap_usd) < 0.0:
            raise ValueError("budget_cap_usd must be >= 0 when provided.")
        if config.context_file and not config.context_file.exists():
            raise FileNotFoundError(f"Context file not found: {config.context_file}")
        if config.glossary_file and not config.glossary_file.exists():
            raise FileNotFoundError(f"Glossary file not found: {config.glossary_file}")
        if config.glossary_file and not config.glossary_file.is_file():
            raise ValueError(f"Glossary path must be a file: {config.glossary_file}")

    def _hydrate_request_settings(self, *, config: RunConfig, gui_settings: Mapping[str, Any]) -> None:
        """Share explicit prompt settings with no-dispatch request preparation.

        No ambient settings/environment lookup, client construction or config mutation.
        Project glossary errors deliberately retain run's existing fail-fast behavior.
        """
        gui_settings = deepcopy(dict(gui_settings))
        self._effective_gui_settings = deepcopy(gui_settings)
        personal_glossaries = normalize_glossaries(
            gui_settings.get("personal_glossaries_by_lang", gui_settings.get("glossaries_by_lang")),
            supported_target_langs(),
        )
        self._enabled_glossary_tiers_by_lang = normalize_enabled_tiers_by_target_lang(
            gui_settings.get("enabled_glossary_tiers_by_target_lang"),
            supported_target_langs(),
        )
        raw_addendum_map = gui_settings.get("prompt_addendum_by_lang")
        if not isinstance(raw_addendum_map, dict):
            raw_addendum_map = {}
        self._prompt_addendum_by_lang = {
            lang: str(raw_addendum_map.get(lang, "") or "").strip()
            for lang in supported_target_langs()
        }
        self._translation_timeout_text_seconds = float(
            gui_settings.get("perf_timeout_text_seconds", DEFAULT_TRANSLATION_TIMEOUT_TEXT_SECONDS)
            or DEFAULT_TRANSLATION_TIMEOUT_TEXT_SECONDS
        )
        self._translation_timeout_image_seconds = float(
            gui_settings.get("perf_timeout_image_seconds", DEFAULT_TRANSLATION_TIMEOUT_IMAGE_SECONDS)
            or DEFAULT_TRANSLATION_TIMEOUT_IMAGE_SECONDS
        )
        project_glossaries = normalize_glossaries({}, supported_target_langs())
        if config.glossary_file:
            # Preserve fail-fast behavior for invalid custom glossary files.
            project_glossaries = load_project_glossaries(config.glossary_file)
        prompt_glossaries = merge_glossary_scopes(
            project_glossaries,
            personal_glossaries,
            supported_langs=supported_target_langs(),
        )
        self._prompt_glossaries_by_lang = prompt_glossaries

    def _resolve_context(self, config: RunConfig) -> tuple[str | None, str]:
        if config.context_file:
            raw = config.context_file.read_bytes()
            return raw.decode("utf-8"), sha256_of_bytes(raw)
        if config.context_text:
            return config.context_text, sha256_of_text(config.context_text)
        return None, sha256_of_text(None)

    def _cleanup_intermediates(self, paths: RunPaths) -> None:
        shutil.rmtree(paths.pages_dir, ignore_errors=True)
        shutil.rmtree(paths.images_dir, ignore_errors=True)

    def _record_event(
        self,
        *,
        event_type: str,
        stage: str,
        page_index: int | None = None,
        duration_ms: float | None = None,
        counters: dict[str, Any] | None = None,
        decisions: dict[str, Any] | None = None,
        warning: str | None = None,
        error: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        collector = self._event_collector
        if collector is None:
            return
        collector.add_event(
            event_type=event_type,
            stage=stage,
            page_index=page_index,
            duration_ms=duration_ms,
            counters=counters,
            decisions=decisions,
            warning=warning,
            error=error,
            details=details,
        )

    def _log(self, message: str) -> None:
        if self._log_callback:
            self._log_callback(message)

    def _log_failure_context(
        self,
        *,
        page_number: int,
        request_type: str,
        request_timeout_budget_seconds: float,
        request_elapsed_before_failure_seconds: float,
        cancel_requested_before_failure: bool,
        error: str,
    ) -> None:
        self._log(
            "page="
            f"{page_number} failure_context request_type={request_type or 'unknown'} "
            f"request_timeout_budget_seconds={request_timeout_budget_seconds:.1f} "
            f"request_elapsed_before_failure_seconds={request_elapsed_before_failure_seconds:.3f} "
            f"cancel_requested_before_failure={'yes' if cancel_requested_before_failure else 'no'} "
            f"error={error or 'unknown'}"
        )

    def _progress(self, current_page: int, total_pages: int, status: str) -> None:
        if self._progress_callback:
            self._progress_callback(current_page, total_pages, status)

    def _utc_now(self) -> str:
        return datetime.now(UTC).isoformat()


@dataclass(slots=True)
class _PageOutcome:
    status: PageStatus
    image_used: bool
    retry_used: bool
    usage: dict[str, object]
    error: str | None
    page_metadata: dict[str, object] | None = None
    structured_commit: dict[str, Any] | None = None
