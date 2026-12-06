"""Independent multi-stage Gemini semantic verification for gemini_structural_v1."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Callable, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .checkpoint import sha256_of_text
from .config import (
    DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    GEMINI_SEMANTIC_REVIEW_MODEL,
    normalize_gemini_semantic_review_policy,
)
from .docx_writer import unwrap_internal_placeholders
from .gemini_structural_runner import (
    load_structural_bundles,
    save_page_structural_artifacts,
    structural_evidence_path,
    structural_json_path,
    structural_source_path,
)
from .gemini_structural_schema import (
    PageStructuralDocument,
    StructuralValidationError,
    StyledParagraph,
    _inline_json_schema,
    parse_and_validate_structural_page,
)
from .openai_client import ApiCallError
from .provider_client import is_provider_auth_failure
from .source_document import render_source_page_image_data_url
from .source_structural_evidence import extract_source_structural_evidence
from .types import RunConfig, TargetLang
from .usage_accounting import accounting_context

SEMANTIC_REVIEW_SCHEMA_VERSION = "gemini_structural_semantic_review_v1"
QUALITY_VERIFICATION_SCHEMA_VERSION = "quality_verification_v2"
QUALITY_ACK_FILENAME = "quality_review_acknowledgement.json"
SEMANTIC_REVIEW_DIRNAME = "semantic_review"
SEMANTIC_REVIEW_MAX_OUTPUT_TOKENS = 16384
SEMANTIC_REVIEW_TIMEOUT_SECONDS = 240.0

CANONICAL_VERIFICATION_STATUSES = (
    "verification_completed",
    "verification_completed_with_corrections",
    "manual_review_required",
    "verification_incomplete",
    "verification_failed",
    "verification_intentionally_skipped",
    "recovery_only_partial",
)

_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "info": 3}

_DISPOSITIVE_TRIGGER_RE = re.compile(
    r"\b(?:pelo exposto|decide-se|julgo|condeno|absolvo|ordena-se|determino|"
    r"notifique-se|arquive-se|despacho|senten[çc]a|ac[óo]rd[ãa]o|mandado|custas)\b",
    re.IGNORECASE,
)
_LIBERTY_CRIMINAL_TRIGGER_RE = re.compile(
    r"\b(?:pris[ãa]o|deten[çc][ãa]o|medida de coa[çc][ãa]o|termo de identidade|"
    r"proibi[çc][ãa]o|pena|multa|arguido|arguida|inqu[ée]rito|acusa[çc][ãa]o|"
    r"busca|apreens[ãa]o|expuls[ãa]o|detido|cauc[ãa]o|cau[çc][ãa]o)\b",
    re.IGNORECASE,
)
_NEGATION_EXCEPTION_TRIGGER_RE = re.compile(
    r"\b(?:sem preju[íi]zo|improcedente|indefiro|indefere|salvo|exceto|excepto|"
    r"com exce[çc][ãa]o|ressalvado|sob pena de|no prazo de|n[ãa]o h[áa] lugar)\b",
    re.IGNORECASE,
)


class SourceInventoryResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    critical_legal_facts: list[str] = Field(default_factory=list)
    obligations_and_deadlines: list[str] = Field(default_factory=list)
    negations_and_exceptions: list[str] = Field(default_factory=list)
    dispositive_orders: list[str] = Field(default_factory=list)
    parties_and_roles: list[str] = Field(default_factory=list)
    dates_amounts_identifiers: list[str] = Field(default_factory=list)
    enumerated_items: list[str] = Field(default_factory=list)
    peripheral_items: list[str] = Field(default_factory=list)
    source_legibility_ok: bool = Field(default=True)
    source_coverage_notes: list[str] = Field(default_factory=list)


class SemanticFindingModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    severity: Literal["critical", "high", "medium", "info"] = Field(default="medium")
    category: str = Field(default="general_semantic")
    slot_id: str = Field(default="")
    title: str = Field(default="")
    message: str = Field(default="")
    source_excerpt: str = Field(default="")
    translation_excerpt: str = Field(default="")
    action_needed: str = Field(default="")


class SemanticSlotPatchModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slot_id: str = Field(default="")
    corrected_text: str = Field(default="")
    reason: str = Field(default="")
    finding_index: int | None = Field(default=None)


class SemanticComparisonResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    findings: list[SemanticFindingModel] = Field(default_factory=list)
    patches: list[SemanticSlotPatchModel] = Field(default_factory=list)
    requires_manual_review: bool = Field(default=False)
    summary: str = Field(default="")


class FinalVerificationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    verified_clean: bool = Field(default=True)
    remaining_findings: list[SemanticFindingModel] = Field(default_factory=list)
    manual_review_required: bool = Field(default=False)
    summary: str = Field(default="")


@dataclass(slots=True)
class SemanticReviewRunResult:
    policy: str
    model: str
    status: str
    pages: dict[int, dict[str, Any]] = field(default_factory=dict)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    api_calls_count: int = 0
    pages_verified: int = 0
    pages_corrected: int = 0
    pages_escalated: int = 0
    pages_incomplete: int = 0
    pages_failed: int = 0
    corrections_applied_count: int = 0
    cancelled: bool = False
    authentication_failure: bool = False
    error_message: str = ""

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SEMANTIC_REVIEW_SCHEMA_VERSION,
            "policy": self.policy,
            "model": self.model,
            "status": self.status,
            "pages_verified": int(self.pages_verified),
            "pages_corrected": int(self.pages_corrected),
            "pages_escalated": int(self.pages_escalated),
            "pages_incomplete": int(self.pages_incomplete),
            "pages_failed": int(self.pages_failed),
            "corrections_applied_count": int(self.corrections_applied_count),
            "warnings": list(self.warnings),
            "usage": {
                "input_tokens": int(self.input_tokens),
                "output_tokens": int(self.output_tokens),
                "reasoning_tokens": int(self.reasoning_tokens),
                "total_tokens": int(self.total_tokens),
                "api_calls_count": int(self.api_calls_count),
            },
            "cancelled": bool(self.cancelled),
            "authentication_failure": bool(self.authentication_failure),
            "error_message": self.error_message,
        }


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _strict_response_format(name: str, model_cls: type[BaseModel]) -> dict[str, Any]:
    schema = _inline_json_schema(model_cls.model_json_schema())

    def _finalize(node: Any) -> Any:
        if isinstance(node, list):
            return [_finalize(item) for item in node]
        if not isinstance(node, dict):
            return node
        out = {k: _finalize(v) for k, v in node.items()}
        if out.get("type") == "object" and isinstance(out.get("properties"), dict):
            out["additionalProperties"] = False
            props = out["properties"]
            if props:
                out["required"] = list(props.keys())
        return out

    return {
        "type": "json_schema",
        "name": name,
        "strict": True,
        "schema": _finalize(schema),
    }


def _strip_code_fence(raw_text: str) -> str:
    cleaned = str(raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _parse_model_response(raw_output: str, model_cls: type[BaseModel]) -> BaseModel:
    cleaned = _strip_code_fence(raw_output)
    if not cleaned:
        raise ValueError("empty_semantic_review_output")
    obj = json.loads(cleaned)
    if not isinstance(obj, dict):
        raise ValueError("non_object_semantic_review_output")
    return model_cls.model_validate(obj)


def _accumulate_usage(
    target: SemanticReviewRunResult,
    usage: Mapping[str, Any] | None,
    *,
    count_call: bool = True,
) -> None:
    if count_call:
        target.api_calls_count += 1
    if not isinstance(usage, Mapping):
        return
    in_tok = int(usage.get("input_tokens", 0) or 0)
    out_tok = int(usage.get("output_tokens", 0) or 0)
    reason_tok = int(usage.get("reasoning_tokens", 0) or 0)
    tot_tok = int(usage.get("total_tokens", 0) or 0)
    if tot_tok <= 0:
        tot_tok = in_tok + out_tok
    target.input_tokens += in_tok
    target.output_tokens += out_tok
    target.reasoning_tokens += reason_tok
    target.total_tokens += tot_tok


def _accumulate_attempt_usages(
    target: SemanticReviewRunResult,
    attempt_usage: Any,
    fallback_usage: Any,
) -> None:
    if isinstance(attempt_usage, Sequence) and not isinstance(attempt_usage, (str, bytes)) and len(attempt_usage) > 0:
        for item in attempt_usage:
            _accumulate_usage(target, item if isinstance(item, Mapping) else None, count_call=True)
        return
    _accumulate_usage(target, fallback_usage if isinstance(fallback_usage, Mapping) else None, count_call=True)


def extract_structural_slots(doc: PageStructuralDocument) -> list[dict[str, str]]:
    """Return ordered editable text slots from a PageStructuralDocument."""
    slots: list[dict[str, str]] = []
    hdr = doc.header_stationery
    for idx, line in enumerate(hdr.top_left_stamp_lines):
        if str(line or "").strip():
            slots.append({"slot_id": f"header.stamp[{idx}]", "kind": "header_stamp", "text": str(line)})
    for idx, line in enumerate(hdr.center_institution_lines):
        if str(line or "").strip():
            slots.append({"slot_id": f"header.center[{idx}]", "kind": "header_center", "text": str(line)})
    if str(hdr.sub_line or "").strip():
        slots.append({"slot_id": "header.sub_line", "kind": "header_sub_line", "text": str(hdr.sub_line)})

    ftr = doc.footer_stationery
    for idx, line in enumerate(ftr.court_contact_lines):
        if str(line or "").strip():
            slots.append({"slot_id": f"footer.contact[{idx}]", "kind": "footer_contact", "text": str(line)})
    if str(ftr.legal_note or "").strip():
        slots.append({"slot_id": "footer.legal_note", "kind": "footer_legal_note", "text": str(ftr.legal_note)})

    def _add_paragraph(slot_id: str, kind: str, para: StyledParagraph) -> None:
        if para.item_type in {"divider_stars", "horizontal_rule"}:
            return
        text = para.plain_text()
        if not text.strip():
            return
        slots.append({"slot_id": slot_id, "kind": kind, "text": text})

    for ri, region in enumerate(doc.regions):
        for pi, para in enumerate(region.flow_items):
            _add_paragraph(f"r{ri}.flow[{pi}]", f"region:{region.kind}", para)
        for pi, para in enumerate(region.left_items):
            _add_paragraph(f"r{ri}.left[{pi}]", f"region:{region.kind}:left", para)
        for pi, para in enumerate(region.right_items):
            _add_paragraph(f"r{ri}.right[{pi}]", f"region:{region.kind}:right", para)
        for mi, cell in enumerate(region.metadata_cells):
            for pi, para in enumerate(cell.paragraphs):
                _add_paragraph(f"r{ri}.meta[{mi}].p[{pi}]", "metadata_cell", para)
        for rwi, row in enumerate(region.table_rows):
            for ci, cell in enumerate(row.cells):
                for pi, para in enumerate(cell.paragraphs):
                    _add_paragraph(f"r{ri}.row[{rwi}].c[{ci}].p[{pi}]", "table_cell", para)
    return slots


def _locate_slot_setter(
    doc: PageStructuralDocument,
    slot_id: str,
) -> tuple[str, Callable[[str], None]] | None:
    if slot_id == "header.sub_line":
        return str(doc.header_stationery.sub_line or ""), lambda v: setattr(doc.header_stationery, "sub_line", v)
    if slot_id == "footer.legal_note":
        return str(doc.footer_stationery.legal_note or ""), lambda v: setattr(doc.footer_stationery, "legal_note", v)

    m = re.fullmatch(r"header\.stamp\[(\d+)\]", slot_id)
    if m:
        idx = int(m.group(1))
        lines = doc.header_stationery.top_left_stamp_lines
        if 0 <= idx < len(lines):
            return str(lines[idx] or ""), lambda v, i=idx: lines.__setitem__(i, v)
        return None
    m = re.fullmatch(r"header\.center\[(\d+)\]", slot_id)
    if m:
        idx = int(m.group(1))
        lines = doc.header_stationery.center_institution_lines
        if 0 <= idx < len(lines):
            return str(lines[idx] or ""), lambda v, i=idx: lines.__setitem__(i, v)
        return None
    m = re.fullmatch(r"footer\.contact\[(\d+)\]", slot_id)
    if m:
        idx = int(m.group(1))
        lines = doc.footer_stationery.court_contact_lines
        if 0 <= idx < len(lines):
            return str(lines[idx] or ""), lambda v, i=idx: lines.__setitem__(i, v)
        return None

    def _para_setter(para: StyledParagraph) -> tuple[str, Callable[[str], None]] | None:
        if para.item_type in {"divider_stars", "horizontal_rule"}:
            return None

        def _set(new_text: str) -> None:
            # Clearing runs avoids stale pre-patch inline runs overriding the patched paragraph text.
            para.text = new_text
            para.runs = []

        return para.plain_text(), _set

    m = re.fullmatch(r"r(\d+)\.(flow|left|right)\[(\d+)\]", slot_id)
    if m:
        ri, bucket, pi = int(m.group(1)), m.group(2), int(m.group(3))
        if not (0 <= ri < len(doc.regions)):
            return None
        region = doc.regions[ri]
        items = (
            region.flow_items
            if bucket == "flow"
            else region.left_items
            if bucket == "left"
            else region.right_items
        )
        if 0 <= pi < len(items):
            return _para_setter(items[pi])
        return None

    m = re.fullmatch(r"r(\d+)\.meta\[(\d+)\]\.p\[(\d+)\]", slot_id)
    if m:
        ri, mi, pi = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 0 <= ri < len(doc.regions) and 0 <= mi < len(doc.regions[ri].metadata_cells):
            paras = doc.regions[ri].metadata_cells[mi].paragraphs
            if 0 <= pi < len(paras):
                return _para_setter(paras[pi])
        return None

    m = re.fullmatch(r"r(\d+)\.row\[(\d+)\]\.c\[(\d+)\]\.p\[(\d+)\]", slot_id)
    if m:
        ri, rwi, ci, pi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        if 0 <= ri < len(doc.regions) and 0 <= rwi < len(doc.regions[ri].table_rows):
            cells = doc.regions[ri].table_rows[rwi].cells
            if 0 <= ci < len(cells) and 0 <= pi < len(cells[ci].paragraphs):
                return _para_setter(cells[ci].paragraphs[pi])
        return None

    return None


def apply_structural_slot_patches(
    doc: PageStructuralDocument,
    patches: Sequence[SemanticSlotPatchModel | Mapping[str, Any]],
) -> tuple[PageStructuralDocument, list[dict[str, Any]], list[str]]:
    """Apply slot-level patches deterministically on a deep copy; reject invalid targets cleanly."""
    candidate = deepcopy(doc)
    applied: list[dict[str, Any]] = []
    errors: list[str] = []
    for raw_patch in patches:
        if isinstance(raw_patch, SemanticSlotPatchModel):
            slot_id = str(raw_patch.slot_id or "").strip()
            corrected_text = str(raw_patch.corrected_text or "")
            reason = str(raw_patch.reason or "").strip()
        else:
            slot_id = str(raw_patch.get("slot_id", "") or "").strip()
            corrected_text = str(raw_patch.get("corrected_text", "") or "")
            reason = str(raw_patch.get("reason", "") or "").strip()
        if not slot_id:
            errors.append("patch_missing_slot_id")
            continue
        if not corrected_text.strip():
            errors.append(f"patch_empty_replacement:{slot_id}")
            continue
        located = _locate_slot_setter(candidate, slot_id)
        if located is None:
            errors.append(f"patch_unknown_slot:{slot_id}")
            continue
        before_text, setter = located
        if before_text.strip() == corrected_text.strip():
            continue
        setter(corrected_text)
        applied.append(
            {
                "slot_id": slot_id,
                "before_excerpt": before_text[:180],
                "after_excerpt": corrected_text[:180],
                "reason": reason,
            }
        )
    return candidate, applied, errors


def assess_page_semantic_risk(
    *,
    page_number: int,
    source_text: str,
    flat_text: str,
    page_meta: Mapping[str, Any] | None,
    target_lang: str,
    selected_page_count: int,
    peripheral_omissions: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Identify objective risk triggers for adaptive independent semantic review."""
    _ = flat_text
    meta = dict(page_meta or {})
    unwrapped_source = unwrap_internal_placeholders(str(source_text or "")).strip()
    triggers: list[str] = []
    if _DISPOSITIVE_TRIGGER_RE.search(unwrapped_source):
        triggers.append("dispositive_order")
    if _LIBERTY_CRIMINAL_TRIGGER_RE.search(unwrapped_source):
        triggers.append("criminal_liberty_restriction")
    if _NEGATION_EXCEPTION_TRIGGER_RE.search(unwrapped_source):
        triggers.append("negation_exception_deadline")
    if int(selected_page_count or 0) >= 3:
        triggers.append("multi_page_order")
    ocr_used = bool(meta.get("ocr_used", False)) or str(meta.get("source_route", "")).strip().lower() == "ocr"
    partial_ocr = bool(meta.get("ocr_partial_coverage_suspect", False))
    image_used = bool(meta.get("image_used", False))
    sparse_text = len(unwrapped_source) < 180
    if ocr_used or partial_ocr or image_used or sparse_text:
        triggers.append("ocr_or_scan_page")
    if (
        bool(meta.get("retry_used", False))
        or bool(meta.get("validator_failed", False))
        or int(meta.get("ar_locked_token_autofix_applied", 0) or 0) > 0
    ):
        triggers.append("prior_retry_or_autofix")
    comp_signals = meta.get("completeness_signals")
    has_page_peripheral = any(int(item.get("page_number") or 0) == int(page_number) for item in peripheral_omissions)
    if (isinstance(comp_signals, Sequence) and not isinstance(comp_signals, (str, bytes)) and len(comp_signals) > 0) or has_page_peripheral:
        triggers.append("completeness_or_peripheral_signal")
    if str(target_lang or "").strip().upper() == "AR" and (ocr_used or bool(meta.get("ar_locked_token_autofix_applied", 0))):
        triggers.append("arabic_critical_check")
    requires_image_grounding = bool(ocr_used or partial_ocr or image_used or sparse_text)
    return {
        "high_risk": bool(triggers),
        "triggers": triggers,
        "requires_image_grounding": requires_image_grounding,
        "ocr_used": bool(ocr_used),
        "partial_ocr_suspect": partial_ocr,
        "sparse_source_text": len(unwrapped_source) < 40,
    }


