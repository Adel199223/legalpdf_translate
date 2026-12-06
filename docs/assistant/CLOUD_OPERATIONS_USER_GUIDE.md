# LegalPDF Cloud Operations — Mobile User & Return Guide (Production-Activated)

Your **LegalPDF Cloud Operations** environment (`antigravity.google.com` → **Remote Agents `☁` → LegalPDF Cloud Operations**) is production-activated and connected to private encrypted storage in **`LegalPDF-Cloud-Ops`** on Google Drive (`adel.belghali@gmail.com`, owner-only).

It carries your real allowlisted settings (`gemini-4-neon`, Gemini OCR fallback, `gemini-decision-1`), **AR (`60`) / EN (`58`) / FR (`58`) personal glossaries + `lemma_cache.json`**, Honorários profile/IBAN/tax wording, **`14` court emails**, **`10` transport destinations (including Cuba = 26 km)**, **`9` service profiles**, **`16` precedents**, **`205` duplicate-index records**, and **`82` draft-log records** — with zero API keys, zero Gmail OAuth tokens, and `send_allowed: false`.

---

## Everyday Mobile Workflow (Samsung Galaxy S25 Ultra)

1. **Open Antigravity in Cloud Mode:** Open **[antigravity.google.com](https://antigravity.google.com)** on your phone, verify **Remote Agents (`☁`)** is active (not `Remote Control` / laptop), and select **LegalPDF Cloud Operations**.
2. **Start or reuse a conversation:** Tap **New Conversation** (~1 min fresh boot + ~7s Drive state sync), or **reuse an already-open conversation** (`~0.7s` cached sync) — Temporary plaintext session files are wiped cleanly after every job.
3. **Source documents — directly from Gmail (primary) or Drive/upload (fallback):**
   - **Court emails & attachments (no manual Drive copy needed):** Simply ask Antigravity in plain language to check today's emails, find the latest court notice, or translate/prepare a fee request from an email attachment. It downloads PDF/image attachments straight from Gmail into the isolated cloud session.
   - **PDFs from phone storage (important):** Antigravity's chat `+` button currently rejects `.pdf` files in Remote Mode. For non-email PDFs, save them into **Google Drive app → `LegalPDF-Cloud-Ops` → `inbox`** first and name the file in chat.
   - **Photographs (`.jpg`/`.png`):** Either upload directly with the chat `+` button OR save into **`LegalPDF-Cloud-Ops/inbox/`** first.
4. **Use plain natural language (no technical commands required):**
   - *"Check whether I received any new translation requests today."* / *"Find the latest translation request from the court."*
   - *"Translate the PDF attached to the latest email into Arabic."* / *"Translate the document from this email into French and prepare a reply."*
   - *"Translate this document from Drive inbox into Arabic."* / *"Translate this PDF into French, ignoring the first page."*
   - *"Prepare the fee request for this document."* / *"Prepare both fee requests with shared transport."*
   - *"Have I already sent the fee request for this case?"* / *"Check which of yesterday's fee requests I actually sent."* / *"Reconcile my manually sent fee requests with my Honorários records."*
   - *"Show me the fee requests I prepared yesterday."* / *"Show or retrieve the Word document / PDF I generated earlier."*
5. **Answer Honorários clarification questions concisely:** If asked numbered questions (for example, actual completed date or physical venue), reply by number (`1. ...`, `2. ...`). Never guess missing details.
6. **Download deliverables & never delete before return reconciliation:**
   - Open **Google Drive app → `LegalPDF-Cloud-Ops` → `deliverables`** (stored per operation under `deliverables/translate/<op_id>/` and `deliverables/honorarios/<op_id>/` with human-readable filenames so concurrent/same-named jobs never overwrite each other) or ask Antigravity to list/retrieve them.
   - **Do NOT delete any `.docx` / `.pdf` from `deliverables/` (or files from `ops/`) while away** if they have not yet been reconciled back into Windows — `reconcile-return` verifies SHA-256 checksums of every deliverable during import. Session locks (`locks/`, checked with `verify-lock` / `renew-lock`) are cooperative best-effort single-session guards across Drive rather than atomic distributed locks, so avoid launching competing concurrent cloud sessions against the same Drive state. *(You may clean old `inbox/` source PDFs once finished.)*
7. **Verified Unsent Gmail Drafts, Multi-Layer Send Protection & Sent Reconciliation:**
   - **Draft-only Gmail execution:** For both translation reply drafts (attaching your validated `.docx`) and Honorários fee requests (attaching canonical `.pdf`), Antigravity creates an **actual unsent Gmail draft** (reusing an existing matching draft on retry to avoid duplicates) and records the real Gmail draft ID as **`drafted`**, never `sent`.
   - **Multi-layer send/delete block (command & harness level):** Even in **Always Proceed (Turbo)** mode, outbound Gmail send and delete commands remain blocked at four command/application layers: (1) Antigravity Remote permission rules (`Deny` send/delete), (2) `AGY_UNATTENDED=1` in the `gmail` CLI, (3) workspace `PreToolUse` command hooks, and (4) LegalPDF's `_run_gmail` allowlist and `draft_only: true` / `send_allowed: false` code guards. *(Note: Gmail OAuth scopes themselves are broad, so keeping your final review/Send manual in Gmail remains part of the safety design.)*
   - **Review & send in Android Gmail:** Open **Drafts** in the Gmail app on your Samsung Galaxy S25 Ultra, verify recipient, subject, text, and attachment(s), and tap **Send** yourself.
   - **Manual handoff fallback:** If the native Gmail plugin is ever disconnected, LegalPDF automatically falls back to copy-ready `To` / `Subject` / `Body` text plus the PDF in `deliverables/`.
   - **Sent verification (`verified_sent` vs. `manual_sent`):** LegalPDF never assumes an email was sent when a draft is created or disappears. Ask Antigravity to check Gmail Sent (matching exact PDF SHA-256 hashes cleanly for `verified_sent`) or explicitly confirm a manual send yourself (`manual_sent`); ambiguous matches always ask you first.
8. **Google Calendar, Sheets, Docs & Proactive Briefings:**
   - Ask naturally for upcoming interpreting appointments, schedule conflicts, suggested calendar entries (always asks your approval before saving), on-demand Honorários reporting in Google Sheets, or morning/afternoon/weekly briefings. Calendar events never trigger automatic Honorários claims, and LegalPDF Honorários remains your authoritative accounting ledger.
9. **Android screen-lock tip:** If your phone screen locks while a long job runs, Google's cloud container keeps working in the background — unlock and refresh/reopen the chat to see the finished output.

---

## Privacy, Encryption & Storage Matrix

| Folder / Component | Client-Side Encrypted? | Notes |
|---|---|---|
| `LegalPDF-Cloud-Ops/snapshot/` (`*.lpdfcloud`) | **Yes (AES-256-GCM, `LEGALPDF_CLOUD_OPS_KEY`)** | Allowlisted settings, glossaries, courts, destinations, duplicate ledgers; zero secrets/paths. |
| `LegalPDF-Cloud-Ops/ops/` (`*.lpdfop`), `pending/`, `locks/` | **Yes (AES-256-GCM)** | Append-only encrypted operation journals (including explicit manual-sent status updates), pending reservations, and session locks. |
| `LegalPDF-Cloud-Ops/inbox/` | **No (Google Drive TLS + at-rest)** | Source PDFs/photos uploaded from phone; remove source files when no longer needed. |
| `LegalPDF-Cloud-Ops/deliverables/` | **No (Google Drive TLS + at-rest)** | Directly readable `.docx` and `.pdf` deliverables for Android opening/Gmail attachment; **keep until Windows return reconciliation completes**. |
| `LegalPDF-Encrypted-Backups` & `master_recovery_key.json` | **Isolated offline** | Refused in code by `cloud_ops.py`; keep both `master_recovery_key.json` and `trip_cloud_key.txt` backed up outside the laptop. |

---

## Return-from-Algeria Reconciliation Procedure (Windows)

Once your repaired Windows laptop is back online, import all cloud-generated translations, fee requests, status updates (`prepared`/`drafted`/`submitted`/`manual_sent`/`verified_sent`), and deliverables cleanly with zero duplicates:

1. **Pull encrypted cloud records and deliverables to a temporary Windows staging folder:**
   ```powershell
   cd C:\Users\FA507\.codex\legalpdf_translate
   $env:PYTHONPATH = "C:\Users\FA507\.codex\worktrees\cloud-operations\legalpdf_translate\src"
   .\.venv311\Scripts\python.exe ..\worktrees\cloud-operations\legalpdf_translate\tooling\legalpdf_cloud_ops.py drive-pull `
     --local-root "$env:TEMP\lpdf_cloud_return" `
     --state-only --include-deliverables
   ```
2. **Run a read-only dry run first (zero changes written):**
   ```powershell
   .\.venv311\Scripts\python.exe ..\worktrees\cloud-operations\legalpdf_translate\tooling\legalpdf_cloud_ops.py reconcile-return `
     --ops-dir "$env:TEMP\lpdf_cloud_return\ops" `
     --deliverables-dir "$env:TEMP\lpdf_cloud_return\deliverables" `
     --deliverables-dest "$env:USERPROFILE\Documents\LegalPDF-Cloud-Deliverables" `
     --translate-appdata "$env:APPDATA\LegalPDFTranslate" `
     --honorarios-root "C:\Users\FA507\Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do" `
     --honorarios-repo "C:\Users\FA507\.codex\worktrees\cloud-operations\honorarios-interpreting" `
     --key-file "C:\Users\FA507\LegalPDF-Cloud-TripKey\trip_cloud_key.txt"
   ```
   Confirm `"status": "dry_run"`, `"conflicts": []`, and inspect `pending_ops`, `translate_rows_pending`, `honorarios_duplicate_entries_pending`, `honorarios_draft_log_entries_pending`, and `deliverables_to_copy`.
3. **Apply the idempotent import (creates pre-reconcile backups & verifies SHA-256 of every deliverable):**
   Run the exact same command with `--apply` added at the end. Running it again later safely skips already-reconciled operations (`"pending_ops": 0`, zero duplicates inserted).
4. **Verify & back up immediately:**
   ```powershell
   .\.venv311\Scripts\python.exe tooling\legalpdf_backup.py backup
   Remove-Item "$env:TEMP\lpdf_cloud_return" -Recurse -Force
   ```
   Open `http://127.0.0.1:8877/` to confirm your imported translations and fee requests appear cleanly, and check Gmail Sent/Drafts inside Honorários before retiring the temporary trip key or deciding whether to merge `feat/cloud-operations` into `main`.
