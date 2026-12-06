"""Strict Pydantic structural IR, Gemini JSON schema, prompts, and validators for gemini_structural_v1."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
import json
import math
import re
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .arabic_pre_tokenize import extract_locked_tokens
from .docx_writer import sanitize_bidi_controls, unwrap_internal_placeholders
from .output_normalize import normalize_output_text_with_stats
from .translation_audit import (
    _CASE_NUMBER_RE,
    find_lettered_sequence_gaps,
    find_missing_exact_identifiers,
    find_missing_legal_articles,
    find_missing_written_dates,
    find_numbered_sequence_gaps,
    is_ocr_portuguese_ordinal_token,
    normalize_audit_text,
    normalize_ocr_portuguese_ordinals,
    ocr_case_number_key,
)
from .translation_fidelity import FIDELITY_GUIDANCE
from .types import TargetLang
from .validators import validate_ar, validate_enfr

STRUCTURAL_PROTOCOL_VERSION = "gemini_structural_v1"
STRUCTURAL_SCHEMA_VERSION = "gemini_structural_v1"
MAX_STRUCTURAL_RESPONSE_BYTES = 3 * 1024 * 1024
_NUMBER_GROUP_RE = re.compile(r"\b\d{2,}(?:[./-]\d+)+\b")

PageArchetype = Literal[
    "citius_notification",
    "despacho",
    "form_record",
    "certificate_letter",
    "general_legal",
]
FontPreference = Literal["times_12", "arial_11_5", "arial_12_5", "calibri_11"]
HeaderStationeryStyle = Literal[
    "none",
    "court_despacho_stationery",
    "police_form_header",
    "simple_stamp",
]
ParagraphItemType = Literal[
    "title",
    "heading_1",
    "heading_2",
    "paragraph",
    "list_bullet",
    "list_number",
    "callout_box",
    "divider_stars",
    "horizontal_rule",
    "barcode_line",
    "signature_block",
]
AlignKind = Literal["left", "center", "right", "justify"]
IndentStyle = Literal["none", "first_line", "left_block", "right_block", "hanging"]
ParagraphBorder = Literal["none", "bottom", "top_bottom", "box"]
ShadingStyle = Literal["none", "light_gray"]
SizeRole = Literal["title", "heading", "body", "small", "footnote"]
RegionKind = Literal["two_col_panel", "metadata_rule_band", "table", "flow_block"]
RegionBorderStyle = Literal[
    "none",
    "top_bottom_only",
    "top_bottom_inside_v",
    "full_grid",
    "outer_box",
    "left_shaded_panel",
]


class StructuralValidationError(ValueError):
    """Content-safe defect code suitable for bounded retry and diagnostics."""

    def __init__(self, code: str, *, retry_kind: str = "formatting", details: Mapping[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.retry_kind = retry_kind
        self.details = dict(details or {})


def _strip_none_fields(raw: Any) -> Any:
    """Drop None values on objects before validation so defaulted fields use clean defaults."""
    if isinstance(raw, Mapping):
        return {k: v for k, v in raw.items() if v is not None}
    return raw


class InlineRun(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(description="Translated run text. Keep leading/trailing spaces needed between runs.")
    bold: bool = Field(default=False)
    italic: bool = Field(default=False)
    underline: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)


class StyledParagraph(BaseModel):
    model_config = ConfigDict(extra="ignore")

    item_type: ParagraphItemType = Field(default="paragraph")
    text: str = Field(
        default="",
        description="REQUIRED translated text string for this paragraph/cell/item. Set to '' ONLY when using mixed-style runs or on divider_stars/horizontal_rule.",
    )
    runs: list[InlineRun] = Field(
        default_factory=list,
        description="Use ONLY when bold/italic/underline switches within the same paragraph.",
    )
    bold: bool = Field(default=False)
    italic: bool = Field(default=False)
    underline: bool = Field(default=False)
    align: AlignKind = Field(default="left")
    indent_style: IndentStyle = Field(default="none")
    first_line_indent_cm: float = Field(default=0.0)
    left_indent_cm: float = Field(default=0.0)
    border: ParagraphBorder = Field(default="none")
    shading: ShadingStyle = Field(default="none")
    size_role: SizeRole = Field(default="body")
    keep_with_next: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)

    @field_validator("first_line_indent_cm")
    @classmethod
    def _clamp_first_line(cls, value: float) -> float:
        return round(max(0.0, min(3.0, float(value))), 2)

    @field_validator("left_indent_cm")
    @classmethod
    def _clamp_left_indent(cls, value: float) -> float:
        return round(max(0.0, min(6.0, float(value))), 2)

    def effective_runs(self) -> list[InlineRun]:
        if self.runs:
            return list(self.runs)
        if self.text:
            return [
                InlineRun(
                    text=self.text,
                    bold=self.bold,
                    italic=self.italic,
                    underline=self.underline,
                )
            ]
        return []

    def plain_text(self) -> str:
        return "".join(run.text for run in self.effective_runs())


class TableCellSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    col_span: int = Field(default=1)
    shading: ShadingStyle = Field(default="none")
    align: AlignKind = Field(default="left")
    paragraphs: list[StyledParagraph] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)

    @field_validator("col_span", mode="before")
    @classmethod
    def _clamp_span(cls, value: Any) -> int:
        return max(1, min(12, int(round(float(value)))))


class TableRowSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cells: list[TableCellSpec] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)


class MetadataBandCellSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    align: Literal["left", "center", "right"] = Field(default="left")
    paragraphs: list[StyledParagraph] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)


class HeaderStationerySpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    present: bool = Field(default=False)
    style: HeaderStationeryStyle = Field(default="none")
    top_left_stamp_lines: list[str] = Field(default_factory=list)
    center_crest_present: bool = Field(default=False)
    center_institution_lines: list[str] = Field(default_factory=list)
    sub_line: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)


class FooterStationerySpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    present: bool = Field(default=False)
    court_contact_lines: list[str] = Field(default_factory=list)
    page_counter_template: str = Field(
        default="",
        description="Localized template using {page} and optional {total}, e.g. 'Page {page} of {total}' or '' if none.",
    )
    legal_note: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)


class MarginsPtSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    left: float = Field(default=54.0)
    right: float = Field(default=54.0)
    top: float = Field(default=54.0)
    bottom: float = Field(default=48.0)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)

    @field_validator("left", "right", "top", "bottom")
    @classmethod
    def _clamp_margin(cls, value: float) -> float:
        return round(max(24.0, min(160.0, float(value))), 1)


class PageRegionSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: RegionKind = Field(description="Visual region kind in top-to-bottom page flow.")
    left_width_pct: int = Field(default=44)
    col_widths_pct: list[int] = Field(default_factory=list)
    border_style: RegionBorderStyle = Field(default="none")
    vertical_divider: bool = Field(default=False)
    header_row: bool = Field(default=False)
    left_items: list[StyledParagraph] = Field(default_factory=list)
    right_items: list[StyledParagraph] = Field(default_factory=list)
    metadata_cells: list[MetadataBandCellSpec] = Field(default_factory=list)
    table_rows: list[TableRowSpec] = Field(default_factory=list)
    flow_items: list[StyledParagraph] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)

    @field_validator("left_width_pct", mode="before")
    @classmethod
    def _clamp_left_pct(cls, value: Any) -> int:
        return max(15, min(85, int(round(float(value)))))

    @field_validator("col_widths_pct", mode="before")
    @classmethod
    def _coerce_col_widths(cls, value: Any) -> list[int]:
        if not isinstance(value, list):
            return []
        return [max(1, int(round(float(v)))) for v in value if v is not None]


class PageStructuralDocument(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: str = Field(default=STRUCTURAL_SCHEMA_VERSION)
    page_archetype: PageArchetype = Field(default="general_legal")
    document_starts_here: bool = Field(
        default=True,
        description="True on page 1 OR when a distinct new document/packet section starts on this page.",
    )
    continuation_from_previous: bool = Field(
        default=False,
        description="True when this page continues running body prose or a form table directly from the previous page of the same document.",
    )
    margins_pt: MarginsPtSpec = Field(default_factory=MarginsPtSpec)
    font_preference: FontPreference = Field(default="times_12")
    header_stationery: HeaderStationerySpec = Field(default_factory=HeaderStationerySpec)
    footer_stationery: FooterStationerySpec = Field(default_factory=FooterStationerySpec)
    regions: list[PageRegionSpec] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none(cls, data: Any) -> Any:
        return _strip_none_fields(data)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _normalize_schema_version(cls, value: Any) -> str:
        _ = value
        return STRUCTURAL_SCHEMA_VERSION


def _inline_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Expand Pydantic $defs/$ref inline and strip keywords Gemini ignores/dislikes."""
    defs = schema.get("$defs") or {}

    def resolve(node: Any) -> Any:
        if isinstance(node, list):
            return [resolve(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref_name = str(node["$ref"]).split("/")[-1]
            target = resolve(deepcopy(defs[ref_name]))
            if "description" in node and isinstance(target, dict) and "description" not in target:
                target["description"] = node["description"]
            return target
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in {"$defs", "default", "title", "const"}:
                continue
            if key == "anyOf" and isinstance(value, list):
                resolved_opts = [resolve(opt) for opt in value]
                types = [opt.get("type") for opt in resolved_opts if isinstance(opt, dict) and isinstance(opt.get("type"), str)]
                if len(types) == len(resolved_opts) and "null" in types:
                    non_null = [opt for opt in resolved_opts if opt.get("type") != "null"]
                    if len(non_null) == 1:
                        merged = dict(non_null[0])
                        merged["type"] = [merged["type"], "null"]
                        return merged
                out[key] = resolved_opts
            else:
                out[key] = resolve(value)
        if out.get("type") == "object" and "properties" in out:
            out["additionalProperties"] = False
            prop_keys = set((out.get("properties") or {}).keys())
            existing_req = list(out.get("required") or [])
            extra_req: list[str] = []
            if {"item_type", "text", "runs", "size_role"} <= prop_keys:
                extra_req = ["text"]
            elif "paragraphs" in prop_keys and "align" in prop_keys:
                extra_req = ["paragraphs"]
            elif prop_keys == {"cells"}:
                extra_req = ["cells"]
            elif {"page_archetype", "document_starts_here", "regions"} <= prop_keys:
                extra_req = ["page_archetype", "document_starts_here", "regions"]
            for req_key in extra_req:
                if req_key not in existing_req:
                    existing_req.append(req_key)
            if existing_req:
                out["required"] = existing_req
        return out

    cleaned = resolve(deepcopy(schema))
    cleaned.pop("$defs", None)
    return cleaned


def gemini_structural_response_format() -> dict[str, Any]:
    """Return Gemini/Interactions-compatible strict inline JSON Schema response_format."""
    return {
        "type": "json_schema",
        "name": STRUCTURAL_PROTOCOL_VERSION,
        "strict": True,
        "schema": _inline_json_schema(PageStructuralDocument.model_json_schema()),
    }


_LANG_STRUCTURAL_GUIDANCE = {
    "EN": (
        "Translate ALL Portuguese legal, institutional, court, ministerial, address-label, and month terms into formal legal English "
        "(British spelling). Do NOT leave Portuguese court/institution names or legal nouns untranslated (e.g. 'Tribunal Judicial' -> "
        "'Judicial Court', 'Juízo Local Criminal' -> 'Local Criminal Court', 'Ministério Público' -> 'Public Prosecutor\\'s Office', "
        "'Notificação por Via Postal Simples' -> 'Notification by Ordinary Post', 'Despacho' -> 'Order' or 'Prosecutor\\'s Order'). "
        "Preserve accented personal names, postal street addresses, case/process codes, article numbers, dates (month names translated to English), "
        "amounts, and identifiers verbatim."
    ),
    "FR": (
        "Translate ALL Portuguese legal, institutional, court, ministerial, and month terms into formal legal French while keeping Portuguese jurisdictional identity intact. "
        "Do NOT leave Portuguese court names, agency titles, or month names untranslated. Preserve personal names, addresses, case numbers, dates, and identifiers verbatim."
    ),
    "AR": (
        "Translate into Modern Standard Arabic while following strict literal wrapping rules: "
        "keep every supplied [[...]] locked token unchanged inside its InlineRun/header/footer string with exact spelling and occurrence counts. "
        "Preserve all digits (0-9), personal names, postal street names, emails, URLs, barcodes, fractional indicators (e.g. [[1/3]]), hyphenated articles (e.g. [[82-A]]), and case/reference numbers inside [[...]] wrappers without alteration. "
        "Do NOT leave unwrapped Latin letters or ASCII digits outside [[...]]. Translate all Portuguese legal terms, court names, headings, months, and table labels into formal legal Arabic. "
        "CRITICAL CONSISTENCY & LAYOUT RULES: "
        "(a) When source sections use Roman/ordinal numerals (I., II., III., IV., V., VI., VII., ...), use consistent Arabic ordinals (أولاً., ثانياً., ثالثاً., رابعاً., خامساً., سادساً., سابعاً., ...) on EVERY page — NEVER mix Arabic ordinals with raw Roman numerals like IV./V./VI. "
        "(b) Keep core Portuguese legal terms identical across all pages (e.g. 'Código de Processo Penal' -> 'قانون الإجراءات الجنائية', 'Código Penal' -> 'قانون العقوبات', 'Ministério Público' -> 'النيابة العامة', 'fls.' -> 'الأوراق'/'الورقة'); accurately distinguish 'arguido' ('المتهم') vs 'suspeito' ('المشتبه فيه'), preserve procedural force of 'promove-se' ('يُلتمس') vs 'determino' ('آمر'/'أقرر'), and keep statutory sub-clause letters consistent across the entire document (either all Latin e.g. 'الفقرة (a)/(c)/(f)' or uniformly Arabic). "
        "(c) Always place a space between Arabic conjunction 'و' and a following Latin/token span ('و [[Name]]'), never gluing them together. "
        "(d) On narrow or bordered identification boxes containing long unbreakable tokens/placeholders (such as '!Interveniente...!'), use align='right' instead of 'justify'. "
        "(e) In header_stationery.center_institution_lines, emit ONLY the Arabic translation of court/agency names (keeping proper locality names like [[Beja]]); do NOT append a parenthesized duplicate of the raw Portuguese institution name. "
        "(f) On OCR/image-backed pages, verify statutory citations against the attached page image and emit exact integer article numbers (e.g. '64.º' -> [[64]], '16.º' -> [[16]], '283.º' -> [[283]], NEVER '.0'), while preserving genuine decimals/measurements/amounts (e.g. [[1,701]], [[2,5]], [[102,00]]) verbatim. "
        "Use 'arial_12_5' or 'arial_11_5' for font_preference and align='right' or align='justify' on running Arabic prose."
    ),
}


def build_structural_system_instructions(lang: TargetLang | str) -> str:
    code = lang.value if isinstance(lang, TargetLang) else str(lang).upper()
    lang_rules = _LANG_STRUCTURAL_GUIDANCE.get(code, _LANG_STRUCTURAL_GUIDANCE["EN"])
    return (
        "You are an expert legal document translator and Word document layout architect.\n"
        "For the assigned source page (provided as an image and/or extracted text + geometry hints), produce ONE faithful, complete translation "
        "captured inside the exact JSON schema so the resulting Word document closely mirrors the original document's visual architecture.\n\n"
        "ARCHITECTURAL MAPPING RULES:\n"
        "1. Translate EVERY readable element visible on the source page once (headers, stamps, metadata bars, left sidebars, marginal notes, main text, boxes, tables, footnotes, footers, bottom reply instructions, signatures, barcodes), from the very first top line of the page through the final signature block below any '*' or '* * *' divider and every bottom footer line. Never drop, summarize, or invent text. Always extract non-counter bottom instructions/disclaimers (e.g. reply-reference notices) into footer_stationery.legal_note and repeating address/phone/email lines into footer_stationery.court_contact_lines. If source_text begins with '[DIGITAL SIGNATURE STAMP (top-left)]:', translate its signer/date text into header_stationery.top_left_stamp_lines (never omit it and do NOT repeat that label). If source_geometry_hints.top_left_vector_signature_detected is true, inspect the top-left corner of the page image closely and transcribe any vector-outlined electronic signature stamp lines into header_stationery.top_left_stamp_lines. If source_text contains '[ANNOTATION / TEXT BOX]:' or '[MARGINAL NOTE]:', translate its complete text into the matching callout/footnote/annotation region or footer_stationery.legal_note (never omit it and do NOT copy the bracketed tag). NEVER transfer or request embedding of source logos, coats of arms, crests, or graphic emblems — always set center_crest_present=false and translate only readable agency/institution text lines.\n"
        "2. Recognize Portuguese legal archetypes and choose matching Word layout structures:\n"
        "   - 'citius_notification': Two-column notification/letter headers & Legal Aid sidebars -> put 2-column bands in regions of kind='two_col_panel' (left_items + right_items, accurate left_width_pct, border_style='left_shaded_panel' if shaded panel, vertical_divider=true if separated). Full-width horizontal divider bars go as horizontal_rule or border='top_bottom'. Put page-bottom court notes/instructions in footer_stationery.legal_note and page counter in footer_stationery.page_counter_template='Page {page}' (or translated equivalent using literal {page}/{total}, NEVER wrap {page} or counter digits in [[...]]).\n"
        "   - 'despacho': Repeating top text stationery (agency title, top-left electronic signature stamp; always center_crest_present=false with no logo/crest images) goes in header_stationery (NOT repeated inside flow body!). Repeating bottom address goes in footer_stationery.court_contact_lines, any page-bottom legal notice/instruction goes in footer_stationery.legal_note, and page counter goes in footer_stationery.page_counter_template='Page {page} of {total}' (or translated equivalent with {page}/{total}). The full-width 1x3 (or 1x2) case/proceeding/reference band directly under header goes in kind='metadata_rule_band' with border_style='top_bottom_only' or 'top_bottom_inside_v'. Main narrative prose uses item_type='paragraph', align='justify', indent_style='first_line', first_line_indent_cm=1.25. Numbered/bulleted items use list_number/list_bullet with indent_style='hanging'. Section dividers like '* * *' use item_type='divider_stars'. Use font_preference='times_12' for EN/FR.\n"
        "   - 'form_record': Structured police/agency records -> bordered tables use kind='table' with border_style='full_grid' (or 'none' when source rows are borderless), accurate col_widths_pct, row cells with bold labels + values. Section headers with underlines/rules use heading_1/heading_2 with border='bottom'. Top agency text masthead belongs in header_stationery ONLY on page 1 of the form (always center_crest_present=false; never transfer logos or emblems), and continuation running top headers (e.g. 'NPP/NUIPC... | Polícia...') must go in header_stationery (NOT inside regions!). Put page footer notes in footer_stationery.legal_note and counter using literal {page}/{total} in footer_stationery.page_counter_template.\n"
        "3. Multi-document PDFs & page seams: set document_starts_here=true ONLY on page 1 OR when a brand-new legal document begins on this page (e.g. a Dispatch starts after a 2-page Citius Notification). Set continuation_from_previous=true when continuing running prose/form from the previous page; ALWAYS include every opening split-sentence continuation line at the top of the page AND never stop early at a '*' / '* * *' divider (translate all following paragraphs and closing signature blocks), while omitting duplicate body metadata_rule_band headers, duplicate top running 'Processo:/Referência:' mini-headers (never put repeated case/reference headers into top_left_stamp_lines or body flow_items), or duplicate top running page headers from regions. If 'adjacent_page_seam_context' is provided in source_geometry_hints, use it ONLY as read-only grammar/gender/terminology/numbering context for split sentences across page boundaries — NEVER copy or duplicate adjacent-page lines into this page.\n"
        "4. KEEP JSON COMPACT & COMPLETE: every StyledParagraph MUST populate `text` (set `text: \"\"` ONLY when using `runs` for mid-paragraph style changes or on `divider_stars`/`horizontal_rule`), populate ALL visible regions (`metadata_rule_band`, `two_col_panel`, `table`, `flow_block`), and omit only unused false boolean flags and empty `runs: []` arrays. NEVER return empty `regions: []` on a page that has visible body paragraphs, tables, or signatures alongside `footer_stationery`.\n\n"
        + lang_rules
        + "\n\n"
        + FIDELITY_GUIDANCE
    )


def build_structural_page_prompt(
    *,
    lang: TargetLang,
    page_number: int,
    total_pages: int,
    source_text: str,
    geometry_hints: Mapping[str, Any],
    context_text: str | None = None,
    glossary_prompt: str | None = None,
    prompt_addendum: str | None = None,
    seam_context: Mapping[str, Any] | None = None,
) -> str:
    hints_payload = dict(geometry_hints)
    if seam_context:
        cleaned_seam = {k: v for k, v in seam_context.items() if v}
        if cleaned_seam:
            hints_payload["adjacent_page_seam_context"] = cleaned_seam
    payload: dict[str, Any] = {
        "target_lang": lang.value,
        "page_number": page_number,
        "total_pages": total_pages,
        "source_geometry_hints": hints_payload,
    }
    if context_text and context_text.strip():
        payload["user_context_not_to_copy_verbatim_into_source"] = context_text.strip()
    lines = [
        f"TARGET LANGUAGE: {lang.value} | PAGE {page_number} OF {total_pages}",
        "Return ONLY JSON conforming strictly to the PageStructuralDocument schema.",
        "If an attached source page image is present, use it as primary visual authority for columns, tables, rules, borders, shaded sidebars, bold/italic styling, indents, and any text missing from extracted OCR/text.",
        "<<<SOURCE GEOMETRY HINTS JSON>>>",
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        "<<<END GEOMETRY HINTS>>>",
        "<<<BEGIN EXTRACTED SOURCE TEXT AID>>>",
        source_text,
        "<<<END EXTRACTED SOURCE TEXT AID>>>",
    ]
    if glossary_prompt and glossary_prompt.strip():
        lines.append(glossary_prompt.strip())
    if prompt_addendum and prompt_addendum.strip():
        lines.append(prompt_addendum.strip())
    return "\n".join(lines)


def build_structural_retry_prompt(
    *,
    original_prompt: str,
    defect_code: str,
    defect_reason: str,
    lang: TargetLang,
    expected_ar_tokens: Sequence[str] = (),
    source_is_ocr: bool = False,
) -> str:
    hints = [
        original_prompt,
        "",
        f"<<<VALIDATION REPAIR REQUIRED: {defect_code}>>>",
        f"Previous response failed validation: {defect_reason}",
        "Re-emit the complete PageStructuralDocument JSON for this page, fixing the defect above without dropping any text.",
    ]
    if defect_code in {"pt_language_leak"} and lang != TargetLang.AR:
        hints.append(
            "CRITICAL: Translate ALL remaining Portuguese legal, court, institutional, and month terms into the target language."
        )
    elif defect_code in {"ar_token_violation", "ar_latin_or_digits_outside_tokens"} and lang == TargetLang.AR:
        tokens = [t for t in expected_ar_tokens if t]
        hints.append(
            "CRITICAL ARABIC RULE: Every Latin word, acronym, name, address, barcode, and number must remain inside [[...]] tokens, "
            "all required tokens must appear intact, and ZERO Latin letters or digits may appear outside [[...]]."
        )
        if source_is_ocr:
            hints.append(
                "Because this page uses OCR alongside the attached high-detail page image, verify every name, case number, reference, date, address, and barcode directly against the attached page image and wrap each intact inside [[...]]."
            )
        elif tokens:
            hints.append("Required tokens to preserve: " + " | ".join(f"[[{t}]]" for t in tokens[:60]))
    elif defect_code == "empty_structural_body":
        hints.append(
            "CRITICAL JSON REPAIR: Your previous JSON included StyledParagraph objects missing non-empty `text`/`runs`, "
            "or omitted body regions! Re-emit ALL regions (`metadata_rule_band`, `two_col_panel`, `table`, `flow_block`) "
            "with non-empty translated `text` (or `runs`) in EVERY content item, metadata cell, table cell, list item, "
            "heading, and signature."
        )
    elif defect_code in {
        "incomplete_source_coverage",
        "incomplete_source_identifiers",
        "incomplete_visual_page_coverage",
    }:
        hints.append(
            "CRITICAL COMPLETENESS RULE: Include ALL body paragraphs, numbered items, table rows, headings, "
            "EVERY section before and after every '*' / '***' / '* * *' divider (including notification orders, "
            "circular/prescription notices, and closing signature blocks), addresses, and all missing legal "
            "articles/identifiers listed above. Preserve exact date, postal-code, email, case-number, barcode, "
            "and legal article punctuation/formatting inside [[...]] (for AR) and place them in visible header, "
            "region, or footer fields."
        )
    elif defect_code.startswith("missing_peripheral_"):
        hints.append(
            "CRITICAL PERIPHERAL COMPLETENESS RULE: Do NOT omit source headers, bottom-of-page administrative instructions "
            "(such as reply-reference notes -> footer_stationery.legal_note), court contact lines "
            "(-> footer_stationery.court_contact_lines), footnotes, marginal notes, annotations/text boxes, or "
            "top-left digital signature stamps (-> header_stationery.top_left_stamp_lines). Set footer_stationery.present=true "
            "and translate EVERY non-counter peripheral line reported in the defect reason."
        )
    return "\n".join(hints)


def _strip_code_fence(raw: str) -> str:
    text = str(raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return text


def _apply_leaf_text_transform(doc: PageStructuralDocument, transform) -> PageStructuralDocument:
    """Apply a deterministic normalization transform to every visible text string in the IR."""
    def clean_list(items: list[str]) -> list[str]:
        return [res for item in items if (res := transform(item).strip())]

    doc.header_stationery.top_left_stamp_lines = clean_list(doc.header_stationery.top_left_stamp_lines)
    doc.header_stationery.center_institution_lines = clean_list(doc.header_stationery.center_institution_lines)
    doc.header_stationery.sub_line = transform(doc.header_stationery.sub_line).strip()

    doc.footer_stationery.court_contact_lines = clean_list(doc.footer_stationery.court_contact_lines)
    doc.footer_stationery.legal_note = transform(doc.footer_stationery.legal_note).strip()
    # Keep {page}/{total} placeholders intact in template
    tpl = sanitize_bidi_controls(doc.footer_stationery.page_counter_template).strip()
    doc.footer_stationery.page_counter_template = tpl

    def norm_paras(paras: list[StyledParagraph]) -> list[StyledParagraph]:
        kept: list[StyledParagraph] = []
        for para in paras:
            if para.item_type in {"horizontal_rule", "divider_stars"}:
                kept.append(para)
                continue
            if para.runs:
                new_runs: list[InlineRun] = []
                for run in para.runs:
                    cleaned = transform(run.text, preserve_edge_ws=True)
                    if cleaned:
                        run.text = cleaned
                        new_runs.append(run)
                para.runs = new_runs
                if new_runs:
                    para.text = ""
                    kept.append(para)
                elif para.text:
                    cleaned_text = transform(para.text, preserve_edge_ws=True)
                    if cleaned_text:
                        para.text = cleaned_text
                        kept.append(para)
            elif para.text:
                cleaned_text = transform(para.text, preserve_edge_ws=True)
                if cleaned_text:
                    para.text = cleaned_text
                    kept.append(para)
        return kept

    cleaned_regions: list[PageRegionSpec] = []
    for region in doc.regions:
        if region.kind == "two_col_panel":
            region.left_items = norm_paras(region.left_items)
            region.right_items = norm_paras(region.right_items)
            if region.left_items or region.right_items:
                cleaned_regions.append(region)
        elif region.kind == "metadata_rule_band":
            for cell in region.metadata_cells:
                cell.paragraphs = norm_paras(cell.paragraphs)
            region.metadata_cells = [c for c in region.metadata_cells if c.paragraphs]
            if region.metadata_cells:
                cleaned_regions.append(region)
        elif region.kind == "table":
            new_rows: list[TableRowSpec] = []
            for row in region.table_rows:
                for cell in row.cells:
                    cell.paragraphs = norm_paras(cell.paragraphs)
                if row.cells and any(c.paragraphs for c in row.cells):
                    new_rows.append(row)
            region.table_rows = new_rows
            if region.table_rows:
                cleaned_regions.append(region)
        else:
            region.flow_items = norm_paras(region.flow_items)
            if region.flow_items:
                cleaned_regions.append(region)
    doc.regions = cleaned_regions
    return doc


def flatten_structural_text(doc: PageStructuralDocument, *, unwrap_tokens: bool = False) -> str:
    """Extract readable non-empty lines from the structural page for validation & plain TXT export."""
    lines: list[str] = []

    def add_line(text: str) -> None:
        val = unwrap_internal_placeholders(text) if unwrap_tokens else text
        val = " ".join(val.splitlines()).strip()
        if val:
            lines.append(val)

    def add_paras(paras: Sequence[StyledParagraph]) -> None:
        for para in paras:
            if para.item_type == "divider_stars":
                lines.append("* * *")
            elif para.item_type == "horizontal_rule":
                continue
            else:
                add_line(para.plain_text())

    if doc.header_stationery.present:
        for line in doc.header_stationery.top_left_stamp_lines:
            add_line(line)
        for line in doc.header_stationery.center_institution_lines:
            add_line(line)
        if doc.header_stationery.sub_line:
            add_line(doc.header_stationery.sub_line)

    for region in doc.regions:
        if region.kind == "two_col_panel":
            add_paras(region.left_items)
            add_paras(region.right_items)
        elif region.kind == "metadata_rule_band":
            parts = []
            for cell in region.metadata_cells:
                cell_text = " | ".join(p.plain_text().strip() for p in cell.paragraphs if p.plain_text().strip())
                if cell_text:
                    parts.append(cell_text)
            if parts:
                add_line(" | ".join(parts))
        elif region.kind == "table":
            for row in region.table_rows:
                row_parts = []
                for cell in row.cells:
                    cell_text = " ".join(p.plain_text().strip() for p in cell.paragraphs if p.plain_text().strip())
                    row_parts.append(cell_text)
                if any(row_parts):
                    add_line(" | ".join(p for p in row_parts if p))
        else:
            add_paras(region.flow_items)

    if doc.footer_stationery.present:
        for line in doc.footer_stationery.court_contact_lines:
            add_line(line)
        if doc.footer_stationery.legal_note:
            add_line(doc.footer_stationery.legal_note)

    return "\n".join(lines)


def flatten_structural_body_text(doc: PageStructuralDocument, *, unwrap_tokens: bool = True) -> str:
    """Extract readable body region lines (excluding stationery headers/footers and decorative dividers)."""
    lines: list[str] = []

    def add_line(text: str) -> None:
        val = unwrap_internal_placeholders(text) if unwrap_tokens else text
        val = " ".join(val.splitlines()).strip()
        if val:
            lines.append(val)

    def add_paras(paras: Sequence[StyledParagraph]) -> None:
        for para in paras:
            if para.item_type in {"divider_stars", "horizontal_rule"}:
                continue
            add_line(para.plain_text())

    for region in doc.regions:
        if region.kind == "two_col_panel":
            add_paras(region.left_items)
            add_paras(region.right_items)
        elif region.kind == "metadata_rule_band":
            parts = []
            for cell in region.metadata_cells:
                cell_text = " | ".join(p.plain_text().strip() for p in cell.paragraphs if p.plain_text().strip())
                if cell_text:
                    parts.append(cell_text)
            if parts:
                add_line(" | ".join(parts))
        elif region.kind == "table":
            for row in region.table_rows:
                row_parts = []
                for cell in row.cells:
                    cell_text = " ".join(p.plain_text().strip() for p in cell.paragraphs if p.plain_text().strip())
                    row_parts.append(cell_text)
                if any(row_parts):
                    add_line(" | ".join(p for p in row_parts if p))
        else:
            add_paras(region.flow_items)

    return "\n".join(lines)


def _extract_significant_literals(text: str) -> list[str]:
    norm = normalize_audit_text(text)
    if not norm:
        return []
    tokens: list[str] = []
    for pat in (
        r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b",
        r"\b\d{1,6}/\d{2}\.\d[A-Za-z0-9]{2,}\b",
        r"\b(?:\d{2}-\d{2}-\d{4}|\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})\b",
        r"\b\d{4}-\d{3}\b",
        r"\b\d{4,}\b",
    ):
        for m in re.findall(pat, norm):
            if m not in tokens:
                tokens.append(m)
    return tokens


def audit_page_peripheral_coverage(
    doc: PageStructuralDocument,
    peripheral_items: Sequence[Any],
    *,
    inherited_header: HeaderStationerySpec | None = None,
    inherited_footer: FooterStationerySpec | None = None,
    allow_inherited_recurring: bool = False,
) -> list[dict[str, Any]]:
    """Verify every expected non-counter peripheral source item is represented in the structural document."""
    if not peripheral_items:
        return []

    by_zone: dict[str, list[tuple[str, bool]]] = {}
    for raw in peripheral_items:
        if isinstance(raw, Mapping):
            zone = str(raw.get("zone") or "").strip()
            text = str(raw.get("text") or "").strip()
            recurring = bool(raw.get("recurring_candidate", False))
        else:
            zone = str(getattr(raw, "zone", "") or "").strip()
            text = str(getattr(raw, "text", "") or "").strip()
            recurring = bool(getattr(raw, "recurring_candidate", False))
        if zone and text:
            by_zone.setdefault(zone, []).append((text, recurring))

    if not by_zone:
        return []

    target_full = normalize_audit_text(flatten_structural_text(doc, unwrap_tokens=True))
    target_lower = target_full.lower()
    if inherited_header and getattr(inherited_header, "present", False):
        inh_hdr_text = normalize_audit_text(
            " ".join(
                list(getattr(inherited_header, "top_left_stamp_lines", []) or [])
                + list(getattr(inherited_header, "center_institution_lines", []) or [])
                + ([getattr(inherited_header, "sub_line", "")] if getattr(inherited_header, "sub_line", "") else [])
            )
        )
    else:
        inh_hdr_text = ""
    if inherited_footer and getattr(inherited_footer, "present", False):
        inh_ftr_text = normalize_audit_text(
            " ".join(
                list(getattr(inherited_footer, "court_contact_lines", []) or [])
                + ([getattr(inherited_footer, "legal_note", "")] if getattr(inherited_footer, "legal_note", "") else [])
            )
        )
    else:
        inh_ftr_text = ""

    non_lead_paras: list[StyledParagraph] = []
    trailing_note_paras: list[StyledParagraph] = []
    callout_present = False
    for r_idx, region in enumerate(doc.regions):
        paras: list[StyledParagraph] = []
        if region.kind == "flow_block":
            paras = list(region.flow_items)
        elif region.kind == "two_col_panel":
            paras = list(region.left_items) + list(region.right_items)
        elif region.kind == "metadata_rule_band":
            paras = [p for c in region.metadata_cells for p in c.paragraphs]
        elif region.kind == "table":
            paras = [p for r in region.table_rows for c in r.cells for p in c.paragraphs]
        for p in paras:
            if not (r_idx == 0 and region.kind == "two_col_panel"):
                non_lead_paras.append(p)
                if p.border != "none" or p.shading != "none" or p.size_role in {"footnote", "small"}:
                    callout_present = True
            if r_idx == len(doc.regions) - 1:
                trailing_note_paras.append(p)

    legal_note_text = normalize_audit_text(doc.footer_stationery.legal_note)
    legal_note_chars = len("".join(legal_note_text.split()))
    contact_lines = [normalize_audit_text(ln) for ln in (doc.footer_stationery.court_contact_lines or []) if normalize_audit_text(ln)]
    stamp_lines = [normalize_audit_text(ln) for ln in (doc.header_stationery.top_left_stamp_lines or []) if normalize_audit_text(ln)]
    omissions: list[dict[str, Any]] = []

    def _literals_missing(zone_entries: list[tuple[str, bool]], haystack: str, haystack_lower: str) -> list[str]:
        missing: list[str] = []
        for src_text, _ in zone_entries:
            for lit in _extract_significant_literals(src_text):
                if "@" in lit:
                    if lit.lower() not in haystack_lower and lit not in missing:
                        missing.append(lit)
                elif lit not in haystack and lit not in missing:
                    missing.append(lit)
        return missing

    if "footer_note" in by_zone:
        has_footer_note = doc.footer_stationery.present and legal_note_chars >= 8
        has_trailing_footnote_para = any(
            p.size_role in {"footnote", "small"} and len("".join(normalize_audit_text(p.plain_text()).split())) >= 8
            for p in trailing_note_paras[-3:]
        )
        missing_lits = _literals_missing(by_zone["footer_note"], target_full, target_lower)
        if (not has_footer_note and not has_trailing_footnote_para) or missing_lits:
            omissions.append(
                {
                    "zone": "footer_note",
                    "expected_count": len(by_zone["footer_note"]),
                    "missing_literals": missing_lits,
                    "reason": "Meaningful bottom footer instruction/note was omitted from footer_stationery.legal_note",
                }
            )

    if "footer_contact" in by_zone:
        all_rec = all(rec for _, rec in by_zone["footer_contact"])
        inh_contacts = [normalize_audit_text(ln) for ln in (getattr(inherited_footer, "court_contact_lines", []) or []) if normalize_audit_text(ln)]
        effective_contacts = contact_lines or (inh_contacts if (allow_inherited_recurring and all_rec and inh_ftr_text) else [])
        haystack = f"{target_full} {inh_ftr_text}".strip() if (allow_inherited_recurring and all_rec) else target_full
        missing_lits = _literals_missing(by_zone["footer_contact"], haystack, haystack.lower())
        if not effective_contacts or missing_lits:
            omissions.append(
                {
                    "zone": "footer_contact",
                    "expected_count": len(by_zone["footer_contact"]),
                    "missing_literals": missing_lits,
                    "reason": "Footer contact/address metadata was omitted",
                }
            )

    if "signature_stamp" in by_zone:
        missing_lits = _literals_missing(by_zone["signature_stamp"], target_full, target_lower)
        has_stamp = bool(stamp_lines) or (not missing_lits and any(
            len(tok) >= 4 and tok.lower() in target_lower
            for src_text, _ in by_zone["signature_stamp"]
            for tok in re.findall(r"[A-Za-zÀ-ÿ]{4,}", src_text)
        ))
        if not has_stamp or missing_lits:
            omissions.append(
                {
                    "zone": "signature_stamp",
                    "expected_count": len(by_zone["signature_stamp"]),
                    "missing_literals": missing_lits,
                    "reason": "Digital signature appearance stamp text was omitted",
                }
            )

    if "footnote" in by_zone:
        has_footnote = (doc.footer_stationery.present and legal_note_chars >= 6) or any(
            p.size_role == "footnote" and len("".join(normalize_audit_text(p.plain_text()).split())) >= 6
            for p in non_lead_paras
        )
        missing_lits = _literals_missing(by_zone["footnote"], target_full, target_lower)
        if not has_footnote or missing_lits:
            omissions.append(
                {
                    "zone": "footnote",
                    "expected_count": len(by_zone["footnote"]),
                    "missing_literals": missing_lits,
                    "reason": "Source footnote was omitted",
                }
            )

    for special_zone in ("annotation", "margin"):
        if special_zone in by_zone:
            missing_lits = _literals_missing(by_zone[special_zone], target_full, target_lower)
            has_container = callout_present or (doc.footer_stationery.present and legal_note_chars >= 6) or bool(stamp_lines)
            if missing_lits or not has_container:
                omissions.append(
                    {
                        "zone": special_zone,
                        "expected_count": len(by_zone[special_zone]),
                        "missing_literals": missing_lits,
                        "reason": f"Source {special_zone} content was omitted",
                    }
                )

    if "header" in by_zone:
        all_rec = all(rec for _, rec in by_zone["header"])
        has_header_content = bool(doc.header_stationery.center_institution_lines) or bool(doc.regions)
        can_inherit = allow_inherited_recurring and doc.continuation_from_previous and all_rec and bool(inh_hdr_text)
        haystack = f"{target_full} {inh_hdr_text}".strip() if can_inherit else target_full
        missing_lits = _literals_missing(by_zone["header"], haystack, haystack.lower())
        if (not has_header_content and not can_inherit) or missing_lits:
            omissions.append(
                {
                    "zone": "header",
                    "expected_count": len(by_zone["header"]),
                    "missing_literals": missing_lits,
                    "reason": "Meaningful top header text/identifiers were omitted",
                }
            )

    return omissions


_OCR_SLASH_CONFUSION_CHARS = frozenset({"1", "l", "I", "|"})
_OCR_ZERO_CONFUSION_RE = re.compile(r"(?<=\d)[Oo]+|(?<=\d[hH])[Oo]+|[Oo]+(?=\d)")
_OCR_ORDINAL_MARKER_TOKENS = frozenset({"art.0", "arts.0", "n.0", "n.o", "art.o", "arts.o"})


def _is_ocr_token_satisfied_in_target(
    token: str,
    normalized_target: str,
    *,
    source_is_ocr: bool,
    normalized_source: str = "",
) -> bool:
    """Check whether an expected AR locked token (or exact visual OCR repair) appears in output."""
    tok_norm = normalize_audit_text(token)
    if not tok_norm:
        return True
    if tok_norm in normalized_target:
        return True
    tok_trimmed = tok_norm.rstrip(".,;:")
    if not tok_trimmed:
        return True
    if tok_trimmed in normalized_target:
        return True
    slash_collapsed = re.sub(r"\s*/\s*", "/", tok_trimmed)
    if slash_collapsed in normalized_target:
        return True
    if not source_is_ocr:
        return False

    if tok_trimmed.lower() in _OCR_ORDINAL_MARKER_TOKENS:
        return True

    if re.fullmatch(r"\d{1,4}\.0", tok_trimmed):
        if is_ocr_portuguese_ordinal_token(tok_trimmed, normalized_source):
            return bool(re.search(rf"(?<!\d){re.escape(tok_trimmed[:-2])}(?!\d)", normalized_target))
        return False

    if (
        re.fullmatch(r"\d{2,3}0", tok_trimmed)
        and normalized_source
        and re.search(
            rf"\barts?\.?\s*[º°0o]?\s*(?:[\w,.\s]{{0,20}})?{re.escape(tok_trimmed)}\b",
            normalized_source,
            re.IGNORECASE,
        )
    ):
        return bool(re.search(rf"(?<!\d){re.escape(tok_trimmed[:-1])}(?!\d)", normalized_target))

    src_case_key = ocr_case_number_key(tok_trimmed)
    if src_case_key is not None:
        if any(ocr_case_number_key(m) == src_case_key for m in _CASE_NUMBER_RE.findall(normalized_target)):
            return True

    bases = [tok_trimmed]
    if any(ch.isdigit() for ch in tok_trimmed):
        o_repaired = _OCR_ZERO_CONFUSION_RE.sub(lambda m: "0" * len(m.group(0)), tok_trimmed)
        if o_repaired != tok_trimmed:
            if o_repaired in normalized_target:
                return True
            bases.append(o_repaired)

    for base in bases:
        for idx in range(1, len(base) - 1):
            if base[idx] in _OCR_SLASH_CONFUSION_CHARS and base[idx - 1].isdigit() and base[idx + 1].isdigit():
                repaired = f"{base[:idx]}/{base[idx + 1:]}"
                if repaired in normalized_target:
                    return True
    return False


def parse_and_validate_structural_page(
    raw_output: str,
    *,
    lang: TargetLang,
    source_text: str = "",
    expected_ar_tokens: Sequence[str] = (),
    visual_ink_row_ratio: float | None = None,
    expected_peripheral_items: Sequence[Any] = (),
    source_is_ocr: bool = False,
) -> tuple[PageStructuralDocument, str, dict[str, Any]]:
    """Parse Gemini structural JSON, normalize leaf strings, and validate fidelity & token locks."""
    if not isinstance(raw_output, str) or len(raw_output.encode("utf-8", errors="replace")) > MAX_STRUCTURAL_RESPONSE_BYTES:
        raise StructuralValidationError("invalid_structural_size", retry_kind="formatting")

    cleaned_json = _strip_code_fence(raw_output)
    try:
        raw_obj = json.loads(cleaned_json)
    except (ValueError, TypeError, RecursionError) as exc:
        raise StructuralValidationError("invalid_structural_json", retry_kind="formatting") from exc

    try:
        doc = PageStructuralDocument.model_validate(raw_obj)
    except ValidationError as exc:
        summary = "; ".join(
            f"{'.'.join(str(x) for x in err.get('loc', ()))}:{err.get('type', 'error')}"
            for err in exc.errors()[:5]
        )
        raise StructuralValidationError(
            "invalid_structural_schema",
            retry_kind="formatting",
            details={"error_count": len(exc.errors()), "error_summary": summary},
        ) from exc

    norm_stats: dict[str, int] = {"autofix_count": 0}
    expected_tokens_list = [tok for tok in expected_ar_tokens if tok]

    def transform_text(value: str, *, preserve_edge_ws: bool = False) -> str:
        if not value:
            return ""
        if preserve_edge_ws:
            normalized_val = value.replace("\r\n", "\n").replace("\r", "\n")
            if not normalized_val.strip():
                return "\n" * normalized_val.count("\n") if "\n" in normalized_val else " "
            lead_ws = normalized_val[: len(normalized_val) - len(normalized_val.lstrip(" \t\n"))]
            trail_ws = normalized_val[len(normalized_val.rstrip(" \t\n")) :]
            core = normalized_val.strip(" \t\n")
            norm_text, count = normalize_output_text_with_stats(
                core,
                lang=lang,
                strip_trailing_spaces=False,
                expected_ar_tokens=expected_tokens_list if (lang == TargetLang.AR and not source_is_ocr) else None,
            )
            norm_stats["autofix_count"] += int(count or 0)
            return f"{lead_ws}{norm_text}{trail_ws}"
        if not value.strip():
            return ""
        norm_text, count = normalize_output_text_with_stats(
            value,
            lang=lang,
            strip_trailing_spaces=True,
            expected_ar_tokens=expected_tokens_list if (lang == TargetLang.AR and not source_is_ocr) else None,
        )
        norm_stats["autofix_count"] += int(count or 0)
        return norm_text

    doc = _apply_leaf_text_transform(doc, transform_text)
    if doc.footer_stationery.legal_note or doc.footer_stationery.court_contact_lines:
        doc.footer_stationery.present = True
    if (
        doc.header_stationery.top_left_stamp_lines
        or doc.header_stationery.center_institution_lines
        or doc.header_stationery.sub_line
    ):
        doc.header_stationery.present = True
    flat_text = flatten_structural_text(doc, unwrap_tokens=False)
    unwrapped_flat = flatten_structural_text(doc, unwrap_tokens=True)

    if not unwrapped_flat.strip():
        raise StructuralValidationError("empty_structural_output", retry_kind="completeness")

    body_only = flatten_structural_body_text(doc, unwrap_tokens=True)
    if not any(ch.isalnum() for ch in body_only):
        raise StructuralValidationError(
            "empty_structural_body",
            retry_kind="completeness",
            details={"reason": "No body prose, headings, or table content extracted from page regions"},
        )

    # Deterministic content completeness guard against silent drops when extracted source is substantial.
    src_compact = "".join(source_text.split())
    out_compact = "".join(unwrapped_flat.split())
    min_ratio = 0.55 if len(src_compact) >= 300 else 0.18
    min_chars = max(30, int(min_ratio * len(src_compact)))
    if len(src_compact) >= 120 and len(out_compact) < min_chars:
        missing_exact = find_missing_exact_identifiers(source_text, unwrapped_flat)
        missing_articles = find_missing_legal_articles(source_text, unwrapped_flat)
        reason_parts = [
            f"output_chars={len(out_compact)} < min_required={min_chars} (source_chars={len(src_compact)})"
        ]
        if missing_articles:
            reason_parts.append("missing_articles=" + ",".join(missing_articles[:12]))
        if missing_exact:
            missing_vals: list[str] = []
            for vals in missing_exact.values():
                for val in vals:
                    if val not in missing_vals:
                        missing_vals.append(val)
                    if len(missing_vals) >= 8:
                        break
                if len(missing_vals) >= 8:
                    break
            if missing_vals:
                reason_parts.append("missing_ids=" + ",".join(missing_vals))
        raise StructuralValidationError(
            "incomplete_source_coverage",
            retry_kind="completeness",
            details={
                "source_chars": len(src_compact),
                "output_chars": len(out_compact),
                "min_required_chars": min_chars,
                "reason": "; ".join(reason_parts),
            },
        )

    body_compact_len = len("".join(body_only.split()))
    if (
        visual_ink_row_ratio is not None
        and visual_ink_row_ratio >= 0.25
        and body_compact_len < 260
        and (not source_text.strip() or source_is_ocr or len(src_compact) < 260)
    ):
        raise StructuralValidationError(
            "incomplete_visual_page_coverage",
            retry_kind="completeness",
            details={
                "visual_ink_row_ratio": round(float(visual_ink_row_ratio), 3),
                "body_chars": body_compact_len,
                "source_chars": len(src_compact),
                "source_is_ocr": bool(source_is_ocr),
            },
        )

    effective_source_text = normalize_ocr_portuguese_ordinals(source_text) if source_is_ocr else source_text
    normalized_source = normalize_audit_text(effective_source_text) if effective_source_text.strip() else ""
    normalized_target = normalize_audit_text(unwrapped_flat)
    src_ids = Counter(_NUMBER_GROUP_RE.findall(effective_source_text))
    if sum(src_ids.values()) >= 2:
        if source_is_ocr:
            missing_groups = [
                key
                for key in src_ids
                if not _is_ocr_token_satisfied_in_target(
                    key,
                    normalized_target,
                    source_is_ocr=True,
                    normalized_source=normalized_source,
                )
            ]
        else:
            missing_groups = [key for key in src_ids if normalize_audit_text(key) not in normalized_target]
        matched = len(src_ids) - len(missing_groups)
        required_matched = (
            math.ceil(len(src_ids) * 0.75)
            if (not source_is_ocr and len(src_ids) >= 3)
            else ((len(src_ids) + 1) // 2)
        )
        if matched < required_matched:
            raise StructuralValidationError(
                "incomplete_source_identifiers",
                retry_kind="completeness",
                details={
                    "source_id_count": len(src_ids),
                    "matched_id_count": matched,
                    "missing_number_groups": missing_groups[:12],
                    "reason": (
                        f"Missing numeric identifier groups ({matched}/{len(src_ids)} matched): "
                        + ", ".join(missing_groups[:10])
                    ),
                },
            )

    if effective_source_text.strip():
        missing_exact = find_missing_exact_identifiers(
            effective_source_text,
            unwrapped_flat,
            source_is_ocr=source_is_ocr,
        )
        if missing_exact:
            missing_vals: list[str] = []
            for vals in missing_exact.values():
                for val in vals:
                    if val not in missing_vals:
                        missing_vals.append(val)
                    if len(missing_vals) >= 12:
                        break
                if len(missing_vals) >= 12:
                    break
            cats_str = ", ".join(sorted(missing_exact.keys()))
            raise StructuralValidationError(
                "incomplete_source_identifiers",
                retry_kind="completeness",
                details={
                    "missing_categories": sorted(missing_exact.keys()),
                    "missing_total": sum(len(vals) for vals in missing_exact.values()),
                    "missing_values": missing_vals,
                    "reason": f"Missing exact source identifiers ({cats_str}): {', '.join(missing_vals[:10])}",
                },
            )
        missing_articles = find_missing_legal_articles(
            effective_source_text,
            unwrapped_flat,
            source_is_ocr=source_is_ocr,
        )
        if missing_articles:
            raise StructuralValidationError(
                "incomplete_source_identifiers",
                retry_kind="completeness",
                details={
                    "missing_legal_articles": missing_articles,
                    "reason": f"Missing cited legal article numbers: {', '.join(missing_articles[:12])}",
                },
            )
        missing_written_dates = find_missing_written_dates(effective_source_text, unwrapped_flat)
        if missing_written_dates:
            raise StructuralValidationError(
                "incomplete_source_identifiers",
                retry_kind="completeness",
                details={
                    "missing_written_dates": missing_written_dates,
                    "reason": f"Missing written source dates: {', '.join(missing_written_dates[:6])}",
                },
            )

    out_lines = unwrapped_flat.splitlines()
    seq_gaps = find_numbered_sequence_gaps(out_lines)
    if seq_gaps:
        raise StructuralValidationError(
            "numbered_sequence_gap",
            retry_kind="completeness",
            details={"sequence_gaps": seq_gaps},
        )
    letter_gaps = find_lettered_sequence_gaps(out_lines)
    if letter_gaps:
        raise StructuralValidationError(
            "numbered_sequence_gap",
            retry_kind="completeness",
            details={"lettered_sequence_gaps": letter_gaps},
        )

    if expected_peripheral_items:
        peripheral_omissions = audit_page_peripheral_coverage(doc, expected_peripheral_items)
        if peripheral_omissions:
            first = peripheral_omissions[0]
            first_zone = str(first.get("zone") or "footer_note")
            raise StructuralValidationError(
                f"missing_peripheral_{first_zone}",
                retry_kind="completeness",
                details={
                    "zone": first_zone,
                    "omissions": peripheral_omissions,
                    "reason": "; ".join(str(item.get("reason") or "") for item in peripheral_omissions),
                },
            )

    if lang in (TargetLang.EN, TargetLang.FR):
        res = validate_enfr(flat_text, lang=lang)
        if not res.ok:
            code = "pt_language_leak" if "Portuguese" in str(res.reason or "") else "invalid_enfr_output"
            raise StructuralValidationError(code, retry_kind="language", details=res.details or {})
    elif lang == TargetLang.AR:
        res = validate_ar(flat_text, expected_tokens=None)
        if not res.ok:
            code = (
                "ar_latin_or_digits_outside_tokens"
                if res.kind == "latin_or_digits_outside_wrapped_tokens"
                else "ar_token_violation"
            )
            raise StructuralValidationError(
                code,
                retry_kind="ar_tokens",
                details={"reason": res.reason or "", "kind": res.kind or "", **(res.details or {})},
            )
        if not source_is_ocr:
            normalized_source = normalize_audit_text(source_text) if source_text.strip() else ""
            missing_high_signal = [
                tok
                for tok in expected_tokens_list
                if len(tok) >= 4
                and (any(ch.isdigit() for ch in tok) or "@" in tok or "/" in tok)
                and " " not in tok
                and not _is_ocr_token_satisfied_in_target(
                    tok,
                    normalized_target,
                    source_is_ocr=source_is_ocr,
                    normalized_source=normalized_source,
                )
            ]
            if missing_high_signal:
                raise StructuralValidationError(
                    "ar_token_violation",
                    retry_kind="ar_tokens",
                    details={
                        "reason": f"missing_high_signal_ar_identifiers: {', '.join(missing_high_signal[:10])}",
                        "missing_count": len(missing_high_signal),
                        "missing_tokens": missing_high_signal[:12],
                    },
                )
    else:
        res = validate_enfr(flat_text, lang=None)
        if not res.ok:
            raise StructuralValidationError("invalid_output", retry_kind="formatting", details=res.details or {})

    return doc, flat_text, {
        "autofix_applied_count": norm_stats["autofix_count"],
        "region_count": len(doc.regions),
        "archetype": doc.page_archetype,
        "output_chars": len(unwrapped_flat),
    }