def _load_page_image_data_url(pdf_path: Path, page_number: int) -> tuple[str | None, str]:
    if not pdf_path.exists():
        return None, ""
    try:
        rendered = render_source_page_image_data_url(pdf_path, page_number - 1)
    except Exception:  # noqa: BLE001
        return None, ""
    data_url = str(getattr(rendered, "data_url", "") or "").strip()
    if not data_url:
        return None, ""
    return data_url, hashlib.sha256(data_url.encode("utf-8")).hexdigest()


def _semantic_instructions(lang: TargetLang) -> str:
    return (
        "You are an independent senior legal translation quality auditor verifying a Portuguese legal document "
        f"translated into {lang.value}. Compare strictly against the supplied Portuguese source text and image "
        "(when provided). Never assume the draft is correct. Flag every omission, reversed negation or exception, "
        "wrong judicial order, changed party/role, wrong date/deadline/amount/article/case number, missing numbered or "
        "lettered item, untranslated Portuguese legal term, hallucinated clause, or header/footer/stamp omission."
    )


def _format_slots_for_prompt(slots: Sequence[Mapping[str, str]], *, lang: TargetLang) -> str:
    lines: list[str] = []
    for item in slots:
        slot_id = str(item.get("slot_id") or "")
        kind = str(item.get("kind") or "")
        text = str(item.get("text") or "")
        if lang == TargetLang.AR:
            lines.append(f"[{slot_id} ({kind})]: {text}")
        else:
            lines.append(f"[{slot_id} ({kind})]: {unwrap_internal_placeholders(text)}")
    return "\n".join(lines)


