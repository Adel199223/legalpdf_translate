from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
from unittest.mock import patch

from fastapi.testclient import TestClient

from legalpdf_translate.browser_app_service import browser_navigation_sections
from legalpdf_translate.honorarios_mount import resolve_honorarios_repo_root
from legalpdf_translate.shadow_web.app import (
    create_shadow_app,
    offline_browser_app_services,
)


def _create_isolated_app(
    tmp_path: Path,
    *,
    honorarios_enabled: bool = True,
):
    repo_root = Path(__file__).resolve().parents[1]
    services = offline_browser_app_services(state_root=tmp_path / "offline")
    return create_shadow_app(
        repo_root=repo_root,
        port=8877,
        enable_live_gmail_bridge=False,
        services=services,
        honorarios_enabled=honorarios_enabled,
        honorarios_repo_root=resolve_honorarios_repo_root(),
    )


def test_honorarios_mount_status_and_bootstrap_are_secret_free(tmp_path: Path) -> None:
    app = _create_isolated_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8877") as client:
        shadow_status = client.get("/api/honorarios/mount-status?mode=shadow")
        assert shadow_status.status_code == 200
        shadow_payload = shadow_status.json()["normalized_payload"]["honorarios"]
        assert shadow_payload["mounted"] is True
        assert shadow_payload["available"] is True
        assert shadow_payload["draft_only"] is True
        assert shadow_payload["send_allowed"] is False
        assert shadow_payload["isolation_mode"] == "isolated_synthetic_live"
        assert shadow_payload["active_prefix"] == "/honorarios-shadow"
        assert not {"api_key", "client_secret", "token", "access_token", "refresh_token"}.intersection(shadow_payload)

        live_status = client.get("/api/honorarios/mount-status?mode=live")
        assert live_status.status_code == 200
        assert live_status.json()["normalized_payload"]["honorarios"]["active_prefix"] == "/honorarios"

        bootstrap = client.get("/api/bootstrap?mode=shadow")
        assert bootstrap.status_code == 200
        norm = bootstrap.json()["normalized_payload"]
        assert any(item["id"] == "honorarios" for item in browser_navigation_sections())
        assert norm["honorarios"]["mounted"] is True
        assert norm["honorarios"]["send_allowed"] is False


def test_mounted_honorarios_shadow_routes_serve_embedded_ui_and_isolate_state(tmp_path: Path) -> None:
    app = _create_isolated_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8877") as client:
        host_html = client.get("/?mode=shadow")
        assert host_html.status_code == 200
        assert 'id="honorarios-module-frame"' in host_html.text
        assert 'id="send-to-honorarios"' in host_html.text

        embedded_html = client.get("/honorarios-shadow/?embedded=1")
        assert embedded_html.status_code == 200
        assert 'data-embedded="true"' in embedded_html.text
        assert "/honorarios-shadow/static/app.js" in embedded_html.text

        sub_health = client.get("/honorarios-shadow/api/health")
        assert sub_health.status_code == 200
        sub_bootstrap = client.get("/honorarios-shadow/api/bootstrap")
        assert sub_bootstrap.status_code == 200
        assert sub_bootstrap.json().get("send_allowed") is False

        static_js = client.get("/honorarios-shadow/static/app.js")
        assert static_js.status_code == 200
        assert "applyLegalPdfPrefillPayload" in static_js.text

    expected_shadow_marker = tmp_path / "offline" / "runtime" / "honorarios" / "honorarios-shadow-runtime" / "config" / "synthetic-runtime.local.json"
    expected_live_marker = tmp_path / "offline" / "runtime" / "honorarios" / "honorarios-isolated-live-runtime" / "config" / "synthetic-runtime.local.json"
    assert expected_shadow_marker.is_file()
    assert expected_live_marker.is_file()


