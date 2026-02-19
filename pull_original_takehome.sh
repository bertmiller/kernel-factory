#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/anthropics/original_performance_takehome.git"
TARGET_DIR="${1:-original_performance_takehome}"

if [[ -d "${TARGET_DIR}/.git" ]]; then
  current_remote="$(git -C "${TARGET_DIR}" remote get-url origin || true)"
  if [[ -n "${current_remote}" && "${current_remote}" != "${REPO_URL}" ]]; then
    echo "error: ${TARGET_DIR} is a git repo, but origin is not ${REPO_URL}" >&2
    echo "current origin: ${current_remote}" >&2
    exit 1
  fi

  if [[ -z "${current_remote}" ]]; then
    git -C "${TARGET_DIR}" remote add origin "${REPO_URL}"
  fi

  git -C "${TARGET_DIR}" fetch --prune origin

  default_branch="$(git -C "${TARGET_DIR}" remote show origin | sed -n 's/.*HEAD branch: //p')"
  if [[ -z "${default_branch}" ]]; then
    default_branch="main"
  fi

  git -C "${TARGET_DIR}" checkout "${default_branch}"
  git -C "${TARGET_DIR}" pull --ff-only origin "${default_branch}"
  echo "updated ${TARGET_DIR} from ${REPO_URL} (${default_branch})"
  exit 0
fi

if [[ -e "${TARGET_DIR}" ]]; then
  echo "error: ${TARGET_DIR} exists but is not a git repository." >&2
  echo "remove or rename it, then run this script again." >&2
  exit 1
fi

git clone --depth 1 "${REPO_URL}" "${TARGET_DIR}"
echo "cloned ${REPO_URL} -> ${TARGET_DIR}"
