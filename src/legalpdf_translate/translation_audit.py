"""Deterministic exact-value, sequence, and cross-page parity audit utilities."""

from __future__ import annotations

from collections import Counter
import re
from typing import Any, Mapping, Sequence

from .docx_writer import sanitize_bidi_controls, unwrap_internal_placeholders

_NON_BREAKING_HYPHEN = "\u2011"

_CASE_NUMBER_RE = re.compile(r"\b\d{1,6}/\d{2}\.\d[A-Za-z0-9]{2,}\b")
_EXACT_DATE_RE = re.compile(r"\b(?:\d{2}-\d{2}-\d{4}|\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})\b")
_POSTAL_CODE_RE = re.compile(r"\b\d{4}-\d{3}\b")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", re.IGNORECASE)
_CITIUS_PLACEHOLDER_RE = re.compile(r"![A-Za-zÀ-ÿ0-9_]+!")
_MONETARY_AMOUNT_RE = re.compile(r"\b\d+(?:[.\s]\d{3})*(?:,\d{1,2})?\s?(?:€|EUR)\b")
_HYPHEN_ARTICLE_RE = re.compile(r"\b(\d{1,4})(?:\s*\.\s*[ºª°]|\s*[ºª°])?-\s*([A-Za-z])\b")
_CASE_NUMBER_PARTS_RE = re.compile(r"^(\d{1,6}/\d{2}\.\d)([A-Za-z0-9]{2,})$")
_LEGAL_ARTICLE_SPAN_RE = re.compile(
    r"\bart(?:igos?|s?)\.?\s*[º°]?\s*\d{1,4}(?:\s*\.?\s*[º°])?"
    r"(?:\s*(?:(?:,|;)(?:\s*(?:e|ou)\b)?|e\b|ou\b|a\b)\s*(?:"
    r"n\.?\s*[º°]s?\s*\d{1,4}(?:\s*(?:,|e|ou|a)\s*\d{1,4})*"
    r"|al[íi]neas?\s+[a-z]\)(?:\s*(?:,|e|ou)\s*[a-z]\))*"
    r"|§\s*\d{1,4}(?:\s*\.?\s*[º°])?"
    r"|\d{1,4}(?:\s*\.?\s*[º°])?"
    r"))*",
    re.IGNORECASE,
)
_SUBCLAUSE_STRIP_RE = re.compile(
    r"\bn\.?\s*[º°]s?\s*\d{1,4}(?:\s*(?:,|e|ou|a)\s*\d{1,4})*|"
    r"§\s*\d{1,4}(?:\s*\.?\s*[º°])?|"
    r"\bal[íi]neas?\s+[a-z]\)(?:\s*(?:,|e|ou)\s*[a-z]\))*",
    re.IGNORECASE,
)
_ARTICLE_NUM_IN_SPAN_RE = re.compile(r"\b(\d{1,4})\b")

_OCR_ART_MARKER_ZERO_RE = re.compile(r"\b([Aa]rts?)\.0(?!(?:\d|[.,]\d|[A-Za-z]))")
_OCR_NUM_MARKER_ZERO_RE = re.compile(r"\b([Nn])\.0(s)?(?=\s|$|[,.;:)\]])")
_OCR_WS = r"(?:[ \t]+|[ \t]*\r?\n[ \t]*)"
_OCR_OPT_WS = r"(?:[ \t]*|[ \t]*\r?\n[ \t]*)"
_OCR_CONNECTOR = rf"(?:(?:,|;)(?:{_OCR_OPT_WS}(?:e|ou)\b)?|/|e\b|ou\b|a\b)"
_OCR_STATUTORY_CHAIN_RE = re.compile(
    rf"\b(?:artigos?|arts?\.?(?:[ \t]*[º°])?){_OCR_WS}"
    rf"\d{{1,4}}(?:\.0|\.?[º°])?(?:-[A-Za-z])?"
    rf"(?:{_OCR_OPT_WS}{_OCR_CONNECTOR}{_OCR_OPT_WS}"
    rf"(?:(?:dos?{_OCR_WS}|das?{_OCR_WS})?(?:artigos?|arts?\.?(?:[ \t]*[º°])?){_OCR_WS})?"
    rf"(?:"
    rf"n\.?\s*[º°0]s?{_OCR_OPT_WS}\d{{1,4}}(?:[ \t]*(?:,|e|ou|a)[ \t]*\d{{1,4}})*"
    rf"|al[íi]neas?{_OCR_WS}[a-z]\)(?:[ \t]*(?:,|e|ou)[ \t]*[a-z]\))*"
    rf"|§{_OCR_OPT_WS}\d{{1,4}}(?:\.0|\.?[º°])?"
    rf"|par[áa]grafo{_OCR_WS}(?:\d{{1,4}}(?:\.0|\.?[º°])?|único)"
    rf"|\d{{1,4}}(?:\.0|\.?[º°])?(?:-[A-Za-z])?"
    rf"))*",
    re.IGNORECASE,
)
_OCR_CHAIN_NUM_DOT_ZERO_RE = re.compile(
    r"(?<![\d/])(\d{1,4})\.0(?!(?:\d|[.,]\d|[A-Za-z]|\s*(?:€|EUR|g/[lL]|mg|kg|km|cm|mm|ml|%|horas?\b|litros?\b|euros?\b|metros?\b|gramas?\b)))"
)
_OCR_JUDICIAL_ORDINAL_NOUN_RE = re.compile(
    r"\b([1-9]\d?)\.0(?=[ \t]+(?:interrogat[óo]rio|ju[íi]zo|juiz|grau|inst[âa]ncia|arguido|arguida|outorgante|dia[ \t]+[úu]til|volume|apenso|par[áa]grafo|suplemento|aditamento)\b)",
    re.IGNORECASE,
)

