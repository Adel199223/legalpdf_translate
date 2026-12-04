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

    key_out = tmp_path / "exported_key.json"
    exported = bak.export_recovery_key(backup_root=backup_root, out_path=key_out, **kwargs)
    assert exported["status"] == "ok"
    assert key_out.is_file()
    exported_json = json.loads(key_out.read_text(encoding="utf-8"))
    assert "key_b64" in exported_json
    assert "key_b64" not in json.dumps(exported)
    captured = capsys.readouterr()
    assert exported_json["key_b64"] not in captured.out
