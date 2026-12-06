# Unified LegalPDF Development Workspace Guide

> **Single Primary Development Entry Point**: All future development, bug fixes, validation, and release tasks for **both** LegalPDF Translate and LegalPDF Honorários are managed from **one primary workspace** (`C:\Users\FA507\.codex\legalpdf_translate`, or multi-root `C:\Users\FA507\.codex\LegalPDF.code-workspace`). The user does **not** need to switch Antigravity projects or identify which internal repository owns a task.

---

## 1. Repository Locations & Ownership

| Module / Role | Canonical Repository Path | Canonical Branch | Runtime / Data Location |
|---|---|---|---|
| **LegalPDF Translate (Primary Host)** | `C:\Users\FA507\.codex\legalpdf_translate` | `main` | `%APPDATA%\LegalPDFTranslate\` (`job_log.sqlite3`, `settings.json`, `native_messaging/`) |
| **LegalPDF Honorários (Mounted Sub-App & Domain Engine)** | `C:\Users\FA507\Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do` | `main` | `<HonoráriosRepo>\data\` (`duplicate-index.json`, `gmail-draft-log.json`, `paper-submissions.local.json`, `court-emails.json`, `known-destinations.json`, `service-profiles.json`), `<HonoráriosRepo>\config\`, `<HonoráriosRepo>\output\` |

### Automatic Task-Routing Table

| Request Domain | Owning Repo | Key Files & Authoritative Docs |
|---|---|---|
| **Translation quality, prompts, glossary, semantic review/audit, Arabic RTL, Word `.docx` layout, OCR in Translate, Qt shell, Edge Gmail extension** | LegalPDF Translate | `src/legalpdf_translate/` (`workflow.py`, `docx_writer.py`, `structural_docx_assembler.py`, `translation_audit.py`, `ocr_engine.py`, `gmail_focus_host.py`), `extensions/gmail_intake/`, `AGENTS.md`, `agent.md`, `APP_KNOWLEDGE.md` |
| **Translation & Honorários DOCX fee template (`honorarios_docx.py`), host UI shell, `#honorarios` nav, `#send-to-honorarios` `postMessage` handoff, sub-app mounting** | LegalPDF Translate | `src/legalpdf_translate/honorarios_mount.py`, `src/legalpdf_translate/honorarios_docx.py`, `src/legalpdf_translate/shadow_web/` |
| **Interpreting fee calculation, travel reimbursement, duplicate protection, source exclusions, court-email routing, Camera/Google Photos intake, Honorários OCR/decisions, Honorários PDF/HTML generation, Honorários Gmail draft-only API/handoff** | LegalPDF Honorários | `honorarios_app/` (`services.py`, `router.py`, `web.py`, `ai_recovery.py`, `gmail_draft_api.py`, `gmail_sent_sync.py`, `windows_ocr.py`), `scripts/` (`generate_pdf.py`, `entity_rules.py`, `source_parsing.py`, `intake_questions.py`, `prepare_honorarios.py`, `record_gmail_draft.py`, `antigravity_gmail_handoff.py`), `templates/interprete_requerimento.html`, Honorários `AGENTS.md` / `agent.md` / `APP_KNOWLEDGE.md` / `docs/next-thread-handoff.md` |
| **Canonical interpreting fee template (`interprete_canonical_v1`)** | **Both** | Honorários `scripts/generate_pdf.py` + `templates/interprete_requerimento.html` + `honorarios_app/pdf_templates/interprete_requerimento.html`, AND Translate `src/legalpdf_translate/honorarios_docx.py`. Locked by `tests/test_canonical_template.py` (Honorários) and `tests/test_honorarios_mount.py` + `tests/test_honorarios_docx.py` (Translate). |

---

## 2. Shared vs. Isolated Architecture

