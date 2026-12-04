# LegalPDF Encrypted Backup & Recovery Guide

This guide documents automated encrypted backups covering both LegalPDF Translate and LegalPDF Honorários.

## Vault Location, Recovery Key Separation & Encryption Model

- **Backup vault directory (outside both Git repositories)**: `C:\Users\FA507\LegalPDF-Backups\`
  - Encrypted daily/monthly archives: `archives\legalpdf_backup_<UTC>.lpdfbak` + anonymized `.manifest.json` sidecar
  - DPAPI-wrapped local master key: `keys\master_key.dpapi` (32-byte random key wrapped via Windows DPAPI `CryptProtectData`, NTFS ACL restricted to current Windows user + `SYSTEM`)
  - Deduplicated encrypted source-documents vault: `source-vault\objects\<sha256>.lpdfobj` + `source_index.lpdfidx` + anonymized `source_vault_summary.json`
- **Separate recovery key location (never inside backup vault or cloud-sync folders)**: `C:\Users\FA507\LegalPDF-Recovery-Key\master_recovery_key.json` and printable `RECOVERY_SHEET.txt`
  - Exported with NTFS ACLs restricted strictly to current Windows user + `SYSTEM`.
  - `export-recovery-key` and `recovery-sheet` refuse any path inside `C:\Users\FA507\LegalPDF-Backups\` or under OneDrive/Dropbox/Google Drive so recovery keys never coexist with cloud-synced ciphertext.
- **Cipher**: AES-256-GCM (`cryptography.hazmat.primitives.ciphers.aead.AESGCM`) with 12-byte random nonce and authenticated metadata headers (`LPDFBAK1` / `LPDFOBJ1`), verifying SHA-256 checksums on every `restore-test`.
- **GFS Retention**: Retains up to **`30` daily backups** and **`12` monthly snapshots** (`--keep-daily 30 --keep-monthly 12`), while storing each unique file in `source-uploads/` once inside `source-vault/`.

## What Is Backed Up vs. Excluded

- **Included**:
  - `%APPDATA%\LegalPDFTranslate\job_log.sqlite3` (snapshotted cleanly with `sqlite3.Connection.backup()`), `settings.json`, `lemma_cache.json`, and `glossary_builder/` / `word_pdf_export_v2/`
  - Existing translated `.docx`/`.pdf` outputs referenced by `job_log.sqlite3` (`output_docx_path`, `partial_docx_path`) under `translate_outputs/` inside each encrypted archive
  - LegalPDF Honorários `data/` ledgers & directories (`duplicate-index.json`, `gmail-draft-log.json`, `court-emails.json`, `known-destinations.json`, `service-profiles.json`, `precedents.json`, etc.), non-credential `config/` files (`profile.json`, `photo-defaults.local.json`, `profiles.local.json`, `email.json`), and `output/{attachments,email-drafts,intakes,manifests,packets,pdf,reports,sent-history}`
  - Original Honorários source documents (`output/source-uploads/`) deduplicated and encrypted inside `source-vault/`
- **Strictly Excluded (and Irreplaceable-Status Accounting)**:
  - **Credentials/tokens** (intentionally excluded from backups; re-creatable via env/re-auth): API keys, OAuth client secrets, OAuth refresh/access tokens, `.env*`, `ai.local.json`, `gmail.local.json`, `gmail-token*.json`, `google-photos*.json`, `master_recovery_key.json`.
  - **Rebuildable caches**: `diagnostics/`, `ordinary_layout/`, `saved_docx_layout/`, raw `logs/` (safe to omit).
  - **Untracked ad-hoc originals outside `job_log.sqlite3` / `output/source-uploads/`** (such as arbitrary files inside `Downloads/` never logged as a Translate job output or uploaded to Honorários): remain protected only on the workstation/original email attachments unless explicitly stored inside Honorários or a future user-selected backup folder.

## Operations

Run from `C:\Users\FA507\.codex\legalpdf_translate`:

```powershell
# Run an encrypted backup immediately (30 daily + 12 monthly GFS + tracked .docx + source-vault)
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py backup

# Check vault status, archive counts & source-vault summary
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py status

# Decrypt & verify the latest archive + SQLite + source-vault using DPAPI
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py restore-test

# Verify cross-machine recovery without DPAPI using the separate offline recovery key
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py restore-test --recovery-key C:\Users\FA507\LegalPDF-Recovery-Key\master_recovery_key.json

# Export ACL-hardened recovery key and printable offline recovery sheet
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py export-recovery-key
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py recovery-sheet

# Opt-in off-device mirror (copies ONLY encrypted archives/ + source-vault/, NEVER keys/ or recovery keys;
# enforces local backup completion verification, independent 30-daily/12-monthly GFS retention keeping >=1 archive, refuses empty local vault, and never deletes source-vault objects)
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py sync-offdevice --dest "G:\My Drive\LegalPDF-Encrypted-Backups" --require-local-ok --wait-for-local-seconds 900 --max-local-age-hours 24 --dry-run

# Daily 20:45 off-device sync schedule (waits up to 15 min for 20:30 local backup completion and verifies backup_state.json + SHA-256):
powershell -ExecutionPolicy Bypass -File scripts/register_offdevice_backup_task.ps1 -Destination "G:\My Drive\LegalPDF-Encrypted-Backups" -StartTime "20:45"
```

## Automated Daily Schedule

- Local Vault Task: `LegalPDFDailyEncryptedBackup` (daily at `20:30` invoking `.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py backup`; records completion state and archive SHA-256 in `C:\Users\FA507\LegalPDF-Backups\backup_state.json`).
- Off-Device Sync Task: `LegalPDFDailyOffDeviceBackup` (daily at `20:45`, using `--require-local-ok --wait-for-local-seconds 900 --max-local-age-hours 24` to sync encrypted archives and encrypted `source-vault/` objects into Google Drive Stream mode `G:\My Drive\LegalPDF-Encrypted-Backups`).
- Query schedule status: `schtasks /Query /TN LegalPDFDailyEncryptedBackup /V /FO LIST` and `schtasks /Query /TN LegalPDFDailyOffDeviceBackup /V /FO LIST`.
