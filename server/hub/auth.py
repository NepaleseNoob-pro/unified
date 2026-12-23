"""Multi-tenant SQLite API key store (hashed keys, quotas, revoke, constant-time checks)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any


DEFAULT_FREE_TOKENS = 1_000_000       # 1M tokens free per new customer key
NPR_PER_5M_TOKENS = 100               # 100 NPR = 5M tokens (20 NPR / 1M tokens)
TOKENS_PER_NPR = 5_000_000 // 100     # 50,000 tokens per 1 NPR
BONUS_TOKENS_PER_KEY_DAY = 500_000    # +500K tokens/day per unique verified contributed key
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def normalize_email(email: str) -> str:
    """Canonicalize email to prevent Gmail dot/+tag duplicate abuse."""
    s = (email or "").strip().lower()
    if "@" not in s:
        return s
    local, domain = s.split("@", 1)
    if domain in ("gmail.com", "googlemail.com"):
        domain = "gmail.com"
        local = local.split("+", 1)[0].replace(".", "")
    else:
        local = local.split("+", 1)[0]
    return f"{local}@{domain}"


def hash_password(password: str, salt_hex: str | None = None) -> str:
    """Hash password using stdlib scrypt (memory-hard, zero extra dependencies)."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or not stored_hash.startswith("scrypt$"):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3:
        return False
    _, salt_hex, expected_hex = parts
    try:
        candidate = hash_password(password, salt_hex=salt_hex)
    except Exception:
        return False
    return hmac.compare_digest(candidate, stored_hash)


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_week() -> str:
    """ISO UTC week identifier like '2026-W52' for weekly free tier refresh."""
    return datetime.now(timezone.utc).strftime("%G-W%V")


class KeyStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS api_keys (
                    key_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    plan TEXT NOT NULL DEFAULT 'free',
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    daily_request_limit INTEGER NOT NULL DEFAULT 0,
                    daily_char_limit INTEGER NOT NULL DEFAULT 0,
                    free_tokens INTEGER NOT NULL DEFAULT 1000000,
                    paid_tokens INTEGER NOT NULL DEFAULT 0,
                    tokens_used INTEGER NOT NULL DEFAULT 0,
                    total_npr_paid REAL NOT NULL DEFAULT 0.0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    last_used_at REAL
                )
                """
            )
            # Safe idempotent migration for existing SQLite databases
            existing_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(api_keys)").fetchall()
            }
            for col_sql in (
                "ALTER TABLE api_keys ADD COLUMN free_tokens INTEGER NOT NULL DEFAULT 1000000",
                "ALTER TABLE api_keys ADD COLUMN paid_tokens INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE api_keys ADD COLUMN tokens_used INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE api_keys ADD COLUMN total_npr_paid REAL NOT NULL DEFAULT 0.0",
                "ALTER TABLE api_keys ADD COLUMN weekly_free_week TEXT NOT NULL DEFAULT ''",
            ):
                col_name = col_sql.split("ADD COLUMN ")[1].split()[0]
                if col_name not in existing_cols:
                    conn.execute(col_sql)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key_id TEXT,
                    day TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    provider TEXT,
                    model TEXT,
                    in_chars INTEGER NOT NULL DEFAULT 0,
                    out_chars INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    status_code INTEGER NOT NULL DEFAULT 200,
                    created_at REAL NOT NULL
                )
                """
            )
            ucols = {
                r["name"] for r in conn.execute("PRAGMA table_info(usage_logs)").fetchall()
            }
            if "total_tokens" not in ucols:
                conn.execute("ALTER TABLE usage_logs ADD COLUMN total_tokens INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS topups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key_id TEXT NOT NULL,
                    amount_npr REAL NOT NULL,
                    tokens_added INTEGER NOT NULL,
                    note TEXT DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    raw_email TEXT NOT NULL,
                    name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    key_id TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    failed_logins INTEGER NOT NULL DEFAULT 0,
                    locked_until REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL,
                    last_login_at REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contributed_keys (
                    contrib_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    source_email TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    api_key TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    verified_model TEXT NOT NULL DEFAULT '',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    UNIQUE(provider, source_email)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_contrib_provider ON contributed_keys (provider, is_active)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_bonus_claims (
                    key_id TEXT NOT NULL,
                    day TEXT NOT NULL,
                    bonus_tokens INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (key_id, day)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_day_key ON usage_logs (day, key_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_logs (created_at)")
            conn.commit()

    def create_key(
        self,
        name: str,
        plan: str = "free",
        daily_request_limit: int = 0,
        daily_char_limit: int = 0,
        free_tokens: int = DEFAULT_FREE_TOKENS,
        paid_tokens: int = 0,
        raw_key: str | None = None,
    ) -> dict[str, Any]:
        key_id = "k_" + secrets.token_hex(6)
        secret = raw_key.strip() if raw_key else ("sk-uni-" + secrets.token_urlsafe(24))
        key_prefix = secret[:12] + "..."
        key_hash = _hash_key(secret)
        now = time.time()
        ft = max(0, int(free_tokens))
        pt = max(0, int(paid_tokens))
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_keys (
                    key_id, name, plan, key_prefix, key_hash,
                    daily_request_limit, daily_char_limit,
                    free_tokens, paid_tokens, tokens_used, total_npr_paid,
                    is_active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0.0, 1, ?)
                """,
                (
                    key_id,
                    name.strip() or "Unnamed Client",
                    plan.strip() or "free",
                    key_prefix,
                    key_hash,
                    max(0, int(daily_request_limit)),
                    max(0, int(daily_char_limit)),
                    ft,
                    pt,
                    now,
                ),
            )
            conn.commit()
        return {
            "key_id": key_id,
            "name": name.strip() or "Unnamed Client",
            "plan": plan.strip() or "free",
            "api_key": secret,
            "key_prefix": key_prefix,
            "daily_request_limit": max(0, int(daily_request_limit)),
            "daily_char_limit": max(0, int(daily_char_limit)),
            "free_tokens": ft,
            "paid_tokens": pt,
            "tokens_used": 0,
            "tokens_remaining": ft + pt,
            "total_npr_paid": 0.0,
            "is_active": True,
            "created_at": now,
        }

    def list_keys(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT key_id, name, plan, key_prefix, daily_request_limit,
                       daily_char_limit, free_tokens, paid_tokens, tokens_used,
                       total_npr_paid, is_active, created_at, last_used_at
                FROM api_keys
                ORDER BY created_at DESC
                """
            ).fetchall()
        return [
            {
                "key_id": r["key_id"],
                "name": r["name"],
                "plan": r["plan"],
                "key_prefix": r["key_prefix"],
                "daily_request_limit": r["daily_request_limit"],
                "daily_char_limit": r["daily_char_limit"],
                "free_tokens": int(r["free_tokens"] or 0),
                "paid_tokens": int(r["paid_tokens"] or 0),
                "tokens_used": int(r["tokens_used"] or 0),
                "tokens_remaining": max(
                    0,
                    int(r["free_tokens"] or 0) + int(r["paid_tokens"] or 0) - int(r["tokens_used"] or 0),
                ),
                "total_npr_paid": float(r["total_npr_paid"] or 0.0),
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
                "last_used_at": r["last_used_at"],
            }
            for r in rows
        ]

    def topup_tokens(
        self,
        key_id: str,
        amount_npr: float = 0.0,
        tokens: int = 0,
        note: str = "",
    ) -> dict[str, Any] | None:
        """Credit tokens to a tenant key. If amount_npr is given without tokens, uses 100 NPR = 5M tokens."""
        add_tokens = int(tokens) if int(tokens) > 0 else int(round(max(0.0, float(amount_npr)) * TOKENS_PER_NPR))
        if add_tokens <= 0:
            return None
        npr = max(0.0, float(amount_npr))
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT key_id FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE api_keys
                SET paid_tokens = paid_tokens + ?,
                    total_npr_paid = total_npr_paid + ?,
                    plan = CASE WHEN plan = 'free' THEN 'paid' ELSE plan END
                WHERE key_id = ?
                """,
                (add_tokens, npr, key_id),
            )
            conn.execute(
                "INSERT INTO topups (key_id, amount_npr, tokens_added, note, created_at) VALUES (?, ?, ?, ?, ?)",
                (key_id, npr, add_tokens, note.strip(), now),
            )
            updated = conn.execute(
                """
                SELECT key_id, name, plan, free_tokens, paid_tokens, tokens_used, total_npr_paid
                FROM api_keys WHERE key_id = ?
                """,
                (key_id,),
            ).fetchone()
            conn.commit()
        ft = int(updated["free_tokens"] or 0)
        pt = int(updated["paid_tokens"] or 0)
        tu = int(updated["tokens_used"] or 0)
        return {
            "key_id": updated["key_id"],
            "name": updated["name"],
            "plan": updated["plan"],
            "added_tokens": add_tokens,
            "amount_npr": npr,
            "free_tokens": ft,
            "paid_tokens": pt,
            "tokens_used": tu,
            "tokens_remaining": max(0, ft + pt - tu),
            "total_npr_paid": float(updated["total_npr_paid"] or 0.0),
        }

    def get_balance(self, key_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            r = conn.execute(
                """
                SELECT key_id, name, plan, free_tokens, paid_tokens, tokens_used, total_npr_paid, is_active
                FROM api_keys WHERE key_id = ?
                """,
                (key_id,),
            ).fetchone()
        if not r:
            return None
        ft = int(r["free_tokens"] or 0)
        pt = int(r["paid_tokens"] or 0)
        tu = int(r["tokens_used"] or 0)
        daily_bonus = self._get_daily_bonus_tokens(key_id)
        return {
            "key_id": r["key_id"],
            "name": r["name"],
            "plan": r["plan"],
            "free_tokens": ft,
            "paid_tokens": pt,
            "daily_bonus_tokens": daily_bonus,
            "tokens_used": tu,
            "tokens_remaining": max(0, ft + pt - tu),
            "total_npr_paid": float(r["total_npr_paid"] or 0.0),
            "pricing": {
                "free_tier_tokens": DEFAULT_FREE_TOKENS,
                "free_tier_reset": "weekly (ISO UTC week)",
                "npr_per_5m_tokens": NPR_PER_5M_TOKENS,
                "contribute_bonus_per_key_day": BONUS_TOKENS_PER_KEY_DAY,
            },
            "is_active": bool(r["is_active"]),
        }

    def _apply_weekly_free_reset_if_due(self, conn: sqlite3.Connection, key_id: str, week_key: str) -> None:
        """Refresh free tier to 1,000,000 tokens once every ISO UTC week (no hoarding above 1M)."""
        row = conn.execute(
            "SELECT free_tokens, paid_tokens, tokens_used, weekly_free_week FROM api_keys WHERE key_id = ?",
            (key_id,),
        ).fetchone()
        if not row:
            return
        if str(row["weekly_free_week"] or "") == week_key:
            return
        ft = int(row["free_tokens"] or 0)
        tu = int(row["tokens_used"] or 0)
        # Ensure at least DEFAULT_FREE_TOKENS of free headroom for the new week without touching paid_tokens
        needed_ft = max(ft, tu + DEFAULT_FREE_TOKENS)
        conn.execute(
            "UPDATE api_keys SET free_tokens = ?, weekly_free_week = ? WHERE key_id = ?",
            (needed_ft, week_key, key_id),
        )

    def _get_daily_bonus_tokens(self, key_id: str) -> int:
        with self._lock, self._connect() as conn:
            u = conn.execute("SELECT user_id FROM users WHERE key_id = ?", (key_id,)).fetchone()
            if not u:
                return 0
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM contributed_keys WHERE user_id = ? AND is_active = 1",
                (u["user_id"],),
            ).fetchone()
            return int(cnt["c"] or 0) * BONUS_TOKENS_PER_KEY_DAY

    def _apply_daily_bonus_if_due(self, conn: sqlite3.Connection, key_id: str, today: str) -> int:
        """Credit +500K/day per active contributed key once per UTC day."""
        u = conn.execute("SELECT user_id FROM users WHERE key_id = ?", (key_id,)).fetchone()
        if not u:
            return 0
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM contributed_keys WHERE user_id = ? AND is_active = 1",
            (u["user_id"],),
        ).fetchone()
        due = int(cnt["c"] or 0) * BONUS_TOKENS_PER_KEY_DAY
        if due <= 0:
            return 0
        existing = conn.execute(
            "SELECT bonus_tokens FROM daily_bonus_claims WHERE key_id = ? AND day = ?",
            (key_id, today),
        ).fetchone()
        already = int(existing["bonus_tokens"] or 0) if existing else 0
        delta = due - already
        if delta > 0:
            conn.execute(
                "UPDATE api_keys SET free_tokens = free_tokens + ? WHERE key_id = ?",
                (delta, key_id),
            )
            conn.execute(
                """
                INSERT INTO daily_bonus_claims (key_id, day, bonus_tokens)
                VALUES (?, ?, ?)
                ON CONFLICT(key_id, day) DO UPDATE SET bonus_tokens = excluded.bonus_tokens
                """,
                (key_id, today, due),
            )
        return due

    def register_user(self, email: str, password: str, name: str) -> tuple[dict[str, Any] | None, str | None]:
        canon_email = normalize_email(email)
        if not canon_email or "@" not in canon_email or "." not in canon_email.split("@", 1)[1]:
            return None, "Valid email address required"
        if not password or len(password) < 8:
            return None, "Password must be at least 8 characters"
        clean_name = (name or "").strip() or canon_email.split("@", 1)[0]
        pw_hash = hash_password(password)
        user_id = "u_" + secrets.token_hex(6)
        # Create tenant API key with 1M free tokens
        key_rec = self.create_key(name=f"{clean_name} ({canon_email})", plan="free", free_tokens=DEFAULT_FREE_TOKENS)
        now = time.time()
        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO users (user_id, email, raw_email, name, password_hash, key_id, is_active, created_at, last_login_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (user_id, canon_email, email.strip().lower(), clean_name, pw_hash, key_rec["key_id"], now, now),
                )
                session_token = secrets.token_urlsafe(32)
                conn.execute(
                    "INSERT INTO user_sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                    (_hash_key(session_token), user_id, now, now + SESSION_TTL_SECONDS),
                )
                conn.commit()
        except sqlite3.IntegrityError:
            # Roll back orphan key
            with self._lock, self._connect() as conn:
                conn.execute("DELETE FROM api_keys WHERE key_id = ?", (key_rec["key_id"],))
                conn.commit()
            return None, "Account with this email already exists. Please login instead."
        return {
            "user_id": user_id,
            "email": canon_email,
            "name": clean_name,
            "session_token": session_token,
            "api_key": key_rec["api_key"],
            "key_id": key_rec["key_id"],
            "free_tokens": DEFAULT_FREE_TOKENS,
            "tokens_remaining": DEFAULT_FREE_TOKENS,
        }, None

    def login_user(self, email: str, password: str) -> tuple[dict[str, Any] | None, str | None]:
        canon_email = normalize_email(email)
        now = time.time()
        with self._lock, self._connect() as conn:
            u = conn.execute(
                "SELECT * FROM users WHERE email = ?",
                (canon_email,),
            ).fetchone()
            if not u or not u["is_active"]:
                # Constant-ish work to avoid timing enumeration
                hash_password(password or "dummy")
                return None, "Invalid email or password"
            if float(u["locked_until"] or 0.0) > now:
                wait_s = int(float(u["locked_until"]) - now)
                return None, f"Account temporarily locked due to failed attempts. Retry in {wait_s}s."
            if not verify_password(password, u["password_hash"]):
                fails = int(u["failed_logins"] or 0) + 1
                lock_until = (now + 300.0) if fails >= 5 else 0.0
                conn.execute(
                    "UPDATE users SET failed_logins = ?, locked_until = ? WHERE user_id = ?",
                    (0 if fails >= 5 else fails, lock_until, u["user_id"]),
                )
                conn.commit()
                return None, "Invalid email or password"
            session_token = secrets.token_urlsafe(32)
            conn.execute(
                "UPDATE users SET failed_logins = 0, locked_until = 0.0, last_login_at = ? WHERE user_id = ?",
                (now, u["user_id"]),
            )
            conn.execute(
                "INSERT INTO user_sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (_hash_key(session_token), u["user_id"], now, now + SESSION_TTL_SECONDS),
            )
            conn.commit()
            key_id = u["key_id"]
        bal = self.get_balance(key_id) or {}
        return {
            "user_id": u["user_id"],
            "email": u["email"],
            "name": u["name"],
            "session_token": session_token,
            "key_id": key_id,
            "tokens_remaining": bal.get("tokens_remaining", 0),
            "daily_bonus_tokens": bal.get("daily_bonus_tokens", 0),
        }, None

    def verify_session(self, session_token: str) -> dict[str, Any] | None:
        if not session_token:
            return None
        th = _hash_key(session_token.strip())
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.user_id, u.email, u.name, u.key_id, u.is_active, s.expires_at
                FROM user_sessions s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.token_hash = ?
                """,
                (th,),
            ).fetchone()
        if not row or not row["is_active"] or float(row["expires_at"]) < now:
            return None
        return {
            "user_id": row["user_id"],
            "email": row["email"],
            "name": row["name"],
            "key_id": row["key_id"],
        }

    def check_contribution_allowed(
        self,
        provider: str,
        source_email: str,
        raw_api_key: str,
        existing_env_keys: set[str] | None = None,
    ) -> str | None:
        """Return error string if key or source email already exists globally, else None."""
        prov = (provider or "").strip().lower()
        if prov not in ("gemini", "openrouter"):
            return "Only 'gemini' and 'openrouter' providers are supported."
        canon = normalize_email(source_email)
        if not canon or "@" not in canon or "." not in canon.split("@", 1)[1]:
            return "Valid source Gmail/account email is required."
        if existing_env_keys and raw_api_key.strip() in existing_env_keys:
            return f"This {prov} API key is already registered globally on the server."
        kh = _hash_key(raw_api_key.strip())
        with self._lock, self._connect() as conn:
            if conn.execute("SELECT 1 FROM contributed_keys WHERE key_hash = ?", (kh,)).fetchone():
                return f"This {prov} API key has already been contributed."
            if conn.execute(
                "SELECT 1 FROM contributed_keys WHERE provider = ? AND source_email = ?",
                (prov, canon),
            ).fetchone():
                return (
                    f"A {prov} API key from this Gmail/email ({canon}) is already registered. "
                    "Use a different Gmail/account email to earn an extra +500K tokens/day."
                )
        return None

    def save_contributed_key(
        self,
        user_id: str,
        key_id: str,
        provider: str,
        source_email: str,
        raw_api_key: str,
        verified_model: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        prov = provider.strip().lower()
        canon = normalize_email(source_email)
        clean_key = raw_api_key.strip()
        kh = _hash_key(clean_key)
        prefix = clean_key[:10] + "..."
        contrib_id = "c_" + secrets.token_hex(6)
        now = time.time()
        today = _utc_day()
        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO contributed_keys (
                        contrib_id, user_id, provider, source_email, key_hash,
                        api_key, key_prefix, verified_model, is_active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (contrib_id, user_id, prov, canon, kh, clean_key, prefix, verified_model, now),
                )
                due = self._apply_daily_bonus_if_due(conn, key_id, today)
                conn.commit()
        except sqlite3.IntegrityError:
            return None, "Duplicate API key or source email already exists."
        return {
            "contrib_id": contrib_id,
            "provider": prov,
            "source_email": canon,
            "key_prefix": prefix,
            "verified_model": verified_model,
            "bonus_added_today": BONUS_TOKENS_PER_KEY_DAY,
            "total_daily_bonus_tokens": due,
        }, None

    def list_global_contributed_keys(self, provider: str) -> list[str]:
        prov = (provider or "").strip().lower()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT api_key FROM contributed_keys WHERE provider = ? AND is_active = 1 ORDER BY created_at DESC",
                (prov,),
            ).fetchall()
        return [str(r["api_key"]) for r in rows if r["api_key"]]

    def list_user_contributions(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT contrib_id, provider, source_email, key_prefix, verified_model, is_active, created_at
                FROM contributed_keys WHERE user_id = ? ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_key(self, key_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE api_keys SET is_active = 0 WHERE key_id = ?",
                (key_id,),
            )
            conn.commit()
            return cur.rowcount > 0

    def verify_key(self, raw_key: str) -> tuple[dict[str, Any] | None, str | None]:
        """Validate a tenant key and check daily quotas. Returns (key_record, error_msg)."""
        if not raw_key:
            return None, "Missing API key"
        kh = _hash_key(raw_key.strip())
        today = _utc_day()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT key_id, name, plan, key_prefix, daily_request_limit,
                       daily_char_limit, free_tokens, paid_tokens, tokens_used, is_active
                FROM api_keys
                WHERE key_hash = ?
                """,
                (kh,),
            ).fetchone()
            if not row:
                return None, "Invalid API key"
            if not row["is_active"]:
                return None, "API key has been revoked"

            # Refresh weekly 1M free tier on new ISO UTC week + daily +500K/key contribution bonus
            self._apply_weekly_free_reset_if_due(conn, row["key_id"], _utc_week())
            self._apply_daily_bonus_if_due(conn, row["key_id"], today)
            row = conn.execute(
                "SELECT key_id, name, plan, key_prefix, daily_request_limit, daily_char_limit, free_tokens, paid_tokens, tokens_used, is_active FROM api_keys WHERE key_id = ?",
                (row["key_id"],),
            ).fetchone()

            # Lifetime prepaid token quota check (1M free + paid topups at 100 NPR / 5M tokens)
            total_allowed = int(row["free_tokens"] or 0) + int(row["paid_tokens"] or 0)
            used_tokens = int(row["tokens_used"] or 0)
            if total_allowed > 0 and used_tokens >= total_allowed:
                return (
                    None,
                    f"Token quota exhausted ({used_tokens:,}/{total_allowed:,} tokens used). "
                    f"Top up: {NPR_PER_5M_TOKENS} NPR per 5M tokens.",
                )

            req_limit = int(row["daily_request_limit"] or 0)
            char_limit = int(row["daily_char_limit"] or 0)
            if req_limit > 0 or char_limit > 0:
                agg = conn.execute(
                    """
                    SELECT COUNT(*) AS reqs, COALESCE(SUM(in_chars + out_chars), 0) AS chars
                    FROM usage_logs
                    WHERE key_id = ? AND day = ?
                    """,
                    (row["key_id"], today),
                ).fetchone()
                used_reqs = int(agg["reqs"] or 0)
                used_chars = int(agg["chars"] or 0)
                if req_limit > 0 and used_reqs >= req_limit:
                    return None, f"Daily request quota exceeded ({used_reqs}/{req_limit})"
                if char_limit > 0 and used_chars >= char_limit:
                    return None, f"Daily character quota exceeded ({used_chars}/{char_limit})"

            conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE key_id = ?",
                (time.time(), row["key_id"]),
            )
            conn.commit()
            return {
                "key_id": row["key_id"],
                "name": row["name"],
                "plan": row["plan"],
                "key_prefix": row["key_prefix"],
                "daily_request_limit": req_limit,
                "daily_char_limit": char_limit,
            }, None

    def record_usage(
        self,
        key_id: str | None,
        endpoint: str,
        provider: str | None,
        model: str | None,
        in_chars: int,
        out_chars: int,
        latency_ms: int,
        status_code: int = 200,
        tokens: int | None = None,
    ) -> None:
        in_c = max(0, int(in_chars))
        out_c = max(0, int(out_chars))
        est_tokens = max(0, int(tokens)) if tokens is not None else max(0, (in_c + out_c) // 4)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_logs (
                    key_id, day, endpoint, provider, model,
                    in_chars, out_chars, total_tokens, latency_ms, status_code, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key_id or "anonymous",
                    _utc_day(),
                    endpoint,
                    provider or "",
                    model or "",
                    in_c,
                    out_c,
                    est_tokens,
                    max(0, int(latency_ms)),
                    int(status_code),
                    time.time(),
                ),
            )
            if key_id and key_id not in ("admin", "anonymous") and est_tokens > 0:
                conn.execute(
                    "UPDATE api_keys SET tokens_used = tokens_used + ? WHERE key_id = ?",
                    (est_tokens, key_id),
                )
            conn.commit()

    def get_usage_summary(self, day: str | None = None) -> dict[str, Any]:
        target_day = day or _utc_day()
        with self._lock, self._connect() as conn:
            totals = conn.execute(
                """
                SELECT COUNT(*) AS requests,
                       COALESCE(SUM(in_chars), 0) AS in_chars,
                       COALESCE(SUM(out_chars), 0) AS out_chars,
                       COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
                FROM usage_logs
                WHERE day = ?
                """,
                (target_day,),
            ).fetchone()
            by_key = conn.execute(
                """
                SELECT u.key_id, COALESCE(k.name, u.key_id) AS name,
                       COALESCE(k.plan, '-') AS plan,
                       COUNT(*) AS requests,
                       COALESCE(SUM(u.in_chars), 0) AS in_chars,
                       COALESCE(SUM(u.out_chars), 0) AS out_chars
                FROM usage_logs u
                LEFT JOIN api_keys k ON u.key_id = k.key_id
                WHERE u.day = ?
                GROUP BY u.key_id
                ORDER BY requests DESC
                """,
                (target_day,),
            ).fetchall()
            by_provider = conn.execute(
                """
                SELECT COALESCE(provider, 'unknown') AS provider,
                       COUNT(*) AS requests,
                       COALESCE(SUM(in_chars), 0) AS in_chars,
                       COALESCE(SUM(out_chars), 0) AS out_chars,
                       COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
                FROM usage_logs
                WHERE day = ?
                GROUP BY provider
                ORDER BY requests DESC
                """,
                (target_day,),
            ).fetchall()
        return {
            "day": target_day,
            "totals": {
                "requests": int(totals["requests"] or 0),
                "in_chars": int(totals["in_chars"] or 0),
                "out_chars": int(totals["out_chars"] or 0),
                "avg_latency_ms": round(float(totals["avg_latency_ms"] or 0.0), 1),
            },
            "by_key": [dict(r) for r in by_key],
            "by_provider": [
                {
                    "provider": r["provider"],
                    "requests": int(r["requests"] or 0),
                    "in_chars": int(r["in_chars"] or 0),
                    "out_chars": int(r["out_chars"] or 0),
                    "avg_latency_ms": round(float(r["avg_latency_ms"] or 0.0), 1),
                }
                for r in by_provider
            ],
        }


def verify_admin_secret(provided: str | None, expected: str) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected.strip())


def extract_api_key(authorization: str | None, x_api_key: str | None, x_goog_api_key: str | None, query_key: str | None) -> str:
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return authorization.strip()
    if x_api_key:
        return x_api_key.strip()
    if x_goog_api_key:
        return x_goog_api_key.strip()
    if query_key:
        return query_key.strip()
    return ""
