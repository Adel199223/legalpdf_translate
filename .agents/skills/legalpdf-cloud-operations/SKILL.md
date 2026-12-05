---
name: legalpdf-cloud-operations
description: >-
  Run LegalPDF Translate and LegalPDF Honorários operationally inside Antigravity
  Remote Agents (from mobile or web) while the Windows workstation is offline.
  Strictly separates Operational Mode (default for professional tasks) from
  Development Mode (explicit code/fix requests only).
---

# LegalPDF Cloud Operations (Operational Skill)

Use this skill whenever the user asks to translate a document, analyze a court/police summons or photograph, or prepare an interpreting `requerimento de honorários` in a Remote Agent / cloud session.

## 1. Mode Separation (CRITICAL)

### Operational Mode (Default)
Enter **Operational Mode** automatically for any request to translate documents, OCR/analyze notices or photos, check duplicates, or prepare fee requests:
- Execute the **actual** LegalPDF workflows via `tooling/legalpdf_cloud_ops.py` (never improvise translations, accounting calculations, or simplified templates).
- **DO NOT** edit source code, **DO NOT** run software tests, **DO NOT** create Git branches, and **DO NOT** commit or push anything to GitHub.
- **DO NOT** print raw confidential judicial text, IBANs, NIFs, API keys, or OAuth tokens into chat replies. Keep outputs to concise metadata, clarification questions, and deliverable file paths/links.
- If a genuine technical limitation blocks execution, stop, explain the exact error, and propose a safe workaround rather than editing application source code.

### Development Mode (Explicit Request Only)
Enter **Development Mode** ONLY if the user explicitly asks for code changes, bug fixes, new features, or architectural work.

## 2. Pre-Flight & Session Hydration

1. Verify environment variables without printing secret values (`LEGALPDF_CLOUD_OPS_KEY`, `GEMINI_API_KEY` or `OPENAI_API_KEY` via Remote Agents Environment Variables).
2. Choose an ephemeral session directory (e.g., `/tmp/legalpdf_cloud_session`), pull encrypted state from the private Google Drive folder `LegalPDF-Cloud-Ops` (never `LegalPDF-Encrypted-Backups`), and hydrate:
   ```bash
   python tooling/legalpdf_cloud_ops.py drive-pull --local-root /tmp/legalpdf_drive
   python tooling/legalpdf_cloud_ops.py hydrate \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --snapshot /tmp/legalpdf_drive/snapshot/cloud_ops_snapshot.lpdfcloud \
     --ops-dir /tmp/legalpdf_drive/ops
   ```
3. Check `hydration_state.json`: if `empty_duplicate_state_warning` is `true`, warn the user explicitly before running any Honorários `prepare` and require confirmation (`--confirm-empty-duplicate-state`).
4. For highest confidentiality, prefer reading input documents from `/tmp/legalpdf_drive/inbox/` (downloaded directly via `gdrive` into `/tmp` without pasting text into chat) rather than uploading sensitive files straight into the chat thread when Drive inbox is practical.

## 3. LegalPDF Translate Workflow (Operational Mode)

Run the actual `TranslationWorkflow` with hydrated settings and personal glossaries:
```bash
python tooling/legalpdf_cloud_ops.py translate \
  --runtime-dir /tmp/legalpdf_cloud_session \
  --input "<path-to-pdf-or-image>" \
  --lang AR \
  --outdir /tmp/legalpdf_cloud_session/out \
  --ops-dir /tmp/legalpdf_drive/ops \
  --deliverables-dir /tmp/legalpdf_drive/deliverables
```
- Pass `--start-page N` / `--end-page M` / `--max-pages K` whenever the user requests ignoring pages or translating a subset.
- Verify `ooxml_validation.valid_ooxml == true` and (for `AR`) `ooxml_validation.rtl_verified == true`.
- Push encrypted op record and deliverable DOCX to private `LegalPDF-Cloud-Ops` (never use `gdrive mutate share`):
  ```bash
  python tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
  ```
- Deliver the `.docx` artifact link / Drive location cleanly without printing document body prose.

## 4. LegalPDF Honorários Workflow (Operational Mode)

Preserve `interprete_canonical_v1`, accounting/transport rules, human clarification gates, duplicate detection, and `draft_only: true` / `send_allowed: false`:
1. **Intake**:
   ```bash
   python tooling/legalpdf_cloud_ops.py honorarios-intake \
     --runtime-dir /tmp/legalpdf_cloud_session \
     -- --file "<path-to-pdf-or-photo>" --allow-ai true
   ```
2. **Clarification Gate**:
   - If `needs_info == true` or `questions` is non-empty, stop and ask the user the exact `formatted_questions` in chat. Never invent case numbers, completed service dates, payment entities, court emails, or transport kilometers!
   - If `set_aside == true` (written translation notice) or `duplicate_found == true` or `already_issued_fee_note == true`, report the exact guard status and stop unless the user explicitly instructs otherwise.
   - Apply user answers via `honorarios-review -- --intake <path> --answers "<answers>"`.
3. **Prepare Canonical PDF & Draft Handoff**:
   ```bash
   python tooling/legalpdf_cloud_ops.py honorarios-prepare \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --deliverables-dir /tmp/legalpdf_drive/deliverables \
     -- --intake <intake1.json> [--intake <intake2.json> --email-grouping shared_visit]
   ```
4. **Record Cloud Operation Immediately** (prevents duplicates in future fresh sessions):
   ```bash
   python tooling/legalpdf_cloud_ops.py honorarios-record \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --ops-dir /tmp/legalpdf_drive/ops \
     --deliverables-dir /tmp/legalpdf_drive/deliverables \
     -- --payload <prepared.draft.json>
   python tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
   ```
5. **Gmail Draft Safety**:
   - Never send emails (`send_allowed: false` is immutable).
   - Provide the copy-ready `to`, `subject`, `body`, and downloadable PDF path/Drive file for the user to attach or save as a draft safely (or create an unsent draft ONLY if a draft-only Gmail flow is explicitly enabled and confirmed).
6. **Cleanup**: Remove temporary unencrypted plaintext files under `/tmp/legalpdf_cloud_session` once `drive-push` confirms upload.
