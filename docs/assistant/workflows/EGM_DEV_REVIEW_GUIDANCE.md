# Elephant-Goldfish Model (EGM) — Optional Development Review Guidance

Use EGM (`egm-review`, `egm-review-loop`, `egm-drift-report`, `egm-brainstorm`, `egm-draft`, `egm-resolve`) selectively for **high-leverage engineering and documentation tasks** on local Antigravity.

## When to Invoke EGM
- **Complex architectural decisions** across LegalPDF Translate, Honorários, and Cloud Operations.
- **Security-sensitive or irreversible safeguards** (e.g., Gmail draft-only boundaries, `PreToolUse` hooks, AES-256-GCM snapshot/journal integrity, return reconciliation locking).
- **Hard or recurring multi-file bugs** where fresh eyes catch blind spots, race conditions, or bypassed assumptions.
- **Independent design / ExecPlan review** before writing major code (`egm-review` / `egm-implementation-readiness`).
- **Documentation-versus-code drift audits** (`egm-drift-report`) across `SKILL.md`, `CLOUD_OPERATIONS_USER_GUIDE.md`, `APP_KNOWLEDGE.md`, and `cloud_ops.py`.
- **Consequential refactoring or translation-quality pipeline changes** (e.g., glossary matching, semantic audit boundaries, OOXML/RTL verification).

## When NOT to Invoke EGM (Use Ordinary Focused Workflow Instead)
- Ordinary LegalPDF translations or Honorários fee requests (never invoke EGM during Operational Mode — LegalPDF already has its own deterministic OOXML/RTL checks and Arabic semantic audit/repair pipeline).
- Routine single-file fixes, small UI tweaks, test additions, or narrow doc typo updates.
- Automated multi-round loops on trivial docs (prefer a targeted 1–2 persona `invoke_subagent` check using `egm-codebase-details` and/or `egm-design` when you only need a fast, low-cost fresh-context critique).
