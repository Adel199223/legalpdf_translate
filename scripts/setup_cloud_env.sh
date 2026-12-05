#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${LEGALPDF_CLOUD_VENV:-${REPO_ROOT}/.venv-cloud}"
HONORARIOS_DIR="${LEGALPDF_HONORARIOS_REPO:-}"

if [[ -z "${HONORARIOS_DIR}" ]]; then
  for candidate in \
    "$(dirname "${REPO_ROOT}")/honorarios-interpreting" \
    "/workspace/honorarios-interpreting"
  do
    if [[ -f "${candidate}/honorarios_app/web.py" ]]; then
      HONORARIOS_DIR="${candidate}"
      break
    fi
  done
fi

choose_python() {
  for candidate in python3.11 python3 python; do
    if command -v "${candidate}" >/dev/null 2>&1; then
      if "${candidate}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>/dev/null; then
        command -v "${candidate}"
        return 0
      fi
    fi
  done
  return 1
}

PYTHON_BIN="$(choose_python || true)"
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "ERROR: Python >=3.11 is required for LegalPDF Cloud Operations." >&2
  exit 1
fi

if [[ ! -d "${VENV_DIR}" ]]; then
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi

VENV_PY="${VENV_DIR}/bin/python"
PINNED_RUNTIME_DEPS=(
  "cryptography==50.0.1"
  "fastapi==0.136.1"
  "google-genai==3.6.1"
  "httpx==0.28.1"
  "jinja2==3.1.6"
  "keyring==25.7.0"
  "openai==2.36.0"
  "pdf2image==1.17.0"
  "pillow==12.2.0"
  "pymupdf==1.27.2.3"
  "pypdf==6.10.2"
  "python-docx==1.2.0"
  "python-dotenv==1.2.2"
  "python-multipart==0.0.28"
  "reportlab==4.5.0"
  "tzdata==2026.4"
  "uvicorn==0.46.0"
  "typing_extensions>=4.12.2"
)

if command -v uv >/dev/null 2>&1; then
  uv pip install --python "${VENV_PY}" --quiet "${PINNED_RUNTIME_DEPS[@]}"
  uv pip install --python "${VENV_PY}" --quiet --no-deps -e "${REPO_ROOT}"
  if [[ -n "${HONORARIOS_DIR}" && -f "${HONORARIOS_DIR}/pyproject.toml" ]]; then
    uv pip install --python "${VENV_PY}" --quiet --no-deps -e "${HONORARIOS_DIR}"
  fi
else
  "${VENV_PY}" -m pip install --quiet --upgrade pip
  "${VENV_PY}" -m pip install --quiet "${PINNED_RUNTIME_DEPS[@]}"
  "${VENV_PY}" -m pip install --quiet --no-deps -e "${REPO_ROOT}"
  if [[ -n "${HONORARIOS_DIR}" && -f "${HONORARIOS_DIR}/pyproject.toml" ]]; then
    "${VENV_PY}" -m pip install --quiet --no-deps -e "${HONORARIOS_DIR}"
  fi
fi

if command -v apt-get >/dev/null 2>&1; then
  APT_PKGS=()
  command -v pdftoppm >/dev/null 2>&1 || APT_PKGS+=("poppler-utils")
  command -v tesseract >/dev/null 2>&1 || APT_PKGS+=("tesseract-ocr")
  for lang_pkg in tesseract-ocr-por tesseract-ocr-ara tesseract-ocr-eng tesseract-ocr-fra; do
    APT_PKGS+=("${lang_pkg}")
  done
  command -v soffice >/dev/null 2>&1 || APT_PKGS+=("libreoffice-writer")
  APT_PKGS+=("fonts-dejavu-core" "fonts-noto-core" "fonts-hosny-amiri")

  install_apt_pkg() {
    local pkg="$1"
    if [[ "$(id -u)" -eq 0 ]]; then
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${pkg}" >/dev/null 2>&1 || true
    elif command -v sudo >/dev/null 2>&1; then
      sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${pkg}" >/dev/null 2>&1 || true
    fi
  }

  if [[ "$(id -u)" -eq 0 ]]; then
    apt-get update -qq >/dev/null 2>&1 || true
  elif command -v sudo >/dev/null 2>&1; then
    sudo -n apt-get update -qq >/dev/null 2>&1 || true
  fi
  for pkg in "${APT_PKGS[@]}"; do
    install_apt_pkg "${pkg}"
  done
fi

"${VENV_PY}" -c "
import fitz, docx, reportlab, pypdf, fastapi, httpx, cryptography, google.genai, openai
import legalpdf_translate.cloud_ops
print('LegalPDF Cloud Operations ready (Translate):', legalpdf_translate.cloud_ops.__name__)
"

if [[ -n "${HONORARIOS_DIR}" ]]; then
  LEGALPDF_HONORARIOS_REPO="${HONORARIOS_DIR}" "${VENV_PY}" -c "
from legalpdf_translate.honorarios_mount import _ensure_honorarios_importable
ok, path, reason = _ensure_honorarios_importable()
assert ok, f'Honorarios import failed: {reason}'
import honorarios_app.cloud_cli, scripts.generate_pdf
assert scripts.generate_pdf.CANONICAL_TEMPLATE_VERSION == 'interprete_canonical_v1'
print('LegalPDF Cloud Operations ready (Honorarios):', path)
"
fi