- **Host & Sub-App Mounting (`src/legalpdf_translate/honorarios_mount.py`)**:
  - `create_shadow_app()` (`shadow_web/app.py`) mounts Honorários at `/honorarios` (live production runtime when `allow_real_live_runtime=True` and `services is None`) and `/honorarios-shadow` (always isolated synthetic runtime under `shadow_runtime_root/honorarios/honorarios-shadow-runtime`).
  - `GET /api/honorarios/mount-status` and `GET /api/bootstrap` expose secret-free status (`mounted`, `active_prefix`, `isolation_mode`, `canonical_template_version`, `adapter_contract_version`, `honorarios_branch`, `honorarios_short_sha`, `compatible`, `draft_only: true`, `send_allowed: false`).
  - **Emergency Kill Switch**: Set `LEGALPDF_HONORARIOS_DISABLED=1` (or `honorarios_enabled=False`) to cleanly disable the mounted Honorários module while keeping LegalPDF Translate fully operational.
  - **Standalone Fallback**: Honorários remains independently runnable on `http://127.0.0.1:8878/` (`scripts/start_dev.ps1`) or `8765`.
  - **Namespace Safety**: `_ensure_honorarios_importable` inserts the resolved Honorários repo at `sys.path[0]`, purges foreign or namespace-only `scripts` / `scripts.*` entries from `sys.modules`, and verifies `scripts.generate_pdf.__file__` originates from the Honorários repo.
- **Strictly Isolated Domain Data**:
  - Do **not** merge databases or let Translate directly mutate Honorários JSON ledgers (`data/duplicate-index.json`, `data/gmail-draft-log.json`, `data/paper-submissions.local.json`, `config/*.local.json`). Cross-app profile/directory sync uses the versioned adapter contract (`2026-05-10.optional-gmail-boundary.v4`, `/api/integration/adapter-contract`).
  - `#send-to-honorarios` passes candidate fields only via same-origin `postMessage` (`legalpdf:prefill-honorarios`) into review state; it never auto-generates PDFs, ledgers, or Gmail drafts.

---

## 3. Immutable Invariants & Security Boundaries

### Canonical Fee Request Template (`interprete_canonical_v1`)
- **NEVER** redesign, paraphrase, or add/remove clauses in `CANONICAL_TEMPLATE_VERSION = "interprete_canonical_v1"` without explicit user approval.
- Mandatory structure: `Número de processo:`, right-indented `Exmo. Sr.` judicial addressee, `Nome:`, `Morada:`, `Venho por este meio requerer o pagamento dos honorários devidos...` (inline conditional transport clause when claiming travel), VAT/IRS clause (`Este serviço inclui a taxa IVA de 23% e não tem retenção de IRS.`), `O Pagamento deverá ser efetuado para o seguinte IBAN:`, `Melhores cumprimentos,`, centered `Espera deferimento`, `{city} {day} de {month} de {year}` (no comma), centered `O requerente`, typed name.
- **Always absent**: working hours (`service_start_time`/`service_end_time` stay ledger-only), handwritten signature lines/rules, and AI free-form rewriting.

### Gmail Draft-Only Security Firewall
- `honorarios_app/gmail_draft_api.py` (`assert_allowed_gmail_api_request`), `honorarios_app/gmail_sent_sync.py`, `scripts/antigravity_gmail_handoff.py` (`assert_draft_only_gmail_cli_command`), Translate `gmail_focus_host.py` (`validate_gog_command_args`), and `.agents/hooks/guard_command.py` block all email-sending, reply, forward, `batchModify`, and unauthorized delete/trash calls before network/CLI execution (`send_allowed=False`).
- Mounted OAuth start (`/honorarios/api/gmail/oauth/start`) derives `http://127.0.0.1:<port>/honorarios/api/gmail/oauth/callback` automatically and stores it transiently as `oauth_redirect_uri` for exact token exchange; Manual Draft Handoff remains available whenever OAuth is disconnected or expired.

