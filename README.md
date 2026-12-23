# Unified CLI & Unified Hub

Custom autonomous terminal AI agent (**CLI "Body" + Local MCP Tools**) powered by **one single central server (`https://rupeshkumarmahato.com.np/chatapi`)** running **`unified-hub` v2 (`unified-v8-native`)**.

**Author:** Rupesh Kumar Mahato (`+9779809642422`)  
**Repository:** https://github.com/NepaleseNoob-pro/unified

---

## Architecture

```text
+-----------------------------------+          +----------------------------------------------+
|  Client ("Body") — Termux/Linux   |  1 API   |  Unified Hub ("Brain") — Single Central VPS  |
|                                   +--------->+  https://rupeshkumarmahato.com.np/chatapi    |
|  bin/unified-thin                 |  1 Key   |   ├─ Secure Auth (scrypt + hashed sessions)  |
|  + bundle/ (modified CLI UI)      |<---------+   ├─ Prepaid token billing (1M free tier)    |
|  + mcp-servers/ (shell, files,    |  SSE/JSON|   ├─ Native multi-brain tool calling (v8)    |
|    browser, email, omni, tasks)   |          |   ├─ Global contributed key pool (+500K/day) |
|  + hooks/, policies/, skills/     |          |   └─ Rate limits, lockout & SQLite metering  |
+-----------------------------------+          +----------------------------------------------+
```

All AI inference, authentication, quota enforcement, and billing happen **strictly server-side** — no upstream LLM keys or bypassable checks live on client devices.

---

## 1. Installation Steps (Termux / Linux)

### One-Line Install (Fastest)
```bash
curl -fsSL https://raw.githubusercontent.com/NepaleseNoob-pro/unified/main/install.sh | bash
```

### Quick Install via npm
```bash
npm install -g @rupeshmahato/unified
```

### Or Install from GitHub Source
```bash
# 1. Clone repo & install Node dependencies
git clone https://github.com/NepaleseNoob-pro/unified.git
cd unified
npm install

# Optional (Termux): link ripgrep for fast file search
ln -sf "$(which rg)" bundle/rg-android-arm64

# 2. Configure Unified CLI settings & MCP servers
mkdir -p ~/.gemini
cp config/settings.example.json ~/.gemini/settings.json
cp config/unified_loader.sh ~/.gemini/unified_loader.sh
chmod +x ~/.gemini/unified_loader.sh
# Edit ~/.gemini/settings.json with your own MCP credentials if needed

# 3. Install thin client launcher
cp bin/unified-thin "$PREFIX/bin/unified-thin"
chmod +x "$PREFIX/bin/unified-thin"

# 4. Create Unified Hub client config (after registering/logging in below)
mkdir -p ~/.config/unified-hub
cat > ~/.config/unified-hub/config.env <<'EOF'
UNIFIED_HUB_URL=https://rupeshkumarmahato.com.np/chatapi
UNIFIED_HUB_KEY=sk-uni-YOUR_PERSONAL_KEY
UNIFIED_CLI_BIN=unified
EOF
chmod 600 ~/.config/unified-hub/config.env

# 5. Start Unified CLI
unified-thin
```

---

## 2. Secure Login & Registration

Security guarantees (server-enforced — cannot be bypassed from client):
- Passwords hashed with **`scrypt`** (`n=16384, r=8, p=1`, random 16-byte salt) + constant-time comparison (`hmac.compare_digest`)
- Session tokens are **SHA-256 hashed** in SQLite (`user_sessions`, 30-day expiry)
- **Sliding-window rate limiting** per IP on `/auth/register`, `/auth/login`, and `/auth/contribute-key`
- **Brute-force account lockout** after 5 consecutive failed logins (5-minute lock)
- **Gmail canonicalization** (dots & `+tag` stripped so `a.b+1@gmail.com` equals `ab@gmail.com`)
- All quotas and token deductions execute **only on the server**

### Register (includes 1,000,000 FREE tokens automatically)
```bash
curl -sS -X POST "https://rupeshkumarmahato.com.np/chatapi/auth/register" \
  -H "Content-Type: application/json" \
  -d '{"name":"Your Name","email":"you@gmail.com","password":"StrongPassword123"}'
```
Save the returned `api_key` (`sk-uni-...`), `key_id`, and `session_token`!

