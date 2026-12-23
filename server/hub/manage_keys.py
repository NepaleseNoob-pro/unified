#!/usr/bin/env python3
"""Admin CLI to create, list, revoke tenant API keys and view usage for Unified Hub."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hub.auth import KeyStore
from hub.config import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="Unified Hub API Key & Usage Manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create", help="Create a new tenant API key (default: 1M free tokens)")
    p_create.add_argument("--name", required=True, help="Client/customer name")
    p_create.add_argument("--plan", default="free", help="Plan label (e.g. free, paid, pro)")
    p_create.add_argument("--daily-requests", type=int, default=0, help="Daily request limit (0 = unlimited)")
    p_create.add_argument("--daily-chars", type=int, default=0, help="Daily total char limit (0 = unlimited)")
    p_create.add_argument("--free-tokens", type=int, default=1_000_000, help="Initial free tokens (default: 1,000,000)")
    p_create.add_argument("--paid-tokens", type=int, default=0, help="Initial paid tokens")

    p_topup = sub.add_parser("topup", help="Top up tokens for a key (100 NPR = 5M tokens)")
    p_topup.add_argument("key_id", help="Key ID (e.g. k_123456abcdef)")
    p_topup.add_argument("--npr", type=float, default=0.0, help="Amount paid in NPR (100 NPR adds 5,000,000 tokens)")
    p_topup.add_argument("--tokens", type=int, default=0, help="Explicit token amount (overrides --npr conversion)")
    p_topup.add_argument("--note", default="", help="Payment note (e.g. eSewa/Khalti ref)")

    p_bal = sub.add_parser("balance", help="Check token balance for a key")
    p_bal.add_argument("key_id", help="Key ID (e.g. k_123456abcdef)")

    sub.add_parser("list", help="List all tenant API keys (secrets hidden)")

    p_revoke = sub.add_parser("revoke", help="Revoke an API key by key_id")
    p_revoke.add_argument("key_id", help="Key ID (e.g. k_123456abcdef)")

    p_usage = sub.add_parser("usage", help="Show daily usage summary")
    p_usage.add_argument("--day", default=None, help="UTC date YYYY-MM-DD (default: today)")

    args = parser.parse_args()
    settings = load_settings()
    store = KeyStore(settings.db_path)

    if args.cmd == "create":
        rec = store.create_key(
            name=args.name,
            plan=args.plan,
            daily_request_limit=args.daily_requests,
            daily_char_limit=args.daily_chars,
            free_tokens=args.free_tokens,
            paid_tokens=args.paid_tokens,
        )
        print(json.dumps(rec, indent=2))
    elif args.cmd == "topup":
        rec = store.topup_tokens(args.key_id, amount_npr=args.npr, tokens=args.tokens, note=args.note)
        print(json.dumps(rec or {"error": "Key not found or invalid amount"}, indent=2))
    elif args.cmd == "balance":
        rec = store.get_balance(args.key_id)
        print(json.dumps(rec or {"error": "Key not found"}, indent=2))
    elif args.cmd == "list":
        print(json.dumps({"keys": store.list_keys()}, indent=2))
    elif args.cmd == "revoke":
        ok = store.revoke_key(args.key_id)
        print(json.dumps({"revoked": ok, "key_id": args.key_id}, indent=2))
    elif args.cmd == "usage":
        print(json.dumps(store.get_usage_summary(day=args.day), indent=2))


if __name__ == "__main__":
    main()