def test_concurrent_translate_and_honorarios_requests_stay_isolated(tmp_path: Path) -> None:
    from honorarios_app.runtime import SYNTHETIC_COURT_EMAIL, SYNTHETIC_DEFAULT_CASE, SYNTHETIC_SERVICE_DATE

    app = _create_isolated_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8877") as client:
        def _hit_translate():
            res = client.get("/api/bootstrap?mode=shadow")
            assert res.status_code == 200
            return res.json()["normalized_payload"]["runtime"]["runtime_mode"]

        def _hit_honorarios_bootstrap():
            res = client.get("/honorarios-shadow/api/bootstrap")
            assert res.status_code == 200
            return res.json().get("send_allowed")

        def _hit_honorarios_preflight():
            res = client.post(
                "/honorarios-shadow/api/prepare/preflight",
                json={
                    "intakes": [{
                        "case_number": SYNTHETIC_DEFAULT_CASE,
                        "service_date": SYNTHETIC_SERVICE_DATE,
                        "service_date_source": "user_confirmed",
                        "payment_entity": "Example Court",
                        "service_entity": "Example Court",
                        "service_entity_type": "court",
                        "service_place": "Example Court",
                        "closing_city": "Example City",
                        "recipient_email": SYNTHETIC_COURT_EMAIL,
                    }],
                },
            )
            assert res.status_code == 200
            return res.json()

        with ThreadPoolExecutor(max_workers=6) as pool:
            f_translate = [pool.submit(_hit_translate) for _ in range(3)]
            f_bootstrap = [pool.submit(_hit_honorarios_bootstrap) for _ in range(3)]
            f_preflight = [pool.submit(_hit_honorarios_preflight) for _ in range(2)]
            assert all(fut.result() == "shadow" for fut in f_translate)
            assert all(fut.result() is False for fut in f_bootstrap)
            for fut in f_preflight:
                assert fut.result().get("send_allowed") is False


def test_mounted_honorarios_gmail_draft_only_and_send_routes_blocked(tmp_path: Path) -> None:
    from honorarios_app.gmail_draft_api import assert_allowed_gmail_api_request

    app = _create_isolated_app(tmp_path)
    mounted_subapps = [
        getattr(route, "app", None)
        for route in app.routes
        if getattr(route, "path", "") in {"/honorarios", "/honorarios-shadow"}
    ]
    assert len(mounted_subapps) == 2
    for subapp in mounted_subapps:
        gmail_routes = [
            str(getattr(route, "path", ""))
            for route in subapp.routes
            if "gmail" in str(getattr(route, "path", "")).lower()
        ]
        assert gmail_routes
        for route_path in gmail_routes:
            lowered = route_path.lower()
            assert "send" not in lowered
            assert "delete" not in lowered
            assert "trash" not in lowered

    with patch.object(socket.socket, "connect", side_effect=AssertionError("Network forbidden")):
        for forbidden_method, forbidden_url in (
            ("POST", "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"),
            ("POST", "https://gmail.googleapis.com/gmail/v1/users/me/drafts/send"),
            ("POST", "https://gmail.googleapis.com/gmail/v1/users/me/drafts/r-123/send"),
            ("POST", "https://gmail.googleapis.com/gmail/v1/users/me/drafts/r-123%2fsend"),
            ("DELETE", "https://gmail.googleapis.com/gmail/v1/users/me/drafts/r-123"),
        ):
            try:
                assert_allowed_gmail_api_request(forbidden_method, forbidden_url)
            except PermissionError:
                pass
            else:
                raise AssertionError(f"Expected PermissionError for {forbidden_method} {forbidden_url}")


def test_honorarios_disabled_gracefully_without_crashing_host(tmp_path: Path) -> None:
    app = _create_isolated_app(tmp_path, honorarios_enabled=False)
    with TestClient(app, base_url="http://127.0.0.1:8877") as client:
        status = client.get("/api/honorarios/mount-status?mode=shadow")
        assert status.status_code == 200
        payload = status.json()["normalized_payload"]["honorarios"]
        assert payload["mounted"] is False
        assert payload["reason"] == "disabled"
        bootstrap = client.get("/api/bootstrap?mode=shadow")
        assert bootstrap.status_code == 200
        assert client.get("/?mode=shadow").status_code == 200


