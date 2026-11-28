# PDF to DOCX Translation User Guide

Builds containing the source-line alignment update better distinguish ordinary body prose from deliberately centered text. Existing saved jobs keep their original formatting recipe. Word wrapping, indentation, spacing, emblems and footer position can still differ from the PDF, so inspect every output page. See [current build and tested cases](../HANDOFF.md).

Builds containing the terminal-footer update keep identified source footer text after the complete text from that source page and reduce excess spacing in verified headings and form fields. Builds containing the later closing-group update also keep an eligible short closing/signature block together with its source footer. Wording and font sizes stay intact; the document can still span extra pages. Older saved layouts retain their saved behavior; inspect every page of the unreviewed Word copy. See [current build status](../HANDOFF.md).

## When extracted text conflicts with the page image

In builds containing the fresh source-authority repair, the app can independently reread a precisely identified source occurrence when extracted text and the page image disagree about a protected name, number or other literal. It can also check whether that exact reference has a printed pair of brackets or parentheses, even if extraction missed the pair. Repeated references are checked separately against their own source positions, so a pair cannot move to another identical reference. The app keeps the original evidence and uses the existing one repair allowance before asking for at most one replacement translation and a separate meaning check. An unclear, unavailable or ambiguous reading stops approval. Older saved jobs keep their own behavior. This can resolve a supported discrepancy, but it does not guarantee first-pass success or replace checking the wording and every Word page before delivery. The output still requires human review before Save or Gmail approval. Check [the current handoff](../HANDOFF.md) for the tested build and acceptance limits.

## Explicit source and formatting review

The [reviewed-source and DOCX guide](REVIEWED_SOURCE_AND_DOCX_USER_GUIDE.md) covers **Review source before translating** and **Review DOCX formatting** in builds containing that implementation. Use it for explicit source decisions, independent source/translation ranges, tables, page-matched derivatives and exact revision recovery. Saved settings and the original output remain authoritative; no model/protocol promotion is implied. Check [the current handoff](../HANDOFF.md) for the verified build and acceptance limits. Earlier integration results below remain historical evidence.

## Use This Guide When
- You need help with the app's main workflow: translating a PDF into DOCX.
- You are supporting users who are unfamiliar with technical tooling.
- You want plain-language troubleshooting for failed or partial runs.

## Do Not Use This Guide For
- Deep implementation details for OCR/model internals.
- Database schema migration procedures.
- CI pipeline maintenance.

## For Agents: Support Interaction Contract
Response shape:
1. Plain explanation.
2. Numbered steps.
3. Canonical check against `APP_KNOWLEDGE.md`.
4. Uncertainty note when needed.

Define unavoidable technical terms in one sentence.

## Canonical Deference Rule
This user guide is not canonical architecture truth. Defer to `APP_KNOWLEDGE.md`, and treat source code as final truth on conflict.

## Quick Start (No Technical Background)
1. Open the LegalPDF browser app in `live` mode.
2. Select your PDF.
3. Choose target language.
4. Choose output folder.
5. Click `Start Translate`.
6. Open output DOCX when run completes.

## Ordinary automatic layout in builds containing the October 9 update

Fresh ordinary translations can produce a separate automatically formatted Word candidate from complete source page images and retained translated paragraphs. It may keep source-supported headings, columns, panels, emphasis and spacing. The app labels it **unreviewed**; inspect every actual output page, wording, names, numbers and order against the PDF before delivery. Translation length can change wrapping or page count. The raw Word file and its source-page map remain retained. [HANDOFF](../HANDOFF.md) identifies the installed build and real-document acceptance limits.

When an optional layout instruction cannot safely fit its container, the app can retain the text and show a review warning. A separator inside a column stays as text; a complete footer block inside columns stays in those columns instead of moving into Word's footer area. Inspect the retained line or footer in Word before delivery, including page-number placement. The warning does not mean wording was removed or that the footer is anchored to the bottom of the page. Fresh primary files explicitly use modern Word compatibility mode.

**Image Auto** includes the whole page image in the initial translation request even when selectable or OCR text exists. **Image Always** also supplies it. Extracted text is an aid: outlined writing, notes inside images and other visual text can be absent from the text layer. **Image Off** sends text only and displays a coverage qualification. None of these settings certifies completeness; check both the PDF and final Word file.

In builds containing the October 18 fresh-run fix, leaving **Resume** checked still starts the normal fresh translation and automatic layout when the run folder has no previous work. When a saved run exists, Resume keeps its saved translation and layout recipe; an older text-only run does not silently acquire a new paid layout stage.

If automatic layout fails after a fully settled recorded attempt, **Recover Source Layout** can make a separate paid layout request using the already translated wording. The app shows its current per-page bound and keeps the earlier charge and result. If a complete saved response was rejected locally and now passes validation, a bounded continuation reuses it and requests only missing page layouts. Each charge is counted once. This explicit action also works after an exact same-checkpoint Resume. Pending or uncertain charges, changed evidence and already selected outputs need resolution rather than another paid attempt. **Rebuild DOCX** is local and makes no new provider request when the retained evidence is intact. If no automatic candidate is available, inspect the raw file and make a current delivery choice before saving.

Keep the app running until an unfinished Gmail batch is finalized. Its active email session is held in memory; restarting the app does not restore that unfinished batch for normal Save/draft completion. Re-preparing the email starts a separate batch.

## Reviewing an ordinary Arabic translation in Word

The installed browser app produces editable Word output through ordinary **Start Translate**. Review the actual Word pages against the source before delivery. In the November 2 release, all three tested Arabic documents completed unattended; their case-specific results are in the [handoff](../HANDOFF.md). Longer translated text can move a closing group to a new page. Check that each heading, value, signature and printed folio still belongs to its original group. Rules, spacing and artwork can look different.

Eligible ordinary Arabic jobs with 1–12 selected pages receive a separate source inventory, correction and independent meaning check. The primary translation keeps its saved model; the separate review uses its saved review model. Only correction receives the bounded job context and relevant preferred terms. Source meaning takes priority: explicit details and relationships must survive without inventing an interpretation. Every selected page must be covered. Image Off remains text only; page-image coverage depends on the saved image setting.

