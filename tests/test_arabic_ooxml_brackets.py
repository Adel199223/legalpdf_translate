"""Regression tests for Arabic OOXML paired bracket symmetry and punctuation directionality."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from legalpdf_translate.docx_writer import _segment_rtl_placeholder_aware_runs, assemble_docx
from legalpdf_translate.gemini_structural_schema import PageRegionSpec, PageStructuralDocument, StyledParagraph
from legalpdf_translate.structural_docx_assembler import StructuralPageBundle, assemble_structural_docx
from legalpdf_translate.types import TargetLang

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NS = {"w": _W_NS}
_W_VAL = f"{{{_W_NS}}}val"
_DIR_MARKS = str.maketrans("", "", "\u200e\u200f\u2066\u2067\u2068\u2069")


def _extract_paragraphs_runs(docx_path: Path) -> list[list[tuple[str, str]]]:
    t_tag = f"{{{_W_NS}}}t"
    hyph_tag = f"{{{_W_NS}}}noBreakHyphen"
    with ZipFile(docx_path) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    out: list[list[tuple[str, str]]] = []
    for p in root.findall(".//w:body/w:p", _NS):
        runs: list[tuple[str, str]] = []
        for r in p.findall("w:r", _NS):
            parts: list[str] = []
            for child in r.iter():
                if child.tag == t_tag and child.text:
                    parts.append(child.text)
                elif child.tag == hyph_tag:
                    parts.append("-")
            txt = "".join(parts)
            if not txt:
                continue
            rpr = r.find("w:rPr", _NS)
            rtl = rpr.find("w:rtl", _NS) if rpr is not None else None
            val = rtl.attrib.get(_W_VAL, "1") if rtl is not None else "0"
            runs.append(("RTL" if val == "1" else "LTR", txt))
        if runs:
            out.append(runs)
    return out


def _open_close_symmetrical(runs: list[tuple[str, str]], opener: str, closer: str) -> bool:
    open_dirs = [kind for kind, txt in runs for ch in txt if ch == opener]
    close_dirs = [kind for kind, txt in runs for ch in txt if ch == closer]
    return bool(open_dirs) and open_dirs == close_dirs


def test_legacy_and_structural_arabic_brackets_are_symmetric(tmp_path: Path) -> None:
    lines = [
        "الجريمة المعاقب عليها بمقتضى المادة 152.º من قانون العقوبات.",
        "الجريمة المعاقب عليها (art. 152.º) من القانون.",
        "الجريمة المعاقب عليها ([[art. 152.º]]) من القانون.",
        "الجريمة المعاقب عليها (art. [[152]].º) من القانون.",
        "انظر المادة 152.º، الفقرة 1، البند أ) [152.º].",
        "الملف رقم 398/24.0SYNTH بتاريخ 10-12-2026 بمبلغ 250,00 €.",
        "المادة 152.º و المادة 153.º و (art. 152.º) (art. 153.º) متتالية.",
        "(art. 152.º) في بداية الفقرة وفي نهايتها (art. 152.º)",
        "نص عربي (نص داخل أقواس) و (art. 152.º-A) ثم [art. 153.º] نهاية.",
        "مسطرة Processo Comum (Tribunal Singular) في المحكمة.",
    ]

    pages_dir = tmp_path / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / "page_0001.txt").write_text("\n\n".join(lines) + "\n", encoding="utf-8")
    legacy_docx = assemble_docx(pages_dir, tmp_path / "legacy.docx", lang=TargetLang.AR, page_breaks=False)

    struct_doc = PageStructuralDocument(
        regions=[
            PageRegionSpec(
                kind="flow_block",
                flow_items=[StyledParagraph(item_type="paragraph", text=line) for line in lines],
            )
        ]
    )
    struct_docx = assemble_structural_docx(
        [StructuralPageBundle(page_number=1, document=struct_doc)],
        tmp_path / "struct.docx",
        lang=TargetLang.AR,
        page_breaks=False,
    )

    for path in (legacy_docx, struct_docx):
        paras = _extract_paragraphs_runs(path)
        assert len(paras) == len(lines)
        for idx, (orig, runs) in enumerate(zip(lines, paras)):
            rebuilt = "".join(txt for _, txt in runs).translate(_DIR_MARKS)
            assert rebuilt == orig.replace("[[", "").replace("]]", ""), f"line {idx} altered: {rebuilt!r}"

        # Lines with `(art. 152.º)` variants (indices 1, 2, 3, 6, 7, 8) must give RTL symmetry to BOTH `(` and `)`
        for idx in (1, 2, 3, 6, 7):
            assert _open_close_symmetrical(paras[idx], "(", ")"), f"paren asymmetry line {idx}: {paras[idx]}"
            assert all(kind == "RTL" for kind, txt in paras[idx] if "(" in txt or ")" in txt), paras[idx]
            assert any(kind == "LTR" and "art." in txt for kind, txt in paras[idx]), paras[idx]

        # Square brackets `[152.º]` / `[art. 153.º]` must also be RTL-symmetric
        assert _open_close_symmetrical(paras[4], "[", "]"), paras[4]
        assert _open_close_symmetrical(paras[8], "[", "]"), paras[8]

        # Untokenized Arabic comma `،` stays RTL outside LTR `152.º` / `1`
        assert all("،" not in txt for kind, txt in paras[4] if kind == "LTR"), paras[4]
        assert any("،" in txt for kind, txt in paras[4] if kind == "RTL"), paras[4]

        # Trailing period after currency `250,00 €.` moves to RTL at sentence end
        assert paras[5][-1][0] == "RTL" and "." in paras[5][-1][1], paras[5]

        # Pure-Latin nested parenthesis `Processo Comum (Tribunal Singular)` remains cohesive LTR
        assert any(kind == "LTR" and "Processo Comum (Tribunal Singular)" in txt for kind, txt in paras[9]), paras[9]


def test_preserve_unmatched_letter_item_marker() -> None:
    runs, mixed = _segment_rtl_placeholder_aware_runs("الفقرة [[1]]، و[[a)]].", strip_bidi_controls=True)
    assert mixed is True
    assert ("ltr", "a)") in runs
