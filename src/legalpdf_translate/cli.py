"""Command-line interface for LegalPDF Translate."""

from __future__ import annotations

import argparse
import getpass
import sys
from datetime import datetime
from pathlib import Path

from .checkpoint import (
    bool_from_text,
    parse_effort,
    parse_effort_policy,
    parse_image_mode,
    parse_ocr_engine_policy,
    parse_ocr_mode,
)
from .config import (
    DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    DEFAULT_TRANSLATION_PROVIDER,
    GEMINI_SEMANTIC_REVIEW_POLICIES,
    normalize_gemini_semantic_review_policy,
)
from .output_paths import require_writable_output_dir_text
from .ocr_engine import default_ocr_api_env_name, normalize_ocr_api_provider
from .provider_client import (
    default_translation_model,
    normalize_translation_provider,
    resolve_provider_translation_model,
)
from .queue_runner import queue_result_from_run_summary, run_queue_manifest
from .review_export import export_review_queue
from .secrets_store import (
    delete_gemini_key,
    delete_openai_key,
    delete_ocr_key,
    get_gemini_key,
    get_openai_key,
    get_ocr_key,
    set_gemini_key,
    set_openai_key,
    set_ocr_key,
)
from .types import BudgetExceedPolicy, RunConfig, TargetLang, TranslationApiProvider
from .user_settings import load_gui_settings
from .workflow import TranslationWorkflow


def _timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_lang(value: str) -> TargetLang:
    upper = value.strip().upper()
    if upper == TargetLang.EN.value:
        return TargetLang.EN
    if upper == TargetLang.FR.value:
        return TargetLang.FR
    if upper == TargetLang.AR.value:
        return TargetLang.AR
    raise argparse.ArgumentTypeError("lang must be EN, FR, or AR")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="legalpdf-translate")
    parser.add_argument("--pdf", help="Path to input PDF or image file.")
    parser.add_argument("--lang", type=_parse_lang, help="Target language: EN|FR|AR.")
    parser.add_argument("--outdir", help="Output folder path.")
    parser.add_argument(
        "--provider",
        default=None,
        choices=["gemini", "openai"],
        help="Translation API provider (default: saved setting or gemini).",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Optional translation model ID override (default: provider default).",
    )
    parser.add_argument(
        "--helper-thinking-level",
        default=None,
        choices=["low", "medium", "high", "xhigh"],
        help="Gemini thinking level for lightweight helper calls (default: high).",
    )
    parser.add_argument(
        "--gemini-decisions-advisory",
        default=None,
        help="Enable opt-in advisory Gemini Decisions QA triage: true|false.",
    )
    parser.add_argument(
        "--semantic-review-policy",
        default=None,
        choices=list(GEMINI_SEMANTIC_REVIEW_POLICIES),
        help=(
            "Independent Gemini semantic review policy for gemini_structural_v1 runs: "
            "standard|enhanced|maximum|fast_structural_only (default: saved setting or standard)."
        ),
    )
    parser.add_argument("--effort", default="high", choices=["high", "xhigh"], help="Reasoning effort.")
    parser.add_argument(
        "--effort-policy",
        default=None,
        choices=["adaptive", "fixed_high", "fixed_xhigh"],
        help="Effort policy (default adaptive; if omitted, --effort maps to fixed policy for compatibility).",
    )
    parser.add_argument(
        "--allow-xhigh-escalation",
        default="false",
        help="Allow adaptive per-page xhigh escalation: true|false.",
    )
    parser.add_argument("--images", default="off", choices=["off", "auto", "always"], help="Image mode.")
    parser.add_argument("--start-page", type=int, default=1, help="1-based start page (default: 1).")
    parser.add_argument("--end-page", type=int, default=None, help="Optional 1-based inclusive end page.")
    parser.add_argument("--max-pages", type=int, default=None, help="Optional maximum pages to translate.")
    parser.add_argument("--workers", type=int, default=3, help="Parallel workers (1..6).")
    parser.add_argument("--budget-cap-usd", type=float, default=None, help="Optional USD budget cap for the run.")
    parser.add_argument(
        "--cost-profile-id",
        default="default_local",
        help="Cost profile identifier for budget accounting (default: default_local).",
    )
    parser.add_argument(
        "--budget-on-exceed",
        default="warn",
        choices=["warn", "block"],
        help="Behavior when pre-run estimate exceeds cap: warn|block (default: warn).",
    )
    parser.add_argument("--resume", default="true", help="Resume from checkpoints: true|false.")
    parser.add_argument("--page-breaks", default="true", help="Insert page breaks: true|false.")
    parser.add_argument(
        "--keep-intermediates",
        default="true",
        help="Keep pages/images in run folder for resume/rebuild: true|false.",
    )
    parser.add_argument(
        "--preserve-bidi-controls",
        action="store_true",
        help="Preserve bidi control characters in DOCX output (default strips for Word compatibility).",
    )
    parser.add_argument(
        "--context-file",
        default="",
        help="Optional context file path; empty string disables context.",
    )
    parser.add_argument(
        "--glossary-file",
        default="",
        help="Optional glossary JSON path (overrides settings value when provided).",
    )
    parser.add_argument(
        "--rebuild-docx",
        action="store_true",
        help="Rebuild DOCX from existing run_dir/pages without API calls.",
    )
    parser.add_argument(
        "--analyze-only",
        action="store_true",
        help="Analyze extraction/image heuristics only (no API calls).",
    )
    parser.add_argument(
        "--review-export",
        default="",
        help="Optional output path prefix or directory for review queue export (.csv + .md).",
    )
    parser.add_argument(
        "--queue-manifest",
        default="",
        help="Optional queue manifest path (.json or .jsonl).",
    )
    parser.add_argument(
        "--rerun-failed-only",
        default="false",
        help="Queue mode only: rerun only previously failed jobs true|false.",
    )
    parser.add_argument("--ocr-mode", default="auto", choices=["off", "auto", "always"], help="OCR mode.")
    parser.add_argument(
        "--ocr-engine",
        default="local_then_api",
        choices=["local", "local_then_api", "api"],
        help="OCR engine routing.",
    )
    parser.add_argument("--ocr-api-base-url", default="", help="Optional OCR API base URL.")
    parser.add_argument("--ocr-api-model", default="", help="Optional OCR API model.")
    parser.add_argument("--ocr-api-key-env", default="", help="Environment variable for OCR API key.")
    parser.add_argument("--set-gemini-key", action="store_true", help="Store Gemini API key securely.")
    parser.add_argument("--clear-gemini-key", action="store_true", help="Delete stored Gemini API key.")
    parser.add_argument("--set-openai-key", action="store_true", help="Store OpenAI API key securely.")
    parser.add_argument("--clear-openai-key", action="store_true", help="Delete stored OpenAI API key.")
    parser.add_argument("--set-ocr-key", action="store_true", help="Store OCR API key securely.")
    parser.add_argument("--clear-ocr-key", action="store_true", help="Delete stored OCR API key.")
    return parser


