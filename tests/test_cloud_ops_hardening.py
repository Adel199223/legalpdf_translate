"""Targeted synthetic regression tests for Milestone 2 (Phases D & E, Items #18-#25)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from legalpdf_translate import cloud_ops
from legalpdf_translate.cloud_ops import (
    CloudOpsError,
    acquire_session_lock,
    drive_sync,
    export_snapshot,
    generate_trip_key,
    gmail_create_honorarios_draft,
    gmail_create_translate_reply_draft,
    gmail_download_attachment,
    hydrate_session,
    reconcile_return,
    release_session_lock,
    renew_session_lock,
    run_cloud_honorarios,
    run_cloud_translate,
    verify_session_lock_ownership,
)
from legalpdf_translate.honorarios_mount import resolve_honorarios_repo_root
from legalpdf_translate.joblog_db import open_job_log
from legalpdf_translate.ocr_engine import OcrResult
from legalpdf_translate.openai_client import ApiCallResult
from legalpdf_translate.types import TargetLang
from legalpdf_translate.workflow import TranslationWorkflow


class _StubOcr:
    def ocr_image(self, image_bytes: bytes, lang_hint: str | None = None, *, source_type: str = "pdf") -> OcrResult:
        return OcrResult(text="Processo 101/26.0SYNTH", engine="api", failed_reason=None, chars=22, quality_score=0.95)


class _StubClient:
    provider = "gemini"
    model = "gemini-3.8-flash"

    def __init__(self, case_no: str = "101/26.0SYNTH") -> None:
        self._case_no = case_no

    def local_credential_preflight(self) -> tuple[bool, str]:
        return True, ""

    def create_page_response(self, *, effort: str, **_kwargs: Any) -> ApiCallResult:
        return ApiCallResult(
            raw_output=f"```\nمحكمة دائرة مثال\nملف {self._case_no}\nإخطار قانوني للمترجم المحلف.\n```",
            usage={"input_tokens": 50, "output_tokens": 30, "reasoning_tokens": 5, "total_tokens": 85},
            response_id="stub-1",
            model=self.model,
            effort=effort,
        )


def _write_pdf(path: Path, text: str) -> Path:
    import fitz

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 72), text, fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def _fake_draft_obj(
    *,
    draft_id: str,
    msg_id: str,
    thread_id: str,
    to: str,
    subject: str,
    parts: list[dict[str, Any]],
    body_text: str = "",
) -> dict[str, Any]:
    return {
        "id": draft_id,
        "message": {
            "id": msg_id,
            "threadId": thread_id,
            "labelIds": ["DRAFT"],
            "body_text": body_text,
            "payload": {
                "headers": [
                    {"name": "To", "value": to},
                    {"name": "Subject", "value": subject},
                ],
                "parts": parts,
            },
        },
    }


def test_gmail_attachment_identity_precedence_and_nine_scenarios(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cloud_ops.shutil, "which", lambda name: "/opt/antigravity/bin/gmail" if name == "gmail" else None)
    rt = tmp_path / "rt"
    att_bytes = {
        ("msg-1", "att-single"): b"%PDF-1.4-single-ordinary",
        ("msg-multi", "att-a"): b"%PDF-1.4-distinct-A",
        ("msg-multi", "att-b"): b"%PDF-1.4-distinct-B",
        ("msg-dup", "att-dup-1"): b"%PDF-1.4-version-one-content",
        ("msg-dup", "att-dup-2"): b"%PDF-1.4-version-two-updated-longer-content",
        ("msg-nameless", "att-no-name"): b"%PDF-1.4-nameless-pdf",
        ("msg-thread-1", "att-t1"): b"%PDF-1.4-thread-msg1",
        ("msg-thread-2", "att-t2"): b"%PDF-1.4-thread-msg2",
    }
    messages = {
        "msg-1": {
            "id": "msg-1",
            "threadId": "thr-1",
            "payload": {"headers": [], "parts": [{"partId": "1", "filename": "single.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-single", "size": len(att_bytes[("msg-1", "att-single")])}}]},
        },
        "msg-multi": {
            "id": "msg-multi",
            "threadId": "thr-multi",
            "payload": {
                "headers": [],
                "parts": [
                    {"partId": "1", "filename": "alpha.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-a", "size": len(att_bytes[("msg-multi", "att-a")])}},
                    {"partId": "2", "filename": "beta.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-b", "size": len(att_bytes[("msg-multi", "att-b")])}},
                ],
            },
        },
        "msg-dup": {
            "id": "msg-dup",
            "threadId": "thr-dup",
            "payload": {
                "headers": [],
                "parts": [
                    {"partId": "1.1", "filename": "despacho.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-dup-1", "size": len(att_bytes[("msg-dup", "att-dup-1")])}},
                    {"partId": "1.2", "filename": "despacho.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-dup-2", "size": len(att_bytes[("msg-dup", "att-dup-2")])}},
                ],
            },
        },
        "msg-nameless": {
            "id": "msg-nameless",
            "threadId": "thr-no-name",
            "payload": {
                "headers": [],
                "parts": [
                    {"partId": "7", "filename": "", "mimeType": "application/pdf", "headers": [{"name": "Content-Disposition", "value": "attachment"}], "body": {"attachmentId": "att-no-name", "size": len(att_bytes[("msg-nameless", "att-no-name")])}},
                ],
            },
        },
        "msg-thread-1": {
            "id": "msg-thread-1",
            "threadId": "thr-rel",
            "payload": {"headers": [], "parts": [{"partId": "1", "filename": "doc.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-t1", "size": len(att_bytes[("msg-thread-1", "att-t1")])}}]},
        },
        "msg-thread-2": {
            "id": "msg-thread-2",
            "threadId": "thr-rel",
            "payload": {"headers": [], "parts": [{"partId": "1", "filename": "doc.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-t2", "size": len(att_bytes[("msg-thread-2", "att-t2")])}}]},
        },
    }

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[3:]
        if sub[:2] == ["readonly", "get"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(messages[sub[2]]), stderr="")
        if sub[:2] == ["readonly", "download-attachment"]:
            mid, aid, out_p = sub[2], sub[3], Path(sub[4])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(att_bytes[(mid, aid)])
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        raise AssertionError(cmd)

    # 1) One ordinary attachment
    r1 = gmail_download_attachment(runtime_dir=rt, message_id="msg-1", runner=_runner, sleep_fn=lambda _s: None)
    assert Path(r1["local_path"]).read_bytes() == att_bytes[("msg-1", "att-single")]

    # 2) Multiple distinct names
    r2 = gmail_download_attachment(runtime_dir=rt, message_id="msg-multi", filename="beta.pdf", runner=_runner, sleep_fn=lambda _s: None)
    assert Path(r2["local_path"]).read_bytes() == att_bytes[("msg-multi", "att-b")]

    # 3) Duplicate filenames must NOT silently pick first match — require clarification!
    with pytest.raises(CloudOpsError, match="Clarification required: multiple attachments"):
        gmail_download_attachment(runtime_dir=rt, message_id="msg-dup", filename="despacho.pdf", runner=_runner, sleep_fn=lambda _s: None)

    # 4) Rotated attachmentId recovers cleanly when unambiguous (single PDF)
    r4 = gmail_download_attachment(runtime_dir=rt, message_id="msg-1", attachment_id="stale-rot-1", runner=_runner, sleep_fn=lambda _s: None)
    assert r4["rotated_attachment_id_recovered"] is True
    assert r4["filename"] == "single.pdf"

    # 5) Stale attachmentId on ambiguous multi-attachment message refuses `.bin` guess and asks clarification
    with pytest.raises(CloudOpsError, match="Clarification required"):
        gmail_download_attachment(runtime_dir=rt, message_id="msg-multi", attachment_id="stale-rot-multi", runner=_runner, sleep_fn=lambda _s: None)

    # 6) Missing filename uses MIME-derived `.pdf` extension with part_id
    r6 = gmail_download_attachment(runtime_dir=rt, message_id="msg-nameless", runner=_runner, sleep_fn=lambda _s: None)
    assert r6["filename"].endswith(".pdf")
    assert Path(r6["local_path"]).read_bytes() == att_bytes[("msg-nameless", "att-no-name")]

    # 7) Incorrect filename fails cleanly
    with pytest.raises(CloudOpsError, match="not found"):
        gmail_download_attachment(runtime_dir=rt, message_id="msg-1", filename="wrong.pdf", runner=_runner, sleep_fn=lambda _s: None)

    # 8) Same filename, different contents selected cleanly via attachment_id / part_id / attachment_index
    r8_id = gmail_download_attachment(runtime_dir=rt, message_id="msg-dup", attachment_id="att-dup-2", filename="despacho.pdf", runner=_runner, sleep_fn=lambda _s: None)
    assert Path(r8_id["local_path"]).read_bytes() == att_bytes[("msg-dup", "att-dup-2")]
    r8_part = gmail_download_attachment(runtime_dir=rt, message_id="msg-dup", part_id="1.2", runner=_runner, sleep_fn=lambda _s: None)
    assert r8_part["attachment_id"] == "att-dup-2"
    r8_idx = gmail_download_attachment(runtime_dir=rt, message_id="msg-dup", attachment_index=1, runner=_runner, sleep_fn=lambda _s: None)
    assert r8_idx["attachment_id"] == "att-dup-2"

    # 9) Multiple related messages in same thread stay isolated
    t1 = gmail_download_attachment(runtime_dir=rt, message_id="msg-thread-1", attachment_id="att-t1", runner=_runner, sleep_fn=lambda _s: None)
    t2 = gmail_download_attachment(runtime_dir=rt, message_id="msg-thread-2", attachment_id="att-t2", runner=_runner, sleep_fn=lambda _s: None)
    assert t1["sha256"] != t2["sha256"]


def test_gmail_draft_dedup_sha256_stale_reuse_beyond_50_and_reply_recipients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloud_ops.shutil, "which", lambda name: "/opt/antigravity/bin/gmail" if name == "gmail" else None)
    rt = tmp_path / "rt"
    (rt / "honorarios" / "data").mkdir(parents=True)
    (rt / "honorarios" / "data" / "court-emails.json").write_text(
        json.dumps([{"name": "Tribunal de Beja", "email": "beja.judicial@tribunais.org.pt"}]),
        encoding="utf-8",
    )

    docx = tmp_path / "doc_AR.docx"
    docx.write_bytes(b"PK\x03\x04version-1-docx-content")
    other_docx = tmp_path / "second_doc_AR.docx"
    other_docx.write_bytes(b"PK\x03\x04other-thread-doc")

    drafts_db: dict[str, dict[str, Any]] = {}
    draft_att_bytes: dict[tuple[str, str], bytes] = {}
    list_newest_only: list[str] = []
    source_msgs: dict[str, dict[str, Any]] = {
        "m-good": {
            "id": "m-good",
            "threadId": "thr-good",
            "labelIds": ["INBOX"],
            "payload": {
                "headers": [
                    {"name": "From", "value": "citius@tribunais.org.pt"},
                    {"name": "Reply-To", "value": "beja.judicial@tribunais.org.pt"},
                    {"name": "To", "value": "translator@example.invalid"},
                    {"name": "Subject", "value": "Processo 101/26.0SYNTH"},
                ],
                "parts": [],
            },
        },
        "m-ext-replyto": {
            "id": "m-ext-replyto",
            "threadId": "thr-ext",
            "labelIds": ["INBOX"],
            "payload": {
                "headers": [
                    {"name": "From", "value": "citius@tribunais.org.pt"},
                    {"name": "Reply-To", "value": "unverified@outside.example"},
                    {"name": "To", "value": "translator@example.invalid"},
                    {"name": "Subject", "value": "Processo 102/26.0SYNTH"},
                ],
                "parts": [],
            },
        },
        "m-no-thread": {
            "id": "m-no-thread",
            "threadId": "",
            "labelIds": ["INBOX"],
            "payload": {"headers": [{"name": "From", "value": "beja.judicial@tribunais.org.pt"}, {"name": "Subject", "value": "S1"}], "parts": []},
        },
        "m-multi-to": {
            "id": "m-multi-to",
            "threadId": "thr-mto",
            "labelIds": ["INBOX"],
            "payload": {
                "headers": [
                    {"name": "From", "value": "beja.judicial@tribunais.org.pt"},
                    {"name": "To", "value": "a@example.invalid, b@example.invalid"},
                    {"name": "Subject", "value": "S2"},
                ],
                "parts": [],
            },
        },
        "m-forwarded": {
            "id": "m-forwarded",
            "threadId": "thr-fwd",
            "labelIds": ["INBOX"],
            "payload": {"headers": [{"name": "From", "value": "colleague@example.invalid"}, {"name": "Subject", "value": "Fwd: Notificação"}], "parts": []},
        },
    }
    created_seq = 0
    force_wrong_thread = False

    def _runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal created_seq
        sub = cmd[3:]
        if sub[:2] == ["readonly", "get"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(source_msgs[sub[2]]), stderr="")
        if sub[:2] == ["readonly", "drafts"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"drafts": [{"id": d} for d in list_newest_only]}), stderr="")
        if sub[:2] == ["readonly", "get-draft"]:
            did = sub[2]
            if did not in drafts_db:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="404 Not Found")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(drafts_db[did]), stderr="")
        if sub[:2] == ["readonly", "download-attachment"]:
            mid, aid, out_p = sub[2], sub[3], Path(sub[4])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(draft_att_bytes[(mid, aid)])
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        if sub[:2] == ["mutate", "create-draft"]:
            created_seq += 1
            did = f"r-{created_seq}"
            mid = f"dm-{created_seq}"
            to_val = sub[sub.index("--to") + 1]
            subj_val = sub[sub.index("--subject") + 1]
            body_text = Path(sub[sub.index("--body-file") + 1]).read_text(encoding="utf-8")
            msg_ref = sub[sub.index("--message") + 1] if "--message" in sub else ""
            tid = "wrong-thread" if force_wrong_thread else (source_msgs[msg_ref]["threadId"] if msg_ref else f"thr-new-{created_seq}")
            att_path = Path(sub[sub.index("--file") + 1])
            att_id = f"datt-{created_seq}"
            draft_att_bytes[(mid, att_id)] = att_path.read_bytes()
            d_obj = _fake_draft_obj(
                draft_id=did,
                msg_id=mid,
                thread_id=tid,
                to=to_val,
                subject=subj_val,
                body_text=body_text,
                parts=[{"filename": att_path.name, "body": {"attachmentId": att_id, "size": att_path.stat().st_size}}],
            )
            drafts_db[did] = d_obj
            list_newest_only.append(did)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(d_obj), stderr="")
        raise AssertionError(cmd)

    # Reply recipient safety checks (#20)
    with pytest.raises(CloudOpsError, match="Reply-To"):
        gmail_create_translate_reply_draft(runtime_dir=rt, docx_path=docx, message_id="m-ext-replyto", runner=_runner, sleep_fn=lambda _s: None)
    with pytest.raises(CloudOpsError, match="missing thread_id"):
        gmail_create_translate_reply_draft(runtime_dir=rt, docx_path=docx, message_id="m-no-thread", runner=_runner, sleep_fn=lambda _s: None)
    with pytest.raises(CloudOpsError, match="multiple recipients"):
        gmail_create_translate_reply_draft(runtime_dir=rt, docx_path=docx, message_id="m-multi-to", runner=_runner, sleep_fn=lambda _s: None)
    with pytest.raises(CloudOpsError, match="forwarded or self-sent"):
        gmail_create_translate_reply_draft(runtime_dir=rt, docx_path=docx, message_id="m-forwarded", runner=_runner, sleep_fn=lambda _s: None)

    # Same-domain institutional Reply-To works & records durable draft index (#19, #20)
    created = gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=docx,
        message_id="m-good",
        translator_name="Translator Name",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert created["status"] == "created"
    assert created["to"] == "beja.judicial@tribunais.org.pt"
    assert created["recipient_source"] == "verified_reply_to"
    assert created["thread_id"] == "thr-good"

    # Simulate draft dropping off newest-50 search window -> durable draft index STILL finds & reuses it!
    list_newest_only.clear()
    reused_old = gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=docx,
        message_id="m-good",
        translator_name="Translator Name",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert reused_old["status"] == "reused_existing_draft"
    assert reused_old["draft_id"] == created["draft_id"]

    # Modifying DOCX bytes while KEEPING exact same filename AND same byte length -> existing_draft_conflict (no duplicate!)
    docx.write_bytes(b"PK\x03\x04version-2-docx-content")
    assert len(b"PK\x03\x04version-2-docx-content") == len(b"PK\x03\x04version-1-docx-content")
    calls_before = created_seq
    conflict = gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=docx,
        message_id="m-good",
        translator_name="Translator Name",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert created_seq == calls_before
    assert conflict["status"] == "existing_draft_conflict"
    assert conflict["reused_existing_draft"] is False
    assert conflict["existing_draft_preserved"] is True
    assert conflict["requires_user_approval"] is True
    assert "attachment_sha256_mismatch" in conflict["discrepancies"]

    # Restore v1 bytes, change body (include_oath=True) -> detects body_mismatch without duplicating
    docx.write_bytes(b"PK\x03\x04version-1-docx-content")
    body_conflict = gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=docx,
        message_id="m-good",
        include_oath=True,
        translator_name="Translator Name",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert body_conflict["status"] == "existing_draft_conflict"
    assert "body_mismatch" in body_conflict["discrepancies"]

    # Different document + subject on the same thread succeeds independently
    other_created = gmail_create_translate_reply_draft(
        runtime_dir=rt,
        docx_path=other_docx,
        message_id="m-good",
        subject="Re: Documento Complementar",
        translator_name="Translator Name",
        runner=_runner,
        sleep_fn=lambda _s: None,
    )
    assert other_created["status"] == "created"
    assert other_created["draft_id"] != created["draft_id"]

    # Post-create thread_id mismatch raises error
    force_wrong_thread = True
    third = tmp_path / "third.docx"
    third.write_bytes(b"PK\x03\x04third")
    with pytest.raises(CloudOpsError, match="thread_id mismatch"):
        gmail_create_translate_reply_draft(
            runtime_dir=rt,
            docx_path=third,
            message_id="m-good",
            subject="Re: Third",
            translator_name="Translator Name",
            runner=_runner,
            sleep_fn=lambda _s: None,
        )


def test_drive_operation_scoped_deliverables_legacy_flat_metadata_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cloud_ops.shutil,
        "which",
        lambda name: f"/opt/antigravity/bin/{name}" if name in {"gdrive", "gmail"} else None,
    )

    # 1) _run_gdrive & _run_gmail TimeoutExpired handling (#22)
    with pytest.raises(CloudOpsError, match="timed out"):
        cloud_ops._run_gdrive(
            ["readonly", "ls", "fid"],
            runner=lambda *_a, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired("gdrive", 60)),
            sleep_fn=lambda _s: None,
        )
    mutate_attempts = 0

    def _timeout_mutate(*_a: Any, **_k: Any) -> Any:
        nonlocal mutate_attempts
        mutate_attempts += 1
        raise subprocess.TimeoutExpired("gmail", 60)

    with pytest.raises(CloudOpsError, match="no retry for mutating"):
        cloud_ops._run_gmail(["mutate", "create-draft"], runner=_timeout_mutate, sleep_fn=lambda _s: None)
    assert mutate_attempts == 1

    # 2) Same basename + different bytes across two operations stay collision-free (#21)
    key = generate_trip_key()
    snap = tmp_path / "snap.lpdfcld"
    export_snapshot(output_path=snap, key_material=key, synthetic_test=True)
    rt = tmp_path / "rt"
    ops_dir = tmp_path / "ops"
    deliv_dir = tmp_path / "drive_stage" / "deliverables"
    hydrate_session(runtime_dir=rt, snapshot_path=snap, ops_dir=ops_dir, key_material=key)

    pdf1 = _write_pdf(tmp_path / "shared_source.pdf", "Processo 101/26.0SYNTH First")
    pdf2 = _write_pdf(tmp_path / "sub" / "shared_source.pdf", "Processo 102/26.0SYNTH Second")

    def _run_tr(pdf_in: Path, out_sub: str, case_no: str) -> dict[str, Any]:
        return run_cloud_translate(
            runtime_dir=rt,
            input_path=pdf_in,
            target_lang=TargetLang.AR,
            outdir=tmp_path / out_sub,
            ops_dir=ops_dir,
            deliverables_dir=deliv_dir,
            key_material=key,
            workers=1,
            workflow_factory=lambda: TranslationWorkflow(
                client=_StubClient(case_no),
                environment_loader=lambda: None,
                ocr_engine_factory=lambda *a, **kw: _StubOcr(),
            ),
        )

    res1 = _run_tr(pdf1, "o1", "101/26.0SYNTH")
    res2 = _run_tr(pdf2, "o2", "102/26.0SYNTH")
    p1 = Path(res1["deliverable_docx"])
    p2 = Path(res2["deliverable_docx"])
    assert p1.name == p2.name  # Human-readable basename preserved!
    assert p1 != p2             # Separate operation-scoped paths prevent overwrite!
    assert p1.is_file() and p2.is_file()

    # Dry-run & apply reconcile handles both op-scoped same-basename deliverables cleanly
    win_t = tmp_path / "win_t"
    win_h = tmp_path / "win_h"
    (win_h / "data").mkdir(parents=True)
    (win_h / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (win_h / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    rec = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=win_t,
        honorarios_root=win_h,
        deliverables_dir=deliv_dir,
        deliverables_dest=tmp_path / "win_deliv",
        apply=True,
        allow_synthetic=True,
    )
    assert rec["status"] == "applied"
    assert len(rec["deliverables_to_copy"]) == 2
    assert len({Path(p).resolve() for p in rec["deliverables_to_copy"]}) == 2
    assert all(Path(p).is_file() for p in rec["deliverables_to_copy"])

    # 3) Legacy flat deliverable reference without output_docx_relpath still reconciles safely
    legacy_ops = tmp_path / "legacy_ops"
    legacy_deliv = tmp_path / "legacy_deliv"
    legacy_deliv.mkdir(parents=True)
    legacy_bytes = b"PK\x03\x04legacy-flat-docx"
    (legacy_deliv / "legacy_flat.docx").write_bytes(legacy_bytes)
    cloud_ops._write_op_record(
        legacy_ops,
        {
            "schema_version": 1,
            "operation_id": "tr-legacy-1",
            "created_at": cloud_ops._utc_now_iso(),
            "module": "translate",
            "synthetic_test": True,
            "output_docx_filename": "legacy_flat.docx",
            "output_docx_sha256": cloud_ops._sha256_bytes(legacy_bytes),
            "reconciled_job_row": {
                "run_id": "leg-1",
                "target_lang": "AR",
                "completed_at": cloud_ops._utc_now_iso(),
            },
        },
        key_material=key,
    )
    leg_rec = reconcile_return(
        ops_dir=legacy_ops,
        key_material=key,
        translate_appdata_dir=tmp_path / "leg_win_t",
        honorarios_root=win_h,
        deliverables_dir=legacy_deliv,
        deliverables_dest=tmp_path / "leg_win_deliv",
        apply=True,
        allow_synthetic=True,
    )
    assert leg_rec["status"] == "applied"
    assert (tmp_path / "leg_win_deliv" / "translate" / "legacy_flat.docx").read_bytes() == legacy_bytes

    # 4) Interrupted pull cleans temp file + duplicate remote names on push fail closed (#22)
    pull_stage = tmp_path / "pull_stage"
    def _bad_dl_runner(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[1:]
        if sub[:2] == ["readonly", "search"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": f"id-{sub[3]}", "name": sub[3], "mimeType": "application/vnd.google-apps.folder"}]), stderr="")
        if sub[:2] == ["readonly", "ls"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": "f1", "name": "a.docx", "size": "100"}]), stderr="")
        if sub[:2] == ["readonly", "download"]:
            Path(sub[4]).write_bytes(b"short")  # size mismatch (5 != 100)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        raise AssertionError(cmd)

    with pytest.raises(CloudOpsError, match="size mismatch"):
        drive_sync(direction="pull", local_root=pull_stage, subfolders=["deliverables"], runner=_bad_dl_runner, sleep_fn=lambda _s: None)
    assert not any(p.name.endswith(".tmp") for p in (pull_stage / "deliverables").glob("*"))
    assert not (pull_stage / ".drive_sync_state.json").exists()

    def _dup_remote_runner(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[1:]
        if sub[:2] == ["readonly", "search"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"id": f"id-{sub[3]}", "name": sub[3], "mimeType": "application/vnd.google-apps.folder"}]), stderr="")
        if sub[:2] == ["readonly", "ls"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps([
                    {"id": "dup-1", "name": "dup.docx", "size": "5"},
                    {"id": "dup-2", "name": "dup.docx", "size": "5"},
                ]),
                stderr="",
            )
        raise AssertionError(cmd)

    dup_push = tmp_path / "dup_push"
    (dup_push / "deliverables").mkdir(parents=True)
    (dup_push / "deliverables" / "dup.docx").write_bytes(b"hello")
    with pytest.raises(CloudOpsError, match="Ambiguous duplicate remote filenames"):
        drive_sync(direction="push", local_root=dup_push, subfolders=["deliverables"], runner=_dup_remote_runner, sleep_fn=lambda _s: None)


def test_session_lock_persistence_renewal_competing_and_reconcile_edge_cases(tmp_path: Path) -> None:
    honorarios_repo = resolve_honorarios_repo_root()
    assert honorarios_repo is not None
    key = generate_trip_key()
    snap = tmp_path / "snap.lpdfcld"
    export_snapshot(output_path=snap, key_material=key, synthetic_test=True, honorarios_root=honorarios_repo)

    locks_dir = tmp_path / "locks"
    rt_a = tmp_path / "rt_a"
    acq = acquire_session_lock(locks_dir, key_material=key, session_id="sess-A", runtime_dir=rt_a)
    assert acq["guarantee_level"] == "best_effort_cooperative_drive_lock"
    assert (rt_a / "session_lock.json").is_file()

    # Lost ${SID} recovered cleanly on hydrate, renew, verify, release
    hyd = hydrate_session(runtime_dir=rt_a, snapshot_path=snap, ops_dir=None, locks_dir=locks_dir, key_material=key, honorarios_repo=honorarios_repo)
    assert hyd["session_id"] == "sess-A"
    assert hyd["active_external_locks"] == []

    renewed = renew_session_lock(locks_dir, key_material=key, runtime_dir=rt_a, ttl_seconds=3600)
    assert renewed["renewed_from_lock_id"] == acq["lock_id"]

    verified_own = verify_session_lock_ownership(locks_dir, key_material=key, runtime_dir=rt_a)
    assert verified_own["has_exclusive_ownership"] is True

    # Competing simultaneous lock written directly into locks_dir (race simulation)
    time.sleep(0.02)
    acquire_session_lock(locks_dir, key_material=key, session_id="sess-B", force_break_stale_lock=True)
    contested = verify_session_lock_ownership(locks_dir, key_material=key, runtime_dir=rt_a)
    assert contested["status"] == "contested"
    assert contested["has_exclusive_ownership"] is False
    assert contested["deterministic_winner_session_id"] == "sess-A"
    release_session_lock(locks_dir, key_material=key, session_id="sess-B")
    release_session_lock(locks_dir, key_material=key, runtime_dir=rt_a)
    assert not (rt_a / "session_lock.json").exists()

    # Unresolved local gmail-create-attempts.local.json blocks overlapping cloud merge (#25)
    win_h = tmp_path / "win_h"
    (win_h / "data").mkdir(parents=True)
    (win_h / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (win_h / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    (win_h / "data" / "gmail-create-attempts.local.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "attempts": [
                    {
                        "attempt_id": "att-local-pending-1",
                        "state": "created_unrecorded",
                        "requests": [{"case_number": "401/26.0SYNTH", "service_date": "2026-11-10"}],
                        "payload": "p.json",
                        "target": {"draft_payload_sha256": "a" * 64, "child_payload_sha256": {}, "attachment_sha256": {}},
                        "prepared_review": {},
                        "gmail_create_draft_args": {"to": "court@tribunais.org.pt", "subject": "S", "body": "B"},
                        "gmail_result": {"draft_id": "r-local", "message_id": "m-local"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ops_dir = tmp_path / "ops_hon"
    deliv_dir = tmp_path / "deliv_hon"
    rt_h = tmp_path / "rt_h"
    hydrate_session(runtime_dir=rt_h, snapshot_path=snap, ops_dir=ops_dir, key_material=key, honorarios_repo=honorarios_repo)
    intake = tmp_path / "h401.json"
    intake.write_text(
        json.dumps(
            {
                "case_number": "401/26.0SYNTH",
                "service_date": "2026-11-10",
                "service_date_source": "user_confirmed",
                "addressee": "Exmo. Sr. Juiz\nTribunal de Beja",
                "payment_entity": "Tribunal de Beja",
                "service_entity": "Tribunal de Beja",
                "service_entity_type": "court",
                "entities_differ": False,
                "service_place": "Tribunal de Beja",
                "claim_interpreting": True,
                "claim_transport": False,
                "closing_city": "Beja",
                "closing_date": "2026-11-12",
                "recipient_email": "court@tribunais.org.pt",
            }
        ),
        encoding="utf-8",
    )
    prep = run_cloud_honorarios(subcommand="prepare", runtime_dir=rt_h, cli_args=["--intake", str(intake)], deliverables_dir=deliv_dir, honorarios_repo=honorarios_repo)
    assert prep["status"] == "prepared"
    run_cloud_honorarios(
        subcommand="record-cloud-op",
        runtime_dir=rt_h,
        cli_args=["--payload", prep["handoffs"][0]["payload_path"]],
        ops_dir=ops_dir,
        deliverables_dir=deliv_dir,
        key_material=key,
        honorarios_repo=honorarios_repo,
    )
    conflict_att = reconcile_return(
        ops_dir=ops_dir,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t",
        honorarios_root=win_h,
        deliverables_dir=deliv_dir,
        apply=True,
        honorarios_repo=honorarios_repo,
        allow_synthetic=True,
    )
    assert conflict_att["status"] == "conflict"
    assert any("Unresolved local Gmail draft attempt" in c for c in conflict_att["conflicts"])


def test_egm_cloud_ops_regression_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(
        cloud_ops.shutil,
        "which",
        lambda name: f"/opt/antigravity/bin/{name}" if name in {"gdrive", "gmail"} else None,
    )

    # 1) gmail_verify_sent uses set subset check, not tuple <= lexicographical ordering
    hon_root = tmp_path / "hon_sent"
    (hon_root / "honorarios" / "data").mkdir(parents=True)
    pdf_file = tmp_path / "fee_501.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 fee 501")
    pdf_sha = cloud_ops._sha256_file(pdf_file)
    (hon_root / "honorarios" / "data" / "gmail-draft-log.json").write_text(
        json.dumps(
            [
                {
                    "draft_id": "r-sub",
                    "case_number": "701/26.0SYNTH",
                    "service_date": "2026-11-10",
                    "recipient": "z.tribunal@tribunais.org.pt",
                    "status": "active",
                    "pdf": str(pdf_file),
                    "pdf_sha256": pdf_sha,
                },
                {
                    "draft_id": "r-wrong",
                    "case_number": "702/26.0SYNTH",
                    "service_date": "2026-11-11",
                    "recipient": "a.tribunal@tribunais.org.pt",
                    "status": "active",
                    "pdf": str(pdf_file),
                    "pdf_sha256": pdf_sha,
                },
            ]
        ),
        encoding="utf-8",
    )

    def _sent_runner(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[3:]
        if sub[:2] == ["readonly", "search"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"messages": [{"id": "sent-multi"}]}), stderr="")
        if sub[:2] == ["readonly", "get"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "id": "sent-multi",
                        "threadId": "thr-multi",
                        "internalDate": str(int(1795600000 * 1000)),
                        "labelIds": ["SENT"],
                        "payload": {
                            "headers": [
                                {"name": "To", "value": "a.clerk@tribunais.org.pt, z.tribunal@tribunais.org.pt"},
                                {"name": "Subject", "value": "Requerimento de honorários - 701/26.0SYNTH"},
                            ],
                            "parts": [{"partId": "1", "filename": "fee_501.pdf", "body": {"attachmentId": "att-1", "size": 16}}],
                        },
                    }
                ),
                stderr="",
            )
        if sub[:2] == ["readonly", "get-draft"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="404 Not Found")
        if sub[:2] == ["readonly", "download-attachment"]:
            Path(sub[4]).write_bytes(b"%PDF-1.4 fee 501")
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        raise AssertionError(cmd)

    res_sub = cloud_ops.gmail_verify_sent(
        runtime_dir=hon_root,
        case_number="701/26.0SYNTH",
        runner=_sent_runner,
        sleep_fn=lambda _s: None,
    )
    assert res_sub["items"][0]["verification_state"] == "independently_verified_sent"

    res_wrong = cloud_ops.gmail_verify_sent(
        runtime_dir=hon_root,
        case_number="702/26.0SYNTH",
        runner=_sent_runner,
        sleep_fn=lambda _s: None,
    )
    assert res_wrong["items"][0]["verification_state"] == "missing_draft_unverified"

    # 2) gmail_download_attachment disambiguates duplicate names in default dir & enforces expected_size
    dup_msg = {
        "id": "m-dup-dl",
        "threadId": "thr-dup-dl",
        "labelIds": ["INBOX"],
        "payload": {
            "headers": [{"name": "From", "value": "beja.judicial@tribunais.org.pt"}],
            "parts": [
                {"partId": "1", "filename": "anexo.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-a", "size": 11}},
                {"partId": "2", "filename": "anexo.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-b", "size": 12}},
            ],
        },
    }

    def _dl_runner(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        sub = cmd[3:]
        if sub[:2] == ["readonly", "get"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(dup_msg), stderr="")
        if sub[:2] == ["readonly", "download-attachment"]:
            content = b"%PDF-first!" if sub[3] == "att-a" else b"%PDF-second!"
            Path(sub[4]).write_bytes(content)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        raise AssertionError(cmd)

    dl1 = gmail_download_attachment(runtime_dir=hon_root, message_id="m-dup-dl", part_id="1", runner=_dl_runner, sleep_fn=lambda _s: None)
    dl2 = gmail_download_attachment(runtime_dir=hon_root, message_id="m-dup-dl", part_id="2", runner=_dl_runner, sleep_fn=lambda _s: None)
    assert Path(dl1["local_path"]) != Path(dl2["local_path"])
    assert Path(dl1["local_path"]).read_bytes() == b"%PDF-first!"
    assert Path(dl2["local_path"]).read_bytes() == b"%PDF-second!"
    with pytest.raises(CloudOpsError, match="expected_size"):
        gmail_download_attachment(runtime_dir=hon_root, message_id="m-dup-dl", expected_size=999, runner=_dl_runner, sleep_fn=lambda _s: None)

    # 3) Session lock naive expires_at, expired renewal rejection, and owner_token mismatch check
    key = generate_trip_key()
    locks = tmp_path / "locks_egm"
    rt_l = tmp_path / "rt_lock"
    acq = acquire_session_lock(locks, key_material=key, session_id="sess-tok", runtime_dir=rt_l, ttl_seconds=120)
    assert acq["status"] == "locked"
    release_session_lock(locks, key_material=key, runtime_dir=rt_l)
    with pytest.raises(CloudOpsError, match="no active matching lock"):
        renew_session_lock(locks, key_material=key, session_id="sess-tok", runtime_dir=rt_l)
    # Naive expires_at timestamp in future does not raise TypeError
    future_naive = (datetime.now(UTC) + timedelta(minutes=10)).replace(tzinfo=None).isoformat()
    cloud_ops._write_encrypted_json_record(
        locks,
        "lock_naive_other.lpdflock",
        {"lock_id": "lock-naive", "session_id": "sess-tok", "owner_token": "other-tok", "expires_at": future_naive, "acquired_at": future_naive},
        magic=cloud_ops.LOCK_MAGIC,
        key_material=key,
    )
    cloud_ops._save_session_lock_state(rt_l, {"session_id": "sess-tok", "owner_token": "my-tok", "lock_id": "lock-mine"})
    v = verify_session_lock_ownership(locks, key_material=key, runtime_dir=rt_l)
    assert v["has_exclusive_ownership"] is False
    assert v["status"] == "contested"

    # 4) reconcile_return status_update preserves op-scoped honorarios pdf path + gmail_create_honorarios_draft requires valid sha256
    hon_repo = resolve_honorarios_repo_root()
    assert hon_repo is not None
    ops_su = tmp_path / "ops_su"
    deliv_su = tmp_path / "deliv_su"
    (deliv_su / "honorarios" / "hon-1").mkdir(parents=True)
    pdf_a = deliv_su / "honorarios" / "hon-1" / "Req.pdf"
    pdf_a.write_bytes(b"%PDF-1.4 req a")
    sha_a = cloud_ops._sha256_file(pdf_a)
    (deliv_su / "honorarios" / "hon-2").mkdir(parents=True)
    pdf_b = deliv_su / "honorarios" / "hon-2" / "Req.pdf"
    pdf_b.write_bytes(b"%PDF-1.4 req b")
    sha_b = cloud_ops._sha256_file(pdf_b)
    cloud_ops._write_op_record(
        ops_su,
        {
            "schema_version": 1,
            "operation_id": "hon-1",
            "created_at": "2026-12-01T10:00:00Z",
            "module": "honorarios",
            "synthetic_test": True,
            "deliverables": [{"filename": "Req.pdf", "relpath": "honorarios/hon-1/Req.pdf", "sha256": sha_a}],
            "duplicate_index_entries": [{"case_number": "801/26.0SYNTH", "service_date": "2026-11-01", "status": "drafted", "draft_id": "r-801", "pdf": "Req.pdf", "pdf_sha256": sha_a, "updated_at": "2026-12-01T10:00:00+00:00"}],
            "draft_log_entries": [{"draft_id": "r-801", "case_number": "801/26.0SYNTH", "service_date": "2026-11-01", "recipient": "c@t.pt", "status": "active", "pdf": "Req.pdf", "pdf_sha256": sha_a, "updated_at": "2026-12-01T10:00:00+00:00"}],
        },
        key_material=key,
    )
    cloud_ops._write_op_record(
        ops_su,
        {
            "schema_version": 1,
            "operation_id": "hon-2",
            "created_at": "2026-12-01T10:01:00Z",
            "module": "honorarios",
            "synthetic_test": True,
            "deliverables": [{"filename": "Req.pdf", "relpath": "honorarios/hon-2/Req.pdf", "sha256": sha_b}],
            "duplicate_index_entries": [{"case_number": "802/26.0SYNTH", "service_date": "2026-11-02", "status": "drafted", "draft_id": "r-802", "pdf": "Req.pdf", "pdf_sha256": sha_b, "updated_at": "2026-12-01T10:01:00+00:00"}],
            "draft_log_entries": [{"draft_id": "r-802", "case_number": "802/26.0SYNTH", "service_date": "2026-11-02", "recipient": "c@t.pt", "status": "active", "pdf": "Req.pdf", "pdf_sha256": sha_b, "updated_at": "2026-12-01T10:01:00+00:00"}],
        },
        key_material=key,
    )
    cloud_ops._write_op_record(
        ops_su,
        {
            "schema_version": 1,
            "operation_id": "hon-2-status",
            "created_at": "2026-12-01T10:02:00Z",
            "module": "honorarios",
            "action": "status_update",
            "synthetic_test": True,
            "verification_method": "gmail_sent_exact_attachments",
            "sent_message_id": "msg-802",
            "sent_attachment_sha256": [sha_b],
            "deliverables": [],
            "duplicate_index_entries": [{"case_number": "802/26.0SYNTH", "service_date": "2026-11-02", "status": "sent", "draft_id": "r-802", "verification_method": "gmail_sent_exact_attachments", "sent_message_id": "msg-802", "sent_attachment_sha256": [sha_b], "updated_at": "2026-12-01T10:02:00+00:00"}],
            "draft_log_entries": [{"draft_id": "r-802", "case_number": "802/26.0SYNTH", "service_date": "2026-11-02", "recipient": "c@t.pt", "status": "sent", "pdf": "Req.pdf", "pdf_sha256": sha_b, "verification_method": "gmail_sent_exact_attachments", "sent_message_id": "msg-802", "sent_attachment_sha256": [sha_b], "updated_at": "2026-12-01T10:02:00+00:00"}],
        },
        key_material=key,
    )
    win_h2 = tmp_path / "win_h2"
    (win_h2 / "data").mkdir(parents=True)
    (win_h2 / "data" / "duplicate-index.json").write_text("[]", encoding="utf-8")
    (win_h2 / "data" / "gmail-draft-log.json").write_text("[]", encoding="utf-8")
    rec_su = reconcile_return(
        ops_dir=ops_su,
        key_material=key,
        translate_appdata_dir=tmp_path / "win_t2",
        honorarios_root=win_h2,
        deliverables_dir=deliv_su,
        deliverables_dest=tmp_path / "win_deliv2",
        apply=True,
        honorarios_repo=hon_repo,
        allow_synthetic=True,
    )
    assert rec_su["status"] == "applied", rec_su
    merged_log = json.loads((win_h2 / "data" / "gmail-draft-log.json").read_text(encoding="utf-8"))
    by_id = {row["draft_id"]: row for row in merged_log}
    assert "hon-2" in by_id["r-802"]["pdf"]
    assert Path(by_id["r-802"]["pdf"]).read_bytes() == b"%PDF-1.4 req b"

    # Missing attachment_sha256 in Honorários payload fails closed
    bad_payload = tmp_path / "bad_hon_payload.json"
    bad_payload.write_text(
        json.dumps(
            {
                "draft_only": True,
                "send_allowed": False,
                "gmail_create_draft_args": {"to": "c@t.pt", "subject": "S", "body": "B", "attachment_files": [str(pdf_a)]},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CloudOpsError, match="SHA-256 missing"):
        gmail_create_honorarios_draft(runtime_dir=hon_root, payload_path=bad_payload, runner=_dl_runner, sleep_fn=lambda _s: None)

