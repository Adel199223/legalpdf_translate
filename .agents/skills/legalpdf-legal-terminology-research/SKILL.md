---
name: legalpdf-legal-terminology-research
description: >-
  Research authoritative Portuguese, French, English, and Arabic legal terminology
  and official Portuguese judicial/police document structures on demand. Use ONLY
  for dedicated glossary enrichment sessions, ambiguous legal concepts, difficult
  terminology research, or explicit user terminology requests — NEVER during
  routine translations.
---

# LegalPDF Legal Terminology Research

Use this workflow ONLY when explicitly researching legal terminology, verifying a translation equivalent, reviewing glossary candidates, or identifying official judicial/police model documents. Never invoke external research during ordinary LegalPDF translation or Honorários runs.

## Privacy & Licensing Guardrails (CRITICAL)
1. **Zero PII externally:** Strip all names, case numbers, dates of birth, IDs, addresses, and raw client text before any external query. Research only abstract legal concepts and statutory formulas.
2. **Never auto-overwrite:** Propose glossary additions/edits clearly and wait for explicit user approval before modifying personal glossaries.
3. **Respect terms & quotas:** Keep Legal Data Hunter strictly optional on its free tier (`20` calls/day, max `600`/30 days); NEVER bulk-extract or mirror third-party indexes. Consult canonical primary sources directly whenever possible before proposing permanent glossary changes.

## 10-Step Workflow
1. **Check existing approved glossaries first** (local settings/repo exports or hydrated cloud `settings.json`) and existing header presets (`src/legalpdf_translate/legal_header_glossary.py`, `src/legalpdf_translate/pt_legal_glossary_aliases.py`) so verified work is not repeated.
2. **Classify the concept:** Portuguese source form, legal domain (e.g., criminal procedure, police auto, traffic, immigration, civil), inflections/plural forms, polysemy/context-dependence, and source jurisdiction (Portuguese law — never conflate with Algerian, French, or Moroccan codes when legal effects differ).
3. **Select tools with automatic fallback:**
   - *Official PT legislation / case law / citations (local, optional):* **Legal Data Hunter** (`discover_sources(country_code="PT")` → targeted `search` in `PT/DiarioRepublica`, `PT/DGSI`, `PT/SupremeCourt`, `PT/Parlamento` or `EU/EUR-Lex`; stop immediately on 429/quota exhaustion). Note `resolve_reference` does not yet resolve `PT` article shorthand consistently — fall back to `search` or official portals.
   - *Live web search & exact page reading (local) or native browsing (Remote Agents):* **Parallel** (`web_search` / `web_fetch`) locally, or Antigravity native web browsing/search in Remote Agents (where Legal Data Hunter and Parallel are not installed).
4. **Authoritative Source Hierarchy:**
   1. Canonical Portuguese legislation (`diariodarepublica.pt` consolidated codes — CPP, CP, RGCO, Lei 112/2009 — plus DRE **Lexionário** and **Trad-Iure**, `justica.gov.pt/sdj/.../Glossario`, DGSI `dgsi.pt`, Ministério Público `ministeriopublico.pt` / `dcjri.ministeriopublico.pt`).
   2. Official EU multilingual terminology (`IATE` / `iate.europa.eu`, **VJM** Comparative Multilingual Legal Vocabulary, `eur-lex.europa.eu`, `e-justice.europa.eu`).
   3. Authoritative Arabic legal portals (**UNTERM** `unterm.un.org`, UN ODS parallel corpora, OHCHR/ICRC Arabic criminal procedure instruments — verifying whether an Arabic term reflects UN/international phrasing vs domestic Maghrebi/Mashriqi usage).
   4. Verified academic/judicial reference glossaries and practitioner works.
5. **Arabic Legal-System Guardrails:**
   - Prefer clear Modern Standard Arabic (MSA) legal prose faithful to **Portuguese procedure** over falsely substituting a divergent domestic Arab-country procedural institution (for example, `arguido` ≠ mere `مشتبه به` suspect; `termo de identidade e residência` is a Portuguese statutory coercive measure under CPP Art. 196, better rendered accurately + parenthetical abbreviation/clarification when first introduced than replaced by an unrelated Algerian label).
   - Use selective *tashkīl* only where unvocalized forms are genuinely ambiguous (e.g., passive judicial verbs like `يُخطَر` / `يُبلَّغ`, `مُتَّهَم` vs `مُتَّهِم`).
6. **Return structured recommendation:** Existing entry (if any), proposed PT/AR/FR/EN entry (respecting existing 5-field `GlossaryEntry` schema unless an extension is explicitly approved), legal context/polysemy note, literal vs functional vs descriptive rationale, uncertainty/risk flags, and verified clickable source links.
