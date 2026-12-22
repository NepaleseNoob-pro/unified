#!/usr/bin/env bash
# One-command installer for Unified Hub Thin Client (Termux / Linux / macOS)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_BIN="${PREFIX:-$HOME/.local}/bin/unified-thin"
CONFIG_DIR="$HOME/.config/unified-hub"
CONFIG_FILE="$CONFIG_DIR/config.env"

mkdir -p "$(dirname "$TARGET_BIN")" "$CONFIG_DIR"
cp "$SCRIPT_DIR/unified-thin" "$TARGET_BIN"
chmod 755 "$TARGET_BIN"

if [ ! -f "$CONFIG_FILE" ]; then
  cp "$SCRIPT_DIR/config.env.example" "$CONFIG_FILE"
  chmod 600 "$CONFIG_FILE"
  echo "Created config template at: $CONFIG_FILE"
  echo "Edit UNIFIED_HUB_URL and UNIFIED_HUB_KEY before running: unified-thin"
else
  echo "Kept existing config at: $CONFIG_FILE"
fi

echo "Installed: $TARGET_BIN"
echo "Test hub connectivity with: source $CONFIG_FILE && curl -s \"\$UNIFIED_HUB_URL/health\""