def _stage1_prompt(*, page_number: int, target_lang: TargetLang, source_text: str, image_attached: bool) -> str:
    image_note = (
        "A page image is attached: cross-check scanned/handwritten/header/stamp text visible in the image against the extracted source text."
        if image_attached
        else "No image is attached; inspect the extracted source text below."
    )
    return (
        f"STAGE 1 — INDEPENDENT SOURCE LEGAL INVENTORY (Page {page_number}, Target={target_lang.value})\n"
        f"{image_note}\n"
        "Extract ONLY verifiable facts from the Portuguese source. Do not guess illegible text; if illegible or cropped, "
        "set source_legibility_ok=false and explain in source_coverage_notes.\n\n"
        "--- PORTUGUESE SOURCE TEXT ---\n"
        f"{unwrap_internal_placeholders(source_text).strip() or '[EMPTY EXTRACTED TEXT — INSPECT ATTACHED IMAGE]'}"
    )


def _stage2_prompt(
    *,
    page_number: int,
    target_lang: TargetLang,
    source_text: str,
    slots: Sequence[Mapping[str, str]],
    inventory: SourceInventoryResponse | None,
    glossary_prompt: str,
    image_attached: bool,
) -> str:
    inv_block = (
        f"\n--- INDEPENDENT SOURCE INVENTORY ---\n{inventory.model_dump_json(indent=2)}\n"
        if inventory is not None
        else ""
    )
    glossary_block = f"\n--- APPROVED GLOSSARY CONSTRAINTS ---\n{glossary_prompt.strip()}\n" if glossary_prompt.strip() else ""
    ar_rule = (
        "\nIMPORTANT FOR ARABIC PATCHES: Any corrected_text for a slot MUST preserve all [[...]] locked tokens verbatim "
        "(exact spelling and count) matching the translated slots / source identifiers.\n"
        if target_lang == TargetLang.AR
        else ""
    )
    image_note = (
        "Cross-check both the Portuguese source text and the attached page image."
        if image_attached
        else "Cross-check against the Portuguese source text below."
    )
    return (
        f"STAGE 2 — INDEPENDENT SEMANTIC COMPARISON & TARGETED PATCHES (Page {page_number}, Target={target_lang.value})\n"
        f"{image_note}\n"
        "Identify all semantic/completeness defects. For clear localized wording/omission/negation/terminology defects "
        "that belong in an existing slot_id, emit targeted patches using the exact slot_id. If a defect requires human layout "
        "review or spans ambiguous/illegible source, emit a critical/high finding and set requires_manual_review=true."
        f"{ar_rule}"
        f"{inv_block}{glossary_block}\n"
        "--- PORTUGUESE SOURCE TEXT ---\n"
        f"{unwrap_internal_placeholders(source_text).strip() or '[EMPTY EXTRACTED TEXT — INSPECT ATTACHED IMAGE]'}\n\n"
        "--- CANDIDATE TRANSLATED SLOTS ---\n"
        f"{_format_slots_for_prompt(slots, lang=target_lang)}"
    )


def _stage3_prompt(
    *,
    page_number: int,
    target_lang: TargetLang,
    source_text: str,
    slots: Sequence[Mapping[str, str]],
    inventory: SourceInventoryResponse | None,
    applied_patches: Sequence[Mapping[str, Any]],
    prior_findings: Sequence[Mapping[str, Any]],
    image_attached: bool,
) -> str:
    inv_block = (
        f"\n--- INDEPENDENT SOURCE INVENTORY ---\n{inventory.model_dump_json(indent=2)}\n"
        if inventory is not None
        else ""
    )
    patch_block = json.dumps(list(applied_patches), ensure_ascii=False, indent=2) if applied_patches else "[]"
    findings_block = json.dumps(list(prior_findings), ensure_ascii=False, indent=2) if prior_findings else "[]"
    image_note = (
        "Verify directly against both the source text and attached image."
        if image_attached
        else "Verify directly against the source text."
    )
    return (
        f"STAGE 3 — INDEPENDENT FINAL VERIFICATION (Page {page_number}, Target={target_lang.value})\n"
        f"{image_note} Verify independently whether the candidate translated slots accurately convey EVERY legal fact, "
        "order, negation, exception, deadline, amount, party role, article, and enumerated item without omissions or hallucinations. "
        "Set verified_clean=false if ANY critical/high defect remains or was introduced."
        f"{inv_block}\n"
        "--- APPLIED CORRECTIONS LOG ---\n"
        f"{patch_block}\n\n"
        "--- PRIOR AUDIT FINDINGS ---\n"
        f"{findings_block}\n\n"
        "--- PORTUGUESE SOURCE TEXT ---\n"
        f"{unwrap_internal_placeholders(source_text).strip() or '[EMPTY EXTRACTED TEXT — INSPECT ATTACHED IMAGE]'}\n\n"
        "--- CANDIDATE FINAL TRANSLATED SLOTS ---\n"
        f"{_format_slots_for_prompt(slots, lang=target_lang)}"
    )


