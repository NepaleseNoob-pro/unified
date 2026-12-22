#!/usr/bin/env python3
"""Fetch real job postings from open job APIs and extract HR/contact emails."""

import argparse
import html
import json
import re
import sys
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36"

EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,12}\b")
IGNORED_EMAIL_PREFIXES = (
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
    "postmaster", "webmaster", "abuse", "privacy", "legal",
    "accessibleinterviewing", "candidateaccommodations", "accommodations",
)
IGNORED_EMAIL_DOMAINS = (
    "example.com", "example.org", "sentry.io", "wixpress.com",
    "googleapis.com", "schema.org", "w3.org", "remoteok.com", "himalayas.app",
    "indeed.com",
)
IGNORED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")


def _clean_text(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def extract_emails(text: str) -> list[str]:
    found = []
    seen = set()
    for m in EMAIL_RE.findall(text or ""):
        low = m.lower().strip(".")
        if any(low.endswith(ext) for ext in IGNORED_EXTENSIONS):
            continue
        local, _, dom = low.partition("@")
        if any(local.startswith(p) for p in IGNORED_EMAIL_PREFIXES):
            continue
        if any(d in dom for d in IGNORED_EMAIL_DOMAINS):
            continue
        if low not in seen:
            seen.add(low)
            found.append(m.strip("."))
    return found


def fetch_text(url: str, timeout: int = 12, max_bytes: int = 250000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json,text/html"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(max_bytes).decode("utf-8", "ignore")


def fetch_json(url: str, timeout: int = 15):
    return json.loads(fetch_text(url, timeout=timeout, max_bytes=4_000_000))


def gather_open_jobs(pages: int = 2) -> list[dict]:
    jobs = []

    # 1. Arbeitnow (100/page)
    for page in range(1, max(1, min(pages, 4)) + 1):
        try:
            d = fetch_json(f"https://www.arbeitnow.com/api/job-board-api?page={page}")
            for it in d.get("data") or []:
                desc = _clean_text(it.get("description") or "")
                jobs.append({
                    "source": "arbeitnow",
                    "company": it.get("company_name") or "",
                    "title": it.get("title") or "",
                    "location": it.get("location") or ("Remote" if it.get("remote") else ""),
                    "url": it.get("url") or "",
                    "snippet": desc[:450],
                    "emails": extract_emails(it.get("description") or ""),
                })
        except Exception as exc:
            print(f"[WARN] arbeitnow page {page}: {exc}", file=sys.stderr)

    # 2. Jobicy
    try:
        d = fetch_json("https://jobicy.com/api/v2/remote-jobs?count=50")
        for it in d.get("jobs") or []:
            desc = _clean_text(it.get("jobDescription") or it.get("jobExcerpt") or "")
            jobs.append({
                "source": "jobicy",
                "company": it.get("companyName") or "",
                "title": it.get("jobTitle") or "",
                "location": it.get("jobGeo") or "Remote",
                "url": it.get("url") or "",
                "snippet": desc[:450],
                "emails": extract_emails(it.get("jobDescription") or ""),
            })
    except Exception as exc:
        print(f"[WARN] jobicy: {exc}", file=sys.stderr)

    # 3. Himalayas
    try:
        d = fetch_json("https://himalayas.app/jobs/api?limit=50")
        for it in d.get("jobs") or []:
            desc = _clean_text(it.get("description") or it.get("excerpt") or "")
            jobs.append({
                "source": "himalayas",
                "company": it.get("companyName") or "",
                "title": it.get("title") or "",
                "location": ", ".join(it.get("locationRestrictions") or []) or "Remote",
                "url": it.get("applicationLink") or "",
                "snippet": desc[:450],
                "emails": extract_emails(it.get("description") or ""),
            })
    except Exception as exc:
        print(f"[WARN] himalayas: {exc}", file=sys.stderr)

    # 4. RemoteOK
    try:
        d = fetch_json("https://remoteok.com/api")
        for it in (d[1:] if isinstance(d, list) else []):
            if not isinstance(it, dict):
                continue
            desc = _clean_text(it.get("description") or "")
            jobs.append({
                "source": "remoteok",
                "company": it.get("company") or "",
                "title": it.get("position") or "",
                "location": it.get("location") or "Remote",
                "url": it.get("apply_url") or it.get("url") or "",
                "snippet": desc[:450],
                "emails": extract_emails(it.get("description") or ""),
            })
    except Exception as exc:
        print(f"[WARN] remoteok: {exc}", file=sys.stderr)

    return jobs


def enrich_emails_from_urls(items: list[dict], max_fetch: int = 15) -> None:
    fetched = 0
    for item in items:
        if fetched >= max_fetch or not item.get("url"):
            continue
        fetched += 1
        try:
            body = fetch_text(item["url"], timeout=10)
            low = body.lower()
            if "captcha" in low or "cf-turnstile" in low:
                item["fetch_status"] = "gated"
                continue
            found = extract_emails(body)
            item["emails"] = list(dict.fromkeys(item["emails"] + found))[:10]
            item["fetch_status"] = "ok"
        except Exception as exc:
            item["fetch_status"] = f"error: {type(exc).__name__}"


def main() -> int:
    ap = argparse.ArgumentParser(description="Find real jobs from open APIs and extract HR emails.")
    ap.add_argument("--keywords", default="", help="Comma-separated keywords to filter job title")
    ap.add_argument("--location", default="", help="Optional location filter (e.g. UAE,Qatar,Remote,Worldwide)")
    ap.add_argument("--pages", type=int, default=2, help="Pages to fetch from Arbeitnow (100/page)")
    ap.add_argument("--fetch", action="store_true", help="Fetch job URLs to look for HR emails")
    ap.add_argument("--max-fetch", type=int, default=15, help="Max URLs to fetch when --fetch is set")
    ap.add_argument("--only-with-emails", action="store_true", help="Only return jobs with >=1 email")
    ap.add_argument("--limit", type=int, default=30, help="Max results to output")
    ap.add_argument("--out", default="", help="Optional path to save JSONL results")
    args = ap.parse_args()

    items = gather_open_jobs(pages=args.pages)
    kws = [k.strip().lower() for k in args.keywords.split(",") if k.strip()]
    if kws:
        items = [
            it for it in items
            if any(k in it["title"].lower() for k in kws)
        ]
    locs = [l.strip().lower() for l in args.location.split(",") if l.strip()]
    if locs:
        items = [
            it for it in items
            if any(l in it["location"].lower() for l in locs)
        ]

    if args.fetch and items:
        enrich_emails_from_urls(items, max_fetch=args.max_fetch)

    if args.only_with_emails:
        items = [it for it in items if it.get("emails")]

    items = items[:args.limit]
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            for it in items:
                f.write(json.dumps(it, ensure_ascii=False) + "\n")

    print(json.dumps({"count": len(items), "results": items}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
