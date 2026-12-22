#!/usr/bin/env python3
"""Generate personalized JSONL outreach batches from uae_companies_list.txt."""

import argparse
import json
import os
import re
import sys

DEFAULT_INPUT = "/sdcard/termux/emil/uae_companies_list.txt"
DEFAULT_CV = "/storage/emulated/0/termux/emil/Rupesh Kumar Mahato_CV-3.pdf"
DEFAULT_HISTORY = os.path.expanduser("~/.gemini/outreach/sent_history.jsonl")

EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,10}\b")
SKIP_COMPANY_WORDS = ("school", "university", "academy", "college")

KNOWN_SECTORS = [
    "Industrial Manufacturing",
    "Travel and Tourism",
    "Financial Services",
    "Agriculture and Food",
    "Power and Utilities",
    "Mining and Metals",
    "Telecoms and IT",
    "Basic Materials",
    "Consumer Goods",
    "Real Estate",
    "Conglomerates",
    "Construction",
    "Oil and Gas",
    "Automotive",
    "Healthcare",
    "Government",
    "Transport",
    "Services",
    "Media",
]

SECTOR_TEMPLATES = {
    "Construction": {
        "role": "Timekeeper / Document Controller",
        "subject": "Application for Timekeeper / Document Controller at {company}",
        "focus": "daily attendance and timekeeping logs, automated attendance & fine tracking workflows, project document control, and accurate MS Excel reporting",
    },
    "Industrial Manufacturing": {
        "role": "Storekeeper / Inventory & Admin Coordinator",
        "subject": "Application for Storekeeper / Admin Coordinator - {company}",
        "focus": "inventory and store record keeping, billing & invoicing documentation (VIPERP), digital filing, and structured MS Excel tracking",
    },
    "Oil and Gas": {
        "role": "Document Controller / Timekeeper",
        "subject": "Document Controller / Timekeeper Application - {company}",
        "focus": "strict document control, attendance & schedule tracking, digital database maintenance, and MS Excel / Google Workspace reporting",
    },
    "Mining and Metals": {
        "role": "Storekeeper / Timekeeper",
        "subject": "Application for Storekeeper / Timekeeper Position - {company}",
        "focus": "store inventory records, daily attendance logs, billing documentation, and accurate MS Excel reporting",
    },
    "Basic Materials": {
        "role": "Storekeeper / Billing & Admin Clerk",
        "subject": "Application for Storekeeper / Billing Clerk - {company}",
        "focus": "stock & dispatch record keeping, billing & invoicing documentation (VIPERP), data entry, and Excel reporting",
    },
    "Power and Utilities": {
        "role": "Data Entry / Document Controller",
        "subject": "Application for Data Entry / Document Controller - {company}",
        "focus": "high-accuracy data entry, digital document control, billing & utility record management, and MS Excel / Google Workspace workflows",
    },
    "Financial Services": {
        "role": "Accounts / Billing & Data Entry Clerk",
        "subject": "Application for Accounts / Data Entry Clerk - {company}",
        "focus": "accurate data entry, billing & invoicing workflows (VIPERP), financial record reconciliation, and advanced MS Excel / Google Workspace reporting",
    },
    "Telecoms and IT": {
        "role": "Data Administrator / IT & Office Support",
        "subject": "Application for Data Admin / IT Office Support - {company}",
        "focus": "digital documentation, database administration, Python & Bash scripting, Oracle Cloud server support, and MS Excel / Google Workspace coordination",
    },
    "Real Estate": {
        "role": "Office Administrator / Document Controller",
        "subject": "Application for Office Admin / Document Controller - {company}",
        "focus": "digital filing, tenant/client record keeping, billing & invoicing documentation, and MS Office / Google Workspace administration",
    },
    "Transport": {
        "role": "Logistics Coordinator / Timekeeper / Data Entry",
        "subject": "Application for Operations / Data Entry Coordinator - {company}",
        "focus": "daily schedule coordination, attendance/timekeeping logs, dispatch documentation, and accurate MS Excel tracking",
    },
    "Automotive": {
        "role": "Service Admin / Data Entry / Storekeeper",
        "subject": "Application for Admin / Data Entry / Storekeeper - {company}",
        "focus": "parts/store record keeping, billing & invoicing (VIPERP), customer record entry, and MS Excel reporting",
    },
    "Consumer Goods": {
        "role": "Storekeeper / Billing & Data Entry Operator",
        "subject": "Application for Storekeeper / Data Entry - {company}",
        "focus": "stock & inventory logging, billing & invoicing documentation, accurate data entry, and MS Excel reporting",
    },
    "Agriculture and Food": {
        "role": "Storekeeper / Billing & Data Entry Clerk",
        "subject": "Application for Storekeeper / Billing Clerk - {company}",
        "focus": "inventory & supply record management, billing documentation, daily data entry, and MS Excel reporting",
    },
    "Healthcare": {
        "role": "Medical Records / Data Entry / Front Office Admin",
        "subject": "Application for Records / Data Entry / Office Admin - {company}",
        "focus": "confidential digital record management, front-desk scheduling, billing documentation, and MS Office / Google Workspace accuracy",
    },
    "Travel and Tourism": {
        "role": "Front Office / Admin & Data Entry Executive",
        "subject": "Application for Front Office / Admin Executive - {company}",
        "focus": "schedule coordination, client documentation, billing & invoicing, and MS Excel / Google Workspace communication",
    },
    "Media": {
        "role": "Office Coordinator / Data Entry Assistant",
        "subject": "Application for Office Coordinator / Data Entry - {company}",
        "focus": "digital documentation, scheduling coordination, billing records, and MS Office / Google Workspace workflows",
    },
    "Services": {
        "role": "Office Administrative Assistant / Data Entry",
        "subject": "Application for Office Admin / Data Entry - {company}",
        "focus": "office coordination, digital filing, billing & invoicing (VIPERP), and MS Excel / Google Workspace reporting",
    },
    "Conglomerates": {
        "role": "Office Coordinator / Document Controller / Data Entry",
        "subject": "Application for Office Coordinator / Document Controller - {company}",
        "focus": "multi-department administrative coordination, document control, billing documentation, and MS Excel reporting",
    },
}

