"""Windows Gmail draft creation via gog CLI."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Sequence
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from .user_profile import UserProfile

GMAIL_DRAFTS_URL = "https://mail.google.com/mail/u/0/#drafts"
WINDOWS_GOG_WINGET_GLOB = "steipete.gogcli*/gog.exe"
GMAIL_RECONNECT_EXTRA_SCOPES = "https://www.googleapis.com/auth/gmail.compose"
GMAIL_AUTH_READY_TTL_SECONDS = 60.0
GMAIL_AUTH_FAILED_TTL_SECONDS = 15.0
ALLOWED_GOG_SUBCOMMANDS: tuple[tuple[str, ...], ...] = (
    ("auth", "credentials", "list"),
    ("auth", "list"),
    ("auth", "add"),
    ("gmail", "labels", "list"),
    ("gmail", "get"),
    ("gmail", "attachment"),
    ("gmail", "drafts", "create"),
    ("gmail", "drafts", "list"),
    ("gmail", "drafts", "get"),
    ("gmail", "thread", "get"),
)
_GMAIL_AUTH_EXPIRED_RE = re.compile(
    r"invalid_grant|token has been expired or revoked|token (?:has )?expired|token (?:has )?revoked|unauthorized|\b401\b",
    re.IGNORECASE,
)
_GMAIL_AUTH_LOCK = threading.Lock()
_GMAIL_AUTH_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_GMAIL_AUTH_INFLIGHT: set[tuple[str, str]] = set()
_DOCX_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_HONORARIOS_SIGNATURE_MARKERS = (
    "Venho por este meio requerer o pagamento dos honorários",
    "O documento traduzido contém",
    "Total de palavras traduzidas:",
    "O Pagamento deverá ser efetuado para o seguinte IBAN",
)
_HONORARIOS_GMAIL_BODY_PREFIX = """Bom dia,

Envio em anexo {translation_description} e o requerimento de honorários.

Estou à disposição para quaisquer esclarecimentos adicionais que se façam necessários.

"""
_INTERPRETATION_HONORARIOS_GMAIL_BODY_PREFIX = """Bom dia,

Segue em anexo o requerimento de honorários referente ao serviço de interpretação.

Estou à disposição para quaisquer esclarecimentos adicionais que se façam necessários.

