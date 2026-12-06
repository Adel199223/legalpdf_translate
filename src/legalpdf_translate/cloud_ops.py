"""Portable cloud operations, separated AES-256-GCM state persistence, and Windows reconciliation."""

from __future__ import annotations

import argparse
import base64
import binascii
from collections import Counter
import concurrent.futures
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from email.header import decode_header, make_header
from email.utils import getaddresses, parsedate_to_datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable, Mapping
import xml.etree.ElementTree as ET
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from .checkpoint import parse_effort, parse_effort_policy, parse_image_mode, parse_ocr_engine_policy, parse_ocr_mode
from .config import (
    DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
    DEFAULT_TRANSLATION_PROVIDER,
    GEMINI_MODEL,
    normalize_gemini_semantic_review_policy,
)
from .gemini_structural_semantic_review import load_quality_review_acknowledgement
from .honorarios_mount import _ensure_honorarios_importable, resolve_honorarios_repo_root
from .joblog_db import JOB_RUN_COLUMNS, insert_job_run, open_job_log
from .ocr_defaults import default_ocr_api_env_name
from .ocr_engine import normalize_ocr_api_provider
from .provider_client import normalize_translation_provider, resolve_provider_translation_model
from .types import OcrApiProvider, RunConfig, TargetLang
from .user_settings import load_gui_settings, settings_path
from .workflow import TranslationWorkflow

