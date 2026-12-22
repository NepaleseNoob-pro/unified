#!/usr/bin/env python3
"""Stdio MCP server providing Chromium browser automation via Selenium in Termux."""

import atexit
import base64
from datetime import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse

from selenium import webdriver
from selenium.common.exceptions import (
    InvalidElementStateException,
    NoAlertPresentException,
    StaleElementReferenceException,
    TimeoutException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select

SERVER_INFO = {"name": "browser-mcp-server", "version": "1.0.0"}

DEFAULT_CHROMEDRIVER = os.environ.get(
    "CHROMEDRIVER_PATH", "/data/data/com.termux/files/usr/bin/chromedriver"
)
DEFAULT_HEADLESS_BIN = os.environ.get(
    "CHROME_HEADLESS_PATH", "/data/data/com.termux/files/usr/bin/headless_shell"
)
DEFAULT_BROWSER_BIN = os.environ.get(
    "CHROME_BIN_PATH", "/data/data/com.termux/files/usr/bin/chromium-browser"
)
SCREENSHOT_DIR = os.path.expanduser("~/.gemini/tmp/browser-screenshots")
DEFAULT_PROFILE_DIR = os.environ.get(
    "BROWSER_PROFILE_DIR", os.path.expanduser("~/.gemini/browser-profile")
)

_driver: webdriver.Chrome | None = None

TOOLS = [
    {
        "name": "browser_navigate",
        "description": (
            "Open an http(s) URL (or a short 'email_link://<uid>/<idx>' ref from read_email for long tracking URLs) "
            "in Chromium and return the final URL, page title, and a visible text preview."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Target http(s):// URL or email_link://<uid>/<idx> ref."},
                "wait_seconds": {
                    "type": "number",
                    "default": 1.5,
                    "description": "Seconds to wait after load for dynamic JS content (0-15).",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "browser_get_text",
        "description": "Extract visible text from the current page or a specific CSS selector.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "selector": {
                    "type": "string",
                    "default": "",
                    "description": "Optional CSS selector; defaults to entire page body.",
                },
                "max_chars": {
                    "type": "integer",
                    "default": 15000,
                    "description": "Maximum characters to return.",
                },
            },
        },
    },
    {
        "name": "browser_get_links",
        "description": (
            "List clickable links and buttons (tag, text, selector, href) on the current page, optionally filtered by substring. "
            "To click a returned item, pass its 'selector' or 'text' to browser_click (never guess nth-of-type)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "filter_text": {
                    "type": "string",
                    "default": "",
                    "description": "Optional case-insensitive filter on visible text or href.",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "description": "Maximum number of clickable elements to return (1-200).",
                },
            },
        },
    },
    {
        "name": "browser_get_inputs",
        "description": "List visible form inputs, textareas, and selects on the current page with their CSS selectors, types, names, and placeholders.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "description": "Maximum number of form fields to return (1-100).",
                },
            },
        },
    },
    {
        "name": "browser_click",
        "description": (
            "Click an element by visible 'text' (recommended for buttons/links, e.g. text='SIGN UP TO APPLY') "
            "or by exact 'selector' from browser_get_links. Returns updated URL, title, page preview, and active dialog text."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "default": "", "description": "CSS selector or XPath expression."},
                "text": {"type": "string", "default": "", "description": "Visible text of a link/button to click if selector is empty."},
                "by": {"type": "string", "default": "css", "description": "Optional: 'css' or 'xpath' (auto-detected if omitted)."},
            },
        },
    },
    {
        "name": "browser_type",
        "description": (
            "Type text into an input, textarea, select, file upload, or date-picker element. "
            "Pass the exact 'selector' from browser_get_inputs (or 'label' like 'First Name')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "default": "", "description": "CSS selector or XPath from browser_get_inputs."},
                "label": {"type": "string", "default": "", "description": "Optional visible field label/placeholder if selector is unknown."},
                "text": {"type": "string", "description": "Text or local file path (for type='file') to enter."},
                "clear": {"type": "boolean", "default": True, "description": "Clear existing value before typing."},
                "press_enter": {"type": "boolean", "default": False, "description": "Press Enter after typing."},
                "by": {"type": "string", "default": "css", "description": "Optional: 'css' or 'xpath' (auto-detected if omitted)."},
            },
            "required": ["text"],
        },
    },
    {
        "name": "browser_screenshot",
        "description": "Capture a PNG screenshot of the current page and return the saved file path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": "", "description": "Optional output PNG path."},
                "full_page": {"type": "boolean", "default": False, "description": "Capture full scrollable page via CDP."},
            },
        },
    },
    {
        "name": "browser_eval_js",
        "description": "Execute JavaScript in the current page context and return the JSON-serialized result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "JavaScript code to execute (use 'return ...' to return a value)."},
            },
            "required": ["script"],
        },
    },
    {
        "name": "browser_back",
        "description": "Navigate back one step in browser history.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "browser_info",
        "description": "Get current browser session status, URL, and page title.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "browser_close",
        "description": "Close the Chromium browser session and free resources.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "browser_login_interactive",
        "description": (
            "ONLY when the user explicitly asks to log in manually: open visible Termux:X11 Chromium "
            "using the shared persistent profile (~/.gemini/browser-profile), wait for the user to finish "
            "login/2FA/verification themselves (never auto-solving CAPTCHAs or typing passwords), auto-close "
            "the visible window once login is detected, and leave cookies saved for headless browsing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Login page http(s):// URL to open."},
                "timeout_seconds": {
                    "type": "integer",
                    "default": 180,
                    "description": "Max seconds to wait for user login before closing (15-300).",
                },
                "success_url_pattern": {
                    "type": "string",
                    "default": "",
                    "description": "Optional regex matching the post-login URL.",
                },
                "success_cookie_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional cookie names whose presence indicates login succeeded.",
                },
                "success_selector": {
                    "type": "string",
                    "default": "",
                    "description": "Optional CSS selector visible only after login.",
                },
            },
            "required": ["url"],
        },
    },
]


