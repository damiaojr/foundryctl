#!/usr/bin/env bash
set -euo pipefail

PLUGIN_ID="anansi.foundryctl"
TARGET_DIR="${HOME}/.config/omarchy/plugins/${PLUGIN_ID}"

if command -v omarchy >/dev/null 2>&1; then
  omarchy plugin disable "${PLUGIN_ID}" >/dev/null 2>&1 || true
fi

if [[ -e "${TARGET_DIR}" || -L "${TARGET_DIR}" ]]; then
  rm -rf "${TARGET_DIR}"
  echo "Removed ${TARGET_DIR}"
else
  echo "${PLUGIN_ID} is not installed at ${TARGET_DIR}"
fi

if command -v omarchy-shell >/dev/null 2>&1; then
  omarchy-shell shell rescanPlugins >/dev/null 2>&1 || true
fi
