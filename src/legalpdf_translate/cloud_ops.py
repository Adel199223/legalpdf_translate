"""Portable cloud operations, separated AES-256-GCM state persistence, and Windows reconciliation."""

from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
from contextlib import closing, contextmanager
from datetime import UTC, datetime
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
import time
from typing import Any, Callable, Mapping
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from .checkpoint import parse_effort, parse_effort_policy, parse_image_mode, parse_ocr_engine_policy, parse_ocr_mode
from .config import DEFAULT_TRANSLATION_PROVIDER, GEMINI_MODEL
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
        "settings_schema_version": 10,
        "translation_provider": DEFAULT_TRANSLATION_PROVIDER,
        "translation_model": GEMINI_MODEL,
        "helper_thinking_level": "high",
        "gemini_decisions_advisory_enabled": True,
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
                if now_dt > expires_dt:
                    continue
            except ValueError as exc:
                raise CloudOpsError(f"Corrupted lock timestamp in {path.name}") from exc
        if current_session_id and session_id == current_session_id:
            continue
        active.append({**lock, "lock_path": str(path)})
    return active


def acquire_session_lock(
    locks_dir: Path,
    *,
    key_material: str,
    session_id: str | None = None,
    ttl_seconds: int = DEFAULT_SESSION_LOCK_TTL_SECONDS,
    force_break_stale_lock: bool = False,
) -> dict[str, Any]:
    """Acquire an append-only encrypted single-active-session lock."""
    resolved = locks_dir.expanduser().resolve()
    sid = str(session_id or "").strip() or f"sess-{_utc_stamp()}-{secrets.token_hex(3)}"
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
    payload = {
        "schema_version": 1,
        "lock_id": lock_id,
        "session_id": sid,
        "acquired_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": expires_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "forced_override_of": [str(item.get("lock_id") or "") for item in active] if active else [],
    }
    lock_path = _write_encrypted_json_record(
        resolved,
        f"lock_{now_dt.strftime('%Y%m%dT%H%M%SZ')}_{sid}.lpdflock",
        payload,
        magic=LOCK_MAGIC,
        key_material=key_material,
    )
    return {"status": "locked", **payload, "lock_path": str(lock_path)}


