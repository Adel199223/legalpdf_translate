# AGENTS.md

Quick guardrails for coding agents (Antigravity and other coding agents) working in `legalpdf_translate`.

- Primary runbook: `agent.md`
- Canonical app architecture/status: `APP_KNOWLEDGE.md`
- Fresh-session handoff: `docs/assistant/HANDOFF.md`
- Validation guide: `docs/assistant/VALIDATION.md`
- Live Gmail guide: `docs/assistant/GMAIL_LIVE_TESTING.md`
- Machine routing map: `docs/assistant/manifest.json`

## Project Snapshot
- **Unified Primary Workspace**: `C:\Users\FA507\.codex\legalpdf_translate` (multi-root config: `C:\Users\FA507\.codex\LegalPDF.code-workspace`). Manage **both** LegalPDF Translate and LegalPDF Honorários from here without switching Antigravity projects.
- **Cross-Repo Guide & Compatibility**: Read `docs/assistant/UNIFIED_LEGALPDF_WORKSPACE.md` and `docs/assistant/runtime/UNIFIED_COMPATIBILITY.json` to route tasks automatically between Translate (`C:\Users\FA507\.codex\legalpdf_translate`, branch `main`) and Honorários (`C:\Users\FA507\Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do`, branch `main`, preserving Honorários domain/template/draft-only rules).
- Canonical branch for live Gmail: `main`
- Current build/branch and acceptance status: `docs/assistant/HANDOFF.md`; distinguish unpublished integration work from canonical main.
- Primary UI: local browser app; live/Gmail port `8877` (mounted Honorários at `/honorarios` live and `/honorarios-shadow` isolated synthetic); Gmail bridge port `8765`
- Development UI review mode: browser `mode=shadow` with isolated app data

## Remote Agents / Cloud Operational Auto-Routing
- When running inside Antigravity Remote Agents / Linux cloud (`/home/antigravity` or `.venv-cloud`), automatically treat natural-language translation, OCR, Gmail inbox inspection/attachment intake, threaded court translation reply drafts, Honorários fee-request preparation + verified unsent Gmail drafting, sent-email verification/reconciliation, shared-transport, history/duplicate lookup, and deliverable-retrieval requests as **Operational Mode** via `.agents/skills/legalpdf-cloud-operations/SKILL.md` (`tooling/legalpdf_cloud_ops.py`) — even when the user does not mention a skill name, slash command, or CLI flags.
- Enforce **strict draft-only Gmail boundaries** (`draft_only: true`, `send_allowed: false`, `AGY_UNATTENDED=1`): NEVER send, reply-send, forward, react, trash, or delete emails/drafts, NEVER modify unrelated drafts, and ask before archiving or updating existing drafts.
- Never modify source code, run software test suites, or create Git commits for routine professional requests unless the user explicitly asks for development/fixes.
- Ask questions ONLY when genuinely required by Honorários clarification gates or safety blockers.

## Translation quality work
- Success means an ordinary Start produces editable Word output with accurate legal meaning, intact literals and the original relationships among headings, fields, rows, paragraphs, signatures and footers. Review the actual Word pages. Record appearance differences separately.
- For a defect, use the smallest ordinary-path replay that can distinguish source extraction, translation and rendering. Check an unaffected control. Keep fresh-run acceptance and installed status separate. See `agent.md` under “Translation quality decisions”.
- Resume from the short current handoff. Verify a claimed running job against its terminal evidence before acting. An expired spending permission stops new dispatch, while offline investigation and scoped documentation can continue.
- Never transfer or embed source logos, coats of arms, crests, or graphic emblems into translated Word DOCX outputs; translate only readable agency/institution text lines.

## Approval Gates
Ask before executing any of the following:
1. Destructive operations (delete/reset/overwrite data or history).
2. Risky DB/schema operations (migration edits, backfills, destructive SQL).
3. Force-push or history rewrite.
4. Publish/release/deploy actions.
5. Non-essential external network actions.

## Contract Rules
- Do not change backend route paths, API payload shapes, submitted select values, Gmail/native-host/extension contracts, or browser route IDs unless the task explicitly requires that contract change.
- Do not weaken safe rendering. Browser UI changes that render dynamic text must preserve safe text insertion patterns.
- Do not print secrets, tokens, `.env` values, app-data dumps, live Gmail content, or private config contents.
- Do not create full repo ZIPs or review bundles unless explicitly requested.

