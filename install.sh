#!/usr/bin/env zsh
set -euo pipefail

REPO_DIR="${0:A:h}"

if command -v uv >/dev/null 2>&1; then
  echo "[ios-pilot] Installing via uv tool..."
  uv tool install --force --editable "$REPO_DIR"
elif command -v pipx >/dev/null 2>&1; then
  echo "[ios-pilot] Installing via pipx..."
  pipx install --force --editable "$REPO_DIR"
else
  echo "[ios-pilot] Neither uv nor pipx found. Installing with python3 -m pip --user..."
  python3 -m pip install --user -e "$REPO_DIR"
fi

echo "[ios-pilot] Running init & doctor..."
if command -v ios-pilot >/dev/null 2>&1; then
  ios-pilot init
  ios-pilot doctor || true
else
  "$HOME/.local/bin/ios-pilot" init
  "$HOME/.local/bin/ios-pilot" doctor || true
fi