An eligible fresh job has one automatic repair cycle when a complete review finds a repairable defect, or when a completed correction introduces an eligible consistency error such as repeated numbers. The replacement must pass all translation checks and a fresh independent review. The allowance does not reset on Resume. An unchanged repair, exhausted allowance, unresolved source or uncertain charge stops further work. Older saved jobs keep their original behavior and evidence.

The formatted Word file remains **unreviewed** until you inspect its wording and every page. The installed workflow can restore safe paragraph order and eligible mixed-direction clock/folio display while preserving text. Layout warnings still need review. **Recover Source Layout** can reuse complete, settled page responses; when all required responses are valid, local recovery needs no new provider request. Missing pages may require the paid recovery already shown by the app. Check the saved quote and result rather than assuming every recovery is free.

Use the normal review and delivery controls before Save or Gmail. Failed or partial files remain diagnostic evidence; a later successful candidate does not erase their history.

## Readable Word output and local rebuilds

Translations remain editable Word files. The compact writer uses readable Arial 11 pt for Arabic and Times New Roman 10.5 pt for English/French, deliberate margins, intact accented Latin names and Word page numbers. Turn source-page breaks off for compact reflow; leave them on when you need a separate Word start for every source page. Fonts are not reduced and legal text is not shortened to force a page count.

In the isolated October 20 update, a new complete ordinary translation can keep a clear terminal page label, including Arabic `ص. 1`, without an additional generated counter only when the original PDF independently proves matching lower-page labels for every selected page. Local numbering may restart between joined documents. Partial, ambiguous or unproven output keeps normal numbering; older saved jobs retain their original assembly recipe. Before this update, matching translated labels used the earlier saved numbering rules. Inspect actual Word pages and check [installed-build status](../HANDOFF.md).

In builds containing the October 16 source-folio update, automatic layout can also keep printed source fractions without adding a duplicate Word counter, including a fraction at the end of a contact paragraph. This needs complete matching evidence for every selected page. Printed source numbering stays intact; uncertain pages and older saved candidates keep their original behavior. Inspect all actual output pages, because source numbering can differ from Word's final page count. Check [installed-build status](../HANDOFF.md).

For saved runs with complete matching source/translation structure, the writer can preserve notice columns, tables, source-based paragraph gaps and real section headers/footers. Each joined document can have different headers, different footers or neither. Uncertain material stays in the text for review. Repeated translated labels use one recorded wording, with original variants retained separately for review.

The footer/spacing follow-up is accepted and passed local integration checks. With source-page breaks off and complete matching saved structure, it keeps clear space around headers/body text and can place a proven contact block at the bottom of a complete one-source-page output. That exception does not turn an isolated heading or legal paragraph into repeated page furniture. Publication and app verification were approved; confirm the current canonical build contains this release before assuming daily-use availability. The [completed integration plan](../exec_plans/completed/2026-09-09_footer_spacing_integration.md) records the accepted scope, not a claim about every new translation.

Before the October 9 ordinary automatic-layout update, the live translation pipeline produced page text without these block associations. Those historical runs retain readable typography, mixed-script handling and page numbering, but do not gain source-exact columns or headers by replay. A local rebuild is not certification of legal accuracy. The separate structured-translation/model upgrade was not activated by that earlier formatting release.

The separate block-based translation protocol integrated in PR #295 remains opt-in; the ordinary automatic-layout update does not enable that protocol. A temporary verification setting does not enable it permanently. Digital pages with trustworthy structure can retain tables and paragraph relationships; scans without reliable layout evidence still need manual layout review. Returning the assigned blocks does not mean a legal reviewer approved their meaning. Model upgrades and lower-cost claims still need their own evaluation.

The integrated follow-up checks preserve exact accented names (for example, the fictional name Álvaro Exemplo) in Arabic and allow simple scanned pages to use real headers/footers only when the retained OCR and image evidence support it. Joined documents still keep their own section boundaries. Older scans without that evidence, complex layouts and unclear tables remain available as editable text for review; a more expensive translation model does not supply missing layout evidence. Word inspection found an Arabic clock-ordering bug despite correct saved text. A local formatter correction now keeps ordinary complete clocks such as `09:30` together, including when rebuilding saved translations. Its automated checks and fresh one-page Arabic Word layout check pass, and the user approved the corrected preview. Exact accented-character checks were also tightened. Local validation, final GitHub checks, merge and canonical integration verification are complete; the [implementation closeout](../exec_plans/completed/2026-09-09_structured_new_translations.md) records the results. The accepted synthetic layout and guarded browser checks are not proof of real legal accuracy, every document's pagination, provider readiness or cost savings. Global defaults remain unchanged. The [current handoff](../HANDOFF.md) records the completed, qualified real-document acceptance results and their remaining limits; these results do not certify every document’s translation or pagination.

Use `... > Rebuild DOCX` with retained page outputs to change formatting locally without buying another translation. Keep intermediates when you want later rebuilding; old text-only runs remain supported. Check the final Word file before delivery and resolve any existing review findings. Rebuilding does not erase earlier translation warnings or change recorded API costs.

For opt-in structured runs, changing page breaks or other formatting can reuse the saved translation. If you manually edit a saved page-text file, automatic resume stops to protect the original evidence; rebuilding can still create a separate Word file with a review warning. Edits made directly in Word stay in that Word file and are not imported by rebuilding. Missing or damaged structure files require explicit recovery, not an automatic paid retry. Turning off intermediate retention keeps the final Word file but removes the evidence needed for later resume/rebuild.

Automatic Word-to-PDF export is not needed for translation DOCX creation. Translations stay in Word. The separate honorarios export retains its editable DOCX and now creates a verified fresh PDF through an isolated Word operation. PDFs/PNGs generated for development layout checks remain internal evidence only.

## Correct wording after translation

