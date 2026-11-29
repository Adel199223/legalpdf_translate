# End-to-End Live Test Remediation: Gmail Auth/Reconnect, No-Send Guard, Edge Extension Picker/Recovery/Sync, PDF Signature Stamp Extraction, BiDi/RTL, and Browser UX

## 1. Goal and Non-Goals
- **Goal**: Remediate all generalized issues discovered during the real-world E2E test of `traduzir.pdf` from Gmail intake through live Word inspection, Honorários PDF export, and unsent Gmail draft creation across four workstreams plus final UX, pagination, and deployment follow-ups:
  - **A**: Runtime Gmail no-send command guard, truthful async/TTL-cached live auth readiness, and least-privilege in-app Gmail reconnect/cancel workflow.
  - **B**: Edge extension multi-expanded message picker, keep `#gmail-intake` recovery tab visible when workspace surface confirms `load_failed`, and canonical checkout sync (`sync_loaded_edge_extensions`, `scripts/sync_loaded_gmail_extension.ps1`, Settings sync button) + drift diagnostics.
  - **C**: Generalized PDF `/FT /Sig` widget `/AP/N` signature appearance stream extraction, cross-run LTR/RTL boundary space handling, address comma LTR bridging, and estimated generated-document `SECTIONPAGES`/`NUMPAGES` fallback counts without `w:dirty`.
  - **D**: `#gmail-intake` Review Attachments defaults (`default_lang`/`last_lang`, single-attachment auto-selection, non-clipping table, in-drawer error visibility, non-clipped finalization action bar), plus final `/goal` UX improvements (editable Job Log pre-commit review/calculation & duplicate-save deduplication, compact unsent Gmail draft preview, explicit start-page scope in preview/review, and sticky active progress bar).
- **Non-Goals**: No document-specific hardcoding; no automated sending of emails; no modification of Google Cloud Console configuration without explicit approval; no deletion/mutation of historical `job_log.sqlite3` rows or drafts without explicit approval.

## 2. Scope (In/Out)
- **In**: `src/legalpdf_translate/gmail_draft.py`, `gmail_batch.py`, `gmail_browser_service.py`, `gmail_focus_host.py`, `power_tools_service.py`, `translation_service.py`, `shadow_web/app.py`, `shadow_web/templates/index.html`, `shadow_web/static/{gmail.js,gmail_load_failure.js,gmail_context_ui.js,gmail_review_state.js,translation.js,power-tools.js,style.css}`, `extensions/gmail_intake/{content.js,background_v2.js}`, `src/legalpdf_translate/{source_structural_evidence.py,gemini_structural_runner.py,gemini_structural_schema.py,docx_writer.py,structural_docx_assembler.py}`, `scripts/sync_loaded_gmail_extension.ps1`, plus targeted regression tests under `tests/`.
- **Out**: Google Cloud Console publishing changes, third-party Chrome/Edge Web Store submission.

## 3. Worktree Provenance
- **Worktree path**: `C:\Users\FA507\.codex\legalpdf_translate_e2e_fixes`
- **Branch name**: `feat/e2e-gmail-auth-sig-bidi-ux`
- **Base branch**: `main`
- **Base SHA**: `92778cb` (contains approved-base floor `4e9d20e` from `docs/assistant/runtime/CANONICAL_BUILD.json`)
- **Target integration branch**: `main`

## 4. Interfaces / Types / Contracts Affected
- Preserve existing HTTP route paths, payload fields, Gmail/native-host bridge schema, and browser route IDs.
- Additive fields on `GmailPrereqStatus` / `draft_prereqs`: `auth_state`, `reconnect_recommended`, `auth_checked_at` (with `"checking"` status when background probe runs asynchronously).
- Additive endpoints: `GET /api/gmail/auth-status`, `POST /api/gmail/reconnect`, `POST /api/gmail/reconnect/cancel`, `POST /api/gmail/extension-sync`, `POST /api/gmail/batch/preview-reply`.
- Additive extension diagnostic/sync fields from `gmail_focus_host.py`: `canonical_extension_path`, `loaded_from_canonical`, `in_sync_with_canonical`, `mismatched_files`, `developer_mode_disabled`, `sync_loaded_edge_extensions(...)` + `--sync-edge-extension`.
- Additive `signature_stamp_lines` metadata + prompt-text `[DIGITAL SIGNATURE STAMP (top-left)]` section for multimodal/structural translation.
- Idempotency & dedup: `save_translation_row` deduplicates repeated saves matching `(run_id, target_lang)` when `row_id is None`; `GmailBrowserSessionManager.confirm_current_batch_translation` guards via `_confirm_lock` and returns `already_confirmed=True` on retry for an already-confirmed `run_id`.