"""


@dataclass(slots=True)
class GmailDraftRequest:
    gog_path: Path
    account_email: str
    to_email: str
    subject: str
    body: str
    attachments: tuple[Path, ...]
    reply_to_message_id: str | None = None


@dataclass(slots=True)
class GmailDraftResult:
    ok: bool
    message: str
    stdout: str
    stderr: str
    payload: dict[str, Any] | None = None


@dataclass(slots=True)
class GmailPrereqStatus:
    ready: bool
    message: str
    gog_path: Path | None = None
    account_email: str | None = None
    accounts: tuple[str, ...] = ()
    auth_state: str = "unknown"
    reconnect_recommended: bool = False
    auth_checked_at: str = ""


def build_honorarios_gmail_subject(case_number: str) -> str:
    return f"Tradução e requerimento de honorários - Processo {case_number.strip()}"


def build_manual_interpretation_honorarios_gmail_subject(case_number: str) -> str:
    return f"Requerimento de honorários - Processo {case_number.strip()}"


def build_honorarios_gmail_body(profile: UserProfile, *, translation_count: int) -> str:
    translation_description = "a tradução solicitada" if translation_count == 1 else "as traduções solicitadas"
    signature_lines = ["Atenciosamente,", profile.document_name.strip()]
    phone_number = profile.phone_number.strip()
    if phone_number:
        signature_lines.append(phone_number)
    return (
        _HONORARIOS_GMAIL_BODY_PREFIX.format(translation_description=translation_description)
        + "\n".join(signature_lines)
        + "\n"
    )


def build_interpretation_honorarios_gmail_body(profile: UserProfile) -> str:
    signature_lines = ["Atenciosamente,", profile.document_name.strip()]
    phone_number = profile.phone_number.strip()
    if phone_number:
        signature_lines.append(phone_number)
    return _INTERPRETATION_HONORARIOS_GMAIL_BODY_PREFIX + "\n".join(signature_lines) + "\n"


def build_honorarios_gmail_request(
    *,
    gog_path: Path,
    account_email: str,
    to_email: str,
    case_number: str,
    translation_docx: Path,
    honorarios_pdf: Path,
    profile: UserProfile,
) -> GmailDraftRequest:
    recipient = to_email.strip()
    process_number = case_number.strip()
    sender_account = account_email.strip()
    if not recipient:
        raise ValueError("Court Email is required to create a Gmail draft.")
    if not process_number:
        raise ValueError("Case number is required to create the Gmail draft subject.")
    if not sender_account:
        raise ValueError("A Gmail account is required to create the draft.")
    resolved_translation = translation_docx.expanduser().resolve()
    resolved_honorarios = _resolve_honorarios_pdf_attachment(honorarios_pdf)
    missing: list[str] = []
    if not resolved_translation.exists():
        missing.append(f"Translated DOCX not found: {resolved_translation}")
    if missing:
        raise ValueError("\n".join(missing))
    _require_distinct_attachment_paths((resolved_translation, resolved_honorarios))
    return GmailDraftRequest(
        gog_path=gog_path.expanduser().resolve(),
        account_email=sender_account,
        to_email=recipient,
        subject=build_honorarios_gmail_subject(process_number),
        body=build_honorarios_gmail_body(profile, translation_count=1),
        attachments=(resolved_translation, resolved_honorarios),
    )


def build_gmail_batch_reply_request(
    *,
    gog_path: Path,
    account_email: str,
    to_email: str,
    subject: str,
    reply_to_message_id: str,
    translated_docxs: Sequence[Path],
    honorarios_pdf: Path,
    profile: UserProfile,
) -> GmailDraftRequest:
    sender_account = account_email.strip()
    recipient = to_email.strip()
    original_subject = subject.strip()
    reply_message_id = reply_to_message_id.strip()
    if not sender_account:
        raise ValueError("A Gmail account is required to create the draft.")
    if not recipient:
        raise ValueError("Court Email is required to create the Gmail draft.")
    if not original_subject:
        raise ValueError("The original Gmail subject is required to create the reply draft.")
    if not reply_message_id:
        raise ValueError("The original Gmail message ID is required to create the reply draft.")
    resolved_translations = tuple(path.expanduser().resolve() for path in translated_docxs)
    if not resolved_translations:
        raise ValueError("At least one translated DOCX is required to create the reply draft.")
    missing: list[str] = []
    for translation in resolved_translations:
        if not translation.exists():
            missing.append(f"Translated DOCX not found: {translation}")
    resolved_honorarios = _resolve_honorarios_pdf_attachment(honorarios_pdf)
    if missing:
        raise ValueError("\n".join(missing))
    _require_distinct_attachment_paths(resolved_translations + (resolved_honorarios,))
    return GmailDraftRequest(
        gog_path=gog_path.expanduser().resolve(),
        account_email=sender_account,
        to_email=recipient,
        subject=original_subject,
        body=build_honorarios_gmail_body(profile, translation_count=len(resolved_translations)),
        attachments=resolved_translations + (resolved_honorarios,),
        reply_to_message_id=reply_message_id,
    )


def build_interpretation_gmail_reply_request(
    *,
    gog_path: Path,
    account_email: str,
    to_email: str,
    subject: str,
    reply_to_message_id: str,
    honorarios_pdf: Path,
    profile: UserProfile,
) -> GmailDraftRequest:
    sender_account = account_email.strip()
    recipient = to_email.strip()
    original_subject = subject.strip()
    reply_message_id = reply_to_message_id.strip()
    if not sender_account:
        raise ValueError("A Gmail account is required to create the draft.")
    if not recipient:
        raise ValueError("Court Email is required to create the Gmail draft.")
    if not original_subject:
        raise ValueError("The original Gmail subject is required to create the reply draft.")
    if not reply_message_id:
        raise ValueError("The original Gmail message ID is required to create the reply draft.")
    resolved_honorarios = _resolve_honorarios_pdf_attachment(honorarios_pdf)
    return GmailDraftRequest(
        gog_path=gog_path.expanduser().resolve(),
        account_email=sender_account,
        to_email=recipient,
        subject=original_subject,
        body=build_interpretation_honorarios_gmail_body(profile),
        attachments=(resolved_honorarios,),
        reply_to_message_id=reply_message_id,
    )


def build_manual_interpretation_gmail_request(
    *,
    gog_path: Path,
    account_email: str,
    to_email: str,
    case_number: str,
    honorarios_pdf: Path,
    profile: UserProfile,
) -> GmailDraftRequest:
    sender_account = account_email.strip()
    recipient = to_email.strip()
    process_number = case_number.strip()
    if not sender_account:
        raise ValueError("A Gmail account is required to create the draft.")
    if not recipient:
        raise ValueError("Court Email is required to create the Gmail draft.")
    if not process_number:
        raise ValueError("Case number is required to create the Gmail draft subject.")
    resolved_honorarios = _resolve_honorarios_pdf_attachment(honorarios_pdf)
    return GmailDraftRequest(
        gog_path=gog_path.expanduser().resolve(),
        account_email=sender_account,
        to_email=recipient,
        subject=build_manual_interpretation_honorarios_gmail_subject(process_number),
        body=build_interpretation_honorarios_gmail_body(profile),
        attachments=(resolved_honorarios,),
    )


def validate_translated_docx_artifacts_for_gmail_draft(
    *,
    translated_docxs: Sequence[Path],
    honorarios_pdf: Path,
) -> tuple[Path, ...]:
    resolved_translations = tuple(path.expanduser().resolve() for path in translated_docxs)
    resolved_honorarios = _resolve_honorarios_pdf_attachment(honorarios_pdf)
    missing: list[str] = []
    for translation in resolved_translations:
        if not translation.exists():
            missing.append(f"Translated DOCX not found: {translation}")
    if missing:
        raise ValueError("\n".join(missing))
    _require_distinct_attachment_paths(resolved_translations + (resolved_honorarios,))
    for translation in resolved_translations:
        if _docx_contains_honorarios_signature(translation):
            raise ValueError(
                "Translated DOCX is contaminated with honorários content and cannot be attached:\n"
                f"{translation}\n\n"
                "Rerun the translation to create a clean translated DOCX before creating the Gmail draft."
            )
    return resolved_translations


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_gmail_auth_expired_error(text: str) -> bool:
    return bool(_GMAIL_AUTH_EXPIRED_RE.search(str(text or "")))


def validate_gog_command_args(args: Sequence[str]) -> None:
    """Enforce read/draft/least-privilege OAuth only; never allow send operations."""
    tokens = [str(item or "").strip() for item in args if str(item or "").strip()]
    if not tokens:
        raise ValueError("Blocked empty gog command arguments.")
    positional: list[str] = []
    for tok in tokens:
        lower = tok.lower()
        if lower in {"--send", "-send", "--send-now"} or lower.startswith("--send="):
            raise PermissionError("Runtime Gmail guard blocked prohibited send flag.")
        if not tok.startswith("-"):
            positional.append(lower)
        elif tok.startswith("-") and lower in {"--gmail-scope=full"}:
            raise PermissionError("Runtime Gmail guard requires least-privilege readonly Gmail scope.")
    if "send" in positional[:4]:
        raise PermissionError("Runtime Gmail guard blocked prohibited Gmail send command.")
    matched = None
    for allowed in sorted(ALLOWED_GOG_SUBCOMMANDS, key=len, reverse=True):
        if tuple(positional[: len(allowed)]) == allowed:
            matched = allowed
            break
    if matched is None:
        raise PermissionError(
            f"Runtime Gmail guard blocked disallowed gog command: {' '.join(positional[:3]) or '<none>'}"
        )
    if matched == ("auth", "add"):
        lower_tokens = [tok.lower() for tok in tokens]
        if "--gmail-no-send" not in lower_tokens:
            raise PermissionError("Runtime Gmail guard requires --gmail-no-send when adding Gmail OAuth.")
        if "--gmail-scope" in lower_tokens:
            idx = lower_tokens.index("--gmail-scope")
            if idx + 1 >= len(lower_tokens) or lower_tokens[idx + 1] != "readonly":
                raise PermissionError("Runtime Gmail guard requires --gmail-scope readonly.")
        services_val = ""
        for idx, tok in enumerate(lower_tokens):
            if tok == "--services" and idx + 1 < len(lower_tokens):
                services_val = lower_tokens[idx + 1]
                break
            if tok.startswith("--services="):
                services_val = tok.split("=", 1)[1]
                break
        if services_val != "gmail":
            raise PermissionError("Runtime Gmail guard restricts OAuth services to gmail only.")


def invalidate_gmail_auth_cache(account_email: str | None = None) -> None:
    normalized = (account_email or "").strip().lower()
    with _GMAIL_AUTH_LOCK:
        if not normalized:
            _GMAIL_AUTH_CACHE.clear()
            return
        for key in list(_GMAIL_AUTH_CACHE):
            if key[1] == normalized:
                _GMAIL_AUTH_CACHE.pop(key, None)


def probe_gmail_account_auth(
    gog_path: Path,
    account_email: str,
    *,
    timeout: float = 6.0,
) -> tuple[bool, str, bool]:
    """Run a lightweight read-only Gmail API call to verify OAuth token validity."""
    email = account_email.strip()
    if not email:
        return False, "No Gmail account configured for authentication probe.", False
    cmd = [
        str(gog_path.expanduser().resolve()),
        "gmail",
        "labels",
        "list",
        "--account",
        email,
        "--json",
        "--no-input",
    ]
    validate_gog_command_args(cmd[1:])
    try:
        completed = _run_capture_with_timeout(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"Gmail authentication check timed out for {email}.", False
    except OSError as exc:
        return False, f"Failed to execute gog authentication check: {exc}", False
    if completed.returncode == 0:
        return True, f"Gmail authentication verified for {email}.", False
    detail = (completed.stderr or completed.stdout or "Gmail authentication check failed.").strip()
    expired = is_gmail_auth_expired_error(detail)
    return False, detail, expired


def _store_auth_probe_result(
    cache_key: tuple[str, str],
    *,
    ok: bool,
    detail: str,
    expired: bool,
) -> dict[str, Any]:
    checked_at = _utc_now_iso()
    ttl = GMAIL_AUTH_READY_TTL_SECONDS if ok else GMAIL_AUTH_FAILED_TTL_SECONDS
    entry = {
        "ok": ok,
        "detail": detail,
        "expired": expired,
        "checked_at": checked_at,
        "expires_at": time.monotonic() + ttl,
    }
    with _GMAIL_AUTH_LOCK:
        _GMAIL_AUTH_CACHE[cache_key] = entry
        _GMAIL_AUTH_INFLIGHT.discard(cache_key)
    return entry


def _start_background_auth_probe(gog_path: Path, account_email: str) -> None:
    cache_key = (str(gog_path.expanduser().resolve()).lower(), account_email.strip().lower())
    with _GMAIL_AUTH_LOCK:
        if cache_key in _GMAIL_AUTH_INFLIGHT:
            return
        _GMAIL_AUTH_INFLIGHT.add(cache_key)

    def _worker() -> None:
        try:
            ok, detail, expired = probe_gmail_account_auth(gog_path, account_email)
        except Exception as exc:  # noqa: BLE001
            ok, detail, expired = False, str(exc), is_gmail_auth_expired_error(str(exc))
        _store_auth_probe_result(cache_key, ok=ok, detail=detail, expired=expired)

    thread = threading.Thread(
        target=_worker,
        name=f"legalpdf-gmail-auth-probe-{account_email.strip()}",
        daemon=True,
    )
    thread.start()


def build_gmail_reconnect_command(gog_path: Path, account_email: str) -> list[str]:
    email = account_email.strip()
    if not email:
        raise ValueError("A Gmail account email is required to launch OAuth reconnect.")
    cmd = [
        str(gog_path.expanduser().resolve()),
        "auth",
        "add",
        email,
        "--services",
        "gmail",
        "--gmail-scope",
        "readonly",
        "--extra-scopes",
        GMAIL_RECONNECT_EXTRA_SCOPES,
        "--gmail-no-send",
        "--force-consent",
    ]
    validate_gog_command_args(cmd[1:])
    return cmd


class GmailReconnectManager:
    """Single-flight background runner for least-privilege gog OAuth reconnect."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status: str = "idle"
        self._message: str = ""
        self._account_email: str = ""
        self._started_at: str = ""
        self._completed_at: str = ""
        self._process: subprocess.Popen[str] | None = None
        self._cancel_requested: bool = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status,
                "running": self._status == "running",
                "message": self._message,
                "account_email": self._account_email,
                "started_at": self._started_at,
                "completed_at": self._completed_at,
            }

    def cancel(self) -> dict[str, Any]:
        proc: subprocess.Popen[str] | None = None
        with self._lock:
            if self._status != "running":
                return {"ok": True, "cancelled": False, **self.snapshot()}
            self._cancel_requested = True
            proc = self._process
            self._status = "cancelled"
            self._completed_at = _utc_now_iso()
            self._message = "Google sign-in was cancelled."
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
        return {"ok": True, "cancelled": True, **self.snapshot()}

    def start(self, *, gog_path: Path, account_email: str) -> dict[str, Any]:
        cmd = build_gmail_reconnect_command(gog_path, account_email)
        email = account_email.strip()
        with self._lock:
            if self._status == "running":
                return {
                    "ok": True,
                    "started": False,
                    "already_running": True,
                    **{
                        "status": self._status,
                        "running": True,
                        "message": self._message or f"Google sign-in is already open for {self._account_email or email}.",
                        "account_email": self._account_email or email,
                        "started_at": self._started_at,
                        "completed_at": self._completed_at,
                    },
                }
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self._process = proc
            self._cancel_requested = False
            self._status = "running"
            self._account_email = email
            self._started_at = _utc_now_iso()
            self._completed_at = ""
            self._message = (
                f"Complete Google sign-in in your browser for {email} "
                "(read + draft-only, never sends automatically)."
            )

        def _watch() -> None:
            try:
                stdout, stderr = proc.communicate(timeout=300)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    stdout, stderr = proc.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    stdout, stderr = "", ""
                rc = -1
            except Exception as exc:  # noqa: BLE001
                stdout, stderr = "", str(exc)
                rc = -1
            with self._lock:
                cancelled = self._cancel_requested
            if cancelled:
                with self._lock:
                    self._process = None
                    self._status = "cancelled"
                    self._completed_at = self._completed_at or _utc_now_iso()
                    self._message = "Google sign-in was cancelled."
                return
            invalidate_gmail_auth_cache(email)
            ok = rc == 0
            detail = ""
            if ok:
                probe_ok, probe_detail, _expired = probe_gmail_account_auth(gog_path, email)
                cache_key = (str(gog_path.expanduser().resolve()).lower(), email.lower())
                _store_auth_probe_result(
                    cache_key,
                    ok=probe_ok,
                    detail=probe_detail,
                    expired=not probe_ok and is_gmail_auth_expired_error(probe_detail),
                )
                ok = probe_ok
                detail = probe_detail if probe_ok else f"OAuth finished, but verification failed: {probe_detail}"
            else:
                raw_err = (stderr or stdout or "Google OAuth reconnect was cancelled or failed.").strip()
                detail = raw_err[:300]
            with self._lock:
                self._process = None
                self._status = "succeeded" if ok else "failed"
                self._completed_at = _utc_now_iso()
                self._message = detail

        watcher = threading.Thread(
            target=_watch,
            name=f"legalpdf-gmail-reconnect-{email}",
            daemon=True,
        )
        watcher.start()
        return {
            "ok": True,
            "started": True,
            "already_running": False,
            **self.snapshot(),
        }


