"""Deterministic source geometry, vector rule, column, and crest extraction."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import io
from pathlib import Path
import re
from typing import Any

import fitz
from PIL import Image, ImageStat

from .source_document import is_image_source, is_pdf_source


@dataclass(frozen=True, slots=True)
class HeaderCrestAsset:
    """Extracted top institutional emblem/crest image bytes when cleanly detected."""

    image_bytes: bytes
    ext: str
    sha256: str
    width_pt: float
    height_pt: float
    bbox_norm: tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class PeripheralSourceItem:
    """Meaningful non-counter peripheral element detected outside primary flowing body."""

    zone: str
    text: str
    bbox_norm: tuple[float, float, float, float]
    recurring_candidate: bool = False


@dataclass(frozen=True, slots=True)
class SourceStructuralEvidence:
    """Sanitized deterministic layout evidence for a single source page."""

    page_number: int
    page_width_pt: float
    page_height_pt: float
    orientation: str
    estimated_margins_pt: dict[str, float]
    text_block_count: int
    extracted_char_count: int
    vector_drawing_count: int
    image_count: int
    vector_outlined_text_likely: bool
    two_column_bands_detected: bool
    column_split_ratio: float | None
    horizontal_rule_y_ratios: tuple[float, ...]
    vertical_rule_x_ratios: tuple[float, ...]
    metadata_band_detected: bool
    table_grid_hints: tuple[dict[str, Any], ...]
    dominant_body_size_pt: float | None
    first_line_indent_pt: float | None
    bold_present: bool
    italic_present: bool
    has_top_center_crest: bool
    has_top_left_stamp: bool
    footer_zone_present: bool
    suggested_archetype: str
    top_left_vector_signature_detected: bool = False
    crest_asset: HeaderCrestAsset | None = field(default=None, repr=False)
    signature_stamp_lines: tuple[str, ...] = field(default=(), repr=False)
    peripheral_items: tuple[PeripheralSourceItem, ...] = field(default=(), repr=False)
    annotation_text_lines: tuple[str, ...] = field(default=(), repr=False)
    margin_note_lines: tuple[str, ...] = field(default=(), repr=False)

    def prompt_hints(self) -> dict[str, Any]:
        """Return a safe JSON-serializable structural summary with zero document prose."""
        payload = asdict(self)
        payload.pop("crest_asset", None)
        stamp_lines = payload.pop("signature_stamp_lines", ())
        peripheral = payload.pop("peripheral_items", ()) or ()
        payload.pop("annotation_text_lines", None)
        payload.pop("margin_note_lines", None)
        payload["signature_stamp_line_count"] = len(stamp_lines or ())
        counts: dict[str, int] = {}
        for item in peripheral:
            zone = str(item.get("zone") or "") if isinstance(item, dict) else str(getattr(item, "zone", "") or "")
            if zone:
                counts[zone] = counts.get(zone, 0) + 1
        payload["footer_meaningful_note_count"] = counts.get("footer_note", 0)
        payload["footer_contact_line_count"] = counts.get("footer_contact", 0)
        payload["footnote_count"] = counts.get("footnote", 0)
        payload["margin_note_count"] = counts.get("margin", 0)
        payload["annotation_text_count"] = counts.get("annotation", 0)
        return payload


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _round1(value: float) -> float:
    return round(float(value), 1)


def _round3(value: float) -> float:
    return round(float(value), 3)


def _cluster_positions(values: list[float], tolerance: float = 0.015) -> list[float]:
    if not values:
        return []
    ordered = sorted(values)
    clusters: list[list[float]] = [[ordered[0]]]
    for val in ordered[1:]:
        if abs(val - clusters[-1][-1]) <= tolerance:
            clusters[-1].append(val)
        else:
            clusters.append([val])
    return [_round3(sum(c) / len(c)) for c in clusters]


_AP_N_REF_RE = re.compile(r"/N\s+(\d+)\s+0\s+R")
_XOBJ_DICT_RE = re.compile(r"/XObject\s*(?:(\d+)\s+0\s+R|<<(.*?)>>)", re.DOTALL)
_INDIRECT_REF_RE = re.compile(r"\b(\d+)\s+0\s+R\b")
_SIG_PLACEHOLDER_LABELS = {"SIGN", "SIGNATURE", "SIGNED"}


def _decode_pdf_literal_bytes(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != 0x5C:  # backslash
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        esc = raw[i]
        simple = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
        if esc in simple:
            out.append(simple[esc])
            i += 1
        elif esc in (ord("\r"), ord("\n")):
            if esc == ord("\r") and i + 1 < n and raw[i + 1] == ord("\n"):
                i += 2
            else:
                i += 1
        elif 48 <= esc <= 55:  # octal
            oct_digits = bytes([esc])
            j = i + 1
            while j < n and len(oct_digits) < 3 and 48 <= raw[j] <= 55:
                oct_digits += bytes([raw[j]])
                j += 1
            out.append(int(oct_digits, 8) & 0xFF)
            i = j
        else:
            out.append(esc)
            i += 1
    data = bytes(out)
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="replace")
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="replace")


def _extract_lines_from_ap_stream_bytes(stream: bytes) -> list[str]:
    """Extract readable text lines from a PDF form XObject appearance stream."""
    if not stream or (b"Tj" not in stream and b"TJ" not in stream and b"'" not in stream):
        return []
    lines: list[str] = []
    cur: list[str] = []

    def _flush() -> None:
        joined = " ".join("".join(cur).split()).strip()
        cur.clear()
        if joined and joined.upper() not in _SIG_PLACEHOLDER_LABELS:
            lines.append(joined)

    i = 0
    n = len(stream)
    while i < n:
        b = stream[i]
        if b == 0x25:  # % comment
            nl = stream.find(b"\n", i)
            i = n if nl < 0 else nl + 1
            continue
        if b == 0x28:  # ( literal string
            i += 1
            start = i
            depth = 1
            while i < n and depth > 0:
                c = stream[i]
                if c == 0x5C:
                    i += 2
                    continue
                if c == 0x28:
                    depth += 1
                elif c == 0x29:
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            raw_lit = stream[start:i]
            i += 1
            decoded = _decode_pdf_literal_bytes(raw_lit)
            if decoded:
                cur.append(decoded)
            continue
        if b == 0x3C and (i + 1 >= n or stream[i + 1] != 0x3C):  # <hex> not <<
            end = stream.find(b">", i + 1)
            if end > i:
                hex_clean = re.sub(rb"\s+", b"", stream[i + 1 : end])
                if len(hex_clean) % 2 == 1:
                    hex_clean += b"0"
                try:
                    raw_hex = bytes.fromhex(hex_clean.decode("ascii"))
                    if raw_hex.startswith(b"\xfe\xff") or (len(raw_hex) >= 2 and raw_hex[0] == 0):
                        cur.append(raw_hex.lstrip(b"\xfe\xff").decode("utf-16-be", errors="replace"))
                    else:
                        cur.append(raw_hex.decode("cp1252", errors="replace"))
                except ValueError:
                    pass
                i = end + 1
                continue
        if b in (0x54, 0x45, 0x42):  # T*, Td, TD, Tm, BT, ET
            op = stream[i : i + 2]
            if op in (b"T*", b"Td", b"TD", b"Tm", b"ET", b"BT"):
                if (i + 2 >= n or stream[i + 2] in b" \t\r\n([</%") and (i == 0 or stream[i - 1] in b" \t\r\n]>)/0123456789.-"):
                    _flush()
                    i += 2
                    continue
        i += 1
    _flush()
    deduped: list[str] = []
    for line in lines:
        if line not in deduped:
            deduped.append(line)
    return deduped


def _collect_signature_ap_lines(
    doc: fitz.Document,
    xref: int,
    *,
    visited: set[int],
    depth: int = 0,
) -> list[str]:
    if xref <= 0 or xref in visited or depth > 6:
        return []
    visited.add(xref)
    lines: list[str] = []
    try:
        stream = doc.xref_stream(xref)
    except Exception:  # noqa: BLE001
        stream = b""
    if stream:
        lines.extend(_extract_lines_from_ap_stream_bytes(stream))

    child_xrefs: list[int] = []
    try:
        xobj_kind, xobj_val = doc.xref_get_key(xref, "Resources/XObject")
    except Exception:  # noqa: BLE001
        xobj_kind, xobj_val = "", ""
    if xobj_kind == "dict" and xobj_val:
        child_xrefs.extend(int(ref) for ref in _INDIRECT_REF_RE.findall(xobj_val))
    elif xobj_kind == "xref" and xobj_val:
        m = _INDIRECT_REF_RE.search(xobj_val)
        if m:
            try:
                child_xrefs.extend(
                    int(ref) for ref in _INDIRECT_REF_RE.findall(doc.xref_object(int(m.group(1))))
                )
            except Exception:  # noqa: BLE001
                pass

    if not child_xrefs:
        try:
            obj_txt = doc.xref_object(xref)
        except Exception:  # noqa: BLE001
            obj_txt = ""
        if obj_txt:
            xobj_match = _XOBJ_DICT_RE.search(obj_txt)
            if xobj_match:
                if xobj_match.group(1):
                    try:
                        res_xref = int(xobj_match.group(1))
                        res_txt = doc.xref_object(res_xref)
                    except Exception:  # noqa: BLE001
                        res_txt = ""
                else:
                    res_txt = xobj_match.group(2) or ""
                child_xrefs.extend(int(ref) for ref in _INDIRECT_REF_RE.findall(res_txt))

    for child_xref in child_xrefs:
        lines.extend(_collect_signature_ap_lines(doc, child_xref, visited=visited, depth=depth + 1))

    deduped: list[str] = []
    for line in lines:
        if line not in deduped:
            deduped.append(line)
    return deduped


def extract_pdf_signature_stamps(
    doc: fitz.Document,
    page: fitz.Page,
    *,
    page_w: float,
    page_h: float,
) -> tuple[tuple[str, ...], bool]:
    """Extract readable text from PDF digital-signature widget appearance streams."""
    lines: list[str] = []
    has_top_left_sig = False
    candidate_xrefs: list[tuple[int, fitz.Rect | None]] = []
    seen_widget_xrefs: set[int] = set()
    try:
        widgets = list(page.widgets() or [])
    except Exception:  # noqa: BLE001
        widgets = []
    for widget in widgets:
        field_type = getattr(widget, "field_type", None)
        field_type_str = str(getattr(widget, "field_type_string", "") or "").lower()
        if field_type == getattr(fitz, "PDF_WIDGET_TYPE_SIGNATURE", 6) or "sig" in field_type_str:
            wxref = int(getattr(widget, "xref", 0) or 0)
            if wxref > 0 and wxref not in seen_widget_xrefs:
                seen_widget_xrefs.add(wxref)
                candidate_xrefs.append((wxref, getattr(widget, "rect", None)))

    try:
        annots = list(page.annots() or [])
    except Exception:  # noqa: BLE001
        annots = []
    for annot in annots:
        axref = int(getattr(annot, "xref", 0) or 0)
        if axref <= 0 or axref in seen_widget_xrefs:
            continue
        try:
            obj_txt = doc.xref_object(axref)
        except Exception:  # noqa: BLE001
            continue
        if "/FT /Sig" in obj_txt or "/FT/Sig" in obj_txt:
            seen_widget_xrefs.add(axref)
            candidate_xrefs.append((axref, getattr(annot, "rect", None)))

    for wxref, rect in candidate_xrefs:
        ap_xrefs: list[int] = []
        try:
            ap_kind, ap_val = doc.xref_get_key(wxref, "AP/N")
        except Exception:  # noqa: BLE001
            ap_kind, ap_val = "", ""
        if ap_kind == "xref" and ap_val:
            m = _INDIRECT_REF_RE.search(ap_val)
            if m:
                ap_xrefs.append(int(m.group(1)))
        elif ap_kind == "dict" and ap_val:
            ap_xrefs.extend(int(ref) for ref in _INDIRECT_REF_RE.findall(ap_val))

        if not ap_xrefs:
            try:
                widget_obj = doc.xref_object(wxref)
            except Exception:  # noqa: BLE001
                widget_obj = ""
            ap_match = _AP_N_REF_RE.search(widget_obj)
            if ap_match:
                ap_xrefs.append(int(ap_match.group(1)))

        if not ap_xrefs:
            continue

        extracted: list[str] = []
        visited_ap: set[int] = set()
        for ap_xref in ap_xrefs:
            for item in _collect_signature_ap_lines(doc, ap_xref, visited=visited_ap):
                if item not in extracted:
                    extracted.append(item)
        if not extracted:
            continue
        for line in extracted:
            if line not in lines:
                lines.append(line)
        if rect is not None and page_w > 0 and page_h > 0:
            if float(rect.x0) <= 0.50 * page_w and float(rect.y1) <= 0.22 * page_h:
                has_top_left_sig = True
        else:
            has_top_left_sig = True

    return tuple(lines), has_top_left_sig


_PURE_RULE_OR_PUNCT_RE = re.compile(r"^[\s_.\-*~=|/\\•·–—]+$")
_PURE_PAGE_COUNTER_RE = re.compile(
    r"^\s*(?:p[áa]g\.?|p[áa]gina|page|fls?\.?|folha)?\s*\d{1,4}"
    r"(?:\s*(?:/|de|of)\s*\d{1,4})?\s*$",
    re.IGNORECASE,
)
_CONTACT_LINE_RE = re.compile(
    r"(@|\b(?:telef|tel\.?|fax|e-?mail|mail|www\.|http)\b|\b\d{4}-\d{3}\b"
    r"|\b(?:largo|rua|av\.?|avenida|pra[çc]a)\b)",
    re.IGNORECASE,
)
_FOOTNOTE_PREFIX_RE = re.compile(
    r"^\s*(?:\(\s*\d{1,2}\s*\)|\[\s*\d{1,2}\s*\]|\*{1,2}|nota\b|note\b|\d{1,2}[.)]\s|\d{1,2}\s+(?=[A-Za-zÀ-ÿ]))",
    re.IGNORECASE,
)
_TEXT_ANNOT_TYPES = {"FreeText", "Text", "Stamp", "Popup", "Caret"}


def _is_pure_page_counter_or_rule(text: str) -> bool:
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return True
    if cleaned.upper() in _SIG_PLACEHOLDER_LABELS:
        return True
    if _PURE_RULE_OR_PUNCT_RE.match(cleaned):
        return True
    if _PURE_PAGE_COUNTER_RE.match(cleaned):
        return True
    return False


def _is_contact_footer_line(text: str) -> bool:
    return bool(_CONTACT_LINE_RE.search(str(text or "")))


def _norm_bbox(bbox: tuple[float, float, float, float], *, page_w: float, page_h: float) -> tuple[float, float, float, float]:
    w = page_w if page_w > 0 else 1.0
    h = page_h if page_h > 0 else 1.0
    return (
        _round3(_clamp(float(bbox[0]) / w, 0.0, 1.0)),
        _round3(_clamp(float(bbox[1]) / h, 0.0, 1.0)),
        _round3(_clamp(float(bbox[2]) / w, 0.0, 1.0)),
        _round3(_clamp(float(bbox[3]) / h, 0.0, 1.0)),
    )


def _extract_ap_lines_for_xref(doc: fitz.Document, xref: int) -> list[str]:
    ap_xrefs: list[int] = []
    try:
        ap_kind, ap_val = doc.xref_get_key(xref, "AP/N")
    except Exception:  # noqa: BLE001
        ap_kind, ap_val = "", ""
    if ap_kind == "xref" and ap_val:
        m = _INDIRECT_REF_RE.search(ap_val)
        if m:
            ap_xrefs.append(int(m.group(1)))
    elif ap_kind == "dict" and ap_val:
        ap_xrefs.extend(int(ref) for ref in _INDIRECT_REF_RE.findall(ap_val))
    if not ap_xrefs:
        try:
            obj_txt = doc.xref_object(xref)
        except Exception:  # noqa: BLE001
            obj_txt = ""
        ap_match = _AP_N_REF_RE.search(obj_txt)
        if ap_match:
            ap_xrefs.append(int(ap_match.group(1)))
    lines: list[str] = []
    visited: set[int] = set()
    for ap_xref in ap_xrefs:
        for item in _collect_signature_ap_lines(doc, ap_xref, visited=visited):
            if item not in lines:
                lines.append(item)
    return lines


def _reconstruct_line_text(spans: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> str:
    """Reconstruct PDF line text preserving explicit whitespace spans and horizontal span gaps."""
    parts: list[str] = []
    prev_x1: float | None = None
    prev_ended_space = True
    for sp in spans:
        raw_txt = str(sp.get("text") or "")
        if not raw_txt:
            continue
        if not raw_txt.strip():
            if parts and not prev_ended_space:
                parts.append(" ")
                prev_ended_space = True
            sp_bbox = sp.get("bbox")
            if isinstance(sp_bbox, (list, tuple)) and len(sp_bbox) == 4:
                prev_x1 = float(sp_bbox[2])
            continue
        sp_bbox = sp.get("bbox")
        sp_size = float(sp.get("size") or 9.0)
        if (
            parts
            and not prev_ended_space
            and not raw_txt[0].isspace()
            and prev_x1 is not None
            and isinstance(sp_bbox, (list, tuple))
            and len(sp_bbox) == 4
        ):
            gap = float(sp_bbox[0]) - prev_x1
            if gap >= max(0.8, 0.12 * sp_size):
                parts.append(" ")
        parts.append(raw_txt)
        prev_ended_space = raw_txt[-1].isspace()
        if isinstance(sp_bbox, (list, tuple)) and len(sp_bbox) == 4:
            prev_x1 = float(sp_bbox[2])
    return " ".join("".join(parts).split()).strip()


def extract_pdf_peripheral_items(
    doc: fitz.Document,
    page: fitz.Page,
    *,
    page_w: float,
    page_h: float,
    text_blocks: list[dict[str, Any]],
    dominant_body_size: float | None,
    signature_stamp_lines: tuple[str, ...],
    horiz_rule_y_ratios: tuple[float, ...],
) -> tuple[tuple[PeripheralSourceItem, ...], tuple[str, ...], tuple[str, ...]]:
    """Extract non-counter footer notes, contact footers, footnotes, margins, annotations, and signature stamps."""
    items: list[PeripheralSourceItem] = []
    seen_keys: set[tuple[str, str]] = set()
    annotation_lines: list[str] = []
    margin_lines: list[str] = []

    def _add_item(zone: str, text: str, bbox: tuple[float, float, float, float], *, recurring: bool = False) -> None:
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned or _is_pure_page_counter_or_rule(cleaned):
            return
        alpha_words = [w for w in re.findall(r"[^\W\d_]{2,}", cleaned, flags=re.UNICODE)]
        alnum_count = sum(ch.isalnum() for ch in cleaned)
        if not alpha_words and alnum_count < 6:
            return
        key = (zone, cleaned.casefold())
        if key in seen_keys:
            return
        seen_keys.add(key)
        items.append(
            PeripheralSourceItem(
                zone=zone,
                text=cleaned,
                bbox_norm=_norm_bbox(bbox, page_w=page_w, page_h=page_h),
                recurring_candidate=recurring,
            )
        )
        if zone == "annotation" and cleaned not in annotation_lines:
            annotation_lines.append(cleaned)
        elif zone == "margin" and cleaned not in margin_lines:
            margin_lines.append(cleaned)

    # 1. Digital signature appearance stamps
    sig_lines_norm: set[str] = set()
    for line in signature_stamp_lines:
        cleaned_sig = " ".join(str(line or "").split()).strip()
        if cleaned_sig:
            sig_lines_norm.add(cleaned_sig.casefold())
        _add_item("signature_stamp", line, (0.0, 0.0, page_w * 0.45, page_h * 0.14), recurring=False)

    # Collect normalized full embedded text lines for deduplicating widget values already present
    embedded_lines_norm: set[str] = set()
    body_text_candidates: list[tuple[float, float, float, float]] = []
    for blk in text_blocks:
        bbox = blk.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        bx0, by0, bx1, by1 = [float(v) for v in bbox]
        bw = bx1 - bx0
        if bw > 0.16 * page_w and by1 > 0.14 * page_h and by0 < 0.94 * page_h:
            body_text_candidates.append((bx0, by0, bx1, by1))
        for ln in blk.get("lines") or []:
            ln_text = _reconstruct_line_text(ln.get("spans") or [])
            if ln_text:
                embedded_lines_norm.add(ln_text.casefold())

    # 2. PDF annotations (FreeText text boxes, sticky notes, non-signature stamps, etc.)
    try:
        annots = list(page.annots() or [])
    except Exception:  # noqa: BLE001
        annots = []
    for annot in annots:
        axref = int(getattr(annot, "xref", 0) or 0)
        annot_type = ""
        raw_type = getattr(annot, "type", None)
        if isinstance(raw_type, (list, tuple)) and len(raw_type) >= 2:
            annot_type = str(raw_type[1] or "")
        if axref > 0:
            try:
                obj_txt = doc.xref_object(axref)
                if "/FT /Sig" in obj_txt or "/FT/Sig" in obj_txt:
                    continue
            except Exception:  # noqa: BLE001
                pass
        rect = getattr(annot, "rect", None)
        abox = (
            (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
            if rect is not None
            else (0.0, 0.0, page_w, page_h)
        )
        raw_texts: list[str] = []
        info = getattr(annot, "info", None) or {}
        if isinstance(info, dict):
            content = str(info.get("content") or "").strip()
            if content:
                raw_texts.extend(content.splitlines())
        if annot_type in _TEXT_ANNOT_TYPES or raw_texts:
            try:
                direct_txt = str(annot.get_text("text") or "").strip()
                if direct_txt:
                    raw_texts.extend(direct_txt.splitlines())
            except Exception:  # noqa: BLE001
                pass
            if axref > 0:
                raw_texts.extend(_extract_ap_lines_for_xref(doc, axref))
        for raw_line in raw_texts:
            cleaned = " ".join(str(raw_line or "").split()).strip()
            if cleaned:
                _add_item("annotation", cleaned, abox, recurring=False)

    # 3. Non-signature interactive widgets (text boxes / form fields) whose values aren't already flattened
    try:
        widgets = list(page.widgets() or [])
    except Exception:  # noqa: BLE001
        widgets = []
    for widget in widgets:
        ftype = getattr(widget, "field_type", None)
        fstr = str(getattr(widget, "field_type_string", "") or "").lower()
        if ftype == getattr(fitz, "PDF_WIDGET_TYPE_SIGNATURE", 6) or "sig" in fstr:
            continue
        fval = str(getattr(widget, "field_value", "") or "").strip()
        if not fval:
            continue
        rect = getattr(widget, "rect", None)
        wbox = (
            (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
            if rect is not None
            else (0.0, 0.0, page_w, page_h)
        )
        for line in fval.splitlines():
            cleaned = " ".join(line.split()).strip()
            if cleaned and cleaned.casefold() not in embedded_lines_norm:
                _add_item("annotation", cleaned, wbox, recurring=False)

    if page_w <= 0 or page_h <= 0:
        return tuple(items), tuple(annotation_lines), tuple(margin_lines)

    # Check if there is a separator rule in the footnote band (0.68..0.935)
    footnote_rules_y = [r * page_h for r in horiz_rule_y_ratios if 0.68 <= r <= 0.935]
    text_rule_re = re.compile(r"^[_─—–\-=]{8,}$")
    candidate_lines: list[tuple[float, float, float, float, float, bool, float, str]] = []
    for blk in text_blocks:
        bbox = blk.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        bx0, by0, bx1, by1 = [float(v) for v in bbox]
        bw = bx1 - bx0
        for ln in blk.get("lines") or []:
            raw_spans = ln.get("spans") or []
            spans = [sp for sp in raw_spans if str(sp.get("text") or "").strip()]
            if not spans:
                continue
            ln_txt = _reconstruct_line_text(raw_spans)
            if not ln_txt:
                continue
            ln_bbox = ln.get("bbox") or bbox
            lx0, ly0, lx1, ly1 = [float(v) for v in ln_bbox]
            if text_rule_re.match(ln_txt.replace(" ", "")) and 0.68 * page_h <= ly0 <= 0.94 * page_h:
                footnote_rules_y.append(ly0)
                continue
            if _is_pure_page_counter_or_rule(ln_txt):
                continue
            l_dir = ln.get("dir") or (1.0, 0.0)
            is_rotated_vertical = abs(float(l_dir[1])) > 0.7 if len(l_dir) >= 2 else False
            sizes = sorted(float(sp.get("size") or 0.0) for sp in spans if float(sp.get("size") or 0.0) > 0.0)
            ln_size = sizes[len(sizes) // 2] if sizes else (dominant_body_size or 10.0)
            candidate_lines.append((ly0, lx0, ly1, lx1, bw, is_rotated_vertical, ln_size, ln_txt))

    candidate_lines.sort(key=lambda row: (round(row[0], 1), round(row[1], 1)))
    last_footnote_y1: float | None = None

    # 4. Inspect page text lines in footer, footnote, margin, and top header bands
    for ly0, lx0, ly1, lx1, bw, is_rotated_vertical, ln_size, ln_txt in candidate_lines:
        is_smaller_than_body = (
            dominant_body_size is not None
            and dominant_body_size >= 8.5
            and ln_size <= (dominant_body_size - 0.8)
        )

        # Vertical rotated marginalia or narrow side-margin annotations
        in_left_margin = lx1 <= 0.11 * page_w
        in_right_margin = lx0 >= 0.89 * page_w
        overlaps_body_x = any(
            (min(lx1, bx[2]) - max(lx0, bx[0])) > 6.0 and abs(ly0 - bx[1]) <= 24.0
            for bx in body_text_candidates
        )
        if (is_rotated_vertical and ly1 > 0.12 * page_h and ly0 < 0.94 * page_h) or (
            (in_left_margin or in_right_margin)
            and 0.14 * page_h <= ly0
            and ly1 <= 0.92 * page_h
            and bw <= 0.14 * page_w
            and not overlaps_body_x
        ):
            _add_item("margin", ln_txt, (lx0, ly0, lx1, ly1), recurring=False)
            continue

        # Footnote band (0.72..0.948*page_h): check BEFORE footer_note when smaller font + rule/marker/continuation cue
        if 0.72 * page_h <= ly0 < 0.948 * page_h and is_smaller_than_body:
            below_rule = any(ry <= ly0 for ry in footnote_rules_y)
            contiguous_footnote = last_footnote_y1 is not None and 0.0 <= (ly0 - last_footnote_y1) <= 18.0
            if below_rule or _FOOTNOTE_PREFIX_RE.match(ln_txt) or contiguous_footnote:
                _add_item("footnote", ln_txt, (lx0, ly0, lx1, ly1), recurring=False)
                last_footnote_y1 = ly1
                continue

        # Continuation lines of an active footnote crossing y0 >= 0.948*page_h
        if (
            ly0 >= 0.948 * page_h
            and last_footnote_y1 is not None
            and 0.0 <= (ly0 - last_footnote_y1) <= 8.0
            and is_smaller_than_body
            and not _is_contact_footer_line(ln_txt)
        ):
            _add_item("footnote", ln_txt, (lx0, ly0, lx1, ly1), recurring=False)
            last_footnote_y1 = ly1
            continue

        # True bottom footer band (y0 >= 0.948*page_h) or smaller-font footer band (y0 >= 0.88*page_h)
        if ly0 >= 0.948 * page_h or (ly0 >= 0.88 * page_h and is_smaller_than_body):
            if _is_contact_footer_line(ln_txt):
                _add_item("footer_contact", ln_txt, (lx0, ly0, lx1, ly1), recurring=True)
            else:
                _add_item("footer_note", ln_txt, (lx0, ly0, lx1, ly1), recurring=False)
            continue

        # Top header band (y1 <= 0.145*page_h)
        if ly1 <= 0.145 * page_h:
            if ln_txt.casefold() in sig_lines_norm:
                continue
            _add_item("header", ln_txt, (lx0, ly0, lx1, ly1), recurring=(ly0 >= 0.06 * page_h))

    return tuple(items), tuple(annotation_lines), tuple(margin_lines)


def _extract_nonblank_crest_image(doc: fitz.Document, page: fitz.Page, *, page_w: float, page_h: float) -> tuple[HeaderCrestAsset | None, bool, bool]:
    """Detect top institutional emblem (centered or top-left) & top-left electronic signature stamp."""
    if page_w <= 0 or page_h <= 0:
        return None, False, False
    has_top_left_stamp = False
    crest_asset: HeaderCrestAsset | None = None
    has_center_crest = False
    best_score = -1.0
    try:
        infos = page.get_image_info(xrefs=True)
    except Exception:  # noqa: BLE001
        infos = []

    for info in infos:
        bbox = info.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x0, y0, x1, y1 = [float(v) for v in bbox]
        w = x1 - x0
        h = y1 - y0
        if w <= 1.0 or h <= 1.0 or y1 > 0.22 * page_h:
            continue
        x_center = (x0 + x1) * 0.5
        if x1 <= 0.34 * page_w and y1 <= 0.16 * page_h and w <= 160.0 and h <= 110.0:
            has_top_left_stamp = True
        centered = abs(x_center - (page_w * 0.5)) <= 0.15 * page_w
        top_left_crest = x0 <= 0.30 * page_w and y0 <= 0.12 * page_h and y1 <= 0.18 * page_h
        aspect_ratio = w / max(1.0, h)
        # Skip wide horizontal agency wordmarks/banners (e.g. "POLÍCIA..." 4.4:1)
        # so compact emblems/Coats of Arms are extracted instead of brand text graphics.
        if aspect_ratio > 2.6:
            continue
        if not ((centered or top_left_crest) and 18.0 <= w <= 185.0 and 18.0 <= h <= 135.0):
            continue
        xref = int(info.get("xref") or 0)
        if xref <= 0:
            continue
        try:
            extracted = doc.extract_image(xref)
        except Exception:  # noqa: BLE001
            continue
        raw_bytes = extracted.get("image")
        ext = str(extracted.get("ext") or "png").lower()
        if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) < 120:
            continue
        raw_bytes = bytes(raw_bytes)
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                rgb = img.convert("RGB")
                stat = ImageStat.Stat(rgb)
                if max(stat.stddev) < 4.5:
                    # Skip solid white or near-uniform spacer rectangles.
                    continue
                if img.width < 12 or img.height < 12:
                    continue
                if ext not in {"png", "jpeg", "jpg"}:
                    buf = io.BytesIO()
                    rgb.save(buf, format="PNG")
                    raw_bytes = buf.getvalue()
                    ext = "png"
        except Exception:  # noqa: BLE001
            continue
        # Prefer centered stationery crest when both exist; otherwise keep largest top crest.
        area_score = (w * h) + (100_000.0 if centered else 0.0)
        if area_score > best_score:
            best_score = area_score
            has_center_crest = centered
            crest_asset = HeaderCrestAsset(
                image_bytes=raw_bytes,
                ext="jpeg" if ext == "jpg" else ext,
                sha256=hashlib.sha256(raw_bytes).hexdigest(),
                width_pt=_round1(w),
                height_pt=_round1(h),
                bbox_norm=(
                    _round3(_clamp(x0 / page_w, 0.0, 1.0)),
                    _round3(_clamp(y0 / page_h, 0.0, 1.0)),
                    _round3(_clamp(x1 / page_w, 0.0, 1.0)),
                    _round3(_clamp(y1 / page_h, 0.0, 1.0)),
                ),
            )
    return crest_asset, has_center_crest, has_top_left_stamp


def _detect_two_column_geometry(
    boxes: list[tuple[float, float, float, float]],
    *,
    page_w: float,
    page_h: float,
) -> tuple[bool, float | None]:
    if len(boxes) < 4 or page_w <= 0 or page_h <= 0:
        return False, None
    body_boxes = [b for b in boxes if b[3] >= 0.08 * page_h and b[1] <= 0.90 * page_h and (b[2] - b[0]) <= 0.54 * page_w]
    if len(body_boxes) < 4:
        return False, None
    best_split: float | None = None
    best_pairs = 0
    for pct in range(36, 59, 2):
        split_x = page_w * (pct / 100.0)
        left_boxes = [b for b in body_boxes if b[2] <= split_x + 8.0]
        right_boxes = [b for b in body_boxes if b[0] >= split_x - 8.0]
        if len(left_boxes) < 2 or len(right_boxes) < 2:
            continue
        overlapping = 0
        for lb in left_boxes:
            for rb in right_boxes:
                if min(lb[3], rb[3]) - max(lb[1], rb[1]) >= -6.0 and abs(lb[1] - rb[1]) <= 90.0:
                    overlapping += 1
        if overlapping > best_pairs:
            best_pairs = overlapping
            best_split = round(pct / 100.0, 2)
    return (best_pairs >= 2, best_split if best_pairs >= 2 else None)


def _detect_table_grids(
    rects: list[tuple[float, float, float, float]],
    *,
    page_w: float,
    page_h: float,
) -> list[dict[str, Any]]:
    """Cluster aligned drawing rectangles into approximate table grid regions."""
    candidates = [
        r for r in rects
        if 20.0 <= (r[2] - r[0]) <= 0.95 * page_w and 10.0 <= (r[3] - r[1]) <= 0.60 * page_h
    ]
    if len(candidates) < 2:
        return []
    # Group vertically adjacent rects into row bands, then cluster contiguous rows into tables.
    candidates.sort(key=lambda r: (round(r[1], 1), round(r[0], 1)))
    row_groups: list[list[tuple[float, float, float, float]]] = []
    for rect in candidates:
        placed = False
        for grp in row_groups:
            ref_y0 = grp[0][1]
            ref_y1 = grp[0][3]
            if abs(rect[1] - ref_y0) <= 6.0 and abs(rect[3] - ref_y1) <= 10.0:
                grp.append(rect)
                placed = True
                break
        if not placed:
            row_groups.append([rect])
    multi_cell_rows = [sorted(g, key=lambda r: r[0]) for g in row_groups if len(g) >= 2]
    if not multi_cell_rows:
        return []

    tables: list[list[list[tuple[float, float, float, float]]]] = [[multi_cell_rows[0]]]
    for row in multi_cell_rows[1:]:
        prev_row = tables[-1][-1]
        prev_y1 = max(r[3] for r in prev_row)
        cur_y0 = min(r[1] for r in row)
        if cur_y0 - prev_y1 <= 14.0 and len(row) == len(prev_row):
            tables[-1].append(row)
        else:
            tables.append([row])

    hints: list[dict[str, Any]] = []
    for tbl in tables:
        if len(tbl) < 1:
            continue
        all_cells = [r for row in tbl for r in row]
        cols = len(tbl[0])
        col_widths_pt = [round(r[2] - r[0], 1) for r in tbl[0]]
        total_w = sum(col_widths_pt) or 1.0
        col_pcts = [int(round(w * 100.0 / total_w)) for w in col_widths_pt]
        hints.append(
            {
                "rows": len(tbl),
                "cols": cols,
                "col_widths_pct": col_pcts,
                "y0_norm": _round3(min(r[1] for r in all_cells) / page_h),
                "y1_norm": _round3(max(r[3] for r in all_cells) / page_h),
            }
        )
    return hints[:8]


def _classify_archetype(
    *,
    two_column_detected: bool,
    metadata_band_detected: bool,
    table_grid_hints: list[dict[str, Any]],
    has_top_center_crest: bool,
    first_line_indent_pt: float | None,
    horiz_rule_count: int,
    top_margin_pt: float,
) -> str:
    if any(t.get("rows", 0) >= 3 and t.get("cols", 0) >= 2 for t in table_grid_hints):
        return "form_record"
    if two_column_detected and (horiz_rule_count >= 2 or not has_top_center_crest):
        return "citius_notification"
    if has_top_center_crest or metadata_band_detected or (first_line_indent_pt is not None and top_margin_pt >= 75.0):
        return "despacho"
    if table_grid_hints:
        return "form_record"
    return "general_legal"


def extract_source_structural_evidence(path: Path, page_index: int) -> SourceStructuralEvidence:
    """Extract deterministic page geometry, rules, columns, and safe header crest from PDF/image."""
    if is_image_source(path):
        with Image.open(path) as img:
            width_px, height_px = img.size
        # Normalize image inputs onto A4-proportioned pt scale for Word assembly.
        scale = 595.3 / float(max(width_px, 1))
        page_w = 595.3
        page_h = round(float(height_px) * scale, 1)
        return SourceStructuralEvidence(
            page_number=1,
            page_width_pt=page_w,
            page_height_pt=page_h,
            orientation="landscape" if page_w > page_h else "portrait",
            estimated_margins_pt={"left": 45.0, "right": 45.0, "top": 42.0, "bottom": 42.0},
            text_block_count=0,
            extracted_char_count=0,
            vector_drawing_count=0,
            image_count=1,
            vector_outlined_text_likely=False,
            two_column_bands_detected=False,
            column_split_ratio=None,
            horizontal_rule_y_ratios=(),
            vertical_rule_x_ratios=(),
            metadata_band_detected=False,
            table_grid_hints=(),
            dominant_body_size_pt=None,
            first_line_indent_pt=None,
            bold_present=False,
            italic_present=False,
            has_top_center_crest=False,
            has_top_left_stamp=False,
            footer_zone_present=False,
            suggested_archetype="general_legal",
            crest_asset=None,
        )

    if not is_pdf_source(path):
        raise ValueError(f"Unsupported source file type: {path}")

    with fitz.open(path) as doc:
        if page_index < 0 or page_index >= len(doc):
            raise ValueError(f"Page index {page_index} out of bounds for {path} ({len(doc)} pages)")
        page = doc[page_index]
        page_w = float(page.rect.width)
        page_h = float(page.rect.height)
        page_dict = page.get_text("dict")
        text_blocks = [b for b in page_dict.get("blocks", []) if b.get("type") == 0]
        images_meta = page.get_images(full=True)
        drawings = page.get_drawings()

        crest_asset, has_crest, has_top_left_stamp = _extract_nonblank_crest_image(
            doc, page, page_w=page_w, page_h=page_h
        )
        sig_stamp_lines, has_top_left_sig = extract_pdf_signature_stamps(
            doc, page, page_w=page_w, page_h=page_h
        )
        if has_top_left_sig:
            has_top_left_stamp = True

        # Analyze typography & embedded text bounding boxes.
        size_chars: dict[float, int] = {}
        total_chars = 0
        bold_present = False
        italic_present = False
        first_line_indents: list[float] = []
        tb_boxes: list[tuple[float, float, float, float]] = []
        for blk in text_blocks:
            bbox = blk.get("bbox")
            lines = blk.get("lines") or []
            blk_text = "".join(sp.get("text", "") for ln in lines for sp in (ln.get("spans") or []))
            if bbox and len(bbox) == 4 and blk_text.strip():
                tb_boxes.append((float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])))
            line_x0s: list[float] = []
            for ln in lines:
                ln_bbox = ln.get("bbox")
                ln_txt = "".join(sp.get("text", "") for sp in (ln.get("spans") or [])).strip()
                if ln_bbox and ln_txt:
                    line_x0s.append(float(ln_bbox[0]))
                for sp in ln.get("spans") or []:
                    txt = str(sp.get("text") or "")
                    stripped_len = len(txt.strip())
                    if stripped_len == 0:
                        continue
                    total_chars += stripped_len
                    sz = round(float(sp.get("size") or 0.0), 1)
                    if blk_bbox := bbox:
                        if blk_bbox[1] >= 0.14 * page_h and blk_bbox[3] <= 0.90 * page_h and sz >= 8.0:
                            size_chars[sz] = size_chars.get(sz, 0) + stripped_len
                    flags = int(sp.get("flags") or 0)
                    font_name = str(sp.get("font") or "").lower()
                    if (flags & 16) or "bold" in font_name:
                        bold_present = True
                    if (flags & 2) or "italic" in font_name or "oblique" in font_name:
                        italic_present = True
            if len(line_x0s) >= 2:
                rest_min_x0 = min(line_x0s[1:])
                delta = line_x0s[0] - rest_min_x0
                if 12.0 <= delta <= 70.0:
                    first_line_indents.append(delta)

        dominant_body_size = (
            max(size_chars.items(), key=lambda item: item[1])[0]
            if size_chars
            else None
        )
        first_line_indent_pt = (
            _round1(sum(first_line_indents) / len(first_line_indents))
            if first_line_indents
            else None
        )

        # Analyze drawings: rules, grid rectangles, and vector ink bounds.
        horiz_y_norms: list[float] = []
        vert_x_norms: list[float] = []
        rect_boxes: list[tuple[float, float, float, float]] = []
        ink_boxes: list[tuple[float, float, float, float]] = list(tb_boxes)
        wide_rule_bands: list[tuple[float, float, float, float]] = []
        top_left_glyph_drawings = 0
        for dr in drawings:
            r = dr.get("rect")
            if r is None:
                continue
            w = float(r.x1 - r.x0)
            h = float(r.y1 - r.y0)
            # Ignore full-page clipping frames
            if w >= 0.95 * page_w and h >= 0.95 * page_h:
                continue
            if w <= 0.5 and h <= 0.5:
                continue
            ink_boxes.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1)))
            if (
                float(r.x1) <= 0.42 * page_w
                and float(r.y1) <= 0.145 * page_h
                and w <= 40.0
                and h <= 24.0
            ):
                top_left_glyph_drawings += 1
            if h <= 4.0 and w >= 0.18 * page_w and page_h > 0:
                horiz_y_norms.append(float((r.y0 + r.y1) * 0.5 / page_h))
                wide_rule_bands.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1)))
            elif w <= 4.0 and h >= 14.0 and page_w > 0:
                vert_x_norms.append(float((r.x0 + r.x1) * 0.5 / page_w))
            elif w >= 20.0 and h >= 10.0:
                rect_boxes.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1)))

        horiz_rules = tuple(_cluster_positions(horiz_y_norms))
        vert_rules = tuple(_cluster_positions(vert_x_norms))

        # Check PyMuPDF native tables AND rectangle grid heuristics
        table_hints: list[dict[str, Any]] = []
        try:
            native_tabs = page.find_tables()
            for tab in native_tabs.tables:
                rows = tab.extract()
                if rows:
                    table_hints.append(
                        {
                            "rows": len(rows),
                            "cols": len(rows[0]),
                            "y0_norm": _round3(float(tab.bbox[1]) / page_h),
                            "y1_norm": _round3(float(tab.bbox[3]) / page_h),
                        }
                    )
        except Exception:  # noqa: BLE001
            pass
        if not table_hints:
            table_hints = _detect_table_grids(rect_boxes, page_w=page_w, page_h=page_h)

        # Metadata band heuristic: paired upper wide horizontal rules OR top-band 2+ wide rules spaced 16..95pt
        metadata_band_detected = False
        upper_rules = sorted(
            [r for r in wide_rule_bands if r[1] <= 0.36 * page_h and (r[2] - r[0]) >= 0.55 * page_w],
            key=lambda r: r[1],
        )
        for idx in range(len(upper_rules) - 1):
            gap = upper_rules[idx + 1][1] - upper_rules[idx][1]
            if 16.0 <= gap <= 95.0:
                metadata_band_detected = True
                break

        vector_outlined = total_chars == 0 and len(drawings) >= 40
        detect_boxes = tb_boxes if tb_boxes else [b for b in ink_boxes if (b[2] - b[0]) >= 4.0]
        two_col, split_ratio = _detect_two_column_geometry(detect_boxes, page_w=page_w, page_h=page_h)

        # Margin estimation (prefer embedded text boxes in main body if present, else drawing ink boxes)
        margin_source = tb_boxes if len(tb_boxes) >= 3 else ink_boxes
        if margin_source:
            content_boxes = [b for b in margin_source if b[1] >= 0.04 * page_h and b[3] <= 0.94 * page_h] or margin_source
            est_left = _clamp(min(b[0] for b in content_boxes), 26.0, 95.0)
            est_right = _clamp(page_w - max(b[2] for b in content_boxes), 26.0, 95.0)
            est_top = _clamp(min(b[1] for b in margin_source), 26.0, 150.0)
            est_bottom = _clamp(page_h - max(b[3] for b in margin_source), 26.0, 90.0)
        else:
            est_left = est_right = 45.0
            est_top = est_bottom = 42.0

        footer_zone_present = any(b[1] >= 0.88 * page_h for b in margin_source)
        archetype = _classify_archetype(
            two_column_detected=two_col,
            metadata_band_detected=metadata_band_detected,
            table_grid_hints=table_hints,
            has_top_center_crest=has_crest,
            first_line_indent_pt=first_line_indent_pt,
            horiz_rule_count=len(horiz_rules),
            top_margin_pt=est_top,
        )
        peripheral_items, annotation_text_lines, margin_note_lines = extract_pdf_peripheral_items(
            doc,
            page,
            page_w=page_w,
            page_h=page_h,
            text_blocks=text_blocks,
            dominant_body_size=dominant_body_size,
            signature_stamp_lines=sig_stamp_lines,
            horiz_rule_y_ratios=horiz_rules[:12],
        )
        if any(item.zone in {"footer_note", "footer_contact"} for item in peripheral_items):
            footer_zone_present = True
        has_top_left_embedded_text = any(
            b[2] <= 0.42 * page_w and b[3] <= 0.145 * page_h
            for b in tb_boxes
        )
        top_left_vector_sig = (
            not sig_stamp_lines
            and not has_top_left_embedded_text
            and top_left_glyph_drawings >= 20
        )
        if top_left_vector_sig:
            has_top_left_stamp = True
        return SourceStructuralEvidence(
            page_number=page_index + 1,
            page_width_pt=_round1(page_w),
            page_height_pt=_round1(page_h),
            orientation="landscape" if page_w > page_h else "portrait",
            estimated_margins_pt={
                "left": _round1(est_left),
                "right": _round1(est_right),
                "top": _round1(est_top),
                "bottom": _round1(est_bottom),
            },
            text_block_count=len(text_blocks),
            extracted_char_count=int(total_chars),
            vector_drawing_count=len(drawings),
            image_count=len(images_meta),
            vector_outlined_text_likely=vector_outlined,
            two_column_bands_detected=two_col,
            column_split_ratio=split_ratio,
            horizontal_rule_y_ratios=horiz_rules[:12],
            vertical_rule_x_ratios=vert_rules[:8],
            metadata_band_detected=metadata_band_detected,
            table_grid_hints=tuple(table_hints),
            dominant_body_size_pt=dominant_body_size,
            first_line_indent_pt=first_line_indent_pt,
            bold_present=bold_present,
            italic_present=italic_present,
            has_top_center_crest=has_crest,
            has_top_left_stamp=has_top_left_stamp,
            footer_zone_present=footer_zone_present,
            suggested_archetype=archetype,
            top_left_vector_signature_detected=top_left_vector_sig,
            crest_asset=crest_asset,
            signature_stamp_lines=sig_stamp_lines,
            peripheral_items=peripheral_items,
            annotation_text_lines=annotation_text_lines,
            margin_note_lines=margin_note_lines,
        )
