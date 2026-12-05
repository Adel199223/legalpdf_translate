# ExecPlan: LegalPDF Cloud Operations (`feat/cloud-operations`)

- **Date**: 2026-12-05
- **Repositories**:
  - `legalpdf_translate` (`feat/cloud-operations` branched from `bb50998`)
  - `honorarios-interpreting` (`feat/cloud-operations` branched from `2263ca5`)
- **Status**: Active (Implementation & Synthetic Verification; pending user publication/privacy/OAuth decisions)

## Objective
Enable actual operational execution of LegalPDF Translate and LegalPDF Honorários from a mobile browser (`antigravity.google.com`) via Google Antigravity Remote Agents while the canonical Windows workstation is switched off, preserving Windows production state, canonical template `interprete_canonical_v1`, draft-only Gmail safety, and professional data minimization.

## Architecture Decisions
1. **Shared core + lightweight cloud adapters**: Reuse `TranslationWorkflow`, `honorarios_app.services`, `scripts/generate_pdf.py`, and `honorarios_app.backup` directly; add `honorarios_app/cloud_cli.py`, `src/legalpdf_translate/cloud_ops.py`, `tooling/legalpdf_cloud_ops.py`, `.agents/environment.json`, `scripts/setup_cloud_env.sh`, and `.agents/skills/legalpdf-cloud-operations/SKILL.md`.
2. **Separated trip-only AES-256-GCM persistence**: `export-snapshot` (`LPDFCLD1`) + append-only `op_*.lpdfop` (`LPDFOP01`) using dedicated `LEGALPDF_CLOUD_OPS_KEY` (explicitly rejecting disaster-recovery `master_recovery_key.json` / `LegalPDF-Backups`), synced via private `LegalPDF-Cloud-Ops` Drive folder (`drive-pull`/`drive-push`, `share` forbidden), and reconciled idempotently back into Windows (`reconcile-return`).
3. **Operational vs. Development Mode**: Dedicated skill `.agents/skills/legalpdf-cloud-operations/SKILL.md` prevents routine document requests from editing code or committing artifacts.
4. **Confidentiality**: Consumer Google Antigravity Terms apply to personal Google AI Pro/Ultra plans (Interactions may be reviewed/retained unless opted out; telemetry toggle should be off, and real judicial documents must not be uploaded to Remote Agents until user review & authorization, or alternative Google Cloud / GCP VM deployment is chosen).

## Verification Scope
- Honorários targeted tests + `portable quick` group (`450` tests) + `public_repo_gate.py`.
- Translate `tests/test_cloud_ops.py`, `tests/test_cli_flags.py`, `tests/test_honorarios_mount.py`, `tests/test_honorarios_docx.py`, `tests/test_privacy_gate.py`.
- LibreOffice/Poppler DOCX visual render smoke via `tooling/render_docx.py`.
- `tooling/privacy_gate.py --outgoing`, `validate_agent_docs.dart`, and `validate_workspace_hygiene.dart`.