### Per-Module AI & OCR Policies
- **Honorários OCR default**: `gemini-3.8-flash` (`thinking_level="low"`) + Decisions API (`gemini-decision-1`) + EXIF transpose + `2400px` wire cap (bounded `4096px` retry) + independent local text/`Windows.Media.Ocr` email corroboration. Do **not** auto-escalate to `gemini-4-neon (xhigh)` for routine Honorários OCR.
- **Translate defaults**: preserves its own independently validated translation (`gemini-4-neon` `adaptive` `high -> xhigh`) and OCR (`gemini-3.5-flash-lite` `minimal` + `LocalWindowsOcrEngine`) policies.

---

## 4. Cross-Repository Development Workflow (8-Step Standard)

1. **Route**: Identify from Section 1 whether the task affects Translate, Honorários, or both.
2. **Read Context**: Read this guide + `docs/assistant/runtime/UNIFIED_COMPATIBILITY.json`, plus the owning repo's `APP_KNOWLEDGE.md` and latest handoff (`docs/assistant/HANDOFF.md` in Translate; `docs/next-thread-handoff.md` in Honorários).
3. **Inspect Git & Env**: Check `git status`/`branch`/`worktree` in both repos; confirm compatible Python 3.11.9 (`.venv311`) with `xml.dom.minidom` and `honorarios` extras (`reportlab==4.5.0`, `pypdf==6.10.2`, `tzdata==2026.4`). Isolate major feature work via `git worktree` / `feat/<scope>` without disturbing live `main` while port `8877` is serving.
4. **Implement**: Edit files in the owning repository only; never copy/fork domain rules across repos.
5. **Targeted Tests**: Run targeted pytest/unittest in the edited repo (and `node --check` on modified JS).
6. **Cross-Module Regression**: If shared contracts, mount code, templates, or AI/OCR transport changed, run `tests/test_honorarios_mount.py` + `tests/test_honorarios_docx.py` in Translate and `tests/test_integration_mount.py` + `tests/test_canonical_template.py` + `tests/test_gmail_draft_only_security.py` in Honorários, plus `validate_dev.ps1 -Full` in the affected repo(s) (and `public_repo_gate.py` in Honorários).
7. **Sync Docs & Compatibility**: Update `UNIFIED_COMPATIBILITY.json`, touched handoffs/`APP_KNOWLEDGE.md`, and ExecPlans; run `tooling/validate_agent_docs.dart` + `tooling/validate_workspace_hygiene.dart`.
8. **Deploy Together**: Fast-forward Honorários `main` first if changed, then update `UNIFIED_COMPATIBILITY.json` and fast-forward Translate `main`, rebuild/verify `.venv311` if dependencies changed, verify `extensions/gmail_intake` sync if modified, and run non-destructive production smoke checks on `http://127.0.0.1:8877/`.

---

## 5. Production Launch, Validation & Rollback Commands

### Normal Daily Launch (User)
- Double-click Desktop shortcut **`LegalPDF Browser App (Live).cmd`** (invokes `C:\Users\FA507\.codex\legalpdf_translate\Launch LegalPDF Browser App (Live).cmd` -> `.venv311\Scripts\python.exe tooling/launch_browser_app_live_detached.py --mode live --workspace workspace-1`).
- Opens `http://127.0.0.1:8877/?mode=live&workspace=workspace-1#new-job`; switch to **Honorários** in the left navigation bar (`/honorarios/?embedded=1`).

### Reproducible Python Environment Setup (Translate)
```powershell
cd C:\Users\FA507\.codex\legalpdf_translate
powershell -ExecutionPolicy Bypass -File scripts/setup_python311_env.ps1 -Recreate
```
`setup_python311_env.ps1` validates `xml/dom/minidom.py` completeness, falls back automatically to the signed PSF CPython 3.11.9 installation if `uv python find` returns the incomplete host Python, installs `--locked --extra dev --extra honorarios`, and verifies all required imports.

