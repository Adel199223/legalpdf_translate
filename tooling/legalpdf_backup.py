"""Encrypted automatic backup & isolated restore verification for LegalPDF Translate & Honorários.

Backs up:
  - LegalPDF Translate SQLite DB (via sqlite3.Connection.backup()), settings, lemma cache, glossaries
  - Existing translated .docx/.pdf outputs referenced by job_log.sqlite3
  - LegalPDF Honorários ledgers/directories/profiles (data/, safe non-secret config/, generated PDFs/intakes/packets/attachments)
  - Deduplicated AES-256-GCM encrypted source-documents vault (source-vault/ for output/source-uploads/)

Strictly excludes:
  - Credentials, OAuth tokens, API keys, client secrets, .env files, DPAPI blobs, recovery keys, and rebuildable render caches.

All archives are encrypted with AES-256-GCM using a 32-byte master key protected by Windows DPAPI
and stored outside both Git repositories under C:\\Users\\FA507\\LegalPDF-Backups\\ by default,
while exported offline recovery keys default to an NTFS-hardened path outside both the backup vault
and cloud-sync folders.
"""
from __future__ import annotations

import argparse
import base64
import csv
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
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
import tempfile
import time
import zipfile
from typing import Any, Callable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ARCHIVE_MAGIC = b"LPDFBAK1"
VAULT_OBJECT_MAGIC = b"LPDFOBJ1"
DEFAULT_BACKUP_ROOT = Path(r"C:\Users\FA507\LegalPDF-Backups")
DEFAULT_RECOVERY_KEY_PATH = Path(r"C:\Users\FA507\LegalPDF-Recovery-Key\master_recovery_key.json")
DEFAULT_RECOVERY_SHEET_PATH = DEFAULT_RECOVERY_KEY_PATH.parent / "RECOVERY_SHEET.txt"
DEFAULT_TRANSLATE_APPDATA = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "LegalPDFTranslate"
DEFAULT_HONORARIOS_ROOT = Path(r"C:\Users\FA507\Documents\Codex\2026-05-02\gmail-plugin-gmail-openai-curated-do")
DEFAULT_KEEP_DAILY = 30
DEFAULT_KEEP_MONTHLY = 12
DEFAULT_KEEP_ARCHIVES = DEFAULT_KEEP_DAILY
BACKUP_STATE_FILENAME = "backup_state.json"
OFFDEVICE_SYNC_STATE_FILENAME = "offdevice_sync_state.json"
_ARCHIVE_STAMP_RE = re.compile(r"^legalpdf_backup_(\d{8})T(\d{6})Z")
_CLOUD_SYNC_DIR_NAMES = frozenset({
    "onedrive",
    "google drive",
    "googledrive",
    "my drive",
    "shared drives",
    "dropbox",
    "iclouddrive",
    "box sync",
    "mega",
})

EXCLUDED_EXACT_FILENAMES = frozenset({
    "ai.local.json",
    "gmail.local.json",
    "gmail-token.local.json",
    "gmail-token.local.json.authorization.local.json",
    "google-photos.local.json",
    "google-photos-token.local.json",
    "google_photos_picker_token.json",
    "google_photos_picker_pending_oauth_states.json",
    "google_photos_picker_last_callback_diagnostic.json",
    "gmail_intake_bridge_runtime.json",
    "token.json",
    "credentials.json",
})

EXCLUDED_NAME_RE = re.compile(
    r"(?:secret|token|oauth|credential|private[_-]?key|\.env(?:\.|$)|\.pem$|\.key$|\.dpapi$)",
    re.IGNORECASE,
)

EXCLUDED_TOP_DIRS_APPDATA = frozenset({
    "diagnostics",
    "logs",
    "native_messaging",
    "ordinary_layout",
    "saved_docx_layout",
})

INCLUDED_HONORARIOS_OUTPUT_SUBDIRS = (
    "attachments",
    "email-drafts",
    "intakes",
    "manifests",
    "packets",
    "pdf",
    "reports",
    "sent-history",
)


def _is_cloud_sync_path(path: Path) -> bool:
    """Return True if path resides under a known cloud-sync directory such as OneDrive."""
    resolved = path.resolve(strict=False)
    for part in resolved.parts:
        low = part.strip().lower()
        if low in _CLOUD_SYNC_DIR_NAMES or low.startswith("onedrive"):
            return True
    for env_key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        raw = str(os.environ.get(env_key) or "").strip()
        if not raw:
            continue
        sync_root = Path(raw).resolve(strict=False)
        if resolved == sync_root or sync_root in resolved.parents:
            return True
    return False


def _current_windows_user_sid() -> str:
    proc = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise BackupError("Could not resolve current Windows user SID for ACL hardening.")
    for row in csv.reader(io.StringIO(proc.stdout.strip())):
        if len(row) >= 2 and row[1].strip().startswith("S-1-"):
            return row[1].strip()
    raise BackupError("Unexpected output while resolving current Windows user SID.")


def _harden_windows_acl(target: Path) -> None:
    """Restrict NTFS ACLs on sensitive key directories/files to current user and SYSTEM."""
    if os.name != "nt" or not target.exists():
        return
    user_sid = _current_windows_user_sid()
    if target.is_dir():
        grants = ["*S-1-5-18:(OI)(CI)(F)", f"*{user_sid}:(OI)(CI)(F)"]
    else:
        grants = ["*S-1-5-18:(F)", f"*{user_sid}:(F)"]
    proc = subprocess.run(
        ["icacls", str(target), "/inheritance:r", "/grant:r", *grants],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise BackupError(f"icacls ACL hardening failed for {target}: {proc.stderr or proc.stdout}")


class BackupError(RuntimeError):
    """Raised when backup, encryption, DPAPI key protection, or restore verification fails."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def dpapi_protect(plaintext: bytes) -> bytes:
    """Protect bytes using Windows DPAPI (current user scope, UI forbidden)."""
    if os.name != "nt":
        raise BackupError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "LegalPDFBackupKey", None, None, None, 0x1, ctypes.byref(out_blob)):
        raise BackupError("CryptProtectData failed to protect backup master key.")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Unprotect Windows DPAPI-protected bytes."""
    if os.name != "nt":
        raise BackupError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)):
        raise BackupError("CryptUnprotectData failed to unwrap backup master key.")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def is_excluded_backup_relpath(relpath: str) -> bool:
    """Return True if a relative file path holds credentials, OAuth tokens, or secrets."""
    posix = relpath.replace("\\", "/").strip("/")
    parts = [p for p in posix.split("/") if p]
    if not parts:
        return True
    name = parts[-1].lower()
    if name in EXCLUDED_EXACT_FILENAMES:
        return True
    if EXCLUDED_NAME_RE.search(posix):
        return True
    if any(p.lower() in {".git", "__pycache__", ".venv", ".venv311"} for p in parts):
        return True
    return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_or_create_master_key(
    backup_root: Path,
    *,
    protect_fn: Callable[[bytes], bytes] = dpapi_protect,
    unprotect_fn: Callable[[bytes], bytes] = dpapi_unprotect,
) -> tuple[bytes, str, Path]:
    key_path = backup_root / "keys" / "master_key.dpapi"
    key_path.parent.mkdir(parents=True, exist_ok=True)
    _harden_windows_acl(key_path.parent)
    if key_path.exists():
        raw = unprotect_fn(key_path.read_bytes())
        if len(raw) != 32:
            raise BackupError("Unwrapped master key does not have length 32 bytes.")
        _harden_windows_acl(key_path)
        return raw, _sha256_bytes(raw)[:12], key_path
    raw = secrets.token_bytes(32)
    protected = protect_fn(raw)
    tmp = key_path.with_suffix(".dpapi.tmp")
    tmp.write_bytes(protected)
    os.replace(tmp, key_path)
    _harden_windows_acl(key_path)
    return raw, _sha256_bytes(raw)[:12], key_path


