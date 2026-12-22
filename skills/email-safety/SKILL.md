---
name: email-safety
description: >-
  Use whenever sending, searching, scanning, cleaning up, trashing, or deleting
  emails via the email MCP server.
---

# Email Safety & Search Workflow

## Email Sending Safety Rule (Mandatory)
Whenever the user asks to send an email (or before calling the `send_email` MCP tool):
1. NEVER call `send_email` immediately.
2. First, display a clear preview containing:
   - **To:** (and CC/BCC if any)
   - **Subject:**
   - **Body:** (full email text)
   - **Attachments:** (if any)
3. Ask the user for explicit confirmation (e.g., `"Kya main yeh email bhej doon?"`).
4. Only after the user replies with clear approval (like `"yes"`, `"haan"`, `"send"`, `"confirm"`), call `send_email` with `user_confirmed: true`.

## Email Cleanup & Deletion Safety Rule (Mandatory)
Whenever the user asks to clean up, triage, or delete unwanted/temporary/unvalued emails from Gmail:
1. **Scan & Inspect First:** Use `analyze_email_senders`, `scan_emails`, `search_emails`, and `read_email` (when unsure) to identify unwanted, promotional, expired OTP/temporary, or user-specified emails.
2. **NEVER delete immediately without preview:** Before calling `trash_emails` or `delete_emails_permanently`, display a clear summary of what will be deleted:
   - **Folder & Total Count:**
   - **Senders / Categories & Sample Subjects:** (and UIDs/batches)
   - **Action:** Move to Trash/Bin (30-day recovery) vs Permanent Delete
3. Ask the user for explicit confirmation (e.g., `"Kya main yeh X emails Trash me move kar doon?"`).
4. Only after explicit user approval, call `trash_emails` (default, safer) or `delete_emails_permanently` (only if explicitly requested) with `user_confirmed: true`.

## Email Search Tip
If `search_emails` or `scan_emails` returns 0 results for a brand/company name (due to minor user spelling variations like `naukarigulf` vs `naukrigulf`), check `analyze_email_senders` or try an alternate spelling before concluding there are no matching emails.
