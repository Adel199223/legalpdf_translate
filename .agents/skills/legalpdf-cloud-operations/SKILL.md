---
name: legalpdf-cloud-operations
description: >-
  Run LegalPDF Translate and LegalPDF Honorários operationally inside Antigravity
  Remote Agents (from mobile or web) while the Windows workstation is offline.
  Automatically handles natural-language requests (translate documents, exclude
  pages, prepare single or shared-transport fee requests, list history/yesterday's
  requests, retrieve earlier DOCX/PDF deliverables) without requiring slash
  commands or technical syntax. Strictly separates Operational Mode (default) from
  Development Mode (explicit code/fix requests only).
---

# LegalPDF Cloud Operations (Operational Skill)

Use this skill automatically whenever the user asks (in plain natural language or via `/legalpdf-cloud-operations`) to translate a document, analyze/OCR a summons or photo, prepare single or shared-transport interpreting fee requests, check operational history or yesterday's fee requests, or retrieve earlier PDF/DOCX deliverables in a Remote Agent / cloud session.

### Natural-Language Request Routing (No CLI Syntax Required From User)
- `"Check whether I received any new translation requests today"` / `"Find the latest translation request from the court"` → run **read-only** `gmail-intake-list --query "has:attachment newer_than:2d"` (or court/sender search) → show concise non-confidential metadata (sender, date, subject, attachment filenames — NEVER dump private body text).
- `"Translate the PDF attached to the latest email into Arabic"` / `"Translate the document from this email into French and prepare a reply"` → `drive-pull --state-only` → lock + `hydrate` → `gmail-download-attachment` → `translate --lang <AR|EN|FR> [--start-page 2] --source-message-id <MSG_ID> --source-thread-id <THREAD_ID>` → verify OOXML/RTL → `drive-push --subfolders ops,deliverables` → if reply requested, `gmail-create-translate-reply-draft` (concise Portuguese court reply with attached `.docx`, verified via `get-draft`) → unlock & clean.
- `"Translate this document into Arabic"` → `drive-pull --state-only` (`--include-inbox` if referencing Drive inbox) → lock + `hydrate` → `translate --lang AR` → push `ops,deliverables` → unlock & clean.
- `"Translate this into French, ignoring the first page"` → same flow with `--lang FR --start-page 2`.
- `"Prepare the fee request for this document"` → `drive-pull --state-only` → lock + `hydrate` → `honorarios-intake` (from email attachment via `gmail-download-attachment`, uploaded image, or Drive `inbox/`) → Clarification Gate (only ask missing facts) → `honorarios-prepare` (push `pending,deliverables`) → **`gmail-create-honorarios-draft`** (reuses matching unsent draft if retrying, creates verified unsent Gmail draft with real `draft_id`/`message_id`/`thread_id`, and records `--delivery-stage drafted`, NEVER `sent`) → `drive-push --subfolders ops,pending,deliverables` → unlock & clean. (If native Gmail CLI is unavailable/unauthorized, fall back cleanly to `honorarios-record --delivery-stage generated` + copy-ready manual Gmail handoff!)
- `"Prepare both fee requests with shared transport"` → run `honorarios-intake` for both inputs → Clarification Gate → `honorarios-prepare -- --intake <a.json> <b.json> --email-grouping shared_visit` → push `pending,deliverables` → `gmail-create-honorarios-draft` (or fallback `honorarios-record` + manual handoff) → push `ops,pending,deliverables` → unlock & clean.
- `"Show me the fee requests I prepared yesterday"` / history check → **read-only fast path**: `drive-pull --state-only` + `hydrate` (no lock push needed) → inspect hydrated `gmail-draft-log.json` / `duplicate-index.json` / `job_log.sqlite3` filtered cleanly.
- `"Have I already sent the fee request for this case?"` / `"Check which of yesterday's fee requests I actually sent"` / `"Reconcile my manually sent fee requests with my Honorários records"` → `drive-pull --state-only` + `hydrate` → `gmail-verify-sent [--case-number ... | --since-date ...]`: clearly distinguish `already_verified_sent`, `generated_pdf_only`, `existing_gmail_draft`, `user_confirmed_manual_sent`, `independently_verified_sent` (exact PDF SHA-256 match in Gmail Sent), `ambiguous_sent_candidate` (ask user, never auto-mark), `missing_draft_unverified` (never infer sent simply because a draft vanished), and `unverified_error`. To persist confirmed Gmail Sent matches into encrypted state, acquire lock → run `gmail-verify-sent --apply --ops-dir /tmp/legalpdf_drive/ops` → `drive-push --subfolders ops` → unlock & clean.
- `"Get / show the PDF/DOCX I generated earlier"` → `drive-pull --subfolders deliverables` (or list Drive `deliverables/`).
- `"I saved the Gmail draft for case <X> (not sent yet)"` → lock + `hydrate` → `honorarios-mark-status --ops-dir /tmp/legalpdf_drive/ops -- --case-number "<X>" --stage drafted` → `drive-push --subfolders ops` → unlock & clean.
- `"I manually sent the fee request for case <X> through Gmail today"` (explicit user confirmation ONLY) → lock + `hydrate` → `honorarios-mark-status --ops-dir /tmp/legalpdf_drive/ops -- --case-number "<X>" --stage manual_sent --user-confirmed-sent [--sent-date YYYY-MM-DD]` → `drive-push --subfolders ops` → unlock & clean.
- **Gmail Draft & Safety Boundary (IMMUTABLE):** NEVER send emails (`send`, `send-draft`, `send-with-attachment`, `reply`, `forward`, `react` are strictly forbidden), NEVER delete/trash emails or drafts (`trash`, `delete-draft`), ALWAYS ask first before archiving or modifying existing drafts, NEVER touch unrelated emails/drafts, and NEVER delete unreconciled files from `LegalPDF-Cloud-Ops/deliverables/` or `ops/`.
- **PDF upload constraint fallback:** Antigravity Remote Mode chat `+` rejects direct `.pdf` uploads, so for non-email PDFs instruct users to upload into **Google Drive → `LegalPDF-Cloud-Ops/inbox/`** (while PDFs received by email are downloaded directly via `gmail-download-attachment`).

