#!/usr/bin/env bash
set -euo pipefail

# Project setup script for Antigravity Remote Agents (/home/antigravity/env-setup.sh).
# Checks out the isolated `feat/cloud-operations` branches on both attached repos
# instead of silently running their canonical `main` branches.

TARGET_BRANCH="${LEGALPDF_CLOUD_BRANCH:-feat/cloud-operations}"

find_repo_dir() {
  local repo_name="$1"
  local marker="$2"
  shift 2
  for candidate in "$@"; do
    if [[ -e "${candidate}/${marker}" ]]; then
      echo "${candidate}"
      return 0
    fi
  done
  local found
  found="$(find "${HOME}" /home/antigravity -maxdepth 4 -path "*/${repo_name}/${marker}" -print -quit 2>/dev/null || true)"
  if [[ -n "${found}" ]]; then
    local suffix="/${marker}"
    echo "${found%${suffix}}"
    return 0
  fi
  return 1
}

TRANSLATE_DIR="$(find_repo_dir "legalpdf_translate" "src/legalpdf_translate/cloud_ops.py" \
  "/home/antigravity/Adel199223/legalpdf_translate" \
  "${HOME}/Adel199223/legalpdf_translate" \
  "/workspace/legalpdf_translate" \
  "${HOME}/workspace/legalpdf_translate" \
  "${PWD}/legalpdf_translate" \
  "${PWD}" \
  || find_repo_dir "legalpdf_translate" "pyproject.toml" \
  "/home/antigravity/Adel199223/legalpdf_translate" \
  "${HOME}/Adel199223/legalpdf_translate" \
  "/workspace/legalpdf_translate" \
  "${HOME}/workspace/legalpdf_translate" \
  "${PWD}/legalpdf_translate" \
  "${PWD}" || true)"

HONORARIOS_DIR="$(find_repo_dir "honorarios-interpreting" "honorarios_app/web.py" \
  "/home/antigravity/Adel199223/honorarios-interpreting" \
  "${HOME}/Adel199223/honorarios-interpreting" \
  "/workspace/honorarios-interpreting" \
  "${HOME}/workspace/honorarios-interpreting" \
  "${PWD}/honorarios-interpreting" \
  "${PWD}/../honorarios-interpreting" || true)"

if [[ -z "${TRANSLATE_DIR}" ]]; then
  echo "ERROR: Could not locate attached legalpdf_translate repository." >&2
  exit 1
fi
if [[ -z "${HONORARIOS_DIR}" ]]; then
  echo "ERROR: Could not locate attached honorarios-interpreting repository." >&2
  exit 1
fi

checkout_cloud_branch() {
  local repo_dir="$1"
  local current_branch
  current_branch="$(git -C "${repo_dir}" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
  if [[ "${current_branch}" != "${TARGET_BRANCH}" || "${LEGALPDF_CLOUD_FORCE_FETCH:-0}" == "1" ]]; then
    git -C "${repo_dir}" fetch origin "${TARGET_BRANCH}" --quiet
    git -C "${repo_dir}" checkout -B "${TARGET_BRANCH}" "origin/${TARGET_BRANCH}" --quiet
  fi
  local branch sha
  branch="$(git -C "${repo_dir}" rev-parse --abbrev-ref HEAD)"
  sha="$(git -C "${repo_dir}" rev-parse --short HEAD)"
  echo "Using ${repo_dir}: ${branch} @ ${sha}"
}

checkout_cloud_branch "${HONORARIOS_DIR}"
checkout_cloud_branch "${TRANSLATE_DIR}"

export LEGALPDF_HONORARIOS_REPO="${HONORARIOS_DIR}"
bash "${TRANSLATE_DIR}/scripts/setup_cloud_env.sh"