_DEFAULT_RECONNECT_MANAGER = GmailReconnectManager()


def default_gmail_reconnect_manager() -> GmailReconnectManager:
    return _DEFAULT_RECONNECT_MANAGER


def assess_gmail_draft_prereqs(
    *,
    configured_gog_path: str = "",
    configured_account_email: str = "",
    check_live_auth: bool = False,
    allow_background_probe: bool = True,
    force_refresh: bool = False,
) -> GmailPrereqStatus:
    if not _is_windows():
        return GmailPrereqStatus(
            ready=False,
            message="Windows-only feature. Gmail draft integration is unavailable in this environment.",
            auth_state="unconfigured",
        )
    gog_path = resolve_gog_path(configured_gog_path=configured_gog_path)
    if gog_path is None:
        return GmailPrereqStatus(
            ready=False,
            message=(
                "Windows gog.exe not found. Install gog on Windows or set the Gmail gog path in Settings."
            ),
            auth_state="unconfigured",
        )
    clients_result = _run_gog_json(gog_path, ["auth", "credentials", "list", "--json", "--no-input"])
    if clients_result is None:
        return GmailPrereqStatus(
            ready=False,
            message=(
                "Unable to read gog OAuth credentials. Configure Google OAuth first with "
                "`gog auth credentials set <client_secret.json>`."
            ),
            gog_path=gog_path,
            auth_state="unconfigured",
        )
    clients = clients_result.get("clients", [])
    if not isinstance(clients, list) or not clients:
        return GmailPrereqStatus(
            ready=False,
            message=(
                "No Google OAuth client credentials are configured for gog. Run "
                "`gog auth credentials set <client_secret.json>` first."
            ),
            gog_path=gog_path,
            auth_state="unconfigured",
        )
    accounts_result = _run_gog_json(gog_path, ["auth", "list", "--json", "--no-input"])
    if accounts_result is None:
        return GmailPrereqStatus(
            ready=False,
            message=(
                "Unable to read gog authenticated accounts. Run "
                "`gog auth add <your@gmail.com> --services gmail` first."
            ),
            gog_path=gog_path,
            auth_state="unconfigured",
        )
    accounts = _extract_gmail_accounts(accounts_result)
    if not accounts:
        return GmailPrereqStatus(
            ready=False,
            message=(
                "No Gmail account is authenticated in gog. Use Reconnect Gmail or run "
                "`gog auth add <your@gmail.com> --services gmail` first."
            ),
            gog_path=gog_path,
            auth_state="unconfigured",
            reconnect_recommended=True,
        )
    configured_email = configured_account_email.strip()
    target_email = ""
    if configured_email:
        if configured_email not in accounts:
            return GmailPrereqStatus(
                ready=False,
                message=(
                    f"The configured Gmail account '{configured_email}' is not available in gog. "
                    "Use Settings to pick an authenticated Gmail account."
                ),
                gog_path=gog_path,
                accounts=tuple(accounts),
                auth_state="unconfigured",
                reconnect_recommended=True,
            )
        target_email = configured_email
    elif len(accounts) == 1:
        target_email = accounts[0]
    else:
        return GmailPrereqStatus(
            ready=False,
            message=(
                "Multiple Gmail accounts are authenticated in gog. Set the Gmail account in Settings "
                "before creating drafts."
            ),
            gog_path=gog_path,
            accounts=tuple(accounts),
            auth_state="unconfigured",
        )

    if not check_live_auth:
        return GmailPrereqStatus(
            ready=True,
            message=f"Gmail draft prerequisites are ready for {target_email}.",
            gog_path=gog_path,
            account_email=target_email,
            accounts=tuple(accounts),
            auth_state="unknown",
        )

    cache_key = (str(gog_path.expanduser().resolve()).lower(), target_email.lower())
    entry: dict[str, Any] | None = None
    now = time.monotonic()
    if not force_refresh:
        with _GMAIL_AUTH_LOCK:
            cached = _GMAIL_AUTH_CACHE.get(cache_key)
            if isinstance(cached, dict) and float(cached.get("expires_at", 0.0)) > now:
                entry = dict(cached)

    if entry is None:
        if allow_background_probe:
            _start_background_auth_probe(gog_path, target_email)
            return GmailPrereqStatus(
                ready=False,
                message=f"Checking Gmail authentication for {target_email}...",
                gog_path=gog_path,
                account_email=target_email,
                accounts=tuple(accounts),
                auth_state="checking",
                reconnect_recommended=False,
            )
        ok, detail, expired = probe_gmail_account_auth(gog_path, target_email)
        entry = _store_auth_probe_result(cache_key, ok=ok, detail=detail, expired=expired)

    checked_at = str(entry.get("checked_at", "") or "")
    if bool(entry.get("ok")):
        return GmailPrereqStatus(
            ready=True,
            message=f"Gmail authentication verified for {target_email}.",
            gog_path=gog_path,
            account_email=target_email,
            accounts=tuple(accounts),
            auth_state="verified",
            reconnect_recommended=False,
            auth_checked_at=checked_at,
        )
    if bool(entry.get("expired")):
        return GmailPrereqStatus(
            ready=False,
            message=(
                f"Gmail access for {target_email} has expired or was revoked. "
                "Click Reconnect Gmail to sign in again with read and draft-only access."
            ),
            gog_path=gog_path,
            account_email=target_email,
            accounts=tuple(accounts),
            auth_state="expired",
            reconnect_recommended=True,
            auth_checked_at=checked_at,
        )
    return GmailPrereqStatus(
        ready=False,
        message=str(entry.get("detail") or f"Gmail authentication check failed for {target_email}."),
        gog_path=gog_path,
        account_email=target_email,
        accounts=tuple(accounts),
        auth_state="error",
        reconnect_recommended=False,
        auth_checked_at=checked_at,
    )


