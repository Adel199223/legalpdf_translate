"""Rich Word 2013+ OOXML assembler for gemini_structural_v1 PageStructuralDocument IR."""

from __future__ import annotations

from dataclasses import dataclass
import io
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from .docx_writer import (
    _LRM,
    _RLM,
    _append_block_text,
    _classify_directional_char,
    _ensure_primary_compatibility_mode15,
    _is_rtl_target_lang,
    _set_ltr_run_props,
    _set_rtl_run_props,
    _set_rtl_visual_alignment,
    _verify_docx_visible_content,
    sanitize_bidi_controls,
    save_document_atomic,
    unwrap_internal_placeholders,
)
from .gemini_structural_schema import (
    FooterStationerySpec,
    HeaderStationerySpec,
    PageRegionSpec,
    PageStructuralDocument,
    StyledParagraph,
)
from .source_structural_evidence import HeaderCrestAsset
from .types import TargetLang

_FONT_MAP = {
    "times_12": ("Times New Roman", {"title": 13.5, "heading": 12.0, "body": 12.0, "small": 10.0, "footnote": 8.5}),
    "arial_11_5": ("Arial", {"title": 13.0, "heading": 12.0, "body": 11.5, "small": 9.5, "footnote": 8.0}),
    "arial_12_5": ("Arial", {"title": 14.0, "heading": 13.0, "body": 12.5, "small": 10.5, "footnote": 8.5}),
    "calibri_11": ("Calibri", {"title": 13.0, "heading": 11.5, "body": 11.0, "small": 9.5, "footnote": 8.0}),
}
_MARGIN_TWIPS_PER_PT = 20.0
_NON_BREAKING_HYPHEN = "\u2011"
_ATOMIC_HYPHEN_PATTERNS = (
    re.compile(r"\b\d{1,2}-\d{1,2}-\d{2,4}\b"),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d{4}-\d{3}\b"),
    re.compile(r"\b\d{1,4}-[A-Za-z]\b"),
    re.compile(r"\b\d{2}-\d{2}-[A-Za-zÀ-ÿ]{2}\b"),
    re.compile(r"\b[A-Za-zÀ-ÿ]{2}-\d{2}-[A-Za-zÀ-ÿ]{2}\b"),
    re.compile(r"\b\d{2}-[A-Za-zÀ-ÿ]{2}-\d{2}\b"),
)
_GLUED_WAW_RE = re.compile(
    r"(^|[\s،,؛;(«\"])و(?=([\u2066\u2067\u2068]?\[\[[A-Za-zÀ-ÖØ-öø-ÿ]|[A-Za-zÀ-ÖØ-öø-ÿ]))"
)
_TERMINAL_PUNCT_RE = re.compile(r"[.:;؛?؟!…»\"”]$")
_CONTINUATION_LIST_OR_HEADING_RE = re.compile(
    r"^\s*(?:\d{1,4}[.)]\s+|[IVXLCDM]{1,5}\.\s+|(?:أولاً|ثانياً|ثالثاً|رابعاً|خامساً|سادساً|سابعاً|ثامناً|تاسعاً|عاشراً)\.|[-•▪*]\s+)"
)


def _xml_element_plain_text(el) -> str:
    parts: list[str] = []
    t_tag = qn("w:t")
    hyph_tag = qn("w:noBreakHyphen")
    tab_tag = qn("w:tab")
    for node in el.iter():
        if node.tag == t_tag and node.text:
            parts.append(node.text)
        elif node.tag == hyph_tag:
            parts.append("-")
        elif node.tag == tab_tag:
            parts.append("\t")
    return "".join(parts)


def _estimate_paragraph_height_pt(p_el, *, width_pt: float, default_sz: float = 10.5) -> float:
    p_pr = p_el.find(qn("w:pPr"))
    before = 0.0
    after = 0.0
    line_mult = 1.15
    ind_pt = 0.0
    if p_pr is not None:
        spacing = p_pr.find(qn("w:spacing"))
        if spacing is not None:
            before = int(spacing.get(qn("w:before"), "0") or 0) / 20.0
            after = int(spacing.get(qn("w:after"), "0") or 0) / 20.0
            ln = spacing.get(qn("w:line"))
            rule = spacing.get(qn("w:lineRule"), "auto")
            if ln:
                if rule == "auto":
                    line_mult = max(0.8, int(ln) / 240.0)
                else:
                    line_mult = max(0.8, (int(ln) / 20.0) / default_sz)
        ind = p_pr.find(qn("w:ind"))
        if ind is not None:
            ind_pt = (
                int(ind.get(qn("w:left"), "0") or 0) + int(ind.get(qn("w:right"), "0") or 0)
            ) / 20.0
    sz_vals = [
        int(node.get(qn("w:val"), "0") or 0) / 2.0
        for node in p_el.findall(f".//{qn('w:rPr')}/{qn('w:sz')}")
    ]
    sz = max(sz_vals) if sz_vals else default_sz
    txt = _xml_element_plain_text(p_el).strip()
    if not txt:
        return before + after + sz * line_mult * 0.5
    rtl_count = sum(1 for ch in txt if "\u0600" <= ch <= "\u06ff" or "\u0590" <= ch <= "\u05ff")
    alpha_count = sum(1 for ch in txt if not ch.isspace())
    rtl_dominant = alpha_count > 0 and (rtl_count / alpha_count) >= 0.35
    avg_char_w = sz * (0.39 if rtl_dominant else 0.48)
    avail_w = max(60.0, width_pt - ind_pt)
    chars_per_line = max(10.0, avail_w / max(1.0, avg_char_w))
    lines = max(1, math.ceil(len(txt) / chars_per_line))
    return before + after + lines * sz * line_mult


def _paragraph_has_explicit_page_break(p_el) -> bool:
    p_pr = p_el.find(qn("w:pPr"))
    if p_pr is not None and p_pr.find(qn("w:pageBreakBefore")) is not None:
        return True
    br_type_attr = qn("w:type")
    for br in p_el.iter(qn("w:br")):
        if br.get(br_type_attr) == "page":
            return True
    return False


def _estimate_generated_section_pages(
    body_elements: Sequence[Any],
    *,
    usable_width_pt: float,
    usable_height_pt: float,
) -> int:
    effective_h = max(120.0, usable_height_pt)
    effective_w = max(120.0, usable_width_pt)
    p_tag = qn("w:p")
    tbl_tag = qn("w:tbl")
    tr_tag = qn("w:tr")
    tc_tag = qn("w:tc")
    tc_pr_tag = qn("w:tcPr")
    tc_w_tag = qn("w:tcW")
    w_attr = qn("w:w")
    type_attr = qn("w:type")

    spans: list[list[Any]] = [[]]
    for el in body_elements:
        if el.tag == p_tag and _paragraph_has_explicit_page_break(el):
            if spans[-1]:
                spans.append([])
            if _xml_element_plain_text(el).strip():
                spans[-1].append(el)
            continue
        spans[-1].append(el)

    total_pages = 0
    for span in spans:
        if not span:
            continue
        span_h = 0.0
        for el in span:
            if el.tag == p_tag:
                span_h += _estimate_paragraph_height_pt(el, width_pt=effective_w)
            elif el.tag == tbl_tag:
                for tr in el.findall(tr_tag):
                    tcs = tr.findall(tc_tag)
                    row_h = 0.0
                    for tc in tcs:
                        tc_pr = tc.find(tc_pr_tag)
                        tc_w = tc_pr.find(tc_w_tag) if tc_pr is not None else None
                        if tc_w is not None and tc_w.get(type_attr, "dxa") == "dxa":
                            cw = int(tc_w.get(w_attr, "0") or 0) / 20.0
                        else:
                            cw = effective_w / max(1, len(tcs))
                        ch = sum(
                            _estimate_paragraph_height_pt(p, width_pt=max(60.0, cw - 8.0), default_sz=9.5)
                            for p in tc.findall(p_tag)
                        )
                        row_h = max(row_h, ch + 4.0)
                    span_h += row_h
        total_pages += max(1, math.ceil(span_h / effective_h))
    return max(1, total_pages)


_SPLIT_WRAPPER_HYPHEN = r"(?:\u2069?\]\])?-(?:\u2066?\[\[)?"
_CROSS_TOKEN_ATOMIC_HYPHEN_PATTERNS = (
    re.compile(rf"(?<!\d)\d{{1,2}}{_SPLIT_WRAPPER_HYPHEN}\d{{1,2}}{_SPLIT_WRAPPER_HYPHEN}\d{{2,4}}(?!\d)"),
    re.compile(rf"(?<!\d)\d{{4}}{_SPLIT_WRAPPER_HYPHEN}\d{{2}}{_SPLIT_WRAPPER_HYPHEN}\d{{2}}(?!\d)"),
    re.compile(rf"(?<!\d)\d{{4}}{_SPLIT_WRAPPER_HYPHEN}\d{{3}}(?!\d)"),
    re.compile(rf"(?<!\d)\d{{1,4}}{_SPLIT_WRAPPER_HYPHEN}[A-Za-z](?![A-Za-z])"),
    re.compile(rf"(?<!\d)\d{{2}}{_SPLIT_WRAPPER_HYPHEN}\d{{2}}{_SPLIT_WRAPPER_HYPHEN}[A-Za-zÀ-ÿ]{{2}}(?![A-Za-zÀ-ÿ])"),
    re.compile(rf"(?<![A-Za-zÀ-ÿ])[A-Za-zÀ-ÿ]{{2}}{_SPLIT_WRAPPER_HYPHEN}\d{{2}}{_SPLIT_WRAPPER_HYPHEN}[A-Za-zÀ-ÿ]{{2}}(?![A-Za-zÀ-ÿ])"),
    re.compile(rf"(?<!\d)\d{{2}}{_SPLIT_WRAPPER_HYPHEN}[A-Za-zÀ-ÿ]{{2}}{_SPLIT_WRAPPER_HYPHEN}\d{{2}}(?!\d)"),
)


def _protect_atomic_hyphens(text: str) -> str:
    """Replace ASCII hyphens with Unicode U+2011 inside dates, postcodes, plates, and article suffixes."""
    out = text
    for pattern in _ATOMIC_HYPHEN_PATTERNS:
        out = pattern.sub(lambda m: m.group(0).replace("-", _NON_BREAKING_HYPHEN), out)
    for pattern in _CROSS_TOKEN_ATOMIC_HYPHEN_PATTERNS:
        out = pattern.sub(lambda m: m.group(0).replace("-", _NON_BREAKING_HYPHEN), out)
    return out


def _normalize_arabic_conjunction_spacing(text: str) -> str:
    """Insert a single space after standalone Arabic conjunction 'و' when glued before Latin text."""
    return _GLUED_WAW_RE.sub(lambda m: f"{m.group(1)}و ", text)


def _prepare_structural_render_text(text: str, *, rtl: bool) -> str:
    out = _protect_atomic_hyphens(text)
    if rtl:
        out = _normalize_arabic_conjunction_spacing(out)
    return out


def _materialize_nobreak_hyphens(run) -> None:
    """Convert internal U+2011 sentinels in a run into native OOXML <w:noBreakHyphen/> elements.

    Native <w:noBreakHyphen/> preserves visual non-breaking rendering inside LTR/RTL spans
    while allowing Word, python-docx, and exported PDFs to preserve literal ASCII '-' for
    copy/paste and exact-value text search.
    """
    r_el = run._r
    children = list(r_el)
    for child in children:
        if child.tag != qn("w:t"):
            continue
        text = child.text or ""
        if _NON_BREAKING_HYPHEN not in text:
            continue
        insert_idx = list(r_el).index(child)
        r_el.remove(child)
        segments = text.split(_NON_BREAKING_HYPHEN)
        for seg_idx, segment in enumerate(segments):
            if seg_idx > 0:
                r_el.insert(insert_idx, OxmlElement("w:noBreakHyphen"))
                insert_idx += 1
            if segment:
                t_el = OxmlElement("w:t")
                t_el.set(qn("xml:space"), "preserve")
                t_el.text = segment
                r_el.insert(insert_idx, t_el)
                insert_idx += 1


