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