### Validation Commands
- **Cross-Repo Change-Aware Validation Policy**:
  - **Isolated Honorários changes**: Validate inside the Honorários repo only (`scripts/validate_dev.ps1 -Group quick` or `-Full`, plus `scripts/public_repo_gate.py --outgoing`); do **not** trigger Translate pytest, `-Full`, or the sharded repository suite unless shared mount/host contracts changed.
  - **Compatibility/doc-only updates in Translate** (such as updating `UNIFIED_COMPATIBILITY.json` after an Honorários commit): `scripts/validate_dev.ps1 -Changed` resolves `tier: "docs_only"` (`0` pytest files, running only docs/hygiene + privacy gate).
- **Change-aware Translate validation (recommended for routine/isolated edits)**:
  `powershell -ExecutionPolicy Bypass -File scripts/validate_dev.ps1 -Changed` (routes via `tooling/select_validation.py`, runs targeted pytest + `compileall` + `tooling/privacy_gate.py --outgoing` + relevant direct-Dart docs/hygiene checks; escalates to full extra groups on core shared changes).
- **Translate targeted**: `.\.venv311\Scripts\python.exe -m pytest -q tests/test_honorarios_mount.py tests/test_honorarios_docx.py tests/test_shadow_web_api.py`
- **Translate full wrapper**: `powershell -ExecutionPolicy Bypass -File scripts/validate_dev.ps1 -Full -Workers 2` (conservative default pending local workstation servicing; `-Workers 4` post-servicing)
- **Translate complete suite**: `.\.venv311\Scripts\python.exe tooling/test_shards.py run --workers 2 --timings tooling/test_timings.json --output tmp/validation/<run-id> -- tests` (conservative default pending local workstation servicing; `--workers 4` post-servicing)
- **Translate privacy & encrypted backup**:
  - `.\.venv311\Scripts\python.exe tooling/privacy_gate.py --outgoing`
  - `.\.venv311\Scripts\python.exe tooling/legalpdf_backup.py backup` & `restore-test` (see `docs/assistant/BACKUP_AND_RECOVERY.md`)
- **Translate docs & hygiene (direct Dart fallback)**:
  - `& 'C:\dev\tools\flutter\bin\cache\dart-sdk\bin\dart.exe' tooling/validate_agent_docs.dart`
  - `& 'C:\dev\tools\flutter\bin\cache\dart-sdk\bin\dart.exe' tooling/validate_workspace_hygiene.dart`
- **Honorários full validation & privacy gates**:
  - `cd C:\Users\FA507\Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do`
  - `powershell -ExecutionPolicy Bypass -File scripts/validate_dev.ps1 -Full`
  - `.\.venv311\Scripts\python.exe scripts/public_repo_gate.py --tracked --json`
  - `.\.venv311\Scripts\python.exe scripts/public_repo_gate.py --outgoing --json`

### Safe Cross-App Prefill & Non-Merged Reuse
- Recent Work / current case handoffs from Translate post `legalpdf:prefill-honorarios` with explicit `date_role` (`"translation_reference_only"` for translations -> Honorários keeps `service_date` strictly empty; `"service_date"` for interpretation cases).
- Honorários inspects only its own local ledgers (`related_case_records_for_intake`) rather than querying Translate's `job_log.sqlite3`.

