# Unified Hub — Multi-Provider AI Gateway & Thin Client

A lightweight, resellable **centralized AI API gateway ("Brain")** with a **thin CLI client ("Body")**.
Keep all upstream LLM API keys, smart character-aware routing, billing quotas, and usage metering safely on your server while clients connect through **one single API endpoint and one API key**.

## Architecture

```text
+-----------------------------------+          +---------------------------------------------+
|  Client ("Body") — Termux/Desktop |          |  Unified Hub ("Brain") — VPS / Server       |
|                                   |  1 API   |                                             |
|  unified-thin launcher            +--------->+  FastAPI Gateway (:8090 / /hub/)            |
|  + Local Tools / MCP Servers      |  1 Key   |   ├─ Multi-tenant API key auth (SHA-256)    |
|    (files, shell, browser, email) |<---------+   ├─ Per-key daily request & char quotas    |
|                                   |  SSE/JSON|   ├─ SQLite usage metering & /admin/usage   |
|  Zero upstream LLM keys on device |          |   ├─ Character-aware smart router           |
+-----------------------------------+          |   ├─ Key rotation & automatic cooldowns     |
                                               |   └─ OpenAI (/v1) + Gemini (/v1beta) APIs   |
                                               +------+-----------+-----------+--------------+
                                                      |           |           |
                                                   Gemini       Agnes    OpenRouter / Groq
```

## Key Features (Ready to Sell)

- **Single API Surface:**
  - **OpenAI-compatible:** `GET /v1/models`, `POST /v1/chat/completions` (JSON & SSE streaming)
  - **Gemini-compatible:** `GET /v1beta/models`, `POST /v1beta/models/{model}:{action}` (`generateContent`, `streamGenerateContent`, `countTokens`)
  - **Interactive API Docs:** `/docs` (auto-generated OpenAPI/Swagger UI)
- **Multi-Tenant Auth & Quotas:** Hashed API keys (`sk-uni-...`) in SQLite with plan names, daily request limits, daily character limits, and instant revocation.
- **Usage Metering:** Per-key and per-provider request count, input/output character totals, and average latency at `GET /admin/usage`.
- **Character-Aware Smart Routing:** Automatically sends full prompts to providers whose `max_chars` fits without trimming, rotating across multiple API keys with automatic cooldowns on `429`/`401`/`403`/`504`.
- **Built-in Efficiency & Guardrails:** Greeting fast-path, zero-latency internal CLI router/summary short-circuits, duplicate tool guard, search-loop cap, and destructive shell command checks.
- **White-Label Ready:** Zero hardcoded secrets or branding. Customize `HUB_AGENT_IDENTITY` and `providers.json` per deployment.

## Project Structure

```text
unified-hub/
├── hub/
│   ├── app.py                  # FastAPI gateway
│   ├── auth.py                 # SQLite multi-tenant API keys & quotas
│   ├── config.py               # .env & providers.json loader
│   ├── manage_keys.py          # Admin CLI (create/list/revoke/usage)
│   ├── prompt_engine.py        # Prompt builder, tool parser, guards
│   ├── providers.py            # Gemini, OpenAI-compat, and custom HTTP adapters
│   ├── router.py               # Character-aware router & key rotation
│   ├── .env.example            # Template config (zero secrets)
│   └── providers.example.json  # Provider priority & char-limit template
├── client/
│   ├── unified-thin            # Thin CLI launcher ("Body")
│   ├── install.sh              # One-command buyer installer
│   └── config.env.example      # Client endpoint + tenant key template
├── deploy/
│   ├── unified-hub.service     # systemd unit (MemoryMax=256M)
│   └── nginx-unified-hub.conf  # Reverse proxy location (/hub/)
└── tests/
    └── test_hub.py             # Self-contained smoke tests
```

## Quick Start (Server / Brain)

```bash
cd /opt/unified-hub
pip install -r hub/requirements.txt
cp hub/.env.example hub/.env
cp hub/providers.example.json hub/providers.json
chmod 600 hub/.env
# Edit hub/.env with HUB_ADMIN_KEY and your upstream provider keys

# Start server
python3 -m uvicorn hub.app:app --host 127.0.0.1 --port 8090
```

Create a customer API key:

```bash
python3 hub/manage_keys.py create --name "Customer A" --plan pro --daily-requests 500 --daily-chars 2000000
python3 hub/manage_keys.py list
python3 hub/manage_keys.py usage
```

## Quick Start (Client / Body)

```bash
bash client/install.sh
# Edit ~/.config/unified-hub/config.env with UNIFIED_HUB_URL and UNIFIED_HUB_KEY
unified-thin
```

## Monetization Tips

1. Deploy one instance on a small VPS (1 GB RAM is plenty — runs cleanly under `256M` systemd cap).
2. Put HTTPS in front (Nginx + Let's Encrypt or Cloudflare Tunnel).
3. Issue one `sk-uni-...` key per customer with plan limits (`--daily-requests`, `--daily-chars`).
4. Never ship `hub/.env`, `hub/providers.json`, or `hub/data/` when packaging/selling the source code.

## Running Tests

```bash
python3 tests/test_hub.py
```