_NUMBERED_ITEM_HEAD_RE = re.compile(r"^\s*(\d{1,4})\.\s+\S")
_TERMINAL_PUNCT_RE = re.compile(r"[.:;؛?؟!…»\"”]$")
_LIST_OR_HEADING_PREFIX_RE = re.compile(
    r"^\s*(?:\d{1,4}[.)]\s+|[IVXLCDM]{1,5}\.\s+|(?:أولاً|ثانياً|ثالثاً|رابعاً|خامساً|سادساً|سابعاً|ثامناً|تاسعاً|عاشراً)\.|[-•▪*]\s+)"
)
_ARABIC_ORDINAL_HEADING_RE = re.compile(
    r"^\s*(?:أولاً|ثانياً|ثالثاً|رابعاً|خامساً|سادساً|سابعاً|ثامناً|تاسعاً|عاشراً)\."
)
_ROMAN_HEADING_RE = re.compile(r"^\s*[IVXLCDM]{1,5}\.\s+\S")
_GLUED_WAW_LATIN_RE = re.compile(r"(?:^|[\s،,؛;(«\"])و(?:[\u2066\u2067\u2068\[\]]*)[A-Za-zÀ-ÖØ-öø-ÿ]")


def normalize_audit_text(text: str) -> str:
    """Normalize bidi controls, [[...]] locks, non-breaking hyphens, and whitespace for audit comparisons."""
    cleaned = sanitize_bidi_controls(unwrap_internal_placeholders(str(text or "")))
    cleaned = cleaned.replace(_NON_BREAKING_HYPHEN, "-")
    return " ".join(cleaned.split())


def extract_exact_identifiers(text: str) -> dict[str, Counter[str]]:
    """Extract deterministic exact-value categories that should survive translation intact."""
    norm = normalize_audit_text(text)
    if not norm:
        return {}
    raw_categories: dict[str, list[str]] = {
        "case_numbers": _CASE_NUMBER_RE.findall(norm),
        "dates": _EXACT_DATE_RE.findall(norm),
        "postal_codes": _POSTAL_CODE_RE.findall(norm),
        "emails": [m.lower() for m in _EMAIL_RE.findall(norm)],
        "citius_placeholders": _CITIUS_PLACEHOLDER_RE.findall(norm),
        "monetary_amounts": [" ".join(m.split()) for m in _MONETARY_AMOUNT_RE.findall(norm)],
        "hyphenated_articles": [f"{digits}-{letter.upper()}" for digits, letter in _HYPHEN_ARTICLE_RE.findall(norm)],
    }
    return {key: Counter(vals) for key, vals in raw_categories.items() if vals}


