"""Safe sub-app mounting adapter for LegalPDF Honorários inside LegalPDF Translate."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI

HONORARIOS_LIVE_PREFIX = "/honorarios"
HONORARIOS_SHADOW_PREFIX = "/honorarios-shadow"
_DEFAULT_SIBLING_REPO = (
    Path.home() / "Documents" / "Codex" / "2026-05-02" / "gmail-plugin-gmail-openai-curated-do"
)


def _env_disabled() -> bool:
    return str(os.environ.get("LEGALPDF_HONORARIOS_DISABLED", "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def resolve_honorarios_repo_root(explicit_repo_root: Path | str | None = None) -> Path | None:
    """Resolve an existing local Honorários checkout without assuming cwd."""
    candidates: list[Path] = []
    if explicit_repo_root:
        candidates.append(Path(explicit_repo_root))
    env_repo = str(os.environ.get("LEGALPDF_HONORARIOS_REPO", "")).strip()
    if env_repo:
        candidates.append(Path(env_repo))
    candidates.append(_DEFAULT_SIBLING_REPO)

    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if (resolved / "honorarios_app" / "web.py").is_file():
            return resolved
    return None


def _ensure_honorarios_importable(repo_root: Path | None = None) -> tuple[bool, Path | None, str]:
    resolved_repo = resolve_honorarios_repo_root(repo_root)
    if resolved_repo is not None:
        repo_str = str(resolved_repo)
        if not sys.path or sys.path[0] != repo_str:
            sys.path.insert(0, repo_str)
        existing_scripts = sys.modules.get("scripts")
        if existing_scripts is not None and not getattr(existing_scripts, "__file__", None):
            sys.modules.pop("scripts", None)

    try:
        import honorarios_app.runtime  # noqa: F401
        import honorarios_app.web  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return False, resolved_repo, f"unavailable:{type(exc).__name__}"
    return True, resolved_repo, "ok"


def _ensure_synthetic_runtime(runtime_dir: Path, create_synthetic_runtime_fn: Any) -> Path:
    resolved = runtime_dir.resolve()
    marker = resolved / "config" / "synthetic-runtime.local.json"
    if not marker.is_file():
        create_synthetic_runtime_fn(resolved)
    return resolved


def mount_honorarios_into_shadow_app(
    app: FastAPI,
    *,
    shadow_runtime_root: Path,
    live_honorarios_root: Path | None = None,
    repo_root: Path | None = None,
    allow_real_live_runtime: bool = False,
    enabled: bool = True,
) -> dict[str, Any]:
    """Mount `/honorarios` and isolated `/honorarios-shadow` on the host FastAPI app."""
    if not enabled or _env_disabled():
        return {
            "mounted": False,
            "available": False,
            "shadow_mounted": False,
            "live_mounted": False,
            "live_prefix": HONORARIOS_LIVE_PREFIX,
            "shadow_prefix": HONORARIOS_SHADOW_PREFIX,
            "draft_only": True,
            "send_allowed": False,
            "isolation_mode": "disabled",
            "repo_available": False,
            "reason": "disabled",
        }

    ok, resolved_repo, import_reason = _ensure_honorarios_importable(repo_root)
    if not ok:
        return {
            "mounted": False,
            "available": False,
            "shadow_mounted": False,
            "live_mounted": False,
            "live_prefix": HONORARIOS_LIVE_PREFIX,
            "shadow_prefix": HONORARIOS_SHADOW_PREFIX,
            "draft_only": True,
            "send_allowed": False,
            "isolation_mode": "unavailable",
            "repo_available": resolved_repo is not None,
            "reason": import_reason,
        }

    from honorarios_app.runtime import create_synthetic_runtime, runtime_path_overrides
    from honorarios_app.web import mount_honorarios_subapp

    shadow_dir = _ensure_synthetic_runtime(
        Path(shadow_runtime_root) / "honorarios-shadow-runtime",
        create_synthetic_runtime,
    )
    mount_honorarios_subapp(
        app,
        prefix=HONORARIOS_SHADOW_PREFIX,
        **runtime_path_overrides(shadow_dir),
    )

    if live_honorarios_root is not None:
        live_overrides = runtime_path_overrides(Path(live_honorarios_root))
        isolation_mode = "explicit_live_root"
    elif (
        allow_real_live_runtime
        and resolved_repo is not None
        and (resolved_repo / "data").is_dir()
        and (resolved_repo / "config").is_dir()
    ):
        live_overrides = {}
        isolation_mode = "real_honorarios_runtime"
    else:
        isolated_live_dir = _ensure_synthetic_runtime(
            Path(shadow_runtime_root) / "honorarios-isolated-live-runtime",
            create_synthetic_runtime,
        )
        live_overrides = runtime_path_overrides(isolated_live_dir)
        isolation_mode = "isolated_synthetic_live"

    mount_honorarios_subapp(
        app,
        prefix=HONORARIOS_LIVE_PREFIX,
        **live_overrides,
    )
    return {
        "mounted": True,
        "available": True,
        "shadow_mounted": True,
        "live_mounted": True,
        "live_prefix": HONORARIOS_LIVE_PREFIX,
        "shadow_prefix": HONORARIOS_SHADOW_PREFIX,
        "draft_only": True,
        "send_allowed": False,
        "isolation_mode": isolation_mode,
        "repo_available": resolved_repo is not None,
        "reason": "mounted",
    }


def active_honorarios_prefix(mount_status: dict[str, Any] | None, *, runtime_mode: str) -> str:
    """Return the active URL prefix matching the host runtime mode."""
    status = mount_status if isinstance(mount_status, dict) else {}
    if not status.get("mounted"):
        return ""
    if str(runtime_mode or "").strip().lower() == "live":
        return str(status.get("live_prefix") or HONORARIOS_LIVE_PREFIX)
    return str(status.get("shadow_prefix") or HONORARIOS_SHADOW_PREFIX)
