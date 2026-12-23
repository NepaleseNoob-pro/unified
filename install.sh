#!/usr/bin/env bash
# Unified CLI — One-Line Installer (Termux / Linux)
# Usage: curl -fsSL https://raw.githubusercontent.com/NepaleseNoob-pro/unified/main/install.sh | bash

set -euo pipefail

PKG="@rupeshmahato/unified"
HUB_URL="https://rupeshkumarmahato.com.np/chatapi"
GEMINI_DIR="$HOME/.gemini"
HUB_CFG_DIR="$HOME/.config/unified-hub"
HUB_CFG="$HUB_CFG_DIR/config.env"

echo "◆ Installing Unified CLI ($PKG)..."

if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
  echo "Error: Node.js and npm are required." >&2
  echo "  Termux: pkg install nodejs-lts" >&2
  echo "  Ubuntu: sudo apt install nodejs npm" >&2
  exit 1
fi

npm install -g "$PKG"

# Locate globally installed package path
GLOBAL_ROOT="$(npm root -g)/$PKG"
mkdir -p "$GEMINI_DIR" "$HUB_CFG_DIR"

# Install loader script (overwrite safely)
if [ -f "$GLOBAL_ROOT/config/unified_loader.sh" ]; then
  cp "$GLOBAL_ROOT/config/unified_loader.sh" "$GEMINI_DIR/unified_loader.sh"
  chmod +x "$GEMINI_DIR/unified_loader.sh"
fi

# Install default rules only if missing (preserve user customizations)
if [ ! -f "$GEMINI_DIR/GEMINI.md" ] && [ -f "$GLOBAL_ROOT/config/UNIFIED.md" ]; then
  cp "$GLOBAL_ROOT/config/UNIFIED.md" "$GEMINI_DIR/GEMINI.md"
fi

# Install example settings only if missing (preserve user credentials)
if [ ! -f "$GEMINI_DIR/settings.json" ] && [ -f "$GLOBAL_ROOT/config/settings.example.json" ]; then
  cp "$GLOBAL_ROOT/config/settings.example.json" "$GEMINI_DIR/settings.json"
fi

# Symlink Termux ripgrep for fast local search if available
if command -v rg >/dev/null 2>&1 && [ -d "$GLOBAL_ROOT/bundle" ]; then
  ln -sf "$(command -v rg)" "$GLOBAL_ROOT/bundle/rg-android-arm64" 2>/dev/null || true
fi

# Create Unified Hub client config template if missing
if [ ! -f "$HUB_CFG" ]; then
  cat > "$HUB_CFG" <<EOF
UNIFIED_HUB_URL=$HUB_URL
UNIFIED_HUB_KEY=sk-uni-REPLACE_WITH_YOUR_KEY
UNIFIED_CLI_BIN=unified
EOF
  chmod 600 "$HUB_CFG"
fi

cat <<EOF

✓ Unified CLI installed successfully!

Next steps:
  1. Register (1M FREE tokens every week):
     curl -sS -X POST "$HUB_URL/auth/register" \\
       -H "Content-Type: application/json" \\
       -d '{"name":"Your Name","email":"you@gmail.com","password":"StrongPassword123"}'

  2. Save your returned api_key (sk-uni-...) in:
     $HUB_CFG

  3. Launch Unified CLI:
     unified-thin

Pricing: 1M tokens FREE weekly | 100 NPR = 5M tokens (WhatsApp approval: +9779809642422)
Contribute a unique Gemini or OpenRouter key to earn +500K tokens/day!
EOF