## 5. File-by-File Implementation Steps
1. **Workstream A**: `_validate_gog_command_safety` (`validate_gog_command_args`), `_run_gog_capture`, TTL-cached async `probe_gmail_account_auth`, `GmailReconnectManager` (with `cancel()`), `GET /api/gmail/auth-status`, `POST /api/gmail/reconnect`, `POST /api/gmail/reconnect/cancel`, and in-app Reconnect/Cancel UI + tests.
2. **Workstream B**: `content.js` multi-expanded candidate picker, `background_v2.js` recovery behavior on `load_failed`, `gmail_focus_host.py` extension drift diagnostics + `sync_loaded_edge_extensions` + `scripts/sync_loaded_gmail_extension.ps1` + Settings sync button + tests.
3. **Workstream C**: PDF `/Sig` `/AP/N` text extraction, wire into `SourceStructuralEvidence` + structural runner + schema instructions, fix cross-run LTR/RTL space boundaries + address comma LTR bridging + `_estimate_generated_section_pages` `SECTIONPAGES`/`NUMPAGES` cached initial count without `w:dirty` + tests.
4. **Workstream D & Final UX**: Fix `Target Language` hydration, single-attachment auto-selection, table overflow, in-drawer error visibility, finalization button wrapping, editable `#gmail-confirm-review-panel` + `#translation-save-fee-summary` + duplicate-submit protection, compact `#gmail-batch-draft-preview` before draft creation, explicit start-page scope in preview/review, and `#translation-active-progress-bar` sticky progress banner + tests.

## 6. Tests & Acceptance Criteria
- Complete 5-page `traduzir.pdf` replay inspected against source PDF and approved reference `traduzir_AR (2).docx` in Microsoft Word and LibreOffice.
- Targeted pytest suites + `compileall` + direct-Dart docs/hygiene checks + Playwright `mode=shadow` browser verification + GitHub CI (`windows_contracts` + all 16 `python_shards`) passing (`0` failures).
- Canonical `main` merge, local server restart (`8877`/`8765`), Edge extension sync, and final desktop-driven live acceptance test without sending emails.

## 7. Verification Summary (2026-11-29)
- **Full 5-page `traduzir.pdf` replay** (`gemini-4-neon`, `AR`, `workers=3`, `resume=False` -> `traduzir_AR_20261129_190638.docx`):
  - `178.72s` wall time, `0` retries, `0` failed pages, `review_queue_count=0`, `quality_risk_score=0.05`, `108,863` tokens (`$1.020741` est.).
  - `word/media/* == []`; Page 2 `/FT /Sig /AP/N` signature translated cleanly into `word/header2.xml` only; Word COM PDF export (`word_page-1..3.png`) showed clean RTL, clean `HAMZAA EL MAAZOUZI` & address spacing, and Word dynamic footers `الصفحة 1`, `1 / 2`, `2 / 2`.
  - `_estimate_generated_section_pages` subsequently fixed cached `SECTIONPAGES` (`1 / 2` instead of `1 / 4` in LibreOffice/cached viewers), verified via offline reassembly + `tooling/render_docx.py`.
- **Full test batches & targeted regression suite**:
  - Earlier Phase 2 full batches passed `270 + 4101 + 292 + 191(sharded) + 345 + 606 + 592` (`0` failed).
  - Final targeted regression suite across `test_gmail_draft.py`, `test_gmail_focus_host.py`, `test_gmail_intake.py`, `test_gmail_browser_service.py`, `test_structural_reconstruction.py`, `test_docx_writer_rtl.py`, `test_translation_browser_state.py`, and `test_shadow_web_api.py` (including new UX, dedup, reconnect cancel, extension sync, draft preview, repeated filename, and section-pages tests): **426 passed in 52.01s**, plus `test_owned_story_save_count.py test_gmail_confirmation_prevalidation.py test_ordinary_layout_delivery_integration.py` (**41 passed**), `compileall`, and direct-Dart docs/hygiene validation & tests passing.
- **Playwright `mode=shadow` browser verification (`127.0.0.1:8889`, Edge `158.0.4370.45`)**:
  - `0` console errors; `#new-job`, `#settings`, `#gmail-intake` rendered cleanly with zero horizontal overflow; `/api/gmail/auth-status?mode=shadow` returned `200` (`auth_state: "unconfigured"`).
- **Protected historical artifacts preserved (pending explicit user approval before deletion)**:
  - Phase 1 `job_log.sqlite3` row `id=112` (`run_id='20261129_105407'`) and Phase 1 unsent Gmail draft `r-2566780287740052355`, plus any clearly labeled live acceptance artifact created after merge.