def release_session_lock(
    locks_dir: Path,
    *,
    key_material: str,
    session_id: str,
    lock_id: str | None = None,
) -> dict[str, Any]:
    """Write an immutable encrypted unlock marker for locks held by `session_id`."""
    resolved = locks_dir.expanduser().resolve()
    sid = str(session_id or "").strip()
    if not sid:
        raise CloudOpsError("session_id is required when releasing a session lock.")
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
            if child.is_dir() and (child.name in {"appdata", "honorarios", "out", "meta", "inbox_tmp"} or child.name.startswith("out")):
                shutil.rmtree(child)
                removed.append(child.name)
    state_file = root / "hydration_state.json"
    if state_file.is_file():
        state_file.unlink()
        removed.append("hydration_state.json")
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

    dup_path = honorarios_root / "data" / "duplicate-index.json"
    log_path = honorarios_root / "data" / "gmail-draft-log.json"
    local_dup = json.loads(dup_path.read_text(encoding="utf-8")) if dup_path.is_file() else []
    local_log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else []
    merged_dup = merge_history(local_dup, incoming_dup, duplicate=True)
    merged_log = merge_history(local_log, incoming_log, duplicate=False)
    validate_history_coverage({"duplicate_index": merged_dup, "gmail_draft_log": merged_log, "gmail_attempts": []})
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
            if payload["module"] == "translate":
                row = payload.get("reconciled_job_row")
                if isinstance(row, dict):
                    with closing(open_job_log(translate_appdata / "job_log.sqlite3")) as conn:
                        if _insert_job_row_dedup(conn, row):
                            translate_rows_replayed += 1
            elif payload["module"] == "honorarios":
                incoming_dup.extend(payload.get("duplicate_index_entries") or [])
                incoming_log.extend(payload.get("draft_log_entries") or [])

    if incoming_dup or incoming_log:
        merged_dup, merged_log = _merge_honorarios_ledger_files(
            honorarios_root=honorarios_dir,
            incoming_dup=incoming_dup,
            incoming_log=incoming_log,
            honorarios_repo=honorarios_repo,
        )
        _atomic_write_json(honorarios_dir / "data" / "duplicate-index.json", merged_dup)
        _atomic_write_json(honorarios_dir / "data" / "gmail-draft-log.json", merged_log)

    unresolved_pending = inspect_pending_ops(
        pending_dir.expanduser().resolve() if pending_dir is not None else None,
        ops_dir=ops_dir,
        key_material=key_material,
    )
    active_locks = inspect_active_locks(
        locks_dir.expanduser().resolve() if locks_dir is not None else None,
        key_material=key_material,
        current_session_id=session_id,
    )

    dup_list = json.loads((honorarios_dir / "data" / "duplicate-index.json").read_text(encoding="utf-8"))
    log_list = json.loads((honorarios_dir / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))
    empty_duplicate_warning = not snapshot_loaded and len(dup_list) == 0 and len(log_list) == 0

    state = {
        "schema_version": 2,
        "hydrated_at": _utc_now_iso(),
        "session_id": str(session_id or ""),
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
        gemini_decisions_advisory_enabled=bool(settings.get("gemini_decisions_advisory_enabled", True)),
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

    deliverable_path = docx_path
    if deliverables_dir is not None:
        dest_dir = deliverables_dir.expanduser().resolve() / "translate"
        dest_dir.mkdir(parents=True, exist_ok=True)
        deliverable_path = dest_dir / docx_path.name
        if deliverable_path.resolve() != docx_path:
            shutil.copy2(docx_path, deliverable_path)

    budget_post = run_summary.get("budget_post_run") if isinstance(run_summary.get("budget_post_run"), dict) else {}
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

    op_id = f"tr-{_utc_stamp()}-{secrets.token_hex(4)}"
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
            "output_docx_sha256": docx_sha,
            "rtl_verified": ooxml["rtl_verified"],
            "reconciled_job_row": job_row,
        }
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
        "preview_rendered": preview_rendered,
        "preview_paths": preview_paths,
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
    if locks_dir is not None and subcommand == "prepare":
        active_ext = inspect_active_locks(
            locks_dir.expanduser().resolve(),
            key_material=key_material or "",
            current_session_id=session_id,
        )
        if active_ext and not force_break_stale_lock:
            owners = ", ".join(str(item.get("session_id") or "") for item in active_ext)
            raise CloudOpsError(f"Blocked prepare: active external session lock exists ({owners}).")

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
                session_id=str(session_id or ""),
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
        dest_dir = deliverables_dir.expanduser().resolve() / "honorarios"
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
        deliverables: list[dict[str, str]] = []
        for entry in log_entries:
            pdf_raw = str(entry.get("pdf") or "").strip()
            pdf_sha = str(entry.get("pdf_sha256") or "").strip()
            if pdf_raw and Path(pdf_raw).is_file():
                pdf_path = Path(pdf_raw)
                pdf_sha = pdf_sha or _sha256_file(pdf_path)
                deliverables.append({"filename": pdf_path.name, "sha256": pdf_sha})
                if deliverables_dir is not None:
                    dest_dir = deliverables_dir.expanduser().resolve() / "honorarios"
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = dest_dir / pdf_path.name
                    if dest.resolve() != pdf_path.resolve():
                        shutil.copy2(pdf_path, dest)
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
        if stage == "sent" or stage not in {"prepared", "drafted", "submitted", "manual_sent"}:
            raise CloudOpsError(f"Unsupported or forbidden cloud delivery stage '{stage}' during status update.")
        if stage == "manual_sent" and result.get("user_confirmed_sent") is not True:
            raise CloudOpsError("Cannot persist manual_sent operation without explicit user confirmation.")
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
    last_proc: subprocess.CompletedProcess[str] | None = None
    for attempt in range(3):
        last_proc = runner([exe, *args], capture_output=True, text=True, check=False, timeout=60)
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


