"""Tests for deterministic legal translation exact-value, sequence, and structural parity checks."""

from __future__ import annotations

import pytest

from legalpdf_translate.gemini_structural_schema import (
    PageStructuralDocument,
    StructuralValidationError,
    parse_and_validate_structural_page,
)
from legalpdf_translate.structural_docx_assembler import StructuralPageBundle
from legalpdf_translate.translation_audit import (
    audit_structural_bundles,
    extract_exact_identifiers,
    find_missing_exact_identifiers,
    find_numbered_sequence_gaps,
)
from legalpdf_translate.types import TargetLang


def test_exact_identifier_extraction_and_mismatch_detection() -> None:
    src = (
        "Processo n.º 99/25.0ZZTST - Ofício Ref. 98765432\n"
        "Data: 14-11-2025 | Nascido em 02-03-1985 | CP: 1000-001 Lisboa\n"
        "Email: user.court@tribunais.org.pt | !IntervenienteNIF!\n"
        "Conjugado com o artigo 82.º-A do Código de Processo Penal e quantia 1.250,00 EUR."
    )
    ids = extract_exact_identifiers(src)
    assert ids["case_numbers"]["99/25.0ZZTST"] == 1
    assert ids["dates"]["14-11-2025"] == 1
    assert ids["dates"]["02-03-1985"] == 1
    assert ids["postal_codes"]["1000-001"] == 1
    assert ids["emails"]["user.court@tribunais.org.pt"] == 1
    assert ids["citius_placeholders"]["!IntervenienteNIF!"] == 1
    assert ids["hyphenated_articles"]["82-A"] == 1
    assert ids["monetary_amounts"]["1.250,00 EUR"] == 1

    # Complete target with U+2011 hyphens and unwrapped placeholders passes with zero missing items
    good_tgt = (
        "القضية 99/25.0ZZTST بتاريخ 14\u201111\u20112025 والمولود بتاريخ 02\u201103\u20111985 "
        "والرمز البريدي 1000\u2011001 والبريد user.court@tribunais.org.pt "
        "و!IntervenienteNIF! والمادة 82\u2011A ومبلغ 1.250,00 EUR."
    )
    assert find_missing_exact_identifiers(src, good_tgt) == {}

    # Dropped article 82-A and wrong date fail cleanly
    bad_tgt = good_tgt.replace("82\u2011A", "82").replace("02\u201103\u20111985", "02\u201104\u20111985")
    missing = find_missing_exact_identifiers(src, bad_tgt)
    assert missing["dates"] == ["02-03-1985"]
    assert missing["hyphenated_articles"] == ["82-A"]


def test_numbered_sequence_gap_and_structural_bundle_audit() -> None:
    lines = ["1. الأول.", "2. الثاني.", "4. الرابع."]
    gaps = find_numbered_sequence_gaps(lines)
    assert gaps == [(1, 4, [3])]

    b1 = StructuralPageBundle(
        1,
        PageStructuralDocument.model_validate(
            {
                "page_archetype": "despacho",
                "document_starts_here": True,
                "regions": [
                    {
                        "kind": "flow_block",
                        "flow_items": [
                            {"item_type": "heading_1", "text": "أولاً. التمهيد:"},
                            {"item_type": "paragraph", "text": "ابن [[Karim]] و[[Samira]] من جنسية"},
                        ],
                    }
                ],
            }
        ),
    )
    b2 = StructuralPageBundle(
        2,
        PageStructuralDocument.model_validate(
            {
                "page_archetype": "despacho",
                "document_starts_here": False,
                "continuation_from_previous": True,
                "regions": [
                    {
                        "kind": "flow_block",
                        "flow_items": [
                            {"item_type": "paragraph", "text": "مغربية."},
                            {"item_type": "heading_1", "text": "IV. بشأن التعيين:"},
                        ],
                    }
                ],
            }
        ),
    )
    report = audit_structural_bundles(
        [b1, b2],
        source_pages_text={1: "Processo 99/25.0ZZTST em 02-03-1985.", 2: ""},
    )
    assert report["mixed_heading_systems"] is True
    assert report["glued_waw_latin_hits"] == 1
    assert report["raw_split_sentence_seams"] == 1
    assert report["missing_identifier_count"] >= 2


def test_parse_structural_page_rejects_dropped_exact_identifier() -> None:
    import json

    raw = json.dumps(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "القرار في القضية [[99/25.0ZZTST]] فقط."}],
                }
            ],
        },
        ensure_ascii=False,
    )
    with pytest.raises(StructuralValidationError) as exc_info:
        parse_and_validate_structural_page(
            raw,
            lang=TargetLang.AR,
            source_text="Processo 99/25.0ZZTST data 08-01-2026 art. 82.º-A.",
            expected_ar_tokens=["99/25.0ZZTST", "08-01-2026", "82-A"],
        )
    assert exc_info.value.code == "incomplete_source_identifiers"
    assert "08-01-2026" in exc_info.value.details.get("reason", "")
    assert "82-A" in exc_info.value.details.get("reason", "")
    assert "dates" in exc_info.value.details.get("missing_categories", [])