def test_honorarios_mount_compatibility_and_scripts_namespace_recovery(tmp_path: Path) -> None:
    import sys
    import types
    from legalpdf_translate.honorarios_docx import CANONICAL_INTERPRETATION_TEMPLATE_VERSION
    from legalpdf_translate.honorarios_mount import (
        EXPECTED_ADAPTER_CONTRACT_VERSION,
        EXPECTED_CANONICAL_TEMPLATE_VERSION,
        _ensure_honorarios_importable,
    )

    assert CANONICAL_INTERPRETATION_TEMPLATE_VERSION == EXPECTED_CANONICAL_TEMPLATE_VERSION

    # Simulate a conflicting namespace-only `scripts` package (or foreign path)
    fake_scripts = types.ModuleType("scripts")
    fake_scripts.__file__ = None
    fake_sub = types.ModuleType("scripts.generate_pdf")
    fake_sub.__file__ = str(tmp_path / "foreign_scripts" / "generate_pdf.py")
    saved_scripts = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "scripts" or k.startswith("scripts.")}
    try:
        sys.modules["scripts"] = fake_scripts
        sys.modules["scripts.generate_pdf"] = fake_sub
        ok, resolved_repo, reason = _ensure_honorarios_importable()
        assert ok is True, reason
        assert resolved_repo is not None
        import scripts.generate_pdf as loaded_gen
        assert Path(loaded_gen.__file__).resolve().is_relative_to(resolved_repo.resolve())
        assert loaded_gen.CANONICAL_TEMPLATE_VERSION == EXPECTED_CANONICAL_TEMPLATE_VERSION
    finally:
        for k in [k for k in list(sys.modules) if k == "scripts" or k.startswith("scripts.")]:
            sys.modules.pop(k, None)
        sys.modules.update(saved_scripts)

    app = _create_isolated_app(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8877") as client:
        status = client.get("/api/honorarios/mount-status?mode=shadow").json()["normalized_payload"]["honorarios"]
        assert status["canonical_template_version"] == EXPECTED_CANONICAL_TEMPLATE_VERSION
        assert status["adapter_contract_version"] == EXPECTED_ADAPTER_CONTRACT_VERSION
        assert status["compatible"] is True
        assert status["honorarios_branch"]
        assert status["honorarios_short_sha"]


def test_cross_renderer_canonical_template_consistency_pdf_html_docx(tmp_path: Path) -> None:
    from datetime import date
    from docx import Document
    from pypdf import PdfReader
    from legalpdf_translate.honorarios_docx import (
        CANONICAL_INTERPRETATION_TEMPLATE_VERSION,
        build_interpretation_honorarios_draft,
        default_interpretation_recipient_block,
        generate_honorarios_docx,
    )
    from legalpdf_translate.honorarios_mount import _ensure_honorarios_importable
    from legalpdf_translate.user_profile import default_primary_profile

    ok, resolved_repo, reason = _ensure_honorarios_importable()
    assert ok and resolved_repo is not None, reason
    from scripts.generate_pdf import (
        CANONICAL_TEMPLATE_VERSION,
        DEFAULT_TEMPLATE,
        build_rendered_request,
        format_rendered_request_text,
        generate_pdf,
        render_html,
    )

    assert CANONICAL_TEMPLATE_VERSION == CANONICAL_INTERPRETATION_TEMPLATE_VERSION == "interprete_canonical_v1"

    profile_obj = default_primary_profile(email="interpreter@example.invalid")
    profile_obj.first_name = "Example"
    profile_obj.last_name = "Interpreter"
    profile_obj.document_name_override = "Example Interpreter"
    profile_obj.postal_address = "Rua Exemplo 10, 7800-000 Beja"
    profile_obj.iban = "PT50000000000000000000000"
    profile_obj.travel_origin_label = "Example Origin"
    profile_dict = {
        "applicant_name": profile_obj.document_name,
        "address": profile_obj.postal_address,
        "default_origin": profile_obj.travel_origin_label,
        "iban": profile_obj.iban,
        "vat_irs_phrase": "Este serviço inclui a taxa IVA de 23% e não tem retenção de IRS.",
        "payment_phrase": "O Pagamento deverá ser efetuado para o seguinte IBAN:",
        "default_closing_city": "Fictional City",
        "default_closing_phrase": "Espera deferimento",
        "signature_label": "O requerente",
        "signature_name": profile_obj.document_name,
    }

    for include_transport in (True, False):
        docx_draft = build_interpretation_honorarios_draft(
            case_number="4/23.5TSTXX",
            case_entity="Ministério Público de Fictional City",
            case_city="Fictional City",
            service_date="2026-12-02",
            service_entity="Ministério Público de Fictional City",
            service_city="Fictional City",
            use_service_location_in_honorarios=False,
            include_transport_sentence_in_honorarios=include_transport,
            travel_km_outbound=26 if include_transport else 0,
            travel_km_return=26 if include_transport else 0,
            recipient_block=default_interpretation_recipient_block(
                "Ministério Público de Fictional City",
                "Fictional City",
            ),
            profile=profile_obj,
            today=date(2026, 12, 4),
        )
        docx_path = tmp_path / f"canonical_{include_transport}.docx"
        generate_honorarios_docx(docx_draft, docx_path)
        docx_text = "\n".join(p.text for p in Document(docx_path).paragraphs if p.text.strip())

        intake = {
            "case_number": "4/23.5TSTXX",
            "addressee": default_interpretation_recipient_block(
                "Ministério Público de Fictional City",
                "Fictional City",
            ),
            "payment_entity": "Ministério Público de Fictional City",
            "service_entity": "Ministério Público de Fictional City",
            "service_entity_type": "ministerio_publico",
            "entities_differ": False,
            "service_place": "Ministério Público de Fictional City",
            "service_date": "2026-12-02",
            "service_date_source": "user_confirmed",
            "service_start_time": "10:00",
            "service_end_time": "11:00",
            "claim_interpreting": True,
            "claim_transport": include_transport,
            "transport": {
                "origin": "Example Origin",
                "destination": "Fictional City",
                "km_one_way": 26,
                "round_trip_phrase": "ida_volta",
            },
            "closing_city": "Fictional City",
            "closing_date": "2026-12-04",
        }
        rendered = build_rendered_request(intake, profile_dict)
        golden_text = format_rendered_request_text(rendered)
        html_path = tmp_path / f"canonical_{include_transport}.html"
        pdf_path = tmp_path / f"canonical_{include_transport}.pdf"
        render_html(DEFAULT_TEMPLATE, rendered, html_path)
        generate_pdf(rendered, pdf_path)

        html_text = html_path.read_text(encoding="utf-8")
        pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(pdf_path).pages)
        docx_norm = " ".join(docx_text.split())
        golden_norm = " ".join(golden_text.split())
        html_norm = " ".join(html_text.split())
        pdf_norm = " ".join(pdf_text.split())

        required_snippets = [
            "Número de processo: 4/23.5TSTXX",
            "Exmo. Sr. Procurador do Ministério Público de Fictional City",
            "Venho por este meio requerer o pagamento dos honorários devidos, em virtude de ter sido nomeado intérprete no âmbito do processo acima identificado, no dia 02/12/2026",
            "Este serviço inclui a taxa IVA de 23% e não tem retenção de IRS.",
            "O Pagamento deverá ser efetuado para o seguinte IBAN: PT50000000000000000000000",
            "Melhores cumprimentos,",
            "Espera deferimento",
            "O requerente",
            "Example Interpreter",
        ]
        if include_transport:
            required_snippets.append("26 Km para a ida e 26 Km para a volta.")
        for clause in required_snippets:
            assert clause in docx_norm
            assert clause in golden_norm
            assert clause in html_norm
            assert clause in pdf_norm
        assert "Fictional City 04 de dezembro de 2026" in docx_norm
        assert "Fictional City 4 de dezembro de 2026" in golden_norm
        assert "Fictional City 4 de dezembro de 2026" in html_norm
        assert "Fictional City 4 de dezembro de 2026" in pdf_norm
        for output_text in (docx_norm, golden_norm, html_norm, pdf_norm):
            assert "10:00" not in output_text
            assert "11:00" not in output_text
            assert "Fictional City, 04 de dezembro" not in output_text
            assert "Fictional City, 4 de dezembro" not in output_text
            assert "Pede deferimento" not in output_text
            assert "Assinatura" not in output_text
            assert "___" not in output_text