def _normalize_warning(
    raw: SemanticFindingModel | Mapping[str, Any],
    *,
    page_number: int | None,
    correction_attempted: bool = False,
    correction_succeeded: bool = False,
    resolved: bool = False,
    index_hint: int = 0,
) -> dict[str, Any]:
    if isinstance(raw, SemanticFindingModel):
        data = raw.model_dump()
    else:
        data = dict(raw)
    severity = str(data.get("severity") or "medium").strip().lower()
    if severity not in _SEVERITY_ORDER:
        severity = "medium"
    category = str(data.get("category") or "general_semantic").strip() or "general_semantic"
    slot_id = str(data.get("slot_id") or "").strip()
    title = str(data.get("title") or "").strip() or category.replace("_", " ").title()
    message = str(data.get("message") or "").strip() or title
    source_excerpt = str(data.get("source_excerpt") or "").strip()[:220]
    translation_excerpt = str(data.get("translation_excerpt") or "").strip()[:220]
    action_needed = str(data.get("action_needed") or "").strip() or (
        "Inspect the flagged section in Word against the Portuguese source before delivery."
    )
    warning_key = hashlib.sha256(
        f"{page_number}|{severity}|{category}|{slot_id}|{title.casefold()}|{message.casefold()}".encode("utf-8")
    ).hexdigest()[:16]
    return {
        "warning_id": f"qw_{warning_key}_{index_hint}" if index_hint < 0 else f"qw_{warning_key}",
        "page_number": int(page_number) if page_number is not None else None,
        "severity": severity,
        "category": category,
        "slot_id": slot_id,
        "title": title,
        "message": message,
        "source_excerpt": source_excerpt,
        "translation_excerpt": translation_excerpt,
        "correction_attempted": bool(correction_attempted),
        "correction_succeeded": bool(correction_succeeded),
        "resolved": bool(resolved),
        "action_needed": action_needed,
    }


def _review_artifact_dir(run_dir: Path) -> Path:
    return run_dir / SEMANTIC_REVIEW_DIRNAME


def _page_review_path(run_dir: Path, page_number: int) -> Path:
    return _review_artifact_dir(run_dir) / f"page_{page_number:04d}.review.json"


def _primary_structural_backup_path(pages_dir: Path, page_number: int) -> Path:
    return pages_dir / f"page_{page_number:04d}.primary.structural.json"