def test_audit_structural_bundles_includes_header_footer_and_missing_legal_articles() -> None:
    from legalpdf_translate.gemini_structural_schema import PageStructuralDocument
    from legalpdf_translate.structural_docx_assembler import StructuralPageBundle
    from legalpdf_translate.translation_audit import audit_structural_bundles, find_missing_legal_articles

    assert find_missing_legal_articles(
        "Nos termos dos arts. 196.º e 312.º do CPP.",
        "وفقاً لأحكام المادة [[196]] من قانون الإجراءات الجنائية.",
    ) == ["312"]

    doc = PageStructuralDocument.model_validate(
        {
            "page_archetype": "despacho",
            "document_starts_here": True,
            "header_stationery": {
                "present": True,
                "top_left_stamp_lines": ["موقّع بتاريخ [[27-10-2026]]"],
            },
            "footer_stationery": {
                "present": True,
                "court_contact_lines": ["[[7050-101]] Montemor-o-Novo | [[montnovo.judicial@tribunais.org.pt]]"],
            },
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "عملاً بالمادة [[196]] من قانون الإجراءات الجنائية."}],
                }
            ],
        }
    )
    report = audit_structural_bundles(
        [StructuralPageBundle(1, doc)],
        source_pages_text={
            1: "Assinado em 27-10-2026\nNos termos dos artigos 196.º e 312.º.\n7050-101 montnovo.judicial@tribunais.org.pt"
        },
    )
    assert report["missing_identifier_count"] == 0
    assert report["missing_legal_articles"] == ["312"]
    assert report["missing_legal_article_count"] == 1


def test_audit_structural_bundles_detects_omitted_peripheral_footer_note_and_allows_clean_page() -> None:
    from legalpdf_translate.gemini_structural_schema import PageStructuralDocument
    from legalpdf_translate.source_structural_evidence import PeripheralSourceItem
    from legalpdf_translate.structural_docx_assembler import StructuralPageBundle
    from legalpdf_translate.translation_audit import audit_structural_bundles

    omitted_doc = PageStructuralDocument.model_validate(
        {
            "page_archetype": "citius_notification",
            "document_starts_here": True,
            "footer_stationery": {
                "present": True,
                "page_counter_template": "الصفحة {page}",
                "legal_note": "",
            },
            "regions": [
                {
                    "kind": "flow_block",
                    "flow_items": [{"text": "نص الإشعار الرئيسي."}],
                }
            ],
        }
    )
    periph = {
        1: (
            PeripheralSourceItem(
                zone="footer_note",
                text="Indicar na resposta a referência deste documento e o n.º de processo",
                bbox_norm=(0.1, 0.96, 0.52, 0.97),
                recurring_candidate=False,
            ),
        )
    }
    bad_report = audit_structural_bundles([StructuralPageBundle(1, omitted_doc)], source_peripheral_by_page=periph)
    assert bad_report["peripheral_omission_count"] == 1
    assert bad_report["peripheral_omissions"][0]["zone"] == "footer_note"

    fixed_doc = omitted_doc.model_copy(
        update={
            "footer_stationery": omitted_doc.footer_stationery.model_copy(
                update={"legal_note": "يرجى ذكر مرجع هذه الوثيقة ورقم القضية في الرد."}
            )
        }
    )
    good_report = audit_structural_bundles([StructuralPageBundle(1, fixed_doc)], source_peripheral_by_page=periph)
    assert good_report["peripheral_omission_count"] == 0


def test_ocr_visual_authority_exact_identifiers_and_article_zero_filtering() -> None:
    from legalpdf_translate.translation_audit import (
        extract_legal_article_numbers,
        find_missing_exact_identifiers,
    )

    # OCR `art.0` must not emit nonexistent article "0"
    assert extract_legal_article_numbers("Nos termos do art.0 2830 e art. 196.º.") == ["196"]
    assert extract_legal_article_numbers("Nos termos do art.0 2830 do CPP.") == []

    ocr_src = (
        "Processo n.º 101/26.5GACIJB data 14-10-2026 postal 7800-597 "
        "email beja.ministeriopublico@tribunais.org.pt !lntervenienteFiliação! !lntervenienteNlF!"
    )
    accurate_tgt = (
        "القضية 101/26.5GACUB بتاريخ 14-10-2026 الرمز 7800-597 "
        "البريد beja.ministeriopublico@tribunais.org.pt !IntervenienteFiliação! !IntervenienteNIF!"
    )
    # Non-OCR mode stays strict
    strict_missing = find_missing_exact_identifiers(ocr_src, accurate_tgt, source_is_ocr=False)
    assert "case_numbers" in strict_missing
    assert "citius_placeholders" in strict_missing

    # OCR visual-authority mode accepts IJ<->U case suffix and l<->I Citius placeholders
    assert find_missing_exact_identifiers(ocr_src, accurate_tgt, source_is_ocr=True) == {}

    # Different numeric prefix or omitted date/postal/email still fail even with source_is_ocr=True
    wrong_prefix = accurate_tgt.replace("101/26.5GACUB", "102/26.5GACUB")
    assert "case_numbers" in find_missing_exact_identifiers(ocr_src, wrong_prefix, source_is_ocr=True)
    missing_date = accurate_tgt.replace("14-10-2026", "01-01-2026")
    assert "dates" in find_missing_exact_identifiers(ocr_src, missing_date, source_is_ocr=True)
    missing_postal = accurate_tgt.replace("7800-597", "7000-000")
    assert "postal_codes" in find_missing_exact_identifiers(ocr_src, missing_postal, source_is_ocr=True)
    missing_email = accurate_tgt.replace("beja.ministeriopublico@tribunais.org.pt", "other@tribunais.org.pt")
    assert "emails" in find_missing_exact_identifiers(ocr_src, missing_email, source_is_ocr=True)