## Validation Defaults
- Setup uses tracked `.python-version`, `uv.lock` and `scripts/setup_python311_env.ps1`. Keep existing package versions during routine work; do not run unlocked pip installs, `uv lock --upgrade`, or recreate a live environment merely to validate a change. Test reconstruction in an isolated checkout/environment first. `-Recreate` preserves/restores the previous environment.
- Use `.\.venv311\Scripts\python.exe` for pytest. Do not use bare/global Python for project tests.
- Standard docs/product validation (cross-repo change-aware):
  - **Isolated Honorários edits**: run Honorários validation only (`scripts/validate_dev.ps1 -Group quick` or `-Full`, plus `public_repo_gate.py --outgoing`); never trigger full Translate suites for isolated Honorários changes.
  - **Docs / compatibility metadata only** (`docs/assistant/runtime/UNIFIED_COMPATIBILITY.json`, `.md`): `scripts/validate_dev.ps1 -Changed` routes to `docs_only` (`0` pytest files; docs/hygiene + privacy gate only).
  - **Translate edits**: `.\.venv311\Scripts\python.exe -m pytest -q <targeted tests>` or `powershell -ExecutionPolicy Bypass -File scripts/validate_dev.ps1 -Changed` (`tooling/select_validation.py` + `tooling/privacy_gate.py --outgoing`); escalate to `-Full` only for core workflow/translation/DB/dependency changes or pre-release.
