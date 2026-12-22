#!/usr/bin/env python3
"""Resumable batch email sender for personalized outreach campaigns (.jsonl)."""

import argparse
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import json
import mimetypes
import os
import re
import smtplib
import ssl
import sys
import time

MCP_DIR = os.path.expanduser("~/.gemini/mcp-servers")
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)

from email_mcp_server import _SNISMTP_SSL, _resolve_ipv4_fallback  # noqa: E402

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
DEFAULT_HISTORY_PATH = os.path.expanduser("~/.gemini/outreach/sent_history.jsonl")
DEFAULT_ACCOUNTS_PATH = os.path.expanduser("~/.gemini/outreach/accounts.json")


def _normalize_account(raw: dict) -> dict:
    host = str(raw.get("host", "smtp.gmail.com")).strip()
    port = int(raw.get("port", 465))
    user = str(raw.get("user", "")).strip()
    pw = str(raw.get("pass", ""))
    if host == "smtp.gmail.com":
        pw = pw.replace(" ", "")
    sender = str(raw.get("from", user)).strip()
    if not user or not pw or "REPLACE_WITH" in pw:
        raise RuntimeError(f"Valid user and pass not configured for account: {user or '<empty>'}")
    return {"host": host, "port": port, "user": user, "pass": pw, "from": sender}