def ocr_case_number_key(token: str) -> tuple[str, str] | None:
    """Fold only OCR visual confusions in a case-number court suffix while keeping the numeric prefix exact."""
    clean = normalize_audit_text(token)
    m = _CASE_NUMBER_PARTS_RE.fullmatch(clean)
    if not m:
        return None
    prefix, suffix = m.groups()
    folded = suffix.upper()
    # Apply multi-character splits before single-character folding so CL->D is reachable and LJ does not fold to U.
    folded = folded.replace("IJ", "U").replace("RN", "M").replace("VV", "W").replace("CL", "D")
    folded = folded.replace("1", "I").replace("L", "I").replace("|", "I").replace("0", "O")
    return prefix, folded


def ocr_citius_placeholder_key(token: str) -> str:
    """Fold l/1/| to i inside !Placeholder! strings for OCR-backed visual-authority comparison."""
    clean = normalize_audit_text(token).casefold()
    return clean.replace("l", "i").replace("1", "i").replace("|", "i")


def find_missing_exact_identifiers(
    source_text: str,
    target_text: str,
    *,
    source_is_ocr: bool = False,
) -> dict[str, list[str]]:
    """Return exact identifier occurrences present in source_text but missing from target_text."""
    src_cats = extract_exact_identifiers(source_text)
    if not src_cats:
        return {}
    tgt_cats = extract_exact_identifiers(target_text)
    tgt_norm = normalize_audit_text(target_text)
    tgt_lower = tgt_norm.lower()

    missing: dict[str, list[str]] = {}
    for cat, src_counts in src_cats.items():
        tgt_counts = tgt_cats.get(cat, Counter())
        cat_missing: list[str] = []
        key_fn = (
            ocr_case_number_key
            if source_is_ocr and cat == "case_numbers"
            else (ocr_citius_placeholder_key if source_is_ocr and cat == "citius_placeholders" else None)
        )
        if key_fn is not None:
            tgt_folded: Counter[Any] = Counter()
            for tgt_tok, tgt_cnt in tgt_counts.items():
                k = key_fn(tgt_tok)
                if k is not None:
                    tgt_folded[k] += tgt_cnt
            for token, expected_count in src_counts.items():
                src_key = key_fn(token)
                actual_count = tgt_folded.get(src_key, 0) if src_key is not None else tgt_counts.get(token, 0)
                if actual_count > 0:
                    matched = min(expected_count, actual_count)
                    if src_key is not None:
                        tgt_folded[src_key] -= matched
                    rem = expected_count - matched
                else:
                    haystack = tgt_lower if cat == "emails" else tgt_norm
                    needle = token.lower() if cat == "emails" else token
                    rem = 0 if needle in haystack else expected_count
                for _ in range(rem):
                    cat_missing.append(token)
        else:
            for token, expected_count in src_counts.items():
                actual_count = tgt_counts.get(token, 0)
                if actual_count >= expected_count:
                    continue
                # Also accept direct substring presence at least once when punctuation slightly alters regex boundaries
                if actual_count == 0:
                    haystack = tgt_lower if cat == "emails" else tgt_norm
                    needle = token.lower() if cat == "emails" else token
                    if needle in haystack:
                        continue
                for _ in range(expected_count - max(actual_count, 0)):
                    cat_missing.append(token)
        if cat_missing:
            missing[cat] = cat_missing
    return missing


def normalize_ocr_portuguese_ordinals(text: str) -> str:
    """Repair Windows/local OCR `º -> 0` corruption strictly in Portuguese legal-ordinal contexts."""
    if not text:
        return text
    cleaned = _OCR_ART_MARKER_ZERO_RE.sub(r"\1.º", text)
    cleaned = _OCR_NUM_MARKER_ZERO_RE.sub(r"\1.º\2", cleaned)
    cleaned = _OCR_STATUTORY_CHAIN_RE.sub(
        lambda m: _OCR_CHAIN_NUM_DOT_ZERO_RE.sub(r"\1.º", m.group(0)),
        cleaned,
    )
    cleaned = _OCR_JUDICIAL_ORDINAL_NOUN_RE.sub(r"\1.º", cleaned)
    return cleaned


def is_ocr_portuguese_ordinal_token(token: str, source_text: str) -> bool:
    """Return True only when an OCR `N.0` token is corroborated as a Portuguese ordinal in source_text."""
    clean_tok = normalize_audit_text(token).rstrip(".,;:")
    m = re.fullmatch(r"(\d{1,4})\.0", clean_tok)
    if not m or not source_text:
        return False
    norm_source = normalize_ocr_portuguese_ordinals(normalize_audit_text(source_text))
    return bool(re.search(rf"(?<![\d/]){re.escape(m.group(1))}\s*\.?\s*[º°](?![\dA-Za-z])", norm_source))