def test_unified_gmail_send_guard_hook_and_explicit_live_root_isolation(tmp_path: Path) -> None:
    import importlib.util
    from fastapi import FastAPI
    from honorarios_app.runtime import create_synthetic_runtime
    from legalpdf_translate.honorarios_mount import mount_honorarios_into_shadow_app

    hook_path = Path(__file__).resolve().parents[1] / ".agents" / "hooks" / "guard_command.py"
    spec = importlib.util.spec_from_file_location("unified_guard_command", hook_path)
    assert spec is not None and spec.loader is not None
    hook_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_mod)

    for forbidden in (
        "gmail mutate send --to x@example.invalid",
        "gmail.exe mutate send-draft r-123",
        "$env:AGY_UNATTENDED='1'; gmail mutate reply --id abc",
        "AGY_UNATTENDED=1 gmail mutate forward --id abc",
        "env -u AGY_UNATTENDED gmail mutate send --to x@example.invalid",
        "timeout 10 gmail mutate send --to x@example.invalid",
        'bash -c "gmail mutate send --to x@example.invalid"',
        'gmail mutate send --to x@example.invalid --subject "--help"',
        "gmail mutate trash m-1",
        "gmail mutate delete-draft r-1",
    ):
        assert hook_mod.inspect_command(forbidden)["decision"] == "deny"
    for ask_cmd in (
        "gmail mutate archive m-1",
        "gmail mutate update-draft r-1 --body hi",
    ):
        assert hook_mod.inspect_command(ask_cmd)["decision"] == "ask"
    assert hook_mod.inspect_command("gmail mutate send --help")["decision"] == "allow"
    assert hook_mod.inspect_command("gmail mutate create-draft --to x@example.invalid")["decision"] == "allow"

    explicit_live = tmp_path / "explicit_live_runtime"
    create_synthetic_runtime(explicit_live)
    shadow_root = tmp_path / "shadow_root"
    host = FastAPI()
    status = mount_honorarios_into_shadow_app(
        host,
        shadow_runtime_root=shadow_root,
        live_honorarios_root=explicit_live,
    )
    assert status["isolation_mode"] == "explicit_live_root"
    with TestClient(host, base_url="http://127.0.0.1:8877") as client:
        assert client.get("/honorarios/api/health").status_code == 200
        assert client.get("/honorarios-shadow/api/health").json()["synthetic_runtime"] is True


