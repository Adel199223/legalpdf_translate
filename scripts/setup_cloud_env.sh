#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${LEGALPDF_CLOUD_VENV:-${HOME}/.venv-cloud}"
HONORARIOS_DIR="${LEGALPDF_HONORARIOS_REPO:-}"

if [[ -z "${HONORARIOS_DIR}" ]]; then
  for candidate in \
    "$(dirname "${REPO_ROOT}")/honorarios-interpreting" \
    "/home/antigravity/Adel199223/honorarios-interpreting" \
    "${HOME}/Adel199223/honorarios-interpreting" \
    "/workspace/honorarios-interpreting"
  do
    if [[ -f "${candidate}/honorarios_app/web.py" ]]; then
      HONORARIOS_DIR="${candidate}"
      break
    fi
  done
fi

if [[ -z "${HONORARIOS_DIR}" ]]; then
  FOUND_WEB="$(find "${HOME}" -maxdepth 3 -path "*/honorarios-interpreting/honorarios_app/web.py" -print -quit 2>/dev/null || true)"
  if [[ -n "${FOUND_WEB}" ]]; then
    HONORARIOS_DIR="$(cd "$(dirname "${FOUND_WEB}")/.." && pwd)"
  fi
fi

VENV_PY="${VENV_DIR}/bin/python"
if [[ -x "${VENV_PY}" ]]; then
  if [[ ! -e "${REPO_ROOT}/.venv-cloud" ]]; then
    ln -s "${VENV_DIR}" "${REPO_ROOT}/.venv-cloud" || true
  fi
  if [[ -n "${HONORARIOS_DIR}" && ! -e "${HONORARIOS_DIR}/.venv-cloud" ]]; then
    ln -s "${VENV_DIR}" "${HONORARIOS_DIR}/.venv-cloud" || true
  fi
fi

PYTHON_READY=0
if [[ -x "${VENV_PY}" ]]; then
  if LEGALPDF_HONORARIOS_REPO="${HONORARIOS_DIR}" "${VENV_PY}" -c "
import sys
assert sys.version_info[:2] == (3, 11)
import fitz, docx, reportlab, pypdf, fastapi, httpx, cryptography, google.genai, openai, legalpdf_translate.cloud_ops
if '${HONORARIOS_DIR}':
    from legalpdf_translate.honorarios_mount import _ensure_honorarios_importable
    ok, _p, _r = _ensure_honorarios_importable()
    assert ok
    import honorarios_app.cloud_cli, scripts.generate_pdf
    assert scripts.generate_pdf.CANONICAL_TEMPLATE_VERSION == 'interprete_canonical_v1'
" >/dev/null 2>&1; then
    PYTHON_READY=1
  fi
fi

APT_READY=1
if command -v apt-get >/dev/null 2>&1; then
  if ! (command -v pdftoppm >/dev/null 2>&1 \
    && command -v tesseract >/dev/null 2>&1 \
    && command -v soffice >/dev/null 2>&1 \
    && tesseract --list-langs 2>/dev/null | grep -q '^por$' \
    && tesseract --list-langs 2>/dev/null | grep -q '^ara$' \
    && fc-list : family 2>/dev/null | grep -qiE 'Amiri|Noto Naskh Arabic'); then
    APT_READY=0
  fi
fi

APT_PID=""
if [[ "${APT_READY}" -eq 0 ]]; then
  (
    APT_PKGS=(
      "poppler-utils"
      "tesseract-ocr"
      "tesseract-ocr-por"
      "tesseract-ocr-ara"
      "tesseract-ocr-eng"
      "tesseract-ocr-fra"
      "libreoffice-writer"
      "fonts-dejavu-core"
      "fonts-noto-core"
      "fonts-hosny-amiri"
    )
    APT_PREFIX=()
    if [[ "$(id -u)" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
      APT_PREFIX=("sudo" "-n")
    fi

    if "${APT_PREFIX[@]}" apt-get update -qq >/dev/null 2>&1; then
      if ! "${APT_PREFIX[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${APT_PKGS[@]}" >/dev/null 2>&1; then
        for pkg in "${APT_PKGS[@]}"; do
          "${APT_PREFIX[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${pkg}" >/dev/null 2>&1 || true
        done
      fi
    fi
  ) &
  APT_PID=$!
fi

if [[ "${PYTHON_READY}" -eq 0 ]]; then
  if [[ -x "${VENV_DIR}/bin/python" ]]; then
    if ! "${VENV_DIR}/bin/python" -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)" 2>/dev/null; then
      rm -rf "${VENV_DIR}"
    fi
  fi

  if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    if command -v uv >/dev/null 2>&1; then
      uv --no-config venv --python 3.11.9 --seed "${VENV_DIR}" || uv --no-config venv --python 3.11 --seed "${VENV_DIR}"
    elif command -v python3.11 >/dev/null 2>&1; then
      python3.11 -m venv "${VENV_DIR}"
    else
      python3 -m venv "${VENV_DIR}"
    fi
  fi

  if [[ ! -e "${REPO_ROOT}/.venv-cloud" ]]; then
    ln -s "${VENV_DIR}" "${REPO_ROOT}/.venv-cloud" || true
  fi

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

  EDITABLE_TARGETS=(-e "${REPO_ROOT}")
  if [[ -n "${HONORARIOS_DIR}" && -f "${HONORARIOS_DIR}/pyproject.toml" ]]; then
    EDITABLE_TARGETS+=(-e "${HONORARIOS_DIR}")
    if [[ ! -e "${HONORARIOS_DIR}/.venv-cloud" ]]; then
      ln -s "${VENV_DIR}" "${HONORARIOS_DIR}/.venv-cloud" || true
    fi
  fi

  if command -v uv >/dev/null 2>&1; then
    uv --no-config pip install --python "${VENV_PY}" --quiet "${PINNED_RUNTIME_DEPS[@]}"
    uv --no-config pip install --python "${VENV_PY}" --quiet --no-deps "${EDITABLE_TARGETS[@]}"
  else
    "${VENV_PY}" -m pip install --quiet --upgrade pip
    "${VENV_PY}" -m pip install --quiet "${PINNED_RUNTIME_DEPS[@]}"
    "${VENV_PY}" -m pip install --quiet --no-deps "${EDITABLE_TARGETS[@]}"
  fi
fi

if [[ -n "${APT_PID}" ]]; then
  wait "${APT_PID}"
fi

"${VENV_PY}" -c "
import sys, fitz, docx, reportlab, pypdf, fastapi, httpx, cryptography, google.genai, openai
import legalpdf_translate.cloud_ops
print('LegalPDF Cloud Operations ready (Translate):', sys.version.split()[0], legalpdf_translate.cloud_ops.__name__)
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