SNAPSHOT_MAGIC = b"LPDFCLD1"
OP_MAGIC = b"LPDFOP01"
PENDING_MAGIC = b"LPDFPN01"
RESOLVED_MAGIC = b"LPDFRS01"
LOCK_MAGIC = b"LPDFLK01"
UNLOCK_MAGIC = b"LPDFUL01"
KEY_MODE_RAW = b"\x01"
KEY_MODE_PASSPHRASE = b"\x02"
PBKDF2_ITERATIONS = 600_000
DEFAULT_SESSION_LOCK_TTL_SECONDS = 1800
DEFAULT_MAX_SNAPSHOT_AGE_DAYS = 14
CLOUD_DRIVE_ROOT_FOLDER = "LegalPDF-Cloud-Ops"
CLOUD_DRIVE_SUBFOLDERS = ("snapshot", "ops", "pending", "locks", "deliverables", "inbox")
_DOCX_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_SYNTHETIC_CASE_RE = re.compile(r"(?:SYNTH|TSTXX|SMOKE)\b", re.IGNORECASE)
_DRIVE_FOLDER_CACHE_FILENAME = ".drive_folder_cache.json"
_DRIVE_SYNC_STATE_FILENAME = ".drive_sync_state.json"
_SESSION_LOCK_STATE_FILENAME = "session_lock.json"
_CLOUD_DRAFT_INDEX_FILENAME = "cloud_draft_index.json"
_TRUSTED_INSTITUTIONAL_DOMAINS = frozenset(
    {"tribunais.org.pt", "gnr.pt", "psp.pt", "pj.pt", "mp.pt", "justica.gov.pt", "mj.gov.pt"}
)
_NOREPLY_EMAIL_PREFIXES = ("noreply@", "no-reply@", "donotreply@", "do-not-reply@", "nao-responder@", "nao_responder@")
_FORWARDED_SUBJECT_RE = re.compile(r"^\s*(?:fwd|fw|enc|reenc)\s*:", re.IGNORECASE)
_MIME_TO_SUFFIX: dict[str, str] = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/tiff": ".tif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}
_GMAIL_ALLOWED_READONLY = frozenset(
    {
        "search",
        "read",
        "get",
        "threads",
        "get-thread",
        "drafts",
        "get-draft",
        "download-attachment",
        "labels",
    }
)
_GMAIL_TRANSLATABLE_SUFFIXES = frozenset({".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_GMAIL_DRAFTS_URL = "https://mail.google.com/mail/u/0/#drafts"

_FORBIDDEN_KEY_PATH_TOKENS = (
    "legalpdf-recovery-key",
    "legalpdf-backups",
    "legalpdf-encrypted-backups",
)
_FORBIDDEN_KEY_FILENAMES = frozenset(
    {
        "master_recovery_key.json",
        "master_key.dpapi",
        "recovery_sheet.txt",
    }
)
_SECRET_KEY_RE = re.compile(
    r"(?:secret|token|oauth|credential|api[_-]?key|password|private[_-]?key|bridge_token)",
    re.IGNORECASE,
)

TRANSLATE_SETTINGS_ALLOWLIST: tuple[str, ...] = (
    "settings_schema_version",
    "profiles",
    "primary_profile_id",
    "translation_provider",
    "translation_model",
    "helper_thinking_level",
    "gemini_decisions_advisory_enabled",
    "gemini_semantic_review_policy",
    "default_lang",
    "last_lang",
    "default_effort",
    "effort",
    "default_effort_policy",
    "effort_policy",
    "adaptive_effort_enabled",
    "adaptive_effort_xhigh_only_when_image_or_validator_fail",
    "allow_xhigh_escalation",
    "default_images_mode",
    "image_mode",
    "default_workers",
    "workers",
    "default_resume",
    "resume",
    "default_keep_intermediates",
    "keep_intermediates",
    "default_page_breaks",
    "page_breaks",
    "personal_glossaries_by_lang",
    "glossaries_by_lang",
    "enabled_glossary_tiers_by_target_lang",
    "glossary_seed_version",
    "glossary_seed_preset_version",
    "prompt_addendum_by_lang",
    "ocr_mode_default",
    "ocr_mode",
    "ocr_engine_default",
    "ocr_engine",
    "ocr_api_provider_default",
    "ocr_api_provider",
    "ocr_api_base_url",
    "ocr_api_model",
    "ocr_api_key_env_name",
    "min_chars_to_accept_ocr",
    "perf_max_transport_retries",
    "perf_backoff_cap_seconds",
    "perf_timeout_text_seconds",
    "perf_timeout_image_seconds",
    "vocab_case_entities",
    "vocab_service_entities",
    "vocab_cities",
    "vocab_job_types",
    "vocab_court_emails",
    "vocab_entities",
    "court_emails_by_city",
    "default_rate_per_word",
    "non_court_service_entities",
    "service_equals_case_by_default",
)

HONORARIOS_SNAPSHOT_FILES: tuple[str, ...] = (
    "config/profile.json",
    "config/profiles.local.json",
    "config/email.json",
    "config/photo-defaults.local.json",
    "data/court-emails.json",
    "data/known-destinations.json",
    "data/service-profiles.json",
    "data/precedents.json",
    "data/duplicate-index.json",
    "data/gmail-draft-log.json",
    "data/paper-submissions.local.json",
    "data/request-exclusions.local.json",
)


class CloudOpsError(RuntimeError):
    """Raised on cloud operational, encryption, safety-gate, or reconciliation errors."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _atomic_write_json(path: Path, payload: Any) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, encoded)


def _chmod_owner_only(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o700 if path.is_dir() else 0o600)
    except OSError:
        pass


@contextmanager
def _reconcile_file_lock(lock_path: Path):
    """Cross-process OS file lock protecting return reconciliation on local state."""
    resolved = lock_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    with resolved.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            handle.write(b"0")
            handle.flush()
            deadline = time.monotonic() + 30.0
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise CloudOpsError(
                            f"Timed out waiting for local return reconciliation lock ({resolved.name})."
                        )
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def validate_key_file_path(key_file: Path) -> Path:
    """Reject disaster-recovery key locations so cloud ops keys remain strictly separated."""
    resolved = key_file.expanduser().resolve(strict=False)
    lowered_name = resolved.name.lower()
    if lowered_name in _FORBIDDEN_KEY_FILENAMES or lowered_name.endswith(".dpapi"):
        raise CloudOpsError(
            f"Refusing disaster-recovery key file {resolved.name}. Use a dedicated LEGALPDF_CLOUD_OPS_KEY instead."
        )
    parts_lower = [part.lower() for part in resolved.parts]
    for token in _FORBIDDEN_KEY_PATH_TOKENS:
        if any(token in part for part in parts_lower):
            raise CloudOpsError(
                f"Refusing key path inside protected backup/recovery directory ({token})."
            )
    return resolved


def generate_trip_key() -> str:
    """Generate a fresh 256-bit base64-encoded cloud operations key."""
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def resolve_cloud_key_material(*, key_env: str = "LEGALPDF_CLOUD_OPS_KEY", key_file: Path | None = None) -> str:
    """Resolve dedicated trip key string from file or environment variable."""
    if key_file is not None:
        safe_path = validate_key_file_path(key_file)
        if not safe_path.is_file():
            raise CloudOpsError(f"Cloud ops key file does not exist: {safe_path}")
        raw = safe_path.read_text(encoding="utf-8").strip()
        if not raw:
            raise CloudOpsError(f"Cloud ops key file is empty: {safe_path}")
        return raw
    env_name = str(key_env or "LEGALPDF_CLOUD_OPS_KEY").strip() or "LEGALPDF_CLOUD_OPS_KEY"
    raw = str(os.environ.get(env_name) or "").strip()
    if not raw:
        raise CloudOpsError(f"Cloud ops encryption key is missing. Set {env_name} or pass --key-file.")
    return raw


def _try_decode_raw_aes_key(material: str) -> bytes | None:
    cleaned = material.strip()
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError):
        return None
    return decoded if len(decoded) == 32 else None


def _derive_key_from_passphrase(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_blob(plaintext: bytes, *, magic: bytes, key_material: str) -> bytes:
    """Encrypt bytes with AES-256-GCM and explicit versioned header AAD."""
    raw_key = _try_decode_raw_aes_key(key_material)
    if raw_key is not None:
        mode = KEY_MODE_RAW
        salt = secrets.token_bytes(16)
        aes_key = raw_key
    else:
        mode = KEY_MODE_PASSPHRASE
        salt = secrets.token_bytes(16)
        aes_key = _derive_key_from_passphrase(key_material, salt)
    nonce = secrets.token_bytes(12)
    aad = magic + mode + salt
    ciphertext = AESGCM(aes_key).encrypt(nonce, plaintext, aad)
    return aad + nonce + ciphertext


def decrypt_blob(blob: bytes, *, expected_magic: bytes) -> tuple[bytes, bytes, bytes, bytes, bytes]:
    """Split and validate header fields of an AES-256-GCM envelope."""
    header_len = len(expected_magic) + 1 + 16 + 12
    if len(blob) <= header_len:
        raise CloudOpsError("Encrypted cloud payload is truncated or invalid.")
    magic = blob[: len(expected_magic)]
    if magic != expected_magic:
        raise CloudOpsError("Unexpected encrypted cloud payload header.")
    mode = blob[len(expected_magic) : len(expected_magic) + 1]
    salt_start = len(expected_magic) + 1
    salt = blob[salt_start : salt_start + 16]
    nonce = blob[salt_start + 16 : header_len]
    ciphertext = blob[header_len:]
    aad = magic + mode + salt
    return mode, salt, nonce, ciphertext, aad  # type: ignore[return-value]


def decrypt_with_key(blob: bytes, *, expected_magic: bytes, key_material: str) -> bytes:
    """Decrypt and verify integrity of an encrypted cloud snapshot or op record."""
    mode, salt, nonce, ciphertext, aad = decrypt_blob(blob, expected_magic=expected_magic)
    if mode == KEY_MODE_RAW:
        aes_key = _try_decode_raw_aes_key(key_material)
        if aes_key is None:
            raise CloudOpsError("Payload requires a raw 32-byte base64 key.")
    elif mode == KEY_MODE_PASSPHRASE:
        aes_key = _derive_key_from_passphrase(key_material, salt)
    else:
        raise CloudOpsError("Unsupported cloud encryption key mode.")
    try:
        return AESGCM(aes_key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise CloudOpsError("Cloud payload decryption failed: wrong key or corrupted ciphertext.") from exc


def sanitize_translate_settings(raw_settings: Mapping[str, Any]) -> dict[str, Any]:
    """Filter Translate settings.json to non-secret, path-free operational preferences."""
    clean: dict[str, Any] = {}
    for key in TRANSLATE_SETTINGS_ALLOWLIST:
        if key not in raw_settings:
            continue
        if _SECRET_KEY_RE.search(key):
            continue
        value = raw_settings[key]
        if key == "profiles" and isinstance(value, list):
            clean[key] = value
        else:
            clean[key] = value
    return clean


def _synthetic_snapshot_files() -> tuple[dict[str, bytes], dict[str, Any]]:
    translate_settings = {
        "settings_schema_version": 11,
        "translation_provider": DEFAULT_TRANSLATION_PROVIDER,
        "translation_model": GEMINI_MODEL,
        "helper_thinking_level": "high",
        "gemini_decisions_advisory_enabled": False,
        "gemini_semantic_review_policy": DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
        "default_lang": "AR",
        "last_lang": "AR",
        "default_effort": "high",
        "effort": "high",
        "default_effort_policy": "adaptive",
        "effort_policy": "adaptive",
        "allow_xhigh_escalation": True,
        "default_images_mode": "auto",
        "image_mode": "auto",
        "default_workers": 2,
        "workers": 2,
        "default_resume": True,
        "default_keep_intermediates": True,
        "default_page_breaks": True,
        "ocr_mode": "auto",
        "ocr_mode_default": "auto",
        "ocr_engine": "local_then_api",
        "ocr_engine_default": "local_then_api",
        "ocr_api_provider": "gemini",
        "ocr_api_provider_default": "gemini",
        "personal_glossaries_by_lang": {
            "AR": [{"source": "Ministério Público", "target": "النيابة العامة", "match_type": "exact", "tier": 1}],
            "EN": [],
            "FR": [],
        },
        "enabled_glossary_tiers_by_target_lang": {"AR": [1, 2], "EN": [1, 2], "FR": [1, 2]},
        "prompt_addendum_by_lang": {"AR": "", "EN": "", "FR": ""},
    }
    files: dict[str, bytes] = {
        "translate/settings.json": (json.dumps(translate_settings, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "translate/lemma_cache.json": b"{}\n",
    }
    from honorarios_app.runtime import (
        synthetic_court_emails,
        synthetic_email_config,
        synthetic_known_destinations,
        synthetic_personal_profiles,
        synthetic_profile,
        synthetic_service_profiles,
    )

    honorarios_json_map = {
        "honorarios/config/profile.json": synthetic_profile(),
        "honorarios/config/profiles.local.json": synthetic_personal_profiles(),
        "honorarios/config/email.json": synthetic_email_config(),
        "honorarios/data/court-emails.json": synthetic_court_emails(),
        "honorarios/data/known-destinations.json": synthetic_known_destinations(),
        "honorarios/data/service-profiles.json": synthetic_service_profiles(),
        "honorarios/data/duplicate-index.json": [],
        "honorarios/data/gmail-draft-log.json": [],
    }
    for rel, obj in honorarios_json_map.items():
        files[rel] = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    summary = {
        "synthetic_test": True,
        "translate_settings_keys": len(translate_settings),
        "duplicate_index_count": 0,
        "draft_log_count": 0,
    }
    return files, summary


def export_snapshot(
    *,
    output_path: Path,
    key_material: str,
    translate_appdata_dir: Path | None = None,
    honorarios_root: Path | None = None,
    synthetic_test: bool = False,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Export a minimal, secret-free, AES-256-GCM encrypted operational snapshot."""
    snapshot_created_at = str(created_at or "").strip() or _utc_now_iso()
    if synthetic_test:
        ok, _, reason = _ensure_honorarios_importable(honorarios_root)
        if not ok:
            raise CloudOpsError(f"Honorários repository is required for snapshot export ({reason}).")
        files, summary = _synthetic_snapshot_files()
    else:
        appdata = (translate_appdata_dir or settings_path().parent).expanduser().resolve()
        settings_file = appdata / "settings.json"
        if not settings_file.is_file():
            raise CloudOpsError(f"Translate settings.json not found at {settings_file}")
        raw_settings = json.loads(settings_file.read_text(encoding="utf-8"))
        if not isinstance(raw_settings, dict):
            raise CloudOpsError("Translate settings.json must be a JSON object.")
        sanitized_settings = sanitize_translate_settings(raw_settings)
        files = {
            "translate/settings.json": (
                json.dumps(sanitized_settings, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
        }
        lemma_file = appdata / "lemma_cache.json"
        if lemma_file.is_file():
            files["translate/lemma_cache.json"] = lemma_file.read_bytes()

        resolved_h = resolve_honorarios_repo_root(honorarios_root)
        if resolved_h is None:
            raise CloudOpsError("Honorários repository root could not be resolved.")
        dup_count = 0
        log_count = 0
        for rel in HONORARIOS_SNAPSHOT_FILES:
            candidate = resolved_h / rel
            if not candidate.is_file():
                continue
            raw_bytes = candidate.read_bytes()
            files[f"honorarios/{rel}"] = raw_bytes
            if rel == "data/duplicate-index.json":
                parsed = json.loads(raw_bytes.decode("utf-8"))
                dup_count = len(parsed) if isinstance(parsed, list) else 0
            elif rel == "data/gmail-draft-log.json":
                parsed = json.loads(raw_bytes.decode("utf-8"))
                log_count = len(parsed) if isinstance(parsed, list) else 0
        summary = {
            "synthetic_test": False,
            "translate_settings_keys": len(sanitized_settings),
            "duplicate_index_count": dup_count,
            "draft_log_count": log_count,
        }

    files["meta/snapshot_meta.json"] = (
        json.dumps(
            {
                "schema_version": 1,
                "created_at": snapshot_created_at,
                "synthetic_test": bool(synthetic_test),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
        for rel_name in sorted(files):
            payload = files[rel_name]
            info = tarfile.TarInfo(name=rel_name)
            info.size = len(payload)
            info.mode = 0o600
            info.mtime = 0
            tar.addfile(info, io.BytesIO(payload))
    encrypted = encrypt_blob(tar_buf.getvalue(), magic=SNAPSHOT_MAGIC, key_material=key_material)
    out_resolved = output_path.expanduser().resolve()
    _atomic_write_bytes(out_resolved, encrypted)
    _chmod_owner_only(out_resolved)

    manifest_path = out_resolved.with_suffix(".manifest.json")
    manifest = {
        "schema_version": 1,
        "created_at": snapshot_created_at,
        "snapshot_file": out_resolved.name,
        "snapshot_sha256": _sha256_bytes(encrypted),
        "encrypted_bytes": len(encrypted),
        "file_count": len(files),
        **summary,
    }
    _atomic_write_json(manifest_path, manifest)
    return {
        "status": "exported",
        "snapshot_path": str(out_resolved),
        "manifest_path": str(manifest_path),
        **manifest,
    }


def _safe_extract_tar(tar_bytes: bytes, dest_map: Mapping[str, Path]) -> int:
    count = 0
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            rel = member.name.lstrip("/")
            if ".." in Path(rel).parts or member.issym() or member.islnk():
                raise CloudOpsError(f"Unsafe member path in encrypted snapshot: {member.name}")
            if rel.startswith("translate/"):
                sub = rel[len("translate/") :]
                base = dest_map["translate"]
            elif rel.startswith("honorarios/"):
                sub = rel[len("honorarios/") :]
                base = dest_map["honorarios"]
            elif rel.startswith("meta/") and "meta" in dest_map:
                sub = rel[len("meta/") :]
                base = dest_map["meta"]
            else:
                raise CloudOpsError(f"Unexpected snapshot namespace: {member.name}")
            target = (base / sub).resolve()
            if not target.is_relative_to(base.resolve()):
                raise CloudOpsError(f"Snapshot path escapes runtime root: {member.name}")
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            _atomic_write_bytes(target, extracted.read())
            _chmod_owner_only(target)
            count += 1
    return count


def _is_synthetic_case_number(value: str) -> bool:
    return bool(_SYNTHETIC_CASE_RE.search(str(value or "").strip()))


def _op_is_synthetic(payload: Mapping[str, Any]) -> bool:
    if payload.get("synthetic_test") is True:
        return True
    module = str(payload.get("module") or "").strip().lower()
    if module == "translate":
        for key in ("source_filename", "output_docx_filename"):
            if str(payload.get(key) or "").strip().lower().startswith("synthetic_"):
                return True
        row = payload.get("reconciled_job_row")
        if isinstance(row, Mapping) and _is_synthetic_case_number(str(row.get("case_number") or "")):
            return True
    elif module == "honorarios":
        for collection_key in ("duplicate_index_entries", "draft_log_entries"):
            for entry in payload.get(collection_key) or []:
                if isinstance(entry, Mapping) and _is_synthetic_case_number(str(entry.get("case_number") or "")):
                    return True
    return False


def _runtime_is_synthetic(runtime_dir: Path) -> bool:
    state_file = runtime_dir.expanduser().resolve() / "hydration_state.json"
    if not state_file.is_file():
        return False
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        return bool(isinstance(state, dict) and state.get("synthetic_test") is True)
    except (OSError, json.JSONDecodeError):
        return False


def _canonical_op_digest(payload: Mapping[str, Any]) -> str:
    return _sha256_bytes(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _op_created_at_utc(payload: Mapping[str, Any]) -> datetime:
    raw = str(payload.get("created_at") or "").strip()
    if raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.min.replace(tzinfo=UTC)


def _load_op_records(ops_dir: Path, *, key_material: str) -> list[tuple[Path, dict[str, Any]]]:
    if not ops_dir.is_dir():
        return []
    records: list[tuple[Path, dict[str, Any]]] = []
    seen_digests: dict[str, str] = {}
    for path in sorted(ops_dir.glob("op_*.lpdfop")):
        plaintext = decrypt_with_key(path.read_bytes(), expected_magic=OP_MAGIC, key_material=key_material)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CloudOpsError(f"Corrupted cloud operation payload in {path.name}") from exc
        if not isinstance(payload, dict) or not payload.get("operation_id") or payload.get("module") not in {"translate", "honorarios"}:
            raise CloudOpsError(f"Invalid cloud operation schema in {path.name}")
        op_id = str(payload["operation_id"])
        digest = _canonical_op_digest(payload)
        if op_id in seen_digests:
            if seen_digests[op_id] == digest:
                continue
            raise CloudOpsError(f"Conflicting duplicate cloud operation ID '{op_id}' in {path.name}")
        seen_digests[op_id] = digest
        records.append((path, payload))
    records.sort(key=lambda item: (_op_created_at_utc(item[1]), item[0].name))
    return records


def _write_encrypted_json_record(directory: Path, filename: str, payload: Mapping[str, Any], *, magic: bytes, key_material: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    _chmod_owner_only(directory)
    target = directory / filename
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    encrypted = encrypt_blob(encoded, magic=magic, key_material=key_material)
    _atomic_write_bytes(target, encrypted)
    _chmod_owner_only(target)
    return target


def _load_encrypted_json_records(directory: Path | None, pattern: str, *, magic: bytes, key_material: str) -> list[tuple[Path, dict[str, Any]]]:
    if directory is None or not directory.is_dir():
        return []
    items: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(directory.glob(pattern)):
        plaintext = decrypt_with_key(path.read_bytes(), expected_magic=magic, key_material=key_material)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CloudOpsError(f"Corrupted encrypted record in {path.name}") from exc
        if not isinstance(payload, dict):
            raise CloudOpsError(f"Invalid encrypted record schema in {path.name}")
        items.append((path, payload))
    return items


def inspect_active_locks(
    locks_dir: Path | None,
    *,
    key_material: str,
    current_session_id: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Inspect immutable encrypted session locks and filter expired or unlocked entries."""
    now_dt = now or datetime.now(UTC)
    unlocked_ids = {
        str(item.get("lock_id") or "")
        for _, item in _load_encrypted_json_records(locks_dir, "unlock_*.lpdfunlk", magic=UNLOCK_MAGIC, key_material=key_material)
        if item.get("lock_id")
    }
    active: list[dict[str, Any]] = []
    for path, lock in _load_encrypted_json_records(locks_dir, "lock_*.lpdflock", magic=LOCK_MAGIC, key_material=key_material):
        lock_id = str(lock.get("lock_id") or "")
        session_id = str(lock.get("session_id") or "")
        if not lock_id or not session_id or lock_id in unlocked_ids:
            continue
        expires_raw = str(lock.get("expires_at") or "").strip()
        if expires_raw:
            try:
                expires_dt = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
                if expires_dt.tzinfo is None:
                    expires_dt = expires_dt.replace(tzinfo=UTC)
                if now_dt > expires_dt:
                    continue
            except ValueError as exc:
                raise CloudOpsError(f"Corrupted lock timestamp in {path.name}") from exc
        if current_session_id and session_id == current_session_id:
            continue
        active.append({**lock, "lock_path": str(path)})
    return active


def _session_lock_state_path(runtime_dir: Path) -> Path:
    return runtime_dir.expanduser().resolve() / _SESSION_LOCK_STATE_FILENAME


def _load_session_lock_state(runtime_dir: Path | None) -> dict[str, Any]:
    if runtime_dir is None:
        return {}
    path = _session_lock_state_path(runtime_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_session_lock_state(runtime_dir: Path | None, payload: Mapping[str, Any]) -> None:
    if runtime_dir is None:
        return
    path = _session_lock_state_path(runtime_dir)
    _atomic_write_json(path, dict(payload))
    _chmod_owner_only(path)


def _clear_session_lock_state(runtime_dir: Path | None) -> None:
    if runtime_dir is None:
        return
    _session_lock_state_path(runtime_dir).unlink(missing_ok=True)


def _resolve_session_identity(
    session_id: str | None = None,
    *,
    runtime_dir: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    state = _load_session_lock_state(runtime_dir)
    explicit = str(session_id or "").strip()
    if explicit:
        return explicit, state
    saved = str(state.get("session_id") or "").strip()
    return saved, state


def acquire_session_lock(
    locks_dir: Path,
    *,
    key_material: str,
    session_id: str | None = None,
    ttl_seconds: int = DEFAULT_SESSION_LOCK_TTL_SECONDS,
    force_break_stale_lock: bool = False,
    runtime_dir: Path | None = None,
) -> dict[str, Any]:
    """Acquire a best-effort append-only encrypted single-active-session lock."""
    resolved = locks_dir.expanduser().resolve()
    recovered_sid, prev_state = _resolve_session_identity(session_id, runtime_dir=runtime_dir)
    sid = recovered_sid or f"sess-{_utc_stamp()}-{secrets.token_hex(3)}"
    active = inspect_active_locks(resolved, key_material=key_material, current_session_id=sid)
    if active and not force_break_stale_lock:
        owners = ", ".join(str(item.get("session_id") or "unknown") for item in active)
        raise CloudOpsError(
            f"Another active LegalPDF Cloud Operations session lock exists ({owners}). "
            "Wait for it to finish/release or pass --force-break-stale-lock after verifying no remote task is running."
        )
    now_dt = datetime.now(UTC)
    expires_dt = datetime.fromtimestamp(now_dt.timestamp() + max(60, int(ttl_seconds)), tz=UTC)
    lock_id = f"lock-{now_dt.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
    owner_token = (
        str(prev_state.get("owner_token") or "").strip()
        if prev_state.get("session_id") == sid and str(prev_state.get("owner_token") or "").strip()
        else secrets.token_hex(16)
    )
    payload = {
        "schema_version": 2,
        "lock_id": lock_id,
        "session_id": sid,
        "owner_token": owner_token,
        "guarantee_level": "best_effort_cooperative_drive_lock",
        "acquired_at": now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "expires_at": expires_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "forced_override_of": [str(item.get("lock_id") or "") for item in active] if active else [],
    }
    lock_path = _write_encrypted_json_record(
        resolved,
        f"lock_{now_dt.strftime('%Y%m%dT%H%M%S_%fZ')}_{sid}.lpdflock",
        payload,
        magic=LOCK_MAGIC,
        key_material=key_material,
    )
    _save_session_lock_state(runtime_dir, payload)
    return {"status": "locked", **payload, "lock_path": str(lock_path)}


def renew_session_lock(
    locks_dir: Path,
    *,
    key_material: str,
    session_id: str | None = None,
    lock_id: str | None = None,
    ttl_seconds: int = DEFAULT_SESSION_LOCK_TTL_SECONDS,
    runtime_dir: Path | None = None,
) -> dict[str, Any]:
    """Extend a held best-effort cooperative session lock, refusing if an external lock took over."""
    resolved = locks_dir.expanduser().resolve()
    sid, state = _resolve_session_identity(session_id, runtime_dir=runtime_dir)
    if not sid:
        raise CloudOpsError("session_id (or --runtime-dir with saved session_lock.json) is required to renew a lock.")
    external = inspect_active_locks(resolved, key_material=key_material, current_session_id=sid)
    if external:
        owners = ", ".join(str(item.get("session_id") or "unknown") for item in external)
        raise CloudOpsError(
            f"Cannot renew session lock for '{sid}': active external lock exists ({owners})."
        )
    all_active = inspect_active_locks(resolved, key_material=key_material, current_session_id=None)
    saved_token = str(state.get("owner_token") or "").strip()
    requested_lock_id = str(lock_id or "").strip()
    own_locks = [
        item
        for item in all_active
        if item.get("session_id") == sid
        and (not requested_lock_id or str(item.get("lock_id") or "") == requested_lock_id)
        and (not saved_token or not str(item.get("owner_token") or "").strip() or str(item.get("owner_token") or "").strip() == saved_token)
    ]
    if not own_locks:
        raise CloudOpsError(
            f"Cannot renew session lock for '{sid}': no active matching lock is currently held (expired, unlocked, or owner_token mismatch)."
        )
    prev_lock_id = requested_lock_id or str(own_locks[-1].get("lock_id") or "")
    owner_token = str(own_locks[-1].get("owner_token") or "") or saved_token or secrets.token_hex(16)
    now_dt = datetime.now(UTC)
    expires_dt = datetime.fromtimestamp(now_dt.timestamp() + max(60, int(ttl_seconds)), tz=UTC)
    new_lock_id = f"lock-{now_dt.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
    payload = {
        "schema_version": 2,
        "lock_id": new_lock_id,
        "session_id": sid,
        "owner_token": owner_token,
        "renewed_from_lock_id": prev_lock_id,
        "guarantee_level": "best_effort_cooperative_drive_lock",
        "acquired_at": now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "expires_at": expires_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "forced_override_of": [],
    }
    lock_path = _write_encrypted_json_record(
        resolved,
        f"lock_{now_dt.strftime('%Y%m%dT%H%M%S_%fZ')}_{sid}.lpdflock",
        payload,
        magic=LOCK_MAGIC,
        key_material=key_material,
    )
    _save_session_lock_state(runtime_dir, payload)
    return {"status": "renewed", **payload, "lock_path": str(lock_path)}


def verify_session_lock_ownership(
    locks_dir: Path,
    *,
    key_material: str,
    session_id: str | None = None,
    lock_id: str | None = None,
    runtime_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify whether this session holds uncontested cooperative lock ownership after pull/push."""
    resolved = locks_dir.expanduser().resolve()
    sid, state = _resolve_session_identity(session_id, runtime_dir=runtime_dir)
    if not sid:
        raise CloudOpsError("session_id (or --runtime-dir with saved session_lock.json) is required to verify lock ownership.")
    all_active = inspect_active_locks(resolved, key_material=key_material, current_session_id=None, now=now)
    saved_token = str(state.get("owner_token") or "").strip()
    own_locks = [
        item
        for item in all_active
        if item.get("session_id") == sid
        and (not lock_id or item.get("lock_id") == lock_id)
        and (
            not saved_token
            or not str(item.get("owner_token") or "").strip()
            or str(item.get("owner_token") or "").strip() == saved_token
        )
    ]
    own_ids = {str(item.get("lock_id") or "") for item in own_locks}
    competing = [item for item in all_active if str(item.get("lock_id") or "") not in own_ids]
    def _lock_sort_key(item: Mapping[str, Any]) -> tuple[datetime, str]:
        raw = str(item.get("acquired_at") or "").strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else datetime.max.replace(tzinfo=UTC)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
        except ValueError:
            dt = datetime.max.replace(tzinfo=UTC)
        return (dt, str(item.get("lock_id") or ""))

    ordered = sorted(all_active, key=_lock_sort_key)
    winner = ordered[0] if ordered else None
    holds_active = bool(own_locks)
    has_exclusive = holds_active and not competing
    return {
        "status": "ok" if has_exclusive else ("contested" if competing else "expired_or_missing"),
        "session_id": sid,
        "holds_active_lock": holds_active,
        "has_exclusive_ownership": has_exclusive,
        "guarantee_level": "best_effort_cooperative_drive_lock",
        "own_lock_ids": [str(item.get("lock_id") or "") for item in own_locks],
        "competing_locks": [
            {
                "session_id": str(item.get("session_id") or ""),
                "lock_id": str(item.get("lock_id") or ""),
                "acquired_at": str(item.get("acquired_at") or ""),
                "expires_at": str(item.get("expires_at") or ""),
            }
            for item in competing
        ],
        "deterministic_winner_session_id": str(winner.get("session_id") or "") if winner else "",
        "deterministic_winner_lock_id": str(winner.get("lock_id") or "") if winner else "",
        "saved_owner_token_present": bool(state.get("owner_token")),
    }


def release_session_lock(
    locks_dir: Path,
    *,
    key_material: str,
    session_id: str | None = None,
    lock_id: str | None = None,
    runtime_dir: Path | None = None,
) -> dict[str, Any]:
    """Write an immutable encrypted unlock marker for locks held by `session_id`."""
    resolved = locks_dir.expanduser().resolve()
    sid, _ = _resolve_session_identity(session_id, runtime_dir=runtime_dir)
    if not sid:
        raise CloudOpsError("session_id (or --runtime-dir with saved session_lock.json) is required when releasing a session lock.")
    all_active = inspect_active_locks(resolved, key_material=key_material, current_session_id=None)
    matching = [
        item
        for item in all_active
        if item.get("session_id") == sid and (not lock_id or item.get("lock_id") == lock_id)
    ]
    unlock_paths: list[str] = []
    stamp = _utc_stamp()
    for item in matching:
        lid = str(item["lock_id"])
        u_payload = {
            "schema_version": 1,
            "lock_id": lid,
            "session_id": sid,
            "released_at": _utc_now_iso(),
        }
        up = _write_encrypted_json_record(
            resolved,
            f"unlock_{stamp}_{lid}.lpdfunlk",
            u_payload,
            magic=UNLOCK_MAGIC,
            key_material=key_material,
        )
        unlock_paths.append(str(up))
    _clear_session_lock_state(runtime_dir)
    return {"status": "unlocked", "session_id": sid, "released_count": len(unlock_paths), "unlock_paths": unlock_paths}


def inspect_pending_ops(
    pending_dir: Path | None,
    *,
    ops_dir: Path | None = None,
    key_material: str,
) -> list[dict[str, Any]]:
    """Return any encrypted two-phase pending operations not yet resolved or committed in ops/."""
    committed_pending_ids: set[str] = set()
    if ops_dir is not None:
        for _, op in _load_op_records(ops_dir.expanduser().resolve(), key_material=key_material):
            pid = str(op.get("pending_operation_id") or "").strip()
            if pid:
                committed_pending_ids.add(pid)
    resolved_ids = {
        str(item.get("pending_operation_id") or "").strip()
        for _, item in _load_encrypted_json_records(pending_dir, "resolved_*.lpdfres", magic=RESOLVED_MAGIC, key_material=key_material)
        if item.get("pending_operation_id")
    }
    unresolved: list[dict[str, Any]] = []
    for path, pend in _load_encrypted_json_records(pending_dir, "pending_*.lpdfpend", magic=PENDING_MAGIC, key_material=key_material):
        pid = str(pend.get("pending_operation_id") or "").strip()
        if not pid:
            raise CloudOpsError(f"Missing pending_operation_id in {path.name}")
        if pid in committed_pending_ids or pid in resolved_ids:
            continue
        unresolved.append({**pend, "pending_path": str(path)})
    return unresolved


def reserve_pending_op(
    pending_dir: Path,
    *,
    key_material: str,
    module: str = "honorarios",
    summary_meta: Mapping[str, Any] | None = None,
    session_id: str = "",
) -> dict[str, Any]:
    """Write an encrypted two-phase reservation before generating a PDF/request."""
    resolved = pending_dir.expanduser().resolve()
    pid = f"pend-{_utc_stamp()}-{secrets.token_hex(4)}"
    payload = {
        "schema_version": 1,
        "pending_operation_id": pid,
        "module": module,
        "session_id": str(session_id or ""),
        "created_at": _utc_now_iso(),
        "summary_meta": dict(summary_meta or {}),
    }
    path = _write_encrypted_json_record(
        resolved,
        f"pending_{pid}.lpdfpend",
        payload,
        magic=PENDING_MAGIC,
        key_material=key_material,
    )
    return {"status": "reserved", **payload, "pending_path": str(path)}


def resolve_pending_op(
    pending_dir: Path,
    *,
    key_material: str,
    pending_operation_id: str,
    resolution: str = "verified_handled",
    notes: str = "",
) -> dict[str, Any]:
    """Mark an interrupted or completed pending reservation as resolved cleanly."""
    pid = str(pending_operation_id or "").strip()
    if not pid:
        raise CloudOpsError("pending_operation_id is required to resolve a pending reservation.")
    if resolution not in {"verified_handled", "abandoned_no_output", "superseded"}:
        raise CloudOpsError(f"Unsupported pending resolution '{resolution}'.")
    resolved = pending_dir.expanduser().resolve()
    payload = {
        "schema_version": 1,
        "pending_operation_id": pid,
        "resolution": resolution,
        "resolved_at": _utc_now_iso(),
        "notes": str(notes or ""),
    }
    path = _write_encrypted_json_record(
        resolved,
        f"resolved_{pid}.lpdfres",
        payload,
        magic=RESOLVED_MAGIC,
        key_material=key_material,
    )
    return {"status": "resolved", **payload, "resolved_path": str(path)}


def cleanup_session(runtime_dir: Path) -> dict[str, Any]:
    """Wipe temporary unencrypted session directories after Drive push confirmation."""
    root = runtime_dir.expanduser().resolve()
    removed: list[str] = []
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.is_dir() and (
                child.name in {"appdata", "honorarios", "out", "meta", "inbox_tmp", "gmail_intake"}
                or child.name.startswith("out")
            ):
                shutil.rmtree(child)
                removed.append(child.name)
    for filename in ("hydration_state.json", _SESSION_LOCK_STATE_FILENAME):
        state_file = root / filename
        if state_file.is_file():
            state_file.unlink()
            removed.append(filename)
    return {"status": "cleaned", "runtime_dir": str(root), "removed": removed}


def _write_op_record(ops_dir: Path, payload: dict[str, Any], *, key_material: str) -> Path:
    ops_dir.mkdir(parents=True, exist_ok=True)
    _chmod_owner_only(ops_dir)
    stamp = _utc_stamp()
    op_id = str(payload["operation_id"])
    target = ops_dir / f"op_{stamp}_{op_id}.lpdfop"
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    encrypted = encrypt_blob(encoded, magic=OP_MAGIC, key_material=key_material)
    _atomic_write_bytes(target, encrypted)
    _chmod_owner_only(target)
    return target


def _insert_job_row_dedup(conn: sqlite3.Connection, row: Mapping[str, Any]) -> bool:
    run_id = str(row.get("run_id") or "").strip()
    target_lang = str(row.get("target_lang") or row.get("lang") or "").strip()
    if run_id and target_lang:
        existing = conn.execute(
            "SELECT id, output_docx_path FROM job_runs WHERE run_id = ? AND target_lang = ? ORDER BY id DESC LIMIT 1",
            (run_id, target_lang),
        ).fetchone()
        if existing is not None:
            return False
    insert_job_run(conn, {col: row.get(col) for col in JOB_RUN_COLUMNS})
    return True


def _merge_honorarios_ledger_files(
    *,
    honorarios_root: Path,
    incoming_dup: list[dict[str, Any]],
    incoming_log: list[dict[str, Any]],
    honorarios_repo: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ok, _, reason = _ensure_honorarios_importable(honorarios_repo)
    if not ok:
        raise CloudOpsError(f"Honorários repository is unavailable for history merge ({reason}).")
    from honorarios_app.backup import merge_history, validate_history_coverage
    from honorarios_app.gmail_attempts import load_attempts, pending_attempt
    from scripts.request_identity import request_identity_key, request_identity_keys_overlap

    dup_path = honorarios_root / "data" / "duplicate-index.json"
    log_path = honorarios_root / "data" / "gmail-draft-log.json"
    local_dup = json.loads(dup_path.read_text(encoding="utf-8")) if dup_path.is_file() else []
    local_log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else []
    local_attempts = load_attempts(log_path)

    incoming_request_rows: list[dict[str, Any]] = []
    for row in [*incoming_dup, *incoming_log]:
        if not isinstance(row, Mapping):
            continue
        subs = row.get("underlying_requests")
        if isinstance(subs, list) and subs:
            incoming_request_rows.extend(dict(item) for item in subs if isinstance(item, Mapping))
        elif row.get("case_number") and row.get("service_date"):
            incoming_request_rows.append(dict(row))
    if incoming_request_rows and local_attempts:
        unresolved_local = pending_attempt(local_attempts, incoming_request_rows)
        if unresolved_local is not None:
            raise CloudOpsError(
                f"Unresolved local Gmail draft attempt '{unresolved_local.get('attempt_id')}' "
                f"(state={unresolved_local.get('state')}) overlaps incoming cloud request; resolve local Gmail attempts before merging."
            )

    merged_dup = merge_history(local_dup, incoming_dup, duplicate=True)
    merged_log = merge_history(local_log, incoming_log, duplicate=False)

    # Detect conflicting active/sent fee requests claiming the same assignment across distinct draft_ids
    active_assignments: list[tuple[tuple[str, str, str], str]] = []
    for entry in merged_log:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "").strip().lower() not in {"active", "sent"}:
            continue
        did = str(entry.get("draft_id") or "").strip()
        if not did:
            continue
        reqs = entry.get("underlying_requests")
        req_list = [r for r in reqs if isinstance(r, Mapping)] if isinstance(reqs, list) and reqs else [entry]
        for req in req_list:
            key = request_identity_key(dict(req))
            if not (key[0] and key[1]):
                continue
            for prev_key, prev_did in active_assignments:
                if prev_did != did and request_identity_keys_overlap(key, prev_key):
                    raise CloudOpsError(
                        f"Cross-draft duplicate fee assignment detected for {key[0]} on {key[1]} "
                        f"across distinct draft IDs ({prev_did} vs {did})."
                    )
            active_assignments.append((key, did))

    validate_history_coverage({"duplicate_index": merged_dup, "gmail_draft_log": merged_log, "gmail_attempts": local_attempts})
    return merged_dup, merged_log


def hydrate_session(
    *,
    runtime_dir: Path,
    snapshot_path: Path | None,
    ops_dir: Path | None,
    key_material: str,
    honorarios_repo: Path | None = None,
    pending_dir: Path | None = None,
    locks_dir: Path | None = None,
    session_id: str | None = None,
    max_snapshot_age_days: int = DEFAULT_MAX_SNAPSHOT_AGE_DAYS,
) -> dict[str, Any]:
    """Hydrate an isolated session runtime from encrypted snapshot + encrypted op records."""
    root = runtime_dir.expanduser().resolve()
    translate_appdata = root / "appdata" / "LegalPDFTranslate"
    honorarios_dir = root / "honorarios"
    meta_dir = root / "meta"
    for folder in (root, meta_dir, translate_appdata, honorarios_dir / "config", honorarios_dir / "data", honorarios_dir / "output"):
        folder.mkdir(parents=True, exist_ok=True)
        _chmod_owner_only(folder)

    snapshot_loaded = False
    snapshot_sha = ""
    extracted_files = 0
    if snapshot_path is not None and snapshot_path.expanduser().resolve().is_file():
        snap_resolved = snapshot_path.expanduser().resolve()
        blob = snap_resolved.read_bytes()
        tar_bytes = decrypt_with_key(blob, expected_magic=SNAPSHOT_MAGIC, key_material=key_material)
        extracted_files = _safe_extract_tar(
            tar_bytes,
            {"translate": translate_appdata, "honorarios": honorarios_dir, "meta": meta_dir},
        )
        snapshot_loaded = True
        snapshot_sha = _sha256_bytes(blob)

    snapshot_created_at = ""
    snapshot_age_days: float | None = None
    snapshot_stale_warning = False
    snapshot_synthetic = False
    meta_file = meta_dir / "snapshot_meta.json"
    if meta_file.is_file():
        try:
            meta_obj = json.loads(meta_file.read_text(encoding="utf-8"))
            snapshot_created_at = str(meta_obj.get("created_at") or "").strip()
            snapshot_synthetic = bool(meta_obj.get("synthetic_test", False))
            if snapshot_created_at:
                created_dt = datetime.fromisoformat(snapshot_created_at.replace("Z", "+00:00"))
                age_days = max(0.0, (datetime.now(UTC) - created_dt).total_seconds() / 86400.0)
                snapshot_age_days = round(age_days, 3)
                snapshot_stale_warning = snapshot_loaded and age_days > float(max(1, int(max_snapshot_age_days)))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise CloudOpsError(f"Corrupted snapshot metadata in {meta_file.name}") from exc

    if not (translate_appdata / "settings.json").is_file():
        _atomic_write_json(translate_appdata / "settings.json", {})
    for rel_default in ("data/duplicate-index.json", "data/gmail-draft-log.json", "data/court-emails.json", "data/known-destinations.json"):
        target = honorarios_dir / rel_default
        if not target.is_file():
            _atomic_write_json(target, [])
    if not (honorarios_dir / "data" / "service-profiles.json").is_file():
        _atomic_write_json(honorarios_dir / "data" / "service-profiles.json", {})

    replayed_ops: list[str] = []
    translate_rows_replayed = 0
    incoming_dup: list[dict[str, Any]] = []
    incoming_log: list[dict[str, Any]] = []
    replayed_draft_index: dict[str, dict[str, Any]] = _load_cloud_draft_index(root)
    draft_index_replayed = False
    if ops_dir is not None:
        loaded_ops = _load_op_records(ops_dir.expanduser().resolve(), key_material=key_material)
        if snapshot_loaded and not snapshot_synthetic:
            for _, payload in loaded_ops:
                if _op_is_synthetic(payload):
                    raise CloudOpsError(
                        f"Refusing to replay synthetic test operation '{payload.get('operation_id')}' "
                        "onto a production snapshot. Separate or archive synthetic test ops first."
                    )
        for _, payload in loaded_ops:
            replayed_ops.append(str(payload["operation_id"]))
            d_entry = payload.get("draft_index_entry")
            if isinstance(d_entry, Mapping) and str(d_entry.get("draft_id") or "").strip():
                replayed_draft_index[str(d_entry["draft_id"]).strip()] = dict(d_entry)
                draft_index_replayed = True
            if payload["module"] == "translate":
                row = payload.get("reconciled_job_row")
                if isinstance(row, dict):
                    with closing(open_job_log(translate_appdata / "job_log.sqlite3")) as conn:
                        if _insert_job_row_dedup(conn, row):
                            translate_rows_replayed += 1
            elif payload["module"] == "honorarios":
                incoming_dup.extend(payload.get("duplicate_index_entries") or [])
                incoming_log.extend(payload.get("draft_log_entries") or [])

    if draft_index_replayed:
        idx_path = _cloud_draft_index_path(root)
        if idx_path is not None:
            _atomic_write_json(idx_path, {"schema_version": 1, "drafts": replayed_draft_index})
            _chmod_owner_only(idx_path)

    if incoming_dup or incoming_log:
        merged_dup, merged_log = _merge_honorarios_ledger_files(
            honorarios_root=honorarios_dir,
            incoming_dup=incoming_dup,
            incoming_log=incoming_log,
            honorarios_repo=honorarios_repo,
        )
        _atomic_write_json(honorarios_dir / "data" / "duplicate-index.json", merged_dup)
        _atomic_write_json(honorarios_dir / "data" / "gmail-draft-log.json", merged_log)

    resolved_sid, _ = _resolve_session_identity(session_id, runtime_dir=root)
    unresolved_pending = inspect_pending_ops(
        pending_dir.expanduser().resolve() if pending_dir is not None else None,
        ops_dir=ops_dir,
        key_material=key_material,
    )
    active_locks = inspect_active_locks(
        locks_dir.expanduser().resolve() if locks_dir is not None else None,
        key_material=key_material,
        current_session_id=resolved_sid or None,
    )

    dup_list = json.loads((honorarios_dir / "data" / "duplicate-index.json").read_text(encoding="utf-8"))
    log_list = json.loads((honorarios_dir / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))
    empty_duplicate_warning = not snapshot_loaded and len(dup_list) == 0 and len(log_list) == 0

    state = {
        "schema_version": 2,
        "hydrated_at": _utc_now_iso(),
        "session_id": resolved_sid,
        "runtime_dir": str(root),
        "translate_appdata_dir": str(translate_appdata),
        "honorarios_runtime_dir": str(honorarios_dir),
        "snapshot_loaded": snapshot_loaded,
        "synthetic_test": snapshot_synthetic,
        "snapshot_sha256": snapshot_sha,
        "snapshot_created_at": snapshot_created_at,
        "snapshot_age_days": snapshot_age_days,
        "snapshot_stale_warning": snapshot_stale_warning,
        "extracted_files": extracted_files,
        "ops_replayed": len(replayed_ops),
        "replayed_operation_ids": replayed_ops,
        "translate_rows_replayed": translate_rows_replayed,
        "duplicate_index_count": len(dup_list),
        "draft_log_count": len(log_list),
        "empty_duplicate_state_warning": empty_duplicate_warning,
        "unresolved_pending_ops": [item["pending_operation_id"] for item in unresolved_pending],
        "active_external_locks": [item["session_id"] for item in active_locks],
    }
    _atomic_write_json(root / "hydration_state.json", state)
    return state


@contextmanager
def _temporary_appdata(appdata_root: Path):
    previous = os.environ.get("APPDATA")
    os.environ["APPDATA"] = str(appdata_root.expanduser().resolve())
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = previous


def validate_docx_structure(docx_path: Path, *, target_lang: TargetLang) -> dict[str, Any]:
    """Validate OOXML integrity, visible text, placeholder cleanliness, and Arabic RTL flags."""
    if not docx_path.is_file():
        raise CloudOpsError(f"Translated DOCX not found: {docx_path}")
    try:
        with ZipFile(docx_path, "r") as zf:
            xml_bytes = zf.read("word/document.xml")
    except Exception as exc:
        raise CloudOpsError(f"Generated DOCX is not a valid Word archive: {exc}") from exc

    root = ET.fromstring(xml_bytes)
    texts = [node.text for node in root.iter(f"{{{_DOCX_W_NS}}}t") if node.text]
    joined = "".join(texts)
    word_count = len(re.findall(r"\S+", joined))
    leaked_placeholders = "[[" in joined or "]]" in joined
    has_bidi = any(True for _ in root.iter(f"{{{_DOCX_W_NS}}}bidi"))
    has_rtl = any(True for _ in root.iter(f"{{{_DOCX_W_NS}}}rtl"))
    rtl_verified = True if target_lang != TargetLang.AR else (has_bidi and has_rtl)
    if word_count == 0:
        raise CloudOpsError("Generated DOCX contains zero visible text.")
    if leaked_placeholders:
        raise CloudOpsError("Generated DOCX contains unresolved internal placeholder brackets.")
    if target_lang == TargetLang.AR and not rtl_verified:
        raise CloudOpsError("Generated Arabic DOCX is missing OOXML RTL/BiDi paragraph or run markers.")
    return {
        "valid_ooxml": True,
        "text_nodes": len(texts),
        "word_count": word_count,
        "leaked_placeholders": leaked_placeholders,
        "has_bidi": has_bidi,
        "has_rtl": has_rtl,
        "rtl_verified": rtl_verified,
    }


def _build_run_config_from_settings(
    *,
    settings: Mapping[str, Any],
    input_path: Path,
    outdir: Path,
    target_lang: TargetLang,
    start_page: int = 1,
    end_page: int | None = None,
    max_pages: int | None = None,
    workers: int | None = None,
) -> RunConfig:
    provider = normalize_translation_provider(settings.get("translation_provider", DEFAULT_TRANSLATION_PROVIDER))
    model = resolve_provider_translation_model(provider, str(settings.get("translation_model") or "").strip())
    ocr_provider = normalize_ocr_api_provider(
        settings.get("ocr_api_provider", settings.get("ocr_api_provider_default", "gemini"))
    )
    effort_raw = str(settings.get("default_effort", settings.get("effort", "high")) or "high")
    policy_raw = str(settings.get("default_effort_policy", settings.get("effort_policy", "adaptive")) or "adaptive")
    images_raw = str(settings.get("default_images_mode", settings.get("image_mode", "auto")) or "auto")
    ocr_mode_raw = str(settings.get("ocr_mode_default", settings.get("ocr_mode", "auto")) or "auto")
    ocr_engine_raw = str(settings.get("ocr_engine_default", settings.get("ocr_engine", "local_then_api")) or "local_then_api")
    effective_workers = workers if workers is not None else int(settings.get("default_workers", settings.get("workers", 2)) or 2)
    effective_workers = max(1, min(4, effective_workers))
    return RunConfig(
        pdf_path=input_path.expanduser().resolve(),
        output_dir=outdir.expanduser().resolve(),
        target_lang=target_lang,
        effort=parse_effort(effort_raw),
        effort_policy=parse_effort_policy(policy_raw),
        allow_xhigh_escalation=bool(settings.get("allow_xhigh_escalation", True)),
        translation_provider=provider,
        translation_model=model,
        helper_thinking_level=str(settings.get("helper_thinking_level", "high") or "high").strip().lower(),
        gemini_decisions_advisory_enabled=bool(settings.get("gemini_decisions_advisory_enabled", False)),
        gemini_semantic_review_policy=normalize_gemini_semantic_review_policy(
            settings.get("gemini_semantic_review_policy", DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY),
            default=DEFAULT_GEMINI_SEMANTIC_REVIEW_POLICY,
        ),
        image_mode=parse_image_mode(images_raw),
        start_page=int(start_page),
        end_page=end_page,
        max_pages=max_pages,
        workers=effective_workers,
        resume=bool(settings.get("default_resume", settings.get("resume", True))),
        page_breaks=bool(settings.get("default_page_breaks", settings.get("page_breaks", True))),
        keep_intermediates=bool(settings.get("default_keep_intermediates", settings.get("keep_intermediates", True))),
        ocr_mode=parse_ocr_mode(ocr_mode_raw),
        ocr_engine=parse_ocr_engine_policy(ocr_engine_raw),
        ocr_api_provider=ocr_provider,
        ocr_api_base_url=str(settings.get("ocr_api_base_url") or "").strip() or None,
        ocr_api_model=str(settings.get("ocr_api_model") or "").strip() or None,
        ocr_api_key_env_name=str(settings.get("ocr_api_key_env_name") or "").strip()
        or default_ocr_api_env_name(ocr_provider),
    )


def run_cloud_translate(
    *,
    runtime_dir: Path,
    input_path: Path,
    target_lang: TargetLang,
    outdir: Path,
    ops_dir: Path | None = None,
    deliverables_dir: Path | None = None,
    key_material: str | None = None,
    start_page: int = 1,
    end_page: int | None = None,
    max_pages: int | None = None,
    workers: int | None = None,
    render_preview: bool = False,
    source_message_id: str = "",
    source_thread_id: str = "",
    workflow_factory: Callable[..., Any] = TranslationWorkflow,
) -> dict[str, Any]:
    """Run the actual LegalPDF Translate pipeline using hydrated settings and record encrypted op state."""
    root = runtime_dir.expanduser().resolve()
    appdata_root = root / "appdata"
    translate_appdata = appdata_root / "LegalPDFTranslate"
    translate_appdata.mkdir(parents=True, exist_ok=True)
    outdir_resolved = outdir.expanduser().resolve()
    outdir_resolved.mkdir(parents=True, exist_ok=True)

    with _temporary_appdata(appdata_root):
        settings = load_gui_settings()
        config = _build_run_config_from_settings(
            settings=settings,
            input_path=input_path,
            outdir=outdir_resolved,
            target_lang=target_lang,
            start_page=start_page,
            end_page=end_page,
            max_pages=max_pages,
            workers=workers,
        )
        workflow = workflow_factory()
        summary = workflow.run(config)

    if not summary.success or summary.output_docx is None:
        raise CloudOpsError(
            f"Translation failed (exit={summary.exit_code}, error={summary.error}, failed_page={summary.failed_page})."
        )

    docx_path = Path(summary.output_docx).resolve()
    ooxml = validate_docx_structure(docx_path, target_lang=target_lang)
    docx_sha = _sha256_file(docx_path)

    run_summary: dict[str, Any] = {}
    if summary.run_summary_path and Path(summary.run_summary_path).is_file():
        try:
            run_summary = json.loads(Path(summary.run_summary_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            run_summary = {}

    preview_paths: list[str] = []
    preview_rendered = False
    if render_preview:
        render_script = Path(__file__).resolve().parents[2] / "tooling" / "render_docx.py"
        if render_script.is_file():
            proc = subprocess.run(
                [sys.executable, str(render_script), "--input", str(docx_path), "--outdir", str(outdir_resolved / "previews")],
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            if proc.returncode == 0:
                try:
                    render_meta = json.loads(proc.stdout)
                    preview_paths = [
                        str(p)
                        for p in (render_meta.get("page_image_paths") or render_meta.get("png_paths") or [])
                    ]
                    preview_rendered = bool(preview_paths)
                except json.JSONDecodeError:
                    preview_rendered = False

    op_id = f"tr-{_utc_stamp()}-{secrets.token_hex(4)}"
    deliverable_relpath = f"translate/{op_id}/{docx_path.name}"
    deliverable_path = docx_path
    if deliverables_dir is not None:
        dest_dir = deliverables_dir.expanduser().resolve() / "translate" / op_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        deliverable_path = dest_dir / docx_path.name
        if deliverable_path.resolve() != docx_path:
            shutil.copy2(docx_path, deliverable_path)

    budget_post = run_summary.get("budget_post_run") if isinstance(run_summary.get("budget_post_run"), dict) else {}
    quality_verification = (
        dict(run_summary.get("quality_verification"))
        if isinstance(run_summary.get("quality_verification"), dict)
        else {}
    )
    critical_delivery_block = bool(quality_verification.get("critical_delivery_block", False))
    delivery_ready = bool(quality_verification.get("delivery_ready", not critical_delivery_block))
    run_id = str(run_summary.get("run_id") or summary.run_dir.name or f"cloud-{_utc_stamp()}")
    now_iso = _utc_now_iso()
    job_row: dict[str, Any] = {
        "completed_at": now_iso,
        "translation_date": now_iso[:10],
        "job_type": "Translation",
        "case_number": "",
        "court_email": "",
        "case_entity": "",
        "case_city": "",
        "service_entity": "",
        "service_city": "",
        "service_date": "",
        "travel_km_outbound": None,
        "travel_km_return": None,
        "use_service_location_in_honorarios": 0,
        "include_transport_sentence_in_honorarios": 1,
        "lang": target_lang.value,
        "target_lang": target_lang.value,
        "run_id": run_id,
        "pages": int(run_summary.get("selected_pages_count") or summary.completed_pages or 1),
        "word_count": int(ooxml["word_count"]),
        "total_tokens": int(budget_post.get("total_tokens") or 0),
        "rate_per_word": None,
        "expected_total": None,
        "amount_paid": None,
        "api_cost": budget_post.get("estimated_cost_usd"),
        "estimated_api_cost": budget_post.get("estimated_cost_usd"),
        "quality_risk_score": run_summary.get("quality_risk_score"),
        "profit": None,
        "output_docx_path": str(docx_path),
        "partial_docx_path": str(summary.partial_docx) if summary.partial_docx else None,
    }
    with closing(open_job_log(translate_appdata / "job_log.sqlite3")) as conn:
        _insert_job_row_dedup(conn, job_row)

    op_record_path: Path | None = None
    if ops_dir is not None:
        if not key_material:
            raise CloudOpsError("key_material is required when writing encrypted operation records.")
        op_payload = {
            "schema_version": 1,
            "operation_id": op_id,
            "created_at": now_iso,
            "module": "translate",
            "synthetic_test": _runtime_is_synthetic(root),
            "run_id": run_id,
            "target_lang": target_lang.value,
            "pages": job_row["pages"],
            "word_count": job_row["word_count"],
            "quality_risk_score": job_row["quality_risk_score"],
            "source_filename": input_path.name,
            "source_sha256": _sha256_file(input_path.expanduser().resolve()),
            "output_docx_filename": docx_path.name,
            "output_docx_relpath": deliverable_relpath,
            "output_docx_sha256": docx_sha,
            "rtl_verified": ooxml["rtl_verified"],
            "semantic_review_status": str(quality_verification.get("semantic_review_status") or ""),
            "critical_delivery_block": critical_delivery_block,
            "delivery_ready": delivery_ready,
            "reconciled_job_row": job_row,
        }
        if str(source_message_id or "").strip():
            op_payload["source_message_id"] = str(source_message_id).strip()
        if str(source_thread_id or "").strip():
            op_payload["source_thread_id"] = str(source_thread_id).strip()
        op_record_path = _write_op_record(ops_dir.expanduser().resolve(), op_payload, key_material=key_material)

    return {
        "status": "completed",
        "operation_id": op_id,
        "run_id": run_id,
        "target_lang": target_lang.value,
        "translation_provider": config.translation_provider.value if config.translation_provider else "",
        "translation_model": config.translation_model,
        "pages": job_row["pages"],
        "word_count": ooxml["word_count"],
        "output_docx": str(docx_path),
        "deliverable_docx": str(deliverable_path),
        "output_docx_sha256": docx_sha,
        "ooxml_validation": ooxml,
        "quality_risk_score": job_row["quality_risk_score"],
        "quality_verification": quality_verification,
        "critical_delivery_block": critical_delivery_block,
        "delivery_ready": delivery_ready,
        "preview_rendered": preview_rendered,
        "preview_paths": preview_paths,
        "source_message_id": str(source_message_id or "").strip(),
        "source_thread_id": str(source_thread_id or "").strip(),
        "op_record_path": str(op_record_path) if op_record_path else "",
    }


def _check_honorarios_hydration_gate(
    runtime_dir: Path,
    *,
    confirm_empty_duplicate_state: bool = False,
    confirm_stale_snapshot: bool = False,
    force_break_stale_lock: bool = False,
) -> None:
    state_path = runtime_dir.expanduser().resolve() / "hydration_state.json"
    if not state_path.is_file():
        return
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if state.get("empty_duplicate_state_warning") and not confirm_empty_duplicate_state:
        raise CloudOpsError(
            "Honorários duplicate history is empty (no snapshot was hydrated). "
            "Confirm --confirm-empty-duplicate-state or hydrate an encrypted snapshot before preparing a fee request."
        )
    if state.get("snapshot_stale_warning") and not confirm_stale_snapshot:
        raise CloudOpsError(
            f"Hydrated encrypted snapshot is stale ({state.get('snapshot_age_days')} days old). "
            "Export/pull a fresh snapshot or confirm --confirm-stale-snapshot before preparing a fee request."
        )
    unresolved = state.get("unresolved_pending_ops") or []
    if unresolved:
        raise CloudOpsError(
            f"Unresolved interrupted Honorários reservation(s) detected ({', '.join(unresolved)}). "
            "Verify prior Drive deliverables/Gmail drafts and run `resolve-pending` before preparing another fee request."
        )
    external_locks = state.get("active_external_locks") or []
    if external_locks and not force_break_stale_lock:
        raise CloudOpsError(
            f"Another active cloud session lock is held ({', '.join(external_locks)}). "
            "Wait for that session to release or run `acquire-lock --force-break-stale-lock` after verifying it is inactive."
        )


def _run_honorarios_cloud_cli(
    argv: list[str],
    *,
    honorarios_repo: Path | None = None,
) -> dict[str, Any]:
    ok, _, reason = _ensure_honorarios_importable(honorarios_repo)
    if not ok:
        raise CloudOpsError(f"Honorários repository is unavailable ({reason}).")
    from honorarios_app import cloud_cli as h_cli

    buf = io.StringIO()
    prev_stdout = sys.stdout
    try:
        sys.stdout = buf
        code = h_cli.main(argv)
    finally:
        sys.stdout = prev_stdout
    try:
        payload = json.loads(buf.getvalue())
    except json.JSONDecodeError as exc:
        raise CloudOpsError(f"Honorários CLI returned invalid JSON (exit={code}).") from exc
    if code != 0:
        raise CloudOpsError(str(payload.get("error") or f"Honorários CLI failed with exit {code}."))
    return payload


def run_cloud_honorarios(
    *,
    subcommand: str,
    runtime_dir: Path,
    cli_args: list[str],
    ops_dir: Path | None = None,
    pending_dir: Path | None = None,
    locks_dir: Path | None = None,
    session_id: str | None = None,
    deliverables_dir: Path | None = None,
    key_material: str | None = None,
    honorarios_repo: Path | None = None,
    confirm_empty_duplicate_state: bool = False,
    confirm_stale_snapshot: bool = False,
    force_break_stale_lock: bool = False,
    pending_operation_id: str = "",
) -> dict[str, Any]:
    """Delegate an Honorários operation to honorarios_app.cloud_cli with safety & op recording."""
    root = runtime_dir.expanduser().resolve()
    honorarios_root = root / "honorarios"
    honorarios_root.mkdir(parents=True, exist_ok=True)
    effective_sid, _ = _resolve_session_identity(session_id, runtime_dir=root)
    if locks_dir is not None and subcommand in {"prepare", "record-cloud-op", "mark-delivery-status"}:
        active_ext = inspect_active_locks(
            locks_dir.expanduser().resolve(),
            key_material=key_material or "",
            current_session_id=effective_sid or None,
        )
        if active_ext and not force_break_stale_lock:
            owners = ", ".join(str(item.get("session_id") or "") for item in active_ext)
            raise CloudOpsError(f"Blocked {subcommand}: active external session lock exists ({owners}).")

    reserved_pending_id = str(pending_operation_id or "").strip()
    if subcommand == "prepare":
        _check_honorarios_hydration_gate(
            root,
            confirm_empty_duplicate_state=confirm_empty_duplicate_state,
            confirm_stale_snapshot=confirm_stale_snapshot,
            force_break_stale_lock=force_break_stale_lock,
        )
        if pending_dir is not None:
            if not key_material:
                raise CloudOpsError("key_material is required when writing encrypted pending reservations.")
            resv = reserve_pending_op(
                pending_dir.expanduser().resolve(),
                key_material=key_material,
                module="honorarios",
                summary_meta={"cli_args": cli_args[:6]},
                session_id=effective_sid,
            )
            reserved_pending_id = str(resv["pending_operation_id"])

    try:
        result = _run_honorarios_cloud_cli(
            [subcommand, "--runtime-root", str(honorarios_root), *cli_args],
            honorarios_repo=honorarios_repo,
        )
    except Exception:
        if subcommand == "prepare" and reserved_pending_id and pending_dir is not None and key_material:
            resolve_pending_op(
                pending_dir.expanduser().resolve(),
                key_material=key_material,
                pending_operation_id=reserved_pending_id,
                resolution="abandoned_no_output",
                notes="Auto-resolved cleanly because prepare exited before generating a PDF.",
            )
        raise

    if subcommand == "prepare":
        if result.get("status") != "prepared" and reserved_pending_id and pending_dir is not None and key_material:
            resolve_pending_op(
                pending_dir.expanduser().resolve(),
                key_material=key_material,
                pending_operation_id=reserved_pending_id,
                resolution="abandoned_no_output",
                notes=f"Auto-resolved cleanly (prepare returned status={result.get('status')}).",
            )
            reserved_pending_id = ""
        elif reserved_pending_id:
            result["pending_operation_id"] = reserved_pending_id

    if subcommand == "prepare" and result.get("status") == "prepared" and deliverables_dir is not None:
        prep_scope = reserved_pending_id or f"prep-{_utc_stamp()}"
        dest_dir = deliverables_dir.expanduser().resolve() / "honorarios" / prep_scope
        dest_dir.mkdir(parents=True, exist_ok=True)
        copied: list[str] = []
        for item in result.get("items") or []:
            pdf_src = Path(str(item.get("pdf_path") or ""))
            if pdf_src.is_file():
                pdf_dst = dest_dir / pdf_src.name
                if pdf_dst.resolve() != pdf_src.resolve():
                    shutil.copy2(pdf_src, pdf_dst)
                copied.append(str(pdf_dst))
        result["deliverable_pdfs"] = copied

    if subcommand == "record-cloud-op" and result.get("status") == "recorded" and ops_dir is not None:
        if not key_material:
            raise CloudOpsError("key_material is required when recording Honorários cloud operations.")
        stage = str(result.get("cloud_delivery_stage") or "generated").strip().lower()
        if stage == "sent" or stage not in {"generated", "drafted", "submitted"}:
            raise CloudOpsError(f"Forbidden cloud delivery stage '{stage}' during record.")
        op_id = f"hon-{_utc_stamp()}-{secrets.token_hex(4)}"
        log_entries = result.get("draft_log_entries") or []
        dup_entries = result.get("duplicate_index_entries") or []
        deliverables: list[dict[str, str]] = []
        seen_deliv_names: set[str] = set()

        def _collect_pdf(pdf_raw_val: Any, sha_hint: Any = "") -> None:
            pdf_raw = str(pdf_raw_val or "").strip()
            if not pdf_raw:
                return
            pdf_path = Path(pdf_raw)
            if not pdf_path.is_file() or pdf_path.name in seen_deliv_names:
                return
            seen_deliv_names.add(pdf_path.name)
            pdf_sha = str(sha_hint or "").strip() or _sha256_file(pdf_path)
            relpath = f"honorarios/{op_id}/{pdf_path.name}"
            deliverables.append({"filename": pdf_path.name, "relpath": relpath, "sha256": pdf_sha})
            if deliverables_dir is not None:
                hon_base = deliverables_dir.expanduser().resolve() / "honorarios"
                dest_dir = hon_base / op_id
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / pdf_path.name
                if dest.resolve() != pdf_path.resolve():
                    shutil.copy2(pdf_path, dest)
                # Remove temporary prepare staging copy under reserved_pending_id to avoid duplicate Drive uploads
                if reserved_pending_id:
                    staged_dir = hon_base / reserved_pending_id
                    staged_file = staged_dir / pdf_path.name
                    if staged_file.is_file() and staged_file.resolve() != dest.resolve():
                        staged_file.unlink(missing_ok=True)
                    if staged_dir.is_dir() and not any(staged_dir.iterdir()):
                        staged_dir.rmdir()

        for entry in log_entries:
            if not isinstance(entry, Mapping):
                continue
            _collect_pdf(entry.get("pdf"), entry.get("pdf_sha256"))
            for sub_req in entry.get("underlying_requests") or []:
                if isinstance(sub_req, Mapping):
                    _collect_pdf(sub_req.get("pdf"), sub_req.get("pdf_sha256"))
        for dup in dup_entries:
            if isinstance(dup, Mapping):
                _collect_pdf(dup.get("pdf"), dup.get("pdf_sha256"))
        op_payload: dict[str, Any] = {
            "schema_version": 1,
            "operation_id": op_id,
            "created_at": _utc_now_iso(),
            "module": "honorarios",
            "synthetic_test": _runtime_is_synthetic(root),
            "cloud_delivery_stage": stage,
            "draft_id": result["draft_id"],
            "message_id": result["message_id"],
            "duplicate_index_entries": result.get("duplicate_index_entries") or [],
            "draft_log_entries": log_entries,
            "deliverables": deliverables,
        }
        if reserved_pending_id:
            op_payload["pending_operation_id"] = reserved_pending_id
        draft_idx_rec = _load_cloud_draft_index(root).get(str(result["draft_id"]))
        if isinstance(draft_idx_rec, Mapping):
            op_payload["draft_index_entry"] = dict(draft_idx_rec)
        op_path = _write_op_record(ops_dir.expanduser().resolve(), op_payload, key_material=key_material)
        if reserved_pending_id and pending_dir is not None:
            resolve_pending_op(
                pending_dir.expanduser().resolve(),
                key_material=key_material,
                pending_operation_id=reserved_pending_id,
                resolution="verified_handled",
                notes=f"Committed by operation {op_id}.",
            )
        result["operation_id"] = op_id
        result["op_record_path"] = str(op_path)
    if subcommand == "mark-delivery-status" and result.get("status") == "updated" and ops_dir is not None:
        if not key_material:
            raise CloudOpsError("key_material is required when recording Honorários status updates.")
        stage = str(result.get("cloud_delivery_stage") or "").strip().lower()
        if stage == "sent" or stage not in {"prepared", "drafted", "submitted", "manual_sent", "verified_sent"}:
            raise CloudOpsError(f"Unsupported or forbidden cloud delivery stage '{stage}' during status update.")
        if stage == "manual_sent" and result.get("user_confirmed_sent") is not True:
            raise CloudOpsError("Cannot persist manual_sent operation without explicit user confirmation.")
        if stage == "verified_sent":
            hashes = result.get("sent_attachment_sha256") or []
            if (
                result.get("verification_method") != "gmail_sent_exact_attachments"
                or not str(result.get("sent_message_id") or "").strip()
                or not str(result.get("sent_thread_id") or "").strip()
                or not str(result.get("sent_at") or "").strip()
                or not isinstance(hashes, list)
                or not hashes
                or any(not _SHA256_HEX_RE.fullmatch(str(h or "")) for h in hashes)
            ):
                raise CloudOpsError("Cannot persist verified_sent operation without complete exact Gmail Sent proof.")
        op_id = f"hon-{_utc_stamp()}-{secrets.token_hex(4)}"
        op_payload = {
            "schema_version": 1,
            "operation_id": op_id,
            "created_at": _utc_now_iso(),
            "module": "honorarios",
            "action": "status_update",
            "synthetic_test": _runtime_is_synthetic(root),
            "cloud_delivery_stage": stage,
            "user_confirmed_sent": bool(result.get("user_confirmed_sent")),
            "draft_id": result["draft_id"],
            "message_id": result["message_id"],
            "verification_method": str(result.get("verification_method") or ""),
            "sent_message_id": str(result.get("sent_message_id") or ""),
            "sent_thread_id": str(result.get("sent_thread_id") or ""),
            "sent_at": str(result.get("sent_at") or ""),
            "sent_date": str(result.get("sent_date") or ""),
            "sent_attachment_sha256": list(result.get("sent_attachment_sha256") or []),
            "duplicate_index_entries": result.get("duplicate_index_entries") or [],
            "draft_log_entries": result.get("draft_log_entries") or [],
            "deliverables": [],
        }
        op_path = _write_op_record(ops_dir.expanduser().resolve(), op_payload, key_material=key_material)
        result["operation_id"] = op_id
        result["op_record_path"] = str(op_path)
    return result


def _validate_drive_folder_name(folder_name: str) -> str:
    cleaned = str(folder_name or "").strip().strip("/")
    if not cleaned:
        raise CloudOpsError("Drive folder name cannot be empty.")
    lower = cleaned.lower()
    if "encrypted-backups" in lower or "recovery-key" in lower:
        raise CloudOpsError(
            f"Refusing Drive folder '{cleaned}': cloud operations must stay isolated from LegalPDF-Encrypted-Backups."
        )
    return cleaned


def _run_gdrive(
    args: list[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess[str]:
    if args[:2] == ["mutate", "share"] or ("--type" in args and "anyone" in args) or args[:2] in (["mutate", "trash"], ["mutate", "delete"], ["mutate", "empty-trash"]):
        raise CloudOpsError("Public sharing and remote Drive deletion are strictly forbidden for LegalPDF Cloud Operations.")
    exe = shutil.which("gdrive")
    if not exe and Path("/opt/antigravity/bin/gdrive").is_file():
        exe = "/opt/antigravity/bin/gdrive"
    if not exe:
        raise CloudOpsError("Antigravity `gdrive` CLI is not installed or not on PATH.")
    is_mutate = bool(args and str(args[0] or "").strip().lower() == "mutate")
    last_proc: subprocess.CompletedProcess[str] | None = None
    for attempt in range(3):
        try:
            last_proc = runner([exe, *args], capture_output=True, text=True, check=False, timeout=60)
        except subprocess.TimeoutExpired as exc:
            if is_mutate or attempt == 2:
                raise CloudOpsError(
                    f"`gdrive` command timed out after {attempt + 1} attempt(s): {' '.join(str(x) for x in args[:2])}"
                ) from exc
            sleep_fn(float(1 << attempt))
            continue
        if last_proc.returncode == 0:
            return last_proc
        err_text = f"{last_proc.stderr or ''}\n{last_proc.stdout or ''}".lower()
        transient = any(tok in err_text for tok in ("ratelimitexceeded", "quota exceeded", " 429", " 500", " 502", " 503", " 504"))
        if not transient or attempt == 2:
            return last_proc
        sleep_fn(float(1 << attempt))
    assert last_proc is not None
    return last_proc


def _extract_gdrive_created_id(stdout: str) -> str:
    """Parse Drive object ID from either `--json` dict output or `gdrive` plain-text lines."""
    raw = str(stdout or "").strip()
    if not raw:
        return ""
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.get("id"):
                return str(obj["id"]).strip()
        except json.JSONDecodeError:
            pass
    match = re.search(r"\(ID:\s*([A-Za-z0-9_-]+)\)", raw)
    return match.group(1).strip() if match else ""


def _find_or_create_drive_folder(
    name: str,
    *,
    parent_id: str | None = None,
    create_if_missing: bool = False,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str | None:
    _validate_drive_folder_name(name)
    query_args = ["readonly", "search", "--name-exact", name, "--type", "folder", "--json"]
    if parent_id:
        query_args.extend(["--parent-id", parent_id])
    proc = _run_gdrive(query_args, runner=runner, sleep_fn=sleep_fn)
    if proc.returncode != 0:
        raise CloudOpsError(f"`gdrive` folder search failed: {proc.stderr or proc.stdout}")
    items = json.loads(proc.stdout or "[]")
    if isinstance(items, list) and items:
        return str(items[0].get("id") or "")
    if not create_if_missing:
        return None
    if dry_run:
        return f"dry-run-folder-{name}"
    mkdir_args = ["mutate", "mkdir", name, "--json"]
    if parent_id:
        mkdir_args.extend(["--parent", parent_id])
    created = _run_gdrive(mkdir_args, runner=runner, sleep_fn=sleep_fn)
    if created.returncode != 0:
        raise CloudOpsError(f"`gdrive` folder creation failed: {created.stderr or created.stdout}")
    folder_id = _extract_gdrive_created_id(created.stdout)
    if not folder_id:
        retry_search = _run_gdrive(query_args, runner=runner, sleep_fn=sleep_fn)
        if retry_search.returncode == 0:
            retry_items = json.loads(retry_search.stdout or "[]")
            if isinstance(retry_items, list) and retry_items:
                folder_id = str(retry_items[0].get("id") or "")
    if not folder_id:
        raise CloudOpsError(f"`gdrive` folder creation succeeded without returning an ID for '{name}'.")
    return folder_id


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _looks_like_not_found(text: str) -> bool:
    lower = str(text or "").lower()
    return any(tok in lower for tok in (" 404", "not found", "notfound", "does not exist"))


def _normalize_drive_subfolders(subfolders: list[str] | tuple[str, ...] | None) -> list[str] | None:
    if subfolders is None:
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in subfolders:
        for part in str(raw or "").split(","):
            item = part.strip().lower()
            if not item:
                continue
            if item not in CLOUD_DRIVE_SUBFOLDERS:
                raise CloudOpsError(
                    f"Unsupported LegalPDF-Cloud-Ops subfolder '{item}'. "
                    f"Allowed: {', '.join(CLOUD_DRIVE_SUBFOLDERS)}."
                )
            if item not in seen:
                seen.add(item)
                cleaned.append(item)
    return cleaned or None


def _gdrive_is_folder(item: Mapping[str, Any]) -> bool:
    return str(item.get("mimeType") or "").strip() == "application/vnd.google-apps.folder"


def _can_skip_cached_pull(
    *,
    sub: str,
    rel_key: str,
    file_id: str,
    target: Path,
    item_meta: Mapping[str, Any],
    cached_files: Mapping[str, Any],
) -> bool:
    if not target.is_file():
        return False
    try:
        local_size = target.stat().st_size
    except OSError:
        return False
    if local_size <= 0:
        return False
    size_now = str(item_meta.get("size") or "").strip()
    if size_now and str(local_size) != size_now:
        return False
    if sub in {"ops", "pending", "locks"}:
        return True
    prev = cached_files.get(rel_key)
    if not isinstance(prev, Mapping) or str(prev.get("id") or "") != file_id:
        return False
    size_prev = str(prev.get("size") or "").strip()
    if size_prev and str(local_size) != size_prev:
        return False
    md5_now = str(item_meta.get("md5Checksum") or "").strip()
    md5_prev = str(prev.get("md5Checksum") or "").strip()
    if md5_now and md5_prev and md5_now == md5_prev:
        return True
    mod_now = str(item_meta.get("modifiedTime") or "").strip()
    mod_prev = str(prev.get("modifiedTime") or "").strip()
    if mod_now and mod_prev and mod_now == mod_prev and size_now and size_now == size_prev:
        return True
    return False


def _deliverable_remote_matches_local(
    *,
    rel_key: str,
    existing_id: str,
    file_path: Path,
    local_sha: str,
    local_size: str,
    remote_meta: Mapping[str, Any],
    cached_files: Mapping[str, Any],
) -> bool:
    """Return True only when positive hash/state proof shows Drive bytes match local bytes."""
    rsize = str(remote_meta.get("size") or "").strip()
    rmd5 = str(remote_meta.get("md5Checksum") or "").strip().lower()
    rmod = str(remote_meta.get("modifiedTime") or "").strip()
    if rsize and rsize != local_size:
        return False
    if rmd5:
        local_md5 = hashlib.md5(file_path.read_bytes()).hexdigest().lower()
        return rmd5 == local_md5
    cached_entry = cached_files.get(rel_key)
    if not isinstance(cached_entry, Mapping):
        return False
    if str(cached_entry.get("id") or "") != existing_id:
        return False
    if str(cached_entry.get("sha256") or "") != local_sha:
        return False
    if str(cached_entry.get("size") or "") != local_size:
        return False
    cmod = str(cached_entry.get("modifiedTime") or "").strip()
    if rmod and cmod and cmod != rmod:
        return False
    if rmod and not cmod:
        return False
    return True


def drive_sync(
    *,
    direction: str,
    local_root: Path,
    drive_folder: str = CLOUD_DRIVE_ROOT_FOLDER,
    dry_run: bool = False,
    include_inbox: bool = False,
    state_only: bool = False,
    include_deliverables: bool = False,
    subfolders: list[str] | tuple[str, ...] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Pull or push ONLY encrypted snapshot/ops/pending/locks and deliverables under private `LegalPDF-Cloud-Ops`."""
    started = time.monotonic()
    folder = _validate_drive_folder_name(drive_folder)
    local = local_root.expanduser().resolve()
    local.mkdir(parents=True, exist_ok=True)
    if direction not in {"pull", "push"}:
        raise CloudOpsError(f"Unsupported drive sync direction: {direction}")

    explicit_subfolders = _normalize_drive_subfolders(subfolders)
    if explicit_subfolders is not None:
        target_subfolders = explicit_subfolders
    elif direction == "pull" and state_only:
        target_subfolders = ["snapshot", "ops", "pending", "locks"]
        if include_deliverables:
            target_subfolders.append("deliverables")
        if include_inbox:
            target_subfolders.append("inbox")
    else:
        target_subfolders = ["snapshot", "ops", "pending", "locks", "deliverables"]
        if direction == "pull" and include_inbox:
            target_subfolders.append("inbox")

    folder_cache_path = local / _DRIVE_FOLDER_CACHE_FILENAME
    sync_state_path = local / _DRIVE_SYNC_STATE_FILENAME
    folder_cache = _load_json_dict(folder_cache_path)
    if folder_cache.get("drive_folder") != folder:
        folder_cache = {}
    cached_sub_map: dict[str, str] = (
        {str(k): str(v) for k, v in (folder_cache.get("subfolders") or {}).items() if str(k) and str(v)}
        if isinstance(folder_cache.get("subfolders"), dict)
        else {}
    )
    cached_nested_map: dict[str, str] = (
        {str(k): str(v) for k, v in (folder_cache.get("nested_folders") or {}).items() if str(k) and str(v)}
        if isinstance(folder_cache.get("nested_folders"), dict)
        else {}
    )
    used_folder_cache = False
    root_id = str(folder_cache.get("root_id") or "").strip() if folder_cache else ""
    if root_id:
        used_folder_cache = True
    else:
        root_id = _find_or_create_drive_folder(
            folder,
            create_if_missing=(direction == "push"),
            dry_run=dry_run,
            runner=runner,
            sleep_fn=sleep_fn,
        ) or ""
    if not root_id:
        return {
            "status": "empty",
            "direction": direction,
            "drive_folder": folder,
            "persisted": False,
            "transferred_count": 0,
            "skipped_cached_count": 0,
            "transferred_files": [],
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }

    def _resolve_sub_ids(allow_cache: bool) -> dict[str, str]:
        nonlocal root_id, used_folder_cache
        resolved_ids: dict[str, str] = {}
        missing_subs: list[str] = []
        for sub in target_subfolders:
            (local / sub).mkdir(parents=True, exist_ok=True)
            cached_id = cached_sub_map.get(sub, "") if allow_cache else ""
            if cached_id:
                resolved_ids[sub] = cached_id
                used_folder_cache = True
            else:
                missing_subs.append(sub)
        if missing_subs:
            def _fetch(sub_name: str) -> tuple[str, str]:
                sid = _find_or_create_drive_folder(
                    sub_name,
                    parent_id=root_id,
                    create_if_missing=(direction == "push"),
                    dry_run=dry_run,
                    runner=runner,
                    sleep_fn=sleep_fn,
                )
                return sub_name, (sid or "")

            if len(missing_subs) == 1:
                sname, sid = _fetch(missing_subs[0])
                if sid:
                    resolved_ids[sname] = sid
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    for sname, sid in pool.map(_fetch, missing_subs):
                        if sid:
                            resolved_ids[sname] = sid
        return resolved_ids

    sub_ids = _resolve_sub_ids(allow_cache=True)

    def _list_remote_items(sub_map: Mapping[str, str]) -> dict[str, list[dict[str, Any]]]:
        live_subs = [
            sub
            for sub in target_subfolders
            if sub in sub_map and not (dry_run and sub_map[sub].startswith("dry-run-folder-"))
        ]
        listed: dict[str, list[dict[str, Any]]] = {sub: [] for sub in target_subfolders}

        def _ls_one(sub_name: str) -> tuple[str, list[dict[str, Any]]]:
            ls_proc = _run_gdrive(["readonly", "ls", sub_map[sub_name], "--json"], runner=runner, sleep_fn=sleep_fn)
            if ls_proc.returncode != 0:
                raise CloudOpsError(f"`gdrive readonly ls` failed for {sub_name}: {ls_proc.stderr or ls_proc.stdout}")
            raw_items = json.loads(ls_proc.stdout or "[]")
            items = [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []
            return sub_name, items

        if len(live_subs) == 1:
            sname, items = _ls_one(live_subs[0])
            listed[sname] = items
        elif len(live_subs) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                for sname, items in pool.map(_ls_one, live_subs):
                    listed[sname] = items
        return listed

    try:
        listed_by_sub = _list_remote_items(sub_ids)
    except CloudOpsError as exc:
        if used_folder_cache and _looks_like_not_found(str(exc)):
            folder_cache_path.unlink(missing_ok=True)
            cached_sub_map.clear()
            cached_nested_map.clear()
            used_folder_cache = False
            root_id = _find_or_create_drive_folder(
                folder,
                create_if_missing=(direction == "push"),
                dry_run=dry_run,
                runner=runner,
                sleep_fn=sleep_fn,
            ) or ""
            if not root_id:
                raise
            sub_ids = _resolve_sub_ids(allow_cache=False)
            listed_by_sub = _list_remote_items(sub_ids)
        else:
            raise

    transferred: list[str] = []
    verified_uploads: list[dict[str, str]] = []
    duplicate_remote_names: list[dict[str, Any]] = []
    skipped_cached_count = 0
    sync_state = _load_json_dict(sync_state_path) if not dry_run else {}
    cached_files: dict[str, Any] = dict(sync_state.get("files") or {}) if isinstance(sync_state.get("files"), dict) else {}

    def _ls_folder_items(folder_id: str, label: str) -> list[dict[str, Any]]:
        ls_proc = _run_gdrive(["readonly", "ls", folder_id, "--json"], runner=runner, sleep_fn=sleep_fn)
        if ls_proc.returncode != 0:
            raise CloudOpsError(f"`gdrive readonly ls` failed for {label}: {ls_proc.stderr or ls_proc.stdout}")
        raw_items = json.loads(ls_proc.stdout or "[]")
        return [item for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []

    if direction == "pull":
        downloads: list[tuple[str, str, str, str, Path, dict[str, Any]]] = []
        for sub in target_subfolders:
            if sub not in sub_ids:
                continue
            sub_local = local / sub

            # Collect remote files (recursively traversing nested folders for `deliverables/`)
            collected_entries: list[tuple[str, dict[str, Any]]] = []
            if sub == "deliverables":
                queue: list[tuple[str, str, list[dict[str, Any]]]] = [("", sub_ids[sub], listed_by_sub.get(sub) or [])]
                visited_folder_ids: set[str] = {sub_ids[sub]}
                while queue:
                    rel_prefix, _cur_fid, raw_children = queue.pop(0)
                    for item in raw_children:
                        name = str(item.get("name") or "")
                        fid = str(item.get("id") or "")
                        if not name or not fid:
                            continue
                        rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
                        if _gdrive_is_folder(item):
                            cached_nested_map[f"{sub}/{rel_path}"] = fid
                            if fid not in visited_folder_ids and not (dry_run and fid.startswith("dry-run-folder-")):
                                visited_folder_ids.add(fid)
                                queue.append((rel_path, fid, _ls_folder_items(fid, f"{sub}/{rel_path}")))
                        else:
                            collected_entries.append((rel_path, item))
            else:
                for item in listed_by_sub.get(sub) or []:
                    name = str(item.get("name") or "")
                    fid = str(item.get("id") or "")
                    if name and fid and not _gdrive_is_folder(item):
                        collected_entries.append((name, item))

            grouped_by_rel: dict[str, list[dict[str, Any]]] = {}
            for rel_path, item in collected_entries:
                grouped_by_rel.setdefault(rel_path, []).append(item)

            for rel_path in sorted(grouped_by_rel):
                group = grouped_by_rel[rel_path]
                if len(group) > 1:
                    duplicate_remote_names.append(
                        {"subfolder": sub, "path": rel_path, "ids": [str(it.get("id") or "") for it in group]}
                    )
                    if sub == "snapshot":
                        raise CloudOpsError(
                            f"Ambiguous duplicate remote snapshot file '{rel_path}' in Google Drive."
                        )
                # Prefer newest modifiedTime as primary path, and materialize any extra distinct copies safely
                sorted_group = sorted(
                    group,
                    key=lambda it: (str(it.get("modifiedTime") or ""), str(it.get("id") or "")),
                    reverse=True,
                )
                for idx, item in enumerate(sorted_group):
                    file_id = str(item["id"])
                    if idx == 0:
                        rel_target_path = rel_path
                    else:
                        p_obj = Path(rel_path)
                        dup_name = f"{p_obj.stem}__dup_{file_id[:8]}{p_obj.suffix}"
                        rel_target_path = str(p_obj.with_name(dup_name).as_posix())
                    target = (sub_local / rel_target_path).resolve()
                    if not target.is_relative_to(sub_local.resolve()):
                        raise CloudOpsError(f"Drive path escapes local subfolder: {rel_target_path}")
                    rel_key = f"{sub}/{rel_target_path}"
                    if _can_skip_cached_pull(
                        sub=sub,
                        rel_key=rel_key,
                        file_id=file_id,
                        target=target,
                        item_meta=item,
                        cached_files=cached_files,
                    ):
                        skipped_cached_count += 1
                        continue
                    downloads.append((sub, rel_target_path, rel_key, file_id, target, item))

        transferred = [rel_key for _, _, rel_key, _, _, _ in downloads]
        if downloads and not dry_run:
            def _dl_one(entry: tuple[str, str, str, str, Path, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
                _sub_name, rel_tpath, rel_key, fid, tgt, meta = entry
                tgt.parent.mkdir(parents=True, exist_ok=True)
                tmp_tgt = tgt.with_name(f".{tgt.name}.{secrets.token_hex(4)}.tmp")
                try:
                    dl = _run_gdrive(["readonly", "download", fid, "--out", str(tmp_tgt)], runner=runner, sleep_fn=sleep_fn)
                    if dl.returncode != 0 or not tmp_tgt.is_file():
                        raise CloudOpsError(f"`gdrive readonly download` failed for {rel_tpath}: {dl.stderr or dl.stdout}")
                    actual_size = tmp_tgt.stat().st_size
                    if actual_size <= 0:
                        raise CloudOpsError(f"`gdrive readonly download` wrote empty file for {rel_tpath}.")
                    expected_size_raw = str(meta.get("size") or "").strip()
                    if expected_size_raw.isdigit() and int(expected_size_raw) > 0 and actual_size != int(expected_size_raw):
                        raise CloudOpsError(
                            f"Downloaded size mismatch for {rel_tpath} (expected {expected_size_raw}, got {actual_size})."
                        )
                    os.replace(tmp_tgt, tgt)
                finally:
                    if tmp_tgt.exists():
                        tmp_tgt.unlink(missing_ok=True)
                return rel_key, {
                    "id": fid,
                    "size": str(meta.get("size") or tgt.stat().st_size),
                    "modifiedTime": str(meta.get("modifiedTime") or ""),
                    "md5Checksum": str(meta.get("md5Checksum") or ""),
                    "sha256": _sha256_file(tgt),
                }

            if len(downloads) == 1:
                rel_key, state_entry = _dl_one(downloads[0])
                cached_files[rel_key] = state_entry
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    for rel_key, state_entry in pool.map(_dl_one, downloads):
                        cached_files[rel_key] = state_entry

        if not dry_run:
            _atomic_write_json(sync_state_path, {"schema_version": 1, "files": cached_files})

    elif direction == "push":
        nested_items_cache: dict[str, dict[str, list[dict[str, Any]]]] = {}

        def _remote_items_map_for_folder(folder_id: str, cache_key: str) -> dict[str, list[dict[str, Any]]]:
            if cache_key in nested_items_cache:
                return nested_items_cache[cache_key]
            items = _ls_folder_items(folder_id, cache_key)
            grouped: dict[str, list[dict[str, Any]]] = {}
            for item in items:
                iname = str(item.get("name") or "")
                iid = str(item.get("id") or "")
                if iname and iid and not _gdrive_is_folder(item):
                    grouped.setdefault(iname, []).append(item)
            nested_items_cache[cache_key] = grouped
            return grouped

        def _ensure_remote_parent_folder(sub: str, sub_id: str, rel_parent_parts: tuple[str, ...]) -> tuple[str, str]:
            parent_id = sub_id
            key_prefix = sub
            for part in rel_parent_parts:
                key_prefix = f"{key_prefix}/{part}"
                fid = cached_nested_map.get(key_prefix, "")
                if not fid:
                    fid = (
                        _find_or_create_drive_folder(
                            part,
                            parent_id=parent_id,
                            create_if_missing=True,
                            dry_run=dry_run,
                            runner=runner,
                            sleep_fn=sleep_fn,
                        )
                        or ""
                    )
                    if fid:
                        cached_nested_map[key_prefix] = fid
                parent_id = fid
            return parent_id, key_prefix

        for sub in target_subfolders:
            sub_id = sub_ids.get(sub)
            if not sub_id:
                continue
            sub_local = local / sub
            root_grouped: dict[str, list[dict[str, Any]]] = {}
            for item in listed_by_sub.get(sub) or []:
                iname = str(item.get("name") or "")
                iid = str(item.get("id") or "")
                if iname and iid:
                    if _gdrive_is_folder(item):
                        cached_nested_map[f"{sub}/{iname}"] = iid
                    else:
                        root_grouped.setdefault(iname, []).append(item)
            nested_items_cache[sub] = root_grouped

            for file_path in sorted(sub_local.rglob("*")):
                if not file_path.is_file():
                    continue
                rel_obj = file_path.relative_to(sub_local)
                rel_posix = rel_obj.as_posix()
                rel_key = f"{sub}/{rel_posix}"
                parent_parts = rel_obj.parts[:-1] if sub == "deliverables" else ()
                leaf_name = rel_obj.name
                if parent_parts:
                    target_parent_id, folder_cache_key = _ensure_remote_parent_folder(sub, sub_id, parent_parts)
                    if dry_run and target_parent_id.startswith("dry-run-folder-"):
                        folder_grouped: dict[str, list[dict[str, Any]]] = {}
                    else:
                        try:
                            folder_grouped = _remote_items_map_for_folder(target_parent_id, folder_cache_key)
                        except CloudOpsError as exc:
                            if _looks_like_not_found(str(exc)):
                                for stale_key in [k for k in cached_nested_map if k == sub or k.startswith(f"{sub}/")]:
                                    cached_nested_map.pop(stale_key, None)
                                nested_items_cache.pop(folder_cache_key, None)
                                folder_cache_path.unlink(missing_ok=True)
                                target_parent_id, folder_cache_key = _ensure_remote_parent_folder(sub, sub_id, parent_parts)
                                if dry_run and target_parent_id.startswith("dry-run-folder-"):
                                    folder_grouped = {}
                                else:
                                    folder_grouped = _remote_items_map_for_folder(target_parent_id, folder_cache_key)
                            else:
                                raise
                else:
                    target_parent_id = sub_id
                    folder_grouped = root_grouped

                matches = folder_grouped.get(leaf_name) or []
                if len(matches) > 1:
                    raise CloudOpsError(
                        f"Ambiguous duplicate remote filenames '{rel_key}' ({len(matches)} entries) in Drive folder."
                    )
                rmeta = matches[0] if matches else {}
                existing_id = str(rmeta.get("id") or "")
                local_sha = _sha256_file(file_path)
                local_size = str(file_path.stat().st_size)
                should_update_existing = False
                if existing_id:
                    if sub == "snapshot":
                        should_update_existing = True
                    elif sub == "deliverables":
                        should_update_existing = not _deliverable_remote_matches_local(
                            rel_key=rel_key,
                            existing_id=existing_id,
                            file_path=file_path,
                            local_sha=local_sha,
                            local_size=local_size,
                            remote_meta=rmeta,
                            cached_files=cached_files,
                        )
                    else:
                        rsize = str(rmeta.get("size") or "").strip()
                        if rsize and rsize != local_size:
                            raise CloudOpsError(
                                f"Remote immutable record '{rel_key}' size mismatch (remote={rsize}, local={local_size})."
                            )
                    if not should_update_existing:
                        skipped_cached_count += 1
                        continue
                transferred.append(rel_key)
                if not dry_run:
                    if existing_id and should_update_existing:
                        up = _run_gdrive(["mutate", "update", existing_id, str(file_path)], runner=runner, sleep_fn=sleep_fn)
                        if up.returncode != 0:
                            raise CloudOpsError(f"`gdrive mutate update` failed for {rel_posix}: {up.stderr or up.stdout}")
                        uploaded_id = _extract_gdrive_created_id(up.stdout) or existing_id
                    else:
                        up = _run_gdrive(
                            ["mutate", "upload", str(file_path), "--parent", target_parent_id, "--json"],
                            runner=runner,
                            sleep_fn=sleep_fn,
                        )
                        if up.returncode != 0:
                            raise CloudOpsError(f"`gdrive mutate upload` failed for {rel_posix}: {up.stderr or up.stdout}")
                        uploaded_id = _extract_gdrive_created_id(up.stdout)
                        if not uploaded_id:
                            verify_ls = _run_gdrive(["readonly", "ls", target_parent_id, "--json"], runner=runner, sleep_fn=sleep_fn)
                            if verify_ls.returncode == 0:
                                for vitem in json.loads(verify_ls.stdout or "[]"):
                                    if isinstance(vitem, dict) and vitem.get("name") == leaf_name:
                                        uploaded_id = str(vitem.get("id") or "")
                                        break
                        if not uploaded_id:
                            raise CloudOpsError(
                                f"`gdrive mutate upload` completed without verifying remote file ID for {rel_key}."
                            )
                    folder_grouped[leaf_name] = [
                        {
                            "id": uploaded_id,
                            "name": leaf_name,
                            "size": local_size,
                            "modifiedTime": "",
                            "md5Checksum": "",
                        }
                    ]
                    cached_files[rel_key] = {
                        "id": uploaded_id,
                        "size": local_size,
                        "modifiedTime": "",
                        "md5Checksum": "",
                        "sha256": local_sha,
                    }
                    verified_uploads.append({"path": rel_key, "file_id": uploaded_id})
        if not dry_run:
            _atomic_write_json(sync_state_path, {"schema_version": 1, "files": cached_files})

        if explicit_subfolders is None and "inbox" not in cached_sub_map and "inbox" not in sub_ids:
            inbox_id = _find_or_create_drive_folder(
                "inbox",
                parent_id=root_id,
                create_if_missing=True,
                dry_run=dry_run,
                runner=runner,
                sleep_fn=sleep_fn,
            )
            if inbox_id:
                sub_ids["inbox"] = inbox_id

    if not dry_run:
        merged_sub_cache = {**cached_sub_map, **{k: v for k, v in sub_ids.items() if v}}
        _atomic_write_json(
            folder_cache_path,
            {
                "schema_version": 2,
                "drive_folder": folder,
                "root_id": root_id,
                "subfolders": merged_sub_cache,
                "nested_folders": cached_nested_map,
            },
        )

    return {
        "status": "ok",
        "direction": direction,
        "drive_folder": folder,
        "subfolders": target_subfolders,
        "dry_run": dry_run,
        "persisted": bool(direction == "push" and not dry_run),
        "transferred_count": len(transferred),
        "skipped_cached_count": skipped_cached_count,
        "transferred_files": transferred,
        "verified_uploads": verified_uploads,
        "duplicate_remote_names": duplicate_remote_names,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def _find_deliverable(
    deliverables_dir: Path | None,
    filename: str,
    *,
    relpath: str = "",
    expected_sha: str = "",
) -> Path | None:
    if deliverables_dir is None or not deliverables_dir.is_dir():
        return None
    root = deliverables_dir.expanduser().resolve()
    if relpath:
        direct = (root / relpath).resolve()
        if direct.is_relative_to(root) and direct.is_file():
            return direct
    matches = sorted(
        candidate.resolve()
        for candidate in root.rglob(filename)
        if candidate.is_file() and candidate.name == filename
    )
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    if expected_sha:
        for candidate in matches:
            if _sha256_file(candidate) == expected_sha:
                return candidate
    return matches[0]


def _resolve_reconcile_dest_path(
    dest_base: Path,
    *,
    module_sub: str,
    op_id: str,
    filename: str,
    relpath: str,
    actual_sha: str,
    planned_dest_hashes: dict[Path, str],
) -> tuple[Path, str]:
    default_dst = (dest_base / module_sub / filename).resolve()
    existing_conflict = (default_dst.exists() and _sha256_file(default_dst) != actual_sha) or (
        default_dst in planned_dest_hashes and planned_dest_hashes[default_dst] != actual_sha
    )
    if not existing_conflict:
        planned_dest_hashes[default_dst] = actual_sha
        return default_dst, ""
    if not relpath:
        return default_dst, f"Destination deliverable already exists with different bytes: {default_dst}"
    scoped_dst = (dest_base / module_sub / op_id / filename).resolve()
    if (scoped_dst.exists() and _sha256_file(scoped_dst) != actual_sha) or (
        scoped_dst in planned_dest_hashes and planned_dest_hashes[scoped_dst] != actual_sha
    ):
        return scoped_dst, f"Operation-scoped deliverable destination already exists with different bytes: {scoped_dst}"
    planned_dest_hashes[scoped_dst] = actual_sha
    return scoped_dst, ""


def _plan_reconcile(
    *,
    ops: list[tuple[Path, dict[str, Any]]],
    t_appdata: Path,
    h_root: Path,
    deliverables_dir: Path | None,
    dest_base: Path,
    apply: bool,
    honorarios_repo: Path | None,
    allow_synthetic: bool,
) -> dict[str, Any]:
    state_file = t_appdata / "cloud_ops_reconciled.json"
    prior_state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
    reconciled_ids = set(prior_state.get("reconciled_operation_ids") or [])

    conflicts: list[str] = []
    already_reconciled: list[str] = []
    pending_translate_rows: list[dict[str, Any]] = []
    pending_dup: list[dict[str, Any]] = []
    pending_log: list[dict[str, Any]] = []
    pending_op_ids: list[str] = []
    deliverable_copies: list[tuple[Path, Path]] = []
    planned_dest_hashes: dict[Path, str] = {}

    for _op_path, payload in ops:
        op_id = str(payload["operation_id"])
        if op_id in reconciled_ids:
            already_reconciled.append(op_id)
            continue
        if not allow_synthetic and _op_is_synthetic(payload):
            conflicts.append(
                f"Refusing to reconcile synthetic test operation '{op_id}' into production ledgers "
                "(pass --allow-synthetic only in isolated test environments)."
            )
            continue
        pending_op_ids.append(op_id)

        if payload["module"] == "translate":
            row = dict(payload.get("reconciled_job_row") or {})
            filename = str(payload.get("output_docx_filename") or "").strip()
            relpath = str(payload.get("output_docx_relpath") or "").strip()
            expected_sha = str(payload.get("output_docx_sha256") or "").strip()
            resolved_deliverables = deliverables_dir.expanduser().resolve() if deliverables_dir else None
            src_file = _find_deliverable(
                resolved_deliverables,
                filename,
                relpath=relpath,
                expected_sha=expected_sha,
            )
            if resolved_deliverables is not None and filename and src_file is None:
                conflicts.append(f"Missing Translate deliverable '{filename}' expected by {op_id} in {resolved_deliverables}.")
                continue
            if src_file is not None:
                actual_sha = _sha256_file(src_file)
                if expected_sha and actual_sha != expected_sha:
                    conflicts.append(f"Translate deliverable SHA-256 mismatch for {filename} ({op_id}).")
                    continue
                dst_file, dest_err = _resolve_reconcile_dest_path(
                    dest_base,
                    module_sub="translate",
                    op_id=op_id,
                    filename=filename,
                    relpath=relpath,
                    actual_sha=actual_sha,
                    planned_dest_hashes=planned_dest_hashes,
                )
                if dest_err:
                    conflicts.append(dest_err)
                    continue
                deliverable_copies.append((src_file, dst_file))
                row["output_docx_path"] = str(dst_file)
            pending_translate_rows.append(row)

        elif payload["module"] == "honorarios":
            stage = str(payload.get("cloud_delivery_stage") or "").strip().lower()
            if stage == "sent":
                conflicts.append(f"Operation {op_id} illegally claims cloud_delivery_stage='sent'.")
                continue
            if stage == "manual_sent" and not (
                payload.get("action") == "status_update" and payload.get("user_confirmed_sent") is True
            ):
                conflicts.append(
                    f"Operation {op_id} claims cloud_delivery_stage='manual_sent' without explicit user confirmation."
                )
                continue
            if stage == "verified_sent":
                sent_hashes = payload.get("sent_attachment_sha256")
                valid_hashes = (
                    isinstance(sent_hashes, list)
                    and len(sent_hashes) > 0
                    and all(_SHA256_HEX_RE.fullmatch(str(h or "")) for h in sent_hashes)
                )
                if not (
                    payload.get("action") == "status_update"
                    and payload.get("verification_method") == "gmail_sent_exact_attachments"
                    and str(payload.get("sent_message_id") or "").strip()
                    and valid_hashes
                ):
                    conflicts.append(
                        f"Operation {op_id} claims cloud_delivery_stage='verified_sent' without exact Gmail attachment proof."
                    )
                    continue
            resolved_deliverables = deliverables_dir.expanduser().resolve() if deliverables_dir else None
            hon_dest_by_name: dict[str, str] = {}
            hon_dest_by_sha: dict[str, str] = {}
            hon_deliv_error = False
            for d_entry in payload.get("deliverables") or []:
                filename = str(d_entry.get("filename") or "").strip()
                relpath = str(d_entry.get("relpath") or "").strip()
                expected_sha = str(d_entry.get("sha256") or "").strip()
                src_file = _find_deliverable(
                    resolved_deliverables,
                    filename,
                    relpath=relpath,
                    expected_sha=expected_sha,
                )
                if resolved_deliverables is not None and filename and src_file is None:
                    conflicts.append(f"Missing Honorários deliverable '{filename}' expected by {op_id} in {resolved_deliverables}.")
                    hon_deliv_error = True
                    continue
                if src_file is not None:
                    actual_sha = _sha256_file(src_file)
                    if expected_sha and actual_sha != expected_sha:
                        conflicts.append(f"Honorários deliverable SHA-256 mismatch for {filename} ({op_id}).")
                        hon_deliv_error = True
                        continue
                    dst_file, dest_err = _resolve_reconcile_dest_path(
                        dest_base,
                        module_sub="honorarios",
                        op_id=op_id,
                        filename=filename,
                        relpath=relpath,
                        actual_sha=actual_sha,
                        planned_dest_hashes=planned_dest_hashes,
                    )
                    if dest_err:
                        conflicts.append(dest_err)
                        hon_deliv_error = True
                        continue
                    deliverable_copies.append((src_file, dst_file))
                    hon_dest_by_name[filename] = str(dst_file)
                    hon_dest_by_sha[actual_sha] = str(dst_file)
            if hon_deliv_error:
                continue

            is_status_only = (payload.get("action") == "status_update") or not (payload.get("deliverables") or [])

            def _rewritten_hon_pdf(raw_pdf: Any, *, pdf_sha: Any = "") -> str:
                bname = Path(str(raw_pdf)).name
                sha_norm = str(pdf_sha or "").strip().lower()
                if bname in hon_dest_by_name:
                    return hon_dest_by_name[bname]
                if sha_norm and sha_norm in hon_dest_by_sha:
                    return hon_dest_by_sha[sha_norm]
                if is_status_only:
                    return ""
                return str(dest_base / "honorarios" / bname)

            for entry in payload.get("duplicate_index_entries") or []:
                e = dict(entry)
                if e.get("pdf"):
                    rewritten = _rewritten_hon_pdf(e["pdf"], pdf_sha=e.get("pdf_sha256"))
                    if rewritten:
                        e["pdf"] = rewritten
                    else:
                        e.pop("pdf", None)
                pending_dup.append(e)
            for entry in payload.get("draft_log_entries") or []:
                e = dict(entry)
                if e.get("pdf"):
                    rewritten = _rewritten_hon_pdf(e["pdf"], pdf_sha=e.get("pdf_sha256"))
                    if rewritten:
                        e["pdf"] = rewritten
                    else:
                        e.pop("pdf", None)
                if isinstance(e.get("underlying_requests"), list):
                    rewritten_subs: list[Any] = []
                    for sub_req in e["underlying_requests"]:
                        if isinstance(sub_req, Mapping):
                            sr = dict(sub_req)
                            if sr.get("pdf"):
                                rewritten_sub = _rewritten_hon_pdf(sr["pdf"], pdf_sha=sr.get("pdf_sha256") or e.get("pdf_sha256"))
                                if rewritten_sub:
                                    sr["pdf"] = rewritten_sub
                                else:
                                    sr.pop("pdf", None)
                            rewritten_subs.append(sr)
                        else:
                            rewritten_subs.append(sub_req)
                    e["underlying_requests"] = rewritten_subs
                pending_log.append(e)

    pending_set = set(pending_op_ids)
    if apply and deliverables_dir is None and any(
        str(payload.get("operation_id") or "") in pending_set
        and (
            (payload.get("module") == "translate" and str(payload.get("output_docx_filename") or "").strip())
            or (payload.get("module") == "honorarios" and bool(payload.get("deliverables") or []))
        )
        for _op_path, payload in ops
    ):
        conflicts.append("--deliverables-dir is required when applying operations that reference deliverables.")

    merged_dup: list[dict[str, Any]] | None = None
    merged_log: list[dict[str, Any]] | None = None
    if pending_dup or pending_log:
        try:
            merged_dup, merged_log = _merge_honorarios_ledger_files(
                honorarios_root=h_root,
                incoming_dup=pending_dup,
                incoming_log=pending_log,
                honorarios_repo=honorarios_repo,
            )
        except Exception as exc:
            conflicts.append(f"Honorários merge conflict: {exc}")

    db_path = t_appdata / "job_log.sqlite3"
    if db_path.is_file() and pending_translate_rows:
        with closing(open_job_log(db_path)) as conn:
            for row in pending_translate_rows:
                run_id = str(row.get("run_id") or "").strip()
                lang = str(row.get("target_lang") or row.get("lang") or "").strip()
                if run_id and lang:
                    existing = conn.execute(
                        "SELECT id, word_count, pages FROM job_runs WHERE run_id = ? AND target_lang = ? ORDER BY id DESC LIMIT 1",
                        (run_id, lang),
                    ).fetchone()
                    if existing is not None and (
                        int(existing["word_count"] or 0) != int(row.get("word_count") or 0)
                        or int(existing["pages"] or 0) != int(row.get("pages") or 0)
                    ):
                        conflicts.append(f"Translate job_runs conflict for run_id={run_id} lang={lang}.")

    result: dict[str, Any] = {
        "status": "conflict" if conflicts else ("applied" if apply else "dry_run"),
        "applied": bool(apply and not conflicts),
        "ops_scanned": len(ops),
        "pending_ops": len(pending_op_ids),
        "pending_operation_ids": pending_op_ids,
        "already_reconciled_count": len(already_reconciled),
        "translate_rows_pending": len(pending_translate_rows),
        "honorarios_duplicate_entries_pending": len(pending_dup),
        "honorarios_draft_log_entries_pending": len(pending_log),
        "deliverables_to_copy": [str(dst) for _, dst in deliverable_copies],
        "conflicts": conflicts,
    }
    return {
        "result": result,
        "state_file": state_file,
        "reconciled_ids": reconciled_ids,
        "pending_op_ids": pending_op_ids,
        "pending_translate_rows": pending_translate_rows,
        "pending_dup": pending_dup,
        "pending_log": pending_log,
        "merged_dup": merged_dup,
        "merged_log": merged_log,
        "deliverable_copies": deliverable_copies,
        "db_path": db_path,
    }


def reconcile_return(
    *,
    ops_dir: Path,
    key_material: str,
    translate_appdata_dir: Path,
    honorarios_root: Path,
    deliverables_dir: Path | None = None,
    deliverables_dest: Path | None = None,
    apply: bool = False,
    honorarios_repo: Path | None = None,
    allow_synthetic: bool = False,
) -> dict[str, Any]:
    """Safely and idempotently reconcile cloud operations back into canonical Windows storage."""
    ops = _load_op_records(ops_dir.expanduser().resolve(), key_material=key_material)
    t_appdata = translate_appdata_dir.expanduser().resolve()
    h_root = honorarios_root.expanduser().resolve()
    dest_base = (deliverables_dest or (t_appdata / "cloud_deliverables")).expanduser().resolve()

    if not apply:
        return _plan_reconcile(
            ops=ops,
            t_appdata=t_appdata,
            h_root=h_root,
            deliverables_dir=deliverables_dir,
            dest_base=dest_base,
            apply=False,
            honorarios_repo=honorarios_repo,
            allow_synthetic=allow_synthetic,
        )["result"]

    with _reconcile_file_lock(t_appdata / ".cloud_ops_reconcile.lock"):
        plan = _plan_reconcile(
            ops=ops,
            t_appdata=t_appdata,
            h_root=h_root,
            deliverables_dir=deliverables_dir,
            dest_base=dest_base,
            apply=True,
            honorarios_repo=honorarios_repo,
            allow_synthetic=allow_synthetic,
        )
        result = plan["result"]
        if plan["result"]["conflicts"]:
            return result

        db_path: Path = plan["db_path"]
        safety_dir = t_appdata / "pre_reconcile_backups" / _utc_stamp()
        safety_dir.mkdir(parents=True, exist_ok=True)
        if db_path.is_file():
            shutil.copy2(db_path, safety_dir / "job_log.sqlite3")
        for name in ("duplicate-index.json", "gmail-draft-log.json"):
            src_ledger = h_root / "data" / name
            if src_ledger.is_file():
                shutil.copy2(src_ledger, safety_dir / name)

        for src_file, dst_file in plan["deliverable_copies"]:
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            if not dst_file.exists():
                tmp_dst = dst_file.with_name(f".{dst_file.name}.{secrets.token_hex(4)}.tmp")
                try:
                    shutil.copy2(src_file, tmp_dst)
                    os.replace(tmp_dst, dst_file)
                finally:
                    if tmp_dst.exists():
                        tmp_dst.unlink(missing_ok=True)

        inserted_rows = 0
        pending_translate_rows = plan["pending_translate_rows"]
        if pending_translate_rows:
            with closing(open_job_log(db_path)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for row in pending_translate_rows:
                        if _insert_job_row_dedup(conn, row):
                            inserted_rows += 1
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

        if plan["merged_dup"] is not None and plan["merged_log"] is not None:
            ok, _, reason = _ensure_honorarios_importable(honorarios_repo)
            if not ok:
                raise CloudOpsError(f"Honorários repository unavailable during apply ({reason}).")
            from honorarios_app.backup import runtime_lock
            from scripts.state_store import atomic_write_json as h_atomic_write_json

            dup_target = h_root / "data" / "duplicate-index.json"
            log_target = h_root / "data" / "gmail-draft-log.json"
            with runtime_lock(log_target):
                merged_dup_locked, merged_log_locked = _merge_honorarios_ledger_files(
                    honorarios_root=h_root,
                    incoming_dup=plan["pending_dup"],
                    incoming_log=plan["pending_log"],
                    honorarios_repo=honorarios_repo,
                )
                h_atomic_write_json(dup_target, merged_dup_locked)
                h_atomic_write_json(log_target, merged_log_locked)

        new_reconciled = sorted(plan["reconciled_ids"] | set(plan["pending_op_ids"]))
        _atomic_write_json(
            plan["state_file"],
            {
                "schema_version": 1,
                "updated_at": _utc_now_iso(),
                "reconciled_operation_ids": new_reconciled,
            },
        )
        result["translate_rows_inserted"] = inserted_rows
        result["safety_backup_dir"] = str(safety_dir)
        return result


def _run_gmail(
    args: list[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess[str]:
    """Execute a strictly allowlisted draft-only / read-only `gmail` CLI command."""
    if not args:
        raise CloudOpsError("Gmail CLI arguments cannot be empty.")
    ns = str(args[0] or "").strip().lower()
    subcmd = str(args[1] or "").strip().lower() if len(args) > 1 else ""
    allowed = (
        (ns == "readonly" and subcmd in _GMAIL_ALLOWED_READONLY)
        or (ns == "mutate" and subcmd == "create-draft")
        or (ns == "auth" and subcmd == "status")
    )
    if not allowed:
        raise CloudOpsError(
            f"Forbidden Gmail CLI operation under LegalPDF draft-only policy: {' '.join(str(x) for x in args[:2])}."
        )

    exe = shutil.which("gmail")
    if not exe:
        for candidate in (
            Path("/opt/antigravity/bin/gmail"),
            Path.home() / ".gemini" / "antigravity" / "bin" / "gmail",
        ):
            if candidate.is_file():
                exe = str(candidate)
                break
    if not exe:
        raise CloudOpsError("Antigravity `gmail` CLI is not installed or not on PATH.")

    cmd = [exe, "--legacy-mode", "banned", *args]
    child_env = {**os.environ, "AGY_UNATTENDED": "1"}
    max_attempts = 1 if ns == "mutate" else 3
    last_proc: subprocess.CompletedProcess[str] | None = None
    for attempt in range(max_attempts):
        try:
            last_proc = runner(cmd, capture_output=True, text=True, check=False, timeout=60, env=child_env)
        except subprocess.TimeoutExpired as exc:
            if ns == "mutate" or attempt == max_attempts - 1:
                raise CloudOpsError(
                    f"Gmail CLI command timed out after {attempt + 1} attempt(s) "
                    f"(no retry for mutating commands): {' '.join(str(x) for x in args[:2])}"
                ) from exc
            sleep_fn(float(1 << attempt))
            continue
        if last_proc.returncode == 0:
            return last_proc
        err_text = f"{last_proc.stderr or ''}\n{last_proc.stdout or ''}".lower()
        transient = any(tok in err_text for tok in ("ratelimitexceeded", "quota exceeded", " 429", " 500", " 502", " 503", " 504"))
        if not transient or attempt == max_attempts - 1:
            return last_proc
        sleep_fn(float(1 << attempt))
    assert last_proc is not None
    return last_proc


def _decode_rfc2047(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return str(make_header(decode_header(re.sub(r"\r?\n[ \t]+", " ", text)))).strip()
    except (ValueError, LookupError):
        return text


def _normalize_email_set(raw: Any) -> tuple[str, ...]:
    text = str(raw or "").strip()
    if not text:
        return ()
    parsed = [addr.strip().casefold() for _, addr in getaddresses([text]) if "@" in addr]
    if parsed:
        return tuple(sorted(set(parsed)))
    return tuple(sorted({part.strip().casefold() for part in text.split(",") if "@" in part}))


def _normalize_subject_text(raw: Any) -> str:
    return " ".join(_decode_rfc2047(raw).split()).casefold()


def _parse_gmail_json(stdout: str) -> Any | None:
    raw = str(stdout or "").strip()
    if not raw:
        return None
    if raw[0] in {"{", "["}:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None
    return None


def _parse_gmail_headers(payload: Mapping[str, Any]) -> dict[str, str]:
    headers_obj = payload.get("headers")
    result: dict[str, str] = {}
    if isinstance(headers_obj, list):
        for row in headers_obj:
            if isinstance(row, Mapping):
                name = str(row.get("name") or "").strip().casefold()
                if name and name not in result:
                    result[name] = _decode_rfc2047(row.get("value"))
    elif isinstance(headers_obj, Mapping):
        for key, value in headers_obj.items():
            name = str(key or "").strip().casefold()
            if name:
                result[name] = _decode_rfc2047(value)
    return result


def _extract_gmail_attachments(msg_obj: Mapping[str, Any]) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    payload = msg_obj.get("payload")
    if isinstance(payload, Mapping):
        stack: list[Mapping[str, Any]] = [payload]
        seen = 0
        while stack and seen < 256:
            part = stack.pop()
            seen += 1
            children = part.get("parts") or []
            if isinstance(children, list) and children:
                stack.extend(child for child in reversed(children) if isinstance(child, Mapping))
            filename = str(part.get("filename") or "").strip()
            p_headers = _parse_gmail_headers(part)
            disp = p_headers.get("content-disposition", "").casefold()
            if filename or disp.startswith("attachment"):
                body = part.get("body") if isinstance(part.get("body"), Mapping) else {}
                att_id = str(body.get("attachmentId") or part.get("attachmentId") or "").strip()
                part_id = str(part.get("partId") or part.get("part_id") or "").strip()
                mime = str(part.get("mimeType") or "").strip()
                size = int(body.get("size") or part.get("size") or 0)
                inline_data = str(body.get("data") or "")
                suffix = Path(filename).suffix.lower() if filename else ""
                collected.append(
                    {
                        "filename": filename,
                        "attachment_id": att_id,
                        "part_id": part_id,
                        "attachment_index": len(collected),
                        "mime_type": mime,
                        "size": size,
                        "is_translatable": suffix in _GMAIL_TRANSLATABLE_SUFFIXES,
                        "inline_data_b64": inline_data,
                    }
                )

    raw_flat = msg_obj.get("attachments")
    if isinstance(raw_flat, list) and not collected:
        for item in raw_flat:
            if not isinstance(item, Mapping):
                continue
            fname = str(item.get("filename") or item.get("name") or "").strip()
            att_id = str(item.get("attachmentId") or item.get("attachment_id") or item.get("id") or "").strip()
            part_id = str(item.get("partId") or item.get("part_id") or "").strip()
            mime = str(item.get("mimeType") or item.get("mime_type") or "").strip()
            size = int(item.get("size") or 0)
            if fname or att_id:
                suffix = Path(fname).suffix.lower() if fname else ""
                collected.append(
                    {
                        "filename": fname,
                        "attachment_id": att_id,
                        "part_id": part_id,
                        "attachment_index": len(collected),
                        "mime_type": mime,
                        "size": size,
                        "is_translatable": suffix in _GMAIL_TRANSLATABLE_SUFFIXES,
                        "inline_data_b64": str(item.get("data") or ""),
                    }
                )
    return collected


def _public_attachment_meta(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "filename": str(item.get("filename") or ""),
        "attachment_id": str(item.get("attachment_id") or ""),
        "part_id": str(item.get("part_id") or ""),
        "attachment_index": int(item.get("attachment_index") or 0),
        "mime_type": str(item.get("mime_type") or ""),
        "size": int(item.get("size") or 0),
        "is_translatable": bool(item.get("is_translatable")),
    }


def _extract_gmail_message_body_text(msg_obj: Mapping[str, Any]) -> str:
    payload = msg_obj.get("payload")
    if isinstance(payload, Mapping):
        stack: list[Mapping[str, Any]] = [payload]
        seen = 0
        plain_chunks: list[str] = []
        while stack and seen < 256:
            part = stack.pop()
            seen += 1
            children = part.get("parts") or []
            if isinstance(children, list) and children:
                stack.extend(child for child in reversed(children) if isinstance(child, Mapping))
            mime = str(part.get("mimeType") or "").strip().casefold()
            fname = str(part.get("filename") or "").strip()
            if not fname and mime in {"text/plain", ""}:
                body = part.get("body") if isinstance(part.get("body"), Mapping) else {}
                raw_b64 = str(body.get("data") or "").strip()
                if raw_b64:
                    try:
                        decoded = base64.b64decode(raw_b64 + "=" * (-len(raw_b64) % 4), altchars=b"-_")
                        plain_chunks.append(decoded.decode("utf-8", errors="replace"))
                    except (ValueError, binascii.Error):
                        pass
        if plain_chunks:
            return "\n".join(plain_chunks)
    if msg_obj.get("body_text"):
        return str(msg_obj.get("body_text") or "")
    return ""


def _extract_gmail_message_meta(msg_obj: Mapping[str, Any], *, include_inline_data: bool = False) -> dict[str, Any]:
    payload = msg_obj.get("payload") if isinstance(msg_obj.get("payload"), Mapping) else {}
    headers = _parse_gmail_headers(payload)
    labels_raw = msg_obj.get("labelIds") if isinstance(msg_obj.get("labelIds"), list) else msg_obj.get("labels")
    labels = [str(label) for label in (labels_raw or []) if str(label or "").strip()]
    raw_atts = _extract_gmail_attachments(msg_obj)
    attachments = raw_atts if include_inline_data else [_public_attachment_meta(att) for att in raw_atts]
    meta: dict[str, Any] = {
        "message_id": str(msg_obj.get("id") or msg_obj.get("message_id") or msg_obj.get("messageId") or "").strip(),
        "thread_id": str(msg_obj.get("threadId") or msg_obj.get("thread_id") or "").strip(),
        "labels": labels,
        "internal_date": str(msg_obj.get("internalDate") or msg_obj.get("internal_date") or "").strip(),
        "from": _decode_rfc2047(headers.get("from") or msg_obj.get("from") or ""),
        "reply_to": _decode_rfc2047(headers.get("reply-to") or msg_obj.get("reply_to") or msg_obj.get("replyTo") or ""),
        "to": _decode_rfc2047(headers.get("to") or msg_obj.get("to") or ""),
        "cc": _decode_rfc2047(headers.get("cc") or msg_obj.get("cc") or ""),
        "bcc": _decode_rfc2047(headers.get("bcc") or msg_obj.get("bcc") or ""),
        "subject": _decode_rfc2047(headers.get("subject") or msg_obj.get("subject") or ""),
        "date": _decode_rfc2047(headers.get("date") or msg_obj.get("date") or ""),
        "attachments": attachments,
    }
    if include_inline_data:
        meta["body_text"] = _extract_gmail_message_body_text(msg_obj)
    return meta


def _extract_search_message_ids(stdout: str) -> list[str]:
    parsed = _parse_gmail_json(stdout)
    rows: list[Any] = []
    if isinstance(parsed, dict):
        for key in ("messages", "results", "items"):
            if isinstance(parsed.get(key), list):
                rows = parsed[key]
                break
    elif isinstance(parsed, list):
        rows = parsed
    ids: list[str] = []
    seen: set[str] = set()
    for row in rows:
        mid = str(row.get("id") or row.get("message_id") or row.get("messageId") or "").strip() if isinstance(row, Mapping) else str(row or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            ids.append(mid)
    if ids or parsed is not None:
        return ids
    for line in str(stdout or "").splitlines():
        m = re.search(r"\b(?:ID|id):\s*([A-Za-z0-9_-]{6,})\b", line) or re.match(r"^\s*([A-Za-z0-9_-]{10,})\b", line)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            ids.append(m.group(1))
    return ids


def _extract_draft_list_ids(stdout: str) -> list[str]:
    parsed = _parse_gmail_json(stdout)
    rows: list[Any] = []
    if isinstance(parsed, dict):
        for key in ("drafts", "results", "items"):
            if isinstance(parsed.get(key), list):
                rows = parsed[key]
                break
    elif isinstance(parsed, list):
        rows = parsed
    ids: list[str] = []
    seen: set[str] = set()
    for row in rows:
        did = str(row.get("id") or row.get("draft_id") or row.get("draftId") or "").strip() if isinstance(row, Mapping) else str(row or "").strip()
        if did and did not in seen:
            seen.add(did)
            ids.append(did)
    if ids or parsed is not None:
        return ids
    for line in str(stdout or "").splitlines():
        m = re.search(r"\b(r[-A-Za-z0-9_]{3,})\b", line)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            ids.append(m.group(1))
    return ids


def _extract_created_draft_ids(stdout: str) -> dict[str, str]:
    parsed = _parse_gmail_json(stdout)
    if isinstance(parsed, Mapping):
        msg = parsed.get("message") if isinstance(parsed.get("message"), Mapping) else {}
        return {
            "draft_id": str(parsed.get("draft_id") or parsed.get("draftId") or parsed.get("id") or "").strip(),
            "message_id": str(parsed.get("message_id") or parsed.get("messageId") or msg.get("id") or "").strip(),
            "thread_id": str(parsed.get("thread_id") or parsed.get("threadId") or msg.get("threadId") or msg.get("thread_id") or "").strip(),
        }
    text = str(stdout or "")
    draft_match = re.search(r"(?:draft\s*id|draft_id|created draft[^:\n]*|id)\s*[:=]\s*([A-Za-z0-9_:-]+)", text, re.IGNORECASE)
    msg_match = re.search(r"(?:message\s*id|message_id)\s*[:=]\s*([A-Za-z0-9_:-]+)", text, re.IGNORECASE)
    thread_match = re.search(r"(?:thread\s*id|thread_id)\s*[:=]\s*([A-Za-z0-9_:-]+)", text, re.IGNORECASE)
    return {
        "draft_id": draft_match.group(1).strip() if draft_match else "",
        "message_id": msg_match.group(1).strip() if msg_match else "",
        "thread_id": thread_match.group(1).strip() if thread_match else "",
    }


def _extract_gmail_draft_details(draft_obj: Mapping[str, Any], *, include_inline_data: bool = False) -> dict[str, Any]:
    msg = draft_obj.get("message") if isinstance(draft_obj.get("message"), Mapping) else draft_obj
    meta = _extract_gmail_message_meta(msg, include_inline_data=include_inline_data)
    draft_id = str(draft_obj.get("id") or draft_obj.get("draft_id") or draft_obj.get("draftId") or "").strip()
    if not meta["to"] and draft_obj.get("to"):
        meta["to"] = _decode_rfc2047(draft_obj.get("to"))
    if not meta["subject"] and draft_obj.get("subject"):
        meta["subject"] = _decode_rfc2047(draft_obj.get("subject"))
    if not meta["thread_id"] and (draft_obj.get("threadId") or draft_obj.get("thread_id")):
        meta["thread_id"] = str(draft_obj.get("threadId") or draft_obj.get("thread_id") or "").strip()
    if not meta["attachments"] and isinstance(draft_obj.get("attachments"), list):
        raw_atts = _extract_gmail_attachments(draft_obj)
        meta["attachments"] = raw_atts if include_inline_data else [_public_attachment_meta(att) for att in raw_atts]
    return {"draft_id": draft_id, **meta}


def _cloud_draft_index_path(runtime_dir: Path | None) -> Path | None:
    if runtime_dir is None:
        return None
    return runtime_dir.expanduser().resolve() / "meta" / _CLOUD_DRAFT_INDEX_FILENAME


def _load_cloud_draft_index(runtime_dir: Path | None) -> dict[str, dict[str, Any]]:
    path = _cloud_draft_index_path(runtime_dir)
    if path is None or not path.is_file():
        return {}
    data = _load_json_dict(path)
    entries = data.get("drafts") if isinstance(data.get("drafts"), dict) else data
    if not isinstance(entries, dict):
        return {}
    return {str(k): dict(v) for k, v in entries.items() if str(k) and isinstance(v, Mapping)}


def _record_cloud_draft_index(
    runtime_dir: Path | None,
    *,
    kind: str,
    draft_id: str,
    message_id: str,
    thread_id: str,
    source_message_id: str = "",
    to: str,
    subject: str,
    body_text: str,
    attachments: list[Path],
    operation_id: str = "",
    ops_dir: Path | None = None,
    key_material: str | None = None,
) -> None:
    path = _cloud_draft_index_path(runtime_dir)
    if not draft_id:
        return
    entry = {
        "kind": kind,
        "draft_id": draft_id,
        "message_id": message_id,
        "thread_id": thread_id,
        "source_message_id": source_message_id,
        "to": to,
        "subject": subject,
        "body_sha256": _sha256_bytes(body_text.encode("utf-8")) if body_text else "",
        "attachments": [
            {"filename": p.name, "size": p.stat().st_size, "sha256": _sha256_file(p)}
            for p in attachments
        ],
        "operation_id": operation_id,
        "created_at": _utc_now_iso(),
    }
    if path is not None:
        index = _load_cloud_draft_index(runtime_dir)
        index[draft_id] = entry
        _atomic_write_json(path, {"schema_version": 1, "drafts": index})
        _chmod_owner_only(path)
    if ops_dir is not None and key_material:
        op_id = f"didx-{_utc_stamp()}-{secrets.token_hex(4)}"
        _write_op_record(
            ops_dir.expanduser().resolve(),
            {
                "schema_version": 1,
                "operation_id": op_id,
                "created_at": _utc_now_iso(),
                "module": "draft_index",
                "synthetic_test": _runtime_is_synthetic(runtime_dir) if runtime_dir is not None else False,
                "draft_index_entry": entry,
            },
            key_material=key_material,
        )


def _known_recorded_hashes_for_draft(runtime_dir: Path | None, draft_id: str) -> tuple[Counter[str], str]:
    """Return recorded (attachment_sha256 Counter, body_sha256) from cloud index + Honorários log."""
    att_hashes: Counter[str] = Counter()
    body_sha = ""
    index = _load_cloud_draft_index(runtime_dir)
    rec = index.get(draft_id)
    if isinstance(rec, Mapping):
        body_sha = str(rec.get("body_sha256") or "")
        for item in rec.get("attachments") or []:
            if isinstance(item, Mapping):
                h = str(item.get("sha256") or "").strip().lower()
                if _SHA256_HEX_RE.fullmatch(h):
                    att_hashes[h] += 1
        if att_hashes:
            return att_hashes, body_sha
    if runtime_dir is not None:
        log_path = runtime_dir.expanduser().resolve() / "honorarios" / "data" / "gmail-draft-log.json"
        if log_path.is_file():
            try:
                rows = json.loads(log_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                rows = []
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, Mapping) and str(row.get("draft_id") or "").strip() == draft_id:
                    _, h_list, _ = _record_expected_hashes_and_names(row)
                    for h in h_list:
                        att_hashes[h] += 1
                    break
    return att_hashes, body_sha


def _known_candidate_draft_ids(
    runtime_dir: Path | None,
    *,
    expected_attachments: list[Path],
    to: str = "",
    subject: str = "",
    thread_id: str = "",
    source_message_id: str = "",
    operation_id: str = "",
) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    expected_to_set = _normalize_email_set(to)
    expected_subj_norm = _normalize_subject_text(subject)
    expected_basenames = sorted(p.name.casefold() for p in expected_attachments)

    def _add(did: Any) -> None:
        d = str(did or "").strip()
        if d and not d.startswith("cloud-prepared-") and d not in seen:
            seen.add(d)
            ordered.append(d)

    for did, entry in _load_cloud_draft_index(runtime_dir).items():
        e_thread = str(entry.get("thread_id") or "").strip()
        e_src = str(entry.get("source_message_id") or "").strip()
        e_op = str(entry.get("operation_id") or "").strip()
        e_to = _normalize_email_set(entry.get("to") or "")
        e_subj = _normalize_subject_text(entry.get("subject") or "")
        e_basenames = sorted(
            str(att.get("filename") or "").strip().casefold()
            for att in (entry.get("attachments") or [])
            if isinstance(att, Mapping) and str(att.get("filename") or "").strip()
        )
        if (
            (operation_id and e_op == operation_id)
            or (thread_id and e_thread == thread_id and (e_basenames == expected_basenames or e_subj == expected_subj_norm))
            or (source_message_id and e_src == source_message_id and (e_basenames == expected_basenames or e_subj == expected_subj_norm))
            or (expected_to_set and expected_subj_norm and e_to == expected_to_set and e_subj == expected_subj_norm and e_basenames == expected_basenames)
        ):
            _add(did)

    if runtime_dir is not None:
        log_path = runtime_dir.expanduser().resolve() / "honorarios" / "data" / "gmail-draft-log.json"
        if log_path.is_file():
            try:
                rows = json.loads(log_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                rows = []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, Mapping):
                    continue
                if str(row.get("status") or "active").strip().lower() != "active":
                    continue
                r_to = _normalize_email_set(row.get("recipient") or row.get("recipient_email") or "")
                r_subj = _normalize_subject_text(row.get("subject") or "")
                _, _, r_names = _record_expected_hashes_and_names(row)
                r_basenames = sorted(name.casefold() for name in r_names)
                if (
                    expected_to_set
                    and r_to == expected_to_set
                    and r_basenames == expected_basenames
                    and (not r_subj or not expected_subj_norm or r_subj == expected_subj_norm)
                ):
                    _add(row.get("draft_id"))
    return ordered


def _verify_created_gmail_draft(
    *,
    draft_id: str,
    expected_attachments: list[Path],
    expected_to: str = "",
    expected_thread_id: str = "",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    if not draft_id:
        raise CloudOpsError("Gmail create-draft succeeded without returning a draft_id.")
    proc = _run_gmail(["readonly", "get-draft", draft_id, "--json"], runner=runner, sleep_fn=sleep_fn)
    if proc.returncode != 0:
        raise CloudOpsError(f"Unable to verify created Gmail draft '{draft_id}': {proc.stderr or proc.stdout}")
    parsed = _parse_gmail_json(proc.stdout)
    if not isinstance(parsed, Mapping):
        raise CloudOpsError(f"Gmail `readonly get-draft {draft_id} --json` returned unexpected non-JSON output.")
    details = _extract_gmail_draft_details(parsed, include_inline_data=True)
    labels_upper = {str(lbl).upper() for lbl in details["labels"]}
    if "SENT" in labels_upper:
        raise CloudOpsError(f"Gmail draft '{draft_id}' unexpectedly reports SENT label; refusing unverified draft.")
    if expected_to and (not details["to"] or _normalize_email_set(expected_to) != _normalize_email_set(details["to"])):
        raise CloudOpsError(f"Verified Gmail draft '{draft_id}' recipient mismatch.")
    if expected_thread_id and details["thread_id"] != expected_thread_id:
        raise CloudOpsError(
            f"Verified Gmail draft '{draft_id}' thread_id mismatch (expected {expected_thread_id}, got {details['thread_id']})."
        )
    actual_basenames = {Path(str(att.get("filename") or "")).name.casefold() for att in details["attachments"] if att.get("filename")}
    expected_basenames = [p.name for p in expected_attachments]
    missing = [name for name in expected_basenames if name.casefold() not in actual_basenames]
    if missing:
        raise CloudOpsError(
            f"Verified Gmail draft '{draft_id}' is missing expected attachment(s): {', '.join(missing)}."
        )
    return {
        **details,
        "attachments": [_public_attachment_meta(att) for att in details["attachments"]],
    }


def _download_draft_attachment_hashes(
    draft_details: Mapping[str, Any],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    sleep_fn: Callable[[float], None],
) -> Counter[str] | None:
    """Compute attachment SHA-256s when draft exposes inline payload or attachment_id; return None if unavailable."""
    raw_atts = draft_details.get("attachments") or []
    if not raw_atts:
        return Counter()
    hashes: Counter[str] = Counter()
    msg_id = str(draft_details.get("message_id") or "").strip()
    have_any_source = False
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        for idx, att in enumerate(raw_atts):
            inline_b64 = str(att.get("inline_data_b64") or "").strip()
            att_id = str(att.get("attachment_id") or "").strip()
            if inline_b64:
                have_any_source = True
                raw_bytes = base64.b64decode(inline_b64 + "=" * (-len(inline_b64) % 4), altchars=b"-_")
                hashes[_sha256_bytes(raw_bytes)] += 1
            elif att_id and msg_id:
                dest = tdp / f"att_{idx}.bin"
                dl = _run_gmail(
                    ["readonly", "download-attachment", msg_id, att_id, str(dest)],
                    runner=runner,
                    sleep_fn=sleep_fn,
                )
                if dl.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
                    have_any_source = True
                    hashes[_sha256_file(dest)] += 1
                else:
                    return None
            else:
                return None
    return hashes if have_any_source else None


def _inspect_existing_drafts(
    *,
    runtime_dir: Path | None = None,
    expected_attachments: list[Path],
    to: str = "",
    subject: str = "",
    thread_id: str = "",
    expected_body: str = "",
    source_message_id: str = "",
    operation_id: str = "",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str, dict[str, Any] | None, list[str]]:
    """Inspect existing active Gmail drafts via durable IDs first, then newest 50, verifying SHA-256 & material fields."""
    known_ids = _known_candidate_draft_ids(
        runtime_dir,
        expected_attachments=expected_attachments,
        to=to,
        subject=subject,
        thread_id=thread_id,
        source_message_id=source_message_id,
        operation_id=operation_id,
    )
    proc = _run_gmail(["readonly", "drafts", "--max", "50", "--json"], runner=runner, sleep_fn=sleep_fn)
    if proc.returncode != 0:
        raise CloudOpsError(f"`gmail readonly drafts` failed during duplicate check: {proc.stderr or proc.stdout}")
    listed_ids = _extract_draft_list_ids(proc.stdout)
    known_set = set(known_ids)
    draft_ids = list(dict.fromkeys([*known_ids, *listed_ids]))
    if not draft_ids:
        return "none", None, []

    expected_to_set = _normalize_email_set(to)
    expected_subj_norm = _normalize_subject_text(subject)
    expected_basenames = sorted(p.name.casefold() for p in expected_attachments)
    expected_hashes = Counter(_sha256_file(p) for p in expected_attachments)
    expected_sizes = sorted(p.stat().st_size for p in expected_attachments)
    expected_body_sha = _sha256_bytes(expected_body.encode("utf-8")) if expected_body else ""

    first_conflict: tuple[dict[str, Any], list[str]] | None = None
    for did in draft_ids:
        get_proc = _run_gmail(["readonly", "get-draft", did, "--json"], runner=runner, sleep_fn=sleep_fn)
        if get_proc.returncode != 0:
            continue
        parsed = _parse_gmail_json(get_proc.stdout)
        if not isinstance(parsed, Mapping):
            continue
        details = _extract_gmail_draft_details(parsed, include_inline_data=True)
        labels_upper = {str(lbl).upper() for lbl in details["labels"]}
        if "SENT" in labels_upper:
            continue
        if labels_upper and "DRAFT" not in labels_upper:
            continue

        draft_basenames = sorted(
            Path(str(att.get("filename") or "")).name.casefold()
            for att in details["attachments"]
            if att.get("filename")
        )
        same_thread = bool(thread_id and details["thread_id"] == thread_id)
        same_to = bool(expected_to_set and _normalize_email_set(details["to"]) == expected_to_set)
        same_subj = bool(expected_subj_norm and _normalize_subject_text(details["subject"]) == expected_subj_norm)
        same_basenames = draft_basenames == expected_basenames
        in_known = did in known_set

        # Determine if this draft is associated with the target correspondence/operation at all.
        # Unthreaded drafts sharing a generic court email/subject but completely different attachments
        # belong to different cases/dates and must not block one another.
        if thread_id:
            if not (same_thread or in_known or (same_to and same_subj and same_basenames)):
                continue
            if same_thread and not in_known and not same_basenames and not same_subj:
                continue
        else:
            if not (in_known or (same_to and same_subj and same_basenames) or (same_subj and same_basenames and not expected_to_set)):
                continue

        discrepancies: list[str] = []
        if expected_to_set and not same_to:
            discrepancies.append("recipient_mismatch")
        if thread_id and details["thread_id"] != thread_id:
            discrepancies.append("thread_mismatch")
        if expected_subj_norm and not same_subj:
            discrepancies.append("subject_mismatch")
        if not same_basenames:
            discrepancies.append("attachment_names_or_count_mismatch")

        # Size check when reported
        reported_sizes = [int(att.get("size") or 0) for att in details["attachments"]]
        if same_basenames and all(s > 0 for s in reported_sizes) and sorted(reported_sizes) != expected_sizes:
            discrepancies.append("attachment_size_mismatch")

        # Content SHA-256 check (downloaded/inline bytes first, then durable runtime index / draft log)
        downloaded_hashes = _download_draft_attachment_hashes(details, runner=runner, sleep_fn=sleep_fn)
        rec_att_hashes, rec_body_sha = _known_recorded_hashes_for_draft(runtime_dir, did)
        if downloaded_hashes is not None:
            if downloaded_hashes != expected_hashes:
                discrepancies.append("attachment_sha256_mismatch")
        elif rec_att_hashes:
            if rec_att_hashes != expected_hashes:
                discrepancies.append("attachment_sha256_mismatch")
        elif "attachment_names_or_count_mismatch" not in discrepancies:
            discrepancies.append("attachment_content_unverifiable")

        # Body comparison when either draft body or recorded body hash is available
        draft_body = str(details.get("body_text") or "")
        if expected_body:
            if draft_body:
                if draft_body.strip() != expected_body.strip():
                    discrepancies.append("body_mismatch")
            elif rec_body_sha and rec_body_sha != expected_body_sha:
                discrepancies.append("body_mismatch")

        clean_details = {
            **details,
            "attachments": [_public_attachment_meta(att) for att in details["attachments"]],
        }
        clean_details.pop("body_text", None)

        if not discrepancies:
            return "exact_match", clean_details, []
        if first_conflict is None:
            first_conflict = (clean_details, discrepancies)

    if first_conflict is not None:
        return "conflict", first_conflict[0], first_conflict[1]
    return "none", None, []


def _find_matching_existing_draft(
    *,
    expected_attachments: list[Path],
    to: str = "",
    subject: str = "",
    thread_id: str = "",
    runtime_dir: Path | None = None,
    expected_body: str = "",
    source_message_id: str = "",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    status, details, _discrepancies = _inspect_existing_drafts(
        runtime_dir=runtime_dir,
        expected_attachments=expected_attachments,
        to=to,
        subject=subject,
        thread_id=thread_id,
        expected_body=expected_body,
        source_message_id=source_message_id,
        runner=runner,
        sleep_fn=sleep_fn,
    )
    return details if status == "exact_match" else None


def _resolve_hydrated_translator_name(runtime_dir: Path) -> str:
    root = runtime_dir.expanduser().resolve()
    profile_file = root / "honorarios" / "config" / "profile.json"
    if profile_file.is_file():
        prof = _load_json_dict(profile_file)
        for key in ("translator_name", "name", "full_name"):
            val = str(prof.get(key) or "").strip()
            if val:
                return val
    profiles_file = root / "honorarios" / "config" / "profiles.local.json"
    if profiles_file.is_file():
        data = _load_json_dict(profiles_file)
        active_id = str(data.get("active_profile_id") or data.get("primary_profile_id") or "").strip()
        rows = data.get("profiles") if isinstance(data.get("profiles"), list) else []
        for row in rows:
            if isinstance(row, Mapping) and (not active_id or str(row.get("id") or "") == active_id):
                for key in ("translator_name", "name", "full_name"):
                    val = str(row.get(key) or "").strip()
                    if val:
                        return val
    t_settings = _load_json_dict(root / "appdata" / "LegalPDFTranslate" / "settings.json")
    primary_id = str(t_settings.get("primary_profile_id") or "").strip()
    for row in (t_settings.get("profiles") or []) if isinstance(t_settings.get("profiles"), list) else []:
        if isinstance(row, Mapping) and (not primary_id or str(row.get("id") or "") == primary_id):
            val = str(row.get("full_name") or row.get("name") or "").strip()
            if val:
                return val
    return ""


def _build_translate_reply_body(
    *,
    include_honorarios: bool,
    include_oath: bool,
    translator_name: str,
) -> str:
    second_line = (
        "Envio em anexo a tradução solicitada e o requerimento de honorários."
        if include_honorarios
        else "Envio em anexo a tradução solicitada."
    )
    lines = ["Bom dia,", "", second_line]
    if include_oath:
        lines.extend(["", "Junto também o termo de compromisso."])
    lines.extend(
        [
            "",
            "Estou à disposição para quaisquer esclarecimentos adicionais que se façam necessários.",
            "",
            "Atenciosamente,",
        ]
    )
    if str(translator_name or "").strip():
        lines.append(str(translator_name).strip())
    return "\n".join(lines) + "\n"


def _safe_attachment_filename(raw_name: str) -> str:
    candidate = Path(str(raw_name or "").replace("\\", "/")).name.strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", candidate).strip(". ")
    if not cleaned:
        raise CloudOpsError("Attachment filename is empty or invalid.")
    return cleaned


def gmail_intake_list(
    *,
    query: str = "has:attachment newer_than:14d",
    max_results: int = 10,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Search Gmail messages and return safe metadata plus translatable attachment info."""
    bounded_max = max(1, min(50, int(max_results)))
    search_args = ["readonly", "search", "--max", str(bounded_max), "--json", "--", str(query or "has:attachment newer_than:14d")]
    search_proc = _run_gmail(search_args, runner=runner, sleep_fn=sleep_fn)
    if search_proc.returncode != 0:
        raise CloudOpsError(f"`gmail readonly search` failed: {search_proc.stderr or search_proc.stdout}")
    msg_ids = _extract_search_message_ids(search_proc.stdout)
    messages: list[dict[str, Any]] = []
    for mid in msg_ids[:bounded_max]:
        get_proc = _run_gmail(["readonly", "get", mid, "--json"], runner=runner, sleep_fn=sleep_fn)
        if get_proc.returncode != 0:
            raise CloudOpsError(f"`gmail readonly get {mid}` failed: {get_proc.stderr or get_proc.stdout}")
        parsed = _parse_gmail_json(get_proc.stdout)
        if isinstance(parsed, Mapping):
            messages.append(_extract_gmail_message_meta(parsed))
    return {
        "status": "ok",
        "query": str(query),
        "count": len(messages),
        "messages": messages,
        "draft_only": True,
        "send_allowed": False,
    }


def _format_attachment_choices(attachments: list[Mapping[str, Any]]) -> str:
    return "; ".join(
        f"index={att.get('attachment_index', i)} name={att.get('filename') or '<unnamed>'} "
        f"part_id={att.get('part_id') or '-'} size={att.get('size', 0)} id={att.get('attachment_id') or '-'}"
        for i, att in enumerate(attachments)
    )


def gmail_download_attachment(
    *,
    runtime_dir: Path,
    message_id: str,
    attachment_id: str = "",
    filename: str = "",
    part_id: str = "",
    attachment_index: int | None = None,
    expected_size: int | None = None,
    outdir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Download a PDF or image attachment from a Gmail message into isolated session storage."""
    mid = str(message_id or "").strip()
    if not mid:
        raise CloudOpsError("message_id is required to download a Gmail attachment.")
    get_proc = _run_gmail(["readonly", "get", mid, "--json"], runner=runner, sleep_fn=sleep_fn)
    if get_proc.returncode != 0:
        raise CloudOpsError(f"`gmail readonly get {mid}` failed: {get_proc.stderr or get_proc.stdout}")
    parsed = _parse_gmail_json(get_proc.stdout)
    if not isinstance(parsed, Mapping):
        raise CloudOpsError(f"Gmail message '{mid}' returned non-JSON metadata.")
    meta = _extract_gmail_message_meta(parsed, include_inline_data=True)
    attachments = meta["attachments"]
    if not attachments:
        raise CloudOpsError(f"Gmail message '{mid}' contains no attachments.")

    req_att_id = str(attachment_id or "").strip()
    req_filename = str(filename or "").strip()
    req_part_id = str(part_id or "").strip()
    req_base = Path(req_filename.replace("\\", "/")).name.casefold() if req_filename else ""

    def _matches_optional_selectors(att: Mapping[str, Any], *, require_exact: bool = True) -> None:
        if req_base and Path(str(att.get("filename") or "").replace("\\", "/")).name.casefold() != req_base:
            if require_exact:
                raise CloudOpsError(
                    f"Clarification required: selected attachment '{att.get('filename')}' does not match requested filename '{req_filename}' on message '{mid}'."
                )
        if req_part_id and str(att.get("part_id") or "").strip() != req_part_id:
            if require_exact:
                raise CloudOpsError(
                    f"Clarification required: selected attachment part_id '{att.get('part_id')}' does not match requested part_id '{req_part_id}'."
                )
        if attachment_index is not None and int(att.get("attachment_index") or 0) != int(attachment_index):
            if require_exact:
                raise CloudOpsError(
                    f"Clarification required: selected attachment index {att.get('attachment_index')} does not match requested index {attachment_index}."
                )
        if expected_size is not None and int(att.get("size") or 0) > 0 and int(att.get("size") or 0) != int(expected_size):
            raise CloudOpsError(
                f"Clarification required: attachment size {att.get('size')} does not match expected_size {expected_size} on message '{mid}'."
            )

    selected: dict[str, Any] | None = None
    rotated_recovered = False

    # 1) Exact attachmentId takes highest precedence
    if req_att_id:
        id_matches = [a for a in attachments if a["attachment_id"] == req_att_id]
        if id_matches:
            if len(id_matches) > 1:
                narrowed = id_matches
                if req_part_id:
                    narrowed = [a for a in narrowed if str(a.get("part_id") or "") == req_part_id]
                if attachment_index is not None:
                    narrowed = [a for a in narrowed if int(a.get("attachment_index") or 0) == int(attachment_index)]
                if req_base:
                    narrowed = [a for a in narrowed if Path(a["filename"]).name.casefold() == req_base]
                if len(narrowed) != 1:
                    raise CloudOpsError(
                        f"Clarification required: multiple attachments share attachment_id '{req_att_id}' on '{mid}': "
                        f"{_format_attachment_choices(id_matches)}."
                    )
                selected = narrowed[0]
            else:
                selected = id_matches[0]
            _matches_optional_selectors(selected, require_exact=True)

    # 2) Exact MIME part_id
    if selected is None and req_part_id:
        part_matches = [a for a in attachments if str(a.get("part_id") or "").strip() == req_part_id]
        if not part_matches:
            raise CloudOpsError(
                f"Attachment part_id '{req_part_id}' not found on message '{mid}'. Available: {_format_attachment_choices(attachments)}."
            )
        if len(part_matches) > 1:
            raise CloudOpsError(
                f"Clarification required: multiple attachments share part_id '{req_part_id}' on '{mid}': {_format_attachment_choices(part_matches)}."
            )
        selected = part_matches[0]
        _matches_optional_selectors(selected, require_exact=True)
        if req_att_id:
            rotated_recovered = True

    # 3) Exact 0-based attachment_index
    if selected is None and attachment_index is not None:
        idx_matches = [a for a in attachments if int(a.get("attachment_index") or 0) == int(attachment_index)]
        if not idx_matches:
            raise CloudOpsError(
                f"Attachment index {attachment_index} out of range on message '{mid}'. Available: {_format_attachment_choices(attachments)}."
            )
        selected = idx_matches[0]
        _matches_optional_selectors(selected, require_exact=True)
        if req_att_id:
            rotated_recovered = True

    # 4) Filename resolution (refuse duplicate filenames instead of picking matches[0])
    if selected is None and req_base:
        name_matches = [
            a for a in attachments if a["filename"] and Path(a["filename"].replace("\\", "/")).name.casefold() == req_base
        ]
        if not name_matches:
            raise CloudOpsError(f"Attachment filename '{req_filename}' not found on message '{mid}'.")
        if len(name_matches) > 1 and expected_size is not None:
            size_matches = [a for a in name_matches if int(a.get("size") or 0) == int(expected_size)]
            if len(size_matches) == 1:
                name_matches = size_matches
        if len(name_matches) > 1:
            raise CloudOpsError(
                f"Clarification required: multiple attachments on '{mid}' share filename '{req_filename}' "
                f"({_format_attachment_choices(name_matches)}). Specify --attachment-id, --part-id, or --attachment-index."
            )
        selected = name_matches[0]
        if expected_size is not None and int(selected.get("size") or 0) > 0 and int(selected.get("size") or 0) != int(expected_size):
            raise CloudOpsError(
                f"Clarification required: attachment '{req_filename}' size {selected.get('size')} differs from expected_size {expected_size}."
            )
        if req_att_id:
            rotated_recovered = True

    # 5) Safe rotated/stale attachment_id OR automatic single-translatable selection
    if selected is None:
        if expected_size is not None:
            sized = [a for a in attachments if int(a.get("size") or 0) == int(expected_size)]
            if len(sized) == 1:
                selected = sized[0]
            elif len(sized) == 0:
                raise CloudOpsError(
                    f"Clarification required: no attachment on '{mid}' matches expected_size {expected_size} "
                    f"({_format_attachment_choices(attachments)})."
                )
            else:
                sized_translatable = [a for a in sized if a["is_translatable"]]
                if len(sized_translatable) == 1:
                    selected = sized_translatable[0]
        if selected is None and expected_size is None:
            translatable = [a for a in attachments if a["is_translatable"]]
            if len(translatable) == 1:
                selected = translatable[0]
            elif len(attachments) == 1:
                selected = attachments[0]
        if selected is None:
            translatable = [a for a in attachments if a["is_translatable"]]
            if req_att_id:
                raise CloudOpsError(
                    f"Clarification required: attachment_id '{req_att_id}' did not match any attachment on '{mid}' (likely rotated/stale) "
                    f"and multiple candidates exist ({_format_attachment_choices(attachments)}). Specify --attachment-id, --part-id, --attachment-index, or unique --filename."
                )
            if len(translatable) > 1:
                raise CloudOpsError(
                    f"Clarification required: multiple translatable attachments found on '{mid}' "
                    f"({_format_attachment_choices(translatable)}). Specify --filename, --part-id, --attachment-index, or --attachment-id."
                )
            raise CloudOpsError(
                f"Clarification required: multiple attachments found on '{mid}' "
                f"({_format_attachment_choices(attachments)}). Specify --filename, --part-id, --attachment-index, or --attachment-id."
            )
        if req_att_id:
            rotated_recovered = True

    default_ext = _MIME_TO_SUFFIX.get(str(selected.get("mime_type") or "").strip().casefold(), ".bin")
    fallback_stem = f"{mid}_part{selected.get('part_id') or selected.get('attachment_index', 0)}{default_ext}"
    safe_name = _safe_attachment_filename(selected["filename"] or fallback_stem)
    if outdir is None and selected["filename"]:
        dup_name_count = sum(
            1
            for a in attachments
            if a.get("filename") and _safe_attachment_filename(str(a["filename"])).casefold() == safe_name.casefold()
        )
        if dup_name_count > 1:
            suffix = Path(safe_name).suffix
            stem = Path(safe_name).stem
            part_tok = re.sub(r"[^A-Za-z0-9_-]", "", str(selected.get("part_id") or "")) or f"idx{selected.get('attachment_index', 0)}"
            safe_name = f"{stem}__part{part_tok}{suffix}"
    target_dir = (
        outdir.expanduser().resolve()
        if outdir is not None
        else (runtime_dir.expanduser().resolve() / "gmail_intake" / mid)
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    _chmod_owner_only(target_dir)
    dest = (target_dir / safe_name).resolve()
    if not dest.is_relative_to(target_dir):
        raise CloudOpsError("Attachment output path escaped target directory.")

    if selected["attachment_id"]:
        dl_proc = _run_gmail(
            ["readonly", "download-attachment", mid, selected["attachment_id"], str(dest)],
            runner=runner,
            sleep_fn=sleep_fn,
        )
        if dl_proc.returncode != 0 or not dest.is_file():
            raise CloudOpsError(f"`gmail readonly download-attachment` failed for '{safe_name}': {dl_proc.stderr or dl_proc.stdout}")
    elif selected.get("inline_data_b64"):
        raw_b64 = selected["inline_data_b64"]
        decoded = base64.b64decode(raw_b64 + "=" * (-len(raw_b64) % 4), altchars=b"-_")
        _atomic_write_bytes(dest, decoded)
    else:
        raise CloudOpsError(f"Selected attachment '{safe_name}' has neither attachment_id nor inline payload.")

    size_bytes = dest.stat().st_size
    if size_bytes <= 0:
        raise CloudOpsError(f"Downloaded attachment '{safe_name}' is empty.")
    _chmod_owner_only(dest)
    return {
        "status": "downloaded",
        "message_id": mid,
        "thread_id": meta["thread_id"],
        "from": meta["from"],
        "reply_to": meta["reply_to"],
        "to": meta["to"],
        "subject": meta["subject"],
        "date": meta["date"],
        "filename": safe_name,
        "attachment_id": selected["attachment_id"],
        "part_id": str(selected.get("part_id") or ""),
        "attachment_index": int(selected.get("attachment_index") or 0),
        "mime_type": str(selected.get("mime_type") or ""),
        "rotated_attachment_id_recovered": rotated_recovered,
        "local_path": str(dest),
        "size_bytes": size_bytes,
        "sha256": _sha256_file(dest),
        "draft_only": True,
        "send_allowed": False,
    }


def _load_known_court_emails(runtime_dir: Path) -> set[str]:
    known: set[str] = set()
    root = runtime_dir.expanduser().resolve()
    ce_path = root / "honorarios" / "data" / "court-emails.json"
    if ce_path.is_file():
        try:
            rows = json.loads(ce_path.read_text(encoding="utf-8"))
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, Mapping):
                    for em in _normalize_email_set(row.get("email") or row.get("recipient_email") or ""):
                        known.add(em)
        except (OSError, json.JSONDecodeError):
            pass
    t_settings = _load_json_dict(root / "appdata" / "LegalPDFTranslate" / "settings.json")
    for em in t_settings.get("vocab_court_emails") or []:
        for norm in _normalize_email_set(em):
            known.add(norm)
    ce_by_city = t_settings.get("court_emails_by_city")
    if isinstance(ce_by_city, Mapping):
        for val in ce_by_city.values():
            for norm in _normalize_email_set(val):
                known.add(norm)
    return known


def _is_trusted_institutional_email(addr: str) -> bool:
    domain = addr.split("@", 1)[-1].casefold().strip()
    return any(domain == d or domain.endswith(f".{d}") for d in _TRUSTED_INSTITUTIONAL_DOMAINS)


def _resolve_translate_reply_recipient(
    src_meta: Mapping[str, Any],
    *,
    explicit_to: str = "",
    known_court_emails: set[str] | None = None,
) -> tuple[str, str]:
    explicit = str(explicit_to or "").strip()
    if explicit:
        explicit_set = _normalize_email_set(explicit)
        if not explicit_set:
            raise CloudOpsError(f"Invalid explicit recipient address '--to': {explicit}")
        return explicit, "explicit_override"

    subject = str(src_meta.get("subject") or "")
    labels_upper = {str(lbl).upper() for lbl in (src_meta.get("labels") or [])}
    if _FORWARDED_SUBJECT_RE.match(subject) or "SENT" in labels_upper:
        raise CloudOpsError(
            "Clarification required: source message appears forwarded or self-sent; "
            "confirm the intended court recipient and pass --to explicitly instead of auto-replying."
        )

    to_set = _normalize_email_set(src_meta.get("to") or "")
    cc_set = _normalize_email_set(src_meta.get("cc") or "")
    if len(to_set) > 1 or cc_set:
        raise CloudOpsError(
            "Clarification required: source email has multiple recipients or Cc entries; "
            "confirm whether to reply only to the sender or to a specific address via --to."
        )

    from_raw = str(src_meta.get("from") or "").strip()
    from_set = _normalize_email_set(from_raw)
    if len(from_set) != 1:
        raise CloudOpsError(
            "Clarification required: source message does not have a single verifiable From address; specify --to explicitly."
        )
    from_addr = from_set[0]
    if any(from_addr.startswith(prefix) for prefix in _NOREPLY_EMAIL_PREFIXES):
        raise CloudOpsError(
            f"Clarification required: source From address '{from_addr}' is a no-reply address; specify the court recipient via --to."
        )

    reply_to_raw = str(src_meta.get("reply_to") or "").strip()
    reply_to_set = _normalize_email_set(reply_to_raw)
    if reply_to_set and reply_to_set != from_set:
        if len(reply_to_set) != 1:
            raise CloudOpsError(
                "Clarification required: Reply-To header contains multiple addresses; specify the intended recipient via --to."
            )
        rt_addr = reply_to_set[0]
        known = known_court_emails or set()
        same_domain = from_addr.split("@", 1)[-1] == rt_addr.split("@", 1)[-1]
        rt_trusted = rt_addr in known or (
            same_domain and _is_trusted_institutional_email(rt_addr)
        )
        if not rt_trusted:
            raise CloudOpsError(
                f"Clarification required: source Reply-To ('{rt_addr}') differs from From ('{from_addr}') "
                "and is not a verified court address or matching institutional domain. Confirm the intended recipient via --to."
            )
        return reply_to_raw, "verified_reply_to"

    return from_raw, "from"


def _resolve_translate_reply_quality_block(
    *,
    main_docx: Path,
    run_summary_path: Path | None,
) -> tuple[bool, dict[str, Any]]:
    """Inspect explicit or sibling run_summary.json quality_verification and enforce ack checks."""
    candidates: list[Path] = []
    if run_summary_path is not None:
        resolved = run_summary_path.expanduser().resolve()
        if not resolved.is_file():
            raise CloudOpsError(f"Translation run_summary.json not found: {resolved}")
        candidates.append(resolved)
    else:
        sibling = main_docx.parent / f"{main_docx.stem}_run" / "run_summary.json"
        if sibling.is_file():
            candidates.append(sibling)
    if not candidates:
        return False, {}
    summary_file = candidates[0]
    try:
        payload = json.loads(summary_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CloudOpsError(f"Unreadable translation run_summary.json ({summary_file}): {exc}") from exc
    if not isinstance(payload, Mapping):
        return False, {}
    raw_qv = payload.get("quality_verification")
    if not isinstance(raw_qv, Mapping):
        return False, {}
    qv = dict(raw_qv)
    if not bool(qv.get("critical_delivery_block", False)):
        return False, qv
    warn_ids = [
        str(w.get("warning_id") or "")
        for w in (qv.get("warnings") or [])
        if isinstance(w, Mapping) and str(w.get("warning_id") or "").strip()
    ]
    ack = load_quality_review_acknowledgement(
        summary_file.parent,
        expected_status=str(qv.get("semantic_review_status") or "") or None,
        expected_critical_count=int(qv["critical_unresolved_count"]) if "critical_unresolved_count" in qv else None,
        expected_warning_ids=warn_ids,
    )
    if ack is not None:
        return False, qv
    return True, qv


def gmail_create_translate_reply_draft(
    *,
    runtime_dir: Path,
    docx_path: Path,
    message_id: str = "",
    to: str = "",
    subject: str = "",
    extra_files: list[Path] | None = None,
    include_honorarios: bool = False,
    include_oath: bool = False,
    translator_name: str = "",
    body_file: Path | None = None,
    run_summary_path: Path | None = None,
    allow_critical_quality_override: bool = False,
    ops_dir: Path | None = None,
    key_material: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Create or reuse an unsent Gmail reply draft attaching translated DOCX output."""
    root = runtime_dir.expanduser().resolve()
    main_docx = docx_path.expanduser().resolve()
    if not main_docx.is_file() or main_docx.stat().st_size <= 0:
        raise CloudOpsError(f"Translated DOCX not found or empty: {main_docx}")
    is_blocked, qv = _resolve_translate_reply_quality_block(
        main_docx=main_docx,
        run_summary_path=run_summary_path,
    )
    if is_blocked and not allow_critical_quality_override:
        status_label = str(qv.get("semantic_review_status") or "critical_delivery_block")
        raise CloudOpsError(
            f"Translation quality review blocked draft delivery ({status_label}; "
            "review unresolved warnings or pass --allow-critical-quality-override)."
        )
    attachments: list[Path] = [main_docx]
    for extra in extra_files or []:
        resolved_extra = extra.expanduser().resolve()
        if not resolved_extra.is_file() or resolved_extra.stat().st_size <= 0:
            raise CloudOpsError(f"Additional attachment not found or empty: {resolved_extra}")
        if resolved_extra not in attachments:
            attachments.append(resolved_extra)

    mid = str(message_id or "").strip()
    resolved_to = str(to or "").strip()
    resolved_subject = str(subject or "").strip()
    recipient_source = "explicit_override" if resolved_to else ""
    thread_id = ""
    if mid:
        src_proc = _run_gmail(["readonly", "get", mid, "--json"], runner=runner, sleep_fn=sleep_fn)
        if src_proc.returncode != 0:
            raise CloudOpsError(f"Unable to inspect reply source message '{mid}': {src_proc.stderr or src_proc.stdout}")
        src_parsed = _parse_gmail_json(src_proc.stdout)
        if not isinstance(src_parsed, Mapping):
            raise CloudOpsError(f"Reply source message '{mid}' returned non-JSON metadata.")
        src_meta = _extract_gmail_message_meta(src_parsed)
        thread_id = src_meta["thread_id"]
        if not thread_id:
            raise CloudOpsError(
                f"Clarification required: source message '{mid}' is missing thread_id; "
                "cannot reliably attach reply to original correspondence thread without verification."
            )
        known_courts = _load_known_court_emails(root)
        resolved_to, recipient_source = _resolve_translate_reply_recipient(
            src_meta,
            explicit_to=resolved_to,
            known_court_emails=known_courts,
        )
        if not resolved_subject and src_meta["subject"]:
            resolved_subject = (
                src_meta["subject"]
                if src_meta["subject"].lower().startswith("re:")
                else f"Re: {src_meta['subject']}"
            )
    elif not resolved_to or not resolved_subject:
        raise CloudOpsError("Provide either --message-id or both --to and --subject when creating a translation reply draft.")

    intake_dir = root / "gmail_intake"
    intake_dir.mkdir(parents=True, exist_ok=True)
    _chmod_owner_only(intake_dir)
    if body_file is not None:
        resolved_body = body_file.expanduser().resolve()
        if not resolved_body.is_file():
            raise CloudOpsError(f"Draft body file not found: {resolved_body}")
        body_text = resolved_body.read_text(encoding="utf-8")
        body_path = resolved_body
        write_temp_body = False
    else:
        sig_name = str(translator_name or "").strip() or _resolve_hydrated_translator_name(root)
        body_text = _build_translate_reply_body(
            include_honorarios=bool(include_honorarios),
            include_oath=bool(include_oath),
            translator_name=sig_name,
        )
        body_path = intake_dir / f"reply_body_{secrets.token_hex(6)}.txt"
        write_temp_body = True

    match_state, matched_draft, discrepancies = _inspect_existing_drafts(
        runtime_dir=root,
        expected_attachments=attachments,
        to=resolved_to,
        subject=resolved_subject,
        thread_id=thread_id,
        expected_body=body_text,
        source_message_id=mid,
        runner=runner,
        sleep_fn=sleep_fn,
    )
    if match_state == "exact_match" and matched_draft is not None:
        return {
            "status": "reused_existing_draft",
            "reused_existing_draft": True,
            "draft_id": matched_draft["draft_id"],
            "message_id": matched_draft["message_id"],
            "thread_id": matched_draft["thread_id"],
            "to": matched_draft["to"] or resolved_to,
            "recipient_source": recipient_source,
            "subject": matched_draft["subject"] or resolved_subject,
            "verified_attachments": [p.name for p in attachments],
            "gmail_draft_url": _GMAIL_DRAFTS_URL,
            "draft_only": True,
            "send_allowed": False,
        }
    if match_state == "conflict" and matched_draft is not None:
        return {
            "status": "existing_draft_conflict",
            "reused_existing_draft": False,
            "existing_draft_preserved": True,
            "requires_user_approval": True,
            "existing_draft_id": matched_draft["draft_id"],
            "existing_thread_id": matched_draft["thread_id"],
            "discrepancies": discrepancies,
            "to": resolved_to,
            "recipient_source": recipient_source,
            "subject": resolved_subject,
            "expected_attachments": [p.name for p in attachments],
            "expected_attachment_sha256": {p.name: _sha256_file(p) for p in attachments},
            "gmail_draft_url": _GMAIL_DRAFTS_URL,
            "draft_only": True,
            "send_allowed": False,
            "message": (
                "An existing Gmail draft for this correspondence differs from the current document/payload "
                f"({', '.join(discrepancies)}). Preserved the existing draft without creating a duplicate; "
                "request user approval before modifying or replacing it."
            ),
        }

    if write_temp_body:
        _atomic_write_bytes(body_path, body_text.encode("utf-8"))
        _chmod_owner_only(body_path)

    cmd = ["mutate", "create-draft", "--json", "--body-file", str(body_path)]
    if mid:
        cmd.extend(["--message", mid])
    if resolved_to:
        cmd.extend(["--to", resolved_to])
    if resolved_subject:
        cmd.extend(["--subject", resolved_subject])
    for att in attachments:
        cmd.extend(["--file", str(att)])

    created_proc = _run_gmail(cmd, runner=runner, sleep_fn=sleep_fn)
    if created_proc.returncode != 0:
        raise CloudOpsError(f"`gmail mutate create-draft` failed: {created_proc.stderr or created_proc.stdout}")
    ids = _extract_created_draft_ids(created_proc.stdout)
    verified = _verify_created_gmail_draft(
        draft_id=ids["draft_id"],
        expected_attachments=attachments,
        expected_to=resolved_to,
        expected_thread_id=thread_id,
        runner=runner,
        sleep_fn=sleep_fn,
    )
    final_msg_id = verified["message_id"] or ids["message_id"]
    final_thread_id = verified["thread_id"] or ids["thread_id"]
    _record_cloud_draft_index(
        root,
        kind="translate_reply",
        draft_id=verified["draft_id"],
        message_id=final_msg_id,
        thread_id=final_thread_id,
        source_message_id=mid,
        to=verified["to"] or resolved_to,
        subject=verified["subject"] or resolved_subject,
        body_text=body_text,
        attachments=attachments,
        ops_dir=ops_dir,
        key_material=key_material,
    )
    return {
        "status": "created",
        "reused_existing_draft": False,
        "draft_id": verified["draft_id"],
        "message_id": final_msg_id,
        "thread_id": final_thread_id,
        "to": verified["to"] or resolved_to,
        "recipient_source": recipient_source,
        "subject": verified["subject"] or resolved_subject,
        "verified_attachments": [p.name for p in attachments],
        "gmail_draft_url": _GMAIL_DRAFTS_URL,
        "draft_only": True,
        "send_allowed": False,
    }


def gmail_create_honorarios_draft(
    *,
    runtime_dir: Path,
    payload_path: Path,
    ops_dir: Path | None = None,
    pending_dir: Path | None = None,
    deliverables_dir: Path | None = None,
    pending_operation_id: str = "",
    key_material: str | None = None,
    honorarios_repo: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Create or reuse a verified unsent Gmail draft from a prepared Honorários payload."""
    root = runtime_dir.expanduser().resolve()
    resolved_payload = payload_path.expanduser().resolve()
    if not resolved_payload.is_file():
        raise CloudOpsError(f"Prepared Honorários draft payload not found: {resolved_payload}")
    payload = _load_json_dict(resolved_payload)
    if not payload or payload.get("draft_only") is not True or payload.get("send_allowed") is not False:
        raise CloudOpsError("Prepared draft payload must enforce draft_only=true and send_allowed=false.")
    create_args = payload.get("gmail_create_draft_args")
    if not isinstance(create_args, Mapping):
        raise CloudOpsError("Prepared draft payload is missing gmail_create_draft_args.")

    to = str(create_args.get("to") or payload.get("to") or "").strip()
    subject = str(create_args.get("subject") or payload.get("subject") or "").strip()
    body = str(create_args.get("body") or payload.get("body") or "")
    raw_files = create_args.get("attachment_files") or payload.get("attachment_files") or []
    recorded_hashes = payload.get("attachment_sha256") if isinstance(payload.get("attachment_sha256"), Mapping) else {}
    if not to or not subject or not body.strip() or not isinstance(raw_files, list) or not raw_files:
        raise CloudOpsError("Prepared Honorários payload is incomplete for Gmail draft creation.")

    attachments: list[Path] = []
    for raw in raw_files:
        path = Path(str(raw)).expanduser().resolve()
        if not path.is_file() or path.stat().st_size <= 0:
            raise CloudOpsError(f"Honorários PDF attachment missing on disk: {path}")
        expected_sha = str(
            recorded_hashes.get(str(raw))
            or recorded_hashes.get(str(path))
            or recorded_hashes.get(path.name)
            or ""
        ).strip().lower()
        if not _SHA256_HEX_RE.fullmatch(expected_sha):
            raise CloudOpsError(f"Honorários attachment SHA-256 missing or invalid in prepared payload: {path.name}")
        if _sha256_file(path) != expected_sha:
            raise CloudOpsError(f"Honorários attachment SHA-256 changed since preparation: {path.name}")
        attachments.append(path)

    match_state, matched_draft, discrepancies = _inspect_existing_drafts(
        runtime_dir=root,
        expected_attachments=attachments,
        to=to,
        subject=subject,
        expected_body=body,
        operation_id=pending_operation_id,
        runner=runner,
        sleep_fn=sleep_fn,
    )
    if match_state == "conflict" and matched_draft is not None:
        return {
            "status": "existing_draft_conflict",
            "reused_existing_draft": False,
            "existing_draft_preserved": True,
            "requires_user_approval": True,
            "existing_draft_id": matched_draft["draft_id"],
            "existing_thread_id": matched_draft["thread_id"],
            "discrepancies": discrepancies,
            "to": to,
            "subject": subject,
            "expected_attachments": [p.name for p in attachments],
            "expected_attachment_sha256": {p.name: _sha256_file(p) for p in attachments},
            "gmail_draft_url": _GMAIL_DRAFTS_URL,
            "recorded_op": None,
            "draft_only": True,
            "send_allowed": False,
            "message": (
                "An existing Gmail draft for this fee request differs from the prepared document/payload "
                f"({', '.join(discrepancies)}). Preserved the existing draft without creating a duplicate; "
                "request user approval before modifying or replacing it."
            ),
        }

    if match_state == "exact_match" and matched_draft is not None:
        status = "reused_existing_draft"
        reused = True
        verified = matched_draft
        draft_id = verified["draft_id"]
        message_id = verified["message_id"]
        thread_id = verified["thread_id"]
    else:
        status = "created"
        reused = False
        intake_dir = root / "gmail_intake"
        intake_dir.mkdir(parents=True, exist_ok=True)
        _chmod_owner_only(intake_dir)
        body_path = intake_dir / f"honorarios_body_{secrets.token_hex(6)}.txt"
        _atomic_write_bytes(body_path, body.encode("utf-8"))
        _chmod_owner_only(body_path)

        cmd = [
            "mutate",
            "create-draft",
            "--json",
            "--to",
            to,
            "--subject",
            subject,
            "--body-file",
            str(body_path),
        ]
        for att in attachments:
            cmd.extend(["--file", str(att)])
        created_proc = _run_gmail(cmd, runner=runner, sleep_fn=sleep_fn)
        if created_proc.returncode != 0:
            raise CloudOpsError(f"`gmail mutate create-draft` failed: {created_proc.stderr or created_proc.stdout}")
        ids = _extract_created_draft_ids(created_proc.stdout)
        verified = _verify_created_gmail_draft(
            draft_id=ids["draft_id"],
            expected_attachments=attachments,
            expected_to=to,
            runner=runner,
            sleep_fn=sleep_fn,
        )
        draft_id = verified["draft_id"]
        message_id = verified["message_id"] or ids["message_id"]
        thread_id = verified["thread_id"] or ids["thread_id"]
        _record_cloud_draft_index(
            root,
            kind="honorarios",
            draft_id=draft_id,
            message_id=message_id,
            thread_id=thread_id,
            to=verified["to"] or to,
            subject=verified["subject"] or subject,
            body_text=body,
            attachments=attachments,
            operation_id=pending_operation_id,
        )

    recorded_op: dict[str, Any] | None = None
    already_recorded = False
    if ops_dir is not None:
        log_path = root / "honorarios" / "data" / "gmail-draft-log.json"
        if log_path.is_file():
            try:
                existing_log = json.loads(log_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing_log = []
            already_recorded = any(
                isinstance(row, Mapping) and str(row.get("draft_id") or "").strip() == draft_id
                for row in (existing_log if isinstance(existing_log, list) else [])
            )
        if not already_recorded:
            cli_args = [
                "--payload",
                str(resolved_payload),
                "--delivery-stage",
                "drafted",
                "--draft-id",
                draft_id,
            ]
            if message_id:
                cli_args.extend(["--message-id", message_id])
            if thread_id:
                cli_args.extend(["--thread-id", thread_id])
            recorded_op = run_cloud_honorarios(
                subcommand="record-cloud-op",
                runtime_dir=root,
                cli_args=cli_args,
                ops_dir=ops_dir,
                pending_dir=pending_dir,
                deliverables_dir=deliverables_dir,
                pending_operation_id=pending_operation_id,
                key_material=key_material,
                honorarios_repo=honorarios_repo,
            )
        elif pending_operation_id and pending_dir is not None and key_material:
            resolve_pending_op(
                pending_dir.expanduser().resolve(),
                key_material=key_material,
                pending_operation_id=pending_operation_id,
                resolution="verified_handled",
                notes=f"Existing Gmail draft '{draft_id}' already recorded in ledger.",
            )

    return {
        "status": status,
        "reused_existing_draft": reused,
        "already_recorded": already_recorded,
        "draft_id": draft_id,
        "message_id": message_id,
        "thread_id": thread_id,
        "to": verified["to"] or to,
        "subject": verified["subject"] or subject,
        "verified_attachments": [p.name for p in attachments],
        "gmail_draft_url": _GMAIL_DRAFTS_URL,
        "recorded_op": recorded_op,
        "draft_only": True,
        "send_allowed": False,
    }


def _sent_message_timestamps(msg_meta: Mapping[str, Any]) -> tuple[str, str]:
    raw_ms = str(msg_meta.get("internal_date") or "").strip()
    dt: datetime | None = None
    if re.fullmatch(r"[0-9]{1,16}", raw_ms):
        dt = datetime.fromtimestamp(int(raw_ms) / 1000.0, tz=UTC)
    elif msg_meta.get("date"):
        try:
            parsed = parsedate_to_datetime(str(msg_meta["date"]))
            dt = parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except (TypeError, ValueError, OverflowError):
            dt = None
    if dt is None:
        return "", ""
    return dt.isoformat(), dt.astimezone(ZoneInfo("Europe/Lisbon")).date().isoformat()


def _record_expected_hashes_and_names(row: Mapping[str, Any]) -> tuple[list[str], list[str], list[str]]:
    cases: list[str] = []
    hashes: list[str] = []
    names: list[str] = []

    def _add_case(val: Any) -> None:
        text = str(val or "").strip()
        if text and text not in cases:
            cases.append(text)

    def _add_hash(val: Any) -> None:
        text = str(val or "").strip().lower()
        if _SHA256_HEX_RE.fullmatch(text) and text not in hashes:
            hashes.append(text)

    def _add_pdf_name(val: Any) -> None:
        raw = str(val or "").strip()
        if raw:
            base = Path(raw.replace("\\", "/")).name
            if base and base not in names:
                names.append(base)

    _add_case(row.get("case_number"))
    _add_hash(row.get("pdf_sha256"))
    _add_pdf_name(row.get("pdf"))
    att_map = row.get("attachment_sha256")
    if isinstance(att_map, Mapping):
        for k, v in att_map.items():
            _add_pdf_name(k)
            _add_hash(v)
    for child in row.get("underlying_requests") or []:
        if isinstance(child, Mapping):
            _add_case(child.get("case_number"))
            _add_hash(child.get("pdf_sha256"))
            _add_pdf_name(child.get("pdf"))
    return cases, hashes, names


def gmail_verify_sent(
    *,
    runtime_dir: Path,
    case_number: str = "",
    service_date: str = "",
    draft_id: str = "",
    since_date: str = "",
    include_already_sent: bool = False,
    apply: bool = False,
    ops_dir: Path | None = None,
    key_material: str | None = None,
    honorarios_repo: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Verify Honorários records against Gmail Sent and Drafts without ever guessing sent."""
    if apply and ops_dir is None:
        raise CloudOpsError("--ops-dir is required when --apply is set on gmail-verify-sent.")
    root = runtime_dir.expanduser().resolve()
    log_path = root / "honorarios" / "data" / "gmail-draft-log.json"
    if not log_path.is_file():
        raise CloudOpsError("Hydrated Honorários gmail-draft-log.json not found.")
    try:
        draft_log = json.loads(log_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CloudOpsError(f"Unable to read hydrated gmail-draft-log.json: {exc}") from exc
    if not isinstance(draft_log, list):
        raise CloudOpsError("Hydrated gmail-draft-log.json must be a list.")

    case_filter = str(case_number or "").strip().casefold()
    date_filter = str(service_date or "").strip()
    draft_filter = str(draft_id or "").strip()
    since_filter = str(since_date or "").strip()
    explicit_filter = bool(case_filter or date_filter or draft_filter or since_filter or include_already_sent)

    already_claimed_sent_ids = {
        str(row.get("sent_message_id") or "").strip()
        for row in draft_log
        if isinstance(row, Mapping)
        and str(row.get("status") or "").strip().lower() == "sent"
        and str(row.get("sent_message_id") or "").strip()
    }

    candidates: list[dict[str, Any]] = []
    for row in draft_log:
        if not isinstance(row, dict):
            continue
        rec_draft_id = str(row.get("draft_id") or "").strip()
        rec_status = str(row.get("status") or "active").strip().lower()
        rec_method = str(row.get("verification_method") or "").strip()
        row_cases, _, _ = _record_expected_hashes_and_names(row)
        row_dates = {str(row.get("service_date") or "").strip()} | {
            str(c.get("service_date") or "").strip()
            for c in (row.get("underlying_requests") or [])
            if isinstance(c, Mapping) and str(c.get("service_date") or "").strip()
        }
        if draft_filter and rec_draft_id != draft_filter:
            continue
        if case_filter and not any(case_filter in c.casefold() for c in row_cases):
            continue
        if date_filter and date_filter not in row_dates:
            continue
        if since_filter:
            rec_stamps = [
                str(row.get("drafted_at") or "")[:10],
                str(row.get("updated_at") or "")[:10],
                *[d for d in row_dates if d],
            ]
            if not any(s and s >= since_filter for s in rec_stamps):
                continue
        if rec_status in {"trashed", "superseded", "not_found", "archived"} and not (include_already_sent or draft_filter):
            continue
        if rec_status == "sent" and rec_method == "gmail_sent_exact_attachments" and not explicit_filter:
            continue
        candidates.append(row)

    sent_search_cache: dict[str, list[str]] = {}
    sent_msg_cache: dict[str, dict[str, Any]] = {}
    sent_att_hashes_cache: dict[str, list[str]] = {}
    verify_tmp = root / "gmail_intake" / "verify_tmp"
    items: list[dict[str, Any]] = []
    claimed_now: set[str] = set()
    updated_ops: list[dict[str, Any]] = []

    def _search_sent_ids(query: str) -> list[str]:
        if query in sent_search_cache:
            return sent_search_cache[query]
        proc = _run_gmail(["readonly", "search", "--max", "25", "--json", "--", query], runner=runner, sleep_fn=sleep_fn)
        if proc.returncode != 0:
            raise CloudOpsError(f"`gmail readonly search` failed during Sent verification: {proc.stderr or proc.stdout}")
        mids = _extract_search_message_ids(proc.stdout)
        sent_search_cache[query] = mids
        return mids

    def _get_sent_msg(mid: str) -> dict[str, Any]:
        if mid in sent_msg_cache:
            return sent_msg_cache[mid]
        proc = _run_gmail(["readonly", "get", mid, "--json"], runner=runner, sleep_fn=sleep_fn)
        if proc.returncode != 0:
            raise CloudOpsError(f"`gmail readonly get {mid}` failed during Sent verification: {proc.stderr or proc.stdout}")
        parsed = _parse_gmail_json(proc.stdout)
        if not isinstance(parsed, Mapping):
            raise CloudOpsError(f"Gmail message '{mid}' returned non-JSON payload.")
        meta = _extract_gmail_message_meta(parsed, include_inline_data=True)
        sent_msg_cache[mid] = meta
        return meta

    try:
        for rec in candidates:
            rec_draft_id = str(rec.get("draft_id") or "").strip()
            rec_status = str(rec.get("status") or "active").strip().lower()
            rec_method = str(rec.get("verification_method") or "").strip()
            rec_stage = str(rec.get("cloud_delivery_stage") or "").strip().lower()
            recipient = str(rec.get("recipient") or rec.get("recipient_email") or "").strip()
            expected_subj = str(rec.get("subject") or "").strip()
            row_cases, expected_hashes, expected_names = _record_expected_hashes_and_names(rec)
            primary_case = row_cases[0] if row_cases else ""
            primary_date = str(rec.get("service_date") or "").strip()

            base_item: dict[str, Any] = {
                "draft_id": rec_draft_id,
                "case_number": primary_case,
                "cases": row_cases,
                "service_date": primary_date,
                "recipient": recipient,
                "subject": expected_subj,
            }

            if rec_status == "sent" and rec_method == "gmail_sent_exact_attachments":
                items.append(
                    {
                        **base_item,
                        "verification_state": "already_verified_sent",
                        "sent_message_id": str(rec.get("sent_message_id") or ""),
                        "sent_date": str(rec.get("sent_date") or ""),
                        "verification_method": rec_method,
                    }
                )
                continue

            recipient_set = _normalize_email_set(recipient)
            queries: list[str] = []
            if recipient_set:
                addr = next(iter(recipient_set))
                queries.append(f"in:sent has:attachment to:{addr}")
            if primary_case and not queries:
                queries.append(f'in:sent has:attachment "{primary_case}"')

            candidate_ids: list[str] = []
            seen_cids: set[str] = set()
            for q in queries:
                for mid in _search_sent_ids(q):
                    if mid not in seen_cids:
                        seen_cids.add(mid)
                        candidate_ids.append(mid)

            exact_matches: list[dict[str, Any]] = []
            metadata_matches: list[dict[str, Any]] = []
            expected_name_set = {name.casefold() for name in expected_names}
            expected_subj_norm = _normalize_subject_text(expected_subj)

            for mid in candidate_ids:
                msg = _get_sent_msg(mid)
                labels_upper = {lbl.upper() for lbl in msg["labels"]}
                if "SENT" not in labels_upper or "DRAFT" in labels_upper:
                    continue
                if recipient_set and not (set(recipient_set) <= set(_normalize_email_set(msg["to"]))):
                    continue
                msg_subj_norm = _normalize_subject_text(msg["subject"])
                att_names = [str(a.get("filename") or "") for a in msg["attachments"] if a.get("filename")]
                att_name_set = {Path(name).name.casefold() for name in att_names}
                case_in_subj = any(c.casefold() in msg["subject"].casefold() for c in row_cases)
                subj_matches = bool(expected_subj_norm and msg_subj_norm == expected_subj_norm)
                fname_matches = bool(expected_name_set and (expected_name_set & att_name_set))
                has_pdf = any(Path(name).suffix.lower() == ".pdf" for name in att_names)
                if not (case_in_subj or subj_matches or fname_matches or has_pdf):
                    continue

                if expected_hashes and msg["attachments"]:
                    if mid in sent_att_hashes_cache:
                        downloaded_hashes = list(sent_att_hashes_cache[mid])
                    else:
                        downloaded_hashes = []
                        for idx, att in enumerate(msg["attachments"]):
                            att_id = str(att.get("attachment_id") or "").strip()
                            inline_b64 = str(att.get("inline_data_b64") or "")
                            if inline_b64:
                                raw_bytes = base64.b64decode(inline_b64 + "=" * (-len(inline_b64) % 4), altchars=b"-_")
                                downloaded_hashes.append(_sha256_bytes(raw_bytes))
                            elif att_id:
                                verify_tmp.mkdir(parents=True, exist_ok=True)
                                dest = verify_tmp / f"{mid}_{idx}.bin"
                                dl = _run_gmail(
                                    ["readonly", "download-attachment", mid, att_id, str(dest)],
                                    runner=runner,
                                    sleep_fn=sleep_fn,
                                )
                                if dl.returncode == 0 and dest.is_file():
                                    downloaded_hashes.append(_sha256_file(dest))
                                    dest.unlink(missing_ok=True)
                        sent_att_hashes_cache[mid] = list(downloaded_hashes)
                    actual_counts = Counter(downloaded_hashes)
                    expected_counts = Counter(expected_hashes)
                    if all(actual_counts[h] >= expected_counts[h] for h in expected_counts):
                        sent_at, sent_date_pt = _sent_message_timestamps(msg)
                        if sent_at and sent_date_pt:
                            exact_matches.append(
                                {
                                    "sent_message_id": mid,
                                    "sent_thread_id": msg["thread_id"],
                                    "sent_at": sent_at,
                                    "sent_date": sent_date_pt,
                                    "sent_attachment_sha256": sorted(expected_hashes),
                                    "subject": msg["subject"],
                                    "attachments": att_names,
                                }
                            )
                            continue

                if case_in_subj or fname_matches or (subj_matches and not row_cases):
                    sent_at, sent_date_pt = _sent_message_timestamps(msg)
                    metadata_matches.append(
                        {
                            "sent_message_id": mid,
                            "sent_thread_id": msg["thread_id"],
                            "sent_at": sent_at,
                            "sent_date": sent_date_pt,
                            "subject": msg["subject"],
                            "attachments": att_names,
                        }
                    )

            unclaimed_exact = [
                m
                for m in exact_matches
                if m["sent_message_id"] not in already_claimed_sent_ids and m["sent_message_id"] not in claimed_now
            ]
            if len(exact_matches) == 1 and len(unclaimed_exact) == 1:
                chosen = unclaimed_exact[0]
                claimed_now.add(chosen["sent_message_id"])
                applied_op: dict[str, Any] | None = None
                if apply:
                    mark_args = [
                        "--draft-id",
                        rec_draft_id,
                        "--stage",
                        "verified_sent",
                        "--sent-message-id",
                        chosen["sent_message_id"],
                        "--sent-thread-id",
                        chosen["sent_thread_id"] or chosen["sent_message_id"],
                        "--sent-at",
                        chosen["sent_at"],
                        "--sent-date",
                        chosen["sent_date"],
                        "--verification-method",
                        "gmail_sent_exact_attachments",
                    ]
                    for digest in chosen["sent_attachment_sha256"]:
                        mark_args.extend(["--sent-attachment-sha256", digest])
                    applied_op = run_cloud_honorarios(
                        subcommand="mark-delivery-status",
                        runtime_dir=root,
                        cli_args=mark_args,
                        ops_dir=ops_dir,
                        key_material=key_material,
                        honorarios_repo=honorarios_repo,
                    )
                    updated_ops.append(applied_op)
                items.append(
                    {
                        **base_item,
                        "verification_state": "independently_verified_sent",
                        "verification_method": "gmail_sent_exact_attachments",
                        "applied": bool(apply),
                        **chosen,
                        **({"operation_id": applied_op.get("operation_id", "")} if applied_op else {}),
                    }
                )
                continue

            if exact_matches:
                items.append(
                    {
                        **base_item,
                        "verification_state": "ambiguous_sent_candidate",
                        "ask_user_confirmation": True,
                        "candidates": exact_matches,
                        "message": "Found exact-hash Sent email match(es) already claimed or duplicated; confirm with user before marking sent.",
                    }
                )
                continue

            if rec_status == "sent" and (
                rec_method == "user_confirmed_manual_gmail_send" or rec_stage == "manual_sent"
            ):
                items.append(
                    {
                        **base_item,
                        "verification_state": "user_confirmed_manual_sent",
                        "sent_date": str(rec.get("sent_date") or ""),
                        "verification_method": rec_method or "user_confirmed_manual_gmail_send",
                    }
                )
                continue

            if rec_draft_id and not rec_draft_id.startswith("cloud-prepared-"):
                draft_proc = _run_gmail(["readonly", "get-draft", rec_draft_id, "--json"], runner=runner, sleep_fn=sleep_fn)
                if draft_proc.returncode == 0:
                    parsed_draft = _parse_gmail_json(draft_proc.stdout)
                    if isinstance(parsed_draft, Mapping):
                        d_details = _extract_gmail_draft_details(parsed_draft)
                        d_labels = {lbl.upper() for lbl in d_details["labels"]}
                        if "SENT" not in d_labels and (not d_labels or "DRAFT" in d_labels):
                            items.append(
                                {
                                    **base_item,
                                    "verification_state": "existing_gmail_draft",
                                    "gmail_draft_url": _GMAIL_DRAFTS_URL,
                                }
                            )
                            continue
                err_msg = f"{draft_proc.stderr or ''}\n{draft_proc.stdout or ''}"
            else:
                draft_proc = None
                err_msg = ""

            if metadata_matches:
                items.append(
                    {
                        **base_item,
                        "verification_state": "ambiguous_sent_candidate",
                        "ask_user_confirmation": True,
                        "candidates": metadata_matches,
                        "message": "Found Sent email candidate(s) without unique unallocated exact PDF SHA-256 proof; confirm with user before marking sent.",
                    }
                )
                continue

            if not rec_draft_id or rec_draft_id.startswith("cloud-prepared-"):
                items.append(
                    {
                        **base_item,
                        "verification_state": "generated_pdf_only",
                        "message": "Prepared PDF recorded locally; no Gmail draft ID or Sent message verified yet.",
                    }
                )
                continue

            state = "missing_draft_unverified" if _looks_like_not_found(err_msg) else "unverified_error"
            items.append(
                {
                    **base_item,
                    "verification_state": state,
                    "ask_user_confirmation": True,
                    "message": (
                        "Draft not found in Gmail and no matching Sent message was confirmed; "
                        "never infer sent—duplicate protection remains active."
                        if state == "missing_draft_unverified"
                        else f"Unable to confirm Gmail draft state: {err_msg.strip()}"
                    ),
                }
            )
    finally:
        if verify_tmp.is_dir():
            shutil.rmtree(verify_tmp, ignore_errors=True)

    counts = Counter(item["verification_state"] for item in items)
    return {
        "status": "ok",
        "checked_count": len(items),
        "apply": bool(apply),
        "counts": {
            "already_verified_sent": counts["already_verified_sent"],
            "independently_verified_sent": counts["independently_verified_sent"],
            "user_confirmed_manual_sent": counts["user_confirmed_manual_sent"],
            "ambiguous_sent_candidate": counts["ambiguous_sent_candidate"],
            "existing_gmail_draft": counts["existing_gmail_draft"],
            "generated_pdf_only": counts["generated_pdf_only"],
            "missing_draft_unverified": counts["missing_draft_unverified"],
            "unverified_error": counts["unverified_error"],
        },
        "updated_operation_ids": [str(op.get("operation_id") or "") for op in updated_ops if op.get("operation_id")],
        "items": items,
        "draft_only": True,
        "send_allowed": False,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LegalPDF Cloud Operations CLI (Translate + Honorários).")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("generate-key", help="Generate a dedicated 256-bit trip key (never saved to repo).")

    p_exp = sub.add_parser("export-snapshot", help="Export minimal encrypted operational snapshot.")
    p_exp.add_argument("--output", type=Path, required=True)
    p_exp.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_exp.add_argument("--key-file", type=Path, default=None)
    p_exp.add_argument("--translate-appdata", type=Path, default=None)
    p_exp.add_argument("--honorarios-root", type=Path, default=None)
    p_exp.add_argument("--synthetic-test", action="store_true")

    p_hyd = sub.add_parser("hydrate", help="Decrypt snapshot and replay encrypted cloud ops into runtime dir.")
    p_hyd.add_argument("--runtime-dir", type=Path, required=True)
    p_hyd.add_argument("--snapshot", type=Path, default=None)
    p_hyd.add_argument("--ops-dir", type=Path, default=None)
    p_hyd.add_argument("--pending-dir", type=Path, default=None)
    p_hyd.add_argument("--locks-dir", type=Path, default=None)
    p_hyd.add_argument("--session-id", default="")
    p_hyd.add_argument("--max-snapshot-age-days", type=int, default=DEFAULT_MAX_SNAPSHOT_AGE_DAYS)
    p_hyd.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_hyd.add_argument("--key-file", type=Path, default=None)
    p_hyd.add_argument("--honorarios-repo", type=Path, default=None)

    p_lock = sub.add_parser("acquire-lock", help="Acquire encrypted single-active-session lock.")
    p_lock.add_argument("--locks-dir", type=Path, required=True)
    p_lock.add_argument("--runtime-dir", type=Path, default=None)
    p_lock.add_argument("--session-id", default="")
    p_lock.add_argument("--ttl-seconds", type=int, default=DEFAULT_SESSION_LOCK_TTL_SECONDS)
    p_lock.add_argument("--force-break-stale-lock", action="store_true")
    p_lock.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_lock.add_argument("--key-file", type=Path, default=None)

    p_rlock = sub.add_parser("renew-lock", help="Renew encrypted single-active-session lock TTL.")
    p_rlock.add_argument("--locks-dir", type=Path, required=True)
    p_rlock.add_argument("--runtime-dir", type=Path, default=None)
    p_rlock.add_argument("--session-id", default="")
    p_rlock.add_argument("--lock-id", default="")
    p_rlock.add_argument("--ttl-seconds", type=int, default=DEFAULT_SESSION_LOCK_TTL_SECONDS)
    p_rlock.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_rlock.add_argument("--key-file", type=Path, default=None)

    p_vlock = sub.add_parser("verify-lock", help="Verify best-effort cooperative session lock ownership.")
    p_vlock.add_argument("--locks-dir", type=Path, required=True)
    p_vlock.add_argument("--runtime-dir", type=Path, default=None)
    p_vlock.add_argument("--session-id", default="")
    p_vlock.add_argument("--lock-id", default="")
    p_vlock.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_vlock.add_argument("--key-file", type=Path, default=None)

    p_ulock = sub.add_parser("release-lock", help="Release encrypted single-active-session lock.")
    p_ulock.add_argument("--locks-dir", type=Path, required=True)
    p_ulock.add_argument("--runtime-dir", type=Path, default=None)
    p_ulock.add_argument("--session-id", default="")
    p_ulock.add_argument("--lock-id", default="")
    p_ulock.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_ulock.add_argument("--key-file", type=Path, default=None)

    p_rpend = sub.add_parser("reserve-pending", help="Create two-phase encrypted pending operation reservation.")
    p_rpend.add_argument("--pending-dir", type=Path, required=True)
    p_rpend.add_argument("--module", default="honorarios", choices=["honorarios", "translate"])
    p_rpend.add_argument("--session-id", default="")
    p_rpend.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_rpend.add_argument("--key-file", type=Path, default=None)

    p_res = sub.add_parser("resolve-pending", help="Resolve an interrupted or completed pending reservation.")
    p_res.add_argument("--pending-dir", type=Path, required=True)
    p_res.add_argument("--pending-operation-id", required=True)
    p_res.add_argument("--resolution", default="verified_handled", choices=["verified_handled", "abandoned_no_output", "superseded"])
    p_res.add_argument("--notes", default="")
    p_res.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_res.add_argument("--key-file", type=Path, default=None)

    p_clean = sub.add_parser("cleanup-session", help="Remove temporary unencrypted plaintext session files.")
    p_clean.add_argument("--runtime-dir", type=Path, required=True)

    p_tr = sub.add_parser("translate", help="Run LegalPDF Translate using hydrated settings and glossaries.")
    p_tr.add_argument("--runtime-dir", type=Path, required=True)
    p_tr.add_argument("--input", type=Path, required=True)
    p_tr.add_argument("--lang", required=True, choices=["AR", "EN", "FR", "ar", "en", "fr"])
    p_tr.add_argument("--outdir", type=Path, required=True)
    p_tr.add_argument("--ops-dir", type=Path, default=None)
    p_tr.add_argument("--deliverables-dir", type=Path, default=None)
    p_tr.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_tr.add_argument("--key-file", type=Path, default=None)
    p_tr.add_argument("--start-page", type=int, default=1)
    p_tr.add_argument("--end-page", type=int, default=None)
    p_tr.add_argument("--max-pages", type=int, default=None)
    p_tr.add_argument("--workers", type=int, default=None)
    p_tr.add_argument("--render-preview", action="store_true")
    p_tr.add_argument("--source-message-id", default="")
    p_tr.add_argument("--source-thread-id", default="")

    p_gil = sub.add_parser("gmail-intake-list", help="Search Gmail inbox and return metadata + translatable attachment details.")
    p_gil.add_argument("--query", default="has:attachment newer_than:14d")
    p_gil.add_argument("--max", type=int, default=10)

    p_gdl = sub.add_parser("gmail-download-attachment", help="Download a PDF/image attachment from a Gmail message into session storage.")
    p_gdl.add_argument("--runtime-dir", type=Path, required=True)
    p_gdl.add_argument("--message-id", required=True)
    p_gdl.add_argument("--attachment-id", default="")
    p_gdl.add_argument("--filename", default="")
    p_gdl.add_argument("--part-id", default="")
    p_gdl.add_argument("--attachment-index", type=int, default=None)
    p_gdl.add_argument("--expected-size", type=int, default=None)
    p_gdl.add_argument("--outdir", type=Path, default=None)

    p_gtr = sub.add_parser("gmail-create-translate-reply-draft", help="Create or reuse an unsent Gmail reply draft attaching translated DOCX.")
    p_gtr.add_argument("--runtime-dir", type=Path, required=True)
    p_gtr.add_argument("--docx", type=Path, required=True)
    p_gtr.add_argument("--message-id", default="")
    p_gtr.add_argument("--to", default="")
    p_gtr.add_argument("--subject", default="")
    p_gtr.add_argument("--extra-file", type=Path, action="append", default=[])
    p_gtr.add_argument("--include-honorarios", action="store_true")
    p_gtr.add_argument("--include-oath", action="store_true")
    p_gtr.add_argument("--translator-name", default="")
    p_gtr.add_argument("--body-file", type=Path, default=None)
    p_gtr.add_argument("--run-summary", type=Path, default=None)
    p_gtr.add_argument("--allow-critical-quality-override", action="store_true")

    p_ghd = sub.add_parser("gmail-create-honorarios-draft", help="Create or reuse a verified unsent Gmail draft for a prepared Honorários payload.")
    p_ghd.add_argument("--runtime-dir", type=Path, required=True)
    p_ghd.add_argument("--payload", type=Path, required=True)
    p_ghd.add_argument("--ops-dir", type=Path, default=None)
    p_ghd.add_argument("--pending-dir", type=Path, default=None)
    p_ghd.add_argument("--deliverables-dir", type=Path, default=None)
    p_ghd.add_argument("--pending-operation-id", default="")
    p_ghd.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_ghd.add_argument("--key-file", type=Path, default=None)
    p_ghd.add_argument("--honorarios-repo", type=Path, default=None)

    p_gvs = sub.add_parser("gmail-verify-sent", help="Verify Honorários drafts against Gmail Sent messages conservatively.")
    p_gvs.add_argument("--runtime-dir", type=Path, required=True)
    p_gvs.add_argument("--case-number", default="")
    p_gvs.add_argument("--service-date", default="")
    p_gvs.add_argument("--draft-id", default="")
    p_gvs.add_argument("--since-date", default="")
    p_gvs.add_argument("--include-already-sent", action="store_true")
    p_gvs.add_argument("--apply", action="store_true")
    p_gvs.add_argument("--ops-dir", type=Path, default=None)
    p_gvs.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_gvs.add_argument("--key-file", type=Path, default=None)
    p_gvs.add_argument("--honorarios-repo", type=Path, default=None)

    for cmd_name in (
        "honorarios-status",
        "honorarios-intake",
        "honorarios-review",
        "honorarios-prepare",
        "honorarios-record",
        "honorarios-mark-status",
    ):
        p_h = sub.add_parser(cmd_name, help=f"Run Honorários `{cmd_name}` against hydrated runtime.")
        p_h.add_argument("--runtime-dir", type=Path, required=True)
        p_h.add_argument("--ops-dir", type=Path, default=None)
        p_h.add_argument("--pending-dir", type=Path, default=None)
        p_h.add_argument("--locks-dir", type=Path, default=None)
        p_h.add_argument("--session-id", default="")
        p_h.add_argument("--deliverables-dir", type=Path, default=None)
        p_h.add_argument("--pending-operation-id", default="")
        p_h.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
        p_h.add_argument("--key-file", type=Path, default=None)
        p_h.add_argument("--honorarios-repo", type=Path, default=None)
        p_h.add_argument("--confirm-empty-duplicate-state", action="store_true")
        p_h.add_argument("--confirm-stale-snapshot", action="store_true")
        p_h.add_argument("--force-break-stale-lock", action="store_true")

    for direction in ("drive-pull", "drive-push"):
        p_d = sub.add_parser(direction, help=f"Sync encrypted cloud ops files ({direction}).")
        p_d.add_argument("--local-root", type=Path, required=True)
        p_d.add_argument("--drive-folder", default=CLOUD_DRIVE_ROOT_FOLDER)
        p_d.add_argument("--dry-run", action="store_true")
        p_d.add_argument("--include-inbox", action="store_true")
        p_d.add_argument("--state-only", action="store_true")
        p_d.add_argument("--include-deliverables", action="store_true")
        p_d.add_argument("--subfolders", default="", help="Optional comma-separated Drive subfolders.")

    p_rec = sub.add_parser("reconcile-return", help="Reconcile encrypted cloud ops into Windows production.")
    p_rec.add_argument("--ops-dir", type=Path, required=True)
    p_rec.add_argument("--translate-appdata", type=Path, required=True)
    p_rec.add_argument("--honorarios-root", type=Path, required=True)
    p_rec.add_argument("--deliverables-dir", type=Path, default=None)
    p_rec.add_argument("--deliverables-dest", type=Path, default=None)
    p_rec.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_rec.add_argument("--key-file", type=Path, default=None)
    p_rec.add_argument("--honorarios-repo", type=Path, default=None)
    p_rec.add_argument("--apply", action="store_true")
    p_rec.add_argument("--allow-synthetic", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args, unknown = parser.parse_known_args(argv)
    try:
        if args.command == "generate-key":
            print(json.dumps({"status": "ok", "key": generate_trip_key()}, indent=2))
            return 0
        if args.command == "export-snapshot":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = export_snapshot(
                output_path=args.output,
                key_material=key,
                translate_appdata_dir=args.translate_appdata,
                honorarios_root=args.honorarios_root,
                synthetic_test=bool(args.synthetic_test),
            )
        elif args.command == "hydrate":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = hydrate_session(
                runtime_dir=args.runtime_dir,
                snapshot_path=args.snapshot,
                ops_dir=args.ops_dir,
                key_material=key,
                honorarios_repo=args.honorarios_repo,
                pending_dir=args.pending_dir,
                locks_dir=args.locks_dir,
                session_id=args.session_id or None,
                max_snapshot_age_days=args.max_snapshot_age_days,
            )
        elif args.command == "acquire-lock":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = acquire_session_lock(
                args.locks_dir,
                key_material=key,
                session_id=args.session_id or None,
                ttl_seconds=args.ttl_seconds,
                force_break_stale_lock=bool(args.force_break_stale_lock),
                runtime_dir=args.runtime_dir,
            )
        elif args.command == "renew-lock":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = renew_session_lock(
                args.locks_dir,
                key_material=key,
                session_id=args.session_id or None,
                lock_id=args.lock_id or None,
                ttl_seconds=args.ttl_seconds,
                runtime_dir=args.runtime_dir,
            )
        elif args.command == "verify-lock":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = verify_session_lock_ownership(
                args.locks_dir,
                key_material=key,
                session_id=args.session_id or None,
                lock_id=args.lock_id or None,
                runtime_dir=args.runtime_dir,
            )
        elif args.command == "release-lock":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = release_session_lock(
                args.locks_dir,
                key_material=key,
                session_id=args.session_id or None,
                lock_id=args.lock_id or None,
                runtime_dir=args.runtime_dir,
            )
        elif args.command == "reserve-pending":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = reserve_pending_op(
                args.pending_dir,
                key_material=key,
                module=args.module,
                session_id=args.session_id or "",
            )
        elif args.command == "resolve-pending":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = resolve_pending_op(
                args.pending_dir,
                key_material=key,
                pending_operation_id=args.pending_operation_id,
                resolution=args.resolution,
                notes=args.notes,
            )
        elif args.command == "cleanup-session":
            res = cleanup_session(args.runtime_dir)
        elif args.command == "translate":
            key = (
                resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
                if args.ops_dir is not None
                else None
            )
            res = run_cloud_translate(
                runtime_dir=args.runtime_dir,
                input_path=args.input,
                target_lang=TargetLang(args.lang.strip().upper()),
                outdir=args.outdir,
                ops_dir=args.ops_dir,
                deliverables_dir=args.deliverables_dir,
                key_material=key,
                start_page=args.start_page,
                end_page=args.end_page,
                max_pages=args.max_pages,
                workers=args.workers,
                render_preview=bool(args.render_preview),
                source_message_id=args.source_message_id,
                source_thread_id=args.source_thread_id,
            )
        elif args.command == "gmail-intake-list":
            res = gmail_intake_list(query=args.query, max_results=args.max)
        elif args.command == "gmail-download-attachment":
            res = gmail_download_attachment(
                runtime_dir=args.runtime_dir,
                message_id=args.message_id,
                attachment_id=args.attachment_id,
                filename=args.filename,
                part_id=args.part_id,
                attachment_index=args.attachment_index,
                expected_size=args.expected_size,
                outdir=args.outdir,
            )
        elif args.command == "gmail-create-translate-reply-draft":
            res = gmail_create_translate_reply_draft(
                runtime_dir=args.runtime_dir,
                docx_path=args.docx,
                message_id=args.message_id,
                to=args.to,
                subject=args.subject,
                extra_files=list(args.extra_file or []),
                include_honorarios=bool(args.include_honorarios),
                include_oath=bool(args.include_oath),
                translator_name=args.translator_name,
                body_file=args.body_file,
                run_summary_path=args.run_summary,
                allow_critical_quality_override=bool(args.allow_critical_quality_override),
            )
        elif args.command == "gmail-create-honorarios-draft":
            key = (
                resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
                if (args.ops_dir is not None or args.pending_dir is not None)
                else None
            )
            res = gmail_create_honorarios_draft(
                runtime_dir=args.runtime_dir,
                payload_path=args.payload,
                ops_dir=args.ops_dir,
                pending_dir=args.pending_dir,
                deliverables_dir=args.deliverables_dir,
                pending_operation_id=args.pending_operation_id,
                key_material=key,
                honorarios_repo=args.honorarios_repo,
            )
        elif args.command == "gmail-verify-sent":
            key = (
                resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
                if (args.apply and args.ops_dir is not None)
                else None
            )
            res = gmail_verify_sent(
                runtime_dir=args.runtime_dir,
                case_number=args.case_number,
                service_date=args.service_date,
                draft_id=args.draft_id,
                since_date=args.since_date,
                include_already_sent=bool(args.include_already_sent),
                apply=bool(args.apply),
                ops_dir=args.ops_dir,
                key_material=key,
                honorarios_repo=args.honorarios_repo,
            )
        elif args.command.startswith("honorarios-"):
            sub_map = {
                "honorarios-status": "status",
                "honorarios-intake": "intake-upload",
                "honorarios-review": "review",
                "honorarios-prepare": "prepare",
                "honorarios-record": "record-cloud-op",
                "honorarios-mark-status": "mark-delivery-status",
            }
            subcmd = sub_map[args.command]
            needs_key = (
                (subcmd in {"record-cloud-op", "mark-delivery-status"} and (args.ops_dir is not None or args.pending_dir is not None))
                or (subcmd == "prepare" and (args.pending_dir is not None or args.locks_dir is not None))
            )
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file) if needs_key else None
            forwarded_args = unknown[1:] if unknown and unknown[0] == "--" else unknown
            res = run_cloud_honorarios(
                subcommand=subcmd,
                runtime_dir=args.runtime_dir,
                cli_args=forwarded_args,
                ops_dir=args.ops_dir,
                pending_dir=args.pending_dir,
                locks_dir=args.locks_dir,
                session_id=args.session_id or None,
                deliverables_dir=args.deliverables_dir,
                key_material=key,
                honorarios_repo=args.honorarios_repo,
                confirm_empty_duplicate_state=bool(args.confirm_empty_duplicate_state),
                confirm_stale_snapshot=bool(args.confirm_stale_snapshot),
                force_break_stale_lock=bool(args.force_break_stale_lock),
                pending_operation_id=str(args.pending_operation_id or ""),
            )
        elif args.command in {"drive-pull", "drive-push"}:
            res = drive_sync(
                direction="pull" if args.command == "drive-pull" else "push",
                local_root=args.local_root,
                drive_folder=args.drive_folder,
                dry_run=bool(args.dry_run),
                include_inbox=bool(args.include_inbox),
                state_only=bool(args.state_only),
                include_deliverables=bool(args.include_deliverables),
                subfolders=[args.subfolders] if str(args.subfolders or "").strip() else None,
            )
        elif args.command == "reconcile-return":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = reconcile_return(
                ops_dir=args.ops_dir,
                key_material=key,
                translate_appdata_dir=args.translate_appdata,
                honorarios_root=args.honorarios_root,
                deliverables_dir=args.deliverables_dir,
                deliverables_dest=args.deliverables_dest,
                apply=bool(args.apply),
                honorarios_repo=args.honorarios_repo,
                allow_synthetic=bool(args.allow_synthetic),
            )
            if res.get("status") == "conflict":
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 3
        else:
            raise CloudOpsError(f"Unknown command: {args.command}")
    except (CloudOpsError, OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0
