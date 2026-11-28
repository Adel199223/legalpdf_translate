# ExecPlan: Microsoft Edge Integration Performance and OCR Reliability Hardening

- **Status**: Completed (`feat/edge-perf-and-ocr-hardening`)
- **Date**: 2026-11-28
- **Budget**: Target `<= $10–15` additional live API spend (`$19.90` prior campaign spent; `$60.00` hard cumulative ceiling). **Actual additional spend: `$1.294341`** (logged in private `scratch/api_spend_ledger.json`).

## 1. Goal and Non-Goals
- **Goal**:
  1. Eliminate the ~78s browser bootstrap and settings-save latency caused by the Edge native-host C# launcher stdin deadlock, duplicated `--self-test` / provider-state probes, uncached subprocess checks, and synchronous Word COM blocking on non-Word paths, targeting `1–3s` initial usable UI and `<2s` ordinary settings saves and warm refreshes while keeping real failure detection intact.
  2. Resolve recurring full-page Gemini OCR HTTP `400 recitation` (`blocked_recitation` / `provider_recitation_blocked`) failures exemplified by `oficio10.pdf`, benchmark representative Portuguese judicial documents across current Gemini models, local OCR (`Windows.Media.Ocr` `pt-PT` / Tesseract), and authorized OpenAI OCR, and implement independent OCR model configuration, bounded fallback routing, and complete PR #342 cost accounting.
- **Non-Goals**:
  - Weakening PR #342 completeness validation, adaptive `high -> xhigh` escalation, `<w:noBreakHyphen/>` RTL formatting, Word COM ownership/safety checks, or fail-closed billing guards.
  - Modifying user Edge browser profiles/extensions or touching live Gmail accounts/drafts.
  - Bypassing provider safety/recitation filters or silently routing confidential judicial documents to unauthorized external providers.

## 2. Worktree Provenance
- **Worktree Path**: `C:\Users\FA507\.codex\worktrees\edge-perf-and-ocr-hardening\legalpdf_translate`
- **Branch Name**: `feat/edge-perf-and-ocr-hardening`
- **Base Branch**: `main`
- **Base SHA**: `afd3eff2404356438e11e9c60c3ba9596a507c97`
- **Target Integration Branch**: `main` (PR -> CI -> Merge -> sync canonical `main`, preserving preexisting local doc edits & `.codex-remote-attachments/`, and preserving canonical signed/reputable `LegalPDFGmailFocusHost.exe` due to Windows Smart App Control `VerifiedAndReputablePolicyState = 1`)

## 3. Root Causes & Implementation Outcomes
### Phase A — Edge Native Host & Browser Performance
- **Established Root Causes**:
  1. `LegalPDFGmailFocusHostLauncher.cs` called `ReadSingleNativeMessageAsync(Console.OpenStandardInput())` unconditionally before `WaitForExit()` even on `--self-test` CLI invocations, hanging for the 15s subprocess timeout whenever stdin remained open.
  2. `gmail_focus_host.py` omitted `stdin=subprocess.DEVNULL` on `_host_executable_supports_self_test`, `_run_edge_native_host_self_test`, and `_run_python_runtime_probe`, and lacked TTL caching, running `--self-test` repeatedly (~15s each).
  3. `shadow_web/app.py` invoked `build_browser_provider_state` twice per `/api/bootstrap` and blocked synchronously on the cold Word COM readiness probe (`~11.4s`).
  4. `save_browser_settings` / `api_settings_save` unconditionally re-ran native-host self-tests and `live_gmail_bridge.sync()` on unrelated settings changes.
  5. `discover_edge_unpacked_gmail_extensions` ignored Edge `COMMAND_LINE` (`location == 8`) extension entries.
- **Measured Improvements (Isolated Harness)**:
  - `/api/bootstrap (COLD)`: `79.79s` (`2` provider-state builds) -> **`1.66s`** (`1` build, Word warm-up `checking`).
  - `/api/bootstrap (WARM)`: **`1.31s`**; `/api/bootstrap/shell`: `18.27s` -> **`0.50s`**.
  - `/api/settings/save (unrelated)`: `66.67s` -> **`0.96s`** (live UI `#settings-save` verified `1.03s`).
  - `inspect_edge_native_host(run_self_test=True)`: `15.16s` timeout -> **`1.37s`** cold / **`0.0013s`** cached.

### Phase B — OCR Reliability, Model Evaluation & Accounting
- **Reproduction & 7-Doc Judicial Benchmark (`$0.439` spend)**:
  - Reproduced `oficio10.pdf` full-page `gemini-4-neon` `HTTP 400 recitation` (`blocked_recitation`).
  - Benchmark across 7 local judicial PDFs showed `gemini-4-neon` (`6/7`, `24.25s`, `$0.305`) and `gemini-4-hydrogen` (`6/7`, `5.97s`, `$0.051`) both failed recitation on `oficio10.pdf`, whereas **`gemini-3.5-flash-lite`** (`7/7`, `0` recitation, `2.07s` avg, `$0.00226/page`, `0.9963` digital-control word F1), **`gemini-3.8-flash`** (`7/7`, `0` recitation, `6.99s` avg), and **`Windows.Media.Ocr` (`pt-PT`)** (`7/7`, `0.67s` avg, `$0.00`) all succeeded. OpenAI `gpt-4o-mini` (`9.49s` avg, `$0.041`) missed 12/19 case numbers (`word_f1=0.8270`).
- **Implemented Hardening**:
  - Updated `gemini_client.py` (`gemini-3.8-flash`, `gemini-3.6-flash`, model-aware `normalize_gemini_thinking_level_for_model`).
  - Extended `accounting_policy.py` (`gemini_public_standard_2026_11_28`) with verified Paid Tier rates and limits for `gemini-4-hydrogen`, `gemini-3.8-flash`, and `gemini-3.5-flash-lite`.
  - Updated `ocr_engine.py`: `GEMINI_OCR_DEFAULT_MODEL = "gemini-3.5-flash-lite"`, `image_detail="high"`, `LocalWindowsOcrEngine`, and automatic fallback `primary -> gemini-3.5-flash-lite -> gemini-3.8-flash -> LocalWindowsOcrEngine` (without modifying `ordinary_windows_ocr_worker.ps1`).
  - Updated settings UI (`index.html`, `power_tools_ui.js`, `power_tools_service.py`, `translation_service.py`) with model suggestions and Windows OCR status.
- **End-to-End & Visual Word Verification**:
  - Verified `oficio10.pdf` live fallback (`gemini-4-neon -> gemini-3.5-flash-lite`, `2459` chars, `$0.00237`), `OcrMode.ALWAYS` workflow run (`ocr_used_pages=1`, `coverage_status="complete"`, `unknown_cost_count=0`, `$0.2754`), and ordinary multimodal runs on `oficio10.pdf` + 2 unseen scans (`1_PDFsam_auto (1).pdf`, `pd460.pdf` p2), all visually verified after native Microsoft Word 16.0 rendering.

## 4. Verification Status
- Targeted Phase A + Phase B suites: `250 passed` after code/test edits; full validation (`scripts/validate_dev.ps1 -Full`) and post-docs `validate_dev.ps1` executed before merge.