### Coordinated Rollback
1. **Instant sub-app disable (zero code revert)**: Set `$env:LEGALPDF_HONORARIOS_DISABLED = "1"` and restart LegalPDF Translate on `8877`, and launch standalone Honorários via `scripts\start_dev.ps1 -Port 8878`.
2. **Code rollback**: Check `docs/assistant/runtime/UNIFIED_COMPATIBILITY.json` and revert/checkout the prior verified commits on both repos symmetrically (never leave `honorarios_mount.py` pointing at an incompatible Honorários branch). Production `data/`, `config/`, `output/`, and `%APPDATA%\LegalPDFTranslate\` remain untouched across code switches.

### Windows-First Development & Controlled Cloud Promotion
- **Single Source of Truth on Windows**: Develop and visually validate all shared translation, OOXML/Word formatting, Honorários calculation, UI, and security improvements on local Windows worktrees first (using actual Microsoft Word `16.0` for `.docx` checks and `mode=shadow` for browser QA), run full validation + privacy gates, and land reviewed changes cleanly on canonical `main`.
- **Promoted `main -> feat/cloud-operations` Sync**: Never merge cloud-only branches (`feat/cloud-operations`) blindly back into canonical `main`. After both canonical `main` branches pass release validation and push to `origin/main`, merge `main` forward (`git merge main --no-ff`) into `feat/cloud-operations` in both repos while preserving `.agents/hooks.json` Windows-first order, `honorarios_mount.py` sibling-repo discovery, `cloud_ops.py` / `cloud_cli.py`, and Honorários lockstep portable manifests, then verify in isolated Antigravity Remote Agents.

---

## 6. Storage, Worktree & Artifact Hygiene Policy

1. **Post-Merge Git Worktree Removal**: Remove completed temporary Git worktrees promptly via `git worktree remove <path>` (unlinking any `.venv311` NTFS junction first with `rmdir` / `[IO.Directory]::Delete($p, $false)` rather than deleting recursively) and delete merged temporary branches when no longer needed.
2. **Reuse Canonical `.venv311`**: Feature worktrees should reuse the canonical `.venv311` interpreter (via direct path or NTFS junction) rather than creating duplicate `~750 MiB` `.venv311` virtual environments per worktree. Keep `C:\Users\FA507\Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do\.venv-python311-psf` and each canonical repo's `.venv311` intact.
3. **Pytest & Validation Scratch Isolation**: Keep pytest `--basetemp` scratch directories out of permanent benchmark evidence folders, or purge temporary `temp/` / `pytest-of-*` scratch trees immediately after preserving `.json`/`.log`/JUnit receipts and reviewed `.docx`/`.pdf` outputs.
4. **Periodic Package & WSL Maintenance**: Run `uv cache prune` and `npm cache clean --force` periodically when caches grow. For WSL2 `Ubuntu`, keep `ext4.vhdx` healthy via `fstrim -v /` plus offline elevated `diskpart` `compact vdisk` when `ext4.vhdx` diverges significantly from `df -h /` usage (avoid `wsl --manage ... --set-sparse true --allow-unsafe` due to Microsoft's data-corruption warning).

### Local Workstation Performance Defaults
- **Parallel Pytest Workers**: On this 8-core/16-thread (`32 GB` RAM) workstation, keep `-Changed` (`tooling/select_validation.py`) for routine isolated edits. While local workstation servicing remains pending, keep full/sharded validation at a **conservative `-Workers 2`** (`scripts/validate_dev.ps1 -Full -Workers 2` / `tooling/test_shards.py --workers 2`) to avoid unnecessary thermal stress; once serviced, **`-Workers 4`** (`21.07s`, `2.73×` vs `1` worker `57.41s` and `1.63×` vs `2` workers `34.32s` on the 24-file `1,066`-test non-Qt subset) is the verified sustained optimum without `8`-worker contention regression (`21.56s`).
- **Native Windows NTFS vs WSL `/mnt/c`**: Always run LegalPDF Git, Python, and pytest commands natively on Windows NTFS (`~72 ms` `git status` vs `~11,201 ms` over WSL `/mnt/c` 9P).
- **WSL2 Memory Allocation**: Keep `~/.wslconfig` at `memory=16GB`, `processors=12`, `swap=8GB`, and `[experimental] autoMemoryReclaim=gradual` so WSL2 retains headroom for Windows/LegalPDF while supporting `OpenClawGateway` and Ubuntu CUDA workloads.