### Login
```bash
curl -sS -X POST "https://rupeshkumarmahato.com.np/chatapi/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"email":"you@gmail.com","password":"StrongPassword123"}'
```

### Check Account, Token Balance & Contributed Keys
```bash
# With session token:
curl -sS "https://rupeshkumarmahato.com.np/chatapi/auth/me" \
  -H "Authorization: Bearer YOUR_SESSION_TOKEN"

# Or check token balance with your sk-uni-... key:
curl -sS "https://rupeshkumarmahato.com.np/chatapi/v1/balance" \
  -H "x-api-key: sk-uni-YOUR_PERSONAL_KEY"
```

---

## 3. Pricing & Payment (Manual WhatsApp Approval)

| Tier | Limit / Rate |
|------|--------------|
| **Free Tier** | **1,000,000 (1M) tokens FREE every week** (auto-refreshes weekly) |
| **Paid Top-up** | **100 NPR = 5,000,000 (5M) tokens** |
| **Exhausted** | Server automatically blocks with `HTTP 402 Payment Required` |

### How to Pay & Activate Tokens
1. Send payment (e.g., **100 NPR** for 5M tokens, **200 NPR** for 10M tokens, etc.).
2. **Mandatory Verification:** Send the **payment screenshot on WhatsApp to `+9779809642422`** along with:
   - Your registered **email**
   - Your **`key_id`** (e.g., `k_123456abcdef`)
3. After manual verification, your tokens are credited immediately on the server:
   ```bash
   # Admin command (server1):
   python3 /opt/unified-hub/hub/manage_keys.py topup <key_id> --npr 100 --note "WhatsApp screenshot verified"
   ```

---

## 4. Earn +500K Tokens/Day by Contributing API Keys (Gemini & OpenRouter)

Logged-in users can contribute **multiple valid API keys** for **`gemini`** or **`openrouter`** to help power the global pool (available to all users, including admin) and earn **`+500,000` (500K) bonus tokens EVERY DAY per unique verified key!**

### Anti-Abuse Validation Flow (Server-Side)
1. **Duplicate Key Check:** Rejects if the exact key already exists in the global DB or server `.env`.
2. **Duplicate Email Check:** Normalizes `source_email` (for Gmail, strips `.` and `+alias`). Rejects if the **same Gmail/account email** already contributed a key for that provider. *(Note: neither Google nor OpenRouter exposes a key's owner email via API, so enforcement combines key-hash uniqueness, normalized email uniqueness per provider, and live generation testing.)*
3. **Live Test Call:**
   - **Gemini:** Sends a real prompt to **`gemini-3.7-flash`** (fallback `gemini-2.5-flash` if 404) and requires HTTP 200 with a real reply.
   - **OpenRouter:** Sends a real prompt to **`openrouter/free`** and requires HTTP 200 with a real reply.
4. **Global Save + Daily Bonus:** Valid keys are stored server-side, loaded globally into `unified-v8-native`, and unlock **`+500K tokens/day`** automatically for the contributor!

### Contribute a Key
```bash
# Gemini key (+500K tokens/day)
curl -sS -X POST "https://rupeshkumarmahato.com.np/chatapi/auth/contribute-key" \
  -H "Authorization: Bearer YOUR_SESSION_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "gemini",
    "source_email": "anothergmail@gmail.com",
    "api_key": "AIza..."
  }'

# OpenRouter key (+500K tokens/day)
curl -sS -X POST "https://rupeshkumarmahato.com.np/chatapi/auth/contribute-key" \
  -H "Authorization: Bearer YOUR_SESSION_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "openrouter",
    "source_email": "youropenrouter@gmail.com",
    "api_key": "sk-or-..."
  }'
```

Adding a second valid key from a **different** Gmail/account email stacks another **`+500K tokens/day`** (2 keys = **1M/day**, 3 keys = **1.5M/day**, etc.).

---

## License

See [LICENSE](./LICENSE). Custom modifications, server architecture, auth/billing, and Unified Agent by **Rupesh Kumar Mahato (`+9779809642422`)**.
