# LegalPDF Encrypted Backup & Recovery Guide

This guide documents automated encrypted backups covering both LegalPDF Translate and LegalPDF Honorários.

## Vault Location & Encryption Model

- **Vault directory (outside both Git repositories)**: `C:\Users\FA507\LegalPDF-Backups\`
  - Encrypted archives: `archives\legalpdf_backup_<UTC>.lpdfbak` + anonymized `.manifest.json` sidecar
  - Master encryption key: `keys\master_key.dpapi` (32-byte random key wrapped via Windows DPAPI `CryptProtectData` for current user)
  - Recovery key backup: `recovery\master_recovery_key.json` (generated via `export-recovery-key`; never committed or printed to terminal logs)
- **Cipher**: AES-256-GCM (`cryptography.hazmat.primitives.ciphers.aead.AESGCM`) with 12-byte random nonce and authenticated metadata header (`LPDFBAK1`), verifying SHA-256 of the inner payload on every `restore-test`.
- **Retention**: Keeps the latest `5` encrypted archives (`--keep 5`, ~7 MB per core archive) to protect the local disk budget.

## What Is Backed Up vs. Excluded

- **Included**:
  - `%APPDATA%\LegalPDFTranslate\job_log.sqlite3` (snapshotted cleanly with `sqlite3.Connection.backup()`), `settings.json`, `lemma_cache.json`, and `glossary_builder/` / `word_pdf_export_v2/`
  - LegalPDF Honorários `data/` ledgers & directories (`duplicate-index.json`, `gmail-draft-log.json`, `court-emails.json`, `known-destinations.json`, `service-profiles.json`, `precedents.json`, etc.), non-credential `config/` files (`profile.json`, `photo-defaults.local.json`, `profiles.local.json`, `email.json`), and `output/{pdf,intakes,email-drafts,packets,manifests,reports,sent-history}`
- **Strictly Excluded**:
  - All API keys, OAuth client secrets, OAuth refresh/access tokens, `.env*`, `ai.local.json`, `gmail.local.json`, `gmail-token*.json`, `google-photos*.json`, `master_recovery_key.json`, and rebuildable render/diagnostic caches (`diagnostics/`, `ordinary_layout/`, `saved_docx_layout/`, raw `source-uploads/`).

## Operations

Run from `C:\Users\FA507\.codex\legalpdf_translate`:

```powershell
# Run an encrypted backup immediately
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py backup

# Check vault status & archive counts
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py status

# Decrypt & verify the latest archive into an isolated temp folder (0 secrets check + SQLite PRAGMA integrity_check)
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py restore-test

# Export offline recovery key JSON to a user-chosen local path
.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py export-recovery-key --out C:\Users\FA507\LegalPDF-Backups\recovery\master_recovery_key.json
```

## Automated Daily Schedule

- Scheduled Task: `LegalPDFDailyEncryptedBackup` (daily run invoking `.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py backup`).
- Query schedule status: `schtasks /Query /TN LegalPDFDailyEncryptedBackup /V /FO LIST`.