def _sqlite_backup_bytes(db_path: Path) -> tuple[bytes, dict[str, Any], list[str]]:
    if not db_path.is_file():
        return b"", {"exists": False}, []
    tracked_outputs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="legalpdf-sqlite-bak-") as tmp_dir:
        dst_path = Path(tmp_dir) / "job_log.sqlite3"
        src_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(dst_path))
        try:
            src_conn.backup(dst_conn)
            cur = dst_conn.cursor()
            integrity = [row[0] for row in cur.execute("PRAGMA integrity_check").fetchall()]
            tables = [
                row[0]
                for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
            ]
            row_counts = {
                tbl: int(cur.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                for tbl in tables
            }
            if "job_runs" in tables:
                cols = {row[1] for row in cur.execute("PRAGMA table_info(job_runs)").fetchall()}
                path_cols = [c for c in ("output_docx_path", "partial_docx_path") if c in cols]
                found_paths: set[str] = set()
                for col in path_cols:
                    for row in cur.execute(
                        f'SELECT DISTINCT "{col}" FROM job_runs WHERE "{col}" IS NOT NULL AND "{col}" != ""'
                    ).fetchall():
                        val = str(row[0] or "").strip()
                        if val:
                            found_paths.add(val)
                tracked_outputs = sorted(found_paths)
        finally:
            dst_conn.close()
            src_conn.close()
        raw = dst_path.read_bytes()
        return raw, {
            "exists": True,
            "size": len(raw),
            "sha256": _sha256_bytes(raw),
            "integrity_check": integrity,
            "table_row_counts": row_counts,
        }, tracked_outputs


def _collect_backup_entries(
    *,
    translate_appdata: Path,
    honorarios_root: Path,
    include_source_uploads: bool = False,
) -> tuple[list[tuple[str, bytes]], dict[str, Any]]:
    entries: list[tuple[str, bytes]] = []
    included_meta: list[dict[str, Any]] = []
    tracked_outputs_meta: list[dict[str, Any]] = []
    excluded_count = 0

    def _maybe_add(arcname: str, data: bytes, category: str) -> None:
        nonlocal excluded_count
        if is_excluded_backup_relpath(arcname):
            excluded_count += 1
            return
        entries.append((arcname, data))
        included_meta.append({
            "arcname": arcname,
            "category": category,
            "size": len(data),
            "sha256": _sha256_bytes(data),
        })

    # 1) Translate SQLite DB via sqlite3.Connection.backup()
    sqlite_bytes, sqlite_summary, tracked_paths = _sqlite_backup_bytes(translate_appdata / "job_log.sqlite3")
    if sqlite_bytes:
        _maybe_add("translate_appdata/job_log.sqlite3", sqlite_bytes, "translate_sqlite")

    # 1b) Existing translated .docx/.pdf outputs referenced by job_runs
    for idx, raw_path in enumerate(tracked_paths, start=1):
        out_path = Path(raw_path)
        if not out_path.is_file():
            continue
        if out_path.suffix.lower() not in {".docx", ".pdf"}:
            continue
        if is_excluded_backup_relpath(out_path.name):
            excluded_count += 1
            continue
        data = out_path.read_bytes()
        digest = _sha256_bytes(data)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", out_path.name) or f"output_{idx}{out_path.suffix.lower()}"
        arcname = f"translate_outputs/{idx:04d}_{digest[:8]}_{safe_name}"
        _maybe_add(arcname, data, "translate_output")
        tracked_outputs_meta.append({
            "arcname": arcname,
            "source_path": str(out_path),
            "size": len(data),
            "sha256": digest,
        })

    # 2) Translate AppData files & glossaries (excluding caches/credentials/tokens)
    if translate_appdata.is_dir():
        for path in sorted(translate_appdata.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(translate_appdata)
            if rel.as_posix() == "job_log.sqlite3":
                continue
            if rel.parts[0].lower() in EXCLUDED_TOP_DIRS_APPDATA:
                excluded_count += 1
                continue
            arcname = f"translate_appdata/{rel.as_posix()}"
            if is_excluded_backup_relpath(arcname):
                excluded_count += 1
                continue
            _maybe_add(arcname, path.read_bytes(), "translate_appdata")

    # 3) Honorários data/, safe config/, and selected output/
    honorarios_summary: dict[str, Any] = {}
    data_dir = honorarios_root / "data"
    if data_dir.is_dir():
        for path in sorted(data_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(data_dir).as_posix()
            arcname = f"honorarios/data/{rel}"
            raw = path.read_bytes()
            _maybe_add(arcname, raw, "honorarios_data")
            if rel in {"duplicate-index.json", "gmail-draft-log.json", "court-emails.json", "known-destinations.json", "service-profiles.json"}:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    honorarios_summary[rel] = len(parsed) if isinstance(parsed, (list, dict)) else 0
                except Exception:  # noqa: BLE001
                    pass

    config_dir = honorarios_root / "config"
    if config_dir.is_dir():
        for path in sorted(config_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(config_dir).as_posix()
            arcname = f"honorarios/config/{rel}"
            if is_excluded_backup_relpath(arcname):
                excluded_count += 1
                continue
            _maybe_add(arcname, path.read_bytes(), "honorarios_config")

    output_dir = honorarios_root / "output"
    if output_dir.is_dir():
        subdirs = list(INCLUDED_HONORARIOS_OUTPUT_SUBDIRS)
        if include_source_uploads:
            subdirs.append("source-uploads")
        for sub in subdirs:
            sub_path = output_dir / sub
            if not sub_path.is_dir():
                continue
            for path in sorted(sub_path.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(output_dir).as_posix()
                arcname = f"honorarios/output/{rel}"
                _maybe_add(arcname, path.read_bytes(), "honorarios_output")

    manifest = {
        "schema_version": 2,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "file_count": len(included_meta),
        "excluded_count": excluded_count,
        "sqlite_summary": sqlite_summary,
        "translate_outputs_summary": {
            "tracked_outputs_count": len(tracked_outputs_meta),
            "tracked_outputs_bytes": sum(item["size"] for item in tracked_outputs_meta),
        },
        "tracked_outputs": tracked_outputs_meta,
        "honorarios_summary": honorarios_summary,
        "files": included_meta,
    }
    return entries, manifest


class _BackupFileLock:
    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def __enter__(self) -> _BackupFileLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self._fd, f"{os.getpid()}\n".encode("ascii"))
        except FileExistsError as exc:
            raise BackupError(f"Backup lock already active at {self.lock_path}") from exc
        return self

    def __exit__(self, *_args: Any) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _encrypt_zip_payload(zip_bytes: bytes, key: bytes, key_id: str, manifest: dict[str, Any]) -> bytes:
    nonce = secrets.token_bytes(12)
    header_obj = {
        "schema_version": 1,
        "created_at": manifest["created_at"],
        "key_id": key_id,
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "file_count": manifest["file_count"],
        "excluded_count": manifest["excluded_count"],
        "unencrypted_size": len(zip_bytes),
        "payload_sha256": _sha256_bytes(zip_bytes),
    }
    header_bytes = json.dumps(header_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    aad = ARCHIVE_MAGIC + len(header_bytes).to_bytes(4, "big") + header_bytes
    ciphertext = AESGCM(key).encrypt(nonce, zip_bytes, aad)
    return aad + ciphertext


def _decrypt_archive_bytes(archive_bytes: bytes, key: bytes) -> tuple[dict[str, Any], bytes]:
    if not archive_bytes.startswith(ARCHIVE_MAGIC) or len(archive_bytes) < len(ARCHIVE_MAGIC) + 4:
        raise BackupError("Invalid encrypted backup archive magic header.")
    pos = len(ARCHIVE_MAGIC)
    header_len = int.from_bytes(archive_bytes[pos : pos + 4], "big")
    pos += 4
    if header_len <= 0 or pos + header_len > len(archive_bytes):
        raise BackupError("Corrupt encrypted backup header length.")
    header_bytes = archive_bytes[pos : pos + header_len]
    header_obj = json.loads(header_bytes.decode("utf-8"))
    aad = archive_bytes[: pos + header_len]
    ciphertext = archive_bytes[pos + header_len :]
    nonce = base64.b64decode(header_obj["nonce_b64"])
    zip_bytes = AESGCM(key).decrypt(nonce, ciphertext, aad)
    if _sha256_bytes(zip_bytes) != header_obj["payload_sha256"]:
        raise BackupError("Decrypted archive payload SHA-256 mismatch.")
    return header_obj, zip_bytes


def _encrypt_vault_blob(payload: bytes, key: bytes, key_id: str) -> bytes:
    nonce = secrets.token_bytes(12)
    header_obj = {
        "schema_version": 1,
        "key_id": key_id,
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "unencrypted_size": len(payload),
        "payload_sha256": _sha256_bytes(payload),
    }
    header_bytes = json.dumps(header_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    aad = VAULT_OBJECT_MAGIC + len(header_bytes).to_bytes(4, "big") + header_bytes
    ciphertext = AESGCM(key).encrypt(nonce, payload, aad)
    return aad + ciphertext


def _decrypt_vault_blob(blob: bytes, key: bytes) -> tuple[dict[str, Any], bytes]:
    if not blob.startswith(VAULT_OBJECT_MAGIC) or len(blob) < len(VAULT_OBJECT_MAGIC) + 4:
        raise BackupError("Invalid encrypted vault object magic header.")
    pos = len(VAULT_OBJECT_MAGIC)
    header_len = int.from_bytes(blob[pos : pos + 4], "big")
    pos += 4
    if header_len <= 0 or pos + header_len > len(blob):
        raise BackupError("Corrupt encrypted vault object header length.")
    header_bytes = blob[pos : pos + header_len]
    header_obj = json.loads(header_bytes.decode("utf-8"))
    aad = blob[: pos + header_len]
    ciphertext = blob[pos + header_len :]
    nonce = base64.b64decode(header_obj["nonce_b64"])
    payload = AESGCM(key).decrypt(nonce, ciphertext, aad)
    if _sha256_bytes(payload) != header_obj["payload_sha256"]:
        raise BackupError("Decrypted vault object SHA-256 mismatch.")
    return header_obj, payload


def _sync_encrypted_source_vault(
    *,
    honorarios_root: Path,
    backup_root: Path,
    key: bytes,
    key_id: str,
) -> dict[str, Any]:
    """Incrementally store unique source-upload files encrypted once per SHA-256."""
    source_dir = honorarios_root / "output" / "source-uploads"
    vault_dir = backup_root / "source-vault"
    objects_dir = vault_dir / "objects"
    objects_dir.mkdir(parents=True, exist_ok=True)

    index_entries: list[dict[str, Any]] = []
    unique_hashes: set[str] = set()
    new_objects_added = 0
    total_plaintext_bytes = 0

    if source_dir.is_dir():
        for path in sorted(source_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(source_dir).as_posix()
            if is_excluded_backup_relpath(f"honorarios/output/source-uploads/{rel}"):
                continue
            raw = path.read_bytes()
            digest = _sha256_bytes(raw)
            total_plaintext_bytes += len(raw)
            unique_hashes.add(digest)
            obj_path = objects_dir / f"{digest}.lpdfobj"
            if not obj_path.is_file():
                enc = _encrypt_vault_blob(raw, key, key_id)
                tmp_obj = obj_path.with_suffix(".lpdfobj.tmp")
                tmp_obj.write_bytes(enc)
                os.replace(tmp_obj, obj_path)
                new_objects_added += 1
            index_entries.append({
                "relpath": rel,
                "sha256": digest,
                "size": len(raw),
                "mtime_ns": path.stat().st_mtime_ns,
            })

    index_payload = json.dumps(
        {
            "schema_version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "key_id": key_id,
            "entries": index_entries,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    idx_path = vault_dir / "source_index.lpdfidx"
    tmp_idx = idx_path.with_suffix(".lpdfidx.tmp")
    tmp_idx.write_bytes(_encrypt_vault_blob(index_payload, key, key_id))
    os.replace(tmp_idx, idx_path)

    total_encrypted_bytes = idx_path.stat().st_size + sum(
        p.stat().st_size for p in objects_dir.glob("*.lpdfobj") if p.is_file()
    )
    summary = {
        "schema_version": 1,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "key_id": key_id,
        "file_count": len(index_entries),
        "unique_object_count": len(unique_hashes),
        "new_objects_added": new_objects_added,
        "total_plaintext_bytes": total_plaintext_bytes,
        "total_encrypted_bytes": total_encrypted_bytes,
    }
    summary_path = vault_dir / "source_vault_summary.json"
    tmp_sum = summary_path.with_suffix(".json.tmp")
    tmp_sum.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_sum, summary_path)
    return summary


def _archive_timestamp(path: Path) -> datetime:
    m = _ARCHIVE_STAMP_RE.match(path.name)
    if m:
        try:
            return datetime.strptime(f"{m.group(1)}{m.group(2)}", "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


def _select_archives_to_keep(
    archives: list[Path],
    *,
    keep_daily: int,
    keep_monthly: int,
) -> set[Path]:
    """Select encrypted archives to retain using daily + monthly GFS buckets."""
    if not archives:
        return set()
    ordered = sorted(archives, key=lambda p: (_archive_timestamp(p), p.name))
    if keep_daily <= 0 and keep_monthly <= 0:
        return set(ordered)

    kept: set[Path] = {ordered[-1]}
    if keep_monthly > 0:
        by_month: dict[str, Path] = {}
        for p in ordered:
            by_month[_archive_timestamp(p).strftime("%Y-%m")] = p
        for mk in sorted(by_month.keys())[-keep_monthly:]:
            kept.add(by_month[mk])

    if keep_daily > 0:
        by_day: dict[str, Path] = {}
        for p in ordered:
            by_day[_archive_timestamp(p).strftime("%Y-%m-%d")] = p
        for dk in sorted(by_day.keys())[-keep_daily:]:
            kept.add(by_day[dk])
        if keep_monthly == 0 and len(kept) < keep_daily:
            kept.update(ordered[-keep_daily:])

    return kept


def run_backup(
    *,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    translate_appdata: Path = DEFAULT_TRANSLATE_APPDATA,
    honorarios_root: Path = DEFAULT_HONORARIOS_ROOT,
    keep: int | None = None,
    keep_daily: int = DEFAULT_KEEP_DAILY,
    keep_monthly: int = DEFAULT_KEEP_MONTHLY,
    include_source_uploads: bool = False,
    sync_source_vault: bool = True,
    protect_fn: Callable[[bytes], bytes] = dpapi_protect,
    unprotect_fn: Callable[[bytes], bytes] = dpapi_unprotect,
) -> dict[str, Any]:
    effective_daily = keep if keep is not None else keep_daily
    effective_monthly = 0 if keep is not None else keep_monthly

    backup_root.mkdir(parents=True, exist_ok=True)
    archives_dir = backup_root / "archives"
    archives_dir.mkdir(parents=True, exist_ok=True)

    with _BackupFileLock(backup_root / ".backup.lock"):
        started_at = datetime.now(timezone.utc).isoformat()
        state_path = backup_root / BACKUP_STATE_FILENAME
        _atomic_write_json(
            state_path,
            {
                "schema_version": 1,
                "status": "running",
                "started_at": started_at,
                "pid": os.getpid(),
            },
        )
        try:
            key, key_id, key_path = load_or_create_master_key(
                backup_root,
                protect_fn=protect_fn,
                unprotect_fn=unprotect_fn,
            )
            entries, manifest = _collect_backup_entries(
                translate_appdata=translate_appdata,
                honorarios_root=honorarios_root,
                include_source_uploads=include_source_uploads,
            )
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
                for arcname, data in entries:
                    if is_excluded_backup_relpath(arcname):
                        raise BackupError(f"Secret exclusion violation blocked archiving: {arcname}")
                    zf.writestr(arcname, data)
            zip_bytes = buf.getvalue()
            encrypted = _encrypt_zip_payload(zip_bytes, key, key_id, manifest)
            archive_sha256 = _sha256_bytes(encrypted)

            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            archive_path = archives_dir / f"legalpdf_backup_{stamp}.lpdfbak"
            sidecar_path = archives_dir / f"legalpdf_backup_{stamp}.manifest.json"
            if archive_path.exists():
                suffix = secrets.token_hex(3)
                archive_path = archives_dir / f"legalpdf_backup_{stamp}_{suffix}.lpdfbak"
                sidecar_path = archives_dir / f"legalpdf_backup_{stamp}_{suffix}.manifest.json"

            tmp_archive = archive_path.with_suffix(".lpdfbak.tmp")
            tmp_archive.write_bytes(encrypted)
            os.replace(tmp_archive, archive_path)

            sidecar_summary = {
                "schema_version": 2,
                "created_at": manifest["created_at"],
                "archive_name": archive_path.name,
                "archive_size": len(encrypted),
                "key_id": key_id,
                "file_count": manifest["file_count"],
                "excluded_count": manifest["excluded_count"],
                "sqlite_summary": manifest["sqlite_summary"],
                "translate_outputs_summary": manifest["translate_outputs_summary"],
                "honorarios_summary": manifest["honorarios_summary"],
            }
            sidecar_path.write_text(json.dumps(sidecar_summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

            removed: list[str] = []
            existing_archives = sorted(archives_dir.glob("legalpdf_backup_*.lpdfbak"), key=lambda p: (_archive_timestamp(p), p.name))
            to_keep = _select_archives_to_keep(
                existing_archives,
                keep_daily=effective_daily,
                keep_monthly=effective_monthly,
            )
            for cand in existing_archives:
                if cand not in to_keep:
                    cand.unlink(missing_ok=True)
                    cand.with_suffix(".manifest.json").unlink(missing_ok=True)
                    removed.append(cand.name)

            source_vault_summary: dict[str, Any] = {"enabled": False}
            if sync_source_vault:
                source_vault_summary = _sync_encrypted_source_vault(
                    honorarios_root=honorarios_root,
                    backup_root=backup_root,
                    key=key,
                    key_id=key_id,
                )
        except Exception as exc:
            _atomic_write_json(
                state_path,
                {
                    "schema_version": 1,
                    "status": "failed",
                    "started_at": started_at,
                    "failed_at": datetime.now(timezone.utc).isoformat(),
                    "error_type": type(exc).__name__,
                },
            )
            raise

        _atomic_write_json(
            state_path,
            {
                "schema_version": 1,
                "status": "ok",
                "started_at": started_at,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "archive_name": archive_path.name,
                "archive_sha256": archive_sha256,
                "archive_size_bytes": len(encrypted),
                "key_id": key_id,
                "source_vault_object_count": int(source_vault_summary.get("unique_object_count", 0)),
            },
        )

    return {
        "status": "ok",
        "archive_path": str(archive_path),
        "archive_size_bytes": len(encrypted),
        "key_path": str(key_path),
        "key_id": key_id,
        "file_count": manifest["file_count"],
        "excluded_count": manifest["excluded_count"],
        "retention": {"keep_daily": effective_daily, "keep_monthly": effective_monthly},
        "pruned_archives": removed,
        "sqlite_summary": manifest["sqlite_summary"],
        "translate_outputs_summary": manifest["translate_outputs_summary"],
        "honorarios_summary": manifest["honorarios_summary"],
        "source_vault_summary": source_vault_summary,
    }


def backup_status(*, backup_root: Path = DEFAULT_BACKUP_ROOT) -> dict[str, Any]:
    archives_dir = backup_root / "archives"
    key_path = backup_root / "keys" / "master_key.dpapi"
    archives = sorted(archives_dir.glob("legalpdf_backup_*.lpdfbak"), key=lambda p: (_archive_timestamp(p), p.name)) if archives_dir.is_dir() else []
    total_bytes = sum(p.stat().st_size for p in archives)
    latest_info: dict[str, Any] = {}
    if archives:
        latest = archives[-1]
        sidecar = latest.with_suffix(".manifest.json")
        if sidecar.is_file():
            latest_info = json.loads(sidecar.read_text(encoding="utf-8"))
        else:
            latest_info = {"archive_name": latest.name, "archive_size": latest.stat().st_size}
    vault_summary_path = backup_root / "source-vault" / "source_vault_summary.json"
    vault_summary = json.loads(vault_summary_path.read_text(encoding="utf-8")) if vault_summary_path.is_file() else {"exists": False}
    return {
        "backup_root": str(backup_root),
        "key_configured": key_path.is_file(),
        "archive_count": len(archives),
        "total_archive_bytes": total_bytes,
        "latest": latest_info,
        "source_vault_summary": vault_summary,
        "local_backup_state": _read_json_safe(backup_root / BACKUP_STATE_FILENAME),
        "offdevice_sync_state": _read_json_safe(backup_root / OFFDEVICE_SYNC_STATE_FILENAME),
    }


def _load_key_from_recovery_file(recovery_key_path: Path) -> tuple[bytes, str]:
    if not recovery_key_path.is_file():
        raise BackupError(f"Recovery key file not found: {recovery_key_path}")
    payload = json.loads(recovery_key_path.read_text(encoding="utf-8"))
    raw = base64.b64decode(str(payload.get("key_b64") or ""))
    if len(raw) != 32:
        raise BackupError("Exported recovery key does not have length 32 bytes.")
    return raw, _sha256_bytes(raw)[:12]


def run_restore_test(
    *,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    archive_path: Path | None = None,
    recovery_key_path: Path | None = None,
    protect_fn: Callable[[bytes], bytes] = dpapi_protect,
    unprotect_fn: Callable[[bytes], bytes] = dpapi_unprotect,
) -> dict[str, Any]:
    archives_dir = backup_root / "archives"
    if archive_path is None:
        archives = sorted(archives_dir.glob("legalpdf_backup_*.lpdfbak"), key=lambda p: (_archive_timestamp(p), p.name))
        if not archives:
            raise BackupError("No backup archives found to restore-test.")
        archive_path = archives[-1]
    if not archive_path.is_file():
        raise BackupError(f"Archive not found: {archive_path}")

    if recovery_key_path is not None:
        key, key_id = _load_key_from_recovery_file(recovery_key_path)
        unlock_mode = "recovery_key"
    else:
        key, key_id, _key_path = load_or_create_master_key(
            backup_root,
            protect_fn=protect_fn,
            unprotect_fn=unprotect_fn,
        )
        unlock_mode = "dpapi"

    header_obj, zip_bytes = _decrypt_archive_bytes(archive_path.read_bytes(), key)
    if header_obj.get("key_id") and header_obj["key_id"] != key_id:
        raise BackupError("Archive key_id does not match active master key.")

    with tempfile.TemporaryDirectory(prefix="legalpdf-restore-verify-") as tmp_dir:
        restore_dir = Path(tmp_dir)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
            names = zf.namelist()
            secret_hits = [n for n in names if n != "manifest.json" and is_excluded_backup_relpath(n)]
            if secret_hits:
                raise BackupError(f"Credential/secret exclusion check failed in archive: {secret_hits}")
            zf.extractall(restore_dir)

        manifest_data = json.loads((restore_dir / "manifest.json").read_text(encoding="utf-8"))
        for entry in manifest_data.get("files") or []:
            extracted = restore_dir / entry["arcname"]
            if not extracted.is_file():
                raise BackupError(f"Missing extracted file in restore check: {entry['arcname']}")
            if _sha256_bytes(extracted.read_bytes()) != entry["sha256"]:
                raise BackupError(f"Checksum mismatch during restore verification: {entry['arcname']}")

        sqlite_verified: dict[str, Any] = {"exists": False}
        restored_db = restore_dir / "translate_appdata" / "job_log.sqlite3"
        if restored_db.is_file():
            conn = sqlite3.connect(f"file:{restored_db}?mode=ro", uri=True)
            try:
                cur = conn.cursor()
                integrity = [row[0] for row in cur.execute("PRAGMA integrity_check").fetchall()]
                tables = [row[0] for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
                counts = {t: int(cur.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in tables}
                if integrity != ["ok"]:
                    raise BackupError(f"Restored SQLite failed PRAGMA integrity_check: {integrity}")
                sqlite_verified = {"exists": True, "integrity_check": integrity, "table_row_counts": counts}
            finally:
                conn.close()

        honorarios_verified: dict[str, int] = {}
        for name in ("duplicate-index.json", "gmail-draft-log.json", "court-emails.json"):
            target = restore_dir / "honorarios" / "data" / name
            if target.is_file():
                parsed = json.loads(target.read_text(encoding="utf-8"))
                honorarios_verified[name] = len(parsed) if isinstance(parsed, (list, dict)) else 0

    source_vault_verified: dict[str, Any] = {"exists": False}
    vault_dir = backup_root / "source-vault"
    idx_path = vault_dir / "source_index.lpdfidx"
    if idx_path.is_file():
        idx_hdr, idx_raw = _decrypt_vault_blob(idx_path.read_bytes(), key)
        if idx_hdr.get("key_id") and idx_hdr["key_id"] != key_id:
            raise BackupError("Source-vault index key_id does not match active key.")
        idx_data = json.loads(idx_raw.decode("utf-8"))
        entries_list = idx_data.get("entries") or []
        verified_hashes: set[str] = set()
        for item in entries_list:
            digest = str(item.get("sha256") or "")
            if not digest or digest in verified_hashes:
                continue
            obj_file = vault_dir / "objects" / f"{digest}.lpdfobj"
            if not obj_file.is_file():
                raise BackupError(f"Missing encrypted source-vault object: {obj_file.name}")
            _obj_hdr, obj_raw = _decrypt_vault_blob(obj_file.read_bytes(), key)
            if _sha256_bytes(obj_raw) != digest:
                raise BackupError(f"Corrupt encrypted source-vault object: {obj_file.name}")
            verified_hashes.add(digest)
        source_vault_verified = {
            "exists": True,
            "file_count": len(entries_list),
            "unique_objects_verified": len(verified_hashes),
        }

    return {
        "status": "ok",
        "unlock_mode": unlock_mode,
        "archive_name": archive_path.name,
        "verified_file_count": len(manifest_data.get("files") or []),
        "tracked_outputs_verified": len(manifest_data.get("tracked_outputs") or []),
        "secret_file_count": 0,
        "sqlite_verified": sqlite_verified,
        "honorarios_verified": honorarios_verified,
        "source_vault_verified": source_vault_verified,
    }


def export_recovery_key(
    *,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    out_path: Path | None = None,
    protect_fn: Callable[[bytes], bytes] = dpapi_protect,
    unprotect_fn: Callable[[bytes], bytes] = dpapi_unprotect,
) -> dict[str, Any]:
    target = (out_path or DEFAULT_RECOVERY_KEY_PATH).resolve(strict=False)
    vault_res = backup_root.resolve(strict=False)
    if target == vault_res or vault_res in target.parents:
        raise BackupError(
            "Refusing to store the recovery key inside the backup vault directory; "
            "store it in a separate local path or offline medium."
        )
    if _is_cloud_sync_path(target):
        raise BackupError(
            "Refusing to store the recovery key inside a cloud-synced folder (such as OneDrive) "
            "so it never coexists with cloud-synced encrypted archives."
        )
    key, key_id, _ = load_or_create_master_key(backup_root, protect_fn=protect_fn, unprotect_fn=unprotect_fn)
    target.parent.mkdir(parents=True, exist_ok=True)
    _harden_windows_acl(target.parent)
    payload = {
        "schema_version": 1,
        "key_id": key_id,
        "algorithm": "AES-256-GCM",
        "key_b64": base64.b64encode(key).decode("ascii"),
        "exported_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    _harden_windows_acl(target)
    return {
        "status": "ok",
        "recovery_key_file": str(target),
        "key_id": key_id,
    }


def generate_recovery_sheet(
    *,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    out_path: Path | None = None,
    protect_fn: Callable[[bytes], bytes] = dpapi_protect,
    unprotect_fn: Callable[[bytes], bytes] = dpapi_unprotect,
) -> dict[str, Any]:
    """Write a printable offline recovery sheet to a non-vault, non-cloud ACL-hardened file."""
    target = (out_path or DEFAULT_RECOVERY_SHEET_PATH).resolve(strict=False)
    vault_res = backup_root.resolve(strict=False)
    if target == vault_res or vault_res in target.parents:
        raise BackupError(
            "Refusing to store the recovery sheet inside the backup vault directory; "
            "store it in a separate local path or offline medium."
        )
    if _is_cloud_sync_path(target):
        raise BackupError(
            "Refusing to store the recovery sheet inside a cloud-synced folder (such as OneDrive or Google Drive) "
            "so it never coexists with cloud-synced encrypted archives."
        )
    key, key_id, _ = load_or_create_master_key(backup_root, protect_fn=protect_fn, unprotect_fn=unprotect_fn)
    key_b64 = base64.b64encode(key).decode("ascii")
    json_payload_bytes = json.dumps(
        {
            "schema_version": 1,
            "key_id": key_id,
            "algorithm": "AES-256-GCM",
            "key_b64": key_b64,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    key_fingerprint = _sha256_bytes(json_payload_bytes)
    target.parent.mkdir(parents=True, exist_ok=True)
    _harden_windows_acl(target.parent)
    sheet_text = (
        "========================================================================\n"
        "LEGALPDF ENCRYPTED BACKUP - OFFLINE DISASTER RECOVERY SHEET\n"
        "========================================================================\n"
        f"Generated UTC      : {datetime.now(timezone.utc).isoformat()}\n"
        "Algorithm          : AES-256-GCM (authenticated ZIP + encrypted source vault)\n"
        f"Key ID             : {key_id}\n"
        f"Key SHA-256 Check  : {key_fingerprint}\n"
        "\n"
        "BASE64 MASTER RECOVERY KEY (KEEP STRICTLY OFFLINE - NEVER CLOUD SYNC):\n"
        f"{key_b64}\n"
        "\n"
        "CRITICAL SECURITY RULE:\n"
        "- NEVER copy this sheet or master_recovery_key.json into OneDrive,\n"
        "  Google Drive, Dropbox, or alongside LegalPDF-Backups archives.\n"
        "- Store this printout / JSON key separately on an offline USB drive,\n"
        "  password manager, or physical safe.\n"
        "\n"
        "NEW-COMPUTER RESTORE VERIFICATION STEPS:\n"
        "1. Save master_recovery_key.json (or recreate JSON with schema_version=1,\n"
        "   key_id, algorithm='AES-256-GCM', key_b64=<above>) to a local folder.\n"
        "2. Copy your encrypted off-device backup folder (archives/ + source-vault/)\n"
        "   to e.g. C:\\RestoreTest\\LegalPDF-Backups.\n"
        "3. Run from C:\\Users\\FA507\\.codex\\legalpdf_translate:\n"
        "   .\\.venv311\\Scripts\\python.exe tooling/legalpdf_backup.py restore-test \\\n"
        "     --backup-root C:\\RestoreTest\\LegalPDF-Backups \\\n"
        "     --recovery-key <LOCAL_PATH_TO_master_recovery_key.json>\n"
        "========================================================================\n"
    )
    tmp = target.with_suffix(".txt.tmp")
    tmp.write_text(sheet_text, encoding="utf-8")
    os.replace(tmp, target)
    _harden_windows_acl(target)
    return {
        "status": "ok",
        "recovery_sheet_file": str(target),
        "key_id": key_id,
        "key_fingerprint": key_fingerprint,
        "acl_hardened": True,
    }


def _is_valid_encrypted_archive(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(len(ARCHIVE_MAGIC)) == ARCHIVE_MAGIC
    except OSError:
        return False


def _wait_and_verify_local_backup(
    src_root: Path,
    *,
    require_local_ok: bool,
    wait_for_local_seconds: int,
    max_local_age_hours: float,
    poll_interval_seconds: float,
) -> dict[str, Any] | None:
    """Optionally wait for an active local backup lock and verify completed local state."""
    lock_path = src_root / ".backup.lock"
    state_path = src_root / BACKUP_STATE_FILENAME
    deadline = time.monotonic() + max(0, int(wait_for_local_seconds))

    while True:
        state = _read_json_safe(state_path)
        active = lock_path.exists() or state.get("status") == "running"
        if not active:
            break
        if time.monotonic() >= deadline:
            raise BackupError("Timed out waiting for local encrypted backup to finish before off-device sync.")
        time.sleep(max(0.05, float(poll_interval_seconds)))

    if not require_local_ok:
        return None

    state = _read_json_safe(state_path)
    if state.get("status") != "ok":
        status_label = str(state.get("status") or "missing")
        raise BackupError(
            f"Refusing off-device sync: local backup status is '{status_label}', expected 'ok'."
        )

    archive_name = str(state.get("archive_name") or "").strip()
    if not archive_name:
        raise BackupError("Refusing off-device sync: local backup state is missing archive_name.")
    archive_path = src_root / "archives" / archive_name
    if not _is_valid_encrypted_archive(archive_path):
        raise BackupError(f"Refusing off-device sync: verified local archive missing or invalid: {archive_name}")

    expected_sha = str(state.get("archive_sha256") or "").strip()
    if expected_sha and _sha256_bytes(archive_path.read_bytes()) != expected_sha:
        raise BackupError(f"Refusing off-device sync: local archive SHA-256 mismatch for {archive_name}")

    completed_raw = str(state.get("completed_at") or "").strip()
    if max_local_age_hours > 0:
        if not completed_raw:
            raise BackupError("Refusing off-device sync: local backup state is missing completed_at timestamp.")
        try:
            completed_dt = datetime.fromisoformat(completed_raw)
            if completed_dt.tzinfo is None:
                completed_dt = completed_dt.replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise BackupError("Refusing off-device sync: invalid local backup completed_at timestamp.") from exc
        if (datetime.now(timezone.utc) - completed_dt) > timedelta(hours=float(max_local_age_hours)):
            raise BackupError(
                f"Refusing off-device sync: latest local backup ({completed_raw}) is older than {max_local_age_hours}h."
            )

    return {
        "archive_name": archive_name,
        "completed_at": completed_raw,
    }


def _cleanup_orphan_tmp_files(dst_root: Path) -> int:
    """Remove abandoned *.tmp transfer files in off-device target without touching real backups."""
    cleaned = 0
    for rel_dir in ("archives", "source-vault", "source-vault/objects"):
        d = dst_root / rel_dir
        if not d.is_dir():
            continue
        for item in d.iterdir():
            if item.is_file() and item.name.endswith(".tmp"):
                try:
                    item.unlink(missing_ok=True)
                    cleaned += 1
                except OSError:
                    pass
    return cleaned


def sync_offdevice(
    *,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    dest: Path,
    dry_run: bool = False,
    keep_daily: int = DEFAULT_KEEP_DAILY,
    keep_monthly: int = DEFAULT_KEEP_MONTHLY,
    prune_offdevice: bool = True,
    require_local_ok: bool = False,
    wait_for_local_seconds: int = 0,
    max_local_age_hours: float = 0.0,
    poll_interval_seconds: float = 1.0,
) -> dict[str, Any]:
    """Copy encrypted archives and deduplicated source-vault objects off-device safely.

    Safety guarantees:
    - Optionally waits for active local backup lock and verifies local backup_state.json == ok + SHA-256.
    - Verifies destination drive/mount availability before copying or pruning.
    - Refuses if dest is inside backup_root, inside DEFAULT_RECOVERY_KEY_PATH.parent,
      or already contains any recovery key or DPAPI blob.
    - Refuses if backup_root has zero valid ARCHIVE_MAGIC (.lpdfbak) files, preventing
      an empty or damaged local vault from wiping remote archives.
    - Cleans stale .tmp partials on recovery, cleans partial .tmp on interrupted I/O without
      pruning existing off-device archives, and never deletes encrypted source-vault objects (*.lpdfobj).
    """
    src_root = backup_root.resolve(strict=False)
    dst_root = dest.resolve(strict=False)
    key_dir = DEFAULT_RECOVERY_KEY_PATH.parent.resolve(strict=False)
    sync_state_path = src_root / OFFDEVICE_SYNC_STATE_FILENAME

    def _record_sync_state(payload: dict[str, Any]) -> None:
        if dry_run or not src_root.exists():
            return
        try:
            _atomic_write_json(sync_state_path, payload)
        except OSError:
            pass

    if dst_root == src_root or src_root in dst_root.parents:
        raise BackupError("Off-device sync destination must be outside backup_root.")
    if dst_root == key_dir or key_dir in dst_root.parents:
        raise BackupError("Off-device sync destination must not reside inside the recovery key folder.")

    try:
        verified_local = _wait_and_verify_local_backup(
            src_root,
            require_local_ok=require_local_ok,
            wait_for_local_seconds=wait_for_local_seconds,
            max_local_age_hours=max_local_age_hours,
            poll_interval_seconds=poll_interval_seconds,
        )

        if os.name == "nt" and dst_root.drive:
            drive_root = Path(f"{dst_root.drive}\\")
            if not drive_root.exists():
                raise BackupError(f"Off-device destination drive {drive_root} is unavailable or not mounted.")

        if dst_root.exists():
            for existing in dst_root.rglob("*"):
                if not existing.is_file():
                    continue
                low = existing.name.lower()
                if (
                    ("recovery" in low and (low.endswith(".json") or low.endswith(".txt")))
                    or low.endswith(".dpapi")
                    or "master_key" in low
                    or low == "recovery_sheet.txt"
                ):
                    raise BackupError(
                        f"Refusing off-device sync: key material ({existing.name}) must never coexist with off-device archives."
                    )

        archives_src = src_root / "archives"
        valid_local_archives = (
            sorted(
                (p for p in archives_src.glob("legalpdf_backup_*.lpdfbak") if _is_valid_encrypted_archive(p)),
                key=lambda p: (_archive_timestamp(p), p.name),
            )
            if archives_src.is_dir()
            else []
        )
        if not valid_local_archives:
            raise BackupError(
                "Refusing off-device sync: local vault has no valid encrypted archives (LPDFBAK1)."
            )

        cleaned_orphan_tmp_count = 0 if dry_run else _cleanup_orphan_tmp_files(dst_root)
        copied: list[str] = []
        skipped_unchanged: list[str] = []
        pruned_offdevice: list[str] = []

        def _sync_file(src_file: Path, rel_str: str) -> None:
            dst_file = dst_root / rel_str
            src_st = src_file.stat()
            if dst_file.is_file():
                dst_st = dst_file.stat()
                if dst_st.st_size == src_st.st_size and int(dst_st.st_mtime) == int(src_st.st_mtime):
                    skipped_unchanged.append(rel_str)
                    return
            if not dry_run:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst_file.with_name(f"{dst_file.name}.tmp")
                try:
                    shutil.copy2(src_file, tmp)
                    os.replace(tmp, dst_file)
                except OSError as exc:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise BackupError(f"Off-device sync interrupted while writing {rel_str}: {exc}") from exc
            copied.append(rel_str)

        expected_archive_names: set[str] = set()
        for arch in valid_local_archives:
            expected_archive_names.add(arch.name)
            _sync_file(arch, f"archives/{arch.name}")
            sidecar = arch.with_suffix(".manifest.json")
            if sidecar.is_file():
                _sync_file(sidecar, f"archives/{sidecar.name}")

        archives_dst = dst_root / "archives"
        existing_dest_archives = (
            sorted(archives_dst.glob("legalpdf_backup_*.lpdfbak"), key=lambda p: (_archive_timestamp(p), p.name))
            if archives_dst.is_dir()
            else []
        )
        if dry_run:
            simulated_by_name = {p.name: p for p in existing_dest_archives}
            for arch in valid_local_archives:
                simulated_by_name.setdefault(arch.name, archives_dst / arch.name)
            dest_archive_pool = sorted(simulated_by_name.values(), key=lambda p: (_archive_timestamp(p), p.name))
        else:
            dest_archive_pool = (
                sorted(archives_dst.glob("legalpdf_backup_*.lpdfbak"), key=lambda p: (_archive_timestamp(p), p.name))
                if archives_dst.is_dir()
                else []
            )

        dest_archive_count_after = len(dest_archive_pool)
        if prune_offdevice and len(dest_archive_pool) > 1:
            ts_override = {p: _archive_timestamp(p) for p in dest_archive_pool}
            ordered = sorted(dest_archive_pool, key=lambda p: (ts_override[p], p.name))
            to_keep = _select_archives_to_keep(
                ordered,
                keep_daily=keep_daily,
                keep_monthly=keep_monthly,
            )
            if not to_keep:
                to_keep = {ordered[-1]}
            for cand in ordered:
                if cand not in to_keep and dest_archive_count_after > 1:
                    pruned_offdevice.append(f"archives/{cand.name}")
                    dest_archive_count_after -= 1
                    if not dry_run and cand.exists():
                        cand.unlink(missing_ok=True)
                        cand.with_suffix(".manifest.json").unlink(missing_ok=True)

        vault_src = src_root / "source-vault"
        if vault_src.is_dir():
            for name in ("source_index.lpdfidx", "source_vault_summary.json"):
                cand = vault_src / name
                if cand.is_file():
                    _sync_file(cand, f"source-vault/{name}")
            objects_src = vault_src / "objects"
            if objects_src.is_dir():
                for obj in sorted(objects_src.glob("*.lpdfobj")):
                    if obj.is_file():
                        _sync_file(obj, f"source-vault/objects/{obj.name}")
    except BackupError as exc:
        _record_sync_state(
            {
                "schema_version": 1,
                "status": "failed",
                "dest": str(dst_root),
                "failed_at": datetime.now(timezone.utc).isoformat(),
                "error": str(exc),
            }
        )
        raise

    result: dict[str, Any] = {
        "status": "ok",
        "dry_run": dry_run,
        "dest": str(dst_root),
        "copied_count": len(copied),
        "skipped_unchanged_count": len(skipped_unchanged),
        "pruned_offdevice_count": len(pruned_offdevice),
        "dest_archive_count_after": dest_archive_count_after,
        "keys_excluded": True,
        "source_objects_never_deleted": True,
        "local_backup_verified": bool(require_local_ok),
        "cleaned_orphan_tmp_count": cleaned_orphan_tmp_count,
    }
    if verified_local is not None:
        result["verified_archive_name"] = verified_local["archive_name"]

    _record_sync_state(
        {
            "schema_version": 1,
            "status": "ok",
            "dest": str(dst_root),
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "copied_count": len(copied),
            "skipped_unchanged_count": len(skipped_unchanged),
            "dest_archive_count_after": dest_archive_count_after,
            "local_backup_verified": bool(require_local_ok),
            "verified_archive_name": result.get("verified_archive_name", ""),
        }
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Encrypted LegalPDF backup manager")
    parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    parser.add_argument("--translate-appdata", type=Path, default=DEFAULT_TRANSLATE_APPDATA)
    parser.add_argument("--honorarios-root", type=Path, default=DEFAULT_HONORARIOS_ROOT)
    sub = parser.add_subparsers(dest="command", required=True)

    p_bak = sub.add_parser("backup", help="Run encrypted backup")
    p_bak.add_argument("--keep", type=int, default=None, help="Override with flat archive count (disables GFS monthly)")
    p_bak.add_argument("--keep-daily", type=int, default=DEFAULT_KEEP_DAILY)
    p_bak.add_argument("--keep-monthly", type=int, default=DEFAULT_KEEP_MONTHLY)
    p_bak.add_argument("--include-source-uploads", action="store_true")
    p_bak.add_argument("--no-source-vault", action="store_true")

    sub.add_parser("status", help="Inspect encrypted backup status")

    p_res = sub.add_parser("restore-test", help="Decrypt and verify latest backup in an isolated temp folder")
    p_res.add_argument("--archive", type=Path, default=None)
    p_res.add_argument("--recovery-key", type=Path, default=None)

    p_exp = sub.add_parser("export-recovery-key", help="Export base64 recovery key to an ACL-hardened non-vault file")
    p_exp.add_argument("--out", type=Path, default=None)

    p_sheet = sub.add_parser("recovery-sheet", help="Generate printable ACL-hardened recovery sheet outside vault and cloud folders")
    p_sheet.add_argument("--out", type=Path, default=None)

    p_sync = sub.add_parser("sync-offdevice", help="Copy encrypted archives and source vault to an off-device folder")
    p_sync.add_argument("--dest", type=Path, required=True)
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--keep-daily", type=int, default=DEFAULT_KEEP_DAILY)
    p_sync.add_argument("--keep-monthly", type=int, default=DEFAULT_KEEP_MONTHLY)
    p_sync.add_argument("--no-prune", action="store_true")
    p_sync.add_argument("--require-local-ok", action="store_true")
    p_sync.add_argument("--wait-for-local-seconds", type=int, default=0)
    p_sync.add_argument("--max-local-age-hours", type=float, default=0.0)

    args = parser.parse_args(argv)
    if args.command == "backup":
        res = run_backup(
            backup_root=args.backup_root,
            translate_appdata=args.translate_appdata,
            honorarios_root=args.honorarios_root,
            keep=args.keep,
            keep_daily=args.keep_daily,
            keep_monthly=args.keep_monthly,
            include_source_uploads=args.include_source_uploads,
            sync_source_vault=not args.no_source_vault,
        )
    elif args.command == "status":
        res = backup_status(backup_root=args.backup_root)
    elif args.command == "restore-test":
        res = run_restore_test(
            backup_root=args.backup_root,
            archive_path=args.archive,
            recovery_key_path=args.recovery_key,
        )
    elif args.command == "export-recovery-key":
        res = export_recovery_key(backup_root=args.backup_root, out_path=args.out)
    elif args.command == "recovery-sheet":
        res = generate_recovery_sheet(backup_root=args.backup_root, out_path=args.out)
    else:
        res = sync_offdevice(
            backup_root=args.backup_root,
            dest=args.dest,
            dry_run=args.dry_run,
            keep_daily=args.keep_daily,
            keep_monthly=args.keep_monthly,
            prune_offdevice=not args.no_prune,
            require_local_ok=args.require_local_ok,
            wait_for_local_seconds=args.wait_for_local_seconds,
            max_local_age_hours=args.max_local_age_hours,
        )

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
