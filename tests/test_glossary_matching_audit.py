"""Deterministic offline tests verifying glossary tier filtering, Notificação deduplication, and matching characteristics."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from legalpdf_translate.glossary import GlossaryEntry
from legalpdf_translate.pt_legal_glossary_aliases import source_matches_glossary_entry
from legalpdf_translate.types import TargetLang
from legalpdf_translate.workflow import TranslationWorkflow


def _build_workflow_stub(entries: list[GlossaryEntry], enabled_tiers: list[int]) -> TranslationWorkflow:
    return SimpleNamespace(
        _prompt_glossaries_by_lang={"AR": list(entries)},
        _enabled_glossary_tiers_by_lang={"AR": list(enabled_tiers)},
        _glossary_diagnostics=None,
    )  # type: ignore[return-value]


def test_notificacao_header_deduplication_is_case_insensitive_not_missing_entry() -> None:
    """Confirm #34: when Tier-1 header phrase 'notificação' is emitted by match_legal_header_phrases,
    duplicate personal-glossary 'Notificação' with identical Arabic translation 'إشعار' is intentionally deduped.
    """
    entries = [
        GlossaryEntry("Notificação", "إشعار", "exact", "PT", 1),
        GlossaryEntry("arguido", "المتهم", "exact", "PT", 2),
        GlossaryEntry("Notifique.", "يُبلغ.", "exact", "PT", 6),
    ]
    source_text = "Tribunal Judicial da Comarca de Lisboa\nCarta para notificação do arguido.\nNotifique."
    wf = _build_workflow_stub(entries, [1, 2])
    audit_terms: list[dict] = []
    block = TranslationWorkflow._append_glossary_prompt(
        wf,
        "",
        TargetLang.AR,
        source_text=source_text,
        audit_terminology=audit_terms,
    )
    in_prompt_sources = [row["source_text"] for row in audit_terms]
    # Header matcher emits lowercase 'notificação' -> 'إشعار', deduping uppercase 'Notificação' -> 'إشعار'
    assert "notificação" in in_prompt_sources
    assert "Notificação" not in in_prompt_sources
    # Same Arabic target 'إشعار' IS present in prompt once without consuming two slots
    assert block.count("=> 'إشعار'") == 1
    assert "المتهم" in block
    # Tier 6 stays excluded when enabled_tiers == [1, 2]
    assert "يُبلغ." not in block


def test_tier_filter_vs_cap_and_matching_matrix_baseline() -> None:
    """Document exact tier filtering behavior and deterministic inflection/boundary matching baseline (#33, #35)."""
    entries = [
        GlossaryEntry("arguido", "المتهم", "exact", "PT", 2),
        GlossaryEntry("Ministério Público", "النيابة العامة", "exact", "PT", 2),
        GlossaryEntry("na qualidade de", "بصفتكم", "exact", "PT", 3),
        GlossaryEntry("Sem custas.", "دون مصاريف قضائية.", "exact", "PT", 6),
        GlossaryEntry("autos", "ملف الدعوى", "exact", "PT", 2),
    ]
    sample_inflected = "Os arguidos foram notificados pelo Ministerio Publico nos autos de inquérito, na qualidade de..."
    wf_12 = _build_workflow_stub(entries, [1, 2])
    block_12 = TranslationWorkflow._append_glossary_prompt(wf_12, "", TargetLang.AR, source_text=sample_inflected)
    assert "بصفتكم" not in block_12

    wf_all = _build_workflow_stub(entries, [1, 2, 3, 4, 5, 6])
    block_all = TranslationWorkflow._append_glossary_prompt(wf_all, "", TargetLang.AR, source_text=sample_inflected)
    assert "بصفتكم" in block_all

    # Baseline characteristics recorded for future page-matched glossary engine:
    # 1) Substring match hits plural 'arguidos' via 'arguido'
    assert source_matches_glossary_entry("Os arguidos compareceram.", entries[0]) is True
    # 2) Unaccented OCR 'Ministerio Publico' does NOT match accented 'Ministério Público' under plain casefold()
    assert source_matches_glossary_entry("O Ministerio Publico acusou.", entries[1]) is False
    # 3) Plain substring 'autos' inside 'autobús' / 'autoestrada' is why word boundaries matter in page filtering
    assert source_matches_glossary_entry("Na autoestrada ou em autos de notícia", entries[4]) is True
