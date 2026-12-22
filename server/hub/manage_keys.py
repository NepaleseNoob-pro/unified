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

    p_create = sub.add_parser("create", help="Create a new tenant API key")
    p_create.add_argument("--name", required=True, help="Client/customer name")
    p_create.add_argument("--plan", default="standard", help="Plan label (e.g. free, pro, enterprise)")
    p_create.add_argument("--daily-requests", type=int, default=0, help="Daily request limit (0 = unlimited)")
    p_create.add_argument("--daily-chars", type=int, default=0, help="Daily total char limit (0 = unlimited)")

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
        )
        print(json.dumps(rec, indent=2))
    elif args.cmd == "list":
        print(json.dumps({"keys": store.list_keys()}, indent=2))
    elif args.cmd == "revoke":
        ok = store.revoke_key(args.key_id)
        print(json.dumps({"revoked": ok, "key_id": args.key_id}, indent=2))
    elif args.cmd == "usage":
        print(json.dumps(store.get_usage_summary(day=args.day), indent=2))


if __name__ == "__main__":
    main()