In builds containing the October 12 repair, a text paragraph ending with one ordinary page break supports wording replacement while retaining that break. Adding or deleting that paragraph, moving the break, or changing fields and other unsupported controls remains blocked. After approval, inspect the entire corrected Word document again. Check [installed-build status](../HANDOFF.md) before assuming this repair is available.

In builds containing the October 10 translation-review completion update, use **Correct translated text** to replace, add or remove wording in a completed ordinary translation. Compare with the source, review the before/after changes, approve the corrected copy, then inspect its complete Word layout. **Review text changes saved in Word** can import supported edits from the app's working copy for the same explicit approval. Rebuilding alone does not import Word edits. See the [correction steps](REVIEWED_SOURCE_AND_DOCX_USER_GUIDE.md#correct-wording-in-a-completed-translation) and [current installed-build status](../HANDOFF.md).

In builds containing the October 15 repair, wording approval refreshes review status for that selected copy. Inspect the complete output and finish the separate Arabic Word review when required before Save or Gmail confirmation. Review of an earlier copy does not approve a later correction. While either required review remains pending, the result shows **Review required** and Save remains unavailable. Check [installed-build status](../HANDOFF.md).

The chosen revision supplies the final word count, download and Gmail attachment. The original translation and API charges are retained. Source-image findings can help locate possibly missing text, but you must verify them against the source; no findings does not mean the translation is complete.

## If Warnings Appear Before The Run Starts
Two warnings matter for OCR-heavy work.

### 1. xhigh cost/time warning
If the warning says `xhigh` can multiply cost and time, choose:
1. `Switch to fixed high`

Use `Proceed` only if you intentionally want the slower, more expensive `xhigh` setting.

### 2. OCR-heavy runtime warning
If the warning says local OCR is unavailable and the document appears OCR-heavy, choose:
1. `Apply safe OCR profile`

That applies this safer profile for the current run only:
- `OCR mode = always`
- `OCR engine = api`
- `Image mode = off`
- `Workers = 1`
- `Effort policy = fixed_high`
- `Resume = off`
- `Keep intermediates = on`

It does not silently overwrite your saved defaults.

## Main Screen Layout
- Left sidebar: the calm first-level buttons are `New Job`, `Recent Jobs`, and sometimes `Gmail`. Less-common pages stay under `More`.
- `Dashboard`, `Settings`, `Profile`, `Power Tools`, and `Extension Lab` are still available, but they now behave as secondary/operator surfaces rather than the normal first screen.
- `New Job`: the default daily shell. It stays focused on source PDF, target language, output folder, bounded advanced settings, run status, and the bottom action rail.
- `Gmail`: a dedicated compact handoff screen for exact-message review and attachment selection. Deeper Gmail session/finalization work stays in same-tab drawers instead of appearing inline on the main shell.
- `Settings` and `Dashboard` now surface the main operator checks for this browser-first flow: Translation Auth, OCR Provider, Native Host, and Word PDF export canary readiness.
- `Recent Jobs`: the main secondary production page, with the latest saved rows visible first and deeper translation/interpretation history kept behind collapsible sections.
- `Run Status`: progress bar, current task text, and page/image/error summary.
- Bottom action rail: `Start Translate`, `Cancel`, and `...`.
- `Settings > Appearance` now gives you two real live themes:
  - `dark_futuristic` for the brighter raised cyan-glass look
  - `dark_simple` for a quieter darker look with the same layout and controls
- `live` mode is the real-work browser surface. `shadow` mode is the isolated test copy that keeps separate settings, job log, and outputs.
- The browser app is now the preferred daily-use surface. The Qt shell remains a supported fallback, not the default starting point.
- `...` opens:
  - `Analyze Only`
  - `Resume Translation`
  - `Rebuild DOCX`

## Terms in Plain English
- Target language: The language you want the final document in.
- Analyze-only: A mode that inspects extraction quality without translating.
- Retry: The app making another attempt after a failed page response.
- OCR: Reading text from page images when normal extraction is poor. When left blank in Settings, Gemini OCR defaults to `gemini-3.5-flash-lite` with automatic fallback to `gemini-3.8-flash` and built-in Windows OCR (`pt-PT`) if available.
- Run summary: A final report about what happened in the run.
- Live mode: The real browser-app path that uses your real settings, job log, outputs, and Gmail workflow.
- Shadow mode: The isolated browser-app path used for development, testing, or safe experiments.

## Multi-Window Workspaces
Use this when you want to work on more than one translation job at the same time.

### Open another workspace
1. Open another browser tab or browser window with a different workspace URL.
2. Or duplicate the current browser app tab and switch the `workspace=` value.
3. Use the Qt `New Window` path only if you are intentionally working in the fallback desktop shell.

### How it behaves
1. Each browser workspace is independent.
2. The current workspace stays visible in the URL, so separate tabs are easier to tell apart.
3. `New Run` still resets only the current workspace.
4. A busy workspace does not block another browser tab; you can open and prepare another job while the first one is running.
5. Unstarted form edits stay local to that workspace until you explicitly start a task.

### Run jobs in parallel
1. Start the first job in one workspace.
2. Open another workspace and set up the second job there.
3. Use a different effective output target if you want both jobs to run at once.
4. The app keeps workers, dialogs, progress, and summaries local to each workspace.

### Duplicate target protection
- The app blocks a second `translate`, `analyze`, `rebuild`, or `queue` start when it would reuse the same resolved run folder as an active workspace.
- In practice, the collision usually means the same source file, target language, and output folder would produce the same `<outdir>/<pdf_stem>_<LANG>_run/`.
- When this happens, use `Focus other workspace` or change the output folder / target language before retrying.

### Gmail intake + workspaces
- The browser app live server now owns the normal Gmail intake bridge for all live browser workspaces when the bridge is enabled.
- After a successful handoff, the browser extension opens or focuses the fixed live browser workspace `gmail-intake`.
- Failed or rejected handoffs stay on the current Gmail tab and report the problem with the Gmail-page banner instead of opening a stale browser-app tab.
- Gmail-related settings stay global in `live` mode, but `shadow` mode stays isolated on purpose and does not own the real Gmail bridge.

