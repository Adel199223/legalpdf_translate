from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tooling import legalpdf_backup as bak  # noqa: E402


def _xor_protect(data: bytes) -> bytes:
    return b"XOR1" + bytes(b ^ 0x5A for b in data)


def _xor_unprotect(data: bytes) -> bytes:
    assert data.startswith(b"XOR1")
    return bytes(b ^ 0x5A for b in data[4:])


def _seed_synthetic_sources(root: Path) -> tuple[Path, Path]:
    translate_app = root / "appdata_translate"
    translate_app.mkdir(parents=True)
    db_path = translate_app / "job_log.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE job_runs (id INTEGER PRIMARY KEY, status TEXT, target_lang TEXT)")
    conn.execute("INSERT INTO job_runs VALUES (1, 'completed', 'PT')")
    conn.execute("INSERT INTO job_runs VALUES (2, 'completed', 'AR')")
    conn.commit()
    conn.close()

    (translate_app / "settings.json").write_text('{"ui_scale": 1.0}', encoding="utf-8")
    (translate_app / "google_photos_picker_token.json").write_text('{"token": "FAKE_SECRET"}', encoding="utf-8")
    (translate_app / "diagnostics").mkdir()
    (translate_app / "diagnostics" / "huge_diag.json").write_text("{}", encoding="utf-8")

    hon_root = root / "honorarios"
    (hon_root / "data").mkdir(parents=True)
    (hon_root / "config").mkdir(parents=True)
    (hon_root / "output" / "pdf").mkdir(parents=True)

    (hon_root / "data" / "duplicate-index.json").write_text(json.dumps([{"case_number": "1/26.0TSTXX"}]), encoding="utf-8")
    (hon_root / "data" / "gmail-draft-log.json").write_text(json.dumps([{"draft_id": "d1"}]), encoding="utf-8")
    (hon_root / "data" / "court-emails.json").write_text(json.dumps([{"key": "c1"}]), encoding="utf-8")
    (hon_root / "config" / "profile.json").write_text('{"name": "Example"}', encoding="utf-8")
    (hon_root / "config" / "ai.local.json").write_text('{"gemini_api_key": "FAKE_GEMINI_KEY"}', encoding="utf-8")
    (hon_root / "config" / "gmail.local.json").write_text('{"client_secret": "FAKE_SECRET"}', encoding="utf-8")
    (hon_root / "config" / "gmail-token.local.json").write_text('{"refresh_token": "FAKE_REFRESH"}', encoding="utf-8")
    (hon_root / "output" / "pdf" / "sample.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    return translate_app, hon_root


def test_encrypted_backup_excludes_credentials_and_verifies_isolated_restore(tmp_path: Path) -> None:
    translate_app, hon_root = _seed_synthetic_sources(tmp_path)
    backup_root = tmp_path / "vault"

    res = bak.run_backup(
        backup_root=backup_root,
        translate_appdata=translate_app,
        honorarios_root=hon_root,
        keep=2,
        protect_fn=_xor_protect,
        unprotect_fn=_xor_unprotect,
    )
    assert res["status"] == "ok"
    assert res["excluded_count"] >= 4
    archive_file = Path(res["archive_path"])
    assert archive_file.is_file()
    raw_blob = archive_file.read_bytes()
    assert raw_blob.startswith(bak.ARCHIVE_MAGIC)
    assert b"FAKE_GEMINI_KEY" not in raw_blob
    assert b"FAKE_REFRESH" not in raw_blob
    assert b"Example" not in raw_blob  # encrypted ciphertext

    restored = bak.run_restore_test(
        backup_root=backup_root,
        archive_path=archive_file,
        protect_fn=_xor_protect,
        unprotect_fn=_xor_unprotect,
    )
    assert restored["status"] == "ok"
    assert restored["secret_file_count"] == 0
    assert restored["sqlite_verified"]["integrity_check"] == ["ok"]
    assert restored["sqlite_verified"]["table_row_counts"]["job_runs"] == 2
    assert restored["honorarios_verified"]["duplicate-index.json"] == 1
    assert restored["honorarios_verified"]["gmail-draft-log.json"] == 1
    assert restored["honorarios_verified"]["court-emails.json"] == 1


def test_backup_retention_and_recovery_key_export_never_prints_secret(tmp_path: Path, capsys) -> None:
    translate_app, hon_root = _seed_synthetic_sources(tmp_path)
    backup_root = tmp_path / "vault_ret"

    # Use native DPAPI on Windows so DPAPI wrap/unwrap is verified live too.
    kwargs = {} if os.name == "nt" else {"protect_fn": _xor_protect, "unprotect_fn": _xor_unprotect}
    for _ in range(3):
        bak.run_backup(
            backup_root=backup_root,
            translate_appdata=translate_app,
            honorarios_root=hon_root,
            keep=2,
            **kwargs,
        )
    status = bak.backup_status(backup_root=backup_root)
    assert status["archive_count"] == 2
    assert status["key_configured"] is True

    key_out = tmp_path / "RecoveryKeyDir" / "exported_key.json"
    exported = bak.export_recovery_key(backup_root=backup_root, out_path=key_out, **kwargs)
    assert exported["status"] == "ok"
    assert key_out.is_file()
    exported_json = json.loads(key_out.read_text(encoding="utf-8"))
    assert "key_b64" in exported_json
    assert "key_b64" not in json.dumps(exported)
    captured = capsys.readouterr()
    assert exported_json["key_b64"] not in captured.out


def test_gfs_30_daily_12_monthly_retention_and_tracked_docx_source_vault_and_offdevice_sync(tmp_path: Path) -> None:
    import pytest

    translate_app, hon_root = _seed_synthetic_sources(tmp_path)
    out_docx = tmp_path / "translated_outputs" / "case_sample.docx"
    out_docx.parent.mkdir(parents=True)
    out_docx.write_bytes(b"PK\x03\x04FAKE_DOCX_CONTENT")

    db_path = translate_app / "job_log.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("ALTER TABLE job_runs ADD COLUMN output_docx_path TEXT")
    conn.execute("UPDATE job_runs SET output_docx_path = ? WHERE id = 1", (str(out_docx),))
    conn.commit()
    conn.close()

    (hon_root / "output" / "attachments").mkdir(parents=True)
    (hon_root / "output" / "attachments" / "receipt_note.pdf").write_bytes(b"%PDF-1.4\n%%ATT\n")
    (hon_root / "output" / "source-uploads").mkdir(parents=True)
    (hon_root / "output" / "source-uploads" / "summons_src.pdf").write_bytes(b"%PDF-1.4\n%%SRC\n")

    backup_root = tmp_path / "vault_full"
    # Seed 45 daily archive names across multiple days & 15 months to test GFS selection
    archives_dir = backup_root / "archives"
    archives_dir.mkdir(parents=True)
    from datetime import datetime, timedelta, timezone
    base_dt = datetime(2026, 12, 4, 20, 30, 0, tzinfo=timezone.utc)
    # Create 15 monthly older backups + 35 recent daily backups
    seeded: list[Path] = []
    for m_off in range(1, 16):
        dt = (base_dt - timedelta(days=31 * m_off)).replace(day=15)
        p = archives_dir / f"legalpdf_backup_{dt.strftime('%Y%m%dT%H%M%SZ')}.lpdfbak"
        p.write_bytes(b"dummy")
        seeded.append(p)
    for d_off in range(1, 36):
        dt = base_dt - timedelta(days=d_off)
        p = archives_dir / f"legalpdf_backup_{dt.strftime('%Y%m%dT%H%M%SZ')}.lpdfbak"
        p.write_bytes(b"dummy")
        seeded.append(p)

    # Verify GFS retention keeps at most 30 distinct daily + 12 distinct monthly
    kept = bak._select_archives_to_keep(sorted(seeded), keep_daily=30, keep_monthly=12)
    kept_days = {bak._archive_timestamp(p).strftime("%Y-%m-%d") for p in kept}
    assert len(kept) < len(seeded)
    assert len(kept_days) <= 42

    # Run live-style backup with tracked .docx, attachments, and deduplicated source-vault
    res = bak.run_backup(
        backup_root=backup_root,
        translate_appdata=translate_app,
        honorarios_root=hon_root,
        protect_fn=_xor_protect,
        unprotect_fn=_xor_unprotect,
    )
    assert res["status"] == "ok"
    assert res["retention"] == {"keep_daily": 30, "keep_monthly": 12}
    assert res["translate_outputs_summary"]["tracked_outputs_count"] == 1
    assert res["source_vault_summary"]["file_count"] == 1
    assert res["source_vault_summary"]["unique_object_count"] == 1
    assert len(res["pruned_archives"]) > 0

    # Recovery key refuses vault dir and cloud sync dir
    with pytest.raises(bak.BackupError):
        bak.export_recovery_key(backup_root=backup_root, out_path=backup_root / "recovery" / "key.json", protect_fn=_xor_protect, unprotect_fn=_xor_unprotect)
    with pytest.raises(bak.BackupError):
        bak.export_recovery_key(backup_root=backup_root, out_path=tmp_path / "OneDrive" / "key.json", protect_fn=_xor_protect, unprotect_fn=_xor_unprotect)

    # Export to separate safe path & verify cross-machine restore-test WITHOUT DPAPI
    safe_key = tmp_path / "SafeOfflineKey" / "master_recovery_key.json"
    bak.export_recovery_key(backup_root=backup_root, out_path=safe_key, protect_fn=_xor_protect, unprotect_fn=_xor_unprotect)
    cross_res = bak.run_restore_test(
        backup_root=backup_root,
        recovery_key_path=safe_key,
    )
    assert cross_res["status"] == "ok"
    assert cross_res["unlock_mode"] == "recovery_key"
    assert cross_res["tracked_outputs_verified"] == 1
    assert cross_res["source_vault_verified"] == {"exists": True, "file_count": 1, "unique_objects_verified": 1}

    # Off-device sync copies archives + source-vault ONLY (never keys/) and refuses coexisting recovery keys
    off_dest = tmp_path / "OffDeviceMirror"
    sync_res = bak.sync_offdevice(backup_root=backup_root, dest=off_dest)
    assert sync_res["keys_excluded"] is True
    assert (off_dest / "archives").is_dir()
    assert (off_dest / "source-vault" / "source_index.lpdfidx").is_file()
    assert not (off_dest / "keys").exists()

    (off_dest / "master_recovery_key.json").write_text("{}", encoding="utf-8")
    with pytest.raises(bak.BackupError):
        bak.sync_offdevice(backup_root=backup_root, dest=off_dest)


def test_offdevice_sync_resists_local_wipe_preserves_objects_and_writes_recovery_sheet(tmp_path: Path, capsys) -> None:
    import pytest

    translate_app, hon_root = _seed_synthetic_sources(tmp_path)
    (hon_root / "output" / "source-uploads").mkdir(parents=True)
    (hon_root / "output" / "source-uploads" / "notice_1.pdf").write_bytes(b"%PDF-1.4\n%%ONE\n")

    backup_root = tmp_path / "vault_protect"
    res = bak.run_backup(
        backup_root=backup_root,
        translate_appdata=translate_app,
        honorarios_root=hon_root,
        protect_fn=_xor_protect,
        unprotect_fn=_xor_unprotect,
    )
    assert res["status"] == "ok"
    local_archive = Path(res["archive_path"])

    safe_key = tmp_path / "OfflineKeyOnly" / "master_recovery_key.json"
    bak.export_recovery_key(backup_root=backup_root, out_path=safe_key, protect_fn=_xor_protect, unprotect_fn=_xor_unprotect)

    off_dest = tmp_path / "OffDeviceCloud"
    # Sync valid local backup to off-device folder
    sync1 = bak.sync_offdevice(backup_root=backup_root, dest=off_dest)
    assert sync1["copied_count"] >= 4
    assert sync1["dest_archive_count_after"] == 1
    assert sync1["source_objects_never_deleted"] is True

    # Seed an extra older valid off-device archive and run another local backup after removing the first local archive:
    # off-device retention must NOT blindly delete valid historical off-device copies.
    older_off = off_dest / "archives" / "legalpdf_backup_20261101T203000Z.lpdfbak"
    older_off.write_bytes(local_archive.read_bytes())
    local_archive.unlink()
    local_archive.with_suffix(".manifest.json").unlink(missing_ok=True)

    # If local vault is now completely empty, sync_offdevice MUST refuse rather than deleting off-device archives
    with pytest.raises(bak.BackupError):
        bak.sync_offdevice(backup_root=backup_root, dest=off_dest)
    assert older_off.is_file()

    # Now create a fresh local backup and add a second source object; old object & old off-device archive survive
    (hon_root / "output" / "source-uploads" / "notice_2.pdf").write_bytes(b"%PDF-1.4\n%%TWO\n")
    res2 = bak.run_backup(
        backup_root=backup_root,
        translate_appdata=translate_app,
        honorarios_root=hon_root,
        protect_fn=_xor_protect,
        unprotect_fn=_xor_unprotect,
    )
    assert res2["status"] == "ok"
    sync2 = bak.sync_offdevice(backup_root=backup_root, dest=off_dest)
    assert sync2["dest_archive_count_after"] == 2
    assert older_off.is_file()

    # Verify full restore-test works directly from the off-device mirror with only the independent recovery key!
    off_restore = bak.run_restore_test(backup_root=off_dest, recovery_key_path=safe_key)
    assert off_restore["status"] == "ok"
    assert off_restore["unlock_mode"] == "recovery_key"
    assert off_restore["source_vault_verified"]["unique_objects_verified"] == 2

    # Printable recovery sheet rejects cloud/vault paths and never leaks key_b64 to stdout
    with pytest.raises(bak.BackupError):
        bak.generate_recovery_sheet(backup_root=backup_root, out_path=backup_root / "RECOVERY_SHEET.txt", protect_fn=_xor_protect, unprotect_fn=_xor_unprotect)
    with pytest.raises(bak.BackupError):
        bak.generate_recovery_sheet(backup_root=backup_root, out_path=tmp_path / "Google Drive" / "RECOVERY_SHEET.txt", protect_fn=_xor_protect, unprotect_fn=_xor_unprotect)

    capsys.readouterr()
    sheet_path = tmp_path / "OfflineKeyOnly" / "RECOVERY_SHEET.txt"
    sheet_res = bak.generate_recovery_sheet(backup_root=backup_root, out_path=sheet_path, protect_fn=_xor_protect, unprotect_fn=_xor_unprotect)
    assert sheet_res["status"] == "ok"
    assert sheet_path.is_file()
    key_b64 = json.loads(safe_key.read_text(encoding="utf-8"))["key_b64"]
    assert key_b64 in sheet_path.read_text(encoding="utf-8")
    out_text = capsys.readouterr().out
    assert key_b64 not in out_text


def test_local_backup_completion_check_and_interrupted_upload_safety(tmp_path: Path, monkeypatch) -> None:
    import pytest
    import threading
    import time

    translate_app, hon_root = _seed_synthetic_sources(tmp_path)
    backup_root = tmp_path / "vault_verified"

    # Cloud sync guard includes Google Drive "My Drive" paths
    assert bak._is_cloud_sync_path(Path(r"G:\My Drive\LegalPDF-Recovery-Key\master_recovery_key.json")) is True

    # Run a valid local backup -> writes backup_state.json == ok
    res = bak.run_backup(
        backup_root=backup_root,
        translate_appdata=translate_app,
        honorarios_root=hon_root,
        protect_fn=_xor_protect,
        unprotect_fn=_xor_unprotect,
    )
    state = json.loads((backup_root / bak.BACKUP_STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["status"] == "ok"
    assert state["archive_name"] == Path(res["archive_path"]).name

    off_dest = tmp_path / "OffDeviceVerified"

    # Wait logic waits cleanly for active .backup.lock and then succeeds
    lock_file = backup_root / ".backup.lock"
    lock_file.write_text("99999\n", encoding="utf-8")
    def _release_lock() -> None:
        time.sleep(0.15)
        lock_file.unlink(missing_ok=True)
    t = threading.Thread(target=_release_lock, daemon=True)
    t.start()
    sync_ok = bak.sync_offdevice(
        backup_root=backup_root,
        dest=off_dest,
        require_local_ok=True,
        wait_for_local_seconds=5,
        max_local_age_hours=24.0,
        poll_interval_seconds=0.05,
    )
    t.join(timeout=2)
    assert sync_ok["local_backup_verified"] is True
    assert sync_ok["verified_archive_name"] == Path(res["archive_path"]).name
    assert (backup_root / bak.OFFDEVICE_SYNC_STATE_FILENAME).is_file()

    # Refuses when local backup_state.json indicates failure
    (backup_root / bak.BACKUP_STATE_FILENAME).write_text('{"status": "failed"}\n', encoding="utf-8")
    with pytest.raises(bak.BackupError, match="expected 'ok'"):
        bak.sync_offdevice(backup_root=backup_root, dest=off_dest, require_local_ok=True)

    # Restore valid state, seed an orphaned .tmp file + simulate mid-copy interruption on a new archive:
    # partial .tmp must be cleaned up and existing off-device archives must remain untouched.
    (backup_root / bak.BACKUP_STATE_FILENAME).write_text(json.dumps(state), encoding="utf-8")
    orphan = off_dest / "archives" / "stale.lpdfbak.tmp"
    orphan.write_bytes(b"partial")
    res2 = bak.run_backup(
        backup_root=backup_root,
        translate_appdata=translate_app,
        honorarios_root=hon_root,
        protect_fn=_xor_protect,
        unprotect_fn=_xor_unprotect,
    )
    orig_copy2 = bak.shutil.copy2
    def _fail_on_second(src, dst, *args, **kwargs):
        if Path(res2["archive_path"]).name in str(dst):
            Path(dst).write_bytes(b"partial-copy")
            raise OSError("Simulated network outage")
        return orig_copy2(src, dst, *args, **kwargs)
    monkeypatch.setattr(bak.shutil, "copy2", _fail_on_second)
    with pytest.raises(bak.BackupError, match="interrupted"):
        bak.sync_offdevice(backup_root=backup_root, dest=off_dest, require_local_ok=True)
    assert not orphan.exists()
    assert not (off_dest / "archives" / f"{Path(res2['archive_path']).name}.tmp").exists()
    assert (off_dest / "archives" / Path(res["archive_path"]).name).is_file()
