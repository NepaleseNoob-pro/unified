---
name: personalized-outreach
description: >-
  Use when the user asks to find targets/jobs and send personalized emails to many
  unique recipients (e.g., 50-1000 job applications or outreach emails) with CV
  attachments, portfolio URLs, unique subject/body per recipient, and resumable progress.
---

# Personalized Bulk Outreach & Job Application Workflow

Follow these steps strictly whenever the user gives a multi-recipient email or job-application task.

## Step 1: Ask Detailed Intake Questions FIRST (Do Not Search or Send Yet)
Before searching or drafting, ask the user for all missing details in clear bullet points:
1. **Your Identity & Links:** Full name, phone number, city/country, LinkedIn/GitHub/Portfolio/Website URLs.
2. **CV / Resume:** Exact local file path to CV/Resume (e.g. `/sdcard/.../cv.pdf`) so you can read it and attach it.
3. **Target Criteria:**
   - For jobs: Target job title(s), skills/tech stack, experience level, remote/location preference, expected salary/availability.
   - For general outreach: Product/service/offer, target audience, call-to-action.
4. **Sending Preferences:** Sender limit per day (default 500/day max for free Gmail; higher only on Google Workspace or Brevo/Resend/SES), delay between emails (default 20s), and whether to attach the CV.

Wait for the user's answers before moving to Step 2.

## Step 2: Read CV & Build Candidate Fact Sheet
- Read the user's CV file (using `read_file` for text/markdown, or `omni_file_ask` / `python3` for PDF/DOCX).
- Never invent skills, companies, degrees, or URLs that the user did not provide.

## Step 3: Research Each Target & Draft Unique Emails into Campaign Queue
- Do NOT rely on `omni_web_search` alone or guess company URLs. Use `run_shell_command` (without `dir_path`) with:
  1. Open job APIs + HR email extraction:
     ```bash
     python3 /data/data/com.termux/files/home/.gemini/skills/personalized-outreach/scripts/find_jobs.py \
       --keywords "data,admin,assistant,coordinator,operations,clerk,office,store,support" \
       --pages 2 --fetch --max-fetch 20 --only-with-emails --limit 30
     ```
  2. Export Gulf companies & roles from `server4` (`applied_history.json`):
     ```bash
     python3 /data/data/com.termux/files/home/.gemini/skills/personalized-outreach/scripts/export_server4_companies.py
     ```
     Then look up each suitable company's official public website (`web_fetch` / `curl` on `/contact` or `/careers`) to find a verified HR/careers/contact email. Never invent or guess an email address.
- For EACH verified recipient, write a **completely unique Subject and Body** tailored to that company's posting/snippet and matched with the user's real CV details and URLs. Never send identical copy-pasted text to all recipients.
- Save drafted items as JSON lines (`.jsonl`, one JSON object per line — NOT a `[...]` JSON array) under `~/.gemini/outreach/campaigns/<campaign_name>.jsonl`:
  ```json
  {"to":"hr@company.com","company":"Company Name","role":"Role","subject":"Unique subject","body":"Unique body","attachments":["/path/to/cv.pdf"],"status":"pending"}
  ```

## Step 4: Show Summary + Samples & Ask Batch Confirmation
Before running `batch_send.py`, show the user:
- Total unique recipients queued, campaign file path, CV attachment path, daily limit, and delay.
- **2 to 3 full sample emails** (`To`, `Subject`, `Body`) from the queue.
- Ask for explicit confirmation: `"Kya main yeh batch campaign start kar doon?"`

## Step 5: Execute with Resumable Batch Runner
Only after explicit user approval, run:
```bash
python3 /data/data/com.termux/files/home/.gemini/skills/personalized-outreach/scripts/batch_send.py \
  --campaign /data/data/com.termux/files/home/.gemini/outreach/campaigns/<campaign_name>.jsonl \
  --daily-limit 1000 \
  --per-account-limit 500 \
  --delay 20 \
  --confirmed
```
- The script automatically rotates across all accounts in `~/.gemini/outreach/accounts.json` (500/24h per Gmail = 1000/day total), skips any `(to, role)` pair already sent, saves progress after every email, and resumes cleanly if interrupted.
