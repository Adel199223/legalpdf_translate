"""Portable cloud operations, separated AES-256-GCM state persistence, and Windows reconciliation."""

from __future__ import annotations

import argparse
import base64
import binascii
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
KEY_MODE_RAW = b"\x01"
KEY_MODE_PASSPHRASE = b"\x02"
PBKDF2_ITERATIONS = 600_000
CLOUD_DRIVE_ROOT_FOLDER = "LegalPDF-Cloud-Ops"
CLOUD_DRIVE_SUBFOLDERS = ("snapshot", "ops", "deliverables", "inbox")
_DOCX_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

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
) -> dict[str, Any]:
    """Export a minimal, secret-free, AES-256-GCM encrypted operational snapshot."""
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
        "created_at": _utc_now_iso(),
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


def _load_op_records(ops_dir: Path, *, key_material: str) -> list[tuple[Path, dict[str, Any]]]:
    if not ops_dir.is_dir():
        return []
    records: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(ops_dir.glob("op_*.lpdfop")):
        plaintext = decrypt_with_key(path.read_bytes(), expected_magic=OP_MAGIC, key_material=key_material)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CloudOpsError(f"Corrupted cloud operation payload in {path.name}") from exc
        if not isinstance(payload, dict) or not payload.get("operation_id") or payload.get("module") not in {"translate", "honorarios"}:
            raise CloudOpsError(f"Invalid cloud operation schema in {path.name}")
        records.append((path, payload))
    return records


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
) -> dict[str, Any]:
    """Hydrate an isolated session runtime from encrypted snapshot + encrypted op records."""
    root = runtime_dir.expanduser().resolve()
    translate_appdata = root / "appdata" / "LegalPDFTranslate"
    honorarios_dir = root / "honorarios"
    for folder in (root, translate_appdata, honorarios_dir / "config", honorarios_dir / "data", honorarios_dir / "output"):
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
            {"translate": translate_appdata, "honorarios": honorarios_dir},
        )
        snapshot_loaded = True
        snapshot_sha = _sha256_bytes(blob)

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
        for _, payload in _load_op_records(ops_dir.expanduser().resolve(), key_material=key_material):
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

    dup_list = json.loads((honorarios_dir / "data" / "duplicate-index.json").read_text(encoding="utf-8"))
    log_list = json.loads((honorarios_dir / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))
    empty_duplicate_warning = not snapshot_loaded and len(dup_list) == 0 and len(log_list) == 0

    state = {
        "schema_version": 1,
        "hydrated_at": _utc_now_iso(),
        "runtime_dir": str(root),
        "translate_appdata_dir": str(translate_appdata),
        "honorarios_runtime_dir": str(honorarios_dir),
        "snapshot_loaded": snapshot_loaded,
        "snapshot_sha256": snapshot_sha,
        "extracted_files": extracted_files,
        "ops_replayed": len(replayed_ops),
        "replayed_operation_ids": replayed_ops,
        "translate_rows_replayed": translate_rows_replayed,
        "duplicate_index_count": len(dup_list),
        "draft_log_count": len(log_list),
        "empty_duplicate_state_warning": empty_duplicate_warning,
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
            "run_id": run_id,
            "target_lang": target_lang.value,
            "pages": job_row["pages"],
            "word_count": job_row["word_count"],
            "quality_risk_score": job_row["quality_risk_score"],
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


def _check_honorarios_hydration_gate(runtime_dir: Path, *, confirm_empty_duplicate_state: bool) -> None:
    state_path = runtime_dir.expanduser().resolve() / "hydration_state.json"
    if not state_path.is_file():
        return
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if state.get("empty_duplicate_state_warning") and not confirm_empty_duplicate_state:
        raise CloudOpsError(
            "Honorários duplicate history is empty (no snapshot was hydrated). "
            "Confirm --confirm-empty-duplicate-state or hydrate an encrypted snapshot before preparing a fee request."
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
    deliverables_dir: Path | None = None,
    key_material: str | None = None,
    honorarios_repo: Path | None = None,
    confirm_empty_duplicate_state: bool = False,
) -> dict[str, Any]:
    """Delegate an Honorários operation to honorarios_app.cloud_cli with safety & op recording."""
    root = runtime_dir.expanduser().resolve()
    honorarios_root = root / "honorarios"
    honorarios_root.mkdir(parents=True, exist_ok=True)
    if subcommand == "prepare":
        _check_honorarios_hydration_gate(root, confirm_empty_duplicate_state=confirm_empty_duplicate_state)

    result = _run_honorarios_cloud_cli(
        [subcommand, "--runtime-root", str(honorarios_root), *cli_args],
        honorarios_repo=honorarios_repo,
    )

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
        op_payload = {
            "schema_version": 1,
            "operation_id": op_id,
            "created_at": _utc_now_iso(),
            "module": "honorarios",
            "draft_id": result["draft_id"],
            "message_id": result["message_id"],
            "duplicate_index_entries": result.get("duplicate_index_entries") or [],
            "draft_log_entries": log_entries,
            "deliverables": deliverables,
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
) -> subprocess.CompletedProcess[str]:
    if args[:2] == ["mutate", "share"] or "--type" in args and "anyone" in args:
        raise CloudOpsError("Public Drive sharing (`mutate share`) is strictly forbidden for confidential LegalPDF documents.")
    exe = shutil.which("gdrive")
    if not exe:
        raise CloudOpsError("Antigravity `gdrive` CLI is not installed or not on PATH.")
    return runner([exe, *args], capture_output=True, text=True, check=False, timeout=60)


def _find_or_create_drive_folder(
    name: str,
    *,
    parent_id: str | None = None,
    create_if_missing: bool = False,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str | None:
    _validate_drive_folder_name(name)
    query_args = ["readonly", "search", "--name-exact", name, "--type", "folder", "--json"]
    if parent_id:
        query_args.extend(["--parent-id", parent_id])
    proc = _run_gdrive(query_args, runner=runner)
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
    created = _run_gdrive(mkdir_args, runner=runner)
    if created.returncode != 0:
        raise CloudOpsError(f"`gdrive` folder creation failed: {created.stderr or created.stdout}")
    obj = json.loads(created.stdout or "{}")
    return str(obj.get("id") or "")


def drive_sync(
    *,
    direction: str,
    local_root: Path,
    drive_folder: str = CLOUD_DRIVE_ROOT_FOLDER,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Pull or push ONLY encrypted snapshot/ops and deliverables under private `LegalPDF-Cloud-Ops`."""
    folder = _validate_drive_folder_name(drive_folder)
    local = local_root.expanduser().resolve()
    local.mkdir(parents=True, exist_ok=True)
    root_id = _find_or_create_drive_folder(
        folder,
        create_if_missing=(direction == "push"),
        dry_run=dry_run,
        runner=runner,
    )
    if not root_id:
        return {"status": "empty", "direction": direction, "drive_folder": folder, "files": []}

    transferred: list[str] = []
    for sub in ("snapshot", "ops", "deliverables"):
        sub_local = local / sub
        sub_local.mkdir(parents=True, exist_ok=True)
        sub_id = _find_or_create_drive_folder(
            sub,
            parent_id=root_id,
            create_if_missing=(direction == "push"),
            dry_run=dry_run,
            runner=runner,
        )
        if not sub_id:
            continue
        ls_proc = _run_gdrive(["readonly", "ls", sub_id, "--json"], runner=runner)
        if ls_proc.returncode != 0:
            raise CloudOpsError(f"`gdrive readonly ls` failed for {sub}: {ls_proc.stderr or ls_proc.stdout}")
        remote_items = json.loads(ls_proc.stdout or "[]")
        remote_by_name = {str(item.get("name") or ""): str(item.get("id") or "") for item in remote_items if isinstance(item, dict)}

        if direction == "pull":
            for name, file_id in sorted(remote_by_name.items()):
                if not file_id or not name:
                    continue
                target = sub_local / name
                if target.exists():
                    continue
                transferred.append(f"{sub}/{name}")
                if not dry_run:
                    dl = _run_gdrive(["readonly", "download", file_id, "--out", str(target)], runner=runner)
                    if dl.returncode != 0:
                        raise CloudOpsError(f"`gdrive readonly download` failed for {name}: {dl.stderr or dl.stdout}")
        elif direction == "push":
            for file_path in sorted(sub_local.rglob("*")):
                if not file_path.is_file():
                    continue
                rel_name = file_path.name
                if rel_name in remote_by_name:
                    continue
                transferred.append(f"{sub}/{rel_name}")
                if not dry_run:
                    up = _run_gdrive(["mutate", "upload", str(file_path), "--parent", sub_id], runner=runner)
                    if up.returncode != 0:
                        raise CloudOpsError(f"`gdrive mutate upload` failed for {rel_name}: {up.stderr or up.stdout}")
        else:
            raise CloudOpsError(f"Unsupported drive sync direction: {direction}")

    return {
        "status": "ok",
        "direction": direction,
        "drive_folder": folder,
        "dry_run": dry_run,
        "transferred_count": len(transferred),
        "transferred_files": transferred,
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
        pending_op_ids.append(op_id)

        if payload["module"] == "translate":
            row = dict(payload.get("reconciled_job_row") or {})
            filename = str(payload.get("output_docx_filename") or "").strip()
            expected_sha = str(payload.get("output_docx_sha256") or "").strip()
            src_file = _find_deliverable(deliverables_dir.expanduser().resolve() if deliverables_dir else None, filename)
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
            for d_entry in payload.get("deliverables") or []:
                filename = str(d_entry.get("filename") or "").strip()
                expected_sha = str(d_entry.get("sha256") or "").strip()
                src_file = _find_deliverable(deliverables_dir.expanduser().resolve() if deliverables_dir else None, filename)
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
    p_hyd.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
    p_hyd.add_argument("--key-file", type=Path, default=None)
    p_hyd.add_argument("--honorarios-repo", type=Path, default=None)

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

    for cmd_name in ("honorarios-status", "honorarios-intake", "honorarios-review", "honorarios-prepare", "honorarios-record"):
        p_h = sub.add_parser(cmd_name, help=f"Run Honorários `{cmd_name}` against hydrated runtime.")
        p_h.add_argument("--runtime-dir", type=Path, required=True)
        p_h.add_argument("--ops-dir", type=Path, default=None)
        p_h.add_argument("--deliverables-dir", type=Path, default=None)
        p_h.add_argument("--key-env", default="LEGALPDF_CLOUD_OPS_KEY")
        p_h.add_argument("--key-file", type=Path, default=None)
        p_h.add_argument("--honorarios-repo", type=Path, default=None)
        p_h.add_argument("--confirm-empty-duplicate-state", action="store_true")

    for direction in ("drive-pull", "drive-push"):
        p_d = sub.add_parser(direction, help=f"Sync encrypted cloud ops files ({direction}).")
        p_d.add_argument("--local-root", type=Path, required=True)
        p_d.add_argument("--drive-folder", default=CLOUD_DRIVE_ROOT_FOLDER)
        p_d.add_argument("--dry-run", action="store_true")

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
            )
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
            }
            subcmd = sub_map[args.command]
            key = (
                resolve_cloud_key_material(key_env=args.key_env, key_file=args.key_file)
                if (subcmd == "record-cloud-op" and args.ops_dir is not None)
                else None
            )
            res = run_cloud_honorarios(
                subcommand=subcmd,
                runtime_dir=args.runtime_dir,
                cli_args=unknown,
                ops_dir=args.ops_dir,
                deliverables_dir=args.deliverables_dir,
                key_material=key,
                honorarios_repo=args.honorarios_repo,
                confirm_empty_duplicate_state=bool(args.confirm_empty_duplicate_state),
            )
        elif args.command in {"drive-pull", "drive-push"}:
            res = drive_sync(
                direction="pull" if args.command == "drive-pull" else "push",
                local_root=args.local_root,
                drive_folder=args.drive_folder,
                dry_run=bool(args.dry_run),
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