def _close_driver() -> None:
    global _driver
    if _driver is not None:
        try:
            _driver.quit()
        except Exception:
            pass
        _driver = None


atexit.register(_close_driver)


def _handle_signal(_signum, _frame) -> None:
    _close_driver()
    sys.exit(0)


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def _ensure_profile_dir() -> str:
    profile_dir = os.path.abspath(os.path.expanduser(DEFAULT_PROFILE_DIR))
    os.makedirs(profile_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass
    return profile_dir


def _ensure_driver() -> webdriver.Chrome:
    global _driver
    if _driver is not None:
        try:
            _ = _driver.current_url
            return _driver
        except WebDriverException:
            _close_driver()

    headless = os.environ.get("BROWSER_HEADLESS", "1").strip() != "0"
    profile_dir = _ensure_profile_dir()
    opts = Options()
    # Use full chromium-browser in both modes: Chromium 158 headless_shell hangs with --user-data-dir.
    opts.binary_location = DEFAULT_BROWSER_BIN
    if headless or not os.environ.get("DISPLAY"):
        opts.add_argument("--headless=new")

    opts.add_argument(f"--user-data-dir={profile_dir}")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1280,900")

    service = Service(DEFAULT_CHROMEDRIVER)
    try:
        drv = webdriver.Chrome(service=service, options=opts)
    except WebDriverException as exc:
        msg = str(exc)
        if "in use" in msg.lower() or "lock" in msg.lower():
            raise RuntimeError(
                f"Browser profile '{profile_dir}' is currently locked by another Chromium/browser-login window. "
                "Close that window first (or call browser_close) and retry."
            ) from exc
        raise
    drv.set_page_load_timeout(30)
    drv.implicitly_wait(3)
    _driver = drv
    return _driver


def _require_loaded_page(drv: webdriver.Chrome) -> None:
    cur = (drv.current_url or "").strip()
    if not cur or cur.startswith(("data:", "about:blank")):
        raise RuntimeError(
            f"No webpage is loaded yet (current URL is '{cur or 'empty'}'). "
            "Call browser_navigate(url='https://...') first before inspecting or interacting with the page."
        )


def _xpath_literal(s: str) -> str:
    if "'" not in s:
        return f"'{s}'"
    if '"' not in s:
        return f'"{s}"'
    parts = s.split("'")
    return "concat(" + ", \"'\", ".join(f"'{p}'" for p in parts) + ")"


def _by_mode(by: str, selector: str = "") -> str:
    if by == "xpath" or selector.lstrip().startswith(("/", "(//")):
        return By.XPATH
    return By.CSS_SELECTOR


def _visible_dialog_text(drv: webdriver.Chrome, max_chars: int = 2500) -> str:
    try:
        texts = drv.execute_script(
            "return Array.from(document.querySelectorAll('[role=\"dialog\"], [aria-modal=\"true\"], .ant-modal-content, dialog[open]'))"
            ".filter(el => el.offsetParent !== null || getComputedStyle(el).display !== 'none')"
            ".map(el => (el.innerText || '').trim())"
            ".filter(Boolean);"
        ) or []
    except WebDriverException:
        return ""
    if not texts:
        return ""
    joined = "\n---\n".join(dict.fromkeys(texts))
    return joined[:max_chars] + ("\n...[truncated]" if len(joined) > max_chars else "")


def _check_js_alert(drv: webdriver.Chrome) -> str:
    try:
        alert = drv.switch_to.alert
        txt = alert.text or ""
        alert.accept()
        return txt
    except (NoAlertPresentException, WebDriverException):
        return ""


def _page_text(drv: webdriver.Chrome, selector: str = "", max_chars: int = 15000) -> tuple[str, bool]:
    try:
        if selector:
            el = drv.find_element(_by_mode("css", selector), selector)
            text = el.text or ""
        else:
            text = drv.execute_script("return document.body ? document.body.innerText : '';") or ""
    except WebDriverException:
        text = ""
    text = text.strip()
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + "\n...[truncated]"
    return text, truncated


def _resolve_email_link_ref(url: str) -> str:
    cache_path = os.path.expanduser("~/.gemini/tmp/email_links_cache.json")
    try:
        with open(cache_path, "r", encoding="utf-8") as cf:
            cache = json.load(cf)
        if not isinstance(cache, dict):
            cache = {}
    except Exception:
        cache = {}

    if url.startswith("email_link://"):
        key = url[len("email_link://") :].strip("/")
        resolved = cache.get(key)
        if not resolved:
            raise ValueError(f"Email link reference '{url}' not found. Call read_email first.")
        return resolved

    # Also auto-recover if an LLM copied a truncated prefix (>= 80 chars) of a cached long tracking URL.
    if len(url) >= 80 and url.startswith(("http://", "https://")):
        for full_url in cache.values():
            if isinstance(full_url, str) and len(full_url) > len(url) and full_url.startswith(url):
                return full_url
    return url


def browser_navigate_tool(args: dict) -> str:
    url = _resolve_email_link_ref(str(args.get("url") or "").strip())
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL must be a valid http:// or https:// address.")

    try:
        wait_s = max(0.0, min(float(args.get("wait_seconds", 1.5)), 15.0))
    except (TypeError, ValueError):
        wait_s = 1.5

    drv = _ensure_driver()
    timed_out = False
    try:
        drv.get(url)
    except TimeoutException:
        timed_out = True
        try:
            drv.execute_script("window.stop();")
        except WebDriverException:
            pass
    except UnexpectedAlertPresentException:
        _check_js_alert(drv)

    if wait_s > 0:
        time.sleep(wait_s)
    alert_text = _check_js_alert(drv)
    dialog_text = _visible_dialog_text(drv)
    preview, truncated = _page_text(drv, max_chars=4000)
    resp = {
        "url": drv.current_url,
        "title": drv.title,
        "text_preview": preview,
        "preview_truncated": truncated,
    }
    if timed_out:
        resp["timed_out"] = True
    if alert_text:
        resp["alert_text"] = alert_text
    if dialog_text:
        resp["dialog_text"] = dialog_text
    return json.dumps(resp, ensure_ascii=False, indent=2)


def browser_get_text_tool(args: dict) -> str:
    drv = _ensure_driver()
    _require_loaded_page(drv)
    selector = (args.get("selector") or "").strip()
    max_chars = max(500, min(int(args.get("max_chars", 15000)), 100000))
    text, truncated = _page_text(drv, selector=selector, max_chars=max_chars)
    return json.dumps(
        {
            "url": drv.current_url,
            "title": drv.title,
            "selector": selector or "body",
            "text": text,
            "truncated": truncated,
        },
        ensure_ascii=False,
        indent=2,
    )


def browser_get_links_tool(args: dict) -> str:
    drv = _ensure_driver()
    _require_loaded_page(drv)
    flt = (args.get("filter_text") or "").strip().lower()
    limit = max(1, min(int(args.get("limit", 50)), 200))
    raw_items = drv.execute_script(
        "const els = Array.from(document.querySelectorAll('a[href], button, [role=\"button\"], input[type=\"submit\"], input[type=\"button\"]'));"
        "return els.map(el => {"
        "  const tag = el.tagName.toLowerCase();"
        "  const text = (el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ');"
        "  const href = el.getAttribute('href') || '';"
        "  const fullHref = el.href || '';"
        "  let sel = '';"
        "  if (el.id) { sel = '#' + el.id; }"
        "  else if (tag === 'a' && href) { sel = `a[href=\"${href.replace(/\"/g, '\\\\\"')}\"]`; }"
        "  else if (text) {"
        "    const safe = text.slice(0, 60).replace(/\"/g, '');"
        "    sel = `//${tag}[contains(normalize-space(.), \"${safe}\")]`;"
        "  }"
        "  const visible = !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);"
        "  return {tag, text, href: fullHref, selector: sel, visible};"
        "});"
    ) or []
    filtered = []
    for item in raw_items:
        txt = item.get("text", "")
        href = item.get("href", "")
        if flt and flt not in txt.lower() and flt not in href.lower():
            continue
        if not txt and not href:
            continue
        entry = {"tag": item.get("tag", "a"), "text": txt[:160]}
        if item.get("selector"):
            entry["selector"] = item["selector"]
        if href:
            entry["href"] = href
        if item.get("visible") is False:
            entry["visible"] = False
        filtered.append(entry)
        if len(filtered) >= limit:
            break
    resp = {"url": drv.current_url, "count": len(filtered), "links": filtered}
    if flt and not filtered:
        sample = []
        for item in raw_items:
            txt = item.get("text", "")
            href = item.get("href", "")
            if not txt and not href:
                continue
            if item.get("visible") is False:
                continue
            entry = {"tag": item.get("tag", "a"), "text": txt[:160]}
            if item.get("selector"):
                entry["selector"] = item["selector"]
            if href:
                entry["href"] = href
            sample.append(entry)
            if len(sample) >= 15:
                break
        if sample:
            resp["note"] = f"No items matched filter '{flt}'. Showing visible clickable items on page instead:"
            resp["available_items"] = sample
    return json.dumps(resp, ensure_ascii=False, indent=2)


def _inspect_visible_inputs(drv: webdriver.Chrome, limit: int = 50) -> list[dict]:
    return drv.execute_script(
        "const all = Array.from(document.querySelectorAll('input, textarea, select'));"
        "const visible = all.filter(el => (el.getAttribute('type') || '').toLowerCase() !== 'hidden');"
        "return visible.slice(0, arguments[0]).map(el => {"
        "const tag = el.tagName.toLowerCase();"
        "const id = el.id || '';"
        "const name = el.getAttribute('name') || '';"
        "let sel = '';"
        "if (id && id.length <= 24 && !id.startsWith('input-v-') && document.querySelectorAll('[id=\"' + id.replace(/\"/g, '\\\\\"') + '\"]').length === 1) {"
        "  sel = '#' + id;"
        "} else if (name && document.querySelectorAll(tag + '[name=\"' + name.replace(/\"/g, '\\\\\"') + '\"]').length === 1) {"
        "  sel = `${tag}[name=\"${name}\"]`;"
        "} else {"
        "  const idx = Array.from(document.querySelectorAll(tag)).indexOf(el) + 1;"
        "  sel = `(//${tag})[${idx}]`;"
        "}"
        "let label = '';"
        "if (id) { const lbl = document.querySelector(`label[for=\"${id.replace(/\"/g, '\\\\\"')}\"]`); if (lbl) label = (lbl.innerText || '').trim(); }"
        "if (!label && el.closest('label')) { label = (el.closest('label').innerText || '').trim(); }"
        "if (!label && el.parentElement) {"
        "  const prev = el.parentElement.previousElementSibling;"
        "  if (prev && (prev.innerText || '').trim().length <= 80) label = prev.innerText.trim();"
        "}"
        "const item = {"
        "  tag, type: el.getAttribute('type') || '', name, id,"
        "  label: label.replace(/\\s+/g, ' ').slice(0, 80),"
        "  placeholder: el.getAttribute('placeholder') || '',"
        "  aria_label: el.getAttribute('aria-label') || '',"
        "  value: (el.value || '').slice(0, 120),"
        "  readonly: !!el.readOnly,"
        "  required: !!el.required,"
        "  selector: sel"
        "};"
        "if (tag === 'select') {"
        "  item.options = Array.from(el.options).slice(0, 25).map(o => (o.text || '').trim()).filter(Boolean);"
        "}"
        "return item;"
        "});",
        limit,
    ) or []


def browser_get_inputs_tool(args: dict) -> str:
    drv = _ensure_driver()
    _require_loaded_page(drv)
    try:
        limit = max(1, min(int(args.get("limit", 50)), 100))
    except (TypeError, ValueError):
        limit = 50
    try:
        fields = _inspect_visible_inputs(drv, limit)
    except WebDriverException as exc:
        raise RuntimeError(f"Failed to inspect form inputs: {exc}") from exc
    return json.dumps({"url": drv.current_url, "count": len(fields), "inputs": fields}, ensure_ascii=False, indent=2)


def _find_clickable(drv: webdriver.Chrome, selector: str, text: str, by: str):
    if by == "text" and text:
        selector = ""
    if selector:
        matches = drv.find_elements(_by_mode(by, selector), selector)
        if not matches and "text()" in selector:
            m_txt = re.search(r"text\(\)\s*=\s*['\"]([^'\"]+)['\"]", selector)
            if m_txt:
                text = m_txt.group(1)
                selector = ""
        if selector:
            if not matches:
                raise RuntimeError(f"Element not found for selector: {selector}")
            return next((m for m in matches if m.is_displayed()), matches[0])
    if text:
        lit = _xpath_literal(text)
        xpath = (
            f"//a[contains(normalize-space(.), {lit})] | "
            f"//button[contains(normalize-space(.), {lit})] | "
            f"//*[@role='button' and contains(normalize-space(.), {lit})] | "
            f"//input[(@type='submit' or @type='button') and contains(@value, {lit})]"
        )
        matches = drv.find_elements(By.XPATH, xpath)
        if not matches:
            raise RuntimeError(f"No clickable element found with text: {text}")
        return next((m for m in matches if m.is_displayed()), matches[0])
    raise ValueError("Provide either 'selector' or 'text' to click.")


_SUBMIT_INTENT_RE = re.compile(
    r"\b(submit|send|apply|btn-submit|postuler|solliciteer|bewerben|enviar|confirm)\b",
    re.I,
)
_CONFIRMATION_PATTERNS = [
    re.compile(p, re.I)
    for p in (
        r"thank you for (?:applying|your application)",
        r"thanks for applying",
        r"application (?:has been |was )?(?:received|submitted|sent|confirmed)",
        r"we(?:'ve| have) received your (?:application|cv|resume)",
        r"successfully (?:submitted|applied)",
        r"your application is (?:in|complete|submitted)",
        r"you(?:'ve| have) applied",
        r"already applied",
        r"merci pour votre candidature",
        r"candidature (?:a été |bien )?(?:envoyée|reçue)",
        r"bedankt voor (?:je|uw) sollicitatie",
        r"sollicitatie (?:is )?ontvangen",
        r"vielen dank für (?:ihre|deine) bewerbung",
        r"bewerbung (?:wurde |ist )?(?:eingegangen|erhalten|gesendet|abgeschickt)",
        r"gracias por (?:tu |su )?(?:solicitud|postulación|aplicar)",
    )
]
_CONFIRM_URL_RE = re.compile(
    r"/(?:thanks|thank[-_]?you|confirmation|confirmed|submitted|success|applied|done)(?:[/?#]|$)",
    re.I,
)
_CHALLENGE_PATTERNS = [
    re.compile(p, re.I)
    for p in (
        r"verify you are human",
        r"sicherheitsprüfung",
        r"just a moment\.\.\.",
        r"performing security verification",
        r"\brecaptcha\b",
        r"\bhcaptcha\b",
        r"cloudflare turnstile",
        r"complete the captcha",
    )
]


def _is_submit_like_click(selector: str, text: str, clicked_meta: str) -> bool:
    combined = f"{selector} {text} {clicked_meta}"
    return bool(_SUBMIT_INTENT_RE.search(combined))


def _collect_dom_validation(drv: webdriver.Chrome) -> tuple[list[str], int, list[str]]:
    try:
        res = drv.execute_script(
            """
            const errSelectors = [
              '[id^="error-"]',
              '[role="alert"]',
              '.error',
              '.error-message',
              '.invalid-feedback',
              '.field-error',
              '[class*="errorMessage"]',
              '[class*="validationError"]',
              '[aria-invalid="true"]'
            ];
            const msgs = [];
            for (const sel of errSelectors) {
              for (const el of document.querySelectorAll(sel)) {
                if (el.offsetParent === null) continue;
                const t = (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ');
                if (t && t.length >= 3 && t.length <= 220 && !msgs.includes(t)) {
                  msgs.push(t);
                }
                if (msgs.length >= 8) break;
              }
              if (msgs.length >= 8) break;
            }
            const invalidFields = [];
            let invalidCount = 0;
            try {
              const bad = Array.from(document.querySelectorAll('form :invalid'));
              invalidCount = bad.length;
              for (const el of bad.slice(0, 8)) {
                const tag = (el.tagName || '').toLowerCase();
                if (tag === 'fieldset' || tag === 'form') continue;
                const id = el.id ? '#' + el.id : '';
                const name = el.getAttribute('name') || '';
                const sel = id || (name ? `${tag}[name="${name}"]` : tag);
                const ftype = el.getAttribute('type') || tag;
                let lbl = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
                if (!lbl && el.id) {
                  const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                  if (l) lbl = (l.innerText || '').trim();
                }
                if (!lbl && el.closest('label')) {
                  lbl = (el.closest('label').innerText || '').trim();
                }
                lbl = lbl.replace(/\\s+/g, ' ').slice(0, 60);
                const vm = (el.validationMessage || '').replace(/\\s+/g, ' ').slice(0, 80);
                const hidden = el.offsetParent === null ? ' [hidden]' : '';
                invalidFields.push(`${sel} (${ftype}${lbl ? ': ' + lbl : ''})${hidden}${vm ? ' -> ' + vm : ''}`);
              }
            } catch (e) {}
            return { errors: msgs, invalid_count: invalidCount, invalid_fields: invalidFields };
            """
        ) or {}
        errs = [str(x) for x in (res.get("errors") or [])][:8]
        inv = int(res.get("invalid_count") or 0)
        inv_fields = [str(x) for x in (res.get("invalid_fields") or [])][:8]
        return errs, inv, inv_fields
    except WebDriverException:
        return [], 0, []


def _evaluate_submit_outcome(
    before_url: str,
    after_url: str,
    body_text: str,
    dialog_text: str,
    alert_text: str,
    dom_errors: list[str],
    dom_invalid_count: int,
    invalid_fields: list[str] | None = None,
) -> dict:
    haystack = "\n".join(x for x in (alert_text, dialog_text, body_text) if x)
    url_changed = after_url != before_url
    confirm_match = ""
    for pat in _CONFIRMATION_PATTERNS:
        m = pat.search(haystack)
        if m:
            confirm_match = m.group(0)
            break

    url_confirm = url_changed and bool(_CONFIRM_URL_RE.search(after_url))
    challenge_match = ""
    for pat in _CHALLENGE_PATTERNS:
        m = pat.search(haystack)
        if m:
            challenge_match = m.group(0)
            break

    if confirm_match or url_confirm:
        status = "CONFIRMED"
    elif challenge_match:
        status = "BLOCKED_CHALLENGE"
    elif dom_errors or dom_invalid_count > 0:
        status = "FAILED_VALIDATION"
    else:
        status = "UNVERIFIED"

    return {
        "application_status": status,
        "url_changed": url_changed,
        "confirmation_match": confirm_match or ("url_pattern" if url_confirm else ""),
        "challenge_match": challenge_match,
        "validation_errors": dom_errors,
        "invalid_field_count": dom_invalid_count,
        "invalid_fields": invalid_fields or [],
    }


def browser_click_tool(args: dict) -> str:
    drv = _ensure_driver()
    _require_loaded_page(drv)
    selector = (args.get("selector") or "").strip()
    text = (args.get("text") or "").strip()
    by = (args.get("by") or "css").strip().lower()
    before_handles = list(drv.window_handles)
    before_url = drv.current_url
    clicked_meta = ""

    for attempt in range(2):
        el = _find_clickable(drv, selector, text, by)
        try:
            clicked_meta = str(
                drv.execute_script(
                    "const e=arguments[0]; return [e.tagName,e.type||'',e.id||'',e.name||'',"
                    "e.getAttribute('value')||'',e.getAttribute('aria-label')||'',"
                    "(e.innerText||'').slice(0,80)].join(' ');",
                    el,
                )
                or ""
            )
            drv.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
            try:
                el.click()
            except WebDriverException:
                drv.execute_script("arguments[0].click();", el)
            break
        except StaleElementReferenceException:
            if attempt == 1:
                raise
            time.sleep(0.3)
        except UnexpectedAlertPresentException:
            break

    is_submit = _is_submit_like_click(selector, text, clicked_meta)
    switched_tab = False
    outcome = None
    alert_text = ""
    dialog_text = ""

    if is_submit:
        # Poll up to ~4.2s so AJAX form submissions can settle before reporting status.
        for delay in (1.2, 1.5, 1.5):
            time.sleep(delay)
            try:
                after_handles = list(drv.window_handles)
                new_handles = [h for h in after_handles if h not in before_handles]
                if new_handles:
                    drv.switch_to.window(new_handles[-1])
                    switched_tab = True
            except WebDriverException:
                pass
            alert_text = _check_js_alert(drv)
            dialog_text = _visible_dialog_text(drv)
            full_text, _ = _page_text(drv, max_chars=12000)
            dom_errors, inv_count, inv_fields = _collect_dom_validation(drv)
            outcome = _evaluate_submit_outcome(
                before_url=before_url,
                after_url=drv.current_url,
                body_text=full_text,
                dialog_text=dialog_text,
                alert_text=alert_text,
                dom_errors=dom_errors,
                dom_invalid_count=inv_count,
                invalid_fields=inv_fields,
            )
            if outcome["application_status"] in ("CONFIRMED", "BLOCKED_CHALLENGE", "FAILED_VALIDATION"):
                break
    else:
        time.sleep(1.2)
        try:
            after_handles = list(drv.window_handles)
            new_handles = [h for h in after_handles if h not in before_handles]
            if new_handles:
                drv.switch_to.window(new_handles[-1])
                switched_tab = True
                time.sleep(1.5)
            elif drv.current_url != before_url:
                time.sleep(1.8)
        except WebDriverException:
            pass
        alert_text = _check_js_alert(drv)
        dialog_text = _visible_dialog_text(drv)

    preview, truncated = _page_text(drv, max_chars=2500)
    resp = {
        "clicked": True,
        "url": drv.current_url,
        "title": drv.title,
    }
    if outcome is not None:
        resp["submit_verification"] = outcome
    if switched_tab:
        resp["switched_to_new_tab"] = True
    if alert_text:
        resp["alert_text"] = alert_text
    if dialog_text:
        resp["dialog_text"] = dialog_text
    resp["text_preview"] = preview
    resp["preview_truncated"] = truncated
    return json.dumps(resp, ensure_ascii=False, indent=2)


def _parse_date_parts(raw: str) -> tuple[str, str, str] | None:
    s = " ".join(raw.strip().split())
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            dt = datetime.strptime(s, fmt)
            return str(dt.year), dt.strftime("%b"), str(dt.day)
        except ValueError:
            continue
    return None


def _fill_readonly_input(drv: webdriver.Chrome, el, text: str) -> bool:
    parts = _parse_date_parts(text)
    if parts:
        year_str, month_abbr, day_str = parts
        try:
            drv.execute_script("arguments[0].click();", el)
            time.sleep(0.6)
            if drv.find_elements(By.CSS_SELECTOR, ".v-date-picker"):
                yr_btns = drv.find_elements(By.CSS_SELECTOR, ".v-date-picker-controls__only-year-btn")
                if yr_btns:
                    drv.execute_script("arguments[0].click();", yr_btns[0])
                    time.sleep(0.4)
                    y_btn = drv.find_element(By.XPATH, f"//div[contains(@class,'v-date-picker')]//button[normalize-space(.)='{year_str}']")
                    drv.execute_script("arguments[0].click();", y_btn)
                    time.sleep(0.4)
                mo_btns = drv.find_elements(By.CSS_SELECTOR, ".v-date-picker-controls__only-month-btn")
                if mo_btns:
                    drv.execute_script("arguments[0].click();", mo_btns[0])
                    time.sleep(0.4)
                    m_btn = drv.find_element(By.XPATH, f"//div[contains(@class,'v-date-picker')]//button[normalize-space(.)='{month_abbr}']")
                    drv.execute_script("arguments[0].click();", m_btn)
                    time.sleep(0.4)
                d_btn = drv.find_element(
                    By.XPATH,
                    f"//div[contains(@class,'v-date-picker')]//button[contains(@class,'v-date-picker-month__day-btn') and normalize-space(.)='{day_str}']",
                )
                drv.execute_script("arguments[0].click();", d_btn)
                time.sleep(0.4)
                return True
        except Exception:
            pass
    drv.execute_script(
        "arguments[0].removeAttribute('readonly');"
        "const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;"
        "setter.call(arguments[0], arguments[1]);"
        "arguments[0].dispatchEvent(new Event('input', {bubbles:true}));"
        "arguments[0].dispatchEvent(new Event('change', {bubbles:true}));",
        el,
        text,
    )
    return True


def _resolve_input_by_label(drv: webdriver.Chrome, hint: str):
    """Match an input by label/placeholder/name when selector is missing or guessed."""
    try:
        fields = _inspect_visible_inputs(drv, 50)
    except WebDriverException:
        return None, []
    # Extract clean words from selector/label hints like 'input[name="first_name"]' -> 'first name'
    cleaned = re.sub(r"^(?:input|textarea|select)\s*\[[^\]]*=\s*['\"]?|['\"]?\]$", "", hint).strip()
    tokens = [t for t in re.findall(r"[a-z0-9]+", cleaned.lower()) if t not in ("input", "name", "id", "type", "text")]
    if not tokens:
        return None, fields
    needle = " ".join(tokens)
    for f in fields:
        hay = " ".join([f.get("label", ""), f.get("placeholder", ""), f.get("aria_label", ""), f.get("name", "")]).lower()
        hay_norm = " ".join(re.findall(r"[a-z0-9]+", hay))
        if needle in hay_norm or all(tok in hay_norm for tok in tokens):
            sel = f.get("selector", "")
            if sel:
                ms = drv.find_elements(_by_mode("css", sel), sel)
                if ms:
                    return next((m for m in ms if m.is_displayed()), ms[0]), fields
    return None, fields


def browser_type_tool(args: dict) -> str:
    drv = _ensure_driver()
    _require_loaded_page(drv)
    selector = (args.get("selector") or "").strip()
    label_hint = (args.get("label") or "").strip()
    text = str(args.get("text") if args.get("text") is not None else "")
    if not selector and not label_hint:
        raise ValueError("Provide 'selector' (from browser_get_inputs) or 'label'.")
    by = (args.get("by") or "css").strip().lower()
    matches = drv.find_elements(_by_mode(by, selector), selector) if selector else []
    if matches:
        el = next((m for m in matches if m.is_displayed()), matches[0])
    else:
        el, avail = _resolve_input_by_label(drv, label_hint or selector)
        if el is None:
            summary = ", ".join(f"{f.get('label') or f.get('placeholder') or f.get('type')} -> {f.get('selector')}" for f in avail[:10])
            raise RuntimeError(f"Input not found for '{label_hint or selector}'. Available inputs: {summary}")

    try:
        drv.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
    except WebDriverException:
        pass

    tag = (el.tag_name or "").lower()
    input_type = (el.get_attribute("type") or "").lower()

    if tag == "select":
        sel_obj = Select(el)
        matched = False
        try:
            sel_obj.select_by_visible_text(text)
            matched = True
        except Exception:
            try:
                sel_obj.select_by_value(text)
                matched = True
            except Exception:
                low = text.strip().lower()
                for opt in sel_obj.options:
                    if low in (opt.text or "").strip().lower():
                        opt.click()
                        matched = True
                        break
        if not matched:
            raise ValueError(f"Option '{text}' not found in select '{selector}'.")
    elif input_type == "file":
        file_path = os.path.abspath(os.path.expanduser(text))
        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"Upload file not found: {file_path}")
        el.send_keys(file_path)
        # Allow async resume-parsers (e.g., HRApp / Zoho Recruit) to finish auto-filling before next edit.
        time.sleep(2.0)
        for _ in range(10):
            try:
                body_low = (drv.execute_script("return document.body ? document.body.innerText : '';") or "").lower()
            except WebDriverException:
                break
            if "parsing the resume" not in body_low and "parsing resume" not in body_low and "please wait" not in body_low:
                break
            time.sleep(1.0)
    elif el.get_attribute("readonly"):
        _fill_readonly_input(drv, el, text)
    else:
        if args.get("clear", True):
            try:
                el.clear()
            except InvalidElementStateException:
                pass
            try:
                if el.get_attribute("value"):
                    el.send_keys(Keys.CONTROL, "a")
                    el.send_keys(Keys.BACKSPACE)
                if el.get_attribute("value"):
                    drv.execute_script(
                        "const s = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;"
                        "if (s) s.call(arguments[0], ''); else arguments[0].value = '';"
                        "arguments[0].dispatchEvent(new Event('input', {bubbles:true}));",
                        el,
                    )
            except WebDriverException:
                pass
        try:
            drv.execute_script("arguments[0].focus();", el)
            el.send_keys(text)
        except InvalidElementStateException:
            drv.execute_script(
                "arguments[0].value=arguments[1];"
                "arguments[0].dispatchEvent(new Event('input', {bubbles:true}));"
                "arguments[0].dispatchEvent(new Event('change', {bubbles:true}));",
                el,
                text,
            )

    if args.get("press_enter", False) and tag != "select" and input_type != "file":
        try:
            el.send_keys(Keys.RETURN)
            time.sleep(1.0)
        except WebDriverException:
            pass
    cur_val = ""
    if input_type != "file":
        try:
            cur_val = (el.get_attribute("value") or "")[:120]
        except WebDriverException:
            pass
    return json.dumps(
        {"typed": True, "value": cur_val, "url": drv.current_url, "title": drv.title},
        ensure_ascii=False,
        indent=2,
    )