- Encrypted backups (`C:\Users\FA507\LegalPDF-Backups\`, recovery key separated at `C:\Users\FA507\LegalPDF-Recovery-Key\master_recovery_key.json`): see `docs/assistant/BACKUP_AND_RECOVERY.md` (`tooling/legalpdf_backup.py backup` / `restore-test`, scheduled daily via `LegalPDFDailyEncryptedBackup`).
- If `dart run ...` fails with `Unable to find AOT snapshot for dartdev`, record it and rely on the direct-Dart fallback when the wrapper reports fallback success.

## ExecPlans
- Major or multi-file work requires an ExecPlan under `docs/assistant/exec_plans/active/`.
- Use lifecycle rules in `docs/assistant/exec_plans/PLANS.md`.
- Small isolated changes may skip ExecPlan when risk is low and scope is single-purpose.

## Worktree Isolation
- For concurrent threads, isolate work with `git worktree` before coding.
- Keep `main` stable as integration branch.
- For major work on `main`, branch to `feat/<scope-name>` first.
- Do not switch branches in the primary canonical worktree while a LegalPDF browser server launched from that worktree is running.
- If the canonical live server is active on `8877`/`8765`, modify files in a separate worktree or stop only clearly identified LegalPDF `python.exe`/`pythonw.exe -m legalpdf_translate.shadow_web.server` processes when the task permits it.

## Live vs Shadow Mode
- Live Gmail extension intake must use canonical `main` at `C:\Users\FA507\.codex\legalpdf_translate`.
- Feature branches and review worktrees should use browser `mode=shadow` and isolated workspaces for UI review.
- Coding agents must not click the live Gmail extension, operate live Gmail via Antigravity's built-in `browser` subagent / Playwright / Chrome DevTools, or use Antigravity's installed `gmail` plugin against live Gmail unless the user explicitly authorizes that scope.
- Keep assistant-side Google Workspace plugins (`gmail`, `gdrive`, `gdocs`) strictly separate from the app's own Windows `gog` CLI helper.
- Generated DOCX/PDF files must be manually reviewed before any Gmail draft is sent.
- Keep Portuguese court reply Gmail drafts (both agent-prepared and app-generated) simple and concise matching the user's sent emails (`Bom dia,`, `Envio em anexo a tradução solicitada e o requerimento de honorários.`, an optional single sentence such as `Junto também o termo de compromisso.` only when an oath/declaration PDF is attached, `Estou à disposição para quaisquer esclarecimentos adicionais que se façam necessários.`, `Atenciosamente,\n<name>`); do not add verbose numbered attachment lists or fee/word-count/VAT/IRS/IBAN summaries already inside the attached `Requerimento de Honorários` PDF.
- Close any `Termo de Compromisso` / `Declaração de Compromisso de Honra` using the user's standard wording (`Comprometo-me, por minha honra, a desempenhar fielmente as funções que me são confiadas.` + `Comprometo-me a traduzir de forma fiel, integral, exata e imparcial o conteúdo do documento, sem acrescentar, omitir ou alterar o seu sentido, e a respeitar a confidencialidade das informações de que tenha conhecimento no exercício destas funções.`) and close with the centered location/date and the translator's name directly underneath (matching the `Requerimento de Honorários` closing), with no `Assinatura:` label or blank signature space.

## Routing Rules
- For support or non-technical explanations, route to:
  - `docs/assistant/features/APP_USER_GUIDE.md`
  - `docs/assistant/features/PDF_TO_DOCX_TRANSLATION_USER_GUIDE.md`
- If the user says `implement the template files` or `sync project harness`, run:
  - `docs/assistant/workflows/PROJECT_HARNESS_SYNC_WORKFLOW.md`
- If the user says `audit project harness` or `check project harness`, use:
  - `docs/assistant/workflows/PROJECT_HARNESS_SYNC_WORKFLOW.md`
- If the user says `resume master plan`, `where did we leave off`, or `what is the next roadmap step`, open:
  - `docs/assistant/SESSION_RESUME.md`
- If `docs/assistant/SESSION_RESUME.md` shows a dormant roadmap state, default to normal ExecPlan flow unless the user explicitly asks for roadmap/master-plan work.
- `update codex bootstrap` / `UCBS` means template-system maintenance only, not project-local harness sync.
- If user asks for parity/inspiration against a named product/site/app, run:
  - `docs/assistant/workflows/REFERENCE_DISCOVERY_WORKFLOW.md`
- If task involves OpenAI products/APIs or unstable external facts, run:
  - `docs/assistant/workflows/OPENAI_DOCS_CITATION_WORKFLOW.md`
- If task involves browser automation reliability/provenance, run:
  - `docs/assistant/workflows/BROWSER_AUTOMATION_ENV_PROVENANCE_WORKFLOW.md`
- If task involves heavy cloud machine evaluation, run:
  - `docs/assistant/workflows/CLOUD_MACHINE_EVALUATION_WORKFLOW.md`
- Commit/push requests must follow:
  - `docs/assistant/workflows/COMMIT_PUBLISH_WORKFLOW.md`
- Fresh-session continuity starts with `docs/assistant/HANDOFF.md`, then only the applicable current plan section. PR summaries and dated history are evidence, not current continuation authority.

## Stage-Gate Protocol
Current user authorization and an explicitly approved operation scope take precedence over historical continuation text. Do not request a consumed token again or apply an old stage/credit stop to routine work already authorized. Publication, destructive and live-service boundaries remain in force.

- For risk-triggered complex work, enforce staged execution via:
  - `docs/assistant/workflows/STAGED_EXECUTION_WORKFLOW.md`
- Stop at stage boundaries and require exact continuation token format:
  - `NEXT_STAGE_X`

## Docs Sync Policy
Standing user authorization (2026-09-16): perform useful Docs Sync autonomously. Do not ask again. Update only touched-scope docs; no blanket rewrites. Preserve history and exact beforeimages when replacing current guidance. Publication, destructive operations and live Gmail remain separately gated.

Use `docs/assistant/workflows/DOCS_MAINTENANCE_WORKFLOW.md`. Keep architecture, current handoff, validation and relevant user guides coherent; record deferred gaps when another bounded task must finish first. This does not invoke UCBS or authorize vendored-template changes.

## Assistant and App Context
- Antigravity loads `AGENTS.md` automatically as the workspace rule (do not add a duplicate `GEMINI.md`) and discovers progressive-disclosure workspace skills under `.agents/skills/` (`legalpdf-validate`, `legalpdf-browser-review`, `legalpdf-word-review`, `legalpdf-commit-publish`) that wrap canonical `docs/assistant/workflows/`.
- In Antigravity, use Antigravity's native plan/execute mode and active session models for coding-agent work (historical Astra Ultra / GPT-6.1 Sol assistant routing applies only if a Codex session is used). App translation, OCR, and semantic-review models, effort, and protocols remain separate saved or explicit per-run choices.
- Tool routing in Antigravity: use native file/terminal tools for code/tests, the built-in `browser` subagent or `chrome-devtools`/`playwright` MCP for isolated `mode=shadow` web UI inspection, `windows-desktop-control` MCP (`Screenshot` first; always release via `ControlStatus(release=true)`) for live Microsoft Word/Qt visual checks, and `openaiDeveloperDocs` MCP (`migrated-settings`) for official OpenAI API citations.
- Discover tools, plugins, and MCP servers available in the current session and use their current documentation. Do not infer model capabilities, credentials, browser state, or app ownership from stale inventories.