def extract_legal_article_numbers(text: str) -> list[str]:
    """Return unique article numbers cited in Portuguese legal text (e.g. `artigos 196.º e 312.º` -> `['196', '312']`)."""
    norm = normalize_audit_text(text)
    if not norm:
        return []
    seen: list[str] = []
    for span_match in _LEGAL_ARTICLE_SPAN_RE.finditer(norm):
        stripped_span = _SUBCLAUSE_STRIP_RE.sub(" ", span_match.group(0))
        for num in _ARTICLE_NUM_IN_SPAN_RE.findall(stripped_span):
            if not num.lstrip("0"):
                continue
            if num not in seen:
                seen.append(num)
    return seen


def find_missing_legal_articles(
    source_text: str,
    target_text: str,
    *,
    source_is_ocr: bool = False,
) -> list[str]:
    """Return source legal article numbers absent from normalized target text."""
    articles = extract_legal_article_numbers(source_text)
    if not articles:
        return []
    norm_target = normalize_audit_text(target_text)
    if not norm_target:
        return articles
    missing: list[str] = []
    for num in articles:
        if re.search(rf"(?<!\d){re.escape(num)}(?!\d)", norm_target):
            continue
        if source_is_ocr and re.fullmatch(r"\d{2,3}0", num):
            if re.search(rf"(?<!\d){re.escape(num[:-1])}(?!\d)", norm_target):
                continue
        missing.append(num)
    return missing


def find_numbered_sequence_gaps(lines: Sequence[str]) -> list[tuple[int, int, list[int]]]:
    """Find internal gaps in consecutive top-level `N.` numbered runs of length >= 3."""
    nums: list[int] = []
    for line in lines:
        clean = normalize_audit_text(line)
        m = _NUMBERED_ITEM_HEAD_RE.match(clean)
        if m:
            nums.append(int(m.group(1)))
    if len(nums) < 3:
        return []
    runs: list[list[int]] = [[nums[0]]]
    for num in nums[1:]:
        prev = runs[-1][-1]
        if prev < num <= prev + 5:
            runs[-1].append(num)
        elif num <= prev:
            runs.append([num])
        else:
            runs.append([num])
    gaps: list[tuple[int, int, list[int]]] = []
    for run in runs:
        if len(run) < 3:
            continue
        expected = set(range(run[0], run[-1] + 1))
        missing = sorted(expected - set(run))
        if missing:
            gaps.append((run[0], run[-1], missing))
    return gaps