def browser_screenshot_tool(args: dict) -> str:
    drv = _ensure_driver()
    out_path = (args.get("path") or "").strip()
    if not out_path:
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        out_path = os.path.join(SCREENSHOT_DIR, f"screenshot_{int(time.time())}.png")
    else:
        out_path = os.path.abspath(os.path.expanduser(out_path))
        os.makedirs(os.path.dirname(out_path), exist_ok=True)

    if args.get("full_page", False):
        res = drv.execute_cdp_cmd("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
        with open(out_path, "wb") as f:
            f.write(base64.b64decode(res["data"]))
    else:
        drv.save_screenshot(out_path)

    return json.dumps(
        {
            "saved_to": out_path,
            "bytes": os.path.getsize(out_path),
            "url": drv.current_url,
            "title": drv.title,
        },
        ensure_ascii=False,
        indent=2,
    )


def browser_eval_js_tool(args: dict) -> str:
    drv = _ensure_driver()
    script = (args.get("script") or "").strip()
    if not script:
        raise ValueError("'script' cannot be empty.")
    result = None
    if not re.search(r"\breturn\b", script):
        try:
            result = drv.execute_script(f"return (\n{script.rstrip(';')}\n)")
        except WebDriverException:
            result = drv.execute_script(script)
    else:
        result = drv.execute_script(script)
    if isinstance(result, str) and len(result) > 12000:
        result = result[:12000] + "\n...[truncated]"
    return json.dumps({"result": result, "url": drv.current_url}, ensure_ascii=False, indent=2, default=str)


def browser_back_tool(args: dict) -> str:
    drv = _ensure_driver()
    drv.back()
    time.sleep(0.8)
    return json.dumps({"url": drv.current_url, "title": drv.title}, ensure_ascii=False, indent=2)


def browser_info_tool(args: dict) -> str:
    profile_dir = os.path.abspath(os.path.expanduser(DEFAULT_PROFILE_DIR))
    headless = os.environ.get("BROWSER_HEADLESS", "1").strip() != "0"
    if _driver is None:
        return json.dumps(
            {"active": False, "profile_dir": profile_dir, "headless": headless},
            indent=2,
        )
    try:
        return json.dumps(
            {
                "active": True,
                "url": _driver.current_url,
                "title": _driver.title,
                "window_count": len(_driver.window_handles),
                "profile_dir": profile_dir,
                "headless": headless,
            },
            ensure_ascii=False,
            indent=2,
        )
    except WebDriverException:
        _close_driver()
        return json.dumps(
            {
                "active": False,
                "profile_dir": profile_dir,
                "headless": headless,
                "note": "Previous session disconnected.",
            },
            indent=2,
        )


def browser_close_tool(args: dict) -> str:
    _close_driver()
    return json.dumps({"closed": True}, indent=2)


_LOGIN_OR_CHALLENGE_KEYWORDS = (
    "/login",
    "/signin",
    "/sign-in",
    "/sign_in",
    "/log-in",
    "/log_in",
    "/auth",
    "/sso",
    "/oauth",
    "/2fa",
    "/mfa",
    "/otp",
    "/verify",
    "/verification",
    "/challenge",
    "/checkpoint",
    "/captcha",
    "accounts.google.com",
    "login.microsoftonline.com",
)


def _is_login_or_challenge_url(url: str) -> bool:
    low = (url or "").lower()
    return any(tok in low for tok in _LOGIN_OR_CHALLENGE_KEYWORDS)


def _has_visible_password_input(drv: webdriver.Chrome) -> bool:
    try:
        return bool(
            drv.execute_script(
                "return Array.from(document.querySelectorAll('input[type=\"password\"]'))"
                ".some(el => el.offsetParent !== null);"
            )
        )
    except WebDriverException:
        return False


def _ensure_x11_display(display: str = ":0", wait_seconds: float = 10.0) -> str:
    disp_num = display.lstrip(":").split(".")[0] or "0"
    sock = f"/data/data/com.termux/files/usr/tmp/.X11-unix/X{disp_num}"
    if not os.path.exists(sock):
        try:
            subprocess.Popen(
                ["termux-x11", display, "-ac"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                "termux-x11 binary not found. Install with: pkg install x11-repo termux-x11-nightly"
            ) from exc

    # Bring Termux:X11 Android activity to foreground if installed.
    try:
        subprocess.run(
            ["am", "start", "--user", "0", "-n", "com.termux.x11/com.termux.x11.MainActivity"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except Exception:
        pass

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if os.path.exists(sock):
            return display
        time.sleep(0.3)

    raise RuntimeError(
        f"X11 socket '{sock}' did not appear within {wait_seconds:.0f}s. "
        "Open the Termux:X11 Android app (ensure it is installed) and retry."
    )


def _check_login_state(
    cur_url: str,
    init_url: str,
    init_was_login: bool,
    init_had_pw: bool,
    has_pw: bool,
    cur_cookie_names: set[str],
    init_cookie_names: set[str],
    success_url_re: re.Pattern | None,
    success_cookie_names: set[str],
    selector_matched: bool,
) -> tuple[bool, str]:
    """Pure decision helper for detecting completed user login without reading secrets."""
    if success_url_re is not None and success_url_re.search(cur_url):
        return True, "matched_url_pattern"
    if selector_matched:
        return True, "matched_success_selector"
    if success_cookie_names and (success_cookie_names & cur_cookie_names):
        return True, "matched_success_cookie"

    explicit_mode = bool(success_url_re is not None or success_cookie_names or selector_matched)
    if explicit_mode:
        return False, ""

    # Never treat intermediate login/OAuth/2FA/CAPTCHA screens as completed login.
    if _is_login_or_challenge_url(cur_url) or has_pw:
        return False, ""

    new_cookies = cur_cookie_names - init_cookie_names
    cur_path = urllib.parse.urlparse(cur_url).path
    init_path = urllib.parse.urlparse(init_url).path
    if init_was_login and cur_path != init_path:
        return True, "left_login_url"
    if init_had_pw and not has_pw and new_cookies:
        return True, "password_form_cleared_with_new_cookie"
    return False, ""


def browser_login_interactive_tool(args: dict) -> str:
    url = _resolve_email_link_ref(args.get("url", ""))
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL must start with http:// or https://")

    timeout_s = max(15, min(300, int(args.get("timeout_seconds", 180))))
    url_pat_raw = (args.get("success_url_pattern") or "").strip()
    success_url_re = re.compile(url_pat_raw) if url_pat_raw else None
    success_cookie_names = {
        str(c).strip() for c in (args.get("success_cookie_names") or []) if str(c).strip()
    }
    success_selector = (args.get("success_selector") or "").strip()

    # Release headless browser lock first so visible Chromium shares the exact same profile.
    _close_driver()
    display = _ensure_x11_display(":0")
    profile_dir = _ensure_profile_dir()

    opts = Options()
    opts.binary_location = DEFAULT_BROWSER_BIN
    opts.add_argument(f"--user-data-dir={profile_dir}")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1080,1920")

    svc_env = os.environ.copy()
    svc_env["DISPLAY"] = display
    service = Service(DEFAULT_CHROMEDRIVER, env=svc_env)

    drv = webdriver.Chrome(service=service, options=opts)
    drv.set_page_load_timeout(30)
    drv.implicitly_wait(2)

    logged_in = False
    reason = "timeout"
    final_url = url
    new_cookie_names: list[str] = []
    closed_by_user = False

    try:
        drv.get(url)
        time.sleep(1.5)
        init_url = drv.current_url
        final_url = init_url
        init_was_login = _is_login_or_challenge_url(init_url)
        init_had_pw = _has_visible_password_input(drv)
        init_cookies = {c.get("name", "") for c in drv.get_cookies() if c.get("name")}

        deadline = time.time() + timeout_s
        stable_hits = 0
        last_reason = ""

        while time.time() < deadline:
            time.sleep(2.0)
            try:
                cur_url = drv.current_url
                final_url = cur_url
                has_pw = _has_visible_password_input(drv)
                cur_cookies = {c.get("name", "") for c in drv.get_cookies() if c.get("name")}
                selector_matched = False
                if success_selector:
                    selector_matched = bool(
                        drv.execute_script(
                            "const el = document.querySelector(arguments[0]);"
                            "return !!(el && el.offsetParent !== null);",
                            success_selector,
                        )
                    )
            except WebDriverException:
                closed_by_user = True
                reason = "closed_by_user"
                break

            matched, match_reason = _check_login_state(
                cur_url=cur_url,
                init_url=init_url,
                init_was_login=init_was_login,
                init_had_pw=init_had_pw,
                has_pw=has_pw,
                cur_cookie_names=cur_cookies,
                init_cookie_names=init_cookies,
                success_url_re=success_url_re,
                success_cookie_names=success_cookie_names,
                selector_matched=selector_matched,
            )
            if matched:
                stable_hits += 1
                last_reason = match_reason
                new_cookie_names = sorted(cur_cookies - init_cookies)[:30]
                if stable_hits >= 2:
                    logged_in = True
                    reason = last_reason
                    break
            else:
                stable_hits = 0
    finally:
        try:
            drv.quit()
        except Exception:
            pass
        time.sleep(0.8)

    return json.dumps(
        {
            "logged_in": logged_in,
            "reason": reason,
            "closed_by_user": closed_by_user,
            "final_url": final_url,
            "new_cookie_names": new_cookie_names,
            "profile_dir": profile_dir,
            "headless_ready": True,
            "note": (
                "Visible login window closed and session saved in shared profile. "
                "Next browser_navigate call will run headless automatically."
            ),
        },
        ensure_ascii=False,
        indent=2,
    )


TOOL_HANDLERS = {
    "browser_navigate": browser_navigate_tool,
    "browser_get_text": browser_get_text_tool,
    "browser_get_links": browser_get_links_tool,
    "browser_get_inputs": browser_get_inputs_tool,
    "browser_click": browser_click_tool,
    "browser_type": browser_type_tool,
    "browser_screenshot": browser_screenshot_tool,
    "browser_eval_js": browser_eval_js_tool,
    "browser_back": browser_back_tool,
    "browser_info": browser_info_tool,
    "browser_close": browser_close_tool,
    "browser_login_interactive": browser_login_interactive_tool,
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