def load_accounts(accounts_path: str, settings_path: str) -> list[dict]:
    if accounts_path and os.path.isfile(accounts_path):
        with open(accounts_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        accounts = [_normalize_account(item) for item in data if isinstance(item, dict)]
        if accounts:
            return accounts
    return [load_smtp_env(settings_path)]


def _dedup_key(to_addr: str, role: str = "") -> tuple[str, str]:
    return (str(to_addr or "").strip().lower(), str(role or "").strip().lower())


def load_sent_history(history_path: str) -> tuple[set[tuple[str, str]], dict[str, int]]:
    seen = set()
    recent_counts: dict[str, int] = {}
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    if not os.path.isfile(history_path):
        return seen, recent_counts
    with open(history_path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                item = json.loads(s)
                seen.add(_dedup_key(item.get("to", ""), item.get("role", "")))
                sender = str(item.get("from") or "").strip().lower()
                ts_raw = str(item.get("sent_at") or "").strip()
                if sender and ts_raw:
                    ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if ts >= cutoff:
                        recent_counts[sender] = recent_counts.get(sender, 0) + 1
            except (json.JSONDecodeError, ValueError):
                continue
    return seen, recent_counts


def append_sent_history(history_path: str, row: dict, sent_at: str, sender_user: str) -> None:
    os.makedirs(os.path.dirname(history_path), exist_ok=True)
    entry = {
        "to": str(row.get("to") or "").strip(),
        "role": str(row.get("role") or "").strip(),
        "company": str(row.get("company") or "").strip(),
        "subject": str(row.get("subject") or "").strip(),
        "from": sender_user,
        "sent_at": sent_at,
    }
    with open(history_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_smtp_env(settings_path: str) -> dict:
    with open(settings_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    env = ((cfg.get("mcpServers") or {}).get("email") or {}).get("env") or {}
    host = str(env.get("SMTP_HOST", "smtp.gmail.com")).strip()
    port = int(env.get("SMTP_PORT", "465"))
    user = str(env.get("SMTP_USER", "")).strip()
    pw = str(env.get("SMTP_PASS", ""))
    if host == "smtp.gmail.com":
        pw = pw.replace(" ", "")
    sender = str(env.get("SMTP_FROM", user)).strip()
    if not user or not pw or "REPLACE_WITH" in pw:
        raise RuntimeError(f"Valid SMTP_USER and SMTP_PASS not configured in {settings_path}")
    return {"host": host, "port": port, "user": user, "pass": pw, "from": sender}


def load_rows(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    if not raw:
        return []
    if raw.startswith("["):
        data = json.loads(raw)
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise ValueError(f"Expected JSON array of objects in {path}")
        return data
    rows = []
    for idx, line in enumerate(raw.splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON on line {idx} of {path}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"Expected JSON object on line {idx} of {path}")
        rows.append(obj)
    return rows


def save_rows(path: str, rows: list[dict]) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def build_message(row: dict, sender: str) -> EmailMessage:
    to_addr = str(row.get("to") or "").strip()
    subject = str(row.get("subject") or "").strip()
    body = str(row.get("body") or "")
    if not EMAIL_RE.match(to_addr) or "\r" in to_addr or "\n" in to_addr:
        raise ValueError(f"Invalid recipient email: {to_addr!r}")
    if not subject or "\r" in subject or "\n" in subject:
        raise ValueError(f"Invalid subject for {to_addr}: {subject!r}")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to_addr
    msg["Subject"] = subject

    if row.get("is_html"):
        msg.set_content("This email requires an HTML-capable client.")
        msg.add_alternative(body, subtype="html")
    else:
        msg.set_content(body)

    atts = row.get("attachments")
    if not atts and row.get("attachment"):
        atts = [row.get("attachment")]
    if isinstance(atts, str):
        atts = [atts]
    for att in atts or []:
        if not os.path.isfile(att):
            raise FileNotFoundError(f"Attachment not found: {att}")
        ctype, enc = mimetypes.guess_type(att)
        if ctype is None or enc is not None:
            ctype = "application/octet-stream"
        maintype, subtype = ctype.split("/", 1)
        with open(att, "rb") as af:
            msg.add_attachment(af.read(), maintype=maintype, subtype=subtype, filename=os.path.basename(att))
    return msg


def send_one(smtp_cfg: dict, connect_host: str, msg: EmailMessage, to_addr: str) -> None:
    ctx = ssl.create_default_context()
    if smtp_cfg["port"] == 465:
        with _SNISMTP_SSL(connect_host, smtp_cfg["port"], smtp_cfg["host"], context=ctx, timeout=30) as srv:
            srv.login(smtp_cfg["user"], smtp_cfg["pass"])
            srv.send_message(msg, from_addr=smtp_cfg["from"], to_addrs=[to_addr])
    else:
        with smtplib.SMTP(connect_host, smtp_cfg["port"], timeout=30) as srv:
            srv._host = smtp_cfg["host"]
            srv.ehlo()
            srv.starttls(context=ctx)
            srv.ehlo()
            srv.login(smtp_cfg["user"], smtp_cfg["pass"])
            srv.send_message(msg, from_addr=smtp_cfg["from"], to_addrs=[to_addr])


def main() -> int:
    ap = argparse.ArgumentParser(description="Send personalized outreach campaign from JSONL queue.")
    ap.add_argument("--campaign", required=True, help="Path to campaign .jsonl file")
    ap.add_argument("--settings", default=os.path.expanduser("~/.gemini/settings.json"))
    ap.add_argument("--accounts", default=DEFAULT_ACCOUNTS_PATH, help="JSON list of SMTP accounts for rotation")
    ap.add_argument("--history", default=DEFAULT_HISTORY_PATH, help="Global sent history .jsonl for (to, role) dedup")
    ap.add_argument("--daily-limit", type=int, default=1000, help="Total max emails across all accounts in this run")
    ap.add_argument("--per-account-limit", type=int, default=500, help="Max emails per account in rolling 24h")
    ap.add_argument("--delay", type=float, default=20.0, help="Seconds to wait between sends")
    ap.add_argument("--dry-run", action="store_true", help="Validate queue without sending")
    ap.add_argument("--confirmed", action="store_true", help="Required for live sending")
    args = ap.parse_args()

    if not args.dry_run and not args.confirmed:
        print("Error: --confirmed is required for live sending (show samples to user first).", file=sys.stderr)
        return 2

    rows = load_rows(args.campaign)
    seen_sent, recent_counts = load_sent_history(args.history)
    for r in rows:
        if r.get("status") == "sent":
            seen_sent.add(_dedup_key(r.get("to", ""), r.get("role", "")))
    pending_indices = [i for i, r in enumerate(rows) if r.get("status", "pending") == "pending"]

    if not pending_indices:
        print(f"No pending emails in {args.campaign}. Known sent (to, role) pairs: {len(seen_sent)}")
        return 0

    accounts = load_accounts(args.accounts, args.settings)
    host_cache = {
        acc["host"]: (acc["host"] if args.dry_run else _resolve_ipv4_fallback(acc["host"]))
        for acc in accounts
    }
    exhausted: set[str] = {
        acc["user"].lower()
        for acc in accounts
        if recent_counts.get(acc["user"].lower(), 0) >= args.per_account_limit
    }
    rr_idx = 0

    def next_account() -> dict | None:
        nonlocal rr_idx
        for offset in range(len(accounts)):
            acc = accounts[(rr_idx + offset) % len(accounts)]
            u = acc["user"].lower()
            if u not in exhausted and recent_counts.get(u, 0) < args.per_account_limit:
                rr_idx = (rr_idx + offset + 1) % len(accounts)
                return acc
        return None

    sent_now = 0
    failed_now = 0
    skipped_dup = 0

    for idx in pending_indices:
        if sent_now >= args.daily_limit:
            print(f"Reached --daily-limit={args.daily_limit}. Re-run later to resume remaining pending items.")
            break
        row = rows[idx]
        to_addr = str(row.get("to") or "").strip()
        role = str(row.get("role") or "").strip()
        key = _dedup_key(to_addr, role)
        if key in seen_sent:
            row["status"] = "skipped_duplicate"
            skipped_dup += 1
            if not args.dry_run:
                save_rows(args.campaign, rows)
            else:
                print(f"[DRY-RUN] SKIP duplicate (to={to_addr}, role={role!r})")
            continue

        acc = next_account()
        if acc is None:
            print("All configured accounts reached their 24h limit. Re-run after 24h to resume.", file=sys.stderr)
            break

        u_key = acc["user"].lower()
        try:
            msg = build_message(row, acc["from"])
            if args.dry_run:
                print(f"[DRY-RUN] OK via={acc['user']} to={to_addr} role={role!r} subject={row.get('subject')!r}")
                seen_sent.add(key)
                recent_counts[u_key] = recent_counts.get(u_key, 0) + 1
                sent_now += 1
                continue

            send_one(acc, host_cache[acc["host"]], msg, to_addr)
            sent_at = datetime.now(timezone.utc).isoformat()
            row["status"] = "sent"
            row["sent_at"] = sent_at
            row["sent_from"] = acc["user"]
            row.pop("error", None)
            seen_sent.add(key)
            recent_counts[u_key] = recent_counts.get(u_key, 0) + 1
            sent_now += 1
            save_rows(args.campaign, rows)
            append_sent_history(args.history, row, sent_at, acc["user"])
            print(f"[SENT {sent_now}] ({acc['user']}) -> {to_addr} ({role or 'general'}) | {row.get('subject')}")
        except Exception as exc:
            err_str = str(exc)
            if "Daily user sending limit" in err_str or "5.4.5" in err_str:
                exhausted.add(u_key)
                print(f"[LIMIT] {acc['user']} hit Gmail daily limit, switching account...", file=sys.stderr)
                alt = next_account()
                if alt is not None:
                    try:
                        msg_retry = build_message(row, alt["from"])
                        send_one(alt, host_cache[alt["host"]], msg_retry, to_addr)
                        sent_at = datetime.now(timezone.utc).isoformat()
                        alt_key = alt["user"].lower()
                        row["status"] = "sent"
                        row["sent_at"] = sent_at
                        row["sent_from"] = alt["user"]
                        row.pop("error", None)
                        seen_sent.add(key)
                        recent_counts[alt_key] = recent_counts.get(alt_key, 0) + 1
                        sent_now += 1
                        save_rows(args.campaign, rows)
                        append_sent_history(args.history, row, sent_at, alt["user"])
                        print(f"[SENT {sent_now}] ({alt['user']}) -> {to_addr} ({role or 'general'}) | {row.get('subject')}")
                        continue
                    except Exception as exc2:
                        err_str = str(exc2)
            row["status"] = "failed"
            row["error"] = err_str
            failed_now += 1
            save_rows(args.campaign, rows)
            print(f"[FAILED] {to_addr}: {err_str}", file=sys.stderr)

        if not args.dry_run and sent_now < args.daily_limit and idx != pending_indices[-1] and args.delay > 0:
            time.sleep(args.delay)

    remaining = sum(1 for r in rows if r.get("status", "pending") == "pending")
    print(f"Summary: sent_now={sent_now}, failed_now={failed_now}, skipped_dup={skipped_dup}, remaining_pending={remaining}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