def audit_structural_bundles(
    bundles: Sequence[Any],
    *,
    source_pages_text: Mapping[int, str] | None = None,
    source_peripheral_by_page: Mapping[int, Sequence[Any]] | None = None,
) -> dict[str, Any]:
    """Audit assembled structural page bundles for parity, continuity, and typography regressions."""
    from .gemini_structural_schema import audit_page_peripheral_coverage

    all_lines: list[str] = []
    header_footer_lines: list[str] = []
    arabic_ordinal_headings = 0
    roman_headings = 0
    glued_waw_hits = 0
    split_seam_count = 0
    peripheral_omissions: list[dict[str, Any]] = []
    current_section_header = None
    current_section_footer = None

    prev_tail_para_text = ""
    for idx, bundle in enumerate(bundles):
        doc = bundle.document
        if idx == 0 or getattr(doc, "document_starts_here", False):
            current_section_header = getattr(doc, "header_stationery", None)
            current_section_footer = getattr(doc, "footer_stationery", None)
        else:
            if not getattr(current_section_header, "present", False) and getattr(getattr(doc, "header_stationery", None), "present", False):
                current_section_header = getattr(doc, "header_stationery", None)
            if not getattr(current_section_footer, "present", False) and getattr(getattr(doc, "footer_stationery", None), "present", False):
                current_section_footer = getattr(doc, "footer_stationery", None)
        if source_peripheral_by_page is not None:
            page_num = int(getattr(bundle, "page_number", idx + 1) or (idx + 1))
            expected_items = source_peripheral_by_page.get(page_num) or ()
            if expected_items:
                page_omissions = audit_page_peripheral_coverage(
                    doc,
                    expected_items,
                    inherited_header=current_section_header,
                    inherited_footer=current_section_footer,
                    allow_inherited_recurring=bool(idx > 0 and getattr(doc, "continuation_from_previous", False)),
                )
                for item in page_omissions:
                    peripheral_omissions.append({"page_number": page_num, **item})
        first_body_para_text = ""
        last_body_para_text = ""
        page_lines: list[str] = []

        hdr = getattr(doc, "header_stationery", None)
        if getattr(hdr, "present", False):
            for raw_hf in (
                list(getattr(hdr, "top_left_stamp_lines", []) or [])
                + list(getattr(hdr, "center_institution_lines", []) or [])
                + ([getattr(hdr, "sub_line", "")] if getattr(hdr, "sub_line", "") else [])
            ):
                norm_hf = normalize_audit_text(raw_hf)
                if norm_hf:
                    header_footer_lines.append(norm_hf)
        ftr = getattr(doc, "footer_stationery", None)
        if getattr(ftr, "present", False):
            for raw_hf in (
                list(getattr(ftr, "court_contact_lines", []) or [])
                + ([getattr(ftr, "legal_note", "")] if getattr(ftr, "legal_note", "") else [])
            ):
                norm_hf = normalize_audit_text(raw_hf)
                if norm_hf:
                    header_footer_lines.append(norm_hf)

        for region in doc.regions:
            paras = []
            if region.kind == "flow_block":
                paras = list(region.flow_items)
            elif region.kind == "two_col_panel":
                paras = list(region.left_items) + list(region.right_items)
            elif region.kind == "metadata_rule_band":
                paras = [p for c in region.metadata_cells for p in c.paragraphs]
            elif region.kind == "table":
                paras = [p for r in region.table_rows for c in r.cells for p in c.paragraphs]

            for para in paras:
                if para.item_type in {"divider_stars", "horizontal_rule"}:
                    continue
                txt = normalize_audit_text(para.plain_text())
                if not txt:
                    continue
                page_lines.append(txt)
                all_lines.append(txt)
                if para.item_type in {"heading_1", "heading_2"} or _ARABIC_ORDINAL_HEADING_RE.match(txt) or _ROMAN_HEADING_RE.match(txt):
                    if _ARABIC_ORDINAL_HEADING_RE.match(txt):
                        arabic_ordinal_headings += 1
                    elif _ROMAN_HEADING_RE.match(txt):
                        roman_headings += 1
                if _GLUED_WAW_LATIN_RE.search(unwrap_internal_placeholders(para.plain_text())):
                    glued_waw_hits += 1
                if region.kind == "flow_block" and para.item_type == "paragraph":
                    if not first_body_para_text:
                        first_body_para_text = txt
                    last_body_para_text = txt

        if (
            idx > 0
            and doc.continuation_from_previous
            and prev_tail_para_text
            and first_body_para_text
            and not _TERMINAL_PUNCT_RE.search(prev_tail_para_text)
            and not _LIST_OR_HEADING_PREFIX_RE.match(first_body_para_text)
        ):
            split_seam_count += 1
        prev_tail_para_text = last_body_para_text if last_body_para_text else ""

    source_joined = "\n".join(str(source_pages_text[k] or "") for k in sorted(source_pages_text or {}))
    target_joined = "\n".join(all_lines + header_footer_lines)
    missing_identifiers = (
        find_missing_exact_identifiers(source_joined, target_joined)
        if source_joined.strip()
        else {}
    )
    missing_articles = (
        find_missing_legal_articles(source_joined, target_joined)
        if source_joined.strip()
        else []
    )
    sequence_gaps = find_numbered_sequence_gaps(all_lines)
    mixed_heading_systems = arabic_ordinal_headings > 0 and roman_headings > 0

    return {
        "page_count": len(bundles),
        "missing_identifiers": missing_identifiers,
        "missing_identifier_count": sum(len(v) for v in missing_identifiers.values()),
        "missing_legal_articles": missing_articles,
        "missing_legal_article_count": len(missing_articles),
        "sequence_gaps": sequence_gaps,
        "sequence_gap_count": len(sequence_gaps),
        "mixed_heading_systems": mixed_heading_systems,
        "arabic_ordinal_headings": arabic_ordinal_headings,
        "roman_headings": roman_headings,
        "glued_waw_latin_hits": glued_waw_hits,
        "raw_split_sentence_seams": split_seam_count,
        "peripheral_omissions": peripheral_omissions,
        "peripheral_omission_count": len(peripheral_omissions),
    }
