#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ID="anansi.foundryctl"
TARGET_DIR="${HOME}/.config/omarchy/plugins/${PLUGIN_ID}"

if [[ -L "${TARGET_DIR}" ]]; then
  echo "Refusing symlink at ${TARGET_DIR}; removing symlink before clean copy." >&2
  rm -f "${TARGET_DIR}"
fi

mkdir -p "${HOME}/.config/omarchy/plugins"

STAGE_DIR="$(mktemp -d "${HOME}/.config/omarchy/plugins/.${PLUGIN_ID}.stage.XXXXXX")"
chmod 755 "${STAGE_DIR}"
cleanup() {
  if [[ -n "${STAGE_DIR:-}" && -d "${STAGE_DIR}" ]]; then
    rm -rf "${STAGE_DIR}"
  fi
}
trap cleanup EXIT

mkdir -p "${STAGE_DIR}/i18n"

# Copy ONLY plugin runtime files — dereferencing symlinks if any, never tests or install scripts.
cp -L "${SCRIPT_DIR}/manifest.json" "${STAGE_DIR}/manifest.json"
cp -L "${SCRIPT_DIR}/PlainText.qml" "${STAGE_DIR}/PlainText.qml"
cp -L "${SCRIPT_DIR}/Sanitize.js" "${STAGE_DIR}/Sanitize.js"
cp -L "${SCRIPT_DIR}/BarWidget.qml" "${STAGE_DIR}/BarWidget.qml"
cp -L "${SCRIPT_DIR}/i18n/en.json" "${STAGE_DIR}/i18n/en.json"
cp -L "${SCRIPT_DIR}/i18n/pt-BR.json" "${STAGE_DIR}/i18n/pt-BR.json"
cp -L "${SCRIPT_DIR}/i18n/da.json" "${STAGE_DIR}/i18n/da.json"

# Validate staged plugin before replacing live directory.
omarchy plugin validate "${STAGE_DIR}"

rm -rf "${TARGET_DIR}"
mv "${STAGE_DIR}" "${TARGET_DIR}"
STAGE_DIR=""

omarchy plugin validate "${TARGET_DIR}"
echo "Installed and validated ${PLUGIN_ID} at ${TARGET_DIR}"