def _handle_key_commands(args: argparse.Namespace) -> int | None:
    requested = [
        bool(args.set_gemini_key),
        bool(args.clear_gemini_key),
        bool(args.set_openai_key),
        bool(args.clear_openai_key),
        bool(args.set_ocr_key),
        bool(args.clear_ocr_key),
    ]
    if sum(1 for value in requested if value) == 0:
        return None
    if sum(1 for value in requested if value) > 1:
        print(f"[{_timestamp()}] Key command error: choose only one key-management flag.", file=sys.stderr)
        return 1

    try:
        if args.set_gemini_key:
            key_value = getpass.getpass("Enter Gemini API key: ").strip()
            if not key_value:
                print(f"[{_timestamp()}] Key command error: key cannot be empty.", file=sys.stderr)
                return 1
            set_gemini_key(key_value)
            if not get_gemini_key():
                print(f"[{_timestamp()}] Key command error: failed to verify saved key.", file=sys.stderr)
                return 1
            print(f"[{_timestamp()}] Gemini API key saved.")
            return 0
        if args.clear_gemini_key:
            delete_gemini_key()
            print(f"[{_timestamp()}] Gemini API key cleared.")
            return 0
        if args.set_openai_key:
            key_value = getpass.getpass("Enter OpenAI API key: ").strip()
            if not key_value:
                print(f"[{_timestamp()}] Key command error: key cannot be empty.", file=sys.stderr)
                return 1
            set_openai_key(key_value)
            if not get_openai_key():
                print(f"[{_timestamp()}] Key command error: failed to verify saved key.", file=sys.stderr)
                return 1
            print(f"[{_timestamp()}] OpenAI API key saved.")
            return 0
        if args.clear_openai_key:
            delete_openai_key()
            print(f"[{_timestamp()}] OpenAI API key cleared.")
            return 0
        if args.set_ocr_key:
            key_value = getpass.getpass("Enter OCR API key: ").strip()
            if not key_value:
                print(f"[{_timestamp()}] Key command error: key cannot be empty.", file=sys.stderr)
                return 1
            set_ocr_key(key_value)
            if not get_ocr_key():
                print(f"[{_timestamp()}] Key command error: failed to verify saved key.", file=sys.stderr)
                return 1
            print(f"[{_timestamp()}] OCR API key saved.")
            return 0
        if args.clear_ocr_key:
            delete_ocr_key()
            print(f"[{_timestamp()}] OCR API key cleared.")
            return 0
    except RuntimeError as exc:
        print(f"[{_timestamp()}] Key command error: {exc}", file=sys.stderr)
        return 1

    return None


