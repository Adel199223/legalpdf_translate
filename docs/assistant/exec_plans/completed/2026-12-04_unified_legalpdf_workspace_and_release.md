# ExecPlan: Unified LegalPDF Development Workspace, Full Validation & Production Release

**Status:** Completed (2026-12-04)

1. **Title**: Unified LegalPDF Workspace, Full Regression Validation, Hardening & Production Deployment
2. **Goal and non-goals**:
   - Goal: Establish one permanent unified Antigravity workspace (`C:\Users\FA507\.codex\legalpdf_translate` + `C:\Users\FA507\.codex\LegalPDF.code-workspace`), complete full ~12,929 Translate & Honorários validation, resolve Python 3.11 stdlib/env setup and mounted OAuth/UI copy weaknesses, perform meaningful concurrent E2E workload testing, and safely promote/deploy both repositories to canonical `main`.
   - Non-goals: Merging repos into a monorepo, altering `interprete_canonical_v1` wording, sending emails, modifying/deleting live Gmail drafts, or pushing to remote GitHub origins without explicit authorization.
3. **Scope (in/out)**:
   - In: Honorários mounted OAuth callback + dynamic AI OCR helper copy + docs sync; Translate `honorarios_mount.py` compatibility/namespace/zero-subprocess hardening, `shadow_web/app.py` stub safety, cross-renderer tests, `setup_python311_env.ps1` PSF fallback & `--extra honorarios`, unified workspace docs/skills/hooks, full sharded validation, concurrent E2E workload, fast-forward promotion to `main`, canonical `.venv311` rebuild, live production smoke, and baseline integrity audit.
   - Out: Remote `git push`, live Gmail draft mutations, destructive DB migrations, broad PDF readiness automation rewrites.
4. **Worktree provenance**:
   - Translate integration worktree: `C:\Users\FA507\.codex\worktrees\honorarios-integration\legalpdf_translate` (`feat/legalpdf-honorarios-integration`, base `main` `380c38dd7e4eb0081cc6d137db3df4e32a35e0f7`).
   - Honorários checkout: `C:\Users\FA507\Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do` (`main` fast-forwarded cleanly to `af0e11921f1bf42094d09970a5c4b0b0e95e55cd`, matching `feat/honorarios-template-and-integration`).
5. **Interfaces/types/contracts affected**:
   - Additive fields in `GET /api/honorarios/mount-status` (`canonical_template_version`, `adapter_contract_version`, `honorarios_branch`, `honorarios_short_sha`, `compatible`) populated via zero-subprocess `_read_git_head_identity`.
   - Prefix-aware `redirect_uri_override` on mounted Honorários `POST /api/gmail/oauth/start`.
   - `docs/assistant/runtime/UNIFIED_COMPATIBILITY.json`, `docs/assistant/UNIFIED_LEGALPDF_WORKSPACE.md`, `.agents/skills.json`, `.agents/hooks.json`, `C:\Users\FA507\.codex\LegalPDF.code-workspace`.
6. **Implemented Changes**:
   - Honorários (`af0e11921f1bf42094d09970a5c4b0b0e95e55cd`): `honorarios_app/templates/index.html`, `honorarios_app/static/gmail_auth_presentation.js`, `honorarios_app/static/review_guidance.js`, `honorarios_app/static/app.js`, `honorarios_app/gmail_draft_api.py`, `honorarios_app/services.py`, `honorarios_app/router.py`, `tests/test_integration_mount.py`, `tests/test_ocr_and_bootstrap.py`, `AGENTS.md`, `APP_KNOWLEDGE.md`, `docs/integration-readiness.md`, `docs/next-thread-handoff.md`.
   - Translate: `src/legalpdf_translate/honorarios_mount.py`, `src/legalpdf_translate/honorarios_docx.py`, `src/legalpdf_translate/shadow_web/app.py`, `tests/test_honorarios_mount.py`, `scripts/setup_python311_env.ps1`, `tests/test_python_setup.py`, `.agents/skills.json`, `.agents/hooks.json`, `.agents/hooks/guard_command.py`, `docs/assistant/runtime/UNIFIED_COMPATIBILITY.json`, `docs/assistant/UNIFIED_LEGALPDF_WORKSPACE.md`, `AGENTS.md`, `agent.md`, `APP_KNOWLEDGE.md`, `docs/assistant/HANDOFF.md`, `docs/assistant/INDEX.md`, plus `C:\Users\FA507\.codex\LegalPDF.code-workspace`.
7. **Executed Verification & Outcomes**:
   - Honorários `validate_dev.ps1 -Full`: 1,269 tests OK (`103.889s`), 4 isolated app smokes (`0` blockers), installed wheel smoke, docs check (`17` docs); `public_repo_gate.py --tracked --json`: `0` blockers.
   - Honorários `main` post-merge `validate_dev.ps1 -Group quick`: `443` tests OK.
   - Translate `task-266` (`validate_dev.ps1 -Full -Workers 4`) caught `honorarios_mount.py` calling git `subprocess.run` under `test_shadow_web_source_review_api.py`; fixed with pure-Python `_read_git_head_identity` -> `248 passed in 88.47s`.
   - Translate complete 4-worker sharded suite (`tooling/test_shards.py run --workers 4 -- tests`): `12,929` collected cases across `438` files (`12,922` passed, `6` Smart App Control skips in `test_dev_workstation.py`, `1` caught `SimpleNamespace` access failure in `test_new_run_callers.py`); fixed via defensive `getattr` in `shadow_web/app.py:1600-1619` -> `316 passed in 79.96s` + `scripts/validate_dev.ps1` (`274 passed in 63.45s`, `compileall`, `validate_agent_docs.dart`, `validate_workspace_hygiene.dart`, exit `0`).
   - Concurrent isolated E2E (`run_concurrent_e2e.py`): Stream A Arabic RTL DOCX completed (`3293.7ms`, RTL XML verified), Stream B Honorários Photo EXIF (`2026-12-02`) + PDF + canonical PDF + synthetic fake-Gmail draft (`379.1ms`, `send_allowed=False`), Stream C `4/4` polling OK; Win32 process tree `246.39 MB` idle -> `758.40 MB` peak RSS, `+8.125s` CPU.
   - Playwright Chromium UI (`mode=shadow`): `#honorarios-module-frame` state preserved across tab switches, confirmation dialog on overwrite, dynamic AI OCR helper copy (`hasGemini4Neon=False`), `0` send buttons, `0` console errors, `0` horizontal overflow at `1440x900` and `390x844`.
8. **Rollout and fallback**:
   - Promoted Honorários `main` (`af0e11921f1bf42094d09970a5c4b0b0e95e55cd`) -> promoted Translate `main` -> rebuilt canonical `.venv311` (`setup_python311_env.ps1 -Recreate`) -> ran live smoke checks on `http://127.0.0.1:8877` -> verified zero-mutation baseline diff. Rollback via `LEGALPDF_HONORARIOS_DISABLED=1` or `git checkout <prior_sha>`.
