#!/usr/bin/env python3
"""Export suitable office/admin companies & roles from server4 applied_history.json."""

import argparse
import json
import os
import subprocess
import sys

DEFAULT_KEY = os.path.expanduser("~/.ssh/server4.key")
DEFAULT_HOST = os.environ.get("OUTREACH_SSH_HOST", "user@your-server")
REMOTE_HISTORY = "/home/ubuntu/naukrigulf_bot/applied_history.json"
DEFAULT_OUT = os.path.expanduser("~/.gemini/outreach/server4_companies.jsonl")

EXCLUDE_TITLE_WORDS = (
    "chief operating officer", "director", "vp ", "vice president",
    "architect", "software engineer", "developer", "nurse", "doctor",
    "driver", "mechanic", "welder", "carpenter", "mason", "electrician",
    "plumber", "chef", "cook", "cleaner", "housekeeping", "security guard",
)


def is_suitable_title(title: str) -> bool:
    low = (title or "").lower()
    return bool(low) and not any(w in low for w in EXCLUDE_TITLE_WORDS)


def main() -> int:
    ap = argparse.ArgumentParser(description="Export companies & roles from server4 applied_history.json.")
    ap.add_argument("--key", default=DEFAULT_KEY)
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--include-all", action="store_true", help="Do not filter senior/unrelated titles")
    args = ap.parse_args()

    cmd = [
        "ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
        "-i", args.key, args.host, f"cat {REMOTE_HISTORY}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        print(f"SSH error: {res.stderr.strip()}", file=sys.stderr)
        return 1

    data = json.loads(res.stdout)
    entries = data.values() if isinstance(data, dict) else data
    rows = []
    seen = set()

    for item in entries:
        if not isinstance(item, dict):
            continue
        company = str(item.get("company") or "").strip()
        title = str(item.get("title") or "").strip()
        status = str(item.get("status") or "").strip()
        if not company or not title:
            continue
        if not args.include_all and not is_suitable_title(title):
            continue
        key = (company.lower(), title.lower())
        if key in seen:
            continue
        seen.add(key)
        rows.append({"company": company, "role": title, "source_status": status})

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    print(json.dumps({"exported": len(rows), "out": args.out, "sample": rows[:10]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