@dataclass(frozen=True, slots=True)
class StructuralPageBundle:
    """Validated per-page structural translation paired with optional source geometry/crest."""

    page_number: int
    document: PageStructuralDocument
    width_pt: float = 595.3
    height_pt: float = 841.9
    crest_asset: HeaderCrestAsset | None = None


def _pt_to_twips(value_pt: float) -> int:
    return max(0, int(round(float(value_pt) * _MARGIN_TWIPS_PER_PT)))


_PPR_ORDER_AFTER_BDR = (
    "w:shd",
    "w:tabs",
    "w:suppressAutoHyphens",
    "w:kinsoku",
    "w:wordWrap",
    "w:overflowPunct",
    "w:topLinePunct",
    "w:autoSpaceDE",
    "w:autoSpaceDN",
    "w:bidi",
    "w:adjustRightInd",
    "w:snapToGrid",
    "w:spacing",
    "w:ind",
    "w:contextualSpacing",
    "w:mirrorIndents",
    "w:suppressOverlap",
    "w:jc",
    "w:textDirection",
    "w:textAlignment",
    "w:textboxTightWrap",
    "w:outlineLvl",
    "w:divId",
    "w:cnfStyle",
    "w:rPr",
    "w:sectPr",
    "w:pPrChange",
)
_PPR_ORDER_AFTER_SHD = _PPR_ORDER_AFTER_BDR[1:]
_PPR_ORDER_AFTER_BIDI = _PPR_ORDER_AFTER_BDR[10:]


def _set_paragraph_bidi(paragraph, *, rtl: bool) -> None:
    ppr = paragraph._p.get_or_add_pPr()
    existing = ppr.find(qn("w:bidi"))
    if rtl:
        if existing is not None:
            ppr.remove(existing)
        bidi = OxmlElement("w:bidi")
        bidi.set(qn("w:val"), "1")
        ppr.insert_element_before(bidi, *_PPR_ORDER_AFTER_BIDI)
    elif existing is not None:
        ppr.remove(existing)


def _set_paragraph_borders(paragraph, border_kind: str) -> None:
    if border_kind == "none":
        return
    ppr = paragraph._p.get_or_add_pPr()
    existing = ppr.find(qn("w:pBdr"))
    if existing is not None:
        ppr.remove(existing)
    pdr = OxmlElement("w:pBdr")
    sides: tuple[str, ...]
    if border_kind == "bottom":
        sides = ("bottom",)
    elif border_kind == "top_bottom":
        sides = ("top", "bottom")
    elif border_kind == "box":
        sides = ("top", "left", "bottom", "right")
    else:
        sides = ()
    for side in sides:
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "6" if side in {"top", "bottom"} else "4")
        el.set(qn("w:space"), "4")
        el.set(qn("w:color"), "262626")
        pdr.append(el)
    if len(pdr):
        ppr.insert_element_before(pdr, *_PPR_ORDER_AFTER_BDR)


def _set_paragraph_shading(paragraph, shading: str) -> None:
    if shading != "light_gray":
        return
    ppr = paragraph._p.get_or_add_pPr()
    existing = ppr.find(qn("w:shd"))
    if existing is not None:
        ppr.remove(existing)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), "F3F3F3")
    ppr.insert_element_before(shd, *_PPR_ORDER_AFTER_SHD)


def _set_cell_shading(cell, shading: str, *, fill_hex: str = "F2F2F2") -> None:
    if shading != "light_gray":
        return
    tcpr = cell._tc.get_or_add_tcPr()
    existing = tcpr.find(qn("w:shd"))
    if existing is not None:
        tcpr.remove(existing)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill_hex)
    tcpr.append(shd)


def _set_table_borders(table, border_map: Mapping[str, tuple[str, str, str]]) -> None:
    tbl_pr = table._tbl.tblPr
    existing = tbl_pr.find(qn("w:tblBorders"))
    if existing is not None:
        tbl_pr.remove(existing)
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        val, sz, color = border_map.get(side, ("nil", "0", "auto"))
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), val)
        if val != "nil":
            el.set(qn("w:sz"), sz)
            el.set(qn("w:space"), "0")
            el.set(qn("w:color"), color)
        borders.append(el)
    tbl_pr.append(borders)


def _set_cell_right_border(cell, *, val: str = "single", sz: str = "4", color: str = "B0B0B0") -> None:
    tcpr = cell._tc.get_or_add_tcPr()
    existing = tcpr.find(qn("w:tcBorders"))
    if existing is not None:
        tcpr.remove(existing)
    tc_bdr = OxmlElement("w:tcBorders")
    side_el = OxmlElement("w:right")
    side_el.set(qn("w:val"), val)
    side_el.set(qn("w:sz"), sz)
    side_el.set(qn("w:space"), "0")
    side_el.set(qn("w:color"), color)
    tc_bdr.append(side_el)
    tcpr.append(tc_bdr)


def _configure_table_grid(
    table,
    col_widths_twips: list[int],
    *,
    rtl: bool,
    cell_pad_h: int = 100,
    cell_pad_v: int = 60,
    force_ltr_in_rtl_section: bool = False,
) -> None:
    total_twips = sum(col_widths_twips)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    tbl_pr = table._tbl.tblPr

    for tag in ("w:tblW", "w:tblLayout", "w:bidiVisual", "w:tblCellMar"):
        existing = tbl_pr.find(qn(tag))
        if existing is not None:
            tbl_pr.remove(existing)

    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), str(total_twips))
    tbl_w.set(qn("w:type"), "dxa")
    tbl_pr.append(tbl_w)

    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tbl_pr.append(layout)

    if rtl:
        tbl_pr.append(OxmlElement("w:bidiVisual"))
    elif force_ltr_in_rtl_section:
        bv = OxmlElement("w:bidiVisual")
        bv.set(qn("w:val"), "0")
        tbl_pr.append(bv)

    cell_mar = OxmlElement("w:tblCellMar")
    for side, val in (("top", cell_pad_v), ("bottom", cell_pad_v), ("left", cell_pad_h), ("right", cell_pad_h)):
        m = OxmlElement(f"w:{side}")
        m.set(qn("w:w"), str(val))
        m.set(qn("w:type"), "dxa")
        cell_mar.append(m)
    tbl_pr.append(cell_mar)

    tbl_grid = table._tbl.tblGrid
    for old in list(tbl_grid):
        tbl_grid.remove(old)
    for w_tw in col_widths_twips:
        gc = OxmlElement("w:gridCol")
        gc.set(qn("w:w"), str(w_tw))
        tbl_grid.append(gc)

    for row in table.rows:
        for idx, width_tw in enumerate(col_widths_twips):
            if idx < len(row.cells):
                tc = row.cells[idx]._tc
                tcpr = tc.get_or_add_tcPr()
                old_w = tcpr.find(qn("w:tcW"))
                if old_w is not None:
                    tcpr.remove(old_w)
                tc_w = OxmlElement("w:tcW")
                tc_w.set(qn("w:w"), str(width_tw))
                tc_w.set(qn("w:type"), "dxa")
                tcpr.append(tc_w)


def _normalize_col_widths_twips(pcts: Sequence[int], col_count: int, total_twips: int) -> list[int]:
    if col_count <= 0:
        return []
    if len(pcts) == col_count and all(isinstance(v, (int, float)) and v > 0 for v in pcts):
        total_pct = float(sum(pcts)) or float(col_count)
        widths = [max(400, int(round(total_twips * (float(p) / total_pct)))) for p in pcts]
    else:
        base = max(400, total_twips // col_count)
        widths = [base] * col_count
    diff = total_twips - sum(widths)
    widths[-1] = max(400, widths[-1] + diff)
    return widths


def _apply_run_typography(run, *, font_name: str, size_pt: float, underline: bool = False, color: RGBColor | None = None) -> None:
    run.font.name = font_name
    run.font.size = Pt(size_pt)
    if underline:
        run.underline = True
    if color is not None:
        run.font.color.rgb = color
    rpr = run._r.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), font_name)
    half_pt = str(int(round(size_pt * 2)))
    for tag in ("w:sz", "w:szCs"):
        node = rpr.find(qn(tag))
        if node is None:
            node = OxmlElement(tag)
            rpr.append(node)
        node.set(qn("w:val"), half_pt)


_LONG_UNDERSCORE_RE = re.compile(r"_{20,}")


def _cap_signature_underscores(text: str) -> str:
    return _LONG_UNDERSCORE_RE.sub("_" * 34, text)


def _style_font_pair(font_preference: str, *, lang: TargetLang | str, archetype: str = "") -> tuple[str, dict[str, float]]:
    if _is_rtl_target_lang(lang):
        if archetype == "form_record":
            return ("Arial", {"title": 12.5, "heading": 11.5, "body": 10.5, "small": 9.0, "footnote": 8.0})
        if font_preference == "arial_11_5":
            return _FONT_MAP["arial_11_5"]
        return _FONT_MAP["arial_12_5"]
    if archetype == "citius_notification":
        return ("Arial", {"title": 11.5, "heading": 10.5, "body": 10.5, "small": 8.5, "footnote": 8.0})
    return _FONT_MAP.get(font_preference, _FONT_MAP["times_12"])


def _alignment_enum(align: str, *, rtl: bool, explicit_override: bool = False) -> WD_ALIGN_PARAGRAPH:
    if align == "center":
        return WD_ALIGN_PARAGRAPH.CENTER
    if align == "justify":
        return WD_ALIGN_PARAGRAPH.JUSTIFY
    if align == "right":
        return WD_ALIGN_PARAGRAPH.RIGHT
    if align == "left":
        if rtl and not explicit_override:
            return WD_ALIGN_PARAGRAPH.RIGHT
        return WD_ALIGN_PARAGRAPH.LEFT
    return WD_ALIGN_PARAGRAPH.RIGHT if rtl else WD_ALIGN_PARAGRAPH.LEFT


def _set_paragraph_alignment(
    paragraph,
    align: str,
    *,
    rtl: bool,
    explicit_override: bool = False,
) -> None:
    if rtl:
        eff = align if align in {"left", "right", "center", "justify"} else "right"
        if eff == "left" and not explicit_override:
            eff = "right"
        _set_rtl_visual_alignment(paragraph, eff)
        return
    paragraph.alignment = _alignment_enum(align, rtl=False, explicit_override=explicit_override)


_BULLET_PREFIX_RE = re.compile(r"^[•▪◦‣⁃\-–—*]\s*")