## Analyze + OCR Advisor
Use Analyze when you want the app to inspect the PDF before spending translation time or money.

1. Open `Advanced Settings`.
2. Click `Analyze`.
3. Wait for the app to generate `analyze_report.json`.
4. If the app sees weak text extraction or layout risk, it can show an OCR Advisor recommendation.
5. The recommendation can suggest a different OCR mode and image mode.
6. In the GUI, `Apply` uses that recommendation for the next run only.
7. `Ignore` keeps your current settings and records that choice in the run metadata.

If no advisor appears, that usually means the app did not see enough evidence to recommend a change.

## Review Queue
After a run, the app can mark higher-risk pages for human review.

1. Open `Tools > Review Queue...`.
2. Check the flagged page numbers, scores, reasons, and suggested action.
3. Export the queue if you want review files outside the app.
4. The export creates both CSV and Markdown files for the same queue.

If the Review Queue opens empty, the app did not flag any pages for extra review in that run.

Arabic citation-heavy pages now contribute more signal here than before. Large numeric mismatch, citation mismatch, and bidi-warning counts no longer stay near-zero risk just because the run completed successfully.

The updated translation guidance asks every language to preserve uncertainty, conditions, deadlines and whether an act is merely requested or already completed. Check those points against the source, including whether a procedural instruction means submitting the case for a ruling. These instructions improve the translation contract; they do not certify a completed translation.

## Save to Job Log

In builds containing the future-translation fixes, the standard rate is **EUR 0.027 per word for English, French and Arabic**, with totals rounded to cents. Counts and rates update the calculated total immediately; choose **Set total manually** when you intend a different fee, including zero. Existing saved rows retain their historical amounts and profit. API cost is USD and fees are EUR, so a new profit stays uncalculated. Check the [current handoff](../HANDOFF.md) for application status and the separate saved-rate correction.

In builds containing the October 15 repair, manual API costs survive recount/Save for the same document, including explicit zero. They reset on another job or selected revision. Computed layout costs remain read-only. A manual estimate does not settle unknown historical charges. These fixes require a build verified in the [current handoff](../HANDOFF.md).

The app counts whitespace-separated tokens in supported document stories; native Word can count punctuation differently. Review the displayed count before generating fees. Existing fee files/drafts do not update when you edit a historical row. Total wording supports one document or a combined batch.

