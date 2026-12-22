#!/usr/bin/env python3
"""Zero-dependency stdio MCP server for sending (SMTP) and reading (IMAP) emails via Gmail / custom mail servers."""

from contextlib import contextmanager
from difflib import SequenceMatcher
from email import policy
from email.header import decode_header
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
import imaplib
import json
import mimetypes
import os
import re
import smtplib
import socket
import ssl
import sys
import urllib.parse
import urllib.request

SERVER_INFO = {"name": "email-mcp-server", "version": "1.2.0"}

TOOLS = [
    {
        "name": "send_email",
        "description": (
            "Send an email to any recipient address via configured SMTP. "
            "IMPORTANT: Before calling this tool, you MUST show the user the exact "
            "'to', 'subject', and 'body' (plus cc/bcc/attachments if any) and receive "
            "explicit confirmation from the user. Set user_confirmed=true ONLY after "
            "the user explicitly confirms."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "string",
                    "description": "Recipient email address(es), comma-separated for multiple.",
                },
                "subject": {
                    "type": "string",
                    "description": "Email subject line.",
                },
                "body": {
                    "type": "string",
                    "description": "Email body content (plain text or HTML when is_html=true).",
                },
                "cc": {
                    "type": "string",
                    "description": "Optional CC email address(es), comma-separated.",
                },
                "bcc": {
                    "type": "string",
                    "description": "Optional BCC email address(es), comma-separated.",
                },
                "is_html": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true if body contains HTML.",
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of local file paths to attach.",
                },
                "user_confirmed": {
                    "type": "boolean",
                    "description": (
                        "Must be true ONLY after showing To, Subject, and Body to the user "
                        "and getting their explicit approval."
                    ),
                },
            },
            "required": ["to", "subject", "body", "user_confirmed"],
        },
    },
    {
        "name": "list_email_folders",
        "description": "List available IMAP folders/labels in the email account (e.g., INBOX, [Gmail]/Sent Mail).",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "list_emails",
        "description": "List recent emails (UID, From, To, Subject, Date, Unread status) from a mailbox folder without marking them as read.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "default": "INBOX",
                    "description": "Mailbox folder name (default: INBOX).",
                },
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "description": "Maximum number of recent emails to return (1-50).",
                },
                "unread_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, return only unread emails.",
                },
            },
        },
    },
    {
        "name": "search_emails",
        "description": (
            "Search emails in a mailbox folder. On Gmail, 'query' supports Gmail search syntax "
            "(e.g. 'from:alice invoice', 'is:unread', 'subject:offer'). Note: Gmail has NO 'is:failed' operator; "
            "for bounced/failed delivery mails, search INBOX with 'from:mailer-daemon OR \"Delivery Status Notification\"'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "Search query (Gmail X-GM-RAW syntax on Gmail, or keyword search).",
                },
                "from_addr": {
                    "type": "string",
                    "default": "",
                    "description": "Optional filter by sender address/name.",
                },
                "subject": {
                    "type": "string",
                    "default": "",
                    "description": "Optional filter by subject text.",
                },
                "unread_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, restrict search to unread emails.",
                },
                "folder": {
                    "type": "string",
                    "default": "INBOX",
                    "description": "Mailbox folder name (default: INBOX).",
                },
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "description": "Maximum matching emails to return (1-50).",
                },
            },
        },
    },
    {
        "name": "read_email",
        "description": "Read the full headers, body text, and attachment metadata of a specific email by its UID without marking it as read.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "uid": {
                    "type": "string",
                    "description": "Email UID returned by list_emails or search_emails.",
                },
                "folder": {
                    "type": "string",
                    "default": "INBOX",
                    "description": "Mailbox folder name (default: INBOX).",
                },
                "max_chars": {
                    "type": "integer",
                    "default": 15000,
                    "description": "Maximum characters of body text to return.",
                },
            },
            "required": ["uid"],
        },
    },
    {
        "name": "scan_emails",
        "description": (
            "Scan emails in batches with pagination (offset/limit) for inbox cleanup. "
            "Returns UID, From, Subject, Date, Unread status, and List-Unsubscribe presence. "
            "For bounced/failed delivery mails, scan INBOX with query 'from:mailer-daemon OR \"Delivery Status Notification\"'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string", "default": "INBOX", "description": "Mailbox folder (default: INBOX)."},
                "query": {
                    "type": "string",
                    "default": "",
                    "description": "Optional Gmail search filter (e.g., 'category:promotions', 'older_than:3m', 'is:unread').",
                },
                "offset": {"type": "integer", "default": 0, "description": "0-based offset from newest matching email."},
                "limit": {"type": "integer", "default": 50, "description": "Emails per page (1-100)."},
            },
        },
    },
    {
        "name": "analyze_email_senders",
        "description": (
            "Scan recent emails (up to 1000) in a folder/query and group them by sender to identify "
            "bulk promotional, temporary, or unwanted email senders along with their UIDs and sample subjects."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string", "default": "INBOX", "description": "Mailbox folder (default: INBOX)."},
                "query": {"type": "string", "default": "", "description": "Optional Gmail search query to narrow scan."},
                "sample_limit": {
                    "type": "integer",
                    "default": 300,
                    "description": "Number of newest matching emails to group (1-1000).",
                },
                "top_n": {
                    "type": "integer",
                    "default": 30,
                    "description": "Number of top senders to return (1-100).",
                },
            },
        },
    },
    {
        "name": "trash_emails",
        "description": (
            "Move specific emails by UID to Gmail Trash/Bin (recoverable for 30 days). "
            "IMPORTANT: Before calling this tool, you MUST show the user a clear summary of the emails "
            "(counts, senders, subjects, UIDs) to be trashed and receive explicit confirmation. "
            "Set user_confirmed=true ONLY after explicit user approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "uids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of numeric email UIDs to move to Trash/Bin (1-500).",
                },
                "folder": {"type": "string", "default": "INBOX", "description": "Source folder containing those UIDs."},
                "user_confirmed": {
                    "type": "boolean",
                    "description": "Must be true ONLY after showing the cleanup list and getting user confirmation.",
                },
            },
            "required": ["uids", "user_confirmed"],
        },
    },
    {
        "name": "delete_emails_permanently",
        "description": (
            "Permanently delete (EXPUNGE) emails by UID from Trash/Bin or Spam (irreversible!). "
            "IMPORTANT: Only use after explicit user confirmation for permanent deletion. "
            "Set user_confirmed=true ONLY after explicit user approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "uids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of numeric email UIDs to permanently expunge (1-500).",
                },
                "folder": {
                    "type": "string",
                    "default": "",
                    "description": "Folder containing the UIDs (defaults to detected Trash/Bin folder on Gmail).",
                },
                "user_confirmed": {
                    "type": "boolean",
                    "description": "Must be true ONLY after explicit user approval for permanent deletion.",
                },
            },
            "required": ["uids", "user_confirmed"],
        },
    },
]

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def _reject_newlines(value: str, field: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError(f"Invalid newline character in '{field}'.")
    return value.strip()


def _parse_addresses(raw: str, field: str) -> list[str]:
    if not raw:
        return []
    _reject_newlines(raw, field)
    addrs = [item.strip() for item in raw.split(",") if item.strip()]
    for addr in addrs:
        if not EMAIL_RE.match(addr):
            raise ValueError(f"Invalid email address in '{field}': {addr}")
    return addrs


def _attach_files(msg: EmailMessage, paths: list[str]) -> None:
    for path in paths:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Attachment not found: {path}")
        ctype, encoding = mimetypes.guess_type(path)
        if ctype is None or encoding is not None:
            ctype = "application/octet-stream"
        maintype, subtype = ctype.split("/", 1)
        with open(path, "rb") as f:
            msg.add_attachment(
                f.read(),
                maintype=maintype,
                subtype=subtype,
                filename=os.path.basename(path),
            )


def _resolve_ipv4_fallback(host: str) -> str:
    """Resolve host via system DNS first, falling back to DoH (8.8.8.8 / 1.1.1.1) on Termux DNS errors."""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            return infos[0][4][0]
    except socket.gaierror:
        pass

    qname = urllib.parse.quote(host)
    doh_endpoints = [
        (f"https://8.8.8.8/resolve?name={qname}&type=A", {}),
        (f"https://1.1.1.1/dns-query?name={qname}&type=A", {"Accept": "application/dns-json"}),
    ]
    for url, hdrs in doh_endpoints:
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for ans in data.get("Answer") or []:
                if ans.get("type") == 1 and ans.get("data"):
                    return str(ans["data"])
        except Exception:
            continue
    return host


class _SNISMTP_SSL(smtplib.SMTP_SSL):
    """SMTP_SSL that connects to a resolved IP while verifying TLS/SNI for the real hostname."""

    def __init__(self, connect_host: str, port: int, server_hostname: str, context: ssl.SSLContext, timeout: int = 30):
        self._sni_hostname = server_hostname
        super().__init__(connect_host, port, context=context, timeout=timeout)

    def _get_socket(self, host, port, timeout):
        new_socket = socket.create_connection((host, port), timeout, self.source_address)
        return self.context.wrap_socket(new_socket, server_hostname=self._sni_hostname)


def send_email_tool(args: dict) -> str:
    if args.get("user_confirmed") is not True:
        raise ValueError(
            "Confirmation required: Show To, Subject, and Body to the user and get explicit "
            "confirmation before calling send_email with user_confirmed=true."
        )

    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "465"))
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "")
    smtp_from = os.environ.get("SMTP_FROM", smtp_user).strip()

    if smtp_host == "smtp.gmail.com":
        smtp_pass = smtp_pass.replace(" ", "")

    if not smtp_user or not smtp_pass or "REPLACE_WITH" in smtp_pass:
        raise RuntimeError(
            "SMTP credentials not configured. Set valid SMTP_USER and SMTP_PASS in "
            "~/.gemini/settings.json under mcpServers.email.env."
        )

    to_list = _parse_addresses(args.get("to", ""), "to")
    if not to_list:
        raise ValueError("'to' must contain at least one recipient email address.")
    to_domains = {addr.split("@", 1)[1].lower() for addr in to_list}
    if len(to_domains) > 1:
        raise ValueError(
            "Multiple unrelated domains in 'to' are blocked. Send ONE separate personalized email per company, or use batch_send.py."
        )
    cc_list = _parse_addresses(args.get("cc", ""), "cc")
    bcc_list = _parse_addresses(args.get("bcc", ""), "bcc")
    subject = _reject_newlines(args.get("subject", ""), "subject")
    body = args.get("body", "")
    if not subject:
        raise ValueError("'subject' cannot be empty.")

    msg = EmailMessage()
    msg["From"] = _reject_newlines(smtp_from, "SMTP_FROM")
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    msg["Subject"] = subject

    if args.get("is_html"):
        msg.set_content("This email requires an HTML-capable client.")
        msg.add_alternative(body, subtype="html")
    else:
        msg.set_content(body)

    attachments = args.get("attachments") or []
    if attachments:
        _attach_files(msg, attachments)

    all_recipients = to_list + cc_list + bcc_list
    context = ssl.create_default_context()
    connect_host = _resolve_ipv4_fallback(smtp_host)

    if smtp_port == 465:
        with _SNISMTP_SSL(connect_host, smtp_port, smtp_host, context=context, timeout=30) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg, from_addr=smtp_from, to_addrs=all_recipients)
    else:
        with smtplib.SMTP(connect_host, smtp_port, timeout=30) as server:
            server._host = smtp_host
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg, from_addr=smtp_from, to_addrs=all_recipients)

    return (
        f"Email sent successfully!\n"
        f"From: {smtp_from}\n"
        f"To: {', '.join(to_list)}"
        + (f"\nCc: {', '.join(cc_list)}" if cc_list else "")
        + (f"\nBcc count: {len(bcc_list)}" if bcc_list else "")
        + f"\nSubject: {subject}"
    )