def _render_styled_paragraph(
    paragraph,
    spec: StyledParagraph,
    *,
    lang: TargetLang | str,
    strip_bidi_controls: bool,
    font_name: str,
    sizes_map: Mapping[str, float],
    in_table_cell: bool = False,
    compact: bool = False,
    allow_physical_left: bool = False,
    force_keep_with_next: bool = False,
) -> None:
    rtl = _is_rtl_target_lang(lang)
    _set_paragraph_bidi(paragraph, rtl=rtl)

    pfmt = paragraph.paragraph_format
    size_pt = sizes_map.get(spec.size_role, sizes_map["body"])
    plain_para_check = unwrap_internal_placeholders(spec.plain_text()).strip()
    effective_align = spec.align
    if (
        in_table_cell
        and effective_align == "justify"
        and any(len(tok) >= 18 for tok in plain_para_check.split())
    ):
        # Avoid severe word-stretching rivers when narrow table boxes contain long placeholder/URL tokens.
        effective_align = "right" if rtl else "left"
    _set_paragraph_alignment(paragraph, effective_align, rtl=rtl, explicit_override=allow_physical_left)

    if spec.item_type == "horizontal_rule":
        pfmt.space_before = Pt(0)
        pfmt.space_after = Pt(2)
        pfmt.line_spacing = Pt(2.0)
        if spec.keep_with_next or force_keep_with_next:
            pfmt.keep_with_next = True
        _set_paragraph_borders(paragraph, "bottom")
        r = paragraph.add_run("")
        _apply_run_typography(r, font_name=font_name, size_pt=1.0)
        return

    if spec.item_type == "divider_stars":
        _set_paragraph_alignment(paragraph, "center", rtl=rtl)
        pfmt.space_before = Pt(4)
        pfmt.space_after = Pt(4)
        pfmt.line_spacing = 1.0
        star_text = plain_para_check if (plain_para_check and all(ch in "* " for ch in plain_para_check)) else "* * *"
        r = paragraph.add_run(star_text)
        _apply_run_typography(r, font_name=font_name, size_pt=size_pt)
        return

    # Indentation
    if spec.indent_style == "first_line":
        indent_cm = spec.first_line_indent_cm if spec.first_line_indent_cm > 0 else 1.25
        pfmt.first_line_indent = Cm(indent_cm)
    elif spec.indent_style == "hanging":
        if in_table_cell:
            left_cm = spec.left_indent_cm if 0 < spec.left_indent_cm <= 0.7 else 0.55
            pfmt.left_indent = Cm(left_cm)
            pfmt.first_line_indent = Cm(-0.35)
        else:
            left_cm = spec.left_indent_cm if spec.left_indent_cm > 0 else 1.2
            pfmt.left_indent = Cm(left_cm)
            pfmt.first_line_indent = Cm(-0.55)
    elif spec.indent_style == "left_block":
        left_cm = spec.left_indent_cm if spec.left_indent_cm > 0 else 1.5
        pfmt.left_indent = Cm(left_cm)
    elif spec.indent_style == "right_block":
        pfmt.right_indent = Cm(spec.left_indent_cm if spec.left_indent_cm > 0 else 1.5)

    # Spacing tuned by role, container, and archetype density
    if in_table_cell:
        pfmt.space_before = Pt(0)
        pfmt.space_after = Pt(1.2 if compact else 2.2)
        pfmt.line_spacing = 1.04 if compact else 1.08
    elif spec.item_type in {"title", "heading_1", "heading_2"}:
        pfmt.space_before = Pt((4 if compact else 7) if spec.item_type != "title" else (2 if compact else 4))
        pfmt.space_after = Pt((3 if compact else 6) if spec.border == "bottom" else (2.5 if compact else 4))
        pfmt.line_spacing = 1.08 if compact else 1.12
        pfmt.keep_with_next = True
    elif spec.item_type == "callout_box":
        pfmt.space_before = Pt(3 if compact else 5)
        pfmt.space_after = Pt(3 if compact else 5)
        pfmt.line_spacing = 1.08 if compact else 1.12
        pfmt.keep_together = True
    elif spec.item_type == "signature_block":
        pfmt.space_before = Pt(4 if compact else 6)
        pfmt.space_after = Pt(2 if compact else 4)
        pfmt.line_spacing = 1.08 if compact else 1.12
        pfmt.keep_together = True
    elif spec.size_role == "footnote":
        pfmt.space_before = Pt(0)
        pfmt.space_after = Pt(1.5)
        pfmt.line_spacing = 1.05
        pfmt.widow_control = True
    else:
        pfmt.space_before = Pt(0)
        pfmt.space_after = Pt((2.5 if compact else 4) if spec.item_type in {"list_bullet", "list_number"} else (3.0 if compact else 5))
        pfmt.line_spacing = 1.08 if compact else 1.15

    if spec.keep_with_next or force_keep_with_next:
        pfmt.keep_with_next = True

    border = spec.border
    if spec.item_type == "callout_box" and border == "none":
        border = "box"
    _set_paragraph_borders(paragraph, border)
    _set_paragraph_shading(paragraph, spec.shading if spec.item_type != "callout_box" else (spec.shading if spec.shading != "none" else "light_gray"))

    pure_ltr_alnum_num_line = (
        rtl
        and bool(plain_para_check)
        and not any(_classify_directional_char(ch) == "rtl" for ch in plain_para_check)
        and any(ch.isdigit() for ch in plain_para_check)
        and any(ch.isalpha() for ch in plain_para_check)
    )

    runs_list = spec.effective_runs()
    if (
        spec.item_type == "list_bullet"
        and plain_para_check
        and not _BULLET_PREFIX_RE.match(plain_para_check)
    ):
        first_dir = next(
            (d for d in (_classify_directional_char(ch) for ch in plain_para_check) if d in {"rtl", "ltr"}),
            "",
        )
        bullet_text = f"• {_RLM}" if (rtl and first_dir == "ltr") else "• "
        bullet_run = paragraph.add_run(bullet_text)
        _apply_run_typography(bullet_run, font_name=font_name, size_pt=size_pt)
        if rtl:
            _set_rtl_run_props(bullet_run, bidi_lang="ar-SA")
    for run_idx, run_spec in enumerate(runs_list):
        run_text = run_spec.text.replace("\r\n", "\n").replace("\r", "\n")
        line_parts = run_text.split("\n")
        for part_idx, part_text in enumerate(line_parts):
            if part_idx > 0:
                br_run = paragraph.add_run("")
                _apply_run_typography(
                    br_run,
                    font_name=font_name,
                    size_pt=size_pt,
                    underline=run_spec.underline,
                )
                br_run.add_break()
            plain_part = unwrap_internal_placeholders(part_text)
            if not plain_part.strip():
                if (
                    len(line_parts) == 1
                    and rtl
                    and plain_part
                    and 0 < run_idx < len(runs_list) - 1
                    and unwrap_internal_placeholders(runs_list[run_idx - 1].text).strip()
                    and unwrap_internal_placeholders(runs_list[run_idx + 1].text).strip()
                    and not unwrap_internal_placeholders(runs_list[run_idx - 1].text)[-1].isspace()
                    and not unwrap_internal_placeholders(runs_list[run_idx + 1].text)[0].isspace()
                ):
                    start_idx = len(paragraph.runs)
                    _append_block_text(
                        paragraph,
                        " ",
                        lang=lang,
                        strip_bidi_controls=strip_bidi_controls,
                        bold=run_spec.bold or spec.item_type in {"title", "heading_1"},
                        italic=run_spec.italic,
                    )
                    for added in paragraph.runs[start_idx:]:
                        _apply_run_typography(
                            added,
                            font_name=font_name,
                            size_pt=size_pt,
                            underline=run_spec.underline,
                        )
                continue
            token_text = _prepare_structural_render_text(_cap_signature_underscores(part_text), rtl=rtl)
            if (
                rtl
                and part_idx == len(line_parts) - 1
                and run_idx + 1 < len(runs_list)
                and token_text.rstrip() == token_text
                and token_text.endswith("و")
                and (len(token_text) == 1 or token_text[-2] in " \t،,؛;(«\"")
            ):
                next_plain = unwrap_internal_placeholders(runs_list[run_idx + 1].text).lstrip()
                if next_plain and re.match(r"^[A-Za-zÀ-ÖØ-öø-ÿ]", next_plain):
                    token_text = f"{token_text} "
            segments_to_emit: list[tuple[str, bool]] = [(token_text, False)]
            if rtl:
                lead_len = len(token_text) - len(token_text.lstrip(" \t\u00a0"))
                trail_len = len(token_text) - len(token_text.rstrip(" \t\u00a0"))
                if (lead_len or trail_len) and lead_len + trail_len < len(token_text):
                    lead_ws = token_text[:lead_len]
                    trail_ws = token_text[len(token_text) - trail_len :] if trail_len else ""
                    core_text = token_text[lead_len : len(token_text) - trail_len] if trail_len else token_text[lead_len:]
                    core_plain = unwrap_internal_placeholders(core_text)
                    first_dir = next(
                        (c for c in (_classify_directional_char(ch) for ch in core_plain) if c in {"rtl", "ltr"}),
                        "",
                    )
                    last_dir = next(
                        (c for c in (_classify_directional_char(ch) for ch in reversed(core_plain)) if c in {"rtl", "ltr"}),
                        "",
                    )
                    split_lead = lead_ws if (lead_ws and first_dir == "ltr") else ""
                    split_trail = trail_ws if (trail_ws and last_dir == "ltr") else ""
                    if split_lead or split_trail:
                        middle = f"{'' if split_lead else lead_ws}{core_text}{'' if split_trail else trail_ws}"
                        segments_to_emit = []
                        if split_lead:
                            segments_to_emit.append((split_lead, True))
                        segments_to_emit.append((middle, False))
                        if split_trail:
                            segments_to_emit.append((split_trail, True))
            for seg_text, is_boundary_ws in segments_to_emit:
                start_idx = len(paragraph.runs)
                _append_block_text(
                    paragraph,
                    seg_text,
                    lang=lang,
                    strip_bidi_controls=strip_bidi_controls,
                    bold=run_spec.bold or spec.item_type in {"title", "heading_1"},
                    italic=run_spec.italic,
                )
                for added in paragraph.runs[start_idx:]:
                    _apply_run_typography(
                        added,
                        font_name=font_name,
                        size_pt=size_pt,
                        underline=run_spec.underline,
                    )
                    if not is_boundary_ws and pure_ltr_alnum_num_line and added.text and not added.text.startswith(_LRM):
                        added.text = f"{_LRM}{added.text.strip(_LRM)}{_LRM}"
                    if not is_boundary_ws:
                        _materialize_nobreak_hyphens(added)


def _insert_word_field(
    paragraph,
    field_name: str,
    *,
    font_name: str,
    size_pt: float,
    ltr_run: bool = False,
    initial_text: str = "1",
) -> None:
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    # Leave w:dirty unset: Microsoft Word evaluates layout PAGE/SECTIONPAGES fields
    # automatically, whereas w:dirty="true" triggers a blocking update-fields modal
    # dialog on Documents.Open during unattended PDF export.
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f" {field_name} "
    sep = OxmlElement("w:fldChar")
    sep.set(qn("w:fldCharType"), "separate")
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")

    for child in (begin, instr, sep):
        r = paragraph.add_run("")
        _apply_run_typography(r, font_name=font_name, size_pt=size_pt)
        r._r.append(child)
    val_run = paragraph.add_run(str(initial_text or "1"))
    _apply_run_typography(val_run, font_name=font_name, size_pt=size_pt)
    if ltr_run:
        _set_ltr_run_props(val_run)
    end_run = paragraph.add_run("")
    _apply_run_typography(end_run, font_name=font_name, size_pt=size_pt)
    end_run._r.append(end)


def _is_pure_ltr_slash_counter(template: str) -> bool:
    plain = unwrap_internal_placeholders(template).replace("{page}", "").replace("{total}", "")
    return "/" in plain and not any(_classify_directional_char(ch) == "rtl" for ch in plain)


def _add_footer_page_counter(
    paragraph,
    template: str,
    *,
    lang: TargetLang | str,
    strip_bidi_controls: bool,
    font_name: str,
    size_pt: float,
    use_section_pages: bool = False,
    total_initial_text: str = "1",
) -> None:
    rtl = _is_rtl_target_lang(lang)
    force_ltr_slash = rtl and _is_pure_ltr_slash_counter(template)
    if force_ltr_slash:
        _set_paragraph_bidi(paragraph, rtl=False)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    else:
        _set_paragraph_bidi(paragraph, rtl=rtl)
    total_field = "SECTIONPAGES" if use_section_pages else "NUMPAGES"
    parts = template.split("{page}")
    for p_idx, part in enumerate(parts):
        if p_idx > 0:
            _insert_word_field(paragraph, "PAGE", font_name=font_name, size_pt=size_pt, ltr_run=force_ltr_slash)
        sub_parts = part.split("{total}")
        for t_idx, sub in enumerate(sub_parts):
            if t_idx > 0:
                _insert_word_field(
                    paragraph,
                    total_field,
                    font_name=font_name,
                    size_pt=size_pt,
                    ltr_run=force_ltr_slash,
                    initial_text=total_initial_text,
                )
            if force_ltr_slash and sub:
                r = paragraph.add_run(unwrap_internal_placeholders(sub))
                _apply_run_typography(r, font_name=font_name, size_pt=size_pt, color=RGBColor(0x40, 0x40, 0x40))
                _set_ltr_run_props(r)
            elif unwrap_internal_placeholders(sub):
                start_idx = len(paragraph.runs)
                _append_block_text(paragraph, sub, lang=lang, strip_bidi_controls=strip_bidi_controls)
                for added in paragraph.runs[start_idx:]:
                    _apply_run_typography(added, font_name=font_name, size_pt=size_pt, color=RGBColor(0x40, 0x40, 0x40))


