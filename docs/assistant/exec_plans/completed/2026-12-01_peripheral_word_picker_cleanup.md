# ExecPlan: Peripheral Content Preservation, Word Foreground Focus, Gmail Picker Polish & Cleanup

- Branch: `feat/peripheral-word-picker-cleanup` (worktree `C:\Users\FA507\.codex\legalpdf_translate_peripheral_fix`)
- Base commit: `27c6a6c` (`main`)

## Scope
1. **Meaningful header/footer & peripheral content preservation**:
   - Extract generalized peripheral items (non-counter footer notes, footer contact lines, footnotes, side/rotated margin notes, non-signature PDF annotations/widgets, signature appearances, top header text) in `source_structural_evidence.py` without hardcoding specific strings or documents, while keeping decorative crests/logos excluded.
   - Enforce peripheral coverage during structural page parsing/retry (`gemini_structural_schema.py`, `gemini_structural_runner.py`), multi-page DOCX section assembly (`structural_docx_assembler.py`), structural bundle auditing (`translation_audit.py`), and quality-risk scoring (`quality_risk.py`, `workflow.py`).
2. **Microsoft Word foreground behavior**:
   - Update `open_docx_in_word` in `word_automation.py` to activate an already-open visible `OpusApp` window cleanly or launch desktop `WINWORD.EXE /w` directly (avoiding hidden `/Automation -Embedding` COM attachment and preserving Protected View/unrelated windows), verify foreground HWND, and surface explicit background/not-visible status in `browser_arabic_review.py` and `translation.js`.
3. **Gmail multi-message picker polish**:
   - Clean hover-action/accessibility labels out of extracted attachment names in `extensions/gmail_intake/content.js` using `[download_url]` metadata + `.aV3` labels while keeping exact message/attachment identification intact.
4. **Authorized test record cleanup & benchmark retention**:
   - Copy benchmark assets to `C:\Users\FA507\Downloads\legalpdf_benchmarks\cuba_154_26_6GACUB_traduzir\` (originals preserved untouched).
   - Remove authorized Job Log rows `112` and `113`, unsent test drafts `r-2566780287740052355` and `r-2611824760991619679`, and temporary test batch artifacts under Downloads.
5. **Validation, CI, merge, live desktop Word check & OAuth Publishing Status**:
   - Targeted regression tests, offline check against prior `retest_5p_full`, targeted Page 1 live verification, repo validators, GitHub CI, merge to canonical `main`, live server + Edge extension sync, real desktop Word-opening test, and interactive user inspection of Google Cloud OAuth publishing status.
   - Follow-up fix (`feat/word-open-ps51-fix`): resolved PowerShell 5.1 `[char]34` `.Replace()` overload error using `[string][char]34`, extended `open` wait/timeout (`22s` / `35s`), added `SwitchToThisWindow` + transient `SetWindowPos` Z-order promotion, and verified all 5 live desktop Word scenarios plus `PrintWindow` visual capture (noting honest `opened_background` under isolated `WinSta0\exebox-*` desktops).
