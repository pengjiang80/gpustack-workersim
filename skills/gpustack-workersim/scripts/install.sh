#!/usr/bin/env bash
# Install the gpustack-workersim skill (symlink into agent skill dirs).
#
# Usage:
#   ./scripts/install.sh                # Symlink skill into detected agent dirs (~/.claude, ~/.codex, ~/.gemini, ~/.agents)
#   ./scripts/install.sh --target DIR   # Symlink skill into an explicit skills directory
#
# The skill links to this checkout; `git pull` here updates it in every agent.

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SKILL_NAME="$(basename "${SKILL_DIR}")"

CUSTOM_TARGETS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target)
      if [[ $# -lt 2 ]]; then
        echo "Error: --target requires a directory path" >&2
        exit 1
      fi
      CUSTOM_TARGETS+=("$2")
      shift 2
      ;;
    -h|--help)
      sed -n '2,8p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

if ! command -v python3 >/dev/null 2>&1; then
  echo "[error] python3 is required (3.8+)." >&2
  exit 1
fi
echo "[ok] python3: $(python3 --version 2>&1)"

link_skill() {
  local target_root="$1"
  local dest="${target_root}/${SKILL_NAME}"
  mkdir -p "${target_root}"
  if [[ -L "${dest}" ]]; then
    local current
    current="$(readlink "${dest}")"
    if [[ "${current}" == "${SKILL_DIR}" ]]; then
      echo "[ok] Skill already linked: ${dest} -> ${SKILL_DIR}"
      return 0
    fi
    ln -sfn "${SKILL_DIR}" "${dest}"
    echo "[updated] Skill symlink updated: ${dest} -> ${SKILL_DIR}"
  elif [[ -e "${dest}" ]]; then
    echo "[skip] ${dest} already exists and is not a symlink; leaving untouched."
  else
    ln -s "${SKILL_DIR}" "${dest}"
    echo "[ok] Skill linked: ${dest} -> ${SKILL_DIR}"
  fi
}

if [[ "${#CUSTOM_TARGETS[@]}" -gt 0 ]]; then
  for dir in "${CUSTOM_TARGETS[@]}"; do
    link_skill "${dir}"
  done
else
  linked=0
  if [[ -d "${HOME}/.gemini" ]]; then
    link_skill "${HOME}/.gemini/config/skills"
    linked=1
  fi
  if [[ -d "${HOME}/.claude" ]]; then
    link_skill "${HOME}/.claude/skills"
    linked=1
  fi
  if [[ -d "${HOME}/.codex" ]]; then
    link_skill "${HOME}/.codex/skills"
    linked=1
  fi
  if [[ -d "${HOME}/.agents" ]]; then
    link_skill "${HOME}/.agents/skills"
    linked=1
  fi
  if [[ "${linked}" -eq 0 ]]; then
    link_skill "${HOME}/.agents/skills"
  fi
fi

echo ""
echo "[verify] python3 ${SKILL_DIR}/scripts/workersim_helper.py versions"
echo "[note]   WorkerSim itself runs on a Linux amd64 Docker host; check one with the helper's doctor command."