def _clear_header_footer_part(part) -> None:
    part.is_linked_to_previous = False
    for child in list(part._element):
        part._element.remove(child)
    part.add_paragraph()


_PAGE_COUNTER_FALLBACK_RE = re.compile(
    r"^([^\d]{0,24})(\d{1,3})(?:\s*(/|of|de|من)\s*(\d{1,3}))?([^\d]{0,16})$"
)


def _normalize_footer_counter_template(raw_tpl: str) -> str:
    clean = unwrap_internal_placeholders(raw_tpl or "").strip()
    if not clean:
        return ""
    if "{page}" in clean:
        return clean
    m = _PAGE_COUNTER_FALLBACK_RE.match(clean)
    if not m:
        return ""
    prefix, _p1, sep, g_total, suffix = m.groups()
    if sep is not None and g_total is not None:
        return f"{prefix}{{page}} {sep} {{total}}{suffix}".strip()
    return f"{prefix}{{page}}{suffix}".strip()


def _usable_header_crest(crest_asset: HeaderCrestAsset | None) -> HeaderCrestAsset | None:
    _ = crest_asset
    return None


_PT_INSTITUTION_GLOSS_RE = re.compile(
    r"\b(?:minist[eé]rio|tribunal|procuradoria|ju[ií]zo|rep[uú]blica|comarca|"
    r"pol[ií]cia|guarda|sec[cç][aã]o|dire[cç][aã]o|instituto|conservat[oó]ria)\b",
    re.IGNORECASE,
)
_TRAILING_PAREN_GLOSS_RE = re.compile(r"\s*\(([^()]{8,})\)\s*$")


def _clean_redundant_rtl_institution_gloss(line: str) -> str:
    """Strip redundant trailing parenthesized Portuguese institution names from Arabic header lines."""
    raw = str(line or "")
    match = _TRAILING_PAREN_GLOSS_RE.search(raw)
    if not match:
        return raw
    prefix_plain = sanitize_bidi_controls(unwrap_internal_placeholders(raw[: match.start()]))
    if not any("\u0600" <= ch <= "\u06ff" for ch in prefix_plain):
        return raw
    inner_plain = " ".join(sanitize_bidi_controls(unwrap_internal_placeholders(match.group(1))).split()).strip()
    if len(inner_plain.split()) < 3 or not _PT_INSTITUTION_GLOSS_RE.search(inner_plain):
        return raw
    return raw[: match.start()].rstrip()