class _SNIIMAP_SSL(imaplib.IMAP4_SSL):
    """IMAP4_SSL that connects to a resolved IP while verifying TLS/SNI for the real hostname."""

    def __init__(self, connect_host: str, port: int, server_hostname: str, ssl_context: ssl.SSLContext, timeout: int = 30):
        self._sni_hostname = server_hostname
        super().__init__(connect_host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout):
        new_socket = socket.create_connection((self.host, self.port), timeout)
        return self.ssl_context.wrap_socket(new_socket, server_hostname=self._sni_hostname)


class _HTMLTextExtractor(HTMLParser):
    """Minimal HTML-to-text converter that skips script/style blocks and captures anchor links."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: list[str] = []
        self._cur_href: str | None = None
        self._cur_link_chunks: list[str] = []
        self._links: list[dict] = []
        self._url_to_idx: dict[str, int] = {}

    def handle_starttag(self, tag: str, attrs) -> None:
        low = tag.lower()
        if low in ("script", "style"):
            self._skip_depth += 1
        elif low in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self._chunks.append("\n")
        elif low == "a" and self._skip_depth == 0:
            attr_map = dict(attrs)
            href = (attr_map.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                self._cur_href = href
                self._cur_link_chunks = []

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low == "a" and self._cur_href is not None:
            label = re.sub(r"[\s\u200b]+", " ", "".join(self._cur_link_chunks)).strip()
            url = self._cur_href
            if url in self._url_to_idx:
                existing = self._links[self._url_to_idx[url]]
                if label and label not in existing["text"]:
                    combined = f"{existing['text']} / {label}".strip(" /")
                    existing["text"] = combined[:120]
            elif len(self._links) < 40:
                self._url_to_idx[url] = len(self._links)
                self._links.append({"text": label[:120], "url": url})
            self._cur_href = None
            self._cur_link_chunks = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)
            if self._cur_href is not None:
                self._cur_link_chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [line.strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)

    def get_links(self) -> list[dict]:
        return [lnk for lnk in self._links if lnk["text"]] or self._links[:20]


def _decode_bytes(payload: bytes, charset: str | None) -> str:
    enc = (charset or "utf-8").strip() or "utf-8"
    try:
        return payload.decode(enc, errors="replace")
    except (LookupError, ValueError):
        return payload.decode("utf-8", errors="replace")


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        parts = []
        for chunk, charset in decode_header(str(value)):
            if isinstance(chunk, bytes):
                parts.append(_decode_bytes(chunk, charset))
            else:
                parts.append(str(chunk))
        return "".join(parts).strip()
    except Exception:
        return str(value).strip()


def _quote_imap_folder(folder: str) -> str:
    cleaned = _reject_newlines(folder or "INBOX", "folder")
    if not cleaned:
        return "INBOX"
    escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


@contextmanager
def _open_imap(folder: str | None = None, readonly: bool = True):
    imap_host = os.environ.get("IMAP_HOST", "imap.gmail.com").strip()
    imap_port = int(os.environ.get("IMAP_PORT", "993"))
    imap_user = (os.environ.get("IMAP_USER") or os.environ.get("SMTP_USER") or "").strip()
    imap_pass = os.environ.get("IMAP_PASS") or os.environ.get("SMTP_PASS") or ""

    if imap_host == "imap.gmail.com":
        imap_pass = imap_pass.replace(" ", "")

    if not imap_user or not imap_pass or "REPLACE_WITH" in imap_pass:
        raise RuntimeError(
            "IMAP credentials not configured. Set valid SMTP_USER/SMTP_PASS (or IMAP_USER/IMAP_PASS) "
            "in ~/.gemini/settings.json under mcpServers.email.env."
        )

    connect_host = _resolve_ipv4_fallback(imap_host)
    ctx = ssl.create_default_context()
    client = _SNIIMAP_SSL(connect_host, imap_port, imap_host, ssl_context=ctx, timeout=30)
    try:
        typ, _ = client.login(imap_user, imap_pass)
        if typ != "OK":
            raise RuntimeError("IMAP login failed.")
        if folder is not None:
            resolved_folder = folder
            sel_typ, sel_data = client.select(_quote_imap_folder(resolved_folder), readonly=readonly)
            if sel_typ != "OK" and folder.strip().lower() in ("trash", "[gmail]/trash", "bin"):
                trash_alias = _find_special_folder(client, "\\Trash", ("[Gmail]/Bin", "[Gmail]/Trash", "Trash"))
                if trash_alias:
                    resolved_folder = trash_alias
                    sel_typ, sel_data = client.select(_quote_imap_folder(resolved_folder), readonly=readonly)
            if sel_typ != "OK":
                raise RuntimeError(f"Cannot select folder '{folder}': {sel_data}")
        yield client, imap_host
    finally:
        try:
            client.logout()
        except Exception:
            pass


def _parse_imap_folders(client: imaplib.IMAP4_SSL) -> list[dict]:
    typ, data = client.list()
    if typ != "OK":
        raise RuntimeError("Failed to list IMAP folders.")
    folders = []
    for row in data or []:
        if not isinstance(row, bytes):
            continue
        line = row.decode("utf-8", errors="replace")
        m = re.match(r'\(([^)]*)\)\s+"([^"]*)"\s+(.+)$', line)
        if m:
            name = m.group(3).strip().strip('"')
            folders.append({"name": name, "flags": m.group(1)})
        else:
            folders.append({"raw": line, "name": "", "flags": ""})
    return folders


def _find_special_folder(client: imaplib.IMAP4_SSL, flag: str, fallbacks: tuple[str, ...]) -> str | None:
    folders = _parse_imap_folders(client)
    for f in folders:
        if flag in f.get("flags", "").split() and f.get("name"):
            return f["name"]
    existing = {f.get("name", "") for f in folders}
    for cand in fallbacks:
        if cand in existing:
            return cand
    return None


def _search_uids(
    client: imaplib.IMAP4_SSL,
    imap_host: str,
    folder: str,
    query: str = "",
    from_addr: str = "",
    subject: str = "",
    unread_only: bool = False,
) -> list[bytes]:
    if imap_host == "imap.gmail.com" and (query or from_addr or subject):
        if query.strip().lower() in ("is:failed", "is:unsent", "is:bounced"):
            query = '(from:mailer-daemon OR "Delivery Status Notification" OR "Address not found" OR "Mail Delivery Subsystem")'
        gm_parts = []
        if query:
            gm_parts.append(query)
        if from_addr:
            gm_parts.append(f"from:{from_addr}")
        if subject:
            gm_parts.append(f"subject:{subject}")
        if unread_only:
            gm_parts.append("is:unread")
        raw_query = " ".join(gm_parts).replace('"', '\\"')
        typ, data = client.uid("SEARCH", None, "X-GM-RAW", f'"{raw_query}"')
    else:
        criteria = []
        if unread_only:
            criteria.append("UNSEEN")
        if from_addr:
            criteria.extend(["FROM", f'"{from_addr.replace(chr(34), "")}"'])
        if subject:
            criteria.extend(["SUBJECT", f'"{subject.replace(chr(34), "")}"'])
        if query:
            criteria.extend(["TEXT", f'"{query.replace(chr(34), "")}"'])
        if not criteria:
            criteria = ["ALL"]
        typ, data = client.uid("SEARCH", None, *criteria)

    if typ != "OK":
        raise RuntimeError(f"IMAP search failed in '{folder}'.")
    uids = data[0].split() if data and data[0] else []
    if not uids and query and ":" not in query:
        token = query.strip().lower()
        if re.fullmatch(r"[a-z0-9._-]{4,}", token):
            uids = _fuzzy_fallback_uids(client, token, unread_only=unread_only)
    return uids


def _fuzzy_fallback_uids(client: imaplib.IMAP4_SSL, token: str, unread_only: bool = False) -> list[bytes]:
    """Match misspelled single-word brand/sender queries against recent 250 email headers."""
    try:
        crit = "UNSEEN" if unread_only else "ALL"
        typ, data = client.uid("SEARCH", None, crit)
        if typ != "OK" or not data or not data[0]:
            return []
        recent = data[0].split()[-250:]
        summaries = _fetch_header_summaries(client, recent)
    except Exception:
        return []

    matched = []
    for item in reversed(summaries):
        haystack = f"{item.get('from', '')} {item.get('subject', '')}".lower()
        words = set(re.findall(r"[a-z0-9]{4,}", haystack))
        if any(SequenceMatcher(None, token, w).ratio() >= 0.78 for w in words):
            matched.append(item["uid"].encode("ascii"))
    return matched


def _fetch_header_summaries(client: imaplib.IMAP4_SSL, uids: list[bytes]) -> list[dict]:
    if not uids:
        return []
    summaries = []
    # Batch UID FETCH in chunks of 200 to stay well within IMAP command line limits.
    for idx in range(0, len(uids), 200):
        chunk = uids[idx : idx + 200]
        uid_set = b",".join(chunk).decode("ascii")
        typ, items = client.uid(
            "FETCH",
            uid_set,
            "(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE LIST-UNSUBSCRIBE)])",
        )
        if typ != "OK" or not items:
            continue

        for item in items:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta = item[0].decode("utf-8", errors="replace")
            raw_hdrs = item[1]
            uid_match = re.search(r"UID\s+(\d+)", meta)
            flags_match = re.search(r"FLAGS\s+\(([^)]*)\)", meta)
            uid_str = uid_match.group(1) if uid_match else ""
            flags_str = flags_match.group(1) if flags_match else ""
            msg = BytesParser(policy=policy.default).parsebytes(raw_hdrs)
            summaries.append(
                {
                    "uid": uid_str,
                    "unread": "\\Seen" not in flags_str,
                    "from": _decode_mime_header(msg.get("From")),
                    "to": _decode_mime_header(msg.get("To")),
                    "subject": _decode_mime_header(msg.get("Subject")),
                    "date": _decode_mime_header(msg.get("Date")),
                    "has_unsubscribe": bool(msg.get("List-Unsubscribe")),
                }
            )

    order = {u.decode("ascii"): i for i, u in enumerate(reversed(uids))}
    summaries.sort(key=lambda s: order.get(s["uid"], 999999))
    return summaries


def list_email_folders_tool(args: dict) -> str:
    with _open_imap() as (client, _):
        folders = _parse_imap_folders(client)
        return json.dumps({"folders": folders}, ensure_ascii=False, indent=2)


def list_emails_tool(args: dict) -> str:
    folder = args.get("folder") or "INBOX"
    limit = max(1, min(int(args.get("limit", 10)), 50))
    unread_only = bool(args.get("unread_only", False))

    with _open_imap(folder) as (client, imap_host):
        all_uids = _search_uids(client, imap_host, folder, unread_only=unread_only)
        target_uids = all_uids[-limit:]
        emails = _fetch_header_summaries(client, target_uids)
        return json.dumps(
            {
                "folder": folder,
                "total_matching": len(all_uids),
                "returned": len(emails),
                "emails": emails,
            },
            ensure_ascii=False,
            indent=2,
        )


def search_emails_tool(args: dict) -> str:
    folder = args.get("folder") or "INBOX"
    limit = max(1, min(int(args.get("limit", 10)), 50))
    query = (args.get("query") or "").strip()
    from_addr = (args.get("from_addr") or "").strip()
    subject = (args.get("subject") or "").strip()
    unread_only = bool(args.get("unread_only", False))

    with _open_imap(folder) as (client, imap_host):
        all_uids = _search_uids(
            client,
            imap_host,
            folder,
            query=query,
            from_addr=from_addr,
            subject=subject,
            unread_only=unread_only,
        )
        target_uids = all_uids[-limit:]
        emails = _fetch_header_summaries(client, target_uids)
        return json.dumps(
            {
                "folder": folder,
                "total_matching": len(all_uids),
                "returned": len(emails),
                "emails": emails,
            },
            ensure_ascii=False,
            indent=2,
        )


def scan_emails_tool(args: dict) -> str:
    folder = args.get("folder") or "INBOX"
    query = (args.get("query") or "").strip()
    offset = max(0, int(args.get("offset", 0)))
    limit = max(1, min(int(args.get("limit", 50)), 100))

    with _open_imap(folder) as (client, imap_host):
        all_uids = _search_uids(client, imap_host, folder, query=query)
        # UIDs are oldest-first; reverse so offset=0 starts from newest.
        newest_first = list(reversed(all_uids))
        page_uids = list(reversed(newest_first[offset : offset + limit]))
        emails = _fetch_header_summaries(client, page_uids)
        return json.dumps(
            {
                "folder": folder,
                "total_matching": len(all_uids),
                "offset": offset,
                "returned": len(emails),
                "has_more": (offset + len(emails)) < len(all_uids),
                "emails": emails,
            },
            ensure_ascii=False,
            indent=2,
        )


def analyze_email_senders_tool(args: dict) -> str:
    folder = args.get("folder") or "INBOX"
    query = (args.get("query") or "").strip()
    sample_limit = max(1, min(int(args.get("sample_limit", 300)), 1000))
    top_n = max(1, min(int(args.get("top_n", 30)), 100))

    with _open_imap(folder) as (client, imap_host):
        all_uids = _search_uids(client, imap_host, folder, query=query)
        target_uids = all_uids[-sample_limit:]
        summaries = _fetch_header_summaries(client, target_uids)

    grouped: dict[str, dict] = {}
    for item in summaries:
        raw_from = item.get("from") or "(unknown)"
        addr_match = re.search(r"<([^>]+)>", raw_from)
        key = (addr_match.group(1) if addr_match else raw_from).strip().lower()
        entry = grouped.setdefault(
            key,
            {
                "sender": raw_from,
                "email_key": key,
                "count": 0,
                "unread_count": 0,
                "has_unsubscribe_count": 0,
                "sample_subjects": [],
                "uids": [],
            },
        )
        entry["count"] += 1
        if item.get("unread"):
            entry["unread_count"] += 1
        if item.get("has_unsubscribe"):
            entry["has_unsubscribe_count"] += 1
        subj = item.get("subject") or ""
        if subj and subj not in entry["sample_subjects"] and len(entry["sample_subjects"]) < 3:
            entry["sample_subjects"].append(subj)
        entry["uids"].append(item["uid"])

    ranked = sorted(grouped.values(), key=lambda e: e["count"], reverse=True)[:top_n]
    return json.dumps(
        {
            "folder": folder,
            "total_matching_in_folder": len(all_uids),
            "scanned": len(summaries),
            "unique_senders": len(grouped),
            "top_senders": ranked,
        },
        ensure_ascii=False,
        indent=2,
    )


def _validate_uids(raw_uids) -> list[str]:
    if not isinstance(raw_uids, list) or not raw_uids:
        raise ValueError("'uids' must be a non-empty list of numeric UID strings.")
    if len(raw_uids) > 500:
        raise ValueError("Cannot process more than 500 UIDs in a single call.")
    cleaned = []
    seen = set()
    for u in raw_uids:
        s = str(u).strip()
        if not re.fullmatch(r"\d+", s):
            raise ValueError(f"Invalid numeric UID: {u}")
        if s not in seen:
            seen.add(s)
            cleaned.append(s)
    return cleaned


def trash_emails_tool(args: dict) -> str:
    if args.get("user_confirmed") is not True:
        raise ValueError(
            "Confirmation required: Show the emails/senders/UIDs to be moved to Trash and get explicit "
            "user confirmation before calling trash_emails with user_confirmed=true."
        )
    uids = _validate_uids(args.get("uids"))
    folder = args.get("folder") or "INBOX"

    with _open_imap(folder, readonly=False) as (client, _):
        trash_folder = _find_special_folder(client, "\\Trash", ("[Gmail]/Bin", "[Gmail]/Trash", "Trash"))
        if not trash_folder:
            raise RuntimeError("Could not locate Trash/Bin folder on this IMAP server.")
        if folder.strip().lower() == trash_folder.strip().lower():
            raise ValueError(
                f"Emails in '{trash_folder}' are already in Trash. Use delete_emails_permanently to expunge them."
            )

        quoted_trash = _quote_imap_folder(trash_folder)
        supports_move = "MOVE" in getattr(client, "capabilities", ())
        moved = 0
        for idx in range(0, len(uids), 100):
            uid_set = ",".join(uids[idx : idx + 100])
            if supports_move:
                typ, resp = client.uid("MOVE", uid_set, quoted_trash)
                if typ != "OK":
                    raise RuntimeError(f"UID MOVE failed: {resp}")
            else:
                typ, resp = client.uid("COPY", uid_set, quoted_trash)
                if typ != "OK":
                    raise RuntimeError(f"UID COPY to Trash failed: {resp}")
                client.uid("STORE", uid_set, "+FLAGS.SILENT", r"(\Deleted)")
                client.expunge()
            moved += len(uids[idx : idx + 100])

        return json.dumps(
            {
                "status": "moved_to_trash",
                "source_folder": folder,
                "trash_folder": trash_folder,
                "count": moved,
                "note": "Moved to Trash/Bin (recoverable for 30 days in Gmail).",
            },
            ensure_ascii=False,
            indent=2,
        )


def delete_emails_permanently_tool(args: dict) -> str:
    if args.get("user_confirmed") is not True:
        raise ValueError(
            "Confirmation required: Permanent deletion is irreversible. Show the exact emails/UIDs "
            "and get explicit user confirmation before calling delete_emails_permanently with user_confirmed=true."
        )
    uids = _validate_uids(args.get("uids"))
    requested_folder = (args.get("folder") or "").strip()

    with _open_imap(readonly=False) as (client, imap_host):
        trash_folder = _find_special_folder(client, "\\Trash", ("[Gmail]/Bin", "[Gmail]/Trash", "Trash"))
        spam_folder = _find_special_folder(client, "\\Junk", ("[Gmail]/Spam", "Spam", "Junk"))
        target_folder = requested_folder or trash_folder
        if not target_folder:
            raise RuntimeError("Could not determine target folder for permanent deletion.")

        if imap_host == "imap.gmail.com":
            allowed = {f.lower() for f in (trash_folder, spam_folder) if f}
            if target_folder.lower() not in allowed:
                raise ValueError(
                    f"On Gmail, permanent deletion via IMAP only works in Trash/Bin ('{trash_folder}') or "
                    f"Spam ('{spam_folder}'). Move emails with trash_emails first, then delete from Trash if desired."
                )

        sel_typ, sel_data = client.select(_quote_imap_folder(target_folder), readonly=False)
        if sel_typ != "OK":
            raise RuntimeError(f"Cannot select folder '{target_folder}': {sel_data}")

        deleted = 0
        for idx in range(0, len(uids), 100):
            uid_set = ",".join(uids[idx : idx + 100])
            typ, resp = client.uid("STORE", uid_set, "+FLAGS.SILENT", r"(\Deleted)")
            if typ != "OK":
                raise RuntimeError(f"UID STORE +Deleted failed: {resp}")
            deleted += len(uids[idx : idx + 100])
        exp_typ, exp_resp = client.expunge()
        if exp_typ != "OK":
            raise RuntimeError(f"IMAP EXPUNGE failed: {exp_resp}")

        return json.dumps(
            {
                "status": "permanently_deleted",
                "folder": target_folder,
                "count": deleted,
            },
            ensure_ascii=False,
            indent=2,
        )


def _extract_body_and_attachments(msg) -> tuple[str, list[dict], list[dict]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disp = str(part.get("Content-Disposition") or "").lower()
            ctype = part.get_content_type()
            filename = _decode_mime_header(part.get_filename())
            payload = part.get_payload(decode=True) or b""

            if "attachment" in disp or filename:
                attachments.append(
                    {
                        "filename": filename or "(unnamed)",
                        "content_type": ctype,
                        "size_bytes": len(payload),
                    }
                )
                continue

            text = _decode_bytes(payload, part.get_content_charset())
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True) or b""
        text = _decode_bytes(payload, msg.get_content_charset())
        if msg.get_content_type() == "text/html":
            html_parts.append(text)
        else:
            plain_parts.append(text)

    links: list[dict] = []
    html_text = ""
    if html_parts:
        parser = _HTMLTextExtractor()
        try:
            parser.feed("\n".join(html_parts))
            parser.close()
        except Exception:
            pass
        html_text = parser.get_text()
        links = parser.get_links()

    if plain_parts:
        body = "\n".join(plain_parts).strip()
        if not links:
            for url in re.findall(r"https?://[^\s<>\"')]+", body):
                if all(item["url"] != url for item in links) and len(links) < 40:
                    links.append({"text": "", "url": url})
    elif html_text:
        body = html_text
    else:
        body = ""

    return body, attachments, links


def read_email_tool(args: dict) -> str:
    uid = str(args.get("uid") or "").strip()
    if not re.fullmatch(r"\d+", uid):
        raise ValueError("'uid' must be a numeric email UID.")
    folder = args.get("folder") or "INBOX"
    max_chars = max(500, min(int(args.get("max_chars", 15000)), 100000))

    with _open_imap(folder) as (client, _):
        typ, items = client.uid("FETCH", uid, "(FLAGS BODY.PEEK[])")
        if typ != "OK" or not items:
            raise RuntimeError(f"Email UID {uid} not found in '{folder}'.")
        raw_bytes = None
        flags_str = ""
        for item in items:
            if isinstance(item, tuple) and len(item) >= 2:
                meta = item[0].decode("utf-8", errors="replace")
                m = re.search(r"FLAGS\s+\(([^)]*)\)", meta)
                if m:
                    flags_str = m.group(1)
                raw_bytes = item[1]
                break
        if raw_bytes is None:
            raise RuntimeError(f"Email UID {uid} body could not be fetched.")

        msg = BytesParser(policy=policy.default).parsebytes(raw_bytes)
        body, attachments, links = _extract_body_and_attachments(msg)

        if links:
            cache_path = os.path.expanduser("~/.gemini/tmp/email_links_cache.json")
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            try:
                with open(cache_path, "r", encoding="utf-8") as cf:
                    cache = json.load(cf)
                if not isinstance(cache, dict):
                    cache = {}
            except Exception:
                cache = {}
            indexed_links = []
            for idx, lnk in enumerate(links):
                full_url = lnk["url"]
                ref = f"email_link://{uid}/{idx}"
                cache[f"{uid}/{idx}"] = full_url
                item = {"text": lnk["text"]}
                if len(full_url) > 180:
                    item["domain"] = urllib.parse.urlparse(full_url).netloc
                    item["url"] = ref
                    body = body.replace(full_url, ref)
                else:
                    item["url"] = full_url
                indexed_links.append(item)
            links = indexed_links
            if len(cache) > 200:
                for old_k in list(cache.keys())[: len(cache) - 200]:
                    cache.pop(old_k, None)
            try:
                with open(cache_path, "w", encoding="utf-8") as cf:
                    json.dump(cache, cf, ensure_ascii=False)
            except Exception:
                pass

        truncated = len(body) > max_chars
        if truncated:
            body = body[:max_chars] + "\n...[truncated]"

        return json.dumps(
            {
                "uid": uid,
                "folder": folder,
                "unread": "\\Seen" not in flags_str,
                "from": _decode_mime_header(msg.get("From")),
                "to": _decode_mime_header(msg.get("To")),
                "cc": _decode_mime_header(msg.get("Cc")),
                "date": _decode_mime_header(msg.get("Date")),
                "subject": _decode_mime_header(msg.get("Subject")),
                "body": body,
                "truncated": truncated,
                "links": links,
                "attachments": attachments,
            },
            ensure_ascii=False,
            indent=2,
        )


TOOL_HANDLERS = {
    "send_email": send_email_tool,
    "list_email_folders": list_email_folders_tool,
    "list_emails": list_emails_tool,
    "search_emails": search_emails_tool,
    "read_email": read_email_tool,
    "scan_emails": scan_emails_tool,
    "analyze_email_senders": analyze_email_senders_tool,
    "trash_emails": trash_emails_tool,
    "delete_emails_permanently": delete_emails_permanently_tool,
}


def send_json(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            send_json(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            if rid is not None:
                send_json({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            send_json({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            try:
                handler = TOOL_HANDLERS.get(tname)
                if handler is None:
                    raise ValueError(f"Unknown tool: {tname}")
                result_text = handler(targs)
                send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {"content": [{"type": "text", "text": result_text}]},
                    }
                )
            except Exception as exc:
                send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "content": [{"type": "text", "text": f"Error: {exc}"}],
                            "isError": True,
                        },
                    }
                )
        elif rid is not None:
            send_json(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
