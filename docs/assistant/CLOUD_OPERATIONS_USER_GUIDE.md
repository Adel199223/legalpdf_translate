# LegalPDF Cloud Operations — Everyday Mobile & Return Guide

This guide explains how to operate **LegalPDF Translate** and **LegalPDF Honorários** from your phone while your Windows computer is switched off, and how to safely reconcile completed work when you return to Windows.

---

## Before Departure (One-Time Setup on Windows)

1. Generate a dedicated trip-only encryption key directly to an owner-only file (never reuse your `master_recovery_key.json` and never print it in chat):
   ```powershell
   .\.venv311\Scripts\python.exe tooling/legalpdf_cloud_ops.py generate-key
   ```
   Save this key in your password manager and paste it into Antigravity **Project Settings > Environment > Environment variables** as `LEGALPDF_CLOUD_OPS_KEY`.
2. Configure restricted-spend API credentials in **Project Settings > Environment**:
   - **Recommended**: store `GEMINI_API_KEY` (`x-goog-api-key` → `generativelanguage.googleapis.com`) and `OPENAI_API_KEY` (`Authorization: Bearer` → `api.openai.com`) in **Network secrets** where supported by outbound HTTP injection, or use dedicated restricted-spend **Environment variables** (`GEMINI_API_KEY`, optional `OPENAI_API_KEY`). Always set hard monthly spend caps and disable Antigravity **Enable Telemetry**.
3. Export a minimal, secret-free encrypted operational snapshot (preferences, glossaries, court directories, duplicate-prevention ledgers — zero secrets and zero historical documents):
   ```powershell
   .\.venv311\Scripts\python.exe tooling/legalpdf_cloud_ops.py export-snapshot --output C:\temp\cloud_ops_snapshot.lpdfcloud
   ```
