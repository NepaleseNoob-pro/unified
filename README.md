# Unified CLI & Unified Hub

Custom autonomous terminal AI agent (**CLI "Body" + Local MCP Tools**) powered by a centralized **multi-brain server gateway (`unified-hub` v2 / `unified-v8-native`)**.

**Author:** Rupesh Kumar Mahato (`+9779809642422`)  
**Repository:** https://github.com/NepaleseNoob-pro/unified

## Architecture

```text
+-----------------------------------+          +----------------------------------------------+
|  Client ("Body") — Termux/Linux   |  1 API   |  Unified Hub ("Brain") — Your VPS / Server   |
|                                   +--------->+  FastAPI Gateway (v2.0.0, unified-v8-native) |
|  bin/unified-thin                 |  1 Key   |   ├─ Native multi-brain tool calling         |
|  + bundle/ (modified CLI UI)      |<---------+   ├─ Gemini 4/3/2.5, Agnes 2.5, Groq tiers   |
|  + mcp-servers/ (shell, files,    |  SSE/JSON|   ├─ Smart key rotation & 403/429 cooldowns  |
|    browser, email, omni, tasks)   |          |   ├─ Multi-tenant auth, quotas & metering    |
|  + hooks/, policies/, skills/     |          |   └─ /v1 (OpenAI) + /v1beta (Gemini) APIs    |
+-----------------------------------+          +----------------------------------------------+
```

## Directory Layout

- `bundle/` — Full modified CLI bundle (based on Node.js Ink terminal UI, customized for Unified Agent)
- `scripts/` — CLI build/utility scripts
- `bin/unified-thin` — Thin client launcher connecting directly to your server's single API
- `engine/` — Local `unified-v8-native` engine (`gemini_dispatch_proxy.py`, `native_engine.py`, `planner_chain.py`)
- `server/` — `unified-hub` v2 FastAPI server gateway + deploy configs (`systemd`, `nginx`, `apache`)
- `mcp-servers/` — Custom MCP tool servers (`omni`, `browser`, `email`, `task_manager`)
- `hooks/` — Session memory hook (`memory_hook.py`)
- `policies/` — Execution & safety policy rules (`user-rules.toml`)
- `skills/` — Custom agent skills
- `config/` — Loader script (`unified_loader.sh`), `UNIFIED.md`, and sanitized `settings.example.json`

## Setup

### 1. Client (Termux / Linux)
```bash
npm install
# Optional: symlink Termux ripgrep if needed
ln -sf "$(which rg)" bundle/rg-android-arm64

cp config/settings.example.json ~/.gemini/settings.json
# Fill in your own MCP keys/credentials in ~/.gemini/settings.json

mkdir -p ~/.config/unified-hub
cp server/client/config.env.example ~/.config/unified-hub/config.env
# Set UNIFIED_HUB_URL=https://your-server/chatapi and UNIFIED_HUB_KEY=sk-uni-...

cp bin/unified-thin "$PREFIX/bin/unified-thin"
chmod +x "$PREFIX/bin/unified-thin"
```

### 2. Server (`server/`)
```bash
cd server
pip install -r hub/requirements.txt
cp hub/.env.example hub/.env
cp hub/providers.example.json hub/providers.json
# Configure HUB_ADMIN_KEY and upstream provider API keys in hub/.env
python3 -m uvicorn hub.app:app --host 127.0.0.1 --port 8090
```

## License

See [LICENSE](./LICENSE). Includes custom modifications and original architecture by Rupesh Kumar Mahato.