def _render_stationery_header(
    section,
    header_spec: HeaderStationerySpec,
    *,
    crest_asset: HeaderCrestAsset | None,
    usable_width_twips: int,
    lang: TargetLang | str,
    strip_bidi_controls: bool,
    font_name: str,
    header_part=None,
) -> None:
    target_part = section.header if header_part is None else header_part
    _clear_header_footer_part(target_part)
    if not header_spec.present:
        return

    _ = crest_asset
    rtl = _is_rtl_target_lang(lang)
    center_lines = (
        [_clean_redundant_rtl_institution_gloss(ln) for ln in header_spec.center_institution_lines]
        if rtl
        else list(header_spec.center_institution_lines)
    )
    has_left_stamp = bool(header_spec.top_left_stamp_lines)
    has_center_block = bool(
        center_lines
        or header_spec.sub_line
    )

    if has_left_stamp and has_center_block:
        # Clear default paragraph only visually by keeping compact 1x3 layout table
        p0 = target_part.paragraphs[0]
        p0._element.getparent().remove(p0._element)
        widths = _normalize_col_widths_twips([25, 50, 25], 3, usable_width_twips)
        table = target_part.add_table(rows=1, cols=3, width=Pt(usable_width_twips / _MARGIN_TWIPS_PER_PT))
        _configure_table_grid(
            table,
            widths,
            rtl=False,
            cell_pad_h=40,
            cell_pad_v=10,
            force_ltr_in_rtl_section=rtl,
        )
        _set_table_borders(table, {})

        stamp_cell = table.cell(0, 0)
        stamp_cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
        for idx, line in enumerate(header_spec.top_left_stamp_lines):
            p = stamp_cell.paragraphs[0] if idx == 0 else stamp_cell.add_paragraph()
            _set_paragraph_bidi(p, rtl=rtl)
            _set_paragraph_alignment(p, "left", rtl=rtl, explicit_override=True)
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0.5)
            p.paragraph_format.line_spacing = 1.0
            if unwrap_internal_placeholders(line).strip():
                start_idx = len(p.runs)
                _append_block_text(p, _prepare_structural_render_text(line, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls)
                for added in p.runs[start_idx:]:
                    _apply_run_typography(added, font_name=font_name, size_pt=7.5, color=RGBColor(0x40, 0x40, 0x40))
                    _materialize_nobreak_hyphens(added)

        center_cell = table.cell(0, 1)
        center_cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
        need_first = True
        for idx, line in enumerate(center_lines):
            p = center_cell.paragraphs[0] if need_first else center_cell.add_paragraph()
            need_first = False
            _set_paragraph_bidi(p, rtl=rtl)
            _set_paragraph_alignment(p, "center", rtl=rtl)
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(1)
            p.paragraph_format.line_spacing = 1.05
            if unwrap_internal_placeholders(line).strip():
                start_idx = len(p.runs)
                _append_block_text(p, _prepare_structural_render_text(line, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls, bold=(idx == 0))
                for added in p.runs[start_idx:]:
                    _apply_run_typography(added, font_name=font_name, size_pt=10.5 if idx == 0 else 9.5)
                    _materialize_nobreak_hyphens(added)
        if header_spec.sub_line:
            p = center_cell.paragraphs[0] if need_first else center_cell.add_paragraph()
            _set_paragraph_bidi(p, rtl=rtl)
            _set_paragraph_alignment(p, "center", rtl=rtl)
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.05
            if unwrap_internal_placeholders(header_spec.sub_line).strip():
                start_idx = len(p.runs)
                _append_block_text(p, _prepare_structural_render_text(header_spec.sub_line, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls)
                for added in p.runs[start_idx:]:
                    _apply_run_typography(added, font_name=font_name, size_pt=9.0)
                    _materialize_nobreak_hyphens(added)
        return

    need_first = True
    for idx, line in enumerate(center_lines):
        p = target_part.paragraphs[0] if need_first else target_part.add_paragraph()
        need_first = False
        _set_paragraph_bidi(p, rtl=rtl)
        _set_paragraph_alignment(p, "center", rtl=rtl)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(1)
        if unwrap_internal_placeholders(line).strip():
            start_idx = len(p.runs)
            _append_block_text(p, _prepare_structural_render_text(line, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls, bold=(idx == 0))
            for added in p.runs[start_idx:]:
                _apply_run_typography(added, font_name=font_name, size_pt=10.5 if idx == 0 else 9.5)
                _materialize_nobreak_hyphens(added)
    if header_spec.sub_line:
        p = target_part.paragraphs[0] if need_first else target_part.add_paragraph()
        need_first = False
        _set_paragraph_bidi(p, rtl=rtl)
        _set_paragraph_alignment(p, "center", rtl=rtl)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(1)
        if unwrap_internal_placeholders(header_spec.sub_line).strip():
            start_idx = len(p.runs)
            _append_block_text(p, _prepare_structural_render_text(header_spec.sub_line, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls)
            for added in p.runs[start_idx:]:
                _apply_run_typography(added, font_name=font_name, size_pt=9.0)
                _materialize_nobreak_hyphens(added)
    for line in header_spec.top_left_stamp_lines:
        p = target_part.paragraphs[0] if need_first else target_part.add_paragraph()
        need_first = False
        _set_paragraph_bidi(p, rtl=rtl)
        _set_paragraph_alignment(p, "left", rtl=rtl, explicit_override=True)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0.5)
        if unwrap_internal_placeholders(line).strip():
            start_idx = len(p.runs)
            _append_block_text(p, _prepare_structural_render_text(line, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls)
            for added in p.runs[start_idx:]:
                _apply_run_typography(added, font_name=font_name, size_pt=8.0, color=RGBColor(0x40, 0x40, 0x40))
                _materialize_nobreak_hyphens(added)


def _render_continuation_panel_header(
    section,
    region: PageRegionSpec,
    *,
    usable_width_twips: int,
    lang: TargetLang | str,
    strip_bidi_controls: bool,
    font_name: str,
    sizes_map: Mapping[str, float],
) -> None:
    header_part = section.header
    _clear_header_footer_part(header_part)
    rtl = _is_rtl_target_lang(lang)
    p0 = header_part.paragraphs[0]
    p0._element.getparent().remove(p0._element)
    table = header_part.add_table(rows=1, cols=2, width=Pt(usable_width_twips / _MARGIN_TWIPS_PER_PT))
    widths = _normalize_col_widths_twips([region.left_width_pct, 100 - region.left_width_pct], 2, usable_width_twips)
    _configure_table_grid(table, widths, rtl=rtl, cell_pad_h=60, cell_pad_v=14)
    _set_table_borders(table, {"bottom": ("single", "4", "404040")})
    header_sizes = {**sizes_map, "body": min(sizes_map.get("small", 9.0), 9.0), "small": 8.5}
    for col_idx, items in ((0, region.left_items), (1, region.right_items)):
        cell = table.cell(0, col_idx)
        cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
        if not items:
            _set_paragraph_bidi(cell.paragraphs[0], rtl=rtl)
            continue
        allow_left = rtl and all(it.align == "left" for it in items) and col_idx == 1
        for p_idx, item in enumerate(items):
            p = cell.paragraphs[0] if p_idx == 0 else cell.add_paragraph()
            cloned = item.model_copy(update={"size_role": "small"})
            _render_styled_paragraph(
                p,
                cloned,
                lang=lang,
                strip_bidi_controls=strip_bidi_controls,
                font_name=font_name,
                sizes_map=header_sizes,
                in_table_cell=True,
                compact=True,
                allow_physical_left=allow_left,
            )


def _render_stationery_footer(
    section,
    footer_spec: FooterStationerySpec,
    *,
    lang: TargetLang | str,
    strip_bidi_controls: bool,
    font_name: str,
    footer_part=None,
    use_section_pages: bool = False,
    total_initial_text: str = "1",
) -> None:
    target_part = section.footer if footer_part is None else footer_part
    _clear_header_footer_part(target_part)
    if not footer_spec.present:
        return

    rtl = _is_rtl_target_lang(lang)
    need_first = True
    for line in footer_spec.court_contact_lines:
        p = target_part.paragraphs[0] if need_first else target_part.add_paragraph()
        need_first = False
        _set_paragraph_bidi(p, rtl=rtl)
        _set_paragraph_alignment(p, "center", rtl=rtl)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0.5)
        p.paragraph_format.line_spacing = 1.0
        if unwrap_internal_placeholders(line).strip():
            start_idx = len(p.runs)
            _append_block_text(p, _prepare_structural_render_text(line, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls)
            for added in p.runs[start_idx:]:
                _apply_run_typography(added, font_name=font_name, size_pt=8.0, color=RGBColor(0x40, 0x40, 0x40))
                _materialize_nobreak_hyphens(added)
    if footer_spec.legal_note:
        p = target_part.paragraphs[0] if need_first else target_part.add_paragraph()
        need_first = False
        _set_paragraph_bidi(p, rtl=rtl)
        _set_paragraph_alignment(p, "center", rtl=rtl)
        p.paragraph_format.space_before = Pt(0.5)
        p.paragraph_format.space_after = Pt(1)
        p.paragraph_format.line_spacing = 1.0
        if unwrap_internal_placeholders(footer_spec.legal_note).strip():
            start_idx = len(p.runs)
            _append_block_text(p, _prepare_structural_render_text(footer_spec.legal_note, rtl=rtl), lang=lang, strip_bidi_controls=strip_bidi_controls)
            for added in p.runs[start_idx:]:
                _apply_run_typography(added, font_name=font_name, size_pt=7.5, color=RGBColor(0x40, 0x40, 0x40))
                _materialize_nobreak_hyphens(added)
    counter_tpl = _normalize_footer_counter_template(footer_spec.page_counter_template)
    if counter_tpl and "{page}" in counter_tpl:
        p = target_part.paragraphs[0] if need_first else target_part.add_paragraph()
        _set_paragraph_bidi(p, rtl=rtl)
        _set_paragraph_alignment(p, "right" if not rtl else "left", rtl=rtl, explicit_override=True)
        p.paragraph_format.space_before = Pt(1)
        p.paragraph_format.space_after = Pt(0)
        _add_footer_page_counter(
            p,
            counter_tpl,
            lang=lang,
            strip_bidi_controls=strip_bidi_controls,
            font_name=font_name,
            size_pt=8.0,
            use_section_pages=use_section_pages,
            total_initial_text=total_initial_text,
        )


def _configure_structural_section(
    section,
    bundle: StructuralPageBundle,
    *,
    lang: TargetLang | str,
    different_first_page: bool = False,
    restart_page_numbering: bool = False,
) -> int:
    rtl = _is_rtl_target_lang(lang)
    doc = bundle.document
    section.page_width = Pt(bundle.width_pt)
    section.page_height = Pt(bundle.height_pt)
    section.different_first_page_header_footer = bool(different_first_page)

    if rtl:
        if section._sectPr.find(qn("w:bidi")) is None:
            section._sectPr.append(OxmlElement("w:bidi"))

    for node in list(section._sectPr.findall(qn("w:pgNumType"))):
        section._sectPr.remove(node)
    if restart_page_numbering:
        pg_num = OxmlElement("w:pgNumType")
        pg_num.set(qn("w:start"), "1")
        section._sectPr.append(pg_num)

    # Archetype-calibrated clean margins
    if doc.page_archetype == "citius_notification":
        left_pt = max(34.0, min(54.0, doc.margins_pt.left))
        right_pt = max(34.0, min(54.0, doc.margins_pt.right))
        top_pt = max(24.0, min(54.0, doc.margins_pt.top))
        bottom_pt = max(26.0, min(58.0, doc.margins_pt.bottom))
    elif doc.page_archetype == "form_record":
        left_pt = max(36.0, min(56.0, doc.margins_pt.left))
        right_pt = max(36.0, min(56.0, doc.margins_pt.right))
        min_form_top = 56.0 if (doc.header_stationery.present or different_first_page) else 28.0
        top_pt = max(min_form_top, min(86.0, max(doc.margins_pt.top, min_form_top)))
        bottom_pt = max(28.0, min(56.0, doc.margins_pt.bottom))
    else:
        left_pt = max(54.0, min(74.0, doc.margins_pt.left))
        right_pt = max(54.0, min(74.0, doc.margins_pt.right))
        bottom_pt = max(48.0, min(72.0, doc.margins_pt.bottom))
        if doc.header_stationery.present and (
            doc.header_stationery.center_institution_lines
            or doc.header_stationery.top_left_stamp_lines
            or doc.header_stationery.sub_line
        ):
            top_pt = max(72.0, min(116.0, max(doc.margins_pt.top, 88.0 if doc.header_stationery.top_left_stamp_lines else 76.0)))
        else:
            top_pt = max(46.0, min(78.0, doc.margins_pt.top))

    section.left_margin = Pt(left_pt)
    section.right_margin = Pt(right_pt)
    section.top_margin = Pt(top_pt)
    section.bottom_margin = Pt(bottom_pt)
    section.header_distance = Pt(12.0 if doc.page_archetype == "citius_notification" else 16.0)
    section.footer_distance = Pt(12.0 if doc.page_archetype == "citius_notification" else 16.0)

    usable_twips = max(2400, _pt_to_twips(bundle.width_pt - left_pt - right_pt))
    return usable_twips


def _add_slim_spacer(document: Document, *, font_name: str, space_after_pt: float) -> None:
    spacer = document.add_paragraph("")
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(space_after_pt)
    spacer.paragraph_format.line_spacing = Pt(2.0)
    _apply_run_typography(spacer.add_run(""), font_name=font_name, size_pt=1.0)


def _render_region(
    document: Document,
    region,
    *,
    usable_twips: int,
    lang: TargetLang | str,
    strip_bidi_controls: bool,
    font_name: str,
    sizes_map: Mapping[str, float],
    top_left_crest_asset: HeaderCrestAsset | None = None,
    compact: bool = False,
) -> None:
    rtl = _is_rtl_target_lang(lang)
    kind = region.kind
    pad_v = 28 if compact else 55

    if kind == "two_col_panel":
        bmap: dict[str, tuple[str, str, str]] = {}
        if region.border_style in {"top_bottom_rule", "top_bottom_only"}:
            bmap = {"top": ("single", "6", "404040"), "bottom": ("single", "6", "404040")}
        elif region.border_style == "outer_box":
            bmap = {s: ("single", "4", "404040") for s in ("top", "left", "bottom", "right")}
        elif region.border_style == "full_grid":
            bmap = {s: ("single", "4", "404040") for s in ("top", "left", "bottom", "right", "insideH", "insideV")}
        if region.vertical_divider and "insideV" not in bmap:
            bmap["insideV"] = ("single", "4", "BFBFBF")

        _ = top_left_crest_asset
        table = document.add_table(rows=1, cols=2)
        widths = _normalize_col_widths_twips([region.left_width_pct, 100 - region.left_width_pct], 2, usable_twips)
        _configure_table_grid(table, widths, rtl=rtl, cell_pad_h=95, cell_pad_v=pad_v)
        _set_table_borders(table, bmap)
        col_pairs = ((0, region.left_items), (1, region.right_items))

        right_col_idx = col_pairs[-1][0]
        for col_idx, items in col_pairs:
            cell = table.cell(0, col_idx)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
            if col_idx == 0 and region.border_style == "left_shaded_panel":
                _set_cell_shading(cell, "light_gray", fill_hex="F3F3F3")
                _set_cell_right_border(cell)
            if not items:
                p = cell.paragraphs[0]
                _set_paragraph_bidi(p, rtl=rtl)
                continue
            allow_left = rtl and col_idx == right_col_idx and all(it.align == "left" for it in items)
            for p_idx, item in enumerate(items):
                p = cell.paragraphs[0] if p_idx == 0 else cell.add_paragraph()
                _render_styled_paragraph(
                    p,
                    item,
                    lang=lang,
                    strip_bidi_controls=strip_bidi_controls,
                    font_name=font_name,
                    sizes_map=sizes_map,
                    in_table_cell=True,
                    compact=compact,
                    allow_physical_left=allow_left,
                )
        _add_slim_spacer(document, font_name=font_name, space_after_pt=2.0 if compact else 4.0)
        return

    if kind == "metadata_rule_band":
        cols = max(1, len(region.metadata_cells))
        table = document.add_table(rows=1, cols=cols)
        widths = _normalize_col_widths_twips(region.col_widths_pct, cols, usable_twips)
        _configure_table_grid(table, widths, rtl=rtl, cell_pad_h=90, cell_pad_v=pad_v)
        bmap = {
            "top": ("single", "6", "000000"),
            "bottom": ("single", "6", "000000"),
        }
        if region.border_style == "top_bottom_inside_v":
            bmap["insideV"] = ("single", "4", "595959")
        elif region.border_style == "full_grid":
            bmap = {s: ("single", "4", "000000") for s in ("top", "left", "bottom", "right", "insideH", "insideV")}
        _set_table_borders(table, bmap)
        for col_idx, cell_spec in enumerate(region.metadata_cells):
            cell = table.cell(0, col_idx)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            for p_idx, item in enumerate(cell_spec.paragraphs):
                p = cell.paragraphs[0] if p_idx == 0 else cell.add_paragraph()
                _render_styled_paragraph(
                    p,
                    item,
                    lang=lang,
                    strip_bidi_controls=strip_bidi_controls,
                    font_name=font_name,
                    sizes_map=sizes_map,
                    in_table_cell=True,
                    compact=compact,
                )
        _add_slim_spacer(document, font_name=font_name, space_after_pt=3.0 if compact else 5.0)
        return

    if kind == "table":
        rows = region.table_rows
        if not rows:
            return
        max_cols = max(sum(cell.col_span for cell in r.cells) for r in rows)
        if max_cols <= 0:
            return
        table = document.add_table(rows=len(rows), cols=max_cols)
        widths = _normalize_col_widths_twips(region.col_widths_pct, max_cols, usable_twips)
        _configure_table_grid(table, widths, rtl=rtl, cell_pad_h=85, cell_pad_v=pad_v)
        if region.border_style in {"none"}:
            _set_table_borders(table, {})
        elif region.border_style in {"top_bottom_only", "top_bottom_rule"}:
            _set_table_borders(table, {"top": ("single", "6", "262626"), "bottom": ("single", "6", "262626")})
        elif region.border_style == "outer_box":
            _set_table_borders(table, {s: ("single", "6", "262626") for s in ("top", "left", "bottom", "right")})
        else:
            _set_table_borders(table, {s: ("single", "4", "404040") for s in ("top", "left", "bottom", "right", "insideH", "insideV")})

        for r_idx, row_spec in enumerate(rows):
            tr = table.rows[r_idx]._tr
            trpr = tr.get_or_add_trPr()
            if trpr.find(qn("w:cantSplit")) is None:
                trpr.append(OxmlElement("w:cantSplit"))
            if region.header_row and r_idx == 0 and trpr.find(qn("w:tblHeader")) is None:
                trpr.append(OxmlElement("w:tblHeader"))
            col_cursor = 0
            for cell_spec in row_spec.cells:
                if col_cursor >= max_cols:
                    break
                span = min(cell_spec.col_span, max_cols - col_cursor)
                cell = table.cell(r_idx, col_cursor)
                if span > 1:
                    cell = cell.merge(table.cell(r_idx, col_cursor + span - 1))
                cell.vertical_alignment = WD_ALIGN_VERTICAL.TOP
                shading = "light_gray" if (cell_spec.shading == "light_gray" or (region.header_row and r_idx == 0)) else "none"
                _set_cell_shading(cell, shading, fill_hex="EDEDED" if (region.header_row and r_idx == 0) else "F3F3F3")
                for p_idx, item in enumerate(cell_spec.paragraphs):
                    p = cell.paragraphs[0] if p_idx == 0 else cell.add_paragraph()
                    if region.header_row and r_idx == 0 and item.item_type == "paragraph":
                        item.bold = True
                        for run in item.runs:
                            run.bold = True
                    _render_styled_paragraph(
                        p,
                        item,
                        lang=lang,
                        strip_bidi_controls=strip_bidi_controls,
                        font_name=font_name,
                        sizes_map=sizes_map,
                        in_table_cell=True,
                        compact=compact,
                    )
                col_cursor += span
        _add_slim_spacer(document, font_name=font_name, space_after_pt=2.5 if compact else 4.5)
        return

    # Default: flow_block
    flow_items = list(region.flow_items)
    footnote_keep_indices: set[int] = set()
    idx = 0
    while idx < len(flow_items):
        item = flow_items[idx]
        if (
            item.item_type == "horizontal_rule"
            and idx + 1 < len(flow_items)
            and flow_items[idx + 1].size_role == "footnote"
        ):
            footnote_keep_indices.add(idx)
            idx += 1
            continue
        if item.size_role == "footnote":
            end = idx + 1
            while end < len(flow_items) and flow_items[end].size_role == "footnote":
                end += 1
            if end - idx >= 2:
                footnote_keep_indices.add(idx)
                footnote_keep_indices.add(end - 2)
            idx = end
            continue
        idx += 1

    for idx, item in enumerate(flow_items):
        p = document.add_paragraph("")
        _render_styled_paragraph(
            p,
            item,
            lang=lang,
            strip_bidi_controls=strip_bidi_controls,
            font_name=font_name,
            sizes_map=sizes_map,
            in_table_cell=False,
            compact=compact,
            force_keep_with_next=(idx in footnote_keep_indices),
        )


def _group_sections(bundles: Sequence[StructuralPageBundle]) -> list[list[StructuralPageBundle]]:
    sections: list[list[StructuralPageBundle]] = []
    for idx, bundle in enumerate(bundles):
        if idx == 0 or bundle.document.document_starts_here:
            sections.append([bundle])
        else:
            sections[-1].append(bundle)
    return sections


def _looks_like_continuation_running_header(region) -> bool:
    if getattr(region, "kind", None) != "two_col_panel":
        return False
    if getattr(region, "border_style", "none") != "none":
        return False
    left_n = len(getattr(region, "left_items", []) or ())
    right_n = len(getattr(region, "right_items", []) or ())
    if not (1 <= left_n <= 4 and 1 <= right_n <= 4):
        return False
    total_chars = sum(
        len(p.plain_text().strip())
        for p in (*(region.left_items or ()), *(region.right_items or ()))
    )
    return 0 < total_chars <= 240


def _strip_leading_continuation_banner(regions: list, *, archetype: str) -> tuple[Any, list]:
    """Extract a leaked continuation top-of-page banner from flowing body regions."""
    if archetype != "form_record" or not regions:
        return None, regions
    first = regions[0]
    if not _looks_like_continuation_running_header(first):
        return None, regions
    remaining = list(regions[1:])
    if remaining and remaining[0].kind == "flow_block" and remaining[0].flow_items:
        items = list(remaining[0].flow_items)
        if items[0].item_type == "horizontal_rule":
            if len(items) == 1:
                remaining = remaining[1:]
            else:
                remaining[0] = remaining[0].model_copy(update={"flow_items": items[1:]})
    return first, remaining


_HEADER_CASE_CODE_RE = re.compile(r"\b\d{1,6}/\d{2}\.\d[A-Za-z0-9]{2,}\b")
_HEADER_NUMERIC_ID_RE = re.compile(r"(?<!\d)\d{5,}(?!\d)")
_RUNNING_HEADER_LABELED_ID_RE = re.compile(
    r"^\s*(?:القضية|رقم\s+القضية|الملف|رقم\s+الملف|المرجع|رقم\s+المرجع|"
    r"Processo|Proc\.?|Refer[êe]ncia|Ref\.?|Case|Reference|R[ée]f[ée]rence|NUIPC|NPP)\s*[:\-]\s*(.+?)\s*$",
    re.IGNORECASE,
)


def _extract_header_id_tokens(text: str, *, allow_four_digit: bool = False) -> set[str]:
    clean = " ".join(sanitize_bidi_controls(unwrap_internal_placeholders(text or "")).split()).strip()
    if not clean:
        return set()
    tokens = {m.upper() for m in _HEADER_CASE_CODE_RE.findall(clean)}
    tokens.update(_HEADER_NUMERIC_ID_RE.findall(clean))
    if allow_four_digit:
        tokens.update(re.findall(r"(?<!\d)\d{4,}(?!\d)", clean))
    return tokens


def _normalize_heading_cmp(text: str) -> str:
    clean = " ".join(sanitize_bidi_controls(unwrap_internal_placeholders(text or "")).split()).strip()
    clean = clean.rstrip(":").strip().casefold()
    return clean


def _strip_arabic_definite_article(text: str) -> str:
    words = text.split()
    if not words:
        return text
    stripped = [w[2:] if len(w) > 3 and w.startswith("ال") else w for w in words]
    return " ".join(stripped)


def _collect_section_header_context(
    lead: StructuralPageBundle,
    group: Sequence[StructuralPageBundle],
) -> tuple[set[str], set[str], set[str]]:
    seen_ids: set[str] = set()
    seen_lines: set[str] = set()
    seen_titles: set[str] = set()

    lead_hs = lead.document.header_stationery
    if lead_hs.present:
        for ln in (*(lead_hs.top_left_stamp_lines or ()), *(lead_hs.center_institution_lines or ()), lead_hs.sub_line):
            norm = _normalize_heading_cmp(ln)
            if norm:
                seen_lines.add(norm)
            seen_ids.update(_extract_header_id_tokens(ln, allow_four_digit=bool(_RUNNING_HEADER_LABELED_ID_RE.match(norm))))

    for reg_idx, reg in enumerate(lead.document.regions):
        if reg.kind == "metadata_rule_band":
            for cell in reg.metadata_cells:
                for p in cell.paragraphs:
                    txt = p.plain_text()
                    seen_ids.update(_extract_header_id_tokens(txt, allow_four_digit=True))
        elif reg.kind == "two_col_panel" and reg_idx == 0:
            for p in (*(reg.left_items or ()), *(reg.right_items or ())):
                txt = p.plain_text()
                seen_ids.update(_extract_header_id_tokens(txt, allow_four_digit=bool(_RUNNING_HEADER_LABELED_ID_RE.match(txt.strip()))))
        elif reg.kind == "flow_block":
            for f_idx, p in enumerate(reg.flow_items):
                if p.item_type == "title" or (p.item_type == "heading_1" and reg_idx <= 1 and f_idx == 0):
                    norm = _normalize_heading_cmp(p.plain_text())
                    if norm and len(norm.split()) <= 4:
                        seen_titles.add(norm)
                        seen_titles.add(_strip_arabic_definite_article(norm))

    for member in group[1:]:
        m_sub = getattr(member.document.header_stationery, "sub_line", "") or ""
        for part in m_sub.split("|"):
            norm = _normalize_heading_cmp(part)
            if norm and len(norm.split()) <= 4 and not any(ch.isdigit() for ch in norm):
                seen_titles.add(norm)
                seen_titles.add(_strip_arabic_definite_article(norm))

    return seen_ids, seen_titles, seen_lines


def _is_repeated_running_header_line(
    text: str,
    *,
    seen_ids: set[str],
    seen_titles: set[str],
    seen_lines: set[str],
) -> bool:
    plain = " ".join(sanitize_bidi_controls(unwrap_internal_placeholders(text or "")).split()).strip()
    if not plain or len(plain) > 90 or len(plain.split()) > 10:
        return False
    if "|" in plain:
        parts = [part.strip() for part in plain.split("|") if part.strip()]
        if len(parts) >= 2 and all(
            _is_repeated_running_header_line(part, seen_ids=seen_ids, seen_titles=seen_titles, seen_lines=seen_lines)
            for part in parts
        ):
            return True
    labeled = _RUNNING_HEADER_LABELED_ID_RE.match(plain)
    if labeled:
        ids = _extract_header_id_tokens(labeled.group(1), allow_four_digit=True)
        return bool(ids and seen_ids and ids.issubset(seen_ids))
    norm = _normalize_heading_cmp(plain)
    if not norm:
        return False
    if norm in seen_lines:
        return True
    if len(norm.split()) <= 4 and not plain.endswith((".", "!", "؟", "?")):
        if norm in seen_titles or _strip_arabic_definite_article(norm) in seen_titles:
            return True
    return False


def _strip_leading_continuation_running_headers(
    regions: list,
    *,
    seen_ids: set[str],
    seen_titles: set[str],
    seen_lines: set[str],
) -> list:
    if not regions or not (seen_ids or seen_titles or seen_lines):
        return regions
    remaining = list(regions)
    dropped_any = False
    while remaining:
        head = remaining[0]
        if head.kind == "metadata_rule_band":
            band_text = " ".join(p.plain_text() for c in head.metadata_cells for p in c.paragraphs)
            band_ids = _extract_header_id_tokens(band_text, allow_four_digit=True)
            if band_ids and band_ids.issubset(seen_ids):
                remaining.pop(0)
                dropped_any = True
                continue
            break
        if head.kind != "flow_block":
            break
        items = list(head.flow_items)
        idx = 0
        while idx < len(items):
            item = items[idx]
            if item.item_type == "horizontal_rule" and dropped_any:
                idx += 1
                continue
            if _is_repeated_running_header_line(
                item.plain_text(),
                seen_ids=seen_ids,
                seen_titles=seen_titles,
                seen_lines=seen_lines,
            ):
                idx += 1
                dropped_any = True
                continue
            break
        if idx == 0:
            break
        if idx >= len(items):
            remaining.pop(0)
            continue
        remaining[0] = head.model_copy(update={"flow_items": items[idx:]})
        break
    return remaining


def _filter_continuation_stamp_lines(
    lines: Sequence[str],
    *,
    seen_ids: set[str],
    seen_titles: set[str],
    seen_lines: set[str],
) -> list[str]:
    return [
        ln
        for ln in (lines or ())
        if ln.strip()
        and not _is_repeated_running_header_line(
            ln,
            seen_ids=seen_ids,
            seen_titles=seen_titles,
            seen_lines=seen_lines,
        )
    ]


def _pick_recurring_section_footer(
    lead: StructuralPageBundle,
    group: Sequence[StructuralPageBundle],
) -> FooterStationerySpec:
    footer_spec = lead.document.footer_stationery
    if footer_spec.present:
        return footer_spec
    rec_contacts: list[str] = []
    rec_counter = ""
    note_counts: dict[str, int] = {}
    note_raw_by_norm: dict[str, str] = {}
    for member in group:
        m_ftr = member.document.footer_stationery
        if not m_ftr.present:
            continue
        if not rec_contacts and m_ftr.court_contact_lines:
            rec_contacts = [ln for ln in m_ftr.court_contact_lines if ln.strip()]
        if not rec_counter and (m_ftr.page_counter_template or "").strip():
            rec_counter = m_ftr.page_counter_template
        norm_note = " ".join((m_ftr.legal_note or "").split()).strip()
        if norm_note:
            note_counts[norm_note] = note_counts.get(norm_note, 0) + 1
            note_raw_by_norm.setdefault(norm_note, m_ftr.legal_note)
    rec_note = ""
    for norm_note, count in note_counts.items():
        if count >= 2:
            rec_note = note_raw_by_norm[norm_note]
            break
    if rec_contacts or rec_counter or rec_note:
        return FooterStationerySpec(
            present=True,
            court_contact_lines=rec_contacts,
            page_counter_template=rec_counter,
            legal_note=rec_note,
        )
    return footer_spec


def _normalize_section_page_seams(
    group: Sequence[StructuralPageBundle],
    regions_by_member: dict[int, list],
) -> None:
    """Merge obvious cross-page mid-sentence continuation paragraphs & harmonize list indents."""
    if len(group) <= 1:
        return
    # Clone region lists once per member before structural cross-page normalization.
    working: list[list] = [
        list(regions_by_member.get(idx, member.document.regions))
        for idx, member in enumerate(group)
    ]

    # Harmonize hanging list_number left_indent_cm across section members when minor drift occurs.
    indent_counts: dict[float, int] = {}
    for member_regions in working:
        for reg in member_regions:
            if reg.kind == "flow_block":
                for item in reg.flow_items:
                    if item.item_type == "list_number" and item.indent_style == "hanging" and item.left_indent_cm > 0:
                        val = round(float(item.left_indent_cm), 2)
                        indent_counts[val] = indent_counts.get(val, 0) + 1
    modal_indent = max(indent_counts.items(), key=lambda kv: (kv[1], kv[0]))[0] if indent_counts else None
    if modal_indent is not None:
        for m_idx, member_regions in enumerate(working):
            updated_regs = []
            changed = False
            for reg in member_regions:
                if reg.kind == "flow_block":
                    new_items = []
                    reg_changed = False
                    for item in reg.flow_items:
                        if (
                            item.item_type == "list_number"
                            and item.indent_style == "hanging"
                            and round(float(item.left_indent_cm), 2) != modal_indent
                        ):
                            new_items.append(item.model_copy(update={"left_indent_cm": modal_indent}))
                            reg_changed = True
                        else:
                            new_items.append(item)
                    if reg_changed:
                        updated_regs.append(reg.model_copy(update={"flow_items": new_items}))
                        changed = True
                    else:
                        updated_regs.append(reg)
                else:
                    updated_regs.append(reg)
            if changed:
                working[m_idx] = updated_regs

    # Merge cross-page mid-sentence continuation fragments within the same document section.
    for m_idx in range(1, len(group)):
        if not group[m_idx].document.continuation_from_previous:
            continue
        prev_regs = working[m_idx - 1]
        cur_regs = working[m_idx]
        if not prev_regs or not cur_regs:
            continue
        prev_last_flow_idx = next(
            (i for i in range(len(prev_regs) - 1, -1, -1) if prev_regs[i].kind == "flow_block" and prev_regs[i].flow_items),
            None,
        )
        cur_first_flow_idx = next(
            (i for i, r in enumerate(cur_regs) if r.kind == "flow_block" and r.flow_items),
            None,
        )
        if prev_last_flow_idx is None or cur_first_flow_idx is None:
            continue
        # Only stitch if there are no intervening non-flow regions between tail paragraph and head paragraph.
        if prev_last_flow_idx != len(prev_regs) - 1 or cur_first_flow_idx != 0:
            continue
        tail_reg = prev_regs[prev_last_flow_idx]
        head_reg = cur_regs[cur_first_flow_idx]
        tail_para = tail_reg.flow_items[-1]
        head_para = head_reg.flow_items[0]
        if tail_para.item_type != "paragraph" or head_para.item_type != "paragraph":
            continue
        if tail_para.indent_style == "hanging" or head_para.indent_style == "hanging":
            continue
        tail_plain = unwrap_internal_placeholders(tail_para.plain_text()).strip()
        head_plain = unwrap_internal_placeholders(head_para.plain_text()).strip()
        if not tail_plain or not head_plain:
            continue
        if _TERMINAL_PUNCT_RE.search(tail_plain) or _CONTINUATION_LIST_OR_HEADING_RE.match(head_plain):
            continue

        tail_runs = [r.model_copy() for r in tail_para.effective_runs()]
        head_runs = [r.model_copy() for r in head_para.effective_runs()]
        if not tail_runs or not head_runs:
            continue
        if not tail_runs[-1].text.endswith((" ", "\t")) and not head_runs[0].text.startswith((" ", "\t")):
            head_runs[0] = head_runs[0].model_copy(update={"text": f" {head_runs[0].text.lstrip()}"})
        merged_tail = tail_para.model_copy(update={"text": "", "runs": [*tail_runs, *head_runs]})
        new_tail_items = [*tail_reg.flow_items[:-1], merged_tail]
        prev_regs[prev_last_flow_idx] = tail_reg.model_copy(update={"flow_items": new_tail_items})
        remaining_head_items = list(head_reg.flow_items[1:])
        if remaining_head_items:
            cur_regs[cur_first_flow_idx] = head_reg.model_copy(update={"flow_items": remaining_head_items})
        else:
            cur_regs.pop(cur_first_flow_idx)

    for idx, regs in enumerate(working):
        regions_by_member[idx] = regs


def assemble_structural_docx(
    bundles: Sequence[StructuralPageBundle],
    output_path: Path,
    *,
    lang: TargetLang | str,
    page_breaks: bool = True,
    strip_bidi_controls: bool = True,
    stats: dict[str, int] | None = None,
    verify_readable: bool = True,
) -> Path:
    """Assemble validated PageStructuralDocument bundles into a high-fidelity editable Word DOCX."""
    if not bundles:
        raise ValueError("Cannot assemble structural DOCX from empty page list.")

    document = Document()
    sections_groups = _group_sections(bundles)

    for sec_idx, group in enumerate(sections_groups):
        lead = group[0]
        section = document.sections[0] if sec_idx == 0 else document.add_section(WD_SECTION_START.NEW_PAGE)
        font_name, sizes_map = _style_font_pair(
            lead.document.font_preference,
            lang=lang,
            archetype=lead.document.page_archetype,
        )

        # Pick strongest stationery specs within this document section (logos/crests are never embedded)
        header_spec = lead.document.header_stationery
        crest_asset = None
        if not header_spec.present:
            for member in group:
                if member.document.header_stationery.present:
                    header_spec = member.document.header_stationery
                    break
        footer_spec = _pick_recurring_section_footer(lead, group)
        seen_header_ids, seen_running_titles, seen_header_lines = _collect_section_header_context(lead, group)
        filtered_stamp_lines_by_member: dict[int, list[str]] = {}

        cont_header_spec: HeaderStationerySpec | None = None
        cont_footer_spec: FooterStationerySpec | None = None
        cont_banner_region = None
        stripped_regions_by_member: dict[int, list] = {}
        has_page1_only_footer_note = False
        if len(group) > 1:
            lead_legal_note = " ".join((footer_spec.legal_note or "").split()).strip()
            if footer_spec.present and lead_legal_note:
                cont_same_note = all(
                    " ".join((m.document.footer_stationery.legal_note or "").split()).strip() == lead_legal_note
                    for m in group[1:]
                )
                if not cont_same_note:
                    has_page1_only_footer_note = True
                    cont_footer_spec = footer_spec.model_copy(update={"legal_note": ""})
            for member_idx, member in enumerate(group[1:], start=1):
                kept = list(member.document.regions)
                regions_changed = False
                if (
                    lead.document.page_archetype == "form_record"
                    and member.document.continuation_from_previous
                ):
                    extracted, kept_after_banner = _strip_leading_continuation_banner(
                        kept,
                        archetype=lead.document.page_archetype,
                    )
                    if extracted is not None:
                        kept = kept_after_banner
                        regions_changed = True
                        if cont_banner_region is None:
                            cont_banner_region = extracted
                if member.document.continuation_from_previous:
                    kept_after_hdr = _strip_leading_continuation_running_headers(
                        kept,
                        seen_ids=seen_header_ids,
                        seen_titles=seen_running_titles,
                        seen_lines=seen_header_lines,
                    )
                    if kept_after_hdr != kept:
                        kept = kept_after_hdr
                        regions_changed = True
                if regions_changed:
                    stripped_regions_by_member[member_idx] = kept

                raw_stamp_lines = list(member.document.header_stationery.top_left_stamp_lines or ())
                kept_stamp_lines = (
                    _filter_continuation_stamp_lines(
                        raw_stamp_lines,
                        seen_ids=seen_header_ids,
                        seen_titles=seen_running_titles,
                        seen_lines=seen_header_lines,
                    )
                    if member.document.continuation_from_previous
                    else [ln for ln in raw_stamp_lines if ln.strip()]
                )
                filtered_stamp_lines_by_member[member_idx] = kept_stamp_lines

                if cont_header_spec is None:
                    m_hs = member.document.header_stationery
                    if m_hs.present and (
                        bool(header_spec.top_left_stamp_lines) != bool(kept_stamp_lines)
                        or m_hs.style != header_spec.style
                    ):
                        if (
                            header_spec.present
                            and m_hs.style == header_spec.style
                            and bool(header_spec.top_left_stamp_lines)
                            and not kept_stamp_lines
                        ):
                            cont_header_spec = header_spec.model_copy(update={"top_left_stamp_lines": []})
                        else:
                            cont_header_spec = m_hs.model_copy(update={"top_left_stamp_lines": kept_stamp_lines})
            if (
                cont_header_spec is None
                and has_page1_only_footer_note
                and header_spec.present
                and any(m.document.header_stationery.present for m in group[1:])
            ):
                cont_header_spec = header_spec.model_copy(update={"top_left_stamp_lines": []}) if header_spec.top_left_stamp_lines else header_spec

        different_first_page = bool(
            len(group) > 1
            and (
                cont_banner_region is not None
                or cont_header_spec is not None
                or has_page1_only_footer_note
                or (
                    lead.document.page_archetype == "form_record"
                    and header_spec.present
                    and any(not m.document.header_stationery.present for m in group[1:])
                )
            )
        )

        use_section_pages = len(sections_groups) > 1
        usable_twips = _configure_structural_section(
            section,
            lead,
            lang=lang,
            different_first_page=different_first_page,
            restart_page_numbering=(sec_idx > 0),
        )

        prev_body_element_ids = {id(child) for child in document._element.body}
        seen_meta_signatures: set[str] = set()
        rendered_cont_hdr_spec = (
            cont_header_spec
            if different_first_page and cont_header_spec is not None
            else (None if different_first_page else header_spec)
        )
        rendered_cont_hdr_norms: set[str] = set()
        if rendered_cont_hdr_spec is not None and rendered_cont_hdr_spec.present:
            for ln in (
                *(rendered_cont_hdr_spec.center_institution_lines or ()),
                rendered_cont_hdr_spec.sub_line,
            ):
                norm = _normalize_heading_cmp(ln)
                if norm:
                    rendered_cont_hdr_norms.add(norm)
        rendered_cont_ftr_spec = cont_footer_spec if (different_first_page and cont_footer_spec is not None) else footer_spec
        rendered_cont_ftr_norms: set[str] = set()
        for ftr_src in (footer_spec, rendered_cont_ftr_spec):
            if ftr_src is not None and ftr_src.present:
                for ln in (ftr_src.court_contact_lines or ()):
                    norm = _normalize_heading_cmp(ln)
                    if norm:
                        rendered_cont_ftr_norms.add(norm)
        _normalize_section_page_seams(group, stripped_regions_by_member)
        for member_idx, bundle in enumerate(group):
            if member_idx > 0 and page_breaks:
                prev_doc = group[member_idx - 1].document
                cur_doc = bundle.document
                # Allow running prose/forms with continuation_from_previous=True to flow smoothly
                # across Word page boundaries unless archetype switches or explicit fresh sub-page starts.
                should_break = (
                    not cur_doc.continuation_from_previous
                    or cur_doc.page_archetype != prev_doc.page_archetype
                )
                if should_break:
                    document.add_page_break()
            regions_for_member = stripped_regions_by_member.get(member_idx, bundle.document.regions)
            if member_idx > 0 and bundle.document.header_stationery.present:
                member_body_cmp = " ".join(
                    sanitize_bidi_controls(unwrap_internal_placeholders(p.plain_text()))
                    for reg in regions_for_member
                    for p in (
                        list(reg.flow_items)
                        if reg.kind == "flow_block"
                        else (
                            list(reg.left_items) + list(reg.right_items)
                            if reg.kind == "two_col_panel"
                            else [cp for c in reg.metadata_cells for cp in c.paragraphs]
                            if reg.kind == "metadata_rule_band"
                            else [tp for r in reg.table_rows for c in r.cells for tp in c.paragraphs]
                        )
                    )
                ).casefold()
                novel_hdr_lines: list[str] = []
                hdr_candidates: list[tuple[bool, str]] = [
                    (False, ln) for ln in (bundle.document.header_stationery.center_institution_lines or ())
                ]
                if bundle.document.header_stationery.sub_line:
                    hdr_candidates.append((True, bundle.document.header_stationery.sub_line))
                for is_sub_line, raw_hdr_ln in hdr_candidates:
                    if not str(raw_hdr_ln or "").strip():
                        continue
                    norm_ln = _normalize_heading_cmp(raw_hdr_ln)
                    plain_ln = " ".join(
                        sanitize_bidi_controls(unwrap_internal_placeholders(raw_hdr_ln)).split()
                    ).strip()
                    if not norm_ln or not plain_ln:
                        continue
                    if norm_ln in rendered_cont_hdr_norms or norm_ln in seen_header_lines:
                        continue
                    # Page-2+ sub_line entries are added to seen_titles by _collect_section_header_context
                    # solely to strip repeated sub_lines from body flow; never treat a novel sub_line as repeated here.
                    if not is_sub_line and _is_repeated_running_header_line(
                        raw_hdr_ln,
                        seen_ids=seen_header_ids,
                        seen_titles=seen_running_titles,
                        seen_lines=seen_header_lines,
                    ):
                        continue
                    ln_ids = _extract_header_id_tokens(raw_hdr_ln, allow_four_digit=True)
                    if is_sub_line and ln_ids and ln_ids.issubset(seen_header_ids):
                        continue
                    if plain_ln.casefold() in member_body_cmp:
                        continue
                    novel_hdr_lines.append(raw_hdr_ln)
                    seen_header_lines.add(norm_ln)
                    seen_header_ids.update(ln_ids)
                if novel_hdr_lines:
                    novel_hdr_block = PageRegionSpec(
                        kind="flow_block",
                        flow_items=[
                            StyledParagraph(
                                text=ln,
                                item_type="paragraph",
                                align="center",
                                border="none",
                                size_role="small",
                            )
                            for ln in novel_hdr_lines
                        ],
                    )
                    _render_region(
                        document,
                        novel_hdr_block,
                        usable_twips=usable_twips,
                        lang=lang,
                        strip_bidi_controls=strip_bidi_controls,
                        font_name=font_name,
                        sizes_map=sizes_map,
                        top_left_crest_asset=None,
                        compact=True,
                    )
            for region in regions_for_member:
                if region.kind == "metadata_rule_band":
                    sig = "|".join(
                        " ".join(p.plain_text().split())
                        for c in region.metadata_cells
                        for p in c.paragraphs
                    )
                    band_ids = _extract_header_id_tokens(sig, allow_four_digit=True)
                    if (
                        member_idx > 0
                        and bundle.document.continuation_from_previous
                        and (
                            (sig and sig in seen_meta_signatures)
                            or (band_ids and band_ids.issubset(seen_header_ids))
                        )
                    ):
                        continue
                    if sig:
                        seen_meta_signatures.add(sig)
                        seen_header_ids.update(band_ids)
                _render_region(
                    document,
                    region,
                    usable_twips=usable_twips,
                    lang=lang,
                    strip_bidi_controls=strip_bidi_controls,
                    font_name=font_name,
                    sizes_map=sizes_map,
                    top_left_crest_asset=None,
                    compact=(bundle.document.page_archetype in {"citius_notification", "form_record"}),
                )
            if member_idx > 0:
                lead_stamp = tuple(" ".join(s.split()) for s in (header_spec.top_left_stamp_lines or []) if " ".join(s.split()))
                member_stamp_lines = filtered_stamp_lines_by_member.get(
                    member_idx,
                    [ln for ln in (bundle.document.header_stationery.top_left_stamp_lines or []) if ln.strip()],
                )
                m_stamp = tuple(" ".join(s.split()) for s in member_stamp_lines if " ".join(s.split()))
                if m_stamp and m_stamp != lead_stamp:
                    stamp_block = PageRegionSpec(
                        kind="flow_block",
                        flow_items=[
                            StyledParagraph(
                                text=line,
                                item_type="paragraph",
                                align="left" if not _is_rtl_target_lang(lang) else "right",
                                border="box" if idx == 0 and len(m_stamp) == 1 else "none",
                                size_role="footnote",
                            )
                            for idx, line in enumerate(member_stamp_lines)
                        ],
                    )
                    _render_region(
                        document,
                        stamp_block,
                        usable_twips=usable_twips,
                        lang=lang,
                        strip_bidi_controls=strip_bidi_controls,
                        font_name=font_name,
                        sizes_map=sizes_map,
                        top_left_crest_asset=None,
                        compact=True,
                    )
                lead_note_norm = " ".join((footer_spec.legal_note or "").split()).strip()
                m_note_norm = " ".join((bundle.document.footer_stationery.legal_note or "").split()).strip()
                m_note_plain = " ".join(
                    sanitize_bidi_controls(unwrap_internal_placeholders(m_note_norm)).split()
                ).strip()
                already_in_member_body = False
                if m_note_plain:
                    for reg in regions_for_member:
                        paras = (
                            list(reg.flow_items)
                            if reg.kind == "flow_block"
                            else (
                                list(reg.left_items) + list(reg.right_items)
                                if reg.kind == "two_col_panel"
                                else [p for c in reg.metadata_cells for p in c.paragraphs]
                                if reg.kind == "metadata_rule_band"
                                else [p for r in reg.table_rows for c in r.cells for p in c.paragraphs]
                            )
                        )
                        for p in paras:
                            p_plain = " ".join(sanitize_bidi_controls(unwrap_internal_placeholders(p.plain_text())).split()).strip()
                            if m_note_plain in p_plain:
                                already_in_member_body = True
                                break
                        if already_in_member_body:
                            break
                if m_note_norm and m_note_norm != lead_note_norm and not already_in_member_body:
                    note_block = PageRegionSpec(
                        kind="flow_block",
                        flow_items=[
                            StyledParagraph(
                                text=bundle.document.footer_stationery.legal_note,
                                item_type="paragraph",
                                align="center",
                                border="none",
                                size_role="footnote",
                            )
                        ],
                    )
                    _render_region(
                        document,
                        note_block,
                        usable_twips=usable_twips,
                        lang=lang,
                        strip_bidi_controls=strip_bidi_controls,
                        font_name=font_name,
                        sizes_map=sizes_map,
                        top_left_crest_asset=None,
                        compact=True,
                    )
                if bundle.document.footer_stationery.present and bundle.document.footer_stationery.court_contact_lines:
                    novel_ftr_lines: list[str] = []
                    for raw_ftr_ln in bundle.document.footer_stationery.court_contact_lines:
                        if not str(raw_ftr_ln or "").strip():
                            continue
                        norm_ftr = _normalize_heading_cmp(raw_ftr_ln)
                        plain_ftr = " ".join(
                            sanitize_bidi_controls(unwrap_internal_placeholders(raw_ftr_ln)).split()
                        ).strip()
                        if not norm_ftr or norm_ftr in rendered_cont_ftr_norms:
                            continue
                        already_present = any(
                            plain_ftr.casefold()
                            in " ".join(sanitize_bidi_controls(unwrap_internal_placeholders(p.plain_text())).split()).strip().casefold()
                            for reg in regions_for_member
                            for p in (
                                list(reg.flow_items)
                                if reg.kind == "flow_block"
                                else (
                                    list(reg.left_items) + list(reg.right_items)
                                    if reg.kind == "two_col_panel"
                                    else [cp for c in reg.metadata_cells for cp in c.paragraphs]
                                    if reg.kind == "metadata_rule_band"
                                    else [tp for r in reg.table_rows for c in r.cells for tp in c.paragraphs]
                                )
                            )
                        )
                        if already_present:
                            continue
                        novel_ftr_lines.append(raw_ftr_ln)
                        rendered_cont_ftr_norms.add(norm_ftr)
                    if novel_ftr_lines:
                        ftr_block = PageRegionSpec(
                            kind="flow_block",
                            flow_items=[
                                StyledParagraph(
                                    text=ln,
                                    item_type="paragraph",
                                    align="center",
                                    border="none",
                                    size_role="footnote",
                                )
                                for ln in novel_ftr_lines
                            ],
                        )
                        _render_region(
                            document,
                            ftr_block,
                            usable_twips=usable_twips,
                            lang=lang,
                            strip_bidi_controls=strip_bidi_controls,
                            font_name=font_name,
                            sizes_map=sizes_map,
                            top_left_crest_asset=None,
                            compact=True,
                        )

        section_body_elements = [
            child
            for child in document._element.body
            if child.tag != qn("w:sectPr") and id(child) not in prev_body_element_ids
        ]
        estimated_section_pages = _estimate_generated_section_pages(
            section_body_elements,
            usable_width_pt=usable_twips / _MARGIN_TWIPS_PER_PT,
            usable_height_pt=max(
                120.0,
                float(section.page_height.pt) - float(section.top_margin.pt) - float(section.bottom_margin.pt),
            ),
        )
        total_initial_text = str(estimated_section_pages)

        if different_first_page:
            _render_stationery_header(
                section,
                header_spec,
                crest_asset=crest_asset,
                usable_width_twips=usable_twips,
                lang=lang,
                strip_bidi_controls=strip_bidi_controls,
                font_name=font_name,
                header_part=section.first_page_header,
            )
            if cont_banner_region is not None:
                _render_continuation_panel_header(
                    section,
                    cont_banner_region,
                    usable_width_twips=usable_twips,
                    lang=lang,
                    strip_bidi_controls=strip_bidi_controls,
                    font_name=font_name,
                    sizes_map=sizes_map,
                )
            elif cont_header_spec is not None:
                _render_stationery_header(
                    section,
                    cont_header_spec,
                    crest_asset=crest_asset if cont_header_spec.center_crest_present else None,
                    usable_width_twips=usable_twips,
                    lang=lang,
                    strip_bidi_controls=strip_bidi_controls,
                    font_name=font_name,
                    header_part=section.header,
                )
            else:
                _clear_header_footer_part(section.header)
            _render_stationery_footer(
                section,
                footer_spec,
                lang=lang,
                strip_bidi_controls=strip_bidi_controls,
                font_name=font_name,
                footer_part=section.first_page_footer,
                use_section_pages=use_section_pages,
                total_initial_text=total_initial_text,
            )
            _render_stationery_footer(
                section,
                cont_footer_spec if cont_footer_spec is not None else footer_spec,
                lang=lang,
                strip_bidi_controls=strip_bidi_controls,
                font_name=font_name,
                footer_part=section.footer,
                use_section_pages=use_section_pages,
                total_initial_text=total_initial_text,
            )
        else:
            _render_stationery_header(
                section,
                header_spec,
                crest_asset=crest_asset,
                usable_width_twips=usable_twips,
                lang=lang,
                strip_bidi_controls=strip_bidi_controls,
                font_name=font_name,
            )
            _render_stationery_footer(
                section,
                footer_spec,
                lang=lang,
                strip_bidi_controls=strip_bidi_controls,
                font_name=font_name,
                use_section_pages=use_section_pages,
                total_initial_text=total_initial_text,
            )

    body_paragraphs = list(document._element.body.iter(qn("w:p")))
    visible_paragraphs = sum(
        bool("".join(node.text or "" for node in p.iter(qn("w:t"))).strip())
        for p in body_paragraphs
    )
    if stats is not None:
        stats["paragraph_count"] = len(body_paragraphs)
        stats["run_count"] = len(list(document._element.body.iter(qn("w:r"))))
        stats["page_count"] = len(bundles)
        stats["source_page_count"] = len(bundles)
        stats["structured_page_count"] = len(bundles)
        stats["section_count"] = len(sections_groups)

    result_path = save_document_atomic(document, output_path, verify_readable=verify_readable)
    saved_summary = _verify_docx_visible_content(
        result_path,
        stage="save",
        expected_visible_paragraphs=visible_paragraphs,
    )
    _ensure_primary_compatibility_mode15(result_path)
    _verify_docx_visible_content(
        result_path,
        stage="compatibility rewrite",
        expected_visible_paragraphs=visible_paragraphs,
        baseline=saved_summary,
    )
    return result_path