def _can_skip_cached_pull(
    *,
    sub: str,
    name: str,
    file_id: str,
    target: Path,
    item_meta: Mapping[str, Any],
    cached_files: Mapping[str, Any],
) -> bool:
    if not target.is_file():
        return False
    if sub in {"ops", "pending", "locks"}:
        return True
    prev = cached_files.get(f"{sub}/{name}")
    if not isinstance(prev, Mapping) or str(prev.get("id") or "") != file_id:
        return False
    md5_now = str(item_meta.get("md5Checksum") or "").strip()
    md5_prev = str(prev.get("md5Checksum") or "").strip()
    if md5_now and md5_prev and md5_now == md5_prev:
        return True
    mod_now = str(item_meta.get("modifiedTime") or "").strip()
    mod_prev = str(prev.get("modifiedTime") or "").strip()
    size_now = str(item_meta.get("size") or "").strip()
    size_prev = str(prev.get("size") or "").strip()
    if mod_now and mod_prev and mod_now == mod_prev and size_now and size_now == size_prev:
        return True
    return False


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
    skipped_cached_count = 0

    if direction == "pull":
        sync_state = _load_json_dict(sync_state_path) if not dry_run else {}
        cached_files: dict[str, Any] = dict(sync_state.get("files") or {}) if isinstance(sync_state.get("files"), dict) else {}
        downloads: list[tuple[str, str, str, Path, dict[str, Any]]] = []
        for sub in target_subfolders:
            if sub not in sub_ids:
                continue
            sub_local = local / sub
            remote_by_name: dict[str, dict[str, Any]] = {}
            for item in listed_by_sub.get(sub) or []:
                name = str(item.get("name") or "")
                file_id = str(item.get("id") or "")
                if name and file_id:
                    remote_by_name[name] = item
            for name in sorted(remote_by_name):
                item = remote_by_name[name]
                file_id = str(item["id"])
                target = sub_local / name
                if _can_skip_cached_pull(
                    sub=sub,
                    name=name,
                    file_id=file_id,
                    target=target,
                    item_meta=item,
                    cached_files=cached_files,
                ):
                    skipped_cached_count += 1
                    continue
                downloads.append((sub, name, file_id, target, item))

        transferred = [f"{sub}/{name}" for sub, name, _, _, _ in downloads]
        if downloads and not dry_run:
            def _dl_one(entry: tuple[str, str, str, Path, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
                sub_name, fname, fid, tgt, meta = entry
                dl = _run_gdrive(["readonly", "download", fid, "--out", str(tgt)], runner=runner, sleep_fn=sleep_fn)
                if dl.returncode != 0 or not tgt.is_file():
                    raise CloudOpsError(f"`gdrive readonly download` failed for {fname}: {dl.stderr or dl.stdout}")
                return f"{sub_name}/{fname}", {
                    "id": fid,
                    "size": str(meta.get("size") or tgt.stat().st_size),
                    "modifiedTime": str(meta.get("modifiedTime") or ""),
                    "md5Checksum": str(meta.get("md5Checksum") or ""),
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
        for sub in target_subfolders:
            sub_id = sub_ids.get(sub)
            if not sub_id:
                continue
            sub_local = local / sub
            remote_by_name = {
                str(item.get("name") or ""): str(item.get("id") or "")
                for item in (listed_by_sub.get(sub) or [])
            }
            for file_path in sorted(sub_local.rglob("*")):
                if not file_path.is_file():
                    continue
                rel_name = file_path.name
                existing_id = remote_by_name.get(rel_name, "")
                if existing_id and sub != "snapshot":
                    skipped_cached_count += 1
                    continue
                transferred.append(f"{sub}/{rel_name}")
                if not dry_run:
                    if existing_id and sub == "snapshot":
                        up = _run_gdrive(["mutate", "update", existing_id, str(file_path)], runner=runner, sleep_fn=sleep_fn)
                        if up.returncode != 0:
                            raise CloudOpsError(f"`gdrive mutate update` failed for {rel_name}: {up.stderr or up.stdout}")
                        uploaded_id = _extract_gdrive_created_id(up.stdout) or existing_id
                    else:
                        up = _run_gdrive(["mutate", "upload", str(file_path), "--parent", sub_id, "--json"], runner=runner, sleep_fn=sleep_fn)
                        if up.returncode != 0:
                            raise CloudOpsError(f"`gdrive mutate upload` failed for {rel_name}: {up.stderr or up.stdout}")
                        uploaded_id = _extract_gdrive_created_id(up.stdout)
                        if not uploaded_id:
                            verify_ls = _run_gdrive(["readonly", "ls", sub_id, "--json"], runner=runner, sleep_fn=sleep_fn)
                            if verify_ls.returncode == 0:
                                for vitem in json.loads(verify_ls.stdout or "[]"):
                                    if isinstance(vitem, dict) and vitem.get("name") == rel_name:
                                        uploaded_id = str(vitem.get("id") or "")
                                        break
                        if not uploaded_id:
                            raise CloudOpsError(f"`gdrive mutate upload` completed without verifying remote file ID for {sub}/{rel_name}.")
                    remote_by_name[rel_name] = uploaded_id
                    verified_uploads.append({"path": f"{sub}/{rel_name}", "file_id": uploaded_id})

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
            {"schema_version": 1, "drive_folder": folder, "root_id": root_id, "subfolders": merged_sub_cache},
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
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def _find_deliverable(deliverables_dir: Path | None, filename: str) -> Path | None:
    if deliverables_dir is None or not deliverables_dir.is_dir():
        return None
    for candidate in deliverables_dir.rglob(filename):
        if candidate.is_file() and candidate.name == filename:
            return candidate.resolve()
    return None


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

    dest_base = (deliverables_dest or (t_appdata / "cloud_deliverables")).expanduser().resolve()

    for op_path, payload in ops:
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
            expected_sha = str(payload.get("output_docx_sha256") or "").strip()
            resolved_deliverables = deliverables_dir.expanduser().resolve() if deliverables_dir else None
            src_file = _find_deliverable(resolved_deliverables, filename)
            if resolved_deliverables is not None and filename and src_file is None:
                conflicts.append(f"Missing Translate deliverable '{filename}' expected by {op_id} in {resolved_deliverables}.")
                continue
            if src_file is not None:
                actual_sha = _sha256_file(src_file)
                if expected_sha and actual_sha != expected_sha:
                    conflicts.append(f"Translate deliverable SHA-256 mismatch for {filename} ({op_id}).")
                    continue
                dst_file = dest_base / "translate" / filename
                if dst_file.exists() and _sha256_file(dst_file) != actual_sha:
                    conflicts.append(f"Destination deliverable already exists with different bytes: {dst_file}")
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
            resolved_deliverables = deliverables_dir.expanduser().resolve() if deliverables_dir else None
            for d_entry in payload.get("deliverables") or []:
                filename = str(d_entry.get("filename") or "").strip()
                expected_sha = str(d_entry.get("sha256") or "").strip()
                src_file = _find_deliverable(resolved_deliverables, filename)
                if resolved_deliverables is not None and filename and src_file is None:
                    conflicts.append(f"Missing Honorários deliverable '{filename}' expected by {op_id} in {resolved_deliverables}.")
                    continue
                if src_file is not None:
                    actual_sha = _sha256_file(src_file)
                    if expected_sha and actual_sha != expected_sha:
                        conflicts.append(f"Honorários deliverable SHA-256 mismatch for {filename} ({op_id}).")
                        continue
                    dst_file = dest_base / "honorarios" / filename
                    if dst_file.exists() and _sha256_file(dst_file) != actual_sha:
                        conflicts.append(f"Destination deliverable already exists with different bytes: {dst_file}")
                        continue
                    deliverable_copies.append((src_file, dst_file))

            for entry in payload.get("duplicate_index_entries") or []:
                e = dict(entry)
                if e.get("pdf"):
                    e["pdf"] = str(dest_base / "honorarios" / Path(str(e["pdf"])).name)
                pending_dup.append(e)
            for entry in payload.get("draft_log_entries") or []:
                e = dict(entry)
                if e.get("pdf"):
                    e["pdf"] = str(dest_base / "honorarios" / Path(str(e["pdf"])).name)
                pending_log.append(e)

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
    if not apply or conflicts:
        return result

    safety_dir = t_appdata / "pre_reconcile_backups" / _utc_stamp()
    safety_dir.mkdir(parents=True, exist_ok=True)
    if db_path.is_file():
        shutil.copy2(db_path, safety_dir / "job_log.sqlite3")
    for name in ("duplicate-index.json", "gmail-draft-log.json"):
        src_ledger = h_root / "data" / name
        if src_ledger.is_file():
            shutil.copy2(src_ledger, safety_dir / name)

    for src_file, dst_file in deliverable_copies:
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        if not dst_file.exists():
            shutil.copy2(src_file, dst_file)

    inserted_rows = 0
    if pending_translate_rows:
        with closing(open_job_log(db_path)) as conn:
            for row in pending_translate_rows:
                if _insert_job_row_dedup(conn, row):
                    inserted_rows += 1

    if merged_dup is not None and merged_log is not None:
        ok, _, reason = _ensure_honorarios_importable(honorarios_repo)
        if not ok:
            raise CloudOpsError(f"Honorários repository unavailable during apply ({reason}).")
        from honorarios_app.backup import runtime_lock
        from scripts.state_store import atomic_write_json as h_atomic_write_json

        dup_target = h_root / "data" / "duplicate-index.json"
        log_target = h_root / "data" / "gmail-draft-log.json"
        with runtime_lock(log_target):
            h_atomic_write_json(dup_target, merged_dup)
            h_atomic_write_json(log_target, merged_log)

    new_reconciled = sorted(reconciled_ids | set(pending_op_ids))
    _atomic_write_json(
        state_file,
        {
            "schema_version": 1,
            "updated_at": _utc_now_iso(),
            "reconciled_operation_ids": new_reconciled,
        },
    )
    result["translate_rows_inserted"] = inserted_rows
    result["safety_backup_dir"] = str(safety_dir)
    return result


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
    p_lock.add_argument("--session-id", default="")
    p_lock.add_argument("--ttl-seconds", type=int, default=DEFAULT_SESSION_LOCK_TTL_SECONDS)
    p_lock.add_argument("--force-break-stale-lock", action="store_true")
    p_lock.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_lock.add_argument("--key-file", type=Path, default=None)

    p_ulock = sub.add_parser("release-lock", help="Release encrypted single-active-session lock.")
    p_ulock.add_argument("--locks-dir", type=Path, required=True)
    p_ulock.add_argument("--session-id", required=True)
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
            )
        elif args.command == "release-lock":
            key = resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
            res = release_session_lock(
                args.locks_dir,
                key_material=key,
                session_id=args.session_id,
                lock_id=args.lock_id or None,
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