## 1. Mode Separation (CRITICAL)

### Operational Mode (Default)
Enter **Operational Mode** automatically for any request to translate documents, OCR/analyze notices or photos, check duplicates, or prepare fee requests:
- Execute the **actual** LegalPDF workflows via `tooling/legalpdf_cloud_ops.py` (never improvise translations, accounting calculations, or simplified templates).
- **DO NOT** edit source code, **DO NOT** run software tests, **DO NOT** create Git branches, and **DO NOT** commit or push anything to GitHub.
- **DO NOT** print raw confidential judicial text, IBANs, NIFs, API keys, trip keys, or OAuth tokens into chat replies. Keep outputs to concise metadata, clarification questions, and deliverable file paths/links.
- Enforce **Single-Active-Session**: acquire the Drive session lock before mutating state and release it when done.
- If a genuine technical limitation blocks execution, stop, explain the exact error, and propose a safe workaround rather than editing application source code.

### Development Mode (Explicit Request Only)
Enter **Development Mode** ONLY if the user explicitly asks for code changes, bug fixes, new features, or architectural work.

## 2. Pre-Flight & Session Hydration

1. Verify environment configuration without printing secret values (`LEGALPDF_CLOUD_OPS_KEY`, plus Gemini/OpenAI credentials via Network secrets or restricted env vars).
2. Always run cloud CLI commands with the Python 3.11 cloud venv (`CLOUD_PY="${HOME}/.venv-cloud/bin/python"; [ -x "$CLOUD_PY" ] || CLOUD_PY=".venv-cloud/bin/python"`), ensure both attached repos are checked out to `feat/cloud-operations`, and ensure `LEGALPDF_HONORARIOS_REPO` points to `honorarios-interpreting`.
3. **Fast Incremental State Pull & Safe Reuse:**
   - **Read-only checks** (history, status, yesterday's requests): pull only encrypted state (no lock push needed):
     ```bash
     CLOUD_PY="${HOME}/.venv-cloud/bin/python"; [ -x "$CLOUD_PY" ] || CLOUD_PY=".venv-cloud/bin/python"
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-pull --local-root /tmp/legalpdf_drive --state-only
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py hydrate \
       --runtime-dir /tmp/legalpdf_cloud_session \
       --snapshot /tmp/legalpdf_drive/snapshot/cloud_ops_snapshot.lpdfcloud \
       --ops-dir /tmp/legalpdf_drive/ops \
       --pending-dir /tmp/legalpdf_drive/pending \
       --locks-dir /tmp/legalpdf_drive/locks
     ```
   - **Mutating jobs** (translations or fee requests): keep `/tmp/legalpdf_drive` across turns when continuing inside an already-open conversation (avoiding the ~60s fresh-container setup AND skipping cached unchanged Drive files!), acquire lock, push `locks`, hydrate, execute, push `ops,pending,deliverables`, release lock, push `locks`, and clean temporary plaintext runtime dirs:
     ```bash
     CLOUD_PY="${HOME}/.venv-cloud/bin/python"; [ -x "$CLOUD_PY" ] || CLOUD_PY=".venv-cloud/bin/python"
     SID="sess-$(date -u +%Y%m%d%H%M%S)"
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-pull --local-root /tmp/legalpdf_drive --state-only # add --include-inbox only when reading from Drive inbox/
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py acquire-lock --locks-dir /tmp/legalpdf_drive/locks --session-id "${SID}"
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders locks
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py hydrate \
       --runtime-dir /tmp/legalpdf_cloud_session \
       --snapshot /tmp/legalpdf_drive/snapshot/cloud_ops_snapshot.lpdfcloud \
       --ops-dir /tmp/legalpdf_drive/ops \
       --pending-dir /tmp/legalpdf_drive/pending \
       --locks-dir /tmp/legalpdf_drive/locks \
       --session-id "${SID}"
     ```
   - When retrieving earlier completed files, pull deliverables on demand with `drive-pull --local-root /tmp/legalpdf_drive --subfolders deliverables`.
4. Inspect `hydration_state.json`:
   - If `empty_duplicate_state_warning` or `snapshot_stale_warning` is `true`, STOP and ask the user explicitly before running Honorários `prepare`.
   - If `unresolved_pending_ops` or `active_external_locks` is non-empty, STOP and resolve the interrupted session cleanly with the user (`resolve-pending`) before creating any new PDF or fee request.

## 3. LegalPDF Translate & Native Gmail Workflow (Operational Mode)

1. **Optional Gmail Intake (`gmail-intake-list` / `gmail-download-attachment`):**
   ```bash
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py gmail-intake-list --query "has:attachment newer_than:7d" --max 10
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py gmail-download-attachment \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --message-id "<MSG_ID>" \
     [--filename "<exact-filename>"]
   ```
   - Prefer `--filename "<name>"` (or omit both `--filename` and `--attachment-id` when the message has a single PDF/image), because Gmail rotates `attachmentId` across separate `messages.get` calls.
2. **Run Actual `TranslationWorkflow`:**
   ```bash
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py translate \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --input "<path-to-pdf-or-image>" \
     --lang AR \
     --outdir /tmp/legalpdf_cloud_session/out \
     --ops-dir /tmp/legalpdf_drive/ops \
     --deliverables-dir /tmp/legalpdf_drive/deliverables \
     [--source-message-id "<MSG_ID>" --source-thread-id "<THREAD_ID>"]
   ```
   - Pass `--start-page N` / `--end-page M` / `--max-pages K` whenever the user specifies page exclusions or ranges; add `--render-preview` when visual layout verification is needed and LibreOffice/Poppler are present.
   - Verify `ooxml_validation.valid_ooxml == true` and (for `AR`) `ooxml_validation.rtl_verified == true`.
3. **Optional Threaded Gmail Reply Draft (with attached `.docx`):**
   ```bash
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py gmail-create-translate-reply-draft \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --docx "<deliverable_docx>" \
     --message-id "<MSG_ID>"
   ```
   - Checks existing Gmail drafts first to avoid duplicates, writes a concise Portuguese reply matching house style, verifies via `gmail readonly get-draft`, and returns `draft_id` + `gmail_draft_url` (`send_allowed: false`).
4. **Push, Release Lock & Wipe Plaintext Runtime:**
   ```bash
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders ops,deliverables
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py release-lock --locks-dir /tmp/legalpdf_drive/locks --session-id "${SID}"
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders locks
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py cleanup-session --runtime-dir /tmp/legalpdf_cloud_session
   ```

## 5. Google Calendar, Google Sheets & Google Docs Coordination (Remote Workspace)

- **Google Calendar:** Allow read-only schedule, appointment extraction from Gmail summonses, and conflict checks freely; ALWAYS ask explicit approval before creating, modifying, accepting, declining, or deleting events. Never treat a calendar event as proof that an interpreting assignment occurred, and never auto-prepare Honorários claims from calendar entries.
- **Google Sheets:** LegalPDF Honorários (`duplicate-index.json` / `gmail-draft-log.json` / `interprete_canonical_v1`) remains the sole authoritative accounting ledger. Only create or update specifically requested on-demand reports/dashboards without modifying unrelated spreadsheets or fabricating missing financial figures.
- **Google Docs:** Read and draft requested non-court documents/notes cleanly without modifying unrelated Docs or replacing LegalPDF's `.docx` pipeline.

## 4. LegalPDF Honorários Workflow (Operational Mode)

Preserve `interprete_canonical_v1`, accounting/transport rules, clarification gates, duplicate detection, and `draft_only: true` / `send_allowed: false`:
1. **Intake**:
   ```bash
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py honorarios-intake \
     --runtime-dir /tmp/legalpdf_cloud_session \
     -- --file "<path-to-pdf-or-photo>" --allow-ai true
   ```
2. **Clarification Gate**:
   - If `needs_info == true` or `questions` is non-empty, ask the user the exact `formatted_questions` in chat. Never invent case numbers, completed dates, payment entities, court emails, or transport kilometers.
   - If `blocked == true`, `set_aside == true`, `duplicate_found == true`, `already_issued_fee_note == true`, or `review_status in {"excluded", "active_draft", "error"}`, report the exact guard status and stop.
   - **Portuguese PDF Addressee & Locality Guardrail:** Even when the user chats in English on mobile, never copy English conversational words (such as `office`, `court`, or `police station`) verbatim into Portuguese PDF fields (`payment_entity`, `addressee`, or `service_place`). Resolve against hydrated `data/court-emails.json` and `data/service-profiles.json` official Portuguese names first; when no directory record matches, confirm the exact official Portuguese entity name including the city/locality (for example, `Ministério Público de <Cidade>` or the official Portuguese tribunal/DIAP name) before calling `honorarios-prepare`.
   - Apply user answers via `"$CLOUD_PY" tooling/legalpdf_cloud_ops.py honorarios-review --runtime-dir /tmp/legalpdf_cloud_session -- --intake <path> --answers "<answers>"`.
3. **Prepare Canonical PDF & Pending Reservation**:
   ```bash
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py honorarios-prepare \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --pending-dir /tmp/legalpdf_drive/pending \
     --locks-dir /tmp/legalpdf_drive/locks \
     --session-id "${SID}" \
     --deliverables-dir /tmp/legalpdf_drive/deliverables \
     -- --intake <intake1.json> [<intake2.json> --email-grouping shared_visit]
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders pending,deliverables
   ```
4. **Create Verified Unsent Gmail Draft (Primary Path) & Record Cloud Operation:**
   - First try native Gmail draft creation (checks existing drafts first to prevent duplicates, attaches validated canonical PDF(s), verifies via `gmail readonly get-draft`, and immediately records real `draft_id`/`message_id`/`thread_id` as `drafted`, NEVER `sent`):
     ```bash
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py gmail-create-honorarios-draft \
       --runtime-dir /tmp/legalpdf_cloud_session \
       --payload <prepared.draft.json> \
       --ops-dir /tmp/legalpdf_drive/ops \
       --pending-dir /tmp/legalpdf_drive/pending \
       --deliverables-dir /tmp/legalpdf_drive/deliverables \
       --pending-operation-id "<pending_operation_id>"
     ```
   - **Manual Fallback:** If the native Gmail CLI is unavailable or unauthorized, record `--delivery-stage generated` via `honorarios-record` and present copy-ready `to`, `subject`, `body`, and Drive deliverable location:
     ```bash
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py honorarios-record \
       --runtime-dir /tmp/legalpdf_cloud_session \
       --ops-dir /tmp/legalpdf_drive/ops \
       --pending-dir /tmp/legalpdf_drive/pending \
       --deliverables-dir /tmp/legalpdf_drive/deliverables \
       --pending-operation-id "<pending_operation_id>" \
       -- --payload <prepared.draft.json> --delivery-stage generated
     ```
   - Always push encrypted `ops`, `pending`, and `deliverables`:
     ```bash
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders ops,pending,deliverables
     ```
5. **Gmail Draft Safety, Sent Verification & Explicit Status Updates:**
   - **Never send emails** and **never infer that an email was sent** merely because a draft was created or disappeared.
   - To check whether fee requests were actually sent (matching Sent messages + exact PDF attachment SHA-256 hashes):
     ```bash
     # Read-only check:
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py gmail-verify-sent --runtime-dir /tmp/legalpdf_cloud_session [--case-number "<X>" | --since-date YYYY-MM-DD]
     # Persist independently verified sent matches into encrypted ops (lock held):
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py gmail-verify-sent --runtime-dir /tmp/legalpdf_cloud_session --apply --ops-dir /tmp/legalpdf_drive/ops [--case-number "<X>" | --since-date YYYY-MM-DD]
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders ops
     ```
   - Ambiguous metadata-only matches (`ambiguous_sent_candidate`) or missing drafts (`missing_draft_unverified`) ALWAYS stop and ask the user before marking sent.
   - When the user **explicitly confirms** they manually saved a draft or sent an email, run `honorarios-mark-status` and push `ops`:
     ```bash
     # Mark unsent Gmail draft saved:
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py honorarios-mark-status \
       --runtime-dir /tmp/legalpdf_cloud_session \
       --ops-dir /tmp/legalpdf_drive/ops \
       -- --case-number "<X>" --stage drafted
     # Mark sent ONLY after explicit user confirmation:
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py honorarios-mark-status \
       --runtime-dir /tmp/legalpdf_cloud_session \
       --ops-dir /tmp/legalpdf_drive/ops \
       -- --case-number "<X>" --stage manual_sent --user-confirmed-sent [--sent-date YYYY-MM-DD]
     "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders ops
     ```
   - Never report the operation as persisted until `drive-push` completes with `"persisted": true`.
6. **Unlock & Cleanup** (run even if an operation stops cleanly):
   ```bash
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py release-lock --locks-dir /tmp/legalpdf_drive/locks --session-id "${SID}"
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive --subfolders locks
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py cleanup-session --runtime-dir /tmp/legalpdf_cloud_session
   ```

## 5. Google Calendar, Google Sheets & Google Docs Coordination (Remote Workspace)

- **Google Calendar:** Allow read-only schedule, appointment extraction from Gmail summonses, and conflict checks freely; ALWAYS ask explicit approval before creating, modifying, accepting, declining, or deleting events. Never treat a calendar event as proof that an interpreting assignment occurred, and never auto-prepare Honorários claims from calendar entries.
- **Google Sheets:** LegalPDF Honorários (`duplicate-index.json` / `gmail-draft-log.json` / `interprete_canonical_v1`) remains the sole authoritative accounting ledger. Only create or update specifically requested on-demand reports/dashboards without modifying unrelated spreadsheets or fabricating missing financial figures.
- **Google Docs:** Read and draft requested non-court documents/notes cleanly without modifying unrelated Docs or replacing LegalPDF's `.docx` pipeline.
