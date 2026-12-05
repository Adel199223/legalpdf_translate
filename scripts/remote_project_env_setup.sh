#!/usr/bin/env bash
set -euo pipefail

# Project setup script for Antigravity Remote Agents (/home/antigravity/env-setup.sh).
# Checks out the isolated `feat/cloud-operations` branches on both attached repos
# instead of silently running their canonical `main` branches.

TARGET_BRANCH="${LEGALPDF_CLOUD_BRANCH:-feat/cloud-operations}"

find_repo_dir() {
  local marker="$1"
  shift
  for candidate in "$@"; do
    if [[ -e "${candidate}/${marker}" ]]; then
      echo "${candidate}"
      return 0
    fi
  done
  return 1
}

TRANSLATE_DIR="$(find_repo_dir "src/legalpdf_translate/cloud_ops.py" \
  "/workspace/legalpdf_translate" \
  "${HOME}/workspace/legalpdf_translate" \
  "${PWD}/legalpdf_translate" \
  "${PWD}" || find_repo_dir "pyproject.toml" \
  "/workspace/legalpdf_translate" \
  "${HOME}/workspace/legalpdf_translate" \
  "${PWD}/legalpdf_translate" \
  "${PWD}" || true)"

HONORARIOS_DIR="$(find_repo_dir "honorarios_app/web.py" \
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
  git -C "${repo_dir}" fetch origin "${TARGET_BRANCH}" --quiet
  git -C "${repo_dir}" checkout -B "${TARGET_BRANCH}" "origin/${TARGET_BRANCH}" --quiet
  local branch sha
  branch="$(git -C "${repo_dir}" rev-parse --abbrev-ref HEAD)"
  sha="$(git -C "${repo_dir}" rev-parse --short HEAD)"
  echo "Checked out ${repo_dir}: ${branch} @ ${sha}"
}

checkout_cloud_branch "${HONORARIOS_DIR}"
checkout_cloud_branch "${TRANSLATE_DIR}"

export LEGALPDF_HONORARIOS_REPO="${HONORARIOS_DIR}"
bash "${TRANSLATE_DIR}/scripts/setup_cloud_env.sh"