DEFAULT_TEMPLATE = {
    "role": "Office Administrator / Data Entry",
    "subject": "Application for Office Admin / Data Entry - {company}",
    "focus": "administrative coordination, accurate data entry, digital documentation, billing (VIPERP), and MS Excel reporting",
}


def parse_line(line: str) -> dict | None:
    emails = EMAIL_RE.findall(line)
    if not emails:
        return None
    email = emails[0].strip().lower()
    if any(bad in email for bad in ("example.", "wixpress", "sentry")):
        return None

    matched_sector = ""
    idx = -1
    for sec in KNOWN_SECTORS:
        pos = line.find(f" {sec} UAE ")
        if pos != -1:
            matched_sector = sec
            idx = pos
            break
    if idx == -1:
        return None

    company = line[:idx].strip()
    rest = line[idx + len(matched_sector) + 5:].strip()
    city = "UAE"
    for candidate in ("Abu Dhabi", "Dubai", "Sharjah", "Ajman", "Fujairah", "Ras Al Khaimah", "Al Ain", "Jebel Ali"):
        if rest.startswith(candidate):
            city = candidate
            break
    return {"company": company, "sector": matched_sector, "city": city, "email": email}


def load_sent_keys(history_path: str) -> tuple[set[str], set[tuple[str, str]]]:
    sent_emails = set()
    sent_pairs = set()
    if not os.path.isfile(history_path):
        return sent_emails, sent_pairs
    with open(history_path, "r", encoding="utf-8") as f:
        for ln in f:
            s = ln.strip()
            if not s:
                continue
            try:
                item = json.loads(s)
                to_addr = str(item.get("to") or "").strip().lower()
                role = str(item.get("role") or "").strip().lower()
                if to_addr:
                    sent_emails.add(to_addr)
                    sent_pairs.add((to_addr, role))
            except json.JSONDecodeError:
                continue
    return sent_emails, sent_pairs


def build_body(entry: dict, tpl: dict) -> str:
    loc = f"{entry['city']}, UAE" if entry["city"] != "UAE" else "the UAE"
    return (
        f"Dear {entry['company']} Hiring Team,\n\n"
        f"I am writing to apply for {tpl['role']} opportunities with {entry['company']} in {loc}.\n\n"
        f"I bring 7+ years of home-country (Nepal) experience in {tpl['focus']}. "
        f"I have also built an all-in-one management platform (VIPERP) and automated attendance tracking tools "
        f"(GitHub: https://github.com/nepalese-noob).\n\n"
        f"Although I am an overseas/Gulf fresher, I am immediately available to relocate to {loc} "
        f"and committed to supporting your office operations with accuracy and discipline.\n\n"
        f"My CV is attached for your review. You can reach me at +9779809642422 or rupesh7654321kumar@gmail.com.\n\n"
        f"Best regards,\n"
        f"Rupesh Kumar Mahato"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Build personalized UAE outreach campaign JSONL.")
    ap.add_argument("--input", default=DEFAULT_INPUT)
    ap.add_argument("--history", default=DEFAULT_HISTORY)
    ap.add_argument("--cv", default=DEFAULT_CV)
    ap.add_argument("--out", required=True, help="Output campaign .jsonl path")
    ap.add_argument("--offset", type=int, default=0, help="Start offset in valid unsent list")
    ap.add_argument("--limit", type=int, default=25, help="Number of entries to generate")
    ap.add_argument("--skip-government", action="store_true", default=True)
    args = ap.parse_args()

    if not os.path.isfile(args.cv):
        print(f"CV not found: {args.cv}", file=sys.stderr)
        return 1

    sent_emails, sent_pairs = load_sent_keys(args.history)
    candidates = []
    seen_emails = set()

    with open(args.input, "r", encoding="utf-8") as f:
        for line in f:
            entry = parse_line(line.strip())
            if not entry:
                continue
            low_comp = entry["company"].lower()
            if any(w in low_comp for w in SKIP_COMPANY_WORDS):
                continue
            if args.skip_government and entry["sector"] == "Government":
                continue
            em = entry["email"]
            if em in seen_emails or em in sent_emails:
                continue
            tpl = SECTOR_TEMPLATES.get(entry["sector"], DEFAULT_TEMPLATE)
            if (em, tpl["role"].lower()) in sent_pairs:
                continue
            seen_emails.add(em)
            candidates.append((entry, tpl))

    selected = candidates[args.offset: args.offset + args.limit]
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as out_f:
        for entry, tpl in selected:
            row = {
                "to": entry["email"],
                "company": entry["company"],
                "role": tpl["role"],
                "sector": entry["sector"],
                "city": entry["city"],
                "subject": tpl["subject"].format(company=entry["company"]),
                "body": build_body(entry, tpl),
                "attachments": [args.cv],
                "status": "pending",
            }
            out_f.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(json.dumps({
        "total_clean_unsent_available": len(candidates),
        "generated": len(selected),
        "offset": args.offset,
        "out": args.out,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