def create_gmail_draft_via_gog(request: GmailDraftRequest) -> GmailDraftResult:
    body_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix="legalpdf_gmail_body_",
            suffix=".txt",
            delete=False,
        ) as handle:
            handle.write(request.body)
            body_path = Path(handle.name)
        cmd = [
            str(request.gog_path),
            "gmail",
            "drafts",
            "create",
            "--json",
            "--no-input",
            "--account",
            request.account_email,
            "--to",
            request.to_email,
            "--subject",
            request.subject,
            "--body-file",
            str(body_path),
        ]
        if request.reply_to_message_id:
            cmd.extend(["--reply-to-message-id", request.reply_to_message_id])
        for attachment in request.attachments:
            cmd.extend(["--attach", str(attachment)])
        validate_gog_command_args(cmd[1:])
        completed = _run_capture(cmd)
        payload: dict[str, Any] | None = None
        stdout = completed.stdout.strip()
        if stdout:
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = None
        if completed.returncode != 0:
            stderr = completed.stderr.strip()
            message = stderr or stdout or "Failed to create Gmail draft via gog."
            if is_gmail_auth_expired_error(message):
                invalidate_gmail_auth_cache(request.account_email)
            return GmailDraftResult(
                ok=False,
                message=message,
                stdout=stdout,
                stderr=stderr,
                payload=payload,
            )
        return GmailDraftResult(
            ok=True,
            message="Gmail draft created successfully.",
            stdout=stdout,
            stderr=completed.stderr.strip(),
            payload=payload,
        )
    finally:
        if body_path is not None:
            try:
                body_path.unlink(missing_ok=True)
            except OSError:
                pass