def test_normalize_ocr_portuguese_ordinals_positive_and_negative_controls() -> None:
    from legalpdf_translate.translation_audit import (
        extract_legal_article_numbers,
        normalize_ocr_portuguese_ordinals,
    )

    ocr_text = (
        "Em cumprimento do disposto no artigo 64.0, n.0 3, e artigo 64.0, n.0\n"
        "do Código de Processo Penal, nos termos dos artigos 16.0, n.0 2, alínea b),\n"
        "e 283.0, n.0s 1 e 2, bem como art.0 82.0-A, após 1.0 interrogatório e no 3.0 dia útil.\n"
        "Valores válidos: TAS de 1,701 g/L ou 1.701 g/L, km 2.5 km, peso 10.0 kg,\n"
        "taxa 16.0%, coima de 102.00 € e 50.0 €, versão 2.0, data 2026.01.08,\n"
        "processo 480/23.6GCBJA, processo 99/25.0ZZTST, valor isolado 64.0 sem contexto legal."
    )
    normalized = normalize_ocr_portuguese_ordinals(ocr_text)

    # Positive statutory and ordinal repairs
    assert "artigo 64.º, n.º 3" in normalized
    assert "artigo 64.º, n.º\n" in normalized
    assert "artigos 16.º, n.º 2, alínea b),\ne 283.º, n.ºs 1 e 2" in normalized
    assert "art.º 82.º-A" in normalized
    assert "1.º interrogatório" in normalized
    assert "3.º dia útil" in normalized

    # Negative controls MUST remain verbatim
    for preserved in (
        "1,701 g/L",
        "1.701 g/L",
        "2.5 km",
        "10.0 kg",
        "16.0%",
        "102.00 €",
        "50.0 €",
        "versão 2.0",
        "2026.01.08",
        "480/23.6GCBJA",
        "99/25.0ZZTST",
        "valor isolado 64.0 sem contexto legal",
    ):
        assert preserved in normalized

    # Multi-article citation chain extraction captures both 16 and 283 without capturing n.º clause digits
    assert extract_legal_article_numbers(
        "nos termos dos artigos 16.º, n.º 2, alínea b), e 283.º, n.ºs 1 e 2, do CPP."
    ) == ["16", "283"]


def test_pr353_ocr_equivalence_audit_guards_against_wrong_digits_and_non_ordinal_decimals() -> None:
    from legalpdf_translate.gemini_structural_schema import _is_ocr_token_satisfied_in_target
    from legalpdf_translate.translation_audit import find_missing_exact_identifiers, ocr_case_number_key

    # CL->D works (multi-char splits precede L->I) while LJ does NOT collide with IJ->U
    assert ocr_case_number_key("10/26.8CLBJA") == ("10/26.8", "DBJA")
    assert ocr_case_number_key("10/26.8GACUB") == ocr_case_number_key("10/26.8GACIJB")
    assert ocr_case_number_key("10/26.8GACLJB") != ocr_case_number_key("10/26.8GACUB")

    # Wrong case digits / year / court code always fail even under source_is_ocr=True
    src = "Processo 10/26.8PBBJA data 01-07-1990 CP 7800-597"
    for wrong_tgt in (
        "القضية 11/26.8PBBJA بتاريخ 01-07-1990 الرمز 7800-597",
        "القضية 10/27.8PBBJA بتاريخ 01-07-1990 الرمز 7800-597",
        "القضية 10/26.9PBBJA بتاريخ 01-07-1990 الرمز 7800-597",
        "القضية 10/26.8GCBJA بتاريخ 01-07-1990 الرمز 7800-597",
    ):
        assert "case_numbers" in find_missing_exact_identifiers(src, wrong_tgt, source_is_ocr=True)

    # Non-ordinal decimal truncation (12.0 kg -> 12 kg) is rejected; corroborated ordinal (artigo 64.0 -> 64) passes
    assert not _is_ocr_token_satisfied_in_target(
        "12.0",
        "الوزن 12 كغ",
        source_is_ocr=True,
        normalized_source="peso líquido de 12.0 kg",
    )
    assert _is_ocr_token_satisfied_in_target(
        "64.0",
        "عملاً بالمادة 64 الفقرة 3",
        source_is_ocr=True,
        normalized_source="nos termos do artigo 64.0, n.0 3",
    )