def _validate_required_run_args(args: argparse.Namespace) -> tuple[str, TargetLang, str]:
    if not args.pdf:
        raise ValueError("Missing required argument: --pdf")
    if args.lang is None:
        raise ValueError("Missing required argument: --lang")
    if not args.outdir:
        raise ValueError("Missing required argument: --outdir")
    return args.pdf, args.lang, args.outdir


def _clamp_workers(value: int) -> int:
    if value < 1:
        return 1
    if value > 6:
        return 6
    return value


def _build_run_config_from_args(
    *,
    args: argparse.Namespace,
    raw_args: list[str],
    settings: dict[str, object],
    pdf_arg: str,
    lang_arg: TargetLang,
    outdir_abs: Path,
) -> RunConfig:
    effort_flag_explicit = "--effort" in raw_args
    if args.effort_policy is not None:
        effort_policy = parse_effort_policy(args.effort_policy)
    elif effort_flag_explicit:
        effort_policy = parse_effort_policy("fixed_xhigh" if args.effort == "xhigh" else "fixed_high")
    else:
        effort_policy = parse_effort_policy("adaptive")

    glossary_cli = args.glossary_file.strip()
    glossary_settings = str(settings.get("glossary_file_path", "") or "").strip()
    glossary_effective = glossary_cli or glossary_settings
    budget_cap_usd = args.budget_cap_usd
    if budget_cap_usd is not None and float(budget_cap_usd) < 0.0:
        raise ValueError("--budget-cap-usd must be >= 0 when provided.")
    cost_profile_id = (args.cost_profile_id or "").strip() or "default_local"
    ocr_provider = normalize_ocr_api_provider(settings.get("ocr_api_provider", settings.get("ocr_api_provider_default", "gemini")))
    translation_provider = normalize_translation_provider(
        args.provider if getattr(args, "provider", None) is not None else settings.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER)
    )
    cli_model = (getattr(args, "model", "") or "").strip()
    translation_model = resolve_provider_translation_model(
        translation_provider,
        cli_model or str(settings.get("translation_model", "") or "").strip(),
    )
    helper_thinking_level = str(
        getattr(args, "helper_thinking_level", None)
        or settings.get("helper_thinking_level", "high")
        or "high"
    ).strip().lower()
    decisions_raw = getattr(args, "gemini_decisions_advisory", None)
    decisions_advisory = (
        bool_from_text(decisions_raw)
        if decisions_raw is not None
        else bool(settings.get("gemini_decisions_advisory_enabled", False))
    )
    semantic_review_policy_raw = getattr(args, "semantic_review_policy", None)
    semantic_review_policy = normalize_gemini_semantic_review_policy(
        semantic_review_policy_raw
        if semantic_review_policy_raw is not None
        else settings.get("gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
        default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    )
    return RunConfig(
        pdf_path=Path(pdf_arg).resolve(),
        output_dir=outdir_abs,
        target_lang=lang_arg,
        effort=parse_effort(args.effort),
        effort_policy=effort_policy,
        allow_xhigh_escalation=bool_from_text(args.allow_xhigh_escalation),
        translation_provider=translation_provider,
        translation_model=translation_model,
        helper_thinking_level=helper_thinking_level,
        gemini_decisions_advisory_enabled=decisions_advisory,
        gemini_semantic_review_policy=semantic_review_policy,
        image_mode=parse_image_mode(args.images),
        start_page=int(getattr(args, "start_page", 1) or 1),
        end_page=getattr(args, "end_page", None),
        max_pages=args.max_pages,
        workers=_clamp_workers(int(args.workers)),
        resume=bool_from_text(args.resume),
        page_breaks=bool_from_text(args.page_breaks),
        keep_intermediates=bool_from_text(args.keep_intermediates),
        strip_bidi_controls=not bool(args.preserve_bidi_controls),
        ocr_mode=parse_ocr_mode(args.ocr_mode),
        ocr_engine=parse_ocr_engine_policy(args.ocr_engine),
        ocr_api_provider=ocr_provider,
        ocr_api_base_url=args.ocr_api_base_url.strip() or None,
        ocr_api_model=args.ocr_api_model.strip() or None,
        ocr_api_key_env_name=args.ocr_api_key_env.strip() or default_ocr_api_env_name(ocr_provider),
        context_file=Path(args.context_file).resolve() if args.context_file.strip() != "" else None,
        context_text=None,
        glossary_file=Path(glossary_effective).expanduser().resolve() if glossary_effective else None,
        budget_cap_usd=budget_cap_usd,
        cost_profile_id=cost_profile_id,
        budget_on_exceed=BudgetExceedPolicy(args.budget_on_exceed.strip().lower()),
    )


def _print_cli_quality_summary(summary_path: Path | None) -> None:
    if summary_path is None or not summary_path.exists():
        return
    try:
        import json

        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    qv = payload.get("quality_verification")
    if not isinstance(qv, dict):
        return
    status = str(qv.get("semantic_review_status", "") or "").strip() or "unknown"
    policy = str(qv.get("semantic_review_policy", "") or "").strip() or "default"
    warnings_count = int(qv.get("warnings_count", 0) or 0)
    critical_count = int(qv.get("critical_unresolved_count", 0) or 0)
    manual_required = bool(qv.get("manual_review_required", False))
    print(
        f"[{_timestamp()}] Quality verification: status={status} policy={policy} "
        f"warnings={warnings_count} critical_unresolved={critical_count} manual_review_required={manual_required}"
    )
    warnings = qv.get("warnings")
    if isinstance(warnings, list):
        for item in warnings[:5]:
            if not isinstance(item, dict):
                continue
            sev = str(item.get("severity", "info") or "info").upper()
            page = item.get("page_number")
            title = str(item.get("title") or item.get("message") or "").strip()
            page_label = f"p.{page}" if page else "run"
            if title:
                print(f"[{_timestamp()}]   [{sev}] ({page_label}) {title}")


def main(argv: list[str] | None = None) -> int:
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    parser = build_arg_parser()
    args = parser.parse_args(raw_args)
    key_command_result = _handle_key_commands(args)
    if key_command_result is not None:
        return key_command_result

    def log_callback(message: str) -> None:
        print(f"[{_timestamp()}] {message}")

    def progress_callback(page: int, total: int, status: str) -> None:
        print(f"[{_timestamp()}] page={page}/{total} status={status}")

    settings = load_gui_settings()

    queue_manifest_raw = str(args.queue_manifest or "").strip()
    if queue_manifest_raw != "":
        try:
            rerun_failed_only = bool_from_text(args.rerun_failed_only)
            manifest_path = Path(queue_manifest_raw).expanduser().resolve()

            def _run_job(job_payload: dict[str, object]):
                pdf_value = str(
                    job_payload.get("pdf", job_payload.get("pdf_path", ""))
                    or ""
                ).strip()
                if pdf_value == "":
                    raise ValueError("Queue job missing required 'pdf' field.")
                lang_value = str(
                    job_payload.get("lang", args.lang.value if args.lang is not None else "")
                    or ""
                ).strip()
                if lang_value == "":
                    raise ValueError("Queue job missing required language (set job.lang or CLI --lang).")
                outdir_value = str(
                    job_payload.get("outdir", job_payload.get("output_dir", args.outdir or ""))
                    or ""
                ).strip()
                if outdir_value == "":
                    raise ValueError(
                        "Queue job missing required output dir (set job.outdir/output_dir or CLI --outdir)."
                    )
                lang_arg = _parse_lang(lang_value)
                outdir_abs = require_writable_output_dir_text(outdir_value)
                config = _build_run_config_from_args(
                    args=args,
                    raw_args=raw_args,
                    settings=settings,
                    pdf_arg=pdf_value,
                    lang_arg=lang_arg,
                    outdir_abs=outdir_abs,
                )
                workflow = TranslationWorkflow(log_callback=log_callback, progress_callback=progress_callback)
                return queue_result_from_run_summary(workflow.run(config))

            queue_summary = run_queue_manifest(
                manifest_path=manifest_path,
                run_job=_run_job,
                rerun_failed_only=rerun_failed_only,
                log_callback=log_callback,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[{_timestamp()}] Queue error: {exc}", file=sys.stderr)
            return 1

        print(
            f"[{_timestamp()}] Queue finished: total={queue_summary.total_jobs}, "
            f"done={queue_summary.done_jobs}, failed={queue_summary.failed_jobs}, "
            f"skipped={queue_summary.skipped_jobs}"
        )
        print(f"[{_timestamp()}] Queue summary: {queue_summary.queue_summary_path}")
        print(f"[{_timestamp()}] Queue checkpoint: {queue_summary.checkpoint_path}")
        return 0 if queue_summary.success else 1

    try:
        pdf_arg, lang_arg, outdir_arg = _validate_required_run_args(args)
        outdir_abs = require_writable_output_dir_text(outdir_arg)
        config = _build_run_config_from_args(
            args=args,
            raw_args=raw_args,
            settings=settings,
            pdf_arg=pdf_arg,
            lang_arg=lang_arg,
            outdir_abs=outdir_abs,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[{_timestamp()}] Config error: {exc}", file=sys.stderr)
        return 1

    workflow = TranslationWorkflow(log_callback=log_callback, progress_callback=progress_callback)

    if args.analyze_only:
        if args.rebuild_docx:
            print(f"[{_timestamp()}] Config error: --analyze-only cannot be combined with --rebuild-docx.", file=sys.stderr)
            return 1
        try:
            analysis = workflow.analyze(config)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[{_timestamp()}] Analyze error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # noqa: BLE001
            print(f"[{_timestamp()}] Analyze runtime error: {exc}", file=sys.stderr)
            return 2
        print(
            f"[{_timestamp()}] Analyze complete: selected_pages={analysis.selected_pages_count}, "
            f"would_attach_images={analysis.pages_would_attach_images}"
        )
        print(f"[{_timestamp()}] Analyze report: {analysis.analyze_report_path} (run_dir={analysis.run_dir})")
        return 0

    if args.rebuild_docx:
        try:
            rebuilt_path = workflow.rebuild_docx(config)
        except (FileNotFoundError, ValueError) as exc:
            print(f"[{_timestamp()}] Rebuild error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # noqa: BLE001
            print(f"[{_timestamp()}] Rebuild runtime error: {exc}", file=sys.stderr)
            return 2
        print(f"[{_timestamp()}] Saved DOCX: {rebuilt_path}")
        return 0

    try:
        summary = workflow.run(config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[{_timestamp()}] Input/config error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"[{_timestamp()}] Runtime error: {exc}", file=sys.stderr)
        return 2

    review_export_path = str(args.review_export or "").strip()
    if review_export_path != "":
        summary_path = summary.run_summary_path or (summary.run_dir / "run_summary.json")
        try:
            csv_path, md_path, review_count = export_review_queue(
                summary_path=summary_path,
                output_path=Path(review_export_path),
            )
            print(
                f"[{_timestamp()}] Review export: {csv_path} and {md_path} "
                f"(items={review_count})"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[{_timestamp()}] Review export warning: {exc}", file=sys.stderr)

    summary_path = summary.run_summary_path or (summary.run_dir / "run_summary.json")
    _print_cli_quality_summary(summary_path)

    if summary.success and summary.output_docx is not None:
        print(f"[{_timestamp()}] Saved DOCX: {summary.output_docx}")
        if summary.run_summary_path is not None:
            print(f"[{_timestamp()}] Run report: {summary.run_summary_path} (run_dir={summary.run_dir})")
        return 0

    if summary.partial_docx is not None:
        print(f"[{_timestamp()}] Partial export: {summary.partial_docx}")
    if summary.error == "docx_write_failed" and summary.attempted_output_docx is not None:
        print(
            f"[{_timestamp()}] DOCX save failed at: {summary.attempted_output_docx}",
            file=sys.stderr,
        )
    if summary.run_summary_path is not None:
        print(f"[{_timestamp()}] Run report: {summary.run_summary_path} (run_dir={summary.run_dir})", file=sys.stderr)
    print(f"[{_timestamp()}] Failed: {summary.error}; failed_page={summary.failed_page}", file=sys.stderr)
    return summary.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