def resolve_gog_path(*, configured_gog_path: str = "") -> Path | None:
    configured = configured_gog_path.strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()
    candidate = _known_windows_gog_path()
    if candidate is not None:
        return candidate
    candidate = _gog_from_where()
    if candidate is not None:
        return candidate
    return None


def _extract_gmail_accounts(payload: dict[str, Any]) -> list[str]:
    raw_accounts = payload.get("accounts", [])
    if not isinstance(raw_accounts, list):
        return []
    accounts: list[str] = []
    for item in raw_accounts:
        if not isinstance(item, dict):
            continue
        email = str(item.get("email", "") or "").strip()
        services = item.get("services", [])
        if not email or not isinstance(services, list):
            continue
        if any(str(service).strip().lower() == "gmail" for service in services):
            accounts.append(email)
    return accounts


def _resolve_honorarios_pdf_attachment(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.suffix.casefold() != ".pdf":
        raise ValueError(f"Honorários PDF must be a .pdf file: {resolved}")
    if not resolved.exists():
        raise ValueError(f"Honorários PDF not found: {resolved}")
    return resolved


def _require_distinct_attachment_paths(paths: Sequence[Path]) -> None:
    duplicates: list[Path] = []
    seen: set[Path] = set()
    for candidate in paths:
        if candidate in seen and candidate not in duplicates:
            duplicates.append(candidate)
            continue
        seen.add(candidate)
    if duplicates:
        raise ValueError(
            "Duplicate Gmail draft attachment paths are not allowed:\n"
            + "\n".join(str(path) for path in duplicates)
        )


def _docx_contains_honorarios_signature(path: Path) -> bool:
    text = _read_docx_visible_text(path).casefold()
    matches = [marker for marker in _HONORARIOS_SIGNATURE_MARKERS if marker.casefold() in text]
    return (
        _HONORARIOS_SIGNATURE_MARKERS[0].casefold() in text
        or len(matches) >= 2
    )


def _read_docx_visible_text(path: Path) -> str:
    resolved = path.expanduser().resolve()
    try:
        with ZipFile(resolved, "r") as archive:
            raw_xml = archive.read("word/document.xml")
    except FileNotFoundError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Failed to inspect DOCX text for Gmail draft attachment: {resolved}") from exc
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise ValueError(f"Failed to parse DOCX text for Gmail draft attachment: {resolved}") from exc
    parts = [
        node.text.strip()
        for node in root.findall(".//w:t", _DOCX_NS)
        if isinstance(node.text, str) and node.text.strip()
    ]
    return " ".join(parts)


def _is_windows() -> bool:
    return os.name == "nt"


def _known_windows_gog_path() -> Path | None:
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_appdata:
        return None
    package_root = Path(local_appdata) / "Microsoft" / "WinGet" / "Packages"
    if not package_root.exists():
        return None
    candidates = sorted(package_root.glob(WINDOWS_GOG_WINGET_GLOB))
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()
    return None


def _gog_from_where() -> Path | None:
    found = shutil.which("gog")
    if found:
        candidate = Path(found)
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()
    if not _is_windows():
        return None
    try:
        completed = _run_capture(["where", "gog"])
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    for line in completed.stdout.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        candidate = Path(cleaned)
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()
    return None


def _run_gog_json(gog_path: Path, args: list[str]) -> dict[str, Any] | None:
    validate_gog_command_args(args)
    completed = _run_capture([str(gog_path), *args])
    if completed.returncode != 0:
        return None
    stdout = completed.stdout.strip()
    if not stdout:
        return None
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _run_capture_with_timeout(cmd: Sequence[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    if cmd and Path(str(cmd[0])).name.lower() in {"gog", "gog.exe"}:
        validate_gog_command_args(cmd[1:])
    return subprocess.run(
        list(cmd),
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )


def _run_capture(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return _run_capture_with_timeout(cmd, timeout=None)
