"""Safe sub-app mounting adapter for LegalPDF Honorários inside LegalPDF Translate."""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI

HONORARIOS_LIVE_PREFIX = "/honorarios"
HONORARIOS_SHADOW_PREFIX = "/honorarios-shadow"
EXPECTED_CANONICAL_TEMPLATE_VERSION = "interprete_canonical_v1"
EXPECTED_ADAPTER_CONTRACT_VERSION = "2026-05-10.optional-gmail-boundary.v4"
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
    # Support paired dual-repo workspaces (e.g., Antigravity Remote Agents or sibling worktrees).
    repo_parent = Path(__file__).resolve().parents[3]
    candidates.append(repo_parent / "honorarios-interpreting")
    candidates.append(Path("/workspace/honorarios-interpreting"))
    candidates.append(_DEFAULT_SIBLING_REPO)

    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if (resolved / "honorarios_app" / "web.py").is_file():
            return resolved
    return None


def _is_module_under_dir(module: Any, target_dir: Path) -> bool:
    module_file = getattr(module, "__file__", None)
    if not module_file:
        return False
    try:
        return Path(str(module_file)).resolve().is_relative_to(target_dir)
    except OSError:
        return False


def _clear_conflicting_scripts_modules(expected_scripts_dir: Path) -> None:
    """Remove foreign or namespace-only `scripts` modules before importing Honorários."""
    existing_scripts = sys.modules.get("scripts")
    if existing_scripts is not None and not _is_module_under_dir(existing_scripts, expected_scripts_dir):
        for mod_name in [name for name in list(sys.modules) if name == "scripts" or name.startswith("scripts.")]:
            mod = sys.modules.get(mod_name)
            if mod is None or not _is_module_under_dir(mod, expected_scripts_dir):
                sys.modules.pop(mod_name, None)
        importlib.invalidate_caches()


def _ensure_honorarios_importable(repo_root: Path | None = None) -> tuple[bool, Path | None, str]:
    resolved_repo = resolve_honorarios_repo_root(repo_root)
    if resolved_repo is not None:
        repo_str = str(resolved_repo)
        sys.path[:] = [repo_str, *[entry for entry in sys.path if entry != repo_str]]
        _clear_conflicting_scripts_modules((resolved_repo / "scripts").resolve())

    try:
        import honorarios_app.runtime  # noqa: F401
        import honorarios_app.services  # noqa: F401
        import honorarios_app.web  # noqa: F401
        import scripts.generate_pdf as generate_pdf  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return False, resolved_repo, f"unavailable:{type(exc).__name__}"
    if resolved_repo is not None and not _is_module_under_dir(generate_pdf, (resolved_repo / "scripts").resolve()):
        return False, resolved_repo, "unavailable:scripts_origin_mismatch"
    return True, resolved_repo, "ok"


def _resolve_git_dirs(repo_root: Path) -> tuple[Path, Path] | None:
    """Resolve `.git` metadata directories without spawning a git subprocess."""
    git_entry = repo_root / ".git"
    try:
        if git_entry.is_dir():
            resolved = git_entry.resolve()
            return resolved, resolved
        if git_entry.is_file():
            raw = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if not raw.lower().startswith("gitdir:"):
                return None
            rel_or_abs = Path(raw.split(":", 1)[1].strip())
            git_dir = rel_or_abs if rel_or_abs.is_absolute() else (repo_root / rel_or_abs)
            git_dir = git_dir.resolve()
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                common_raw = Path(commondir_file.read_text(encoding="utf-8", errors="replace").strip())
                common_dir = (common_raw if common_raw.is_absolute() else (git_dir / common_raw)).resolve()
            else:
                common_dir = git_dir
            return git_dir, common_dir
    except OSError:
        return None
    return None


def _read_git_head_identity(repo_root: Path | None) -> tuple[str, str]:
    """Read `(branch, short_sha)` purely from `.git` files with zero subprocesses."""
    if repo_root is None:
        return "", ""
    dirs = _resolve_git_dirs(repo_root)
    if dirs is None:
        return "packaged", "unknown"
    git_dir, common_dir = dirs
    try:
        head_text = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "unknown", "unknown"
    if not head_text:
        return "unknown", "unknown"
    if head_text.startswith("ref:"):
        ref_name = head_text[4:].strip()
        branch = ref_name[len("refs/heads/") :] if ref_name.startswith("refs/heads/") else ref_name
        sha = ""
        for base in (git_dir, common_dir):
            ref_file = base / ref_name
            try:
                if ref_file.is_file():
                    sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
                    if sha:
                        break
            except OSError:
                continue
        if not sha:
            packed_refs = common_dir / "packed-refs"
            try:
                if packed_refs.is_file():
                    for line in packed_refs.read_text(encoding="utf-8", errors="replace").splitlines():
                        stripped = line.strip()
                        if not stripped or stripped.startswith(("#", "^")):
                            continue
                        parts = stripped.split(" ", 1)
                        if len(parts) == 2 and parts[1] == ref_name:
                            sha = parts[0]
                            break
            except OSError:
                pass
        return branch or "unknown", (sha[:7] if sha else "unknown")
    return "HEAD", head_text[:7]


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
            "canonical_template_version": "",
            "adapter_contract_version": "",
            "honorarios_branch": "",
            "honorarios_short_sha": "",
            "compatible": False,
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
            "canonical_template_version": "",
            "adapter_contract_version": "",
            "honorarios_branch": "",
            "honorarios_short_sha": "",
            "compatible": False,
            "reason": import_reason,
        }

    from honorarios_app.runtime import create_synthetic_runtime, runtime_path_overrides
    from honorarios_app import services as honorarios_services
    from honorarios_app.web import mount_honorarios_subapp
    from scripts import generate_pdf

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
    canonical_template_version = str(getattr(generate_pdf, "CANONICAL_TEMPLATE_VERSION", "") or "")
    adapter_contract_version = str(
        getattr(honorarios_services, "LEGALPDF_ADAPTER_CONTRACT_VERSION", "") or ""
    )
    honorarios_branch, honorarios_short_sha = _read_git_head_identity(resolved_repo)
    compatible = bool(
        canonical_template_version == EXPECTED_CANONICAL_TEMPLATE_VERSION
        and adapter_contract_version == EXPECTED_ADAPTER_CONTRACT_VERSION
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
        "canonical_template_version": canonical_template_version,
        "adapter_contract_version": adapter_contract_version,
        "honorarios_branch": honorarios_branch,
        "honorarios_short_sha": honorarios_short_sha,
        "compatible": compatible,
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
