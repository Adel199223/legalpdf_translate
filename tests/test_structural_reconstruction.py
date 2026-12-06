"""Comprehensive offline tests for gemini_structural_v1 extraction, schema, OOXML assembly, and workflow."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile
import xml.etree.ElementTree as ET

import fitz
from PIL import Image, ImageDraw
import pytest

from legalpdf_translate import gemini_decisions
from legalpdf_translate import workflow as workflow_module
from legalpdf_translate.accounting_policy import gemini_accounting_policy
from legalpdf_translate.gemini_client import GeminiInteractionsClient
from legalpdf_translate.gemini_structural_schema import (
    PageStructuralDocument,
    StructuralValidationError,
    gemini_structural_response_format,
    parse_and_validate_structural_page,
)
from legalpdf_translate.openai_client import ApiCallResult
from legalpdf_translate.source_structural_evidence import extract_source_structural_evidence
from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx
from legalpdf_translate.types import ImageMode, OcrMode, ReasoningEffort, RunConfig, TargetLang
from legalpdf_translate.workflow import TranslationWorkflow

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _qn(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


def _make_crest_png_bytes() -> bytes:
    img = Image.new("RGB", (90, 72), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((10, 8, 80, 64), outline="black", width=3)
    draw.ellipse((25, 18, 65, 54), fill=(30, 60, 120), outline="black", width=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _create_synthetic_despacho_pdf(path: Path) -> None:
    doc = fitz.open()
    p1 = doc.new_page(width=595.3, height=841.9)
    p1.insert_image(fitz.Rect(267, 28, 328, 76), stream=_make_crest_png_bytes())
    p1.insert_text((195, 95), "MINISTERIO PUBLICO", fontsize=11)
    # 1x3 metadata rule band lines
    p1.draw_line((68, 125), (527, 125), width=1.0)
    p1.draw_line((68, 165), (527, 165), width=1.0)
    p1.insert_text((74, 148), "Processo: 123/25.0T9BJA", fontsize=10)
    p1.insert_text((240, 148), "Inquerito", fontsize=10)
    p1.insert_text((415, 148), "Ref: 998877", fontsize=10)
    # First-line indented multi-line paragraph block
    p1.insert_text((104, 210), "Os presentes autos tiveram inicio com participacao formal elaborada", fontsize=12)
    p1.insert_text((68, 226), "pela autoridade policial competente junto do tribunal de Beja em", fontsize=12)
    p1.insert_text((68, 242), "12 de janeiro de 2025 relativamente aos factos descritos no auto.", fontsize=12)

    p2 = doc.new_page(width=595.3, height=841.9)
    p2.insert_text((68, 120), "Em face do exposto, determina-se a notificacao do arguido para comparecer.", fontsize=12)
    doc.save(path)
    doc.close()


def _create_synthetic_vector_citius_pdf(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page(width=595.4, height=841.7)
    # Two horizontal full-width band dividers & two-column outline glyph proxies (zero embedded text)
    page.draw_line((30, 270), (230, 270), width=0.8)
    page.draw_line((258, 270), (560, 270), width=0.8)
    page.draw_line((30, 440), (230, 440), width=0.8)
    page.draw_line((258, 440), (560, 440), width=0.8)
    for idx in range(30):
        y = 120 + idx * 14
        page.draw_rect(fitz.Rect(35, y, 180, y + 8), color=(0, 0, 0), width=0.5)
        page.draw_rect(fitz.Rect(265, y, 520, y + 8), color=(0, 0, 0), width=0.5)
    doc.save(path)
    doc.close()


def _sample_citius_page_json(*, document_starts_here: bool = True, footer_counter: str = "Page {page} of {total}") -> dict:
    return {
        "schema_version": "gemini_structural_v1",
        "page_archetype": "citius_notification",
        "document_starts_here": document_starts_here,
        "continuation_from_previous": False,
        "margins_pt": {"left": 45.0, "right": 45.0, "top": 40.0, "bottom": 44.0},
        "font_preference": "arial_11_5",
        "header_stationery": {
            "present": False,
            "style": "none",
            "top_left_stamp_lines": [],
            "center_crest_present": False,
            "center_institution_lines": [],
            "sub_line": "",
        },
        "footer_stationery": {
            "present": True,
            "court_contact_lines": ["Indicate this reference on reply | Beja Local Criminal Court"],
            "page_counter_template": footer_counter,
            "legal_note": "During judicial holidays deadlines follow statutory rules.",
        },
        "regions": [
            {
                "kind": "two_col_panel",
                "left_width_pct": 42,
                "col_widths_pct": [],
                "border_style": "none",
                "vertical_divider": True,
                "header_row": False,
                "left_items": [
                    {
                        "item_type": "heading_2",
                        "align": "left",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "small",
                        "keep_with_next": True,
                        "runs": [{"text": "Beja Judicial Court", "bold": True, "italic": False, "underline": False}],
                    },
                    {
                        "item_type": "paragraph",
                        "align": "left",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "small",
                        "keep_with_next": False,
                        "runs": [{"text": "Rua Example 12, 7800-001 Beja", "bold": False, "italic": False, "underline": False}],
                    },
                ],
                "right_items": [
                    {
                        "item_type": "title",
                        "align": "left",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "heading",
                        "keep_with_next": True,
                        "runs": [{"text": "Notification by Ordinary Post", "bold": True, "italic": False, "underline": False}],
                    },
                    {
                        "item_type": "paragraph",
                        "align": "left",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "body",
                        "keep_with_next": False,
                        "runs": [
                            {"text": "Case No.: ", "bold": True, "italic": False, "underline": False},
                            {"text": "123/25.0T9BJA", "bold": False, "italic": False, "underline": False},
                        ],
                    },
                ],
                "metadata_cells": [],
                "table_rows": [],
                "flow_items": [],
            },
            {
                "kind": "flow_block",
                "left_width_pct": 50,
                "col_widths_pct": [],
                "border_style": "none",
                "vertical_divider": False,
                "header_row": False,
                "left_items": [],
                "right_items": [],
                "metadata_cells": [],
                "table_rows": [],
                "flow_items": [
                    {
                        "item_type": "horizontal_rule",
                        "align": "center",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "bottom",
                        "shading": "none",
                        "size_role": "small",
                        "keep_with_next": False,
                        "runs": [],
                    }
                ],
            },
            {
                "kind": "two_col_panel",
                "left_width_pct": 38,
                "col_widths_pct": [],
                "border_style": "left_shaded_panel",
                "vertical_divider": True,
                "header_row": False,
                "left_items": [
                    {
                        "item_type": "paragraph",
                        "align": "left",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "small",
                        "keep_with_next": False,
                        "runs": [{"text": "Legal Aid Contact Details", "bold": True, "italic": True, "underline": False}],
                    }
                ],
                "right_items": [
                    {
                        "item_type": "callout_box",
                        "align": "justify",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "box",
                        "shading": "light_gray",
                        "size_role": "body",
                        "keep_with_next": False,
                        "runs": [
                            {"text": "Notice: ", "bold": True, "italic": False, "underline": False},
                            {"text": "You are hereby notified to appear before Beja Court.", "bold": False, "italic": False, "underline": False},
                        ],
                    }
                ],
                "metadata_cells": [],
                "table_rows": [],
                "flow_items": [],
            },
        ],
    }


def _sample_despacho_page_json(*, starts_here: bool = True, continuation: bool = False) -> dict:
    return {
        "schema_version": "gemini_structural_v1",
        "page_archetype": "despacho",
        "document_starts_here": starts_here,
        "continuation_from_previous": continuation,
        "margins_pt": {"left": 68.0, "right": 68.0, "top": 108.0, "bottom": 52.0},
        "font_preference": "times_12",
        "header_stationery": {
            "present": True,
            "style": "court_despacho_stationery",
            "top_left_stamp_lines": ["Electronically signed", "Ref. 998877"],
            "center_crest_present": True,
            "center_institution_lines": ["Public Prosecutor's Office", "District of Beja"],
            "sub_line": "Department of Investigation and Penal Action",
        },
        "footer_stationery": {
            "present": True,
            "court_contact_lines": ["Largo Example, No. 1, 7800-001 Beja"],
            "page_counter_template": "Page {page} of {total}",
            "legal_note": "",
        },
        "regions": [
            {
                "kind": "metadata_rule_band",
                "left_width_pct": 50,
                "col_widths_pct": [28, 44, 28],
                "border_style": "top_bottom_inside_v",
                "vertical_divider": False,
                "header_row": False,
                "left_items": [],
                "right_items": [],
                "metadata_cells": [
                    {
                        "align": "left",
                        "paragraphs": [
                            {
                                "item_type": "paragraph",
                                "align": "left",
                                "indent_style": "none",
                                "first_line_indent_cm": 0.0,
                                "left_indent_cm": 0.0,
                                "border": "none",
                                "shading": "none",
                                "size_role": "small",
                                "keep_with_next": False,
                                "runs": [
                                    {"text": "Case No.: ", "bold": True, "italic": False, "underline": False},
                                    {"text": "123/25.0T9BJA", "bold": False, "italic": False, "underline": False},
                                ],
                            }
                        ],
                    },
                    {
                        "align": "center",
                        "paragraphs": [
                            {
                                "item_type": "paragraph",
                                "align": "center",
                                "indent_style": "none",
                                "first_line_indent_cm": 0.0,
                                "left_indent_cm": 0.0,
                                "border": "none",
                                "shading": "none",
                                "size_role": "small",
                                "keep_with_next": False,
                                "runs": [{"text": "Inquiry Proceedings", "bold": True, "italic": False, "underline": False}],
                            }
                        ],
                    },
                    {
                        "align": "right",
                        "paragraphs": [
                            {
                                "item_type": "paragraph",
                                "align": "right",
                                "indent_style": "none",
                                "first_line_indent_cm": 0.0,
                                "left_indent_cm": 0.0,
                                "border": "none",
                                "shading": "none",
                                "size_role": "small",
                                "keep_with_next": False,
                                "runs": [{"text": "Ref: 998877", "bold": False, "italic": False, "underline": False}],
                            }
                        ],
                    },
                ],
                "table_rows": [],
                "flow_items": [],
            },
            {
                "kind": "flow_block",
                "left_width_pct": 50,
                "col_widths_pct": [],
                "border_style": "none",
                "vertical_divider": False,
                "header_row": False,
                "left_items": [],
                "right_items": [],
                "metadata_cells": [],
                "table_rows": [],
                "flow_items": [
                    {
                        "item_type": "heading_1",
                        "align": "left",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "heading",
                        "keep_with_next": True,
                        "runs": [{"text": "I. Preliminary Order", "bold": True, "italic": False, "underline": False}],
                    },
                    {
                        "item_type": "paragraph",
                        "align": "justify",
                        "indent_style": "first_line",
                        "first_line_indent_cm": 1.25,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "body",
                        "keep_with_next": False,
                        "runs": [
                            {
                                "text": "These proceedings originated from an official report submitted by the police authority on 12 January 2025.",
                                "bold": False,
                                "italic": False,
                                "underline": False,
                            }
                        ],
                    },
                    {
                        "item_type": "list_number",
                        "align": "justify",
                        "indent_style": "hanging",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 1.2,
                        "border": "none",
                        "shading": "none",
                        "size_role": "body",
                        "keep_with_next": False,
                        "runs": [{"text": "1. Notify the defendant for questioning pursuant to Article 58.", "bold": False, "italic": False, "underline": False}],
                    },
                    {
                        "item_type": "divider_stars",
                        "align": "center",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "none",
                        "shading": "none",
                        "size_role": "body",
                        "keep_with_next": False,
                        "runs": [],
                    },
                ],
            },
        ],
    }


def _sample_arabic_form_page_json() -> dict:
    return {
        "schema_version": "gemini_structural_v1",
        "page_archetype": "form_record",
        "document_starts_here": True,
        "continuation_from_previous": False,
        "margins_pt": {"left": 45.0, "right": 45.0, "top": 42.0, "bottom": 48.0},
        "font_preference": "arial_12_5",
        "header_stationery": {
            "present": True,
            "style": "police_form_header",
            "top_left_stamp_lines": [],
            "center_crest_present": False,
            "center_institution_lines": ["الشرطة القضائية - وحدة التحقيق"],
            "sub_line": "محضر استماع لشاهد",
        },
        "footer_stationery": {
            "present": True,
            "court_contact_lines": ["المرجع: [[NUIPC-4455/25]]"],
            "page_counter_template": "الصفحة {page} من {total}",
            "legal_note": "",
        },
        "regions": [
            {
                "kind": "flow_block",
                "left_width_pct": 50,
                "col_widths_pct": [],
                "border_style": "none",
                "vertical_divider": False,
                "header_row": False,
                "left_items": [],
                "right_items": [],
                "metadata_cells": [],
                "table_rows": [],
                "flow_items": [
                    {
                        "item_type": "heading_1",
                        "align": "right",
                        "indent_style": "none",
                        "first_line_indent_cm": 0.0,
                        "left_indent_cm": 0.0,
                        "border": "bottom",
                        "shading": "none",
                        "size_role": "heading",
                        "keep_with_next": True,
                        "runs": [{"text": "البيانات التعريفية", "bold": True, "italic": False, "underline": False}],
                    }
                ],
            },
            {
                "kind": "table",
                "left_width_pct": 50,
                "col_widths_pct": [26, 74],
                "border_style": "full_grid",
                "vertical_divider": False,
                "header_row": True,
                "left_items": [],
                "right_items": [],
                "metadata_cells": [],
                "table_rows": [
                    {
                        "cells": [
                            {
                                "col_span": 1,
                                "shading": "none",
                                "align": "right",
                                "paragraphs": [
                                    {
                                        "item_type": "paragraph",
                                        "align": "right",
                                        "indent_style": "none",
                                        "first_line_indent_cm": 0.0,
                                        "left_indent_cm": 0.0,
                                        "border": "none",
                                        "shading": "none",
                                        "size_role": "body",
                                        "keep_with_next": False,
                                        "runs": [{"text": "الحقل", "bold": True, "italic": False, "underline": False}],
                                    }
                                ],
                            },
                            {
                                "col_span": 1,
                                "shading": "none",
                                "align": "right",
                                "paragraphs": [
                                    {
                                        "item_type": "paragraph",
                                        "align": "right",
                                        "indent_style": "none",
                                        "first_line_indent_cm": 0.0,
                                        "left_indent_cm": 0.0,
                                        "border": "none",
                                        "shading": "none",
                                        "size_role": "body",
                                        "keep_with_next": False,
                                        "runs": [{"text": "القيمة", "bold": True, "italic": False, "underline": False}],
                                    }
                                ],
                            },
                        ]
                    },
                    {
                        "cells": [
                            {
                                "col_span": 1,
                                "shading": "none",
                                "align": "right",
                                "paragraphs": [
                                    {
                                        "item_type": "paragraph",
                                        "align": "right",
                                        "indent_style": "none",
                                        "first_line_indent_cm": 0.0,
                                        "left_indent_cm": 0.0,
                                        "border": "none",
                                        "shading": "none",
                                        "size_role": "body",
                                        "keep_with_next": False,
                                        "runs": [{"text": "الاسم الكامل", "bold": True, "italic": False, "underline": False}],
                                    }
                                ],
                            },
                            {
                                "col_span": 1,
                                "shading": "none",
                                "align": "right",
                                "paragraphs": [
                                    {
                                        "item_type": "paragraph",
                                        "align": "right",
                                        "indent_style": "none",
                                        "first_line_indent_cm": 0.0,
                                        "left_indent_cm": 0.0,
                                        "border": "none",
                                        "shading": "none",
                                        "size_role": "body",
                                        "keep_with_next": False,
                                        "runs": [
                                            {"text": "[[João Silva]] رقم [[123/25]]", "bold": False, "italic": False, "underline": False}
                                        ],
                                    }
                                ],
                            },
                        ]
                    },
                ],
                "flow_items": [],
            },
        ],
    }


def test_gemini_structural_json_schema_is_inline_and_strict() -> None:
    from legalpdf_translate.gemini_structural_schema import build_structural_retry_prompt
    fmt = gemini_structural_response_format()
    assert fmt["type"] == "json_schema"
    assert fmt["strict"] is True
    raw = json.dumps(fmt["schema"])
    assert "$defs" not in raw
    assert "$ref" not in raw
    assert "regions" in fmt["schema"]["properties"]
    assert set(fmt["schema"]["required"]) >= {"page_archetype", "document_starts_here", "regions"}
    region_props = fmt["schema"]["properties"]["regions"]["items"]["properties"]
    flow_item = region_props["flow_items"]["items"]
    meta_cell = region_props["metadata_cells"]["items"]
    meta_para = meta_cell["properties"]["paragraphs"]["items"]
    table_row = region_props["table_rows"]["items"]
    table_para = table_row["properties"]["cells"]["items"]["properties"]["paragraphs"]["items"]
    assert "text" in flow_item["required"]
    assert "text" in meta_para["required"]
    assert "text" in table_para["required"]
    assert "paragraphs" in meta_cell["required"]
    assert "cells" in table_row["required"]
    flow_keys = list(flow_item["properties"].keys())
    assert flow_keys.index("item_type") < flow_keys.index("text")
    empty_retry = build_structural_retry_prompt(
        original_prompt="PROMPT",
        defect_code="empty_structural_body",
        defect_reason="No body prose extracted",
        lang=TargetLang.AR,
    )
    assert "CRITICAL JSON REPAIR:" in empty_retry
    assert "non-empty translated" in empty_retry


def test_source_structural_evidence_handles_vector_outlined_and_crest_pdfs(tmp_path: Path) -> None:
    vector_pdf = tmp_path / "citius_vector.pdf"
    despacho_pdf = tmp_path / "despacho.pdf"
    _create_synthetic_vector_citius_pdf(vector_pdf)
    _create_synthetic_despacho_pdf(despacho_pdf)

    vec_ev = extract_source_structural_evidence(vector_pdf, 0)
    assert vec_ev.vector_outlined_text_likely is True
    assert vec_ev.two_column_bands_detected is True
    assert vec_ev.suggested_archetype == "citius_notification"

    desp_ev = extract_source_structural_evidence(despacho_pdf, 0)
    assert desp_ev.has_top_center_crest is True
    assert desp_ev.crest_asset is not None
    assert desp_ev.metadata_band_detected is True
    assert desp_ev.first_line_indent_pt is not None
    assert desp_ev.suggested_archetype == "despacho"


def test_parse_structural_page_en_and_ar_validation_and_space_preservation() -> None:
    raw_en = json.dumps(_sample_despacho_page_json())
    doc, flat, meta = parse_and_validate_structural_page(raw_en, lang=TargetLang.EN)
    assert meta["archetype"] == "despacho"
    assert "Case No.: 123/25.0T9BJA" in flat
    assert doc.regions[1].flow_items[1].first_line_indent_cm == 1.25

    leaking = _sample_despacho_page_json()
    leaking["regions"][1]["flow_items"][1]["runs"][0]["text"] = "Tribunal Judicial de Beja decidiu em 12 de janeiro de 2025."
    with pytest.raises(StructuralValidationError) as exc_info:
        parse_and_validate_structural_page(json.dumps(leaking), lang=TargetLang.EN)
    assert exc_info.value.code == "pt_language_leak"

    raw_ar = json.dumps(_sample_arabic_form_page_json(), ensure_ascii=False)
    doc_ar, flat_ar, _ = parse_and_validate_structural_page(
        raw_ar,
        lang=TargetLang.AR,
        expected_ar_tokens=["NUIPC-4455/25", "João Silva", "123/25"],
    )
    assert "\u2066[[João Silva]]\u2069" in flat_ar

    # Expected simple tokens get autofixed cleanly, while unwrapped foreign Latin words still fail validation.
    raw_ar_fixable = raw_ar.replace("[[123/25]]", "123/25")
    _, flat_fixed, meta_ar = parse_and_validate_structural_page(
        raw_ar_fixable,
        lang=TargetLang.AR,
        expected_ar_tokens=["NUIPC-4455/25", "João Silva", "123/25"],
    )
    assert meta_ar["autofix_applied_count"] >= 1
    assert "\u2066[[123/25]]\u2069" in flat_fixed

    raw_ar_bad = raw_ar.replace("الاسم الكامل", "Tribunal de Beja")
    with pytest.raises(StructuralValidationError) as exc_ar:
        parse_and_validate_structural_page(
            raw_ar_bad,
            lang=TargetLang.AR,
            expected_ar_tokens=["NUIPC-4455/25", "João Silva", "123/25"],
        )
    assert exc_ar.value.code == "ar_latin_or_digits_outside_tokens"


def test_assemble_structural_docx_multidoc_en_and_rtl_ar_form(tmp_path: Path) -> None:
    despacho_pdf = tmp_path / "despacho.pdf"
    _create_synthetic_despacho_pdf(despacho_pdf)
    desp_ev = extract_source_structural_evidence(despacho_pdf, 0)

    citius_doc = PageStructuralDocument.model_validate(_sample_citius_page_json(document_starts_here=True))
    desp_doc_1 = PageStructuralDocument.model_validate(_sample_despacho_page_json(starts_here=True, continuation=False))
    desp_doc_2 = PageStructuralDocument.model_validate(_sample_despacho_page_json(starts_here=False, continuation=True))

    out_en = tmp_path / "combined_en.docx"
    stats: dict[str, int] = {}
    assemble_structural_docx(
        [
            StructuralPageBundle(1, citius_doc),
            StructuralPageBundle(2, desp_doc_1, crest_asset=desp_ev.crest_asset),
            StructuralPageBundle(3, desp_doc_2, crest_asset=desp_ev.crest_asset),
        ],
        out_en,
        lang=TargetLang.EN,
        page_breaks=True,
        stats=stats,
    )
    assert out_en.is_file()
    assert stats["section_count"] == 2

    with ZipFile(out_en) as z:
        names = z.namelist()
        assert not any(n.startswith("word/media/") for n in names)
        assert "word/header2.xml" in names
        assert "word/footer1.xml" in names and "word/footer2.xml" in names
        root = ET.fromstring(z.read("word/document.xml"))
        sects = list(root.iter(_qn("sectPr")))
        assert len(sects) == 2
        tbl_borders = [{c.tag.split("}")[-1]: c.get(_qn("val")) for c in bdr} for bdr in root.iter(_qn("tblBorders"))]
        assert any(b.get("top") == "single" and b.get("bottom") == "single" and b.get("left") == "nil" for b in tbl_borders)
        footer_parts = [n for n in names if n.startswith("word/footer")]
        assert footer_parts
        assert all("PAGE" in z.read(fn).decode("utf-8") and "SECTIONPAGES" in z.read(fn).decode("utf-8") for fn in footer_parts)
        settings_xml = z.read("word/settings.xml").decode("utf-8")
        assert 'compatibilityMode' in settings_xml and 'val="15"' in settings_xml

    # Arabic form with bordered table + bidiVisual + RTL + clean placeholder unwrap
    raw_ar = json.dumps(_sample_arabic_form_page_json(), ensure_ascii=False)
    doc_ar, _, _ = parse_and_validate_structural_page(raw_ar, lang=TargetLang.AR)
    out_ar = tmp_path / "form_ar.docx"
    assemble_structural_docx(
        [StructuralPageBundle(1, doc_ar)],
        out_ar,
        lang=TargetLang.AR,
        strip_bidi_controls=True,
    )
    with ZipFile(out_ar) as z:
        doc_xml = z.read("word/document.xml").decode("utf-8")
        assert "[[" not in doc_xml and "]]" not in doc_xml
        assert "João Silva" in doc_xml
        root = ET.fromstring(doc_xml)
        assert any(t.find(_qn("tblPr")).find(_qn("bidiVisual")) is not None for t in root.iter(_qn("tbl")))
        assert any(p.find(_qn("pPr")).find(_qn("bidi")) is not None for p in root.iter(_qn("p")) if p.find(_qn("pPr")) is not None)


def _fake_semantic_response_json(response_format_name: str) -> str:
    if response_format_name == "semantic_source_inventory_v1":
        return json.dumps(
            {
                "critical_legal_facts": ["Notification order"],
                "obligations_and_deadlines": [],
                "negations_and_exceptions": [],
                "dispositive_orders": ["Notify party"],
                "parties_and_roles": [],
                "dates_amounts_identifiers": [],
                "enumerated_items": [],
                "peripheral_items": [],
                "source_legibility_ok": True,
                "source_coverage_notes": [],
            }
        )
    if response_format_name == "semantic_final_verify_v1":
        return json.dumps(
            {
                "verified_clean": True,
                "remaining_findings": [],
                "manual_review_required": False,
                "summary": "Verified clean",
            }
        )
    return json.dumps(
        {
            "findings": [],
            "patches": [],
            "requires_manual_review": False,
            "summary": "Verified clean",
        }
    )


def test_workflow_gemini_structural_pipeline_resume_partial_rebuild_and_decisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "despacho_input.pdf"
    outdir = tmp_path / "out"
    outdir.mkdir()
    _create_synthetic_despacho_pdf(pdf_path)

    class _FakeGeminiStructuralClient(GeminiInteractionsClient):
        def __init__(self) -> None:
            super().__init__(api_key="fake-gem-key", model="gemini-4-neon", max_transport_retries=0)
            self.calls: list[dict] = []

        def create_page_response(self, **kwargs):
            self.calls.append(kwargs)
            rf_name = str((kwargs.get("response_format") or {}).get("name") or "")
            if rf_name.startswith("semantic_"):
                return ApiCallResult(
                    raw_output=_fake_semantic_response_json(rf_name),
                    usage={"input_tokens": 50, "output_tokens": 30, "reasoning_tokens": 5, "total_tokens": 85},
                    response_id=f"gem-sem-{len(self.calls)}",
                    response_status="completed",
                    model="gemini-4-neon",
                    effort=kwargs["effort"],
                )
            prompt = kwargs["prompt_text"]
            page_num = 1 if "PAGE 1 OF" in prompt else 2
            if sum(
                1
                for c in self.calls
                if str((c.get("response_format") or {}).get("name") or "") == "gemini_structural_v1"
            ) == 1:
                # Force attempt-1 PT language leak -> verify attempt-2 recovery fixes it!
                bad = _sample_despacho_page_json(starts_here=True, continuation=False)
                bad["regions"][1]["flow_items"][1]["runs"][0]["text"] = "Tribunal Judicial de Beja em 12 de janeiro de 2025."
                raw = json.dumps(bad)
            else:
                payload = _sample_despacho_page_json(
                    starts_here=(page_num == 1),
                    continuation=(page_num > 1),
                )
                raw = json.dumps(payload)
            return ApiCallResult(
                raw_output=raw,
                usage={"input_tokens": 200, "output_tokens": 180, "reasoning_tokens": 40, "total_tokens": 420},
                response_id=f"gem-struct-{len(self.calls)}",
                response_status="completed",
                model="gemini-4-neon",
                effort=kwargs["effort"],
            )

    decision_calls = []

    class _FakeDecisionSdk:
        def __init__(self) -> None:
            self.decisions = SimpleNamespace(create=self._create)

        def _create(self, **kwargs):
            decision_calls.append(kwargs)
            return SimpleNamespace(
                usage=SimpleNamespace(total_input_tokens=30, total_output_tokens=0, total_tokens=30),
                answers=[
                    SimpleNamespace(noul=0.95, confidence=0.95),
                    SimpleNamespace(choice="aligned", confidence=0.93, probabilities={"aligned": 0.93}),
                ],
            )

    monkeypatch.setenv("GEMINI_API_KEY", "fake-gem-key")
    monkeypatch.setattr(workflow_module, "load_gui_settings", lambda: {"translation_provider": "gemini"})
    monkeypatch.setattr(workflow_module, "load_environment", lambda: None)
    monkeypatch.setattr(
        workflow_module,
        "run_translation_auth_test",
        lambda *a, **k: SimpleNamespace(ok=True, status="ok", message="ok", credential_source=SimpleNamespace(kind="env", name="GEMINI_API_KEY"), status_code=200, exception_class=""),
    )
    monkeypatch.setattr(workflow_module, "load_gui_settings", lambda: {"translation_provider": "gemini"})
    monkeypatch.setattr(gemini_decisions, "resolve_gemini_key_with_source", lambda *a, **k: ("fake-gem-key", None))
    monkeypatch.setattr(gemini_decisions, "_create_decisions_client", lambda key: _FakeDecisionSdk())

    client = _FakeGeminiStructuralClient()
    config = RunConfig(
        pdf_path=pdf_path,
        output_dir=outdir,
        target_lang=TargetLang.EN,
        effort=ReasoningEffort.XHIGH,
        image_mode=ImageMode.AUTO,
        ocr_mode=OcrMode.OFF,
        workers=1,
        resume=True,
        gemini_decisions_advisory_enabled=True,
    )
    wf = TranslationWorkflow(
        client=client,
        gui_settings={"translation_provider": "gemini"},
        accounting_policy=gemini_accounting_policy(),
    )
    summary = wf.run(config)
    assert summary.success, summary.error
    assert summary.output_docx is not None and summary.output_docx.is_file()
    # Page 1 took 2 primary calls (leak retry), Page 2 took 1 primary call, both with high-detail images & response_format, plus independent semantic verification calls
    primary_calls = [
        c for c in client.calls
        if str((c.get("response_format") or {}).get("name") or "") == "gemini_structural_v1"
    ]
    semantic_calls = [
        c for c in client.calls
        if str((c.get("response_format") or {}).get("name") or "").startswith("semantic_")
    ]
    assert len(primary_calls) == 3
    assert len(semantic_calls) >= 2
    assert all("response_format" in c and c["image_data_url"] is not None and c["image_detail"] == "high" for c in primary_calls)
    assert any("Structural DOCX reconstruction summary" in str(c) for c in decision_calls)
    assert wf._last_structural_advisory is not None
    assert wf._last_structural_advisory["parity_triage"] == "aligned"
    assert summary.run_summary_path is not None
    summary_data = json.loads(summary.run_summary_path.read_text(encoding="utf-8"))
    assert summary_data["structural_parity_advisory"]["parity_triage"] == "aligned"
    assert summary_data["quality_verification"]["semantic_review_status"] == "verification_completed"

    pages_dir = summary.run_dir / "pages"
    assert (pages_dir / "page_0001.structural.json").is_file()
    assert (pages_dir / "page_0002.structural.json").is_file()

    # Partial export and offline rebuild preserve rich structural layout without transferring logos/crests
    partial = wf.export_partial_docx()
    assert partial is not None and partial.is_file()
    rebuilt = wf.rebuild_docx(config)
    assert rebuilt.is_file()
    assert not (summary.run_dir / "structural_assets").exists()
    with ZipFile(rebuilt) as z:
        assert not any(n.startswith("word/media/") for n in z.namelist())
        assert "123/25.0T9BJA" in z.read("word/document.xml").decode("utf-8")

    # Resume with unchanged config makes zero additional API calls
    calls_before_resume = len(client.calls)
    resumed = TranslationWorkflow(
        client=client,
        gui_settings={"translation_provider": "gemini"},
        accounting_policy=gemini_accounting_policy(),
    ).run(config)
    assert resumed.success
    assert len(client.calls) == calls_before_resume


def test_gemini_structural_protocol_activates_for_browser_qt_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from legalpdf_translate import cli
    from legalpdf_translate import translation_service
    from legalpdf_translate.qt_gui import worker as qt_worker
    from legalpdf_translate.translation_policy import resolve_provider_translation_protocol

    monkeypatch.delenv("LEGALPDF_TRANSLATION_PROTOCOL", raising=False)
    assert resolve_provider_translation_protocol(provider="gemini") == "gemini_structural_v1"
    assert resolve_provider_translation_protocol(provider="openai") == "legacy_text_v1"

    pdf_path = tmp_path / "citius_notice.pdf"
    _create_synthetic_vector_citius_pdf(pdf_path)

    class _FakeBrowserGemini(GeminiInteractionsClient):
        def __init__(self, **kw) -> None:
            super().__init__(api_key="fake-gem", model="gemini-4-neon", max_transport_retries=0)

        def create_page_response(self, **kwargs):
            rf_name = str((kwargs.get("response_format") or {}).get("name") or "")
            assert rf_name == "gemini_structural_v1" or rf_name.startswith("semantic_")
            raw_out = (
                _fake_semantic_response_json(rf_name)
                if rf_name.startswith("semantic_")
                else json.dumps(_sample_citius_page_json())
            )
            return ApiCallResult(
                raw_output=raw_out,
                usage={"input_tokens": 120, "output_tokens": 90, "reasoning_tokens": 20, "total_tokens": 230},
                response_id="gem-caller-1",
                response_status="completed",
                model="gemini-4-neon",
                effort=kwargs["effort"],
            )

    monkeypatch.setenv("GEMINI_API_KEY", "fake-gem-key")
    monkeypatch.setattr(workflow_module, "load_gui_settings", lambda: {"translation_provider": "gemini"})
    monkeypatch.setattr(workflow_module, "load_environment", lambda: None)
    monkeypatch.setattr(
        workflow_module,
        "run_translation_auth_test",
        lambda *a, **k: SimpleNamespace(ok=True, status="ok", message="ok", credential_source=SimpleNamespace(kind="env", name="GEMINI_API_KEY"), status_code=200, exception_class=""),
    )
    monkeypatch.setattr(cli, "load_gui_settings", lambda: {"translation_provider": "gemini"})
    monkeypatch.setattr(qt_worker, "load_gui_settings", lambda: {"translation_provider": "gemini"})
    monkeypatch.setattr(translation_service, "GeminiInteractionsClient", _FakeBrowserGemini)
    monkeypatch.setattr(qt_worker, "GeminiInteractionsClient", _FakeBrowserGemini)
    monkeypatch.setattr(workflow_module, "GeminiInteractionsClient", _FakeBrowserGemini)
    monkeypatch.setattr(workflow_module, "create_translation_client", lambda **kw: _FakeBrowserGemini())

    # 1. Browser TranslationJobManager
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"translation_provider": "gemini"}), encoding="utf-8")
    out_browser = tmp_path / "out_browser"
    out_browser.mkdir()
    manager = translation_service.TranslationJobManager()
    started = manager.start_translate(
        runtime_mode="shadow",
        workspace_id="gemini-struct-test",
        settings_path=settings_path,
        form_values={
            "translation_provider": "gemini",
            "translation_model": "gemini-4-neon",
            "source_path": str(pdf_path),
            "output_dir": str(out_browser),
            "target_lang": "EN",
            "image_mode": "auto",
            "ocr_mode": "off",
            "workers": 1,
            "resume": False,
        },
    )
    deadline = time.monotonic() + 20.0
    job = manager.get_job(started["job_id"])
    while job and job["status"] in {"queued", "running"} and time.monotonic() < deadline:
        time.sleep(0.02)
        job = manager.get_job(started["job_id"])
    assert job is not None and job["status"] == "completed", job
    assert "automatic_layout" not in (job.get("result") or {})
    docx_browser = Path(job["artifacts"]["output_docx"])
    assert docx_browser.is_file()
    with ZipFile(docx_browser) as z:
        assert "Notification by Ordinary Post" in z.read("word/document.xml").decode("utf-8")

    # 2. Qt TranslationRunWorker
    out_qt = tmp_path / "out_qt"
    out_qt.mkdir()
    cfg_qt = RunConfig(
        pdf_path=pdf_path,
        output_dir=out_qt,
        target_lang=TargetLang.EN,
        effort=ReasoningEffort.XHIGH,
        image_mode=ImageMode.AUTO,
        ocr_mode=OcrMode.OFF,
        workers=1,
        resume=False,
    )
    worker = qt_worker.TranslationRunWorker(config=cfg_qt, max_transport_retries=0, backoff_cap_seconds=1.0)
    finished, errors = [], []
    worker.finished.connect(finished.append)
    worker.error.connect(errors.append)
    worker.run()
    assert not errors and len(finished) == 1 and finished[0].success

    # 3. CLI
    out_cli = tmp_path / "out_cli"
    out_cli.mkdir()
    rc = cli.main([
        "--pdf", str(pdf_path),
        "--lang", "EN",
        "--outdir", str(out_cli),
        "--provider", "gemini",
        "--images", "auto",
        "--ocr-mode", "off",
        "--workers", "1",
        "--resume", "false",
    ])
    assert rc == 0
    assert any(out_cli.glob("*.docx"))


def test_compact_styled_paragraph_text_and_top_left_crest_rendering(tmp_path: Path) -> None:
    pdf_path = tmp_path / "top_left_crest.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(fitz.Rect(28, 22, 92, 74), stream=_make_crest_png_bytes())
    page.insert_text((100, 42), "MINISTERIO PUBLICO - Beja", fontsize=11)
    page.insert_text((360, 42), "Official Letter 123/26", fontsize=11)
    doc.save(pdf_path)
    doc.close()

    ev = extract_source_structural_evidence(pdf_path, 0)
    assert ev.crest_asset is not None
    assert ev.has_top_center_crest is False
    assert ev.crest_asset.bbox_norm[0] < 0.25

    compact_raw = json.dumps(
        {
            "schema_version": "ignored_any_string",
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "two_col_panel",
                    "left_width_pct": 48,
                    "left_items": [
                        {"text": "Public Prosecutor's Office - Beja", "bold": True},
                    ],
                    "right_items": [
                        {"text": "Official Letter 123/26", "bold": True},
                    ],
                },
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {"text": "Notification of inquiry closure.", "item_type": "paragraph"},
                    ],
                },
            ],
        }
    )
    parsed, flat, meta = parse_and_validate_structural_page(compact_raw, lang=TargetLang.EN)
    assert meta["archetype"] == "citius_notification"
    assert parsed.schema_version == "gemini_structural_v1"
    assert "Public Prosecutor's Office - Beja" in flat

    out_docx = tmp_path / "top_left_crest.docx"
    assemble_structural_docx([StructuralPageBundle(1, parsed, crest_asset=ev.crest_asset)], out_docx, lang=TargetLang.EN)
    with ZipFile(out_docx) as z:
        assert not any(n.startswith("word/media/") for n in z.namelist())
        doc_xml = z.read("word/document.xml").decode("utf-8")
        assert "Public Prosecutor" in doc_xml
        assert "Notification of inquiry closure." in doc_xml

    with pytest.raises(StructuralValidationError) as exc_bad:
        parse_and_validate_structural_page(json.dumps({"regions": "not_a_list"}), lang=TargetLang.EN)
    assert exc_bad.value.code == "invalid_structural_schema"
    assert "regions:" in exc_bad.value.details.get("error_summary", "")

    # Arabic high-signal identifiers must remain preserved while page counter "1" does not cause false mismatch
    raw_ar = json.dumps(_sample_arabic_form_page_json(), ensure_ascii=False)
    doc_ar_page, flat_ar_page, _ = parse_and_validate_structural_page(
        raw_ar,
        lang=TargetLang.AR,
        expected_ar_tokens=["NUIPC-4455/25", "123/25", "1"],
    )
    assert "NUIPC-4455/25" in flat_ar_page
    with pytest.raises(StructuralValidationError) as exc_missing_id:
        parse_and_validate_structural_page(
            raw_ar,
            lang=TargetLang.AR,
            expected_ar_tokens=["NUIPC-4455/25", "999/26.9PBBJA"],
        )
    assert exc_missing_id.value.code == "ar_token_violation"

    # Signature underscores are capped cleanly to avoid multi-line wrap spillover
    sig_doc = PageStructuralDocument.model_validate(
        {
            "page_archetype": "form_record",
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "Interpreter: " + ("_" * 80), "item_type": "signature_block"}],
                }
            ],
        }
    )
    sig_docx = tmp_path / "sig_capped.docx"
    assemble_structural_docx([StructuralPageBundle(1, sig_doc)], sig_docx, lang=TargetLang.EN)
    with ZipFile(sig_docx) as z:
        assert ("_" * 60) not in z.read("word/document.xml").decode("utf-8")


def test_rtl_crest_logical_jc_ppr_order_and_form_continuation_header(tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET

    # Wide banner (w/h > 2.6) must be ignored in favor of compact Coat of Arms crest.
    banner_pdf = tmp_path / "police_banner.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # Compact crest at x0=153 (~0.257 * page_w)
    page.insert_image(fitz.Rect(153, 16, 179, 42), stream=_make_crest_png_bytes())
    # Wide banner wordmark 4.4:1
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 220, 50), False)
    pix.clear_with(200)
    page.insert_image(fitz.Rect(57, 63, 170, 89), stream=pix.tobytes("png"))
    doc.save(banner_pdf)
    doc.close()

    ev = extract_source_structural_evidence(banner_pdf, 0)
    assert ev.crest_asset is not None
    assert (ev.crest_asset.width_pt / max(1.0, ev.crest_asset.height_pt)) <= 2.6

    ar_citius = PageStructuralDocument.model_validate(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "footer_stationery": {"present": True, "page_counter_template": "صفحة [[1]]"},
            "regions": [
                {
                    "kind": "two_col_panel",
                    "left_width_pct": 52,
                    "left_items": [{"text": "النيابة العامة", "align": "right", "bold": True}],
                    "right_items": [{"text": "إشعار", "align": "left"}, {"text": "[[123/25]]", "align": "right"}],
                },
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "الموضوع: إشعار", "align": "right", "border": "bottom"}],
                },
            ],
        }
    )
    form_p1 = PageStructuralDocument.model_validate(
        {
            "page_archetype": "form_record",
            "document_starts_here": True,
            "header_stationery": {
                "present": True,
                "style": "police_form_header",
                "center_crest_present": True,
                "center_institution_lines": ["وزارة الإدارة الداخلية", "شرطة الأمن العام"],
                "top_left_stamp_lines": ["[[NPP: 431789/2025]]"],
            },
            "footer_stationery": {"present": True, "legal_note": "وثيقة معالجة بالحاسوب"},
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "الإجراء", "item_type": "heading_1", "align": "right", "border": "bottom"}],
                },
                {
                    "kind": "table",
                    "col_widths_pct": [30, 70],
                    "border_style": "none",
                    "table_rows": [{"cells": [{"paragraphs": [{"text": "التاريخ:"}]}, {"paragraphs": [{"text": "[[2025-12-03]]"}]}]}],
                },
            ],
        }
    )
    form_p2_cont = PageStructuralDocument.model_validate(
        {
            "page_archetype": "form_record",
            "document_starts_here": False,
            "continuation_from_previous": True,
            "regions": [
                {
                    "kind": "two_col_panel",
                    "left_width_pct": 50,
                    "left_items": [{"text": "شرطة الأمن العام"}],
                    "right_items": [{"text": "[[NPP: 431789/2025]]", "align": "left"}],
                },
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {"item_type": "horizontal_rule", "text": ""},
                        {"text": "تتمة المحضر", "align": "justify"},
                    ],
                },
            ],
        }
    )

    out_docx = tmp_path / "rtl_combined.docx"
    assemble_structural_docx(
        [
            StructuralPageBundle(1, ar_citius, crest_asset=ev.crest_asset),
            StructuralPageBundle(2, form_p1, crest_asset=ev.crest_asset),
            StructuralPageBundle(3, form_p2_cont),
        ],
        out_docx,
        lang=TargetLang.AR,
    )
    WNS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with ZipFile(out_docx) as z:
        # Logos/crests must never be embedded into translated DOCX outputs, even in RTL citius_notification/form_record.
        assert not any(n.startswith("word/media/") for n in z.namelist())
        doc_xml = z.read("word/document.xml").decode("utf-8")
        assert "w:val=\"right\"" not in doc_xml
        assert "w:val=\"start\"" in doc_xml
        root = ET.fromstring(doc_xml)
        for ppr in root.findall(f".//{WNS}pPr"):
            tags = [el.tag.split("}")[-1] for el in ppr]
            if "pBdr" in tags and "jc" in tags:
                assert tags.index("pBdr") < tags.index("jc")
        # Leaked continuation header must be promoted to Word header, not inside flowing body.
        footer_parts = [z.read(n).decode("utf-8") for n in z.namelist() if n.startswith("word/footer")]
        assert any("PAGE" in fp for fp in footer_parts)
        header_parts = [z.read(n).decode("utf-8") for n in z.namelist() if n.startswith("word/header")]
        assert any("NPP: 431789/2025" in hp for hp in header_parts)
        # Ensure continuation body no longer has duplicate leaked banner before "تتمة المحضر"
        sect2_body_text = "".join(t.text or "" for t in root.findall(f".//{WNS}t"))
        assert "تتمة المحضر" in sect2_body_text
        assert sect2_body_text.count("شرطة الأمن العام") == 0
        # Ensure form_record section has titlePg (different first page header/footer)
        assert "titlePg" in doc_xml


def test_rtl_token_punctuation_lrm_multi_section_and_empty_body_regressions(tmp_path: Path) -> None:
    # 1. Empty body page containing only stationery + divider_stars must fail completeness validation.
    header_only_payload = {
        "page_archetype": "despacho",
        "document_starts_here": False,
        "continuation_from_previous": True,
        "header_stationery": {
            "present": True,
            "style": "court_despacho_stationery",
            "center_crest_present": True,
            "center_institution_lines": ["النيابة العامة"],
        },
        "footer_stationery": {
            "present": True,
            "court_contact_lines": ["قصر العدل - [[7800-597 Beja]]"],
            "page_counter_template": "{page} / {total}",
        },
        "regions": [
            {
                "kind": "flow_block",
                "flow_items": [{"item_type": "divider_stars", "text": "* * *", "align": "center"}],
            }
        ],
    }
    with pytest.raises(StructuralValidationError) as exc_info:
        parse_and_validate_structural_page(
            json.dumps(header_only_payload, ensure_ascii=False),
            lang=TargetLang.AR,
        )
    assert exc_info.value.code == "empty_structural_body"

    # 2. Multi-section RTL DOCX keeps comma in RTL run after [[date]]، protects pure-LTR postal line with LRM,
    # clones consistent continuation header from lead header when stamp differs, and uses SECTIONPAGES + w:start="1" + ltr slash counter.
    sec1_doc = PageStructuralDocument.model_validate(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "footer_stationery": {"present": True, "page_counter_template": "صفحة {page} من {total}"},
            "regions": [
                {
                    "kind": "two_col_panel",
                    "left_width_pct": 50,
                    "left_items": [
                        {"text": "قصر العدل - [[Praça Dr. Mário Soares]]", "align": "right"},
                        {"text": "[[7800-597 Beja]]", "align": "right"},
                    ],
                    "right_items": [{"text": "كتاب رسمي", "align": "left"}],
                },
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "في جلسة [[02-06-2026]]، صرّحت المجني عليها.", "align": "justify"}],
                },
            ],
        }
    )
    sec2_p1 = PageStructuralDocument.model_validate(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "header_stationery": {
                "present": True,
                "style": "court_despacho_stationery",
                "center_crest_present": True,
                "top_left_stamp_lines": ["موقّع بتاريخ [[28-10-2026]]، من قبل"],
                "center_institution_lines": ["النيابة العامة الموحدة"],
            },
            "footer_stationery": {
                "present": True,
                "court_contact_lines": ["قصر العدل - [[Praça Dr. Mário Soares - 7800-597 Beja]]"],
                "page_counter_template": "{page} / {total}",
            },
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "أولاً. تم الاطلاع.", "align": "justify"}]}],
        }
    )
    sec2_p2 = PageStructuralDocument.model_validate(
        {
            "page_archetype": "despacho",
            "document_starts_here": False,
            "continuation_from_previous": True,
            "header_stationery": {
                "present": True,
                "style": "court_despacho_stationery",
                "center_crest_present": True,
                "top_left_stamp_lines": [],
                "center_institution_lines": ["مكتب مختلف غير موحد"],
            },
            "footer_stationery": {
                "present": True,
                "court_contact_lines": ["قصر العدل"],
                "page_counter_template": "{page} / {total}",
            },
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "ثانياً. متابعة الإجراءات.", "align": "justify"}]}],
        }
    )

    out_docx = tmp_path / "audit_regressions.docx"
    assemble_structural_docx(
        [
            StructuralPageBundle(1, sec1_doc),
            StructuralPageBundle(2, sec2_p1),
            StructuralPageBundle(3, sec2_p2),
        ],
        out_docx,
        lang=TargetLang.AR,
    )
    with ZipFile(out_docx) as z:
        doc_xml = z.read("word/document.xml").decode("utf-8")
        assert 'w:start="1"' in doc_xml
        # Arabic comma after [[02-06-2026]] must stay in an RTL run, not merged into LTR date run.
        root = ET.fromstring(doc_xml)
        comma_ok = False
        postal_lrm_ok = False
        for p_el in root.findall(f".//{_qn('p')}"):
            runs = p_el.findall(f".//{_qn('r')}")
            for r_el in runs:
                txt = "".join(
                    "-" if ch.tag == _qn("noBreakHyphen") else (ch.text or "")
                    for ch in r_el
                    if ch.tag in {_qn("t"), _qn("noBreakHyphen")}
                )
                rpr = r_el.find(_qn("rPr"))
                rtl_el = rpr.find(_qn("rtl")) if rpr is not None else None
                rtl_val = rtl_el.attrib.get(_qn("val")) if rtl_el is not None else None
                if "7800-597 Beja" in txt:
                    assert r_el.find(_qn("noBreakHyphen")) is not None
                    assert "\u200e" in txt
                    postal_lrm_ok = True
                if txt.lstrip().startswith("،"):
                    assert rtl_val == "1"
                    comma_ok = True
        assert postal_lrm_ok and comma_ok

        # Section 2 continuation header should inherit lead wording instead of drifted wording.
        hdr_texts = "\n".join(z.read(n).decode("utf-8") for n in z.namelist() if n.startswith("word/header"))
        assert "النيابة العامة الموحدة" in hdr_texts
        assert "مكتب مختلف غير موحد" not in hdr_texts

        # Multi-section document uses SECTIONPAGES, and RTL slash counter uses non-bidi LTR paragraph.
        ftr_xmls = [z.read(n).decode("utf-8") for n in z.namelist() if n.startswith("word/footer")]
        assert any("SECTIONPAGES" in fxml for fxml in ftr_xmls)
        slash_ftr = next(fxml for fxml in ftr_xmls if " / " in fxml)
        slash_root = ET.fromstring(slash_ftr)
        counter_p = next(
            p for p in slash_root.findall(f".//{_qn('p')}")
            if "/" in "".join(t.text or "" for t in p.findall(f".//{_qn('t')}"))
        )
        counter_ppr = counter_p.find(_qn("pPr"))
        assert counter_ppr is not None and counter_ppr.find(_qn("bidi")) is None


def test_structural_audit_fixes_dirty_fields_hyphens_waw_placeholder_and_seams(tmp_path: Path) -> None:
    p1 = PageStructuralDocument.model_validate(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "footer_stationery": {"present": True, "page_counter_template": "صفحة {page} من {total}"},
            "regions": [
                {
                    "kind": "table",
                    "col_widths_pct": [100],
                    "border_style": "outer_box",
                    "table_rows": [
                        {
                            "cells": [
                                {
                                    "paragraphs": [
                                        {
                                            "text": "[[Tariq Mansour]] [[!IntervenienteFiliação!]] [[1000-001 Lisboa]]",
                                            "align": "justify",
                                        }
                                    ]
                                }
                            ]
                        }
                    ],
                },
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {
                            "item_type": "paragraph",
                            "align": "justify",
                            "indent_style": "first_line",
                            "first_line_indent_cm": 1.25,
                            "text": "ابن [[Karim]] و[[Samira]]، المولود بتاريخ [[02-03-1985]]، وفق المادة [[82-A]] ومن جنسية",
                        }
                    ],
                },
            ],
        }
    )
    p2 = PageStructuralDocument.model_validate(
        {
            "page_archetype": "despacho",
            "document_starts_here": False,
            "continuation_from_previous": True,
            "footer_stationery": {"present": True, "page_counter_template": "{page} / {total}"},
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {"item_type": "paragraph", "align": "justify", "text": "مغربية."},
                        {
                            "item_type": "list_number",
                            "indent_style": "hanging",
                            "left_indent_cm": 1.2,
                            "text": "[[1]]. البند الأول.",
                        },
                        {
                            "item_type": "list_number",
                            "indent_style": "hanging",
                            "left_indent_cm": 1.2,
                            "text": "[[2]]. البند الثاني.",
                        },
                        {"item_type": "divider_stars", "text": "*"},
                    ],
                }
            ],
        }
    )
    p3 = PageStructuralDocument.model_validate(
        {
            "page_archetype": "despacho",
            "document_starts_here": False,
            "continuation_from_previous": True,
            "footer_stationery": {"present": True, "page_counter_template": "{page} / {total}"},
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {
                            "item_type": "list_number",
                            "indent_style": "hanging",
                            "left_indent_cm": 1.6,
                            "text": "[[3]]. البند الثالث.",
                        },
                    ],
                }
            ],
        }
    )

    out = tmp_path / "post_audit_fixes.docx"
    assemble_structural_docx(
        [StructuralPageBundle(1, p1), StructuralPageBundle(2, p2), StructuralPageBundle(3, p3)],
        out,
        lang=TargetLang.AR,
    )
    with ZipFile(out) as z:
        settings_xml = z.read("word/settings.xml").decode("utf-8")
        assert "w:updateFields" not in settings_xml
        ftr1 = z.read("word/footer1.xml").decode("utf-8")
        assert 'w:dirty="true"' not in ftr1
        doc_xml = z.read("word/document.xml").decode("utf-8")
        assert "\u2011" not in doc_xml
        assert "w:noBreakHyphen" in doc_xml
        from docx import Document as _DocxDoc
        docx_loaded = _DocxDoc(out)
        docx_plain = "\n".join(
            [p.text for p in docx_loaded.paragraphs]
            + [p.text for tbl in docx_loaded.tables for row in tbl.rows for cell in row.cells for p in cell.paragraphs]
        )
        assert "1000-001 Lisboa" in docx_plain
        assert "02-03-1985" in docx_plain
        assert "82-A" in docx_plain
        root = ET.fromstring(doc_xml)
        body_texts = [
            "".join(t.text or "" for t in p.findall(f".//{_qn('t')}")).replace("\u200e", "")
            for p in root.findall(f"./{_qn('body')}/{_qn('p')}")
        ]
        assert any("و Samira" in bt for bt in body_texts)
        # Placeholder box downgraded from both/justify to start (visual right)
        tbl_ps = root.findall(f".//{_qn('tbl')}//{_qn('p')}")
        assert tbl_ps and tbl_ps[0].find(f"{_qn('pPr')}/{_qn('jc')}").get(_qn("val")) == "start"
        # Cross-page split sentence "ومن جنسية" + "مغربية." merged into one body paragraph
        assert any("ومن جنسية" in bt and "مغربية." in bt for bt in body_texts)
        assert not any(bt.strip() == "مغربية." for bt in body_texts)
        # Literal single "*" divider preserved (not turned into "* * *")
        assert any(bt.strip() == "*" for bt in body_texts)
        # List item #3 normalized to modal left_indent_cm (1.2 cm = 680 twips) instead of 1.6 cm
        list_ps = [p for p in root.findall(f"./{_qn('body')}/{_qn('p')}") if "البند" in "".join(t.text or "" for t in p.findall(f".//{_qn('t')}"))]
        indents = {p.find(f"{_qn('pPr')}/{_qn('ind')}").get(_qn("left")) for p in list_ps}
        assert len(indents) == 1

    # Structural workflow retry never downgrades to MEDIUM
    from legalpdf_translate.types import TranslationApiProvider

    wf = TranslationWorkflow(gui_settings={"translation_provider": "gemini"})
    cfg = RunConfig(
        pdf_path=tmp_path / "dummy.pdf",
        output_dir=tmp_path,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.XHIGH,
        translation_provider=TranslationApiProvider.GEMINI,
    )
    assert wf._resolve_retry_effort(config=cfg, retry_reason="incomplete_source_coverage", attempt1_effort=ReasoningEffort.HIGH) == ReasoningEffort.HIGH
    assert wf._resolve_retry_effort(config=cfg, retry_reason="incomplete_source_coverage", attempt1_effort=ReasoningEffort.XHIGH) == ReasoningEffort.XHIGH


def test_phase7_completeness_validators_and_summary_signals() -> None:
    import json
    from legalpdf_translate.gemini_structural_runner import summarize_structural_run
    from legalpdf_translate.gemini_structural_schema import (
        StructuralValidationError,
        build_structural_retry_prompt,
        parse_and_validate_structural_page,
    )

    # 1. Coverage floor (0.55) catches partial drop when compact source >= 300 chars and includes actionable diagnostic details
    long_src = (
        " ".join(["Processo penal comum com acusação integral e diligências instrutórias."] * 10)
        + " Nos termos do art. 277.º do CPP e prescrição em 27/11/2030."
    )
    short_raw = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "دعوى جنائية عادية مختصرة فقط."}]}],
        },
        ensure_ascii=False,
    )
    with pytest.raises(StructuralValidationError) as cov_exc:
        parse_and_validate_structural_page(short_raw, lang=TargetLang.AR, source_text=long_src)
    assert cov_exc.value.code == "incomplete_source_coverage"
    reason_text = str(cov_exc.value.details.get("reason") or "")
    assert "output_chars=" in reason_text and "min_required=" in reason_text
    assert "missing_articles=277" in reason_text
    assert "missing_ids=27/11/2030" in reason_text
    retry_prompt = build_structural_retry_prompt(
        original_prompt="ORIG",
        defect_code=cov_exc.value.code,
        defect_reason=reason_text,
        lang=TargetLang.AR,
    )
    assert "missing_articles=277" in retry_prompt
    assert "'***'" in retry_prompt and "divider" in retry_prompt

    # 2. Missing legal article triggers incomplete_source_identifiers
    art_raw = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "بموجب أحكام المادة [[196]] والمادة [[92]] والمادة [[94]] من قانون الإجراءات الجنائية في هذا الملف القضائي."}]}],
        },
        ensure_ascii=False,
    )
    with pytest.raises(StructuralValidationError) as art_exc:
        parse_and_validate_structural_page(
            art_raw,
            lang=TargetLang.AR,
            source_text="Nos termos dos artigos 196.º, 312.º, 92.º e 94.º do Código de Processo Penal.",
        )
    assert art_exc.value.code == "incomplete_source_identifiers"
    assert "312" in art_exc.value.details.get("missing_legal_articles", [])

    # 3. Scanned dense page with sparse body rejects as incomplete_visual_page_coverage; sparse sign-off passes
    sparse_body_raw = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": False,
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "جرى تحذير المتهم."}]}],
        },
        ensure_ascii=False,
    )
    with pytest.raises(StructuralValidationError) as vis_exc:
        parse_and_validate_structural_page(sparse_body_raw, lang=TargetLang.AR, source_text="", visual_ink_row_ratio=0.42)
    assert vis_exc.value.code == "incomplete_visual_page_coverage"
    doc_sparse_ok, _, _ = parse_and_validate_structural_page(
        sparse_body_raw, lang=TargetLang.AR, source_text="", visual_ink_row_ratio=0.03
    )
    assert doc_sparse_ok.page_archetype == "despacho"

    # 4. Intra-page numbered sequence gap (1, 2, 4 -> skips 3) raises numbered_sequence_gap
    gap_raw = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": False,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {"text": "[[1]]. البند الأول الكامل في المحضر."},
                        {"text": "[[2]]. البند الثاني الكامل في المحضر."},
                        {"text": "[[4]]. البند الرابع الكامل في المحضر."},
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    with pytest.raises(StructuralValidationError) as seq_exc:
        parse_and_validate_structural_page(gap_raw, lang=TargetLang.AR, source_text="")
    assert seq_exc.value.code == "numbered_sequence_gap"

    # 5. summarize_structural_run exposes deterministic sequence/heading/waw parity signals
    summary = summarize_structural_run([StructuralPageBundle(1, doc_sparse_ok)])
    assert summary["sequence_gap_count"] == 0
    assert summary["mixed_heading_systems"] is False
    assert summary["glued_waw_latin_hits"] == 0


def test_indirect_pdf_signature_stamp_extraction_and_runner_hints(tmp_path: Path) -> None:
    import fitz
    from legalpdf_translate.source_structural_evidence import extract_source_structural_evidence

    pdf_path = tmp_path / "signed_notice.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 120), "Tribunal Judicial de Cuba")

    # Build nested indirect /AP -> /N -> /Resources /XObject -> /FRM -> /n2 stream just like Citius/PAdES stamps
    n2_xref = doc.get_new_xref()
    doc.update_object(n2_xref, "<< /Type /XObject /Subtype /Form /BBox [0 0 260 25] >>")
    doc.update_stream(
        n2_xref,
        b"BT\n/F1 6 Tf\n(Assinado em 11-12-2026, por)Tj\n1 0 0 1 2 3 Tm\n(Maria Silva, Procuradora)Tj\nET\n",
    )
    frm_res_xref = doc.get_new_xref()
    doc.update_object(frm_res_xref, f"<< /XObject << /n2 {n2_xref} 0 R >> >>")
    frm_xref = doc.get_new_xref()
    doc.update_object(frm_xref, f"<< /Type /XObject /Subtype /Form /BBox [0 0 260 25] /Resources {frm_res_xref} 0 R >>")
    doc.update_stream(frm_xref, b"q 1 0 0 1 0 0 cm /n2 Do Q\n")
    ap_res_xref = doc.get_new_xref()
    doc.update_object(ap_res_xref, f"<< /XObject << /FRM {frm_xref} 0 R >> >>")
    ap_n_xref = doc.get_new_xref()
    doc.update_object(ap_n_xref, f"<< /Type /XObject /Subtype /Form /BBox [0 0 260 25] /Resources {ap_res_xref} 0 R >>")
    doc.update_stream(ap_n_xref, b"q 1 0 0 1 0 0 cm /FRM Do Q\n")
    ap_dict_xref = doc.get_new_xref()
    doc.update_object(ap_dict_xref, f"<< /N {ap_n_xref} 0 R >>")

    annot_xref = doc.get_new_xref()
    doc.update_object(
        annot_xref,
        f"<< /Type /Annot /Subtype /Widget /FT /Sig /Rect [10 818 287 843] /AP {ap_dict_xref} 0 R >>",
    )
    page_xref = page.xref
    doc.xref_set_key(page_xref, "Annots", f"[{annot_xref} 0 R]")
    doc.save(pdf_path)
    doc.close()

    evidence = extract_source_structural_evidence(pdf_path, 0)
    assert evidence.signature_stamp_lines == (
        "Assinado em 11-12-2026, por",
        "Maria Silva, Procuradora",
    )
    assert evidence.has_top_left_stamp is True
    hints = evidence.prompt_hints()
    assert hints["signature_stamp_line_count"] == 2
    assert "signature_stamp_lines" not in hints


def test_structural_docx_ltr_boundary_spacing_and_sectionpages_seed(tmp_path: Path) -> None:
    from zipfile import ZipFile
    from xml.etree import ElementTree as ET
    from legalpdf_translate.gemini_structural_schema import (
        FooterStationerySpec,
        HeaderStationerySpec,
        InlineRun,
        PageRegionSpec,
        PageStructuralDocument,
        StyledParagraph,
    )
    from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx

    def _make_bundle(page_num: int, text_runs: tuple[InlineRun, ...], *, doc_start: bool) -> StructuralPageBundle:
        doc_ir = PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=doc_start,
            header_stationery=HeaderStationerySpec(
                present=doc_start,
                top_left_stamp_lines=("موقع في 22-09-2026، من طرف", "أمانديو غوفيرنا") if doc_start else (),
                center_institution_lines=("النيابة العامة",) if doc_start else (),
            ),
            footer_stationery=FooterStationerySpec(
                present=True,
                page_counter_template="{page} / {total}",
            ),
            regions=(
                PageRegionSpec(
                    kind="flow_block",
                    flow_items=(
                        StyledParagraph(
                            item_type="paragraph",
                            runs=text_runs,
                        ),
                    ),
                ),
            ),
        )
        return StructuralPageBundle(page_number=page_num, document=doc_ir)

    bundles = [
        _make_bundle(
            1,
            (
                InlineRun(text="السيد "),
                InlineRun(text="HAMZAA EL MAAZOUZI "),
                InlineRun(text="من جنسية مغربية."),
            ),
            doc_start=True,
        ),
        _make_bundle(2, (InlineRun(text="صفحة ثانية من القسم الأول."),), doc_start=False),
        _make_bundle(3, (InlineRun(text="وثيقة مستقلة في القسم الثاني."),), doc_start=True),
    ]
    out_path = tmp_path / "bidi_sectionpages.docx"
    assemble_structural_docx(bundles, out_path, lang=TargetLang.AR, page_breaks=True)

    with ZipFile(out_path) as archive:
        doc_xml = archive.read("word/document.xml").decode("utf-8")
        footer_xmls = [
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.startswith("word/footer") and name.endswith(".xml")
        ]

    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    w_val = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val"
    root = ET.fromstring(doc_xml)
    target_para = next(
        p for p in root.findall(".//w:body/w:p", ns)
        if "HAMZAA EL MAAZOUZI" in "".join(t.text or "" for t in p.findall(".//w:t", ns))
    )
    run_triples = [
        (
            "".join(t.text or "" for t in r.findall(".//w:t", ns)),
            r.find("w:rPr/w:rtl", ns).get(w_val) if r.find("w:rPr/w:rtl", ns) is not None else None,
        )
        for r in target_para.findall("w:r", ns)
    ]
    ltr_idx = next(i for i, (txt, rtl_v) in enumerate(run_triples) if "HAMZAA EL MAAZOUZI" in txt and rtl_v == "0")
    assert run_triples[ltr_idx][0] == "HAMZAA EL MAAZOUZI"
    assert run_triples[ltr_idx + 1] == (" ", "1")

    # Multi-section document uses SECTIONPAGES seeded with section page count ("2" for section 1), never w:dirty
    assert any("SECTIONPAGES" in fx and ">2<" in fx for fx in footer_xmls)
    assert all("w:dirty" not in fx for fx in footer_xmls)


def test_continuous_despacho_section_caches_estimated_word_pages_not_source_page_count(tmp_path: Path) -> None:
    from zipfile import ZipFile
    from legalpdf_translate.gemini_structural_schema import (
        FooterStationerySpec,
        HeaderStationerySpec,
        PageRegionSpec,
        PageStructuralDocument,
        StyledParagraph,
    )
    from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx

    def _cont_bundle(page_num: int, doc_start: bool, text: str) -> StructuralPageBundle:
        return StructuralPageBundle(
            page_number=page_num,
            document=PageStructuralDocument(
                page_archetype="despacho",
                document_starts_here=doc_start,
                continuation_from_previous=not doc_start,
                header_stationery=HeaderStationerySpec(
                    present=doc_start,
                    center_institution_lines=("النيابة العامة",) if doc_start else (),
                ),
                footer_stationery=FooterStationerySpec(
                    present=True,
                    page_counter_template="{page} / {total}",
                ),
                regions=(
                    PageRegionSpec(
                        kind="flow_block",
                        flow_items=(StyledParagraph(item_type="paragraph", text=text),),
                    ),
                ),
            ),
        )

    bundles = [
        _cont_bundle(1, True, "وثيقة أولى مستقلة."),
        _cont_bundle(2, False, "فقرة قصيرة من الصفحة الثانية."),
        _cont_bundle(3, False, "فقرة قصيرة من الصفحة الثالثة."),
        _cont_bundle(4, False, "فقرة قصيرة من الصفحة الرابعة."),
        _cont_bundle(5, False, "فقرة قصيرة من الصفحة الخامسة."),
    ]
    # Use a 1-page section 1 (doc_start=True) + 4 continuous source pages in section 2 (doc_start=True on p2)
    bundles[1] = _cont_bundle(2, True, "فقرة أولى قصيرة في القسم الثاني.")
    bundles[2] = _cont_bundle(3, False, "فقرة ثانية قصيرة في القسم الثاني.")
    bundles[3] = _cont_bundle(4, False, "فقرة ثالثة قصيرة في القسم الثاني.")
    bundles[4] = _cont_bundle(5, False, "فقرة رابعة قصيرة في القسم الثاني.")

    out_path = tmp_path / "continuous_despacho_sectionpages.docx"
    assemble_structural_docx(bundles, out_path, lang=TargetLang.AR, page_breaks=True)
    with ZipFile(out_path) as archive:
        footer2 = archive.read("word/footer2.xml").decode("utf-8")
    assert "SECTIONPAGES" in footer2
    assert ">1<" in footer2
    assert ">4<" not in footer2


def test_peripheral_extraction_validation_retry_and_section_dedup(tmp_path: Path) -> None:
    from zipfile import ZipFile
    from legalpdf_translate.gemini_structural_schema import (
        FooterStationerySpec,
        HeaderStationerySpec,
        PageRegionSpec,
        PageStructuralDocument,
        StructuralValidationError,
        StyledParagraph,
        build_structural_retry_prompt,
        parse_and_validate_structural_page,
    )
    from legalpdf_translate.source_structural_evidence import (
        PeripheralSourceItem,
        extract_source_structural_evidence,
    )
    from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx

    # 1. Synthetic multi-zone PDF: top header, margin note, lower body text, bottom footer note, FreeText annotation
    pdf_path = tmp_path / "peripheral_sample.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        page.insert_text((72, 42), "Tribunal Judicial da Comarca Exemplo", fontsize=10)
        page.insert_text((72, 220), "Corpo principal da decisão judicial sobre o processo em curso.", fontsize=11)
        # Body text near bottom at same 11pt size must NOT be misclassified as footer_note
        page.insert_text((72, 755), "Última linha normal do corpo do texto sem ser rodapé.", fontsize=11)
        # Small-font footnote below short rule
        page.draw_line((72, 772), (200, 772))
        page.insert_text((72, 784), "1 Nota de rodapé explicativa importante.", fontsize=8)
        # Rotated vertical margin note
        page.insert_text((28, 500), "Cota lateral processo 154/26.6GACUB", fontsize=8, rotate=90)
        # True bottom non-counter instruction + pure counter
        page.insert_text((72, 810), "Indicar na resposta a referência deste documento e o n.º de processo", fontsize=8.5)
        page.insert_text((500, 822), "Pág. 1", fontsize=8.5)
        # FreeText annotation / text box
        annot = page.add_freetext_annot(fitz.Rect(340, 120, 520, 165), "Caixa de texto: Urgente 2026-12-01")
        annot.update()
        pdf.save(pdf_path)

    ev = extract_source_structural_evidence(pdf_path, 0)
    zones = {item.zone: item.text for item in ev.peripheral_items}
    assert "footer_note" in zones
    assert "Indicar na resposta" in zones["footer_note"]
    assert "footnote" in zones
    assert "margin" in zones
    assert "annotation" in zones
    assert "Última linha normal" not in " ".join(it.text for it in ev.peripheral_items)
    hints = ev.prompt_hints()
    assert hints["footer_meaningful_note_count"] >= 1
    assert hints["footnote_count"] >= 1
    assert hints["annotation_text_count"] >= 1
    assert "Indicar na resposta" not in json.dumps(hints)

    # 2. Validation rejects omitted footer_note and builds repair retry prompt
    raw_omitted = json.dumps(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "footer_stationery": {"present": True, "page_counter_template": "الصفحة {page}", "legal_note": ""},
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "النص الأساسي للإشعار.", "size_role": "body"}],
                }
            ],
        },
        ensure_ascii=False,
    )
    footer_only_items = (
        PeripheralSourceItem(
            zone="footer_note",
            text="Indicar na resposta a referência deste documento e o n.º de processo",
            bbox_norm=(0.12, 0.95, 0.75, 0.97),
            recurring_candidate=False,
        ),
    )
    with pytest.raises(StructuralValidationError) as exc_info:
        parse_and_validate_structural_page(
            raw_omitted,
            lang=TargetLang.AR,
            source_text="Corpo principal.\nIndicar na resposta a referência deste documento e o n.º de processo\nPág. 1",
            expected_peripheral_items=footer_only_items,
        )
    assert exc_info.value.code == "missing_peripheral_footer_note"
    retry_prompt = build_structural_retry_prompt(
        original_prompt="PROMPT",
        defect_code=exc_info.value.code,
        defect_reason="Missing footer instruction",
        lang=TargetLang.AR,
    )
    assert "CRITICAL PERIPHERAL COMPLETENESS RULE" in retry_prompt

    # 3. Section assembler distinguishes Page 1-only legal_note from continuation pages without duplicating it
    b1 = StructuralPageBundle(
        1,
        PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=True,
            continuation_from_previous=False,
            header_stationery=HeaderStationerySpec(
                present=True,
                center_institution_lines=["النيابة العامة"],
                top_left_stamp_lines=["توقيع رئيسي"],
            ),
            footer_stationery=FooterStationerySpec(
                present=True,
                court_contact_lines=["[[Cuba]] | الهاتف: [[284090100]]"],
                legal_note="ملاحظة خاصة بالصفحة الأولى فقط.",
                page_counter_template="{page} / {total}",
            ),
            regions=[PageRegionSpec(kind="flow_block", flow_items=[StyledParagraph(text="فقرة أولى.")])],
        ),
    )
    b2 = StructuralPageBundle(
        2,
        PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=False,
            continuation_from_previous=True,
            header_stationery=HeaderStationerySpec(
                present=True,
                center_institution_lines=["النيابة العامة"],
                top_left_stamp_lines=["توقيع صفحة ختامية"],
            ),
            footer_stationery=FooterStationerySpec(
                present=True,
                court_contact_lines=["[[Cuba]] | الهاتف: [[284090100]]"],
                legal_note="ملاحظة خاصة بالصفحة الأخيرة.",
                page_counter_template="{page} / {total}",
            ),
            regions=[PageRegionSpec(kind="flow_block", flow_items=[StyledParagraph(text="فقرة ثانية.")])],
        ),
    )
    sec_docx = tmp_path / "dedup_footer_note.docx"
    assemble_structural_docx([b1, b2], sec_docx, lang=TargetLang.AR, page_breaks=True)
    with ZipFile(sec_docx) as zf:
        first_ftr = zf.read("word/firstFooter1.xml").decode("utf-8", errors="ignore") if "word/firstFooter1.xml" in zf.namelist() else ""
        # python-docx names first-page footer either footer1.xml/footer2.xml
        all_ftr_xml = "\n".join(zf.read(n).decode("utf-8", errors="ignore") for n in zf.namelist() if "footer" in n)
        doc_xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
    assert "ملاحظة خاصة بالصفحة الأولى فقط" in all_ftr_xml
    assert all_ftr_xml.count("ملاحظة خاصة بالصفحة الأولى فقط") == 1
    assert "284090100" in all_ftr_xml
    assert "ملاحظة خاصة بالصفحة الأخيرة" in doc_xml
    assert "توقيع صفحة ختامية" in doc_xml
    _ = first_ftr


def test_sig_stamp_dedup_justified_spacing_italic_footnote_and_vector_sig_cluster(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fitz
    import time
    from types import SimpleNamespace
    from legalpdf_translate.gemini_client import ApiCallResult, GeminiInteractionsClient
    from legalpdf_translate.gemini_structural_runner import execute_structural_page
    from legalpdf_translate.source_structural_evidence import (
        _reconstruct_line_text,
        extract_source_structural_evidence,
    )
    from legalpdf_translate.types import EffortPolicy, ReasoningEffort, RunConfig, TargetLang
    from legalpdf_translate.workflow import TranslationWorkflow

    # 1. Justified span gap reconstruction preserves word boundaries without gluing tokens.
    reconstructed = _reconstruct_line_text(
        [
            {"text": "Os", "bbox": (72.0, 760.0, 82.0, 770.0), "size": 9.0},
            {"text": "prazos", "bbox": (85.0, 760.0, 112.0, 770.0), "size": 9.0},
            {"text": "acima", "bbox": (115.0, 760.0, 140.0, 770.0), "size": 9.0},
            {"text": "indicados", "bbox": (143.0, 760.0, 180.0, 770.0), "size": 9.0},
        ]
    )
    assert reconstructed == "Os prazos acima indicados"

    # 2. Italic body dominant font size (9pt) must not drop 8pt multi-line bottom footnote below underscore rule.
    footnote_pdf = tmp_path / "italic_footnote.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        for y in range(200, 520, 16):
            page.insert_text(
                (72, y),
                "Texto em itálico mais extenso que supera o corpo normal em contagem de carateres.",
                fontsize=9,
                fontname="tiit",
            )
        page.insert_text((72, 160), "Linha curta de corpo.", fontsize=11)
        page.insert_text((72, 774), "__________________________________________", fontsize=8)
        page.insert_text((72, 790), "*As férias judiciais decorrem de 22 de dezembro a 3 de janeiro e de 16 de julho a", fontsize=8)
        page.insert_text((72, 801), "31 de agosto.", fontsize=8)
        page.insert_text((72, 816), "Indicar na resposta a referência deste documento e o n.º de processo", fontsize=8)
        pdf.save(footnote_pdf)

    ev_fn = extract_source_structural_evidence(footnote_pdf, 0)
    footnote_texts = [it.text for it in ev_fn.peripheral_items if it.zone == "footnote"]
    assert any("*As férias judiciais decorrem" in t for t in footnote_texts)
    assert any("31 de agosto." in t for t in footnote_texts)

    # 3. Top-left vector-outlined glyph cluster without embedded top-left text sets vector signature flag.
    vec_sig_pdf = tmp_path / "vector_sig_cluster.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        page.insert_text((220, 70), "Ministério Público", fontsize=11)
        page.insert_text((72, 220), "Corpo principal da acusação no processo 480/24.9PBBJA.", fontsize=11)
        for i in range(24):
            x0 = 32.0 + (i % 8) * 14.0
            y0 = 42.0 + (i // 8) * 10.0
            page.draw_rect(fitz.Rect(x0, y0, x0 + 8.0, y0 + 6.0))
        pdf.save(vec_sig_pdf)

    ev_vec = extract_source_structural_evidence(vec_sig_pdf, 0)
    assert ev_vec.top_left_vector_signature_detected is True
    assert ev_vec.has_top_left_stamp is True
    assert ev_vec.prompt_hints()["top_left_vector_signature_detected"] is True

    # 4. Flattened /Sig widget whose text already appears in ordered source text is NOT duplicated
    # in effective_source_text (preserving single date occurrence count) nor duplicated as header zone.
    sig_pdf = tmp_path / "sig_flattened_and_widget.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((28, 36), "Assinado em 02-11-2026, por", fontsize=8)
    page.insert_text((28, 48), "Tânia Sofia Rocha Cristovão, Juiz de Direito", fontsize=8)
    page.insert_text((210, 62), "Tribunal Judicial da Comarca de Beja", fontsize=11)
    page.insert_text((72, 220), "Determino a notificação do arguido nos termos legais.", fontsize=11)

    n2_xref = doc.get_new_xref()
    doc.update_object(n2_xref, "<< /Type /XObject /Subtype /Form /BBox [0 0 260 25] >>")
    doc.update_stream(
        n2_xref,
        b"BT\n/F1 6 Tf\n(Assinado em 02-11-2026, por)Tj\n1 0 0 1 2 3 Tm\n(T\xe2nia Sofia Rocha Cristov\xe3o, Juiz de Direito)Tj\nET\n",
    )
    ap_dict_xref = doc.get_new_xref()
    doc.update_object(ap_dict_xref, f"<< /N {n2_xref} 0 R >>")
    annot_xref = doc.get_new_xref()
    doc.update_object(
        annot_xref,
        f"<< /Type /Annot /Subtype /Widget /FT /Sig /Rect [20 790 250 825] /AP {ap_dict_xref} 0 R >>",
    )
    doc.xref_set_key(page.xref, "Annots", f"[{annot_xref} 0 R]")
    doc.save(sig_pdf)
    doc.close()

    ev_sig = extract_source_structural_evidence(sig_pdf, 0)
    assert len(ev_sig.signature_stamp_lines) == 2
    assert all(it.zone != "header" or "02-11-2026" not in it.text for it in ev_sig.peripheral_items)

    captured: dict[str, object] = {}

    class _CaptureClient(GeminiInteractionsClient):
        def __init__(self) -> None:
            super().__init__(api_key="fake-key", model="gemini-4-neon", max_transport_retries=0)

        def create_page_response(self, **kwargs):
            rf_name = str((kwargs.get("response_format") or {}).get("name") or "")
            if rf_name.startswith("semantic_"):
                return ApiCallResult(
                    raw_output=_fake_semantic_response_json(rf_name),
                    usage={"input_tokens": 30, "output_tokens": 20, "reasoning_tokens": 5, "total_tokens": 55},
                    response_id="resp-sem-dedup-1",
                    response_status="completed",
                    model="gemini-4-neon",
                    effort=kwargs["effort"],
                )
            captured["prompt"] = kwargs["prompt_text"]
            payload = {
                "schema_version": "gemini_structural_v1",
                "page_archetype": "despacho",
                "document_starts_here": True,
                "continuation_from_previous": False,
                "margins_pt": {"left": 54.0, "right": 54.0, "top": 42.0, "bottom": 42.0},
                "font_preference": "arial_12_5",
                "header_stationery": {
                    "present": True,
                    "style": "court_despacho_stationery",
                    "top_left_stamp_lines": [
                        "موقّع بتاريخ [[02-11-2026]]، من قِبل",
                        "[[Tânia Sofia Rocha Cristovão]]، قاضية",
                    ],
                    "center_crest_present": False,
                    "center_institution_lines": ["المحكمة القضائية لدائرة [[Beja]]"],
                },
                "footer_stationery": {"present": False},
                "regions": [
                    {
                        "kind": "flow_block",
                        "flow_items": [
                            {
                                "text": "آمر بإبلاغ المتهم وفقاً للأصول القانونية.",
                                "item_type": "paragraph",
                                "align": "justify",
                                "size_role": "body",
                            }
                        ],
                    }
                ],
            }
            return ApiCallResult(
                raw_output=json.dumps(payload, ensure_ascii=False),
                usage={"input_tokens": 100, "output_tokens": 80, "reasoning_tokens": 10, "total_tokens": 190},
                response_id="resp-dedup-1",
                response_status="completed",
                model="gemini-4-neon",
                effort=kwargs["effort"],
            )

    pages_dir = tmp_path / "run_pages"
    pages_dir.mkdir()
    paths = SimpleNamespace(
        run_dir=tmp_path,
        pages_dir=pages_dir,
        failed_outputs_dir=tmp_path / "failed",
        page_path=lambda n: pages_dir / f"page_{n:04d}.txt",
    )
    paths.failed_outputs_dir.mkdir()
    cfg = RunConfig(
        pdf_path=sig_pdf,
        output_dir=tmp_path,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.HIGH,
        effort_policy=EffortPolicy.ADAPTIVE,
        allow_xhigh_escalation=True,
    )
    capture_client = _CaptureClient()
    wf = TranslationWorkflow(client=capture_client)
    page_meta: dict[str, object] = {}
    usage: dict[str, object] = {"input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "total_tokens": 0}
    source_joined = "\n".join(
        [
            "Assinado em 02-11-2026, por",
            "Tânia Sofia Rocha Cristovão, Juiz de Direito",
            "Tribunal Judicial da Comarca de Beja",
            "Determino a notificação do arguido nos termos legais.",
        ]
    )
    now_mono = time.perf_counter()
    outcome = execute_structural_page(
        wf,
        client=capture_client,
        config=cfg,
        paths=paths,
        page_number=1,
        total_pages=1,
        source_text=source_joined,
        glossary_source_text=source_joined,
        context_text=None,
        image_data_url=None,
        image_detail="high",
        attempt1_effort=ReasoningEffort.HIGH,
        page_metadata=page_meta,
        usage_payload=usage,
        started_monotonic=now_mono,
        page_request_started=now_mono,
        request_timeout_budget_seconds=60.0,
    )
    assert outcome.status == "done", (outcome.error, page_meta.get("retry_reason"), page_meta.get("validator_defect_reason"))
    assert str(captured["prompt"]).count("02-11-2026") == 1
    assert "[DIGITAL SIGNATURE STAMP (top-left)]" not in str(captured["prompt"])

    # 5. End-to-end TranslationWorkflow.run() pretokenizes source_text into [[02-11-2026]] BEFORE
    # execute_structural_page; flattened /Sig lines must still deduplicate via unwrap_internal_placeholders.
    wf_out = tmp_path / "wf_dedup_out"
    wf_out.mkdir()
    wf_cfg = RunConfig(
        pdf_path=sig_pdf,
        output_dir=wf_out,
        target_lang=TargetLang.AR,
        effort=ReasoningEffort.HIGH,
        effort_policy=EffortPolicy.ADAPTIVE,
        allow_xhigh_escalation=True,
    )
    captured.clear()
    wf_res = TranslationWorkflow(client=capture_client).run(wf_cfg)
    assert wf_res.completed_pages == 1
    assert wf_res.failed_page is None
    assert wf_res.output_docx is not None and wf_res.output_docx.exists()
    assert str(captured["prompt"]).count("02-11-2026") == 1
    assert "[DIGITAL SIGNATURE STAMP (top-left)]" not in str(captured["prompt"])


def test_incomplete_source_identifiers_details_reason_and_ocr_token_tolerance() -> None:
    from legalpdf_translate.gemini_structural_schema import (
        StructuralValidationError,
        build_structural_retry_prompt,
        parse_and_validate_structural_page,
    )

    # 1. Numeric identifier group check populates missing_number_groups + reason and ignores U+2011 hyphens
    ok_nb_hyphen = json.dumps(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {
                            "text": (
                                "الرمز [[7800\u2011597]] والتاريخ [[14\u201110\u20112026]] "
                                "والإرسالية [[82\u201110079220]] والوجهة [[7000\u2011537]]."
                            )
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    src_groups = "7800-597 14-10-2026 82-10079220 7000-537"
    doc_ok, _, _ = parse_and_validate_structural_page(
        ok_nb_hyphen,
        lang=TargetLang.AR,
        source_text=src_groups,
        expected_ar_tokens=["7800-597", "14-10-2026", "82-10079220", "7000-537"],
    )
    assert doc_ok.page_archetype == "citius_notification"

    missing_num_raw = json.dumps(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "نص ناقص يحتوي فقط على [[1234]] بدون الأرقام المطلوبة."}]}],
        },
        ensure_ascii=False,
    )
    with pytest.raises(StructuralValidationError) as num_exc:
        parse_and_validate_structural_page(missing_num_raw, lang=TargetLang.AR, source_text=src_groups)
    assert num_exc.value.code == "incomplete_source_identifiers"
    assert "7800-597" in num_exc.value.details.get("reason", "")
    assert "7800-597" in num_exc.value.details.get("missing_number_groups", [])
    retry_num = build_structural_retry_prompt(
        original_prompt="ORIG",
        defect_code=num_exc.value.code,
        defect_reason=num_exc.value.details["reason"],
        lang=TargetLang.AR,
    )
    assert "7800-597" in retry_num

    # 2. header_stationery.sub_line forces header_stationery.present=True
    subline_raw = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "header_stationery": {"present": False, "sub_line": "الدائرة الجنائية المحلية"},
            "regions": [{"kind": "flow_block", "flow_items": [{"text": "نص إشعار قضائي كامل ومفصل."}]}],
        },
        ensure_ascii=False,
    )
    subline_doc, _, _ = parse_and_validate_structural_page(subline_raw, lang=TargetLang.AR, source_text="Texto.")
    assert subline_doc.header_stationery.present is True

    # 3. OCR token tolerance: source_is_ocr=True accepts 101/26.5GACUB for 101126.5GACUB and 16h00 for 16hOO;
    #    source_is_ocr=False rejects it, and genuinely omitted identifiers still fail with detailed reason.
    ocr_source = (
        "101126.5GACUB 16hOO 7800-597 14-10-2026 36895140 beja.ministeriopublico@tribunais.org.pt"
    )
    ocr_good_raw = json.dumps(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {
                            "text": (
                                "ملف [[101/26.5GACUB]]، المرجع [[36895140]]، بتاريخ [[14-10-2026]]، "
                                "الرمز [[7800-597]]، الساعة [[16h00]]، البريد [[beja.ministeriopublico@tribunais.org.pt]]."
                            )
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    expected_toks = ["101126.5GACUB", "16hOO", "7800-597", "14-10-2026", "36895140", "beja.ministeriopublico@tribunais.org.pt"]
    doc_ocr_ok, _, _ = parse_and_validate_structural_page(
        ocr_good_raw,
        lang=TargetLang.AR,
        source_text=ocr_source,
        expected_ar_tokens=expected_toks,
        source_is_ocr=True,
    )
    assert doc_ocr_ok.page_archetype == "citius_notification"

    with pytest.raises(StructuralValidationError) as non_ocr_exc:
        parse_and_validate_structural_page(
            ocr_good_raw,
            lang=TargetLang.AR,
            source_text=ocr_source,
            expected_ar_tokens=expected_toks,
            source_is_ocr=False,
        )
    assert non_ocr_exc.value.code == "ar_token_violation"
    assert "101126.5GACUB" in non_ocr_exc.value.details.get("reason", "")

    ocr_missing_date_raw = ocr_good_raw.replace("[[14-10-2026]]", "[[01-01-2026]]")
    with pytest.raises(StructuralValidationError) as missing_date_exc:
        parse_and_validate_structural_page(
            ocr_missing_date_raw,
            lang=TargetLang.AR,
            source_text=ocr_source,
            expected_ar_tokens=expected_toks,
            source_is_ocr=True,
        )
    assert missing_date_exc.value.code == "incomplete_source_identifiers"
    assert "14-10-2026" in missing_date_exc.value.details.get("reason", "")


def test_structural_ocr_visual_repair_for_case_suffix_articles_ordinals_and_trailing_periods() -> None:
    from legalpdf_translate.gemini_structural_schema import StructuralValidationError, parse_and_validate_structural_page

    # 1. Trailing punctuation in locked tokens (`34/2004.`, `2026.`) matches unwrapped `34/2004`, `2026` even when source_is_ocr=False
    direct_raw = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {"text": "عملاً بأحكام القانون رقم [[34/2004]] الصادر في سنة [[2026]] في هذا الملف القضائي."}
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    doc_direct, _, _ = parse_and_validate_structural_page(
        direct_raw,
        lang=TargetLang.AR,
        source_text="Nos termos da Lei 34/2004. do ano 2026.",
        expected_ar_tokens=["34/2004.", "2026."],
        source_is_ocr=False,
    )
    assert doc_direct.page_archetype == "despacho"

    # 2. OCR artifacts (`101/26.5GACIJB`, `art.0 2830`, `art.0 2870`, `64.0`) pass when Gemini emits visual readings (`101/26.5GACUB`, `283`, `287`, `64`)
    ocr_src = (
        "Processo 101/26.5GACIJB nos termos do art.0 2830 e art.0 2870 do CPP e art. 64.0 n.0 3."
    )
    ocr_visual_raw = json.dumps(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {
                            "text": (
                                "القضية [[101/26.5GACUB]] بمقتضى المادة [[283]] والمادة [[287]] "
                                "والمادة [[64]] الفقرة [[3]] من قانون الإجراءات الجنائية في هذا الإشعار القضائي."
                            )
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    ocr_tokens = ["101/26.5GACIJB", "art.0", "2830", "2870", "64.0", "n.0"]
    doc_ocr, _, _ = parse_and_validate_structural_page(
        ocr_visual_raw,
        lang=TargetLang.AR,
        source_text=ocr_src,
        expected_ar_tokens=ocr_tokens,
        source_is_ocr=True,
    )
    assert doc_ocr.page_archetype == "citius_notification"

    # Non-OCR mode strictly rejects the visual repair
    with pytest.raises(StructuralValidationError) as non_ocr_exc:
        parse_and_validate_structural_page(
            ocr_visual_raw,
            lang=TargetLang.AR,
            source_text=ocr_src,
            expected_ar_tokens=ocr_tokens,
            source_is_ocr=False,
        )
    assert non_ocr_exc.value.code == "incomplete_source_identifiers"

    # Even with source_is_ocr=True, missing_64 / omitted date / missing_high_signal on non-OCR still fail
    with pytest.raises(StructuralValidationError) as miss_283_non_ocr_exc:
        parse_and_validate_structural_page(
            ocr_visual_raw.replace("[[283]]", "[[999]]"),
            lang=TargetLang.AR,
            source_text="Nos termos do art. 283.º e art. 287.º do CPP.",
            expected_ar_tokens=["283", "287"],
            source_is_ocr=False,
        )
    assert miss_283_non_ocr_exc.value.code == "incomplete_source_identifiers"

    missing_64_raw = ocr_visual_raw.replace("[[64]]", "[[88]]")
    with pytest.raises(StructuralValidationError) as miss_64_exc:
        parse_and_validate_structural_page(
            missing_64_raw,
            lang=TargetLang.AR,
            source_text=ocr_src,
            expected_ar_tokens=ocr_tokens,
            source_is_ocr=True,
        )
    assert miss_64_exc.value.code == "incomplete_source_identifiers"
    assert "64" in miss_64_exc.value.details.get("reason", "")


def test_ocr_visual_authority_blocks_noisy_token_override_and_retry_echo() -> None:
    from legalpdf_translate.gemini_structural_schema import (
        StructuralValidationError,
        build_structural_retry_prompt,
        parse_and_validate_structural_page,
    )

    # 1. Noisy OCR tokens (`368951401` bracket misread, `9495` spaced barcode chunk)
    #    must neither reject Attempt 1 nor overwrite accurate `[[36895140]]` / `[[RE 729495267 PT]]`.
    accurate_raw = json.dumps(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {
                            "text": (
                                "القضية [[101/26.5GACUB]] [ [[36895140]] ] بتاريخ [[14-10-2026]]، "
                                "الرمز [[7800-597]]، البريد [[beja.ministeriopublico@tribunais.org.pt]]، "
                                "الإرسالية [[RE 7 2 9 4 9 5 2 6 7 PT]]."
                            )
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    ocr_src = (
        "Processo 101/26.5GACIJB 368951401 14-10-2026 7800-597 "
        "beja.ministeriopublico@tribunais.org.pt 9495 RE 729495267 PT"
    )
    noisy_tokens = [
        "101/26.5GACIJB",
        "368951401",
        "9495",
        "14-10-2026",
        "7800-597",
        "beja.ministeriopublico@tribunais.org.pt",
    ]
    doc, flat_text, _ = parse_and_validate_structural_page(
        accurate_raw,
        lang=TargetLang.AR,
        source_text=ocr_src,
        expected_ar_tokens=noisy_tokens,
        source_is_ocr=True,
    )
    assert doc.page_archetype == "citius_notification"
    assert "36895140" in flat_text
    assert "368951401" not in flat_text

    # 2. Retry prompt with source_is_ocr=True never echoes noisy OCR expected tokens,
    #    whereas source_is_ocr=False still prints Required tokens to preserve.
    ocr_retry = build_structural_retry_prompt(
        original_prompt="ORIG",
        defect_code="ar_token_violation",
        defect_reason="latin_or_digits_outside_wrapped_tokens",
        lang=TargetLang.AR,
        expected_ar_tokens=["368951401", "9495"],
        source_is_ocr=True,
    )
    assert "368951401" not in ocr_retry
    assert "Required tokens to preserve" not in ocr_retry
    assert "directly against the attached page image" in ocr_retry

    non_ocr_retry = build_structural_retry_prompt(
        original_prompt="ORIG",
        defect_code="ar_token_violation",
        defect_reason="latin_or_digits_outside_wrapped_tokens",
        lang=TargetLang.AR,
        expected_ar_tokens=["36895140"],
        source_is_ocr=False,
    )
    assert "Required tokens to preserve" in non_ocr_retry
    assert "[[36895140]]" in non_ocr_retry

    # 3. Genuine omissions/unwrapped digits on source_is_ocr=True still raise validation errors.
    for bad_raw, expected_code in (
        (accurate_raw.replace("[[14-10-2026]]", "[[01-01-2026]]"), "incomplete_source_identifiers"),
        (accurate_raw.replace("[[7800-597]]", "[[7000-000]]"), "incomplete_source_identifiers"),
        (accurate_raw.replace("[[beja.ministeriopublico@tribunais.org.pt]]", "[[other@tribunais.org.pt]]"), "incomplete_source_identifiers"),
        (accurate_raw.replace("[[101/26.5GACUB]]", "[[102/26.5GACUB]]"), "incomplete_source_identifiers"),
        (accurate_raw.replace("[[14-10-2026]]", "Tribunal Judicial da Comarca [[14-10-2026]]"), "ar_latin_or_digits_outside_tokens"),
    ):
        with pytest.raises(StructuralValidationError) as exc:
            parse_and_validate_structural_page(
                bad_raw,
                lang=TargetLang.AR,
                source_text=ocr_src,
                expected_ar_tokens=noisy_tokens,
                source_is_ocr=True,
            )
        assert exc.value.code == expected_code


def test_ocr_ordinal_chain_passes_attempt_1_without_dot_zero() -> None:
    from legalpdf_translate.gemini_structural_schema import StructuralValidationError, parse_and_validate_structural_page

    ocr_src = (
        "Processo 10/26.8PBBJA. Em cumprimento do disposto no artigo 64.0, n.0 3, do Código de Processo Penal, "
        "nos termos do artigo 64.0, n.0 4 e dos artigos 16.0, n.0 2, alínea b), e 283.0, n.0s 1 e 2. "
        "TAS 1,701 g/L."
    )
    clean_ar_json = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": False,
            "continuation_from_previous": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [
                        {
                            "text": (
                                "القضية [[10/26.8PBBJA]]. عملاً بأحكام المادة [[64]]، رقم [[3]]، والمادة [[64]] رقم [[4]]، "
                                "والمادتين [[16]]، رقم [[2]]، الفقرة ([[b]])، و [[283]]، رقمي [[1]] و [[2]]، "
                                "من قانون الإجراءات الجنائية بنسبة كحول [[1,701]] غرام/لتر."
                            )
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    doc, flat_text, _ = parse_and_validate_structural_page(
        clean_ar_json,
        lang=TargetLang.AR,
        source_text=ocr_src,
        expected_ar_tokens=["10/26.8PBBJA", "64.0", "16.0", "283.0", "1,701"],
        source_is_ocr=True,
    )
    assert doc.continuation_from_previous is True
    assert "64.0" not in flat_text and "16.0" not in flat_text and "283.0" not in flat_text
    assert "64" in flat_text and "16" in flat_text and "283" in flat_text and "1,701" in flat_text

    # Omitting an article from the multi-article chain (283) must still fail validation
    with pytest.raises(StructuralValidationError) as miss_exc:
        parse_and_validate_structural_page(
            clean_ar_json.replace("[[283]]", "[[999]]"),
            lang=TargetLang.AR,
            source_text=ocr_src,
            expected_ar_tokens=["10/26.8PBBJA", "64.0", "16.0", "283.0", "1,701"],
            source_is_ocr=True,
        )
    assert miss_exc.value.code == "incomplete_source_identifiers"
    assert "283" in miss_exc.value.details.get("missing_legal_articles", [])


def test_continuation_footer_placement_and_running_header_deduplication(tmp_path: Path) -> None:
    from zipfile import ZipFile
    from legalpdf_translate.gemini_structural_schema import (
        FooterStationerySpec,
        HeaderStationerySpec,
        MetadataBandCellSpec,
        PageRegionSpec,
        PageStructuralDocument,
        StyledParagraph,
    )
    from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx

    p1 = StructuralPageBundle(
        1,
        PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=True,
            continuation_from_previous=False,
            header_stationery=HeaderStationerySpec(
                present=True,
                style="court_despacho_stationery",
                top_left_stamp_lines=["تم التوقيع بتاريخ [[05-03-2025]]"],
                center_institution_lines=[
                    "النيابة العامة - نيابة الجمهورية لدائرة [[Beja]] ([[Ministério Público - Procuradoria da República da Comarca de Beja]])",
                    "المجلس الأعلى (PGR)",
                ],
                sub_line="[[Largo Eng. Duarte Pacheco]]",
            ),
            footer_stationery=FooterStationerySpec(present=False),
            regions=[
                PageRegionSpec(
                    kind="metadata_rule_band",
                    metadata_cells=[
                        MetadataBandCellSpec(paragraphs=[StyledParagraph(text="القضية: [[480/23.6GCBJA]]")]),
                        MetadataBandCellSpec(paragraphs=[StyledParagraph(text="المرجع: [[35149566]]")]),
                    ],
                ),
                PageRegionSpec(
                    kind="flow_block",
                    flow_items=[
                        StyledParagraph(item_type="heading_1", text="تحقيق"),
                        StyledParagraph(text="الفقرة الأولى من لائحة الاتهام."),
                    ],
                ),
            ],
        ),
    )
    # Page 2 has repeated القضية/المرجع placed mistakenly into top_left_stamp_lines + body mention of the case number
    p2 = StructuralPageBundle(
        2,
        PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=False,
            continuation_from_previous=True,
            header_stationery=HeaderStationerySpec(
                present=True,
                style="court_despacho_stationery",
                top_left_stamp_lines=["القضية: [[480/23.6GCBJA]]", "المرجع: [[35149566]]"],
                center_institution_lines=["النيابة العامة - نيابة الجمهورية لدائرة [[Beja]]"],
            ),
            footer_stationery=FooterStationerySpec(present=False),
            regions=[
                PageRegionSpec(
                    kind="flow_block",
                    flow_items=[
                        StyledParagraph(text="وفي صلب الدعوى رقم [[480/23.6GCBJA]] والمرجع [[35149566]] يثبت ارتكاب المتهم للفعل."),
                    ],
                )
            ],
        ),
    )
    # Page 3 has a page-specific closing note in footer_stationery (NOT present on P1/P2/P4)
    closing_note = "نص مُعدّ بواسطة الحاسوب وتمت مراجعته بالكامل من قِبل الموقِّعة في التاريخ المثبت في التوقيع الإلكتروني."
    p3 = StructuralPageBundle(
        3,
        PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=False,
            continuation_from_previous=True,
            header_stationery=HeaderStationerySpec(present=True, style="court_despacho_stationery"),
            footer_stationery=FooterStationerySpec(present=True, legal_note=closing_note),
            regions=[
                PageRegionSpec(
                    kind="flow_block",
                    flow_items=[StyledParagraph(text="يُعمل بأحكام المادة [[283]] رقم [[5]].")],
                )
            ],
        ),
    )
    # Page 4 has leaked leading running headers + legitimate new different-case mention + closing signature
    p4 = StructuralPageBundle(
        4,
        PageStructuralDocument(
            page_archetype="despacho",
            document_starts_here=False,
            continuation_from_previous=True,
            header_stationery=HeaderStationerySpec(present=True, style="court_despacho_stationery"),
            footer_stationery=FooterStationerySpec(present=False),
            regions=[
                PageRegionSpec(
                    kind="flow_block",
                    flow_items=[
                        StyledParagraph(text="القضية: [[480/23.6GCBJA]]"),
                        StyledParagraph(text="المرجع: [[35149566]]"),
                        StyledParagraph(item_type="heading_1", text="التحقيق"),
                        StyledParagraph(text="القضية المرتبطة: [[999/25.0ZZTST]]"),
                        StyledParagraph(item_type="signature_block", text="[[Beja]]، وكيلة الجمهورية"),
                    ],
                )
            ],
        ),
    )
    out = tmp_path / "doc_c_dedup.docx"
    assemble_structural_docx([p1, p2, p3, p4], out, lang=TargetLang.AR, page_breaks=True)

    with ZipFile(out) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")
        hdr_xml = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist() if "header" in n)
        ftr_xml = "\n".join(zf.read(n).decode("utf-8") for n in zf.namelist() if "footer" in n)

    # 1. Page 3 closing note must NOT be hoisted into footer*.xml, and must appear AFTER Page 3 body and BEFORE Page 4 signature
    assert "نص مُعدّ بواسطة الحاسوب" not in ftr_xml
    idx_p3 = doc_xml.index("283")
    idx_note = doc_xml.index("نص مُعدّ بواسطة الحاسوب")
    idx_sig = doc_xml.index("وكيلة الجمهورية")
    assert idx_p3 < idx_note < idx_sig

    # 2. Repeated running headers from P2 top_left_stamp_lines and P4 leading items are removed; body prose & unique case survive
    assert "وفي صلب الدعوى رقم" in doc_xml
    assert "999/25.0ZZTST" in doc_xml
    assert doc_xml.count("35149566") == 2  # Once in P1 metadata_rule_band, once inside P2 legitimate body prose
    assert "التحقيق" not in doc_xml

    # 3. Redundant parenthesized Portuguese court gloss is removed while (PGR) acronym stays intact; no forced page breaks
    import re
    hdr_plain = re.sub(r"<[^>]+>", "", hdr_xml).replace("\u200e", "").replace("\u200f", "")
    assert "Ministério Público - Procuradoria da República da Comarca de Beja" not in hdr_plain
    assert "(PGR)" in hdr_plain
    assert 'w:type="page"' not in doc_xml


def test_list_bullet_visible_glyph_license_plate_and_footnote_cohesion(tmp_path: Path) -> None:
    from zipfile import ZipFile
    from legalpdf_translate.gemini_structural_schema import PageRegionSpec, PageStructuralDocument, StyledParagraph
    from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx

    bundle = StructuralPageBundle(
        1,
        PageStructuralDocument(
            page_archetype="citius_notification",
            document_starts_here=True,
            regions=[
                PageRegionSpec(
                    kind="two_col_panel",
                    left_items=[StyledParagraph(item_type="list_bullet", indent_style="hanging", text="استخدم أداة المحاكاة")],
                    right_items=[StyledParagraph(item_type="list_bullet", indent_style="hanging", text="- عنصر مسبوق بشرطة")],
                ),
                PageRegionSpec(
                    kind="flow_block",
                    flow_items=[
                        StyledParagraph(text="تحمل لوحة التسجيل [[54-68]]-[[Já]] وبتاريخ [[08-01]]-[[2026]]."),
                        StyledParagraph(item_type="horizontal_rule", text=""),
                        StyledParagraph(size_role="footnote", text="[[1]] حجم عمل كبير:"),
                        StyledParagraph(item_type="list_bullet", size_role="footnote", text="— البند الأول"),
                        StyledParagraph(item_type="list_bullet", size_role="footnote", text="— البند الأخير"),
                    ],
                ),
            ],
        ),
    )
    out = tmp_path / "bullets_and_footnote.docx"
    assemble_structural_docx([bundle], out, lang=TargetLang.AR, page_breaks=False)

    with ZipFile(out) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")

    # list_bullet without marker gains "• "; item starting with "-" does not gain "• "
    assert "• استخدم" in doc_xml or "• </w:t>" in doc_xml
    assert "• - عنصر" not in doc_xml
    assert "54‑68‑Já" in doc_xml or ("<w:noBreakHyphen/>" in doc_xml and "54" in doc_xml and "Já" in doc_xml)
    assert "w:keepNext" in doc_xml


def test_arabic_inline_run_newlines_emit_ooxml_breaks(tmp_path: Path) -> None:
    from legalpdf_translate.gemini_structural_schema import InlineRun, PageRegionSpec, StyledParagraph

    raw_doc = PageStructuralDocument(
        page_archetype="despacho",
        document_starts_here=True,
        regions=[
            PageRegionSpec(
                kind="flow_block",
                flow_items=[
                    StyledParagraph(
                        item_type="signature_block",
                        align="center",
                        runs=[
                            InlineRun(text="القاضي المختص،\n", bold=True),
                            InlineRun(text="[[Dr. Carlos Exemplo]]\n"),
                            InlineRun(text="[[Testville]]، [[12-05-2026]]"),
                        ],
                    ),
                    StyledParagraph(
                        item_type="paragraph",
                        align="right",
                        runs=[
                            InlineRun(text="ملف رقم [[123/26.0TSTXX]]"),
                            InlineRun(text="\n"),
                            InlineRun(text="السطر الثاني"),
                        ],
                    ),
                ],
            )
        ],
    )
    validated, _, _ = parse_and_validate_structural_page(
        raw_doc.model_dump_json(),
        lang=TargetLang.AR,
        source_text="",
    )
    out = tmp_path / "ar_inline_run_breaks.docx"
    assemble_structural_docx(
        [StructuralPageBundle(page_number=1, document=validated)],
        out,
        lang=TargetLang.AR,
        page_breaks=False,
    )

    with ZipFile(out) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))

    breaks = root.findall(f".//{_qn('br')}")
    assert len(breaks) >= 3
    para_texts_with_br: list[str] = []
    for p in root.findall(f".//{_qn('p')}"):
        chunks: list[str] = []
        for node in p.iter():
            if node.tag == _qn("t") and node.text:
                chunks.append(node.text)
            elif node.tag == _qn("br"):
                chunks.append("\n")
        if chunks:
            para_texts_with_br.append("".join(chunks).replace("\u200e", "").replace("\u200f", ""))
    joined = "\n---\n".join(para_texts_with_br)
    assert "Dr. Carlos Exemplo\nTestville" in joined
    assert "Dr. Carlos ExemploTestville" not in joined
    assert "123/26.0TSTXX\nالسطر الثاني" in joined