4. Upload `cloud_ops_snapshot.lpdfcloud` to a dedicated private Google Drive folder named **`LegalPDF-Cloud-Ops/snapshot/`** (strictly separate from `LegalPDF-Encrypted-Backups`).
5. On [antigravity.google.com](https://antigravity.google.com), open **LegalPDF Cloud Operations**, connect both GitHub repositories (`legalpdf_translate` and `honorarios-interpreting`, both owned by `Adel199223`), and connect the **Google Drive** Marketplace plugin.

---

## Everyday Mobile Workflow (Samsung Galaxy S25 Ultra)

1. **Which website/app to open**: Open Chrome or Samsung Internet on your phone and go to **[antigravity.google.com](https://antigravity.google.com)** (optionally install it as a home-screen web shortcut).
2. **Which project to select**: Select **LegalPDF Cloud Operations** in the project switcher (ensure **Remote** mode, not a local PC under Remote Control).
3. **How to start or reuse a conversation (fast path)**: Tap **New Conversation** (takes ~1 minute the first time while Google prepares the isolated cloud environment), or **reuse an already-open cloud conversation** in **LegalPDF Cloud Operations** to skip fresh-container setup — the agent safely refreshes Google Drive state, acquires a session lock, and cleans up temporary plaintext files between jobs.
4. **How to upload a PDF or photograph**:
   - **Recommended for confidential judicial files**: Upload the PDF/photo to private Drive folder `LegalPDF-Cloud-Ops/inbox/`, then paste its filename/Drive link in chat so document content does not sit directly in chat upload history.
   - **Direct upload**: Tap the attachment (`+` / paperclip) icon in the chat box to upload a PDF or camera photo (up to 8 MiB per file).
5. **What to say in plain language (no commands needed)**:
   - *"Translate this document into Arabic."*
   - *"Translate this into French, ignoring the first page."*
   - *"Prepare the fee request for this document."*
   - *"Prepare both fee requests with shared transport."*
   - *"Show me the fee requests I prepared yesterday."*
   - *"Show or retrieve the PDF/Word document I generated earlier."*
7. **How to answer missing-information questions**: If LegalPDF asks numbered questions (e.g., completed service date, physical venue, or transport), reply with numbered answers (e.g., `1. 2026-10-22` or `2. Posto da GNR Exemplo`). Never guess — if you omit something, LegalPDF pauses safely.
8. **How to download generated Word documents (`.docx`)**: Download the generated `.docx` from the chat artifact/file link OR open **Google Drive > `LegalPDF-Cloud-Ops/deliverables/translate/`** on your phone.
9. **How to download generated fee request PDFs**: Download the generated `.pdf` from the chat artifact/file link OR open **Google Drive > `LegalPDF-Cloud-Ops/deliverables/honorarios/`** on your phone.
10. **How to prepare Gmail drafts safely**: Copy the exact validated recipient (`To`), `Subject`, and Portuguese `Body` provided by LegalPDF into your Android Gmail app, attach the downloaded PDF, and **Save as Draft** (or send manually after reviewing). Automated email sending is permanently disabled (`send_allowed: false`).
11. **How to retrieve previously completed work**: Open **Google Drive > `LegalPDF-Cloud-Ops/deliverables/`** at any time, or ask in a new conversation: *"Hydrate my LegalPDF Cloud Operations session and list the latest completed deliverables."*
12. **How completed work is preserved safely**: Every completed translation and recorded Honorários request writes an AES-256-GCM encrypted `op_*.lpdfop` journal file pushed to `LegalPDF-Cloud-Ops/ops/` plus the finished document in `LegalPDF-Cloud-Ops/deliverables/`. Single-active-session lock files (`locks/`) and two-phase pending reservations (`pending/`) prevent concurrent or crashed sessions from creating duplicate fee requests.

---

## Privacy, Encryption & Storage Matrix

| Folder / Component | Client-Side Encrypted? | Accessible By | Notes |
|---|---|---|---|
| `LegalPDF-Cloud-Ops/snapshot/` (`*.lpdfcloud`) | **Yes (AES-256-GCM, `LPDFCLD1`)** | Sandbox runtime during session only | Contains allowlisted settings, glossaries, court directories, and duplicate ledgers; zero secrets/paths. |
| `LegalPDF-Cloud-Ops/ops/` (`*.lpdfop`), `pending/`, `locks/` | **Yes (AES-256-GCM)** | Sandbox runtime during session only | Append-only encrypted operation journals, pending reservations, and session locks. |
| `LegalPDF-Cloud-Ops/inbox/` | **No (Google Drive TLS + at-rest only)** | You, Google Drive plugin, Google servers | Never automatically client-encrypted unless you encrypt/delete promptly after download. Remove source files when no longer needed. |
| `LegalPDF-Cloud-Ops/deliverables/` | **No (Google Drive TLS + at-rest only)** | You (for phone download), Google Drive plugin, Google servers | Must stay directly readable `.docx`/`.pdf` files so Samsung Galaxy S25 Ultra can open them. |
| Antigravity `gdrive` plugin | — | Full `auth/drive` OAuth scope | App enforces strict refusal of `LegalPDF-Encrypted-Backups` and forbids `mutate share` / deletion; **never** attach the `gmail` plugin in Cloud Operations. |
13. **What to do if a session expires or fails**: Start a **New Conversation** in **LegalPDF Cloud Operations** and ask it to hydrate from `LegalPDF-Cloud-Ops`. Completed operations already pushed to `ops/` are restored automatically; if an operation failed mid-run, re-run it cleanly.
14. **How to avoid duplicate fee requests**: Always confirm recording when Honorários finishes preparing a PDF (`honorarios-record` + `drive-push`). Never override an empty-duplicate-state warning unless you are sure the case is new.
15. **How to continue from a fresh conversation**: Simply start a new conversation and say: *"Hydrate LegalPDF Cloud Operations from Google Drive and continue with [new task]."* It automatically replays the snapshot plus every prior encrypted `.lpdfop` file.

---

## Return to Windows — Safe Idempotent Reconciliation

When your laptop is repaired and back online:

1. Download `LegalPDF-Cloud-Ops/ops/` and `LegalPDF-Cloud-Ops/deliverables/` from Google Drive to a local staging folder (for example, `C:\temp\cloud_return\`).
2. Run a **read-only dry run** first (zero database or ledger changes):
   ```powershell
   $env:LEGALPDF_CLOUD_OPS_KEY = "<your-trip-key>"
   .\.venv311\Scripts\python.exe tooling/legalpdf_cloud_ops.py reconcile-return `
     --ops-dir C:\temp\cloud_return\ops `
     --deliverables-dir C:\temp\cloud_return\deliverables `
     --translate-appdata "$env:APPDATA\LegalPDFTranslate" `
     --honorarios-root "<path-to-honorarios-repo>"
   ```
3. Verify `conflicts: []` and inspect the counts (`translate_rows_pending`, `honorarios_duplicate_entries_pending`, `deliverables_to_copy`).
4. Apply the import (creates timestamped pre-reconcile safety copies first, verifies every SHA-256, and skips already-imported operations idempotently):
   ```powershell
   .\.venv311\Scripts\python.exe tooling/legalpdf_cloud_ops.py reconcile-return `
     --ops-dir C:\temp\cloud_return\ops `
     --deliverables-dir C:\temp\cloud_return\deliverables `
     --deliverables-dest "$env:USERPROFILE\Documents\LegalPDF-Cloud-Deliverables" `
     --translate-appdata "$env:APPDATA\LegalPDFTranslate" `
     --honorarios-root "<path-to-honorarios-repo>" `
     --apply
   ```
5. Run an immediate Windows encrypted backup (`.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py backup`), verify `http://127.0.0.1:8877/` shows the imported records, and remove the temporary staging folder.
