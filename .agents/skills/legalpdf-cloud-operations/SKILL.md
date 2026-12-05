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
- **DO NOT** print raw confidential judicial text, IBANs, NIFs, API keys, trip keys, or OAuth tokens into chat replies. Keep outputs to concise metadata, clarification questions, and deliverable file paths/links.
- Enforce **Single-Active-Session**: acquire the Drive session lock before mutating state and release it when done.
- If a genuine technical limitation blocks execution, stop, explain the exact error, and propose a safe workaround rather than editing application source code.

### Development Mode (Explicit Request Only)
Enter **Development Mode** ONLY if the user explicitly asks for code changes, bug fixes, new features, or architectural work.

## 2. Pre-Flight & Session Hydration

1. Verify environment configuration without printing secret values (`LEGALPDF_CLOUD_OPS_KEY`, plus Gemini/OpenAI credentials via Network secrets or restricted env vars).
2. Always run cloud CLI commands with the Python 3.11 cloud venv (`CLOUD_PY="${HOME}/.venv-cloud/bin/python"; [ -x "$CLOUD_PY" ] || CLOUD_PY=".venv-cloud/bin/python"`), ensure both attached repos are checked out to `feat/cloud-operations`, and ensure `LEGALPDF_HONORARIOS_REPO` points to `honorarios-interpreting`.
3. Pull encrypted state from private Drive folder `LegalPDF-Cloud-Ops` (never `LegalPDF-Encrypted-Backups`), acquire a session lock, hydrate, and push lock immediately:
   ```bash
   CLOUD_PY="${HOME}/.venv-cloud/bin/python"; [ -x "$CLOUD_PY" ] || CLOUD_PY=".venv-cloud/bin/python"
   SID="sess-$(date -u +%Y%m%d%H%M%S)"
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-pull --local-root /tmp/legalpdf_drive --include-inbox
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py acquire-lock --locks-dir /tmp/legalpdf_drive/locks --session-id "${SID}"
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
   "$CLOUD_PY" tooling/legalpdf_cloud_ops.py hydrate \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --snapshot /tmp/legalpdf_drive/snapshot/cloud_ops_snapshot.lpdfcloud \
     --ops-dir /tmp/legalpdf_drive/ops \
     --pending-dir /tmp/legalpdf_drive/pending \
     --locks-dir /tmp/legalpdf_drive/locks \
     --session-id "${SID}"
   ```
4. Inspect `hydration_state.json`:
   - If `empty_duplicate_state_warning` or `snapshot_stale_warning` is `true`, STOP and ask the user explicitly before running Honorários `prepare`.
   - If `unresolved_pending_ops` or `active_external_locks` is non-empty, STOP and resolve the interrupted session cleanly with the user (`resolve-pending`) before creating any new PDF or fee request.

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
- Pass `--start-page N` / `--end-page M` / `--max-pages K` whenever the user specifies page exclusions or ranges; add `--render-preview` when visual layout verification is needed and LibreOffice/Poppler are present.
- Verify `ooxml_validation.valid_ooxml == true` and (for `AR`) `ooxml_validation.rtl_verified == true`.
- Push encrypted op record and deliverable DOCX to private `LegalPDF-Cloud-Ops` (fail closed if `persisted != true`):
  ```bash
  python tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
  ```
- Release lock and wipe temporary plaintext session files:
  ```bash
  python tooling/legalpdf_cloud_ops.py release-lock --locks-dir /tmp/legalpdf_drive/locks --session-id "${SID}"
  python tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
  python tooling/legalpdf_cloud_ops.py cleanup-session --runtime-dir /tmp/legalpdf_cloud_session
  ```

## 4. LegalPDF Honorários Workflow (Operational Mode)

Preserve `interprete_canonical_v1`, accounting/transport rules, clarification gates, duplicate detection, and `draft_only: true` / `send_allowed: false`:
1. **Intake**:
   ```bash
   python tooling/legalpdf_cloud_ops.py honorarios-intake \
     --runtime-dir /tmp/legalpdf_cloud_session \
     -- --file "<path-to-pdf-or-photo>" --allow-ai true
   ```
2. **Clarification Gate**:
   - If `needs_info == true` or `questions` is non-empty, ask the user the exact `formatted_questions` in chat. Never invent case numbers, completed dates, payment entities, court emails, or transport kilometers.
   - If `set_aside == true`, `duplicate_found == true`, or `already_issued_fee_note == true`, report the exact guard status and stop.
   - **Portuguese PDF Addressee & Locality Guardrail:** Even when the user chats in English on mobile, never copy English conversational words (such as `office`, `court`, or `police station`) verbatim into Portuguese PDF fields (`payment_entity`, `addressee`, or `service_place`). Resolve against hydrated `data/court-emails.json` and `data/service-profiles.json` official Portuguese names first; when no directory record matches, confirm the exact official Portuguese entity name including the city/locality (for example, `Ministério Público de <Cidade>` or the official Portuguese tribunal/DIAP name) before calling `honorarios-prepare`.
   - Apply user answers via `honorarios-review -- --intake <path> --answers "<answers>"`.
3. **Prepare Canonical PDF & Pending Reservation**:
   ```bash
   python tooling/legalpdf_cloud_ops.py honorarios-prepare \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --pending-dir /tmp/legalpdf_drive/pending \
     --deliverables-dir /tmp/legalpdf_drive/deliverables \
     -- --intake <intake1.json> [--intake <intake2.json> --email-grouping shared_visit]
   python tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
   ```
4. **Record Cloud Operation Immediately** (non-sent stage `generated`, `drafted`, or `submitted` only; `sent` is forbidden):
   ```bash
   python tooling/legalpdf_cloud_ops.py honorarios-record \
     --runtime-dir /tmp/legalpdf_cloud_session \
     --ops-dir /tmp/legalpdf_drive/ops \
     --pending-dir /tmp/legalpdf_drive/pending \
     --deliverables-dir /tmp/legalpdf_drive/deliverables \
     --pending-operation-id "<pending_operation_id>" \
     -- --payload <prepared.draft.json> --delivery-stage generated
   python tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
   ```
5. **Gmail Draft Safety**:
   - Provide copy-ready `to`, `subject`, `body`, and downloadable PDF path/Drive location for the Android Gmail app (`send_allowed: false` is immutable).
   - Never report the operation as persisted until `drive-push` completes with `"persisted": true`.
6. **Unlock & Cleanup** (run even if an operation stops cleanly):
   ```bash
   python tooling/legalpdf_cloud_ops.py release-lock --locks-dir /tmp/legalpdf_drive/locks --session-id "${SID}"
   python tooling/legalpdf_cloud_ops.py drive-push --local-root /tmp/legalpdf_drive
   python tooling/legalpdf_cloud_ops.py cleanup-session --runtime-dir /tmp/legalpdf_cloud_session
   ```
