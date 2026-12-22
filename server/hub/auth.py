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


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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
                    plan TEXT NOT NULL DEFAULT 'standard',
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    daily_request_limit INTEGER NOT NULL DEFAULT 0,
                    daily_char_limit INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    last_used_at REAL
                )
                """
            )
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
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    status_code INTEGER NOT NULL DEFAULT 200,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_day_key ON usage_logs (day, key_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_logs (created_at)")
            conn.commit()

    def create_key(
        self,
        name: str,
        plan: str = "standard",
        daily_request_limit: int = 0,
        daily_char_limit: int = 0,
        raw_key: str | None = None,
    ) -> dict[str, Any]:
        key_id = "k_" + secrets.token_hex(6)
        secret = raw_key.strip() if raw_key else ("sk-uni-" + secrets.token_urlsafe(24))
        key_prefix = secret[:12] + "..."
        key_hash = _hash_key(secret)
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_keys (
                    key_id, name, plan, key_prefix, key_hash,
                    daily_request_limit, daily_char_limit, is_active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    key_id,
                    name.strip() or "Unnamed Client",
                    plan.strip() or "standard",
                    key_prefix,
                    key_hash,
                    max(0, int(daily_request_limit)),
                    max(0, int(daily_char_limit)),
                    now,
                ),
            )
            conn.commit()
        return {
            "key_id": key_id,
            "name": name.strip() or "Unnamed Client",
            "plan": plan.strip() or "standard",
            "api_key": secret,
            "key_prefix": key_prefix,
            "daily_request_limit": max(0, int(daily_request_limit)),
            "daily_char_limit": max(0, int(daily_char_limit)),
            "is_active": True,
            "created_at": now,
        }

    def list_keys(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT key_id, name, plan, key_prefix, daily_request_limit,
                       daily_char_limit, is_active, created_at, last_used_at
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
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
                "last_used_at": r["last_used_at"],
            }
            for r in rows
        ]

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
                       daily_char_limit, is_active
                FROM api_keys
                WHERE key_hash = ?
                """,
                (kh,),
            ).fetchone()
            if not row:
                return None, "Invalid API key"
            if not row["is_active"]:
                return None, "API key has been revoked"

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
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_logs (
                    key_id, day, endpoint, provider, model,
                    in_chars, out_chars, latency_ms, status_code, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key_id or "anonymous",
                    _utc_day(),
                    endpoint,
                    provider or "",
                    model or "",
                    max(0, int(in_chars)),
                    max(0, int(out_chars)),
                    max(0, int(latency_ms)),
                    int(status_code),
                    time.time(),
                ),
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