def test_honorarios_mount_never_spawns_subprocess(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from fastapi import FastAPI
    from legalpdf_translate.honorarios_mount import mount_honorarios_into_shadow_app

    def _forbid_subprocess(*_args, **_kwargs):
        raise AssertionError("mount_honorarios_into_shadow_app must not spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    host = FastAPI()
    status = mount_honorarios_into_shadow_app(
        host,
        shadow_runtime_root=tmp_path / "shadow_no_subproc",
    )
    assert status["mounted"] is True
    assert status["compatible"] is True
    assert status["honorarios_branch"]
    assert status["honorarios_short_sha"]
    assert status["honorarios_short_sha"] != "unknown"


def test_translate_recent_work_prefill_preserves_date_role_separation() -> None:
    root = Path(__file__).resolve().parents[1]
    presentation_js = (root / "src" / "legalpdf_translate" / "shadow_web" / "static" / "recent_work_presentation.js").read_text(encoding="utf-8")
    recent_ui_js = (root / "src" / "legalpdf_translate" / "shadow_web" / "static" / "recent_work_ui.js").read_text(encoding="utf-8")
    app_js = (root / "src" / "legalpdf_translate" / "shadow_web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "Send Case to Honorários" in presentation_js
    assert "onSendToHonorarios" in recent_ui_js
    assert "buildHonorariosPrefillDetailFromHistoryItem" in app_js
    assert 'date_role: "translation_reference_only"' in app_js
    assert "document_language" in app_js

    from tests.test_shadow_web_api import run_browser_esm_json_probe

    probe_script = r"""
const mod = await import(__RECENT_WORK_UI_URL__);
function mk(tag = "div") {
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    className: "",
    children: [],
    type: "",
    disabled: false,
    _text: "",
    appendChild(c) { if (c) this.children.push(c); return c; },
    replaceChildren(...n) { this.children = [...n]; },
    addEventListener(t, fn) { (listeners[t] ||= []).push(fn); },
    click() { (listeners.click || []).forEach((fn) => fn({ target: this, preventDefault() {} })); },
  };
  Object.defineProperty(el, "textContent", {
    get() { return this.children.length ? this.children.map((c) => c.textContent || "").join("") : this._text; },
    set(v) { this._text = String(v ?? ""); this.children = []; },
  });
  return el;
}
globalThis.document = {
  createElement: mk,
  createTextNode: (v) => ({ textContent: String(v ?? ""), children: [] }),
};
const container = mk("div");
let clickedPayload = null;
const items = [{ id: 7, job_type: "Translation", case_number: "99/26.0TSTXX", case_entity: "Tribunal", case_city: "Beja", target_lang: "AR", completed_at: "2026-12-01" }];
const transById = new Map([[7, { row: { id: 7, job_type: "Translation", case_number: "99/26.0TSTXX", case_entity: "Tribunal", case_city: "Beja", target_lang: "AR", completed_at: "2026-12-01" }, seed: { source_filename: "sample.pdf" } }]]);
mod.renderRecentJobsInto(container, items, new Map(), transById, {
  onSendToHonorarios(payload) { clickedPayload = payload; },
});
const buttons = [];
function collect(n) { if (n.tagName === "BUTTON") buttons.push(n); for (const c of n.children || []) collect(c); }
collect(container);
const sendBtn = buttons.find((b) => b.textContent === "Send Case to Honorários");
if (sendBtn) sendBtn.click();
console.log(JSON.stringify({ buttonTexts: buttons.map((b) => b.textContent), clickedId: clickedPayload?.item?.id ?? null }));
"""
    probe = run_browser_esm_json_probe(probe_script, {"__RECENT_WORK_UI_URL__": "recent_work_ui.js"}, timeout_seconds=30)
    assert probe["buttonTexts"] == ["Open", "Send Case to Honorários", "Delete record"]
    assert probe["clickedId"] == 7