def _compute_page_provenance_sha256(
    *,
    page_number: int,
    target_lang: str,
    policy: str,
    model: str,
    source_text: str,
    page_image_sha256: str,
    primary_structural_json: str,
    glossary_digest: str,
) -> str:
    payload = {
        "schema_version": SEMANTIC_REVIEW_SCHEMA_VERSION,
        "page_number": int(page_number),
        "target_lang": str(target_lang),
        "policy": str(policy),
        "model": str(model),
        "source_text_sha256": sha256_of_text(source_text),
        "page_image_sha256": str(page_image_sha256 or ""),
        "primary_structural_sha256": sha256_of_text(primary_structural_json),
        "glossary_digest": str(glossary_digest or ""),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _try_reuse_page_review(
    *,
    review_path: Path,
    structural_path: Path,
    provenance_sha256: str,
) -> dict[str, Any] | None:
    if not review_path.is_file() or not structural_path.is_file():
        return None
    try:
        record = json.loads(review_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    if record.get("schema_version") != SEMANTIC_REVIEW_SCHEMA_VERSION:
        return None
    if record.get("provenance_sha256") != provenance_sha256:
        return None
    status = str(record.get("status") or "").strip()
    if status not in {"verification_completed", "verification_completed_with_corrections"}:
        return None
    current_struct_sha = sha256_of_text(structural_path.read_text(encoding="utf-8"))
    if record.get("final_structural_sha256") != current_struct_sha:
        return None
    reused = dict(record)
    reused["reused_from_cache"] = True
    return reused


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _call_semantic_stage(
    client: Any,
    *,
    instructions: str,
    prompt_text: str,
    effort: str,
    image_data_url: str | None,
    response_format: dict[str, Any],
    accountant: Any,
    purpose: str,
    page_number: int,
    run_result: SemanticReviewRunResult,
) -> dict[str, Any]:
    with accounting_context(accountant, purpose=purpose, page_number=page_number):
        try:
            response = client.create_page_response(
                instructions=instructions,
                prompt_text=prompt_text,
                effort=effort,
                image_data_url=image_data_url,
                image_detail="high" if image_data_url else "auto",
                response_format=response_format,
                max_output_tokens=SEMANTIC_REVIEW_MAX_OUTPUT_TOKENS,
                timeout_seconds=SEMANTIC_REVIEW_TIMEOUT_SECONDS,
            )
        except ApiCallError as exc:
            _accumulate_attempt_usages(
                run_result,
                getattr(exc, "attempt_usage", None),
                getattr(exc, "usage", None),
            )
            raise
    _accumulate_attempt_usages(
        run_result,
        getattr(response, "attempt_usage", None),
        getattr(response, "usage", None),
    )
    return {"raw_output": str(getattr(response, "raw_output", "") or "")}


def run_gemini_structural_semantic_review(
    *,
    client: Any,
    config: RunConfig,
    paths: Any,
    run_state: Any,
    selected_pages: Sequence[int],
    glossary_digest: str = "",
    glossary_prompt_builder: Callable[[int, str], str] | None = None,
    accountant: Any = None,
    cancel_check: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
    model: str = GEMINI_SEMANTIC_REVIEW_MODEL,
) -> SemanticReviewRunResult:
    """Execute adaptive independent semantic verification across completed structural pages."""
    policy = normalize_gemini_semantic_review_policy(
        getattr(config, "gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
        default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    )
    result = SemanticReviewRunResult(
        policy=policy,
        model=str(model or GEMINI_SEMANTIC_REVIEW_MODEL),
        status="verification_intentionally_skipped" if policy == "fast_structural_only" else "verification_completed",
    )
    if policy == "fast_structural_only":
        _write_json_atomic(_review_artifact_dir(paths.run_dir) / "run_semantic_summary.json", result.to_summary_dict())
        return result

    instructions = _semantic_instructions(config.target_lang)
    effort = str(getattr(config, "helper_thinking_level", "high") or "high").strip().lower()
    if effort not in {"low", "medium", "high", "xhigh"}:
        effort = "high"

    bundles_by_page = {
        bundle.page_number: bundle
        for bundle in load_structural_bundles(
            run_dir=paths.run_dir,
            pages_dir=paths.pages_dir,
            page_numbers=selected_pages,
        )
    }

    stage1_format = _strict_response_format("semantic_source_inventory_v1", SourceInventoryResponse)
    stage2_format = _strict_response_format("semantic_comparison_v1", SemanticComparisonResponse)
    stage3_format = _strict_response_format("semantic_final_verify_v1", FinalVerificationResponse)

    if log is not None:
        log(f"Running independent Gemini semantic verification (policy={policy}, pages={len(selected_pages)}).")

    all_warnings: list[dict[str, Any]] = []

    for idx, page_number in enumerate(selected_pages):
        if cancel_check is not None and cancel_check():
            result.cancelled = True
            for rem_page in selected_pages[idx:]:
                result.pages_incomplete += 1
                rem_warning = _normalize_warning(
                    {
                        "severity": "critical",
                        "category": "verification_incomplete",
                        "title": "Semantic verification interrupted before completion",
                        "message": f"Page {rem_page} semantic verification did not complete due to cancellation.",
                        "action_needed": "Resume or rerun translation so independent semantic verification completes.",
                    },
                    page_number=rem_page,
                )
                all_warnings.append(rem_warning)
                result.pages[int(rem_page)] = {
                    "page_number": int(rem_page),
                    "status": "verification_incomplete",
                    "warnings": [rem_warning],
                }
            break

        bundle = bundles_by_page.get(int(page_number))
        struct_path = structural_json_path(paths.pages_dir, int(page_number))
        if bundle is None or not struct_path.is_file():
            result.pages_failed += 1
            warn = _normalize_warning(
                {
                    "severity": "critical",
                    "category": "verification_error",
                    "title": "Missing structural page artifact",
                    "message": f"Cannot verify page {page_number}: structural page artifact is missing.",
                    "action_needed": "Inspect and re-run translation for this page before delivery.",
                },
                page_number=page_number,
            )
            all_warnings.append(warn)
            result.pages[int(page_number)] = {
                "page_number": int(page_number),
                "status": "verification_failed",
                "warnings": [warn],
            }
            continue

        primary_backup_path = _primary_structural_backup_path(paths.pages_dir, int(page_number))
        if primary_backup_path.is_file():
            primary_json_text = primary_backup_path.read_text(encoding="utf-8")
            primary_doc = PageStructuralDocument.model_validate_json(primary_json_text)
        else:
            primary_json_text = struct_path.read_text(encoding="utf-8")
            primary_doc = bundle.document

        src_path = structural_source_path(paths.pages_dir, int(page_number))
        source_text = src_path.read_text(encoding="utf-8") if src_path.is_file() else ""
        page_meta = dict((getattr(run_state, "pages", {}) or {}).get(str(page_number), {}) or {})

        ev_path = structural_evidence_path(paths.pages_dir, int(page_number))
        ev_payload: dict[str, Any] = {}
        if ev_path.is_file():
            try:
                loaded_ev = json.loads(ev_path.read_text(encoding="utf-8"))
                if isinstance(loaded_ev, dict):
                    ev_payload = loaded_ev
            except (OSError, json.JSONDecodeError):
                ev_payload = {}

        if not source_text and str(config.pdf_path).lower().endswith(".pdf") and Path(config.pdf_path).exists():
            try:
                from .pdf_text_order import extract_ordered_page_text

                source_text = extract_ordered_page_text(config.pdf_path, int(page_number) - 1).text
            except Exception:  # noqa: BLE001
                source_text = ""

        flat_path = paths.pages_dir / f"page_{int(page_number):04d}.txt"
        flat_text = flat_path.read_text(encoding="utf-8") if flat_path.is_file() else ""

        risk = assess_page_semantic_risk(
            page_number=int(page_number),
            source_text=source_text,
            flat_text=flat_text,
            page_meta=page_meta,
            target_lang=config.target_lang.value,
            selected_page_count=len(selected_pages),
        )

        image_data_url: str | None = None
        image_sha256 = ""
        if risk["requires_image_grounding"]:
            image_data_url, image_sha256 = _load_page_image_data_url(Path(config.pdf_path), int(page_number))

        provenance_sha256 = _compute_page_provenance_sha256(
            page_number=int(page_number),
            target_lang=config.target_lang.value,
            policy=policy,
            model=result.model,
            source_text=source_text,
            page_image_sha256=image_sha256,
            primary_structural_json=primary_json_text,
            glossary_digest=glossary_digest,
        )
        review_path = _page_review_path(paths.run_dir, int(page_number))
        if bool(getattr(config, "resume", False)):
            reused = _try_reuse_page_review(
                review_path=review_path,
                structural_path=struct_path,
                provenance_sha256=provenance_sha256,
            )
            if reused is not None:
                result.pages[int(page_number)] = reused
                all_warnings.extend(list(reused.get("warnings") or []))
                if reused.get("status") == "verification_completed_with_corrections":
                    result.pages_corrected += 1
                    result.corrections_applied_count += int(reused.get("corrections_applied_count", 0) or 0)
                else:
                    result.pages_verified += 1
                continue

        # Fail closed when OCR/scan evidence has insufficient source text or OCR route without image grounding.
        if (risk["partial_ocr_suspect"] or risk["sparse_source_text"] or risk.get("ocr_used")) and image_data_url is None:
            result.pages_incomplete += 1
            warn = _normalize_warning(
                {
                    "severity": "critical",
                    "category": "ocr_partial_coverage",
                    "title": "Partial or sparse OCR without visual grounding",
                    "message": (
                        f"Page {page_number} has partial/sparse extracted source text without an attached page image; "
                        "independent semantic verification cannot confirm completeness."
                    ),
                    "action_needed": "Enable Images=always or inspect this scanned page manually in Word before delivery.",
                },
                page_number=page_number,
            )
            all_warnings.append(warn)
            page_record = {
                "schema_version": SEMANTIC_REVIEW_SCHEMA_VERSION,
                "page_number": int(page_number),
                "status": "verification_incomplete",
                "policy": policy,
                "model": result.model,
                "provenance_sha256": provenance_sha256,
                "risk": risk,
                "warnings": [warn],
                "verified_at": _utc_now(),
            }
            result.pages[int(page_number)] = page_record
            _write_json_atomic(review_path, page_record)
            continue

        slots = extract_structural_slots(primary_doc)
        glossary_prompt = (
            glossary_prompt_builder(int(page_number), source_text)
            if glossary_prompt_builder is not None
            else ""
        )

        need_stage1 = policy in {"enhanced", "maximum"} or (policy == "standard" and bool(risk["high_risk"]))
        escalated = bool(policy == "standard" and risk["high_risk"])
        inventory_obj: SourceInventoryResponse | None = None
        applied_patches: list[dict[str, Any]] = []
        page_warnings: list[dict[str, Any]] = []
        stages_run: list[str] = []
        candidate_doc = primary_doc
        candidate_flat_text = flat_text
        page_status = "verification_completed"

        try:
            if need_stage1:
                if cancel_check is not None and cancel_check():
                    raise InterruptedError("cancelled")
                stages_run.append("stage1_source_inventory")
                s1_raw = _call_semantic_stage(
                    client,
                    instructions=instructions,
                    prompt_text=_stage1_prompt(
                        page_number=int(page_number),
                        target_lang=config.target_lang,
                        source_text=source_text,
                        image_attached=bool(image_data_url),
                    ),
                    effort=effort,
                    image_data_url=image_data_url,
                    response_format=stage1_format,
                    accountant=accountant,
                    purpose="semantic_inventory",
                    page_number=int(page_number),
                    run_result=result,
                )
                inventory_obj = _parse_model_response(s1_raw["raw_output"], SourceInventoryResponse)  # type: ignore[assignment]
                if not inventory_obj.source_legibility_ok:
                    page_warnings.append(
                        _normalize_warning(
                            {
                                "severity": "high",
                                "category": "ocr_partial_coverage",
                                "title": "Source page legibility warning",
                                "message": "; ".join(inventory_obj.source_coverage_notes)
                                or f"Page {page_number} source legibility was flagged by independent review.",
                                "action_needed": "Verify illegible or faint source passages manually against the PDF.",
                            },
                            page_number=page_number,
                        )
                    )

            if cancel_check is not None and cancel_check():
                raise InterruptedError("cancelled")
            stages_run.append("stage2_compare_and_correct")
            s2_raw = _call_semantic_stage(
                client,
                instructions=instructions,
                prompt_text=_stage2_prompt(
                    page_number=int(page_number),
                    target_lang=config.target_lang,
                    source_text=source_text,
                    slots=slots,
                    inventory=inventory_obj,
                    glossary_prompt=glossary_prompt,
                    image_attached=bool(image_data_url),
                ),
                effort=effort,
                image_data_url=image_data_url,
                response_format=stage2_format,
                accountant=accountant,
                purpose="semantic_correction" if need_stage1 else "semantic_audit",
                page_number=int(page_number),
                run_result=result,
            )
            s2_obj = _parse_model_response(s2_raw["raw_output"], SemanticComparisonResponse)  # type: ignore[assignment]

            # Auto-escalate standard low-risk pages when Stage 2 uncovers critical/high issues or emits patches.
            if (
                policy == "standard"
                and not need_stage1
                and (
                    bool(s2_obj.patches)
                    or any(f.severity in {"critical", "high"} for f in s2_obj.findings)
                    or bool(s2_obj.requires_manual_review)
                )
            ):
                escalated = True

            patched_indices: set[int] = set()
            patch_errors: list[str] = []
            patched_validated = False

            if s2_obj.patches:
                for p in s2_obj.patches:
                    if p.finding_index is not None:
                        patched_indices.add(int(p.finding_index))
                patched_doc, candidate_applied, patch_errors = apply_structural_slot_patches(primary_doc, s2_obj.patches)
                if patch_errors:
                    page_warnings.append(
                        _normalize_warning(
                            {
                                "severity": "critical",
                                "category": "verification_error",
                                "title": "Invalid automated correction target",
                                "message": f"Automated correction referenced invalid/empty slot(s): {', '.join(patch_errors)}",
                                "action_needed": "Inspect and fix the flagged page manually in Word.",
                            },
                            page_number=page_number,
                            correction_attempted=True,
                            correction_succeeded=False,
                        )
                    )
                if candidate_applied and not patch_errors:
                    src_evidence = extract_source_structural_evidence(config.pdf_path, int(page_number) - 1) if (
                        str(config.pdf_path).lower().endswith(".pdf") and Path(config.pdf_path).exists()
                    ) else None
                    expected_tokens = list(ev_payload.get("expected_ar_tokens") or [])
                    source_is_ocr = bool(ev_payload.get("source_is_ocr", False))
                    try:
                        validated_doc, validated_flat, _ = parse_and_validate_structural_page(
                            patched_doc.model_dump_json(),
                            lang=config.target_lang,
                            source_text=source_text,
                            expected_ar_tokens=expected_tokens,
                            visual_ink_row_ratio=page_meta.get("visual_ink_row_ratio"),
                            expected_peripheral_items=getattr(src_evidence, "peripheral_items", ()),
                            source_is_ocr=source_is_ocr,
                        )
                        candidate_doc = validated_doc
                        candidate_flat_text = validated_flat
                        applied_patches = candidate_applied
                        patched_validated = True
                    except StructuralValidationError as exc:
                        # Fail closed: keep the original valid structural page and surface a critical manual warning.
                        applied_patches = []
                        candidate_doc = primary_doc
                        page_warnings.append(
                            _normalize_warning(
                                {
                                    "severity": "critical",
                                    "category": "verification_error",
                                    "title": "Automated correction failed structural validation",
                                    "message": f"Candidate correction failed validator ({exc.code}); original valid page was kept.",
                                    "action_needed": "Open the Word DOCX and apply this correction manually before delivery.",
                                },
                                page_number=page_number,
                                correction_attempted=True,
                                correction_succeeded=False,
                            )
                        )
                        for idx_f, finding in enumerate(s2_obj.findings):
                            page_warnings.append(
                                _normalize_warning(
                                    finding,
                                    page_number=page_number,
                                    correction_attempted=(idx_f in patched_indices or bool(finding.slot_id)),
                                    correction_succeeded=False,
                                    index_hint=idx_f,
                                )
                            )

            need_stage3 = (
                policy == "maximum"
                or bool(applied_patches)
                or (policy in {"standard", "enhanced"} and (
                    any(f.severity in {"critical", "high"} for f in s2_obj.findings)
                    or bool(s2_obj.requires_manual_review)
                ))
            )

            s3_obj: FinalVerificationResponse | None = None
            if need_stage3:
                if cancel_check is not None and cancel_check():
                    raise InterruptedError("cancelled")
                stages_run.append("stage3_independent_verify")
                verify_slots = extract_structural_slots(candidate_doc)
                s3_raw = _call_semantic_stage(
                    client,
                    instructions=instructions,
                    prompt_text=_stage3_prompt(
                        page_number=int(page_number),
                        target_lang=config.target_lang,
                        source_text=source_text,
                        slots=verify_slots,
                        inventory=inventory_obj,
                        applied_patches=applied_patches,
                        prior_findings=[f.model_dump() for f in s2_obj.findings],
                        image_attached=bool(image_data_url),
                    ),
                    effort=effort,
                    image_data_url=image_data_url,
                    response_format=stage3_format,
                    accountant=accountant,
                    purpose="semantic_verification",
                    page_number=int(page_number),
                    run_result=result,
                )
                s3_obj = _parse_model_response(s3_raw["raw_output"], FinalVerificationResponse)  # type: ignore[assignment]
                for idx_f, rem in enumerate(s3_obj.remaining_findings):
                    page_warnings.append(
                        _normalize_warning(
                            rem,
                            page_number=page_number,
                            correction_attempted=bool(applied_patches),
                            correction_succeeded=False,
                            index_hint=idx_f,
                        )
                    )
                if not s3_obj.verified_clean and not s3_obj.remaining_findings:
                    page_warnings.append(
                        _normalize_warning(
                            {
                                "severity": "critical",
                                "category": "general_semantic",
                                "title": "Final semantic verification did not clear page",
                                "message": s3_obj.summary or f"Page {page_number} requires manual semantic verification.",
                                "action_needed": "Inspect this page in Word against the source PDF.",
                            },
                            page_number=page_number,
                            correction_attempted=bool(applied_patches),
                            correction_succeeded=False,
                        )
                    )
                if s3_obj.manual_review_required and not any(w["severity"] in {"critical", "high"} for w in page_warnings):
                    page_warnings.append(
                        _normalize_warning(
                            {
                                "severity": "high",
                                "category": "general_semantic",
                                "title": "Manual semantic review requested",
                                "message": s3_obj.summary or f"Page {page_number} flagged for manual review.",
                                "action_needed": "Review the flagged page against the Portuguese source.",
                            },
                            page_number=page_number,
                            correction_attempted=bool(applied_patches),
                            correction_succeeded=patched_validated,
                        )
                    )
            else:
                # No Stage 3 needed; still keep any unpatched medium/info findings from Stage 2.
                for idx_f, finding in enumerate(s2_obj.findings):
                    if idx_f not in patched_indices:
                        page_warnings.append(_normalize_warning(finding, page_number=page_number, index_hint=idx_f))

            # Check whether unresolved Stage 2 critical/high findings remained even without Stage 3 changes
            if s2_obj.requires_manual_review and not page_warnings and not applied_patches:
                page_warnings.append(
                    _normalize_warning(
                        {
                            "severity": "high",
                            "category": "general_semantic",
                            "title": "Manual semantic review requested",
                            "message": s2_obj.summary or f"Page {page_number} flagged for manual review.",
                            "action_needed": "Review the translated page against the Portuguese source.",
                        },
                        page_number=page_number,
                    )
                )
            elif any(f.severity in {"critical", "high"} for f in s2_obj.findings) and s3_obj is None and not patched_validated:
                for idx_f, finding in enumerate(s2_obj.findings):
                    if finding.severity in {"critical", "high"}:
                        page_warnings.append(_normalize_warning(finding, page_number=page_number, index_hint=idx_f))

            has_unresolved_serious = any(
                w["severity"] in {"critical", "high"} and not w.get("resolved")
                for w in page_warnings
            )

            # Persist validated corrections only when Stage 3 (if run) verified clean.
            s3_rejected_patch = bool(s3_obj is not None and not s3_obj.verified_clean)
            if applied_patches and patched_validated and not s3_rejected_patch:
                if not primary_backup_path.is_file():
                    primary_backup_path.write_text(primary_json_text, encoding="utf-8")
                src_evidence = (
                    extract_source_structural_evidence(config.pdf_path, int(page_number) - 1)
                    if str(config.pdf_path).lower().endswith(".pdf") and Path(config.pdf_path).exists()
                    else extract_source_structural_evidence(config.pdf_path, 0)
                )
                save_page_structural_artifacts(
                    run_dir=paths.run_dir,
                    pages_dir=paths.pages_dir,
                    page_number=int(page_number),
                    evidence=src_evidence,
                    document=candidate_doc,
                    flat_text=candidate_flat_text,
                    source_text=source_text,
                )
                result.corrections_applied_count += len(applied_patches)
                result.pages_corrected += 1
                page_status = "manual_review_required" if has_unresolved_serious else "verification_completed_with_corrections"
            else:
                if primary_backup_path.is_file() and struct_path.is_file():
                    try:
                        current_struct_text = struct_path.read_text(encoding="utf-8")
                    except OSError:
                        current_struct_text = ""
                    if current_struct_text != primary_json_text:
                        src_evidence = (
                            extract_source_structural_evidence(config.pdf_path, int(page_number) - 1)
                            if str(config.pdf_path).lower().endswith(".pdf") and Path(config.pdf_path).exists()
                            else extract_source_structural_evidence(config.pdf_path, 0)
                        )
                        from .gemini_structural_schema import flatten_structural_text

                        save_page_structural_artifacts(
                            run_dir=paths.run_dir,
                            pages_dir=paths.pages_dir,
                            page_number=int(page_number),
                            evidence=src_evidence,
                            document=primary_doc,
                            flat_text=flatten_structural_text(primary_doc, unwrap_tokens=False),
                            source_text=source_text,
                        )
                applied_patches = []
                if has_unresolved_serious:
                    page_status = "manual_review_required"
                else:
                    result.pages_verified += 1
                    page_status = "verification_completed"

            if escalated:
                result.pages_escalated += 1

            final_struct_sha = sha256_of_text(struct_path.read_text(encoding="utf-8"))
            page_record = {
                "schema_version": SEMANTIC_REVIEW_SCHEMA_VERSION,
                "page_number": int(page_number),
                "status": page_status,
                "policy": policy,
                "model": result.model,
                "escalated": escalated,
                "stages_run": stages_run,
                "risk": risk,
                "applied_patches": applied_patches,
                "corrections_applied_count": len(applied_patches),
                "warnings": page_warnings,
                "provenance_sha256": provenance_sha256,
                "final_structural_sha256": final_struct_sha,
                "verified_at": _utc_now(),
            }
            all_warnings.extend(page_warnings)
            result.pages[int(page_number)] = page_record
            _write_json_atomic(review_path, page_record)

        except InterruptedError:
            result.cancelled = True
            for rem_page in selected_pages[idx:]:
                result.pages_incomplete += 1
                rem_warning = _normalize_warning(
                    {
                        "severity": "critical",
                        "category": "verification_incomplete",
                        "title": "Semantic verification interrupted before completion",
                        "message": f"Page {rem_page} semantic verification was interrupted before finishing.",
                        "action_needed": "Resume or rerun translation before delivery.",
                    },
                    page_number=rem_page,
                )
                all_warnings.append(rem_warning)
                result.pages[int(rem_page)] = {
                    "page_number": int(rem_page),
                    "status": "verification_incomplete",
                    "warnings": [rem_warning],
                }
            break
        except Exception as exc:  # noqa: BLE001
            is_auth = isinstance(exc, ApiCallError) and is_provider_auth_failure(
                "gemini",
                exception_class=exc.exception_class,
                status_code=exc.status_code,
                message=str(exc),
            )
            if is_auth:
                result.authentication_failure = True
            result.pages_failed += 1
            result.error_message = str(exc)[:240]
            fail_warn = _normalize_warning(
                {
                    "severity": "critical",
                    "category": "verification_error",
                    "title": "Semantic verification failed",
                    "message": (
                        f"Independent semantic verification failed on page {page_number}: {type(exc).__name__}: {str(exc)[:180]}"
                    ),
                    "action_needed": "Inspect this page manually in Word or rerun verification once API access succeeds.",
                },
                page_number=page_number,
            )
            all_warnings.append(fail_warn)
            fail_record = {
                "schema_version": SEMANTIC_REVIEW_SCHEMA_VERSION,
                "page_number": int(page_number),
                "status": "verification_failed",
                "policy": policy,
                "model": result.model,
                "escalated": escalated,
                "stages_run": stages_run,
                "provenance_sha256": provenance_sha256,
                "error": str(exc)[:240],
                "warnings": [fail_warn],
                "verified_at": _utc_now(),
            }
            result.pages[int(page_number)] = fail_record
            _write_json_atomic(review_path, fail_record)

    result.warnings = deduplicate_and_sort_warnings(all_warnings)
    if result.pages_failed > 0:
        result.status = "verification_failed"
    elif result.pages_incomplete > 0 or result.cancelled:
        result.status = "verification_incomplete"
    elif any(w["severity"] in {"critical", "high"} and not w.get("resolved") for w in result.warnings):
        result.status = "manual_review_required"
    elif result.corrections_applied_count > 0:
        result.status = "verification_completed_with_corrections"
    else:
        result.status = "verification_completed"

    _write_json_atomic(_review_artifact_dir(paths.run_dir) / "run_semantic_summary.json", result.to_summary_dict())
    return result


def deduplicate_and_sort_warnings(warnings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    cleaned: list[dict[str, Any]] = []
    for item in warnings:
        norm = _normalize_warning(
            item,
            page_number=item.get("page_number"),
            correction_attempted=bool(item.get("correction_attempted", False)),
            correction_succeeded=bool(item.get("correction_succeeded", False)),
            resolved=bool(item.get("resolved", False)),
        )
        dedupe_key = (
            norm["page_number"],
            norm["severity"],
            norm["category"],
            norm["slot_id"],
            norm["title"].casefold(),
            norm["message"].casefold(),
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        cleaned.append(norm)
    cleaned.sort(
        key=lambda row: (
            _SEVERITY_ORDER.get(str(row.get("severity") or "medium"), 2),
            int(row["page_number"]) if row.get("page_number") is not None else 999999,
            str(row.get("category") or ""),
            str(row.get("title") or ""),
        )
    )
    return cleaned


def load_quality_review_acknowledgement(
    run_dir: Path | None,
    *,
    expected_status: str | None = None,
    expected_critical_count: int | None = None,
    expected_warning_ids: Sequence[str] | None = None,
    expected_job_id: str | None = None,
) -> dict[str, Any] | None:
    if run_dir is None:
        return None
    ack_path = Path(run_dir).expanduser().resolve() / QUALITY_ACK_FILENAME
    if not ack_path.is_file():
        return None
    try:
        payload = json.loads(ack_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != QUALITY_VERIFICATION_SCHEMA_VERSION:
        return None
    if expected_status is not None and str(expected_status or "").strip():
        if str(payload.get("semantic_review_status") or "").strip() != str(expected_status).strip():
            return None
    if expected_critical_count is not None:
        try:
            recorded_crit = int(payload.get("critical_unresolved_count", -1))
        except (TypeError, ValueError):
            return None
        if recorded_crit != int(expected_critical_count):
            return None
    if expected_warning_ids is not None:
        expected_sorted = sorted(str(w) for w in expected_warning_ids if str(w or "").strip())
        raw_ids = payload.get("warning_ids")
        if not isinstance(raw_ids, list):
            return None
        recorded_sorted = sorted(str(w) for w in raw_ids if str(w or "").strip())
        if recorded_sorted != expected_sorted:
            return None
    if expected_job_id is not None and str(expected_job_id or "").strip():
        recorded_job_id = str(payload.get("job_id") or "").strip()
        if recorded_job_id and recorded_job_id != str(expected_job_id).strip():
            return None
    return payload


def save_quality_review_acknowledgement(
    run_dir: Path,
    *,
    job_id: str,
    runtime_mode: str,
    semantic_review_status: str,
    critical_unresolved_count: int,
    warning_ids: Sequence[str],
    reviewer_note: str = "",
) -> dict[str, Any]:
    resolved_dir = Path(run_dir).expanduser().resolve()
    payload = {
        "schema_version": QUALITY_VERIFICATION_SCHEMA_VERSION,
        "acknowledged_at": _utc_now(),
        "job_id": str(job_id or "").strip(),
        "runtime_mode": str(runtime_mode or "").strip(),
        "semantic_review_status": str(semantic_review_status or "").strip(),
        "critical_unresolved_count": int(critical_unresolved_count or 0),
        "warning_ids": [str(item) for item in warning_ids if str(item or "").strip()],
        "reviewer_note": str(reviewer_note or "").strip()[:500],
    }
    _write_json_atomic(resolved_dir / QUALITY_ACK_FILENAME, payload)
    return payload


def build_quality_verification_payload(
    *,
    translation_protocol: str,
    run_status: str,
    has_partial_docx: bool,
    structural_validation_performed: bool,
    peripheral_audit_status: str,
    peripheral_audit_error: str | None,
    peripheral_omissions: Sequence[Mapping[str, Any]] = (),
    completeness_signals_by_page: Mapping[int, Sequence[str]] | None = None,
    review_queue_count: int = 0,
    semantic_policy: str = DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    semantic_review_result: SemanticReviewRunResult | None = None,
    legacy_semantic_review_status: str = "not_run",
    run_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble the unified user-visible quality verification contract for run_summary.json and UI."""
    warnings: list[dict[str, Any]] = []
    normalized_run_status = str(run_status or "").strip().lower()
    if semantic_review_result is not None:
        warnings.extend(list(semantic_review_result.warnings))
    elif semantic_review_result is None and run_dir is not None and translation_protocol == "gemini_structural_v1":
        saved_summary = _review_artifact_dir(Path(run_dir)) / "run_semantic_summary.json"
        if saved_summary.is_file():
            try:
                loaded = json.loads(saved_summary.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("warnings"), list):
                    warnings.extend(loaded["warnings"])
            except (OSError, json.JSONDecodeError):
                pass

    for omission in peripheral_omissions:
        pnum = omission.get("page_number")
        zone = str(omission.get("zone") or "peripheral").strip()
        excerpt = str(omission.get("source_excerpt") or omission.get("excerpt") or "").strip()
        warnings.append(
            _normalize_warning(
                {
                    "severity": "high",
                    "category": "peripheral_omission",
                    "title": f"Peripheral {zone} text omitted",
                    "message": f"Source {zone} element may have been omitted from the translated page.",
                    "source_excerpt": excerpt,
                    "action_needed": "Verify stamps, marginal notes, headers, and footers on this page in Word.",
                },
                page_number=int(pnum) if pnum else None,
            )
        )

    for pnum, signals in sorted((completeness_signals_by_page or {}).items()):
        sig_list = [str(s) for s in signals if str(s or "").strip()]
        if not sig_list:
            continue
        # If semantic review completed without unresolved findings for this page, treat as resolved advisory.
        page_status_clean = bool(
            semantic_review_result is not None
            and (semantic_review_result.pages.get(int(pnum), {}) or {}).get("status")
            in {"verification_completed", "verification_completed_with_corrections"}
        )
        if not page_status_clean:
            warnings.append(
                _normalize_warning(
                    {
                        "severity": "high",
                        "category": "completeness_signal",
                        "title": "Legal completeness heuristic flagged page",
                        "message": f"Deterministic completeness signals detected: {', '.join(sig_list)}.",
                        "action_needed": "Check negations, deadlines, dispositive clauses, and numbered items on this page.",
                    },
                    page_number=int(pnum),
                )
            )

    if peripheral_audit_status == "audit_error":
        warnings.append(
            _normalize_warning(
                {
                    "severity": "high",
                    "category": "verification_error",
                    "title": "Peripheral omission audit errored",
                    "message": str(peripheral_audit_error or "Could not verify peripheral headers/stamps/notes."),
                    "action_needed": "Check stamps, headers, and footers manually against the source PDF.",
                },
                page_number=None,
            )
        )

    if normalized_run_status != "completed":
        warnings.append(
            _normalize_warning(
                {
                    "severity": "critical",
                    "category": "recovery_only_partial",
                    "title": "Incomplete run — partial recovery output only",
                    "message": (
                        "Translation did not complete all selected pages; partial outputs are for recovery only and are blocked from delivery."
                        if has_partial_docx
                        else f"Translation ended with status '{run_status}' and cannot be treated as delivery-ready."
                    ),
                    "action_needed": "Resume or complete all pages before saving or staging for Gmail delivery.",
                },
                page_number=None,
            )
        )

    deduped_warnings = deduplicate_and_sort_warnings(warnings)
    critical_unresolved = sum(1 for w in deduped_warnings if w["severity"] == "critical" and not w.get("resolved"))
    high_unresolved = sum(1 for w in deduped_warnings if w["severity"] == "high" and not w.get("resolved"))
    corrections_applied = int(semantic_review_result.corrections_applied_count) if semantic_review_result is not None else 0
    pages_verified = int(semantic_review_result.pages_verified) if semantic_review_result is not None else 0
    pages_corrected = int(semantic_review_result.pages_corrected) if semantic_review_result is not None else 0
    pages_escalated = int(semantic_review_result.pages_escalated) if semantic_review_result is not None else 0
    pages_incomplete = int(semantic_review_result.pages_incomplete) if semantic_review_result is not None else 0
    pages_failed = int(semantic_review_result.pages_failed) if semantic_review_result is not None else 0

    if translation_protocol == "gemini_structural_v1":
        if normalized_run_status != "completed":
            semantic_status = "recovery_only_partial"
        elif semantic_policy == "fast_structural_only":
            semantic_status = "verification_intentionally_skipped"
        elif semantic_review_result is not None:
            semantic_status = semantic_review_result.status
        else:
            semantic_status = "verification_incomplete"
    else:
        semantic_status = legacy_semantic_review_status

    critical_block = bool(
        normalized_run_status != "completed"
        or semantic_status in {"verification_failed", "verification_incomplete", "recovery_only_partial"}
        or critical_unresolved > 0
    )
    manual_review_required = bool(
        critical_block
        or high_unresolved > 0
        or int(review_queue_count or 0) > 0
        or peripheral_audit_status in {"omissions_found", "audit_error"}
        or semantic_status in {"manual_review_required", "failed", "skipped_page_limit", "verification_failed", "verification_incomplete", "recovery_only_partial"}
    )

    expected_warn_ids = [
        str(w.get("warning_id") or "")
        for w in deduped_warnings
        if isinstance(w, Mapping) and str(w.get("warning_id") or "").strip()
    ]
    ack = load_quality_review_acknowledgement(
        run_dir,
        expected_status=semantic_status,
        expected_critical_count=critical_unresolved,
        expected_warning_ids=expected_warn_ids,
    )
    manual_approval_recorded = bool(
        ack is not None and normalized_run_status == "completed"
    )
    delivery_ready = bool(
        normalized_run_status == "completed"
        and (not critical_block or manual_approval_recorded)
    )

    if semantic_status == "verification_completed":
        summary_note = (
            f"Independent Gemini semantic verification ({semantic_policy}) passed across {pages_verified} page(s)."
        )
    elif semantic_status == "verification_completed_with_corrections":
        summary_note = (
            f"Independent Gemini semantic verification ({semantic_policy}) applied and verified {corrections_applied} "
            f"targeted correction(s) across {pages_corrected} page(s)."
        )
    elif semantic_status == "manual_review_required":
        summary_note = (
            f"Manual review required: {critical_unresolved} critical and {high_unresolved} high semantic/quality warning(s) remain."
        )
    elif semantic_status == "verification_failed":
        summary_note = (
            "Independent semantic verification failed; manual review and explicit approval are required before delivery."
        )
    elif semantic_status == "verification_incomplete":
        summary_note = (
            "Independent semantic verification is incomplete (insufficient OCR/image grounding or interruption); manual review required."
        )
    elif semantic_status == "verification_intentionally_skipped":
        summary_note = (
            "Fast structural-only mode was selected: no independent semantic verification ran."
        )
    elif semantic_status == "recovery_only_partial":
        summary_note = (
            "Incomplete run: partial output is for recovery only and cannot be used for final delivery."
        )
    elif semantic_status == "performed":
        summary_note = "Three-stage ordinary Arabic semantic review completed."
    elif semantic_status == "skipped_page_limit":
        summary_note = "Three-stage semantic review skipped because selected pages exceed the 12-page limit; manual review required."
    else:
        summary_note = f"Translation quality verification status: {semantic_status}."

    return {
        "schema_version": QUALITY_VERIFICATION_SCHEMA_VERSION,
        "translation_protocol": translation_protocol,
        "semantic_review_policy": str(semantic_policy),
        "semantic_review_model": (
            semantic_review_result.model if semantic_review_result is not None else GEMINI_SEMANTIC_REVIEW_MODEL
        ),
        "semantic_review_status": semantic_status,
        "structural_validation_performed": bool(structural_validation_performed),
        "peripheral_audit_status": peripheral_audit_status,
        "peripheral_audit_error": peripheral_audit_error or None,
        "pages_verified": pages_verified,
        "pages_corrected": pages_corrected,
        "pages_escalated": pages_escalated,
        "pages_incomplete": pages_incomplete,
        "pages_failed": pages_failed,
        "corrections_applied_count": corrections_applied,
        "warnings_count": len(deduped_warnings),
        "critical_unresolved_count": critical_unresolved,
        "high_unresolved_count": high_unresolved,
        "manual_review_required": manual_review_required,
        "critical_delivery_block": critical_block,
        "manual_approval_required": bool(critical_block and normalized_run_status == "completed"),
        "manual_approval_recorded": manual_approval_recorded,
        "manual_approval": ack if manual_approval_recorded else None,
        "delivery_ready": delivery_ready,
        "warnings": deduped_warnings,
        "summary_note": summary_note,
    }


__all__ = [
    "CANONICAL_VERIFICATION_STATUSES",
    "QUALITY_ACK_FILENAME",
    "QUALITY_VERIFICATION_SCHEMA_VERSION",
    "SEMANTIC_REVIEW_DIRNAME",
    "SEMANTIC_REVIEW_SCHEMA_VERSION",
    "FinalVerificationResponse",
    "SemanticComparisonResponse",
    "SemanticFindingModel",
    "SemanticReviewRunResult",
    "SemanticSlotPatchModel",
    "SourceInventoryResponse",
    "apply_structural_slot_patches",
    "assess_page_semantic_risk",
    "build_quality_verification_payload",
    "deduplicate_and_sort_warnings",
    "extract_structural_slots",
    "load_quality_review_acknowledgement",
    "run_gemini_structural_semantic_review",
    "save_quality_review_acknowledgement",
]