For completed translations, **Source layout and delivery** lets you review source associations, correct the geometry manually, build and inspect a separate formatted Word copy, then explicitly select it for normal saving and Gmail staging. The original remains preserved. See the [step-by-step review guide](REVIEWED_SOURCE_AND_DOCX_USER_GUIDE.md#review-a-completed-translations-layout). Once a layout review is prepared, resolve pending operations and choose a current delivery copy before saving.

After a successful run, the app can prefill the Job Log dialog using the latest run artifacts.

1. Finish a translation.
2. Open `Tools > Save to Job Log...`.
3. Confirm the prefilled values when available:
   - run ID
   - target language
   - total tokens
   - estimated API cost
   - quality risk score
   - translated output word count
4. Edit any field you want before saving.
5. Use `Open translated DOCX` if you want to reopen the current run's final or partial DOCX from inside the dialog.
6. On smaller screens, scroll inside the dialog instead of expecting the whole form to stay visible at once.
7. `Run Metrics` and `Amounts` start collapsed by default so the main case and service fields stay easier to reach first.

The prefill helps, but you still stay in control of the saved row.

In builds containing the reviewed-word-count fix (see [current status](../HANDOFF.md)), save your Word edits before saving the case or confirming the Gmail attachment. The app recounts that saved DOCX and updates calculated amounts; a different amount you entered explicitly is retained. Gmail confirmation counts the copy it will attach. If the file cannot be read, save and close it, then try the save step again. A historical job-log edit stays manual, and an already-created fee PDF or draft is not automatically revised by later Word edits.

For Arabic target runs, the app inserts a Word review step before `Save to Job Log` opens. In builds with the automatic-layout update, it opens an owned working copy and can adopt saved formatting-only direction/alignment changes into a distinct exact-download revision, while retaining the raw and automatic copies. Use `Open in Word` to reopen it. If save detection misses, choose `I saved the Word file` after saving (`Continue now` in older builds), or `Continue without changes` only when you intentionally made no edit. Changed wording needs explicit review rather than silent adoption. Later unadopted edits do not replace a selected copy. The browser does not auto-run `Align Right + Save` for you. In Word, use the visible **Right-to-Left** paragraph-direction button and **Align Right** button, then save and close the file. Confirm actual paragraph direction in Word; an assumed keyboard shortcut is insufficient evidence of RTL.

The translation completion area now treats the detailed run report as a normal run artifact. `Generate Run Report` writes or refreshes `<run_dir>/run_report.md`, downloads it immediately once, and leaves `Download Run Report` available afterward for repeat sharing. This stays available even while an Arabic Word review step is still unresolved. For Gmail-started runs, the same report keeps the `Gmail Intake / Batch Context` section and now labels `run tokens` separately from `billed total (includes reasoning)`.

`Words` means translated output words. Initial run summaries use this precedence:
1. final DOCX
2. partial DOCX
3. `pages/page_*.txt`
4. `0`

`Expected total` and `Profit` are recalculated from that translated-output word count.

Interpretation rows use the same Job Log window but a different editing mode:
- translation-only fields are hidden instead of shown as inactive
- the main visible date becomes the service date
- `Autofill from PDF header` can fall back to a manual PDF picker
- the visible distance input is one one-way KM field tied to `service_city`
- the saved one-way distance is reused automatically for that service city when the selected profile already has one recorded

## Job Log window
Use `Tools > View Job Log` when you want to review or correct saved rows later.

1. Use the pen button in `Actions` to open the full `Edit Job Log Entry` form for that row. That form now scrolls internally on smaller screens instead of opening off-screen.
2. Double-click a visible value when you want a quicker inline edit. That row switches to `Save` / `Cancel`, and the rest of the table waits until you finish that edit.
3. Use the trash button only when you want to remove a saved row completely. The app asks for confirmation first.
4. Historical rows can still open the full edit dialog even if the original source PDF is no longer available. Translation rows disable `Autofill from PDF header` in that case, while interpretation rows can still use that action through a manual PDF picker fallback. `Open translated DOCX` still works when the saved translated DOCX path still resolves.
5. Drag a column divider to resize it. Double-click the divider if you want that column auto-fitted again.
6. If the Job Log becomes wider than the window, use the horizontal scrollbar instead of squeezing the headers.
7. The app remembers your manual Job Log column widths.
8. In the full edit dialog, fixed-choice fields such as `Job type`, `Lang`, and saved entity/city lists are picked from dropdowns instead of being typed directly. Use the small `+` button when you need a new saved entity or city.
9. Editable dates still accept `YYYY-MM-DD`, but the app now also gives you a calendar popup. The calendar starts on Monday.

## Interpretation Honorarios
Use this flow when you need a `Requerimento de Honorários` for interpreting work rather than a translated document.

### Start the row
1. Use either `Tools > New Interpretation Honorários...` for the direct save-first path, or open `Tools > View Job Log`.
2. In `Job Log`, use `Add...` and choose one of these interpretation entry paths:
   - `Blank/manual interpretation entry`
   - `From notification PDF...`
   - `From photo/screenshot...`
   - `Choose from Google Photos` from `New Job > Interpretation`, when you want one user-selected Google Photos image
3. Confirm the case, service, and date fields before saving the row.
4. If a photo, screenshot, or Google Photos import did not contain an explicit service entity or city, the form still opens and lets you fill those fields in manually.

### Google Photos path
1. Use Google Photos only from the Interpretation panel. It does not translate the selected image and does not use target-language controls.
2. Connect Google Photos if needed. If a browser popup is blocked, use `Open Google sign-in`.
3. Click `Choose from Google Photos`. If the Google Photos Picker does not visibly open, use `Open Google Photos Picker`.
4. Select exactly one non-private photo first and finish the Picker flow. A Google Photos `Done` screen means selection has completed.
5. LegalPDF imports the selected image into the existing photo/OCR autofill path and opens `Review Case Details`.
6. Google Photos `createTime` and any downloaded EXIF date can help prefill the service date when OCR does not find one, but the date remains editable and should be checked before generating the honorários document.
7. Google Photos place/location labels shown in Google Photos are not available through the Picker import used by LegalPDF. Confirm `service_city` and `case_city` from OCR/document text or manual review.

### Service city and distance rules
1. `Service same as Case` starts enabled for interpretation rows unless the imported data already proves a different service location.
2. While that option stays on, the service entity and service city mirror the case values, so the `SERVICE` section can stay collapsed until you actually need to change it.
3. The service city is the travel-distance city for interpretation honorários.
4. The visible KM field is the one-way distance only.
5. When the current profile already has a saved distance for that service city, the app fills it in automatically.
6. If you change the service city, the KM field refreshes from that city when the selected profile has a saved distance.
7. If you type a new one-way distance and save the row, the app remembers that value for that service city in the current profile.

### Generate the document
1. If you used `Tools > New Interpretation Honorários...`, save the row first and the export dialog opens automatically. Otherwise, open the saved interpretation row or keep the edit dialog open.
2. Click `Gerar Requerimento de Honorários...` when you are using the Job Log path.
3. Use the profile selector if needed.
4. The interpretation export dialog keeps the main case/profile controls visible first and groups secondary detail into `SERVICE`, `TEXT`, and `RECIPIENT` sections. `RECIPIENT` usually stays collapsed until you need to override the case-derived addressee.
5. On smaller screens, scroll inside the honorários dialog. The action buttons stay anchored at the bottom.
6. The export saves and retains the honorários DOCX first, then makes one attempt to generate and verify a sibling PDF with the same basename. Its Word export allowance is 45 seconds, with brief bounded cleanup; there is no automatic timeout retry.
7. `Include transport/distance sentence in honorários text` starts enabled. Leave it on in the normal case, and turn it off only when the court is handling transport separately and that sentence should be omitted.
8. The addressee auto-completes the case city for generic court entities. The body keeps the saved `service_date`, but the footer date before the signature always uses the day you generate the document.
9. If automatic PDF export fails, the dialog keeps the saved DOCX usable locally and leaves any previous good PDF unchanged. Use the manual recovery steps below; an older PDF is never reported as a newly successful export.
10. Manual/local interpretation exports can offer a fresh Gmail draft when the saved row has `Court Email`, Gmail draft prerequisites are ready, and the honorários PDF was generated successfully.

### If honorários PDF export is blocked

The app uses a checked, separate Word instance and a temporary source copy; it does not take over or force-close your existing Word documents. An uncertain earlier operation blocks another attempt until safe recovery is confirmed.

1. Do not rerun a successful translation. Keep the saved honorários DOCX.
2. For a busy export, wait for that operation to finish.
3. For an uncertain-cleanup warning, save all your open Word work before closing Word normally, then retry from the app. Never discard unsaved work just to clear a warning.
4. If the warning persists, open the honorários DOCX in Word, export it to PDF manually and review every page. Choose `Select existing PDF...` where offered, or continue local-only with the saved files.
5. Review the final PDF before email use. Do not change Trust Center/security settings or assume Office needs reinstalling; retain the diagnostic details if support is needed.

## Honorarios + Gmail Drafts

The translation batch's finalization form supports an optional recipient block and an unchecked translator-declaration option. A blank recipient override addresses the named institution. Review the wording before creating the fee documents. Selecting the declaration adds editable text and a blank signature line; it never signs the document. These choices apply to this batch, preserving profile identity/payment details, saved defaults and previous fee files.

If you generate a `Requerimento de Honorários`, the app can also prepare a Gmail draft to the row's `Court Email`.

### Current run
From `Save to Job Log`, the app already knows the translated DOCX from the current run. In the normal case, it should not ask you to pick that file again before creating the Gmail draft.

### Historical Job Log rows
From `Job Log`, the app now tries this order for the translated attachment:
1. stored final translated DOCX path
2. stored partial translated DOCX path
3. exact `run_id` recovery from normal output locations
4. manual `.docx` picker only if the row is legacy, stale, or ambiguous

If the app has to ask you once for a translated DOCX on a legacy row, it saves that path back into the row so the same row should not ask again next time.
You can use the pen action first if a historical row needs case/court corrections before exporting honorários or creating the Gmail draft.

This Gmail-draft branch always applies to translation honorários. Interpretation honorários can also produce Gmail drafts:
- manual/local interpretation exports create a fresh non-threaded draft and attach the honorários PDF only
- Gmail-intake interpretation notice exports create a threaded reply draft and attach the honorários PDF only

## Gmail Intake Batch Replies

In builds containing the October 12 repair, **Resume Recovery** and **Continue Gmail step** reopen the retained run for the current attachment. They do not start a paid retry. Use **Resume Translation** afterward when you intend to retry failed pages. If the retained job is unavailable, recovery reports that condition without preparing a fresh run; **Redo current attachment** remains separate. A browser refresh and an app-server restart have different recovery limits; unfinished sessions in older builds are not restored automatically after a server restart.
Use this when the source files already arrived in Gmail and you want one reply draft back in the same thread.

### Setup
1. In `Settings > Keys & Providers > Gmail Drafts (Windows)`, enable the Gmail intake bridge.
2. Use the browser app in `live` mode for real Gmail work. `shadow` mode is only for isolated testing and diagnostics.
3. Normal use no longer requires copying the bridge token and port into the unpacked extension options page. Use the options page or `Extension Lab` for diagnostics only.
4. Keep LegalPDF Translate and Gmail on the same Windows host as Windows `gog`.

### Run the batch
1. Open Gmail in Edge or Chromium.
2. Expand exactly one message in the target thread.
3. Click the extension toolbar action once. If the browser app is closed but the live Gmail bridge is configured, the native host can auto-start the canonical checkout without visible CMD windows, then the current Gmail tab redirects into the LegalPDF Gmail workspace. Failed pre-redirect handoffs stay in Gmail with a banner error.
4. Choose the Gmail intake mode in the review dialog. Use `Return to Gmail` if you need to go back to the original Gmail message:
   - `Translation` for the existing translation batch flow
   - `Interpretation notice` for one selected court-notice attachment that should not be translated
5. The review dialog starts with a compact summary banner. Use its info button when you need the sender, Gmail account, or output-folder details.
6. In `Translation` mode, review the supported attachments from that exact message, select one or more files, and set the Gmail batch target language before preparation starts.
7. In `Interpretation notice` mode, select exactly one supported PDF or image attachment. Translation-only controls stay hidden in that mode.
8. Open the attachment preview when you need to inspect a file before proceeding.
9. For translation PDFs, page `1` is the default. Scroll through the preview and click `Start from this page` only if translation should begin later. Interpretation notice imports do not use start-page semantics.
10. `Prepare selected` stages the files, and already previewed files are reused when possible instead of being downloaded again.
11. Translation mode then opens `New Job` in a prepared state instead of auto-starting immediately. The prepared summary shows the seeded attachment, target language, start page, and OCR/image settings so you can confirm them before clicking `Start Translate`.
12. Fresh Gmail prepares start as new runs by default. They seed `Resume = off`, `Keep intermediates = on`, `Image mode = auto`, `OCR mode = auto`, and `OCR engine = local_then_api` unless you intentionally change those values before starting.
13. Interpretation-notice mode downloads the original notice, extracts the case and service metadata, opens the interpretation `Save to Job Log` confirmation, then opens interpretation honorários export.
14. After each successful translation, Arabic items pause in the Word review gate. The dialog opens the owned working DOCX in Word and continues after a detected manual save. If Word lost focus or save detection misses, reopen with `Open in Word`, then choose `I saved the Word file` after saving (`Continue now` in older builds), or `Continue without changes` only if you made no edit. Review the exact selected download before the Gmail handoff.
15. If you want to rerun the same current unconfirmed Gmail attachment without a cold start, use `Redo Current Attachment`. It resets only the translation side for that attachment, keeps the Gmail batch session intact, reapplies the same launch context, and waits for a manual `Start Translate`. If the old job is still running or cancelling, cancel it first. If you click the extension again for a new message, a fresh handoff should replace any recovered completed batch automatically. Use `Open Last Finalization Result` only when you want the previous finalized batch details.
16. Translation mode then opens `Save to Job Log` and requires a confirmed save before continuing to the next item. In the browser completion drawer, use `Save this Gmail attachment` to confirm the batch item. If you already used `Save case record`, the record can exist while Gmail still says it is ready to save; the Gmail confirmation reuses that saved row. Do not start another translation or repeatedly save the same case.
17. When all selected translation files are confirmed, the app can generate one honorários export using the combined translated word count for the batch.
18. The honorários export retains the DOCX and makes one bounded attempt to generate and verify a sibling PDF with the same basename; it does not automatically retry a timeout.
19. If translation honorários generation succeeds, the PDF exists and the Gmail connection permits draft creation, the app creates one reply draft in the original thread with all translated DOCXs plus that single honorários PDF.
    In builds containing the October 17 wording repair, the opening uses `a tradução solicitada` for one translated DOCX and `as traduções solicitadas` for multiple DOCXs, excluding the fee PDF from that count. The original reply subject stays unchanged; a manual single-translation draft uses `Tradução` in its new subject. Existing drafts need separate editing; see [HANDOFF](../HANDOFF.md) for installed status.
20. If interpretation honorários generation succeeds, the PDF exists and the Gmail connection permits draft creation, the app creates one reply draft in the original thread with the generated honorários PDF only.
21. If preview or `Prepare selected` fails before a translation run exists, the Gmail diagnostics area now preserves the current selection/start-page state and offers `Generate Failure Report`.
22. Before `Finalize Gmail Batch Reply`, the app now checks whether the real Word PDF export path is ready. If it says blocked, fix that readiness issue first instead of rerunning translation.

### Batch rules
- Gmail intake is fail-closed. The batch does not start unless the extension can identify one exact open Gmail message and the app accepts the localhost handoff.
- In normal browser-first use, the live bridge owner should be the LegalPDF browser app server. Qt ownership is fallback/coexistence only.
- If a second click arrives while the same tab is still redirecting or hydrating for the current handoff, the extension can show wait guidance. Stale “already preparing” state from an older click should clear instead of blocking a fresh attempt.
- Bridge transport should leave diagnostics with `bridge_context_posted=true`, `source_gmail_url` present, and a current `handoff_session_id`. Successful intake additionally requires the exact message and attachment list to load. `Pending load` or failed loading is not intake acceptance. The app's Gmail helper needs its own connection; a signed-in browser or assistant connector does not supply that connection.
- The app fetches only the exact intake message, not the whole thread.
- The review list hides inline/signature/media junk and shows only supported source attachments from that exact message.
- PDF preview uses a lazy continuous-scroll viewer so large documents can be inspected before translation without rendering every page up front.
- Before clicking **Prepare selected** or **Continue** in the browser app, choose an existing writable output folder; create a new folder first if needed. An explicitly entered missing folder is rejected before a session is created. If you leave the field blank, the app uses a valid saved output folder or its workspace Gmail-output folder.
- Fresh Gmail translation starts use Gmail attachment-scoped run folders and checkpoints. Legacy generic folders such as `Auto_FR_run` are not valid fresh-start resume targets for a new Gmail attachment.
- For Arabic Gmail items in builds with the automatic-layout update, a qualified Word formatting edit becomes the selected DOCX used downstream for that batch item. This manual finish does not approve source geometry or certify translation accuracy.
- Every confirmed item in the batch must end with the same `case_number`, `case_entity`, `case_city`, and `court_email`.
- If any confirmed item differs, stop and split the email into separate reply batches.
- The final Gmail result is always a draft only. The app does not auto-send.
- A Gmail connection that can read attachments may still lack permission to create drafts. If finalization reports insufficient permissions, keep the generated translation and honorários files: draft failure does not mean translation failed. Inspect the finalization result before retrying; changing the Google connection's permissions is a separate setup decision.
- Keep the app running until downloads finish. If Edge asks whether the local LegalPDF address may download multiple files, review that prompt while the app is still open. Check the browser's Downloads list; an app output link alone does not prove a file was saved to your computer.
- If you accidentally choose an existing translated DOCX filename while saving honorários, the app auto-renames the honorários file instead of overwriting the translation.
- Gmail draft creation blocks duplicate attachment paths and translated artifacts that are actually honorários content.
- Interpretation honorários keep the saved `service_date` in the body, but the footer date before the signature always uses the day you generate the document.

## Queue Runs
Use queue mode when you want several PDFs to run in order.

### GUI queue flow
1. Open `Advanced Settings`.
2. Pick a queue manifest file (`.json` or `.jsonl`).
3. Click `Run Queue`.
4. Watch `Queue status` as jobs move through `pending`, `running`, `done`, `failed`, or `skipped`.
5. If you stop the queue, completed jobs stay completed and untouched jobs remain resumable.
6. Turn on `Rerun failed only` if you want the next queue run to retry only failed jobs from checkpoint state.

### CLI queue flow
Run queue mode from terminal like this:

```bash
legalpdf-translate --queue-manifest queue.jsonl --lang EN --outdir out
legalpdf-translate --queue-manifest queue.jsonl --rerun-failed-only true --lang EN --outdir out
```

Queue mode writes these sidecar files next to the manifest:
- `<manifest_stem>.queue_checkpoint.json`
- `<manifest_stem>.queue_summary.json`

## Troubleshooting
1. Easiest manual launch on Windows: double-click `LegalPDF Browser App (Live).cmd` on the Desktop if it exists, or run `.\.venv311\Scripts\python.exe -m legalpdf_translate.shadow_web.server --open`.
2. If you want the live browser app without keeping a terminal attached, run `.\.venv311\Scripts\python.exe tooling/launch_browser_app_live_detached.py`.
3. If setup commands fail with `html.entities` or `idna` import errors, run `powershell -ExecutionPolicy Bypass -File scripts/setup_python311_env.ps1 -Recreate`, then activate `. .\.venv311\Scripts\Activate.ps1`.
4. If output is missing pages, check if run stopped early and use resume.
5. If run is slow, lower worker count and retry.
6. If text quality is poor, run Analyze first and inspect OCR routing or advisor recommendations before translating again.
7. If terminology is inconsistent, review glossary settings and rerun affected pages. Recurring Portuguese court/prosecution headers are now matched as phrase-level institutional entries, so if a header is still wrong, capture the exact header lines instead of only the case-specific body text.
8. If no advisor appears after Analyze, the app may have found no strong signal for a better OCR/image setting.
9. If queue mode will not start, confirm the manifest file exists and each job has valid PDF/output information.
10. If a queue was interrupted, rerun it with the same manifest; completed jobs should be skipped automatically.
11. If the Review Queue is empty, that means no pages crossed the app's current risk threshold.
12. OCR can improve difficult scans, but it still depends on source quality and cannot fully repair a badly scanned page.
13. For OCR-heavy runs, start with pages `1-2`, then `3-4`, then `5-7`.
14. If you click `Cancel and wait`, the app now waits only for the active request deadline instead of appearing indefinitely frozen.
15. If a run stops partially, use `Generate Run Report` before retrying. The app now writes or refreshes `<run_dir>/run_report.md`, downloads it once immediately, and keeps `Download Run Report` available for repeat access. The stop dialog still includes suspected cause, halt reason, and request timing details when available.
16. If a historical honorários Gmail draft still asks you to pick the translated DOCX, that means the row has no stored artifact path and exact `run_id` recovery did not find one unique valid match. After one successful manual selection, the row should be healed and stop asking again.
17. If `Autofill from PDF header` is available on an interpretation row without an attached source PDF, that is expected. The app now asks you to choose the PDF manually for that autofill pass.
18. If an interpretation row shows the wrong travel distance, check the `Service city` first. The saved KM value is keyed to that service city.
19. If Gmail intake says the app is not listening, confirm the bridge is enabled in `live` mode. A normal toolbar click can auto-start the browser app, so repeated listener errors usually mean a bridge or launch-target problem instead of “app closed”.
20. If Gmail says the handoff is already in progress, wait for that launch or use its focus guidance. That status is meant to point you to the existing browser-app handoff, not to open another tab.
21. If the app shows `Gmail intake bridge unavailable`, treat that as a port/process conflict first. The listener on `127.0.0.1:<port>` should normally belong to the LegalPDF browser app live server, not `pytest`.
22. If Gmail intake says auto-launch is unavailable from this checkout, refresh the extension diagnostics and verify the native host can still see this repo worktree.
23. If Gmail intake says the token is invalid, treat that as a Settings/native-host mismatch and refresh diagnostics instead of editing the extension options page manually.
23. If Gmail intake cannot identify the open Gmail message, collapse extra messages and leave exactly one expanded message visible.
24. If the Gmail review dialog shows no files, the email likely had no supported attachments or Gmail exposed only inline/signature/media parts.
25. If you cancel `Save to Job Log` during a Gmail batch, the remaining attachments stop by design.
26. If the Gmail batch warns that case/court metadata differ, split that email into separate batches instead of forcing one reply.
27. If you skip or fail honorários generation at the end of a Gmail batch, the app does not create the Gmail reply draft in V1.
28. A WSL-only `gog` smoke is not enough for final Gmail intake validation. The signed-in browser, Windows app, and Windows `gog` must be checked on the same host.
29. If translation itself fails, inspect `run_report.md` and `run_summary.json` first. Arabic failures include `validator_defect_reason`, `ar_violation_kind`, and sample snippets. If the failed page already used an image, changing Images auto to always does not address the same validation failure; inspect the reported details. OCR advice remains separate. In Gmail batches, the current attachment stays in a recovery state until its translation succeeds.
30. If the current Gmail attachment was already translated once and you want to run it again without closing the app, use `Redo Current Attachment` instead of `Reset Gmail Workspace`. `Redo` keeps the batch session and only resets the translation side for the current unconfirmed attachment. If a previous finalized batch is still recoverable, that recovered result should stay secondary and must not block a fresh extension handoff.
31. If translation succeeded but finalization/draft behavior is wrong, inspect `_gmail_batch_sessions/<session_id>/gmail_batch_session.json` under the effective output folder before debugging Gmail transport or attachments again.
32. If the Arabic review dialog says Word automation failed, stay on Windows: use `Open in Word` or the default Windows handler, save manually, then choose `I saved the Word file` if save detection misses (`Continue now` in older builds). WSL-only validation is not enough for this path.
33. If a second window is blocked before start, read the run-folder warning literally: another active workspace already owns that exact output target. Change output folder or language, or wait for the owner workspace to finish.
34. If the browser app opens but a stale shell or old browser module graph appears, manual hard refresh should not be the normal fix. Reload the extension if needed and let the exact localhost tab recover first.
35. If live Gmail says it is running from a noncanonical build, use `Restart from Canonical Main`. Preview and `Prepare selected` stay blocked for normal live Gmail work until the canonical runtime is restored.
36. If Gmail/browser preparation fails before a run exists, use `Generate Failure Report` from the Gmail diagnostics area. That artifact now captures browser/build context plus the raw PDF worker/module failure details that happened before `run_dir` existed.
37. If Gmail finalization is blocked or already completed and you want the last-step operator artifact, use `Generate Finalization Report` from the finalization drawer. That report stays available for blocked states, recoverable warning states, and successful draft creation.

## Cost Guardrails (CLI)
Use this when you run from terminal and want cost protection.

Builds containing the reviewed accounting implementation strengthen this
protection: run reports distinguish known all-request cost from incomplete
or unpriced usage. A BLOCK cap needs verified prices and conservative request
limits before any provider request; without them it stops. WARN/no cap keeps
its existing behavior. The private acceptance allowance is not a new global
cap on your translations. See the [current handoff](../HANDOFF.md) for the
verified build and qualified real-document acceptance status.

In these builds, Resume protects saved work even when the original job began
as a new run. Missing accounting/checkpoint evidence requires explicit recovery;
it does not silently purchase the translation again. The automatic save-row
suggestion uses local text; explicit autofill is a separate user action.

1. Set a budget cap:
   - `legalpdf-translate --pdf <file> --lang EN --outdir <dir> --budget-cap-usd 3.50`
2. Choose behavior if estimate exceeds cap:
   - `--budget-on-exceed warn` (default): shows warning and continues.
   - `--budget-on-exceed block`: stops before page processing.
3. Optional profile label:
   - `--cost-profile-id default_local`
4. Check the run report and `run_summary.json` for:
   - `budget_decision`, `budget_decision_reason`, `budget_pre_run`, `budget_post_run`.

## Canonical Checkpoints for Agents
- Runtime behavior: `APP_KNOWLEDGE.md`
- Workflow specifics: `docs/assistant/workflows/TRANSLATION_WORKFLOW.md`
- Data/persistence behavior: `docs/assistant/workflows/PERSISTENCE_DATA_WORKFLOW.md`

## Opening an incomplete run

Open **Recent Work**, expand **Translation Runs**, and choose **Open run**. The app takes you to that run. If a failed or cancelled run has a partial Word file, **Download partial DOCX** appears beside its status. It contains only the completed source-page translations and is clearly marked incomplete. Opening it does not restart translation. These fixes are available in canonical builds containing PR #300; check the [current handoff](../HANDOFF.md) for the verified build and testing limits.

For an eligible retained run, explicit **Resume Translation** continues unfinished pages using the matching source and saved run settings while retaining completed pages and earlier charges. Availability depends on verified run evidence; not every incomplete run is resumable. Review every completed output before saving or finalizing Gmail. Check the [current handoff](../HANDOFF.md) for the verified installed build and testing limits.
