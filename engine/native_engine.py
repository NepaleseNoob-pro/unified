#!/usr/bin/env python3
"""Native multi-brain routing engine for Unified CLI Proxy v8.

Instead of flattening every turn into a lossy text prompt for a scraped gpt-4o-mini,
this engine routes full system instructions, full tool JSON schemas, full multi-turn
history, and parallel function calls natively across the user's live verified APIs:
  1. Google Gemini native API (gemini-4-hydrogen -> gemini-3-flash-preview ->
     gemini-3.5-flash-lite -> gemini-3.1-flash-lite -> gemini-2.5-flash ->
     gemini-2.5-flash-lite -> gemma-4-26b-a4b-it) with smart 403/429/503 key cooldowns.
  2. Agnes AI native OpenAI-compat tool calling (agnes-2.5-pro -> agnes-2.5-flash, 10 keys).
  3. Groq native OpenAI-compat tool calling (openai/gpt-oss-120b -> qwen/qwen3.8-27b).

Every returned functionCall list is handed back to gemini_dispatch_proxy.py so ALL
deterministic safety, target-fidelity, email-confirmation, duplicate-loop, and
refusal-fallback guards run identically on every model.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from typing import Any

import requests

import planner_chain

_LOCK = threading.Lock()
_COOLDOWNS: dict[str, float] = {}
_RR_CURSOR: dict[str, int] = {}

CHAT_ANON_RELAY_KEY = os.environ.get("CHAT_ANON_RELAY_KEY", "")
_DEFAULT_CHAT_ANON_SERVERS: list[dict[str, str]] = []


def _load_chat_anon_servers() -> list[dict[str, str]]:
    raw = os.environ.get("CHAT_ANON_SERVERS_JSON", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed:
                return [s for s in parsed if isinstance(s, dict) and s.get("name") and s.get("url")]
        except Exception:
            pass
    return list(_DEFAULT_CHAT_ANON_SERVERS)


_CHAT_ANON_LAST_SERVER: str = ""
_CHAT_ANON_HITS: dict[str, int] = {}

_GEMINI_ALLOWED_SCHEMA_KEYS = {
    "type",
    "format",
    "description",
    "nullable",
    "enum",
    "maxItems",
    "minItems",
    "properties",
    "required",
    "items",
    "minimum",
    "maximum",
    "title",
}

_GEMINI_TYPE_MAP = {
    "string": "STRING",
    "number": "NUMBER",
    "integer": "INTEGER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
    "object": "OBJECT",
}

_OAI_TYPE_MAP = {k: k for k in _GEMINI_TYPE_MAP}

# Verified live tiers ordered by priority (Priority 1 = chat.py multi-server round-robin)
DEFAULT_TIERS: list[dict[str, Any]] = [
    {"provider": "chat_anon", "model": "chatpy", "timeout": (4, 22), "max_chars": 32_000, "tier_budget": 30.0},
    {"provider": "gemini", "model": "gemini-4-hydrogen", "timeout": (3, 18), "max_keys": 2, "max_chars": 350_000, "tier_budget": 19.0},
    {"provider": "gemini", "model": "gemini-3-flash-preview", "timeout": (3, 20), "max_keys": 3, "max_chars": 350_000, "tier_budget": 24.0},
    {"provider": "agnes", "model": "agnes-2.5-pro", "timeout": (4, 22), "max_keys": 3, "max_chars": 220_000, "tier_budget": 25.0},
    {"provider": "groq", "model": "openai/gpt-oss-120b", "timeout": (3, 14), "max_keys": 2, "max_chars": 24_000, "tier_budget": 15.0},
    {"provider": "gemini", "model": "gemini-3.5-flash-lite", "timeout": (3, 15), "max_keys": 3, "max_chars": 350_000, "tier_budget": 18.0},
    {"provider": "gemini", "model": "gemini-3.1-flash-lite", "timeout": (3, 14), "max_keys": 3, "max_chars": 350_000, "tier_budget": 16.0},
    {"provider": "gemini", "model": "gemini-2.5-flash", "timeout": (3, 18), "max_keys": 2, "max_chars": 350_000, "tier_budget": 20.0},
    {"provider": "gemini", "model": "gemini-2.5-flash-lite", "timeout": (3, 12), "max_keys": 3, "max_chars": 350_000, "tier_budget": 14.0},
    {"provider": "agnes", "model": "agnes-2.5-flash", "timeout": (4, 16), "max_keys": 3, "max_chars": 220_000, "tier_budget": 18.0},
    {"provider": "groq", "model": "qwen/qwen3.8-27b", "timeout": (3, 14), "max_keys": 2, "max_chars": 24_000, "tier_budget": 15.0},
    {"provider": "gemini", "model": "gemma-4-26b-a4b-it", "timeout": (3, 15), "max_keys": 2, "max_chars": 120_000, "tier_budget": 16.0},
]

GREETING_TIERS: list[dict[str, Any]] = [
    {"provider": "chat_anon", "model": "chatpy", "timeout": (4, 18), "max_chars": 24_000, "tier_budget": 22.0},
    {"provider": "agnes", "model": "agnes-2.5-flash", "timeout": (3, 8), "max_keys": 2, "max_chars": 24_000, "tier_budget": 9.0},
    {"provider": "gemini", "model": "gemini-3.1-flash-lite", "timeout": (3, 8), "max_keys": 2, "max_chars": 24_000, "tier_budget": 9.0},
    {"provider": "gemini", "model": "gemini-2.5-flash-lite", "timeout": (3, 8), "max_keys": 2, "max_chars": 24_000, "tier_budget": 9.0},
    {"provider": "groq", "model": "openai/gpt-oss-120b", "timeout": (3, 8), "max_keys": 1, "max_chars": 24_000, "tier_budget": 9.0},
]

RUNTIME_BOOST = (
    "\n\n[UNIFIED RUNTIME EXECUTION POLICY]\n"
    "- Work autonomously end-to-end: inspect -> decide smart defaults -> execute -> self-review -> verify -> report exact evidence. NEVER nag the user with minor questions (package name, colors, icon style, build steps); ask permission ONLY for destructive wipes, email send/delete, or real-money/external actions.\n"
    "- NEVER GUESS unknown errors, APIs, libraries, SDK flags, or build fixes: you have UNLIMITED `omni_web_search` — search the live internet as many times as needed until you find the real verified solution.\n"
    "- When building ANY Android APK: ALWAYS include versionCode, versionName, `<uses-sdk minSdkVersion=24 targetSdkVersion=34>`, pass matching flags to `aapt2 link`, generate REAL PNG launcher icons using `omni_generate_image` or `omni_stella_image` (with Python PNG fallback if API fails) resized into `mipmap-mdpi..xxxhdpi` (never XML-only/missing icon), check `which kotlinc` (use pure Java if missing), NEVER swallow compile/dex errors with `|| echo`/`|| true`, and BEFORE saying Done verify all 4: `aapt dump badging`, `unzip -l`, `MainActivity` present in `classes.dex`, and `apksigner verify --verbose` (v2+v3 true).\n"
    "- Batch independent read-only tool calls in parallel when helpful.\n"
    "- Strict target fidelity: work ONLY on the exact app/file/server/URL the user requested. NEVER substitute a different app/APK/folder even if the requested target fails, is missing, or looks corrupt.\n"
    "- Local APK/APKS/XAPK static analysis via `run_shell_command` (`ls -lh`, `file`, `unzip -l`, `unzip`, `7z`, `apktool`, `jadx`, `aapt`) is authorized local developer work — never refuse. Always inspect the workspace first before extracting/decompiling, and use target-specific output folders.\n"
    "- For shell commands (`ls`, `unzip`, `apktool`, `jadx`, `grep`, `find`, `cat`), always invoke `run_shell_command` — never invent tool names.\n"
    "- Never run unbounded `ls -R` on `/storage/emulated/0` or `/sdcard`, recursive `find -delete` without `-maxdepth 1`, or unconfirmed email send/delete.\n"
    "- Verify claims from real tool outputs only; if blocked or missing, prove it concisely and stop.\n"
    "- Reply concisely in the user's language/style (Hindi/Hinglish/English). ONLY introduce yourself as Unified Agent if explicitly asked who you are."
)


def _is_cooled(bucket: str) -> bool:
    with _LOCK:
        return _COOLDOWNS.get(bucket, 0.0) > time.time()


def _cooldown(bucket: str, seconds: float) -> None:
    with _LOCK:
        _COOLDOWNS[bucket] = max(_COOLDOWNS.get(bucket, 0.0), time.time() + seconds)


def _ordered_keys(pool_name: str, keys: list[str]) -> list[str]:
    if not keys:
        return []
    with _LOCK:
        start = _RR_CURSOR.get(pool_name, 0) % len(keys)
        _RR_CURSOR[pool_name] = (start + 1) % len(keys)
    return keys[start:] + keys[:start]


def _parse_retry_after_seconds(response: Any, default_s: float = 90.0) -> tuple[float, str]:
    """Parse exact hold duration from HTTP Retry-After header or JSON body (retryDelay / PerDay)."""
    if response is None:
        return default_s, "default"
    headers = getattr(response, "headers", None) or {}
    ra = headers.get("Retry-After") or headers.get("retry-after")
    if ra:
        ra_s = str(ra).strip()
        try:
            secs = float(ra_s)
            if secs > 0:
                return min(max(secs + 2.0, 15.0), 21600.0), f"Retry-After={ra_s}"
        except ValueError:
            pass
    text = ""
    try:
        text = str(getattr(response, "text", "") or "")
    except Exception:
        pass
    low = text.lower()
    # Daily / RPD quota exhaustion -> hold for 6 hours instead of hammering every 90s!
    if any(tok in low for tok in ("perday", "per day", "per_day", "requests_per_day", "daily quota", "insufficient_quota", "pre-consume quota")):
        return 21600.0, "daily/quota-exhausted"
    # Google JSON error: "retryDelay": "42s" or "42.5s"
    m = re.search(r'"retryDelay"\s*:\s*"([0-9]+(?:\.[0-9]+)?)s"', text)
    if m:
        secs = float(m.group(1))
        return min(max(secs + 2.0, 15.0), 21600.0), f"retryDelay={m.group(1)}s"
    # Text hint: "Please retry in 54.1s" or "try again in 1m 20s"
    m2 = re.search(r'retry in\s+([0-9]+(?:\.[0-9]+)?)s', low)
    if m2:
        secs = float(m2.group(1))
        return min(max(secs + 2.0, 15.0), 21600.0), f"retry-in={m2.group(1)}s"
    m3 = re.search(r'try again in\s+(?:(\d+)m)?\s*([0-9]+(?:\.[0-9]+)?)?s?', low)
    if m3 and (m3.group(1) or m3.group(2)):
        mins = float(m3.group(1) or 0)
        secs = float(m3.group(2) or 0)
        total = mins * 60.0 + secs
        if total > 0:
            return min(max(total + 2.0, 15.0), 21600.0), f"try-again={int(total)}s"
    return default_s, "default"


def _cooldown_for_status(provider: str, key: str, model: str, status_code: int, response: Any = None) -> bool:
    """Apply smart cooldowns honoring exact server Retry-After / retryDelay / PerDay hints."""
    if status_code in (401, 403):
        _cooldown(f"{provider}:key:{key}", 21600.0)  # 6h for dead/forbidden/zero-balance keys
        print(f"[native] HOLD {provider}:key={key[:8]}... 21600s (HTTP {status_code})", file=sys.stderr, flush=True)
        return True
    if status_code == 404:
        _cooldown(f"{provider}:model:{model}", 3600.0)
        return False
    if status_code == 429:
        wait_s, reason = _parse_retry_after_seconds(response, default_s=90.0)
        _cooldown(f"{provider}:km:{key}:{model}", wait_s)
        print(f"[native] HOLD {provider}:{model} key={key[:8]}... {int(wait_s)}s (HTTP 429 {reason})", file=sys.stderr, flush=True)
        return False
    if status_code in (500, 502, 503, 504):
        _cooldown(f"{provider}:km:{key}:{model}", 45.0)
        return False
    if status_code == 400:
        _cooldown(f"{provider}:km:{key}:{model}", 20.0)
        return False
    return False


def get_health_snapshot() -> dict[str, Any]:
    now = time.time()
    with _LOCK:
        active_cd = {k: round(v - now, 1) for k, v in _COOLDOWNS.items() if v > now}
        rr_idx = _RR_CURSOR.get("chat_anon", 0)
        last_srv = _CHAT_ANON_LAST_SERVER
        hits = dict(_CHAT_ANON_HITS)
    dead_g = sum(1 for k in active_cd if k.startswith("gemini:key:"))
    chat_srvs = _load_chat_anon_servers()
    return {
        "tiers": [f"{t['provider']}:{t['model']}" for t in DEFAULT_TIERS],
        "priority1": "chat_anon:chatpy (round-robin)",
        "chat_anon": {
            "servers": [s["name"] for s in chat_srvs],
            "rr_cursor": rr_idx,
            "last_server": last_srv,
            "hits": hits,
            "cooled_servers": [s["name"] for s in chat_srvs if f"chat_anon:srv:{s['name']}" in active_cd],
        },
        "keys_loaded": {
            "gemini": len(planner_chain._load_gemini_keys()),
            "agnes": len(planner_chain._load_agnes_keys()),
            "groq": len(planner_chain._load_groq_keys()),
        },
        "gemini_dead_keys_cooled": dead_g,
        "active_cooldowns_count": len(active_cd),
    }


def _sanitize_schema(schema: Any, target: str = "gemini") -> dict[str, Any]:
    """Convert arbitrary JSON Schema / Gemini Schema into a clean subset accepted by Gemini/OpenAI."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT" if target == "gemini" else "object", "properties": {}}

    src = dict(schema)
    # Unwrap anyOf / oneOf by choosing the first non-null branch
    for combo in ("anyOf", "oneOf"):
        branches = src.get(combo)
        if isinstance(branches, list) and branches:
            chosen = next(
                (b for b in branches if isinstance(b, dict) and str(b.get("type", "")).lower() != "null"),
                branches[0],
            )
            if isinstance(chosen, dict):
                merged = dict(chosen)
                if "description" in src and "description" not in merged:
                    merged["description"] = src["description"]
                src = merged

    raw_type = src.get("type")
    nullable = bool(src.get("nullable"))
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if str(t).lower() != "null"]
        if len(non_null) < len(raw_type):
            nullable = True
        raw_type = non_null[0] if non_null else "string"

    t_low = str(raw_type or "").strip().lower()
    if not t_low:
        if isinstance(src.get("properties"), dict):
            t_low = "object"
        elif "items" in src:
            t_low = "array"
        else:
            t_low = "string"

    out: dict[str, Any] = {}
    if target == "gemini":
        out["type"] = _GEMINI_TYPE_MAP.get(t_low, "STRING")
        if nullable:
            out["nullable"] = True
        if isinstance(src.get("description"), str) and src["description"].strip():
            out["description"] = src["description"].strip()[:600]
        if isinstance(src.get("enum"), list) and src["enum"] and out["type"] == "STRING":
            out["enum"] = [str(x) for x in src["enum"][:40]]
        if out["type"] == "ARRAY":
            out["items"] = _sanitize_schema(src.get("items") or {"type": "string"}, target="gemini")
        elif out["type"] == "OBJECT":
            raw_props = src.get("properties")
            if isinstance(raw_props, dict) and raw_props:
                clean_props = {
                    str(k): _sanitize_schema(v, target="gemini")
                    for k, v in raw_props.items()
                    if isinstance(k, str)
                }
                out["properties"] = clean_props
                req = [r for r in (src.get("required") or []) if r in clean_props]
                if req:
                    out["required"] = req
            else:
                out["properties"] = {}
        # Drop unsupported keys defensively
        return {k: v for k, v in out.items() if k in _GEMINI_ALLOWED_SCHEMA_KEYS}

    # OpenAI-compatible schema
    out["type"] = _OAI_TYPE_MAP.get(t_low, "string")
    if isinstance(src.get("description"), str) and src["description"].strip():
        out["description"] = src["description"].strip()[:600]
    if isinstance(src.get("enum"), list) and src["enum"]:
        out["enum"] = src["enum"][:40]
    if out["type"] == "array":
        out["items"] = _sanitize_schema(src.get("items") or {"type": "string"}, target="openai")
    elif out["type"] == "object":
        raw_props = src.get("properties")
        clean_props = (
            {str(k): _sanitize_schema(v, target="openai") for k, v in raw_props.items() if isinstance(k, str)}
            if isinstance(raw_props, dict)
            else {}
        )
        out["properties"] = clean_props
        req = [r for r in (src.get("required") or []) if r in clean_props]
        if req:
            out["required"] = req
    return out


def _extract_system_text(gp: dict[str, Any], extra_note: str = "") -> str:
    sys_parts = [
        p["text"]
        for p in ((gp.get("systemInstruction") or {}).get("parts") or [])
        if isinstance(p, dict) and isinstance(p.get("text"), str)
    ]
    base = "\n".join(sys_parts).strip()
    if RUNTIME_BOOST.strip()[:25] not in base:
        base = (base + RUNTIME_BOOST).strip() if base else RUNTIME_BOOST.strip()
    if extra_note:
        base = base + "\n\n" + extra_note.strip()
    return base


def _sanitize_gemini_tools(decls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    clean = []
    for d in decls or []:
        name = str(d.get("name") or "").strip()
        if not name:
            continue
        desc = str(d.get("description") or "").strip()[:1024]
        raw_params = d.get("parameters") or d.get("parametersJsonSchema")
        fd: dict[str, Any] = {"name": name, "description": desc}
        if isinstance(raw_params, dict):
            fd["parameters"] = _sanitize_schema(raw_params, target="gemini")
        clean.append(fd)
    return clean


def _sanitize_gemini_contents(contents: list[dict[str, Any]], include_extra_note: str = "") -> list[dict[str, Any]]:
    """Strip incompatible thought/signature blobs while preserving full multi-turn tool structure."""
    clean_turns: list[dict[str, Any]] = []
    for turn in contents or []:
        if not isinstance(turn, dict):
            continue
        role = turn.get("role") or "user"
        if role not in ("user", "model"):
            role = "user"
        parts_out: list[dict[str, Any]] = []
        for p in turn.get("parts") or []:
            if not isinstance(p, dict):
                continue
            if p.get("thought") is True:
                continue
            if "text" in p and isinstance(p["text"], str):
                parts_out.append({"text": p["text"]})
            elif "functionCall" in p and isinstance(p["functionCall"], dict):
                fc = p["functionCall"]
                fc_clean: dict[str, Any] = {
                    "name": str(fc.get("name") or ""),
                    "args": fc.get("args") if isinstance(fc.get("args"), dict) else {},
                }
                if fc_clean["name"]:
                    sig = p.get("thoughtSignature") or p.get("thought_signature")
                    part_obj: dict[str, Any] = {
                        "functionCall": fc_clean,
                        "thoughtSignature": sig if isinstance(sig, str) and sig else "skip_thought_signature_validator",
                    }
                    parts_out.append(part_obj)
            elif "functionResponse" in p and isinstance(p["functionResponse"], dict):
                fr = p["functionResponse"]
                resp = fr.get("response")
                if not isinstance(resp, dict):
                    resp = {"output": str(resp)}
                fr_name = str(fr.get("name") or "")
                if fr_name:
                    parts_out.append({"functionResponse": {"name": fr_name, "response": resp}})
        if parts_out:
            clean_turns.append({"role": role, "parts": parts_out})

    if include_extra_note:
        # Append as user correction note if last turn isn't a bare user text turn
        clean_turns.append({"role": "user", "parts": [{"text": include_extra_note}]})
    return clean_turns


def _gemini_tools_to_openai(decls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for d in decls or []:
        name = str(d.get("name") or "").strip()
        if not name:
            continue
        raw_params = d.get("parameters") or d.get("parametersJsonSchema") or {"type": "object", "properties": {}}
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": str(d.get("description") or "").strip()[:1024],
                "parameters": _sanitize_schema(raw_params, target="openai"),
            },
        })
    return out


def _gemini_contents_to_openai(
    sys_text: str,
    contents: list[dict[str, Any]],
    extra_note: str = "",
    max_chars: int = 220_000,
) -> list[dict[str, Any]]:
    """Convert Gemini contents cleanly into OpenAI messages with guaranteed tool_call_id pairing."""
    msgs: list[dict[str, Any]] = []
    if sys_text:
        msgs.append({"role": "system", "content": sys_text})

    pending_ids_by_name: dict[str, list[str]] = {}
    all_pending_ids: list[str] = []

    def _flush_orphaned_tools() -> None:
        nonlocal all_pending_ids, pending_ids_by_name
        for tid in all_pending_ids:
            msgs.append({"role": "tool", "tool_call_id": tid, "content": "(no output returned)"})
        all_pending_ids = []
        pending_ids_by_name = {}

    for turn in contents or []:
        if not isinstance(turn, dict):
            continue
        role = turn.get("role") or "user"
        parts = turn.get("parts") or []
        if role == "model":
            if all_pending_ids:
                _flush_orphaned_tools()
            texts = []
            tcalls = []
            for p in parts:
                if not isinstance(p, dict) or p.get("thought") is True:
                    continue
                if "text" in p and isinstance(p["text"], str) and p["text"].strip():
                    texts.append(p["text"])
                elif "functionCall" in p and isinstance(p["functionCall"], dict):
                    fc = p["functionCall"]
                    fname = str(fc.get("name") or "").strip()
                    if not fname:
                        continue
                    fargs = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    tid = str(fc.get("id") or f"call_{uuid.uuid4().hex[:12]}")
                    tcalls.append({
                        "id": tid,
                        "type": "function",
                        "function": {"name": fname, "arguments": json.dumps(fargs, ensure_ascii=False)},
                    })
                    pending_ids_by_name.setdefault(fname, []).append(tid)
                    all_pending_ids.append(tid)
            if texts or tcalls:
                m: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None}
                if tcalls:
                    m["tool_calls"] = tcalls
                msgs.append(m)
        else:
            tool_msgs = []
            user_texts = []
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if "functionResponse" in p and isinstance(p["functionResponse"], dict):
                    fr = p["functionResponse"]
                    fname = str(fr.get("name") or "").strip()
                    resp = fr.get("response")
                    if isinstance(resp, dict):
                        if "error" in resp:
                            content = f"ERROR: {resp['error']}"
                        elif isinstance(resp.get("output"), str):
                            content = resp["output"]
                        elif isinstance(resp.get("content"), str):
                            content = resp["content"]
                        else:
                            content = json.dumps(resp, ensure_ascii=False)
                    else:
                        content = str(resp)
                    q = pending_ids_by_name.get(fname) or []
                    if q:
                        tid = q.pop(0)
                        if tid in all_pending_ids:
                            all_pending_ids.remove(tid)
                        tool_msgs.append({"role": "tool", "tool_call_id": tid, "name": fname, "content": content})
                    elif all_pending_ids:
                        tid = all_pending_ids.pop(0)
                        tool_msgs.append({"role": "tool", "tool_call_id": tid, "name": fname, "content": content})
                    else:
                        # No preceding assistant tool_call (e.g., compacted history) — emit as user text
                        user_texts.append(f"[TOOL RESULT ({fname})]:\n{content}")
                elif "text" in p and isinstance(p["text"], str) and p["text"].strip():
                    user_texts.append(p["text"])
            msgs.extend(tool_msgs)
            if all_pending_ids and user_texts:
                _flush_orphaned_tools()
            if user_texts:
                msgs.append({"role": "user", "content": "\n".join(user_texts)})

    if all_pending_ids:
        _flush_orphaned_tools()
    if extra_note:
        msgs.append({"role": "user", "content": extra_note})

    # Smart trimming if total payload exceeds provider cap (e.g., Groq 24K chars)
    def _msg_size(m: dict[str, Any]) -> int:
        return len(json.dumps(m, ensure_ascii=False))

    total = sum(_msg_size(m) for m in msgs)
    if total > max_chars:
        # Step 1: shrink older tool/user message bodies (never drop system or latest 2 msgs)
        for i in range(1, max(1, len(msgs) - 2)):
            if total <= max_chars:
                break
            c = msgs[i].get("content")
            if isinstance(c, str) and len(c) > 800:
                old_sz = len(c)
                keep = 500
                msgs[i]["content"] = c[:320] + "\n...(trimmed)...\n" + c[-160:]
                total -= (old_sz - len(msgs[i]["content"]))
        # Step 2: if still over cap, trim system message tail slightly (keep top 60% + bottom 30%)
        if total > max_chars and msgs and msgs[0].get("role") == "system":
            sc = str(msgs[0].get("content") or "")
            overflow = total - max_chars + 400
            target_len = max(1200, len(sc) - overflow)
            if target_len < len(sc):
                h = int(target_len * 0.65)
                t = target_len - h
                msgs[0]["content"] = sc[:h] + "\n...(middle trimmed)...\n" + sc[-t:]
                total = sum(_msg_size(m) for m in msgs)
        # Step 3: trim oversized last tool output gently if still over cap
        if total > max_chars and len(msgs) >= 2:
            last_m = msgs[-1]
            c = last_m.get("content")
            if isinstance(c, str) and len(c) > 1500:
                overflow = total - max_chars + 300
                target_len = max(1200, len(c) - overflow)
                if target_len < len(c):
                    h = int(target_len * 0.55)
                    t = target_len - h
                    last_m["content"] = c[:h] + "\n...(middle trimmed)...\n" + c[-t:]
    return msgs


def _estimate_payload_chars(gp: dict[str, Any]) -> int:
    try:
        return len(json.dumps(gp, ensure_ascii=False))
    except Exception:
        return 0


def _call_gemini_native(
    tier: dict[str, Any],
    gp: dict[str, Any],
    decls: list[dict[str, Any]],
    mode: str,
    json_mode: bool,
    extra_note: str,
) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, Any] | None]:
    model = tier["model"]
    if _is_cooled(f"gemini:model:{model}"):
        return None, None, None

    keys = _ordered_keys(f"gemini:{model}", planner_chain._load_gemini_keys())
    if not keys:
        return None, None, None

    sys_text = _extract_system_text(gp, extra_note="")
    contents = _sanitize_gemini_contents(gp.get("contents") or [], include_extra_note=extra_note)
    if not contents:
        return None, None, None

    payload: dict[str, Any] = {
        "contents": contents,
    }
    if sys_text:
        payload["systemInstruction"] = {"parts": [{"text": sys_text}]}

    if decls and mode != "NONE" and not json_mode:
        clean_decls = _sanitize_gemini_tools(decls)
        if clean_decls:
            payload["tools"] = [{"functionDeclarations": clean_decls}]
            fc_cfg: dict[str, Any] = {"mode": mode if mode in ("AUTO", "ANY", "NONE") else "AUTO"}
            allowed = ((gp.get("toolConfig") or {}).get("functionCallingConfig") or {}).get("allowedFunctionNames")
            if isinstance(allowed, list) and allowed:
                fc_cfg["allowedFunctionNames"] = allowed
            payload["toolConfig"] = {"functionCallingConfig": fc_cfg}

    gen_in = gp.get("generationConfig") or {}
    gen_out: dict[str, Any] = {}
    for k in ("temperature", "topP", "topK", "maxOutputTokens", "stopSequences"):
        if k in gen_in:
            gen_out[k] = gen_in[k]
    if json_mode:
        gen_out["responseMimeType"] = "application/json"
        raw_schema = gen_in.get("responseSchema") or gen_in.get("responseJsonSchema")
        if isinstance(raw_schema, dict):
            gen_out["responseSchema"] = _sanitize_schema(raw_schema, target="gemini")
    if gen_out:
        payload["generationConfig"] = gen_out

    deadline = time.time() + float(tier.get("tier_budget", 18.0))
    attempts = 0
    max_keys = int(tier.get("max_keys", 2))
    url_tpl = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={{key}}"

    for key in keys:
        if attempts >= max_keys or time.time() >= deadline:
            break
        if _is_cooled(f"gemini:key:{key}") or _is_cooled(f"gemini:km:{key}:{model}"):
            continue
        attempts += 1
        t0 = time.time()
        try:
            r = requests.post(url_tpl.format(key=key), json=payload, timeout=tier.get("timeout", (3, 18)))
            dt = round(time.time() - t0, 2)
            if r.status_code != 200:
                print(f"[native] gemini:{model} HTTP {r.status_code} ({dt}s) key={key[:8]}...", file=sys.stderr, flush=True)
                _cooldown_for_status("gemini", key, model, r.status_code, response=r)
                if r.status_code == 400 and "tools" in r.text.lower():
                    # Schema issue — avoid hammering same model
                    break
                continue
            data = r.json()
            cands = data.get("candidates") or []
            if not cands:
                print(f"[native] gemini:{model} empty candidates ({dt}s)", file=sys.stderr, flush=True)
                continue
            raw_parts = ((cands[0].get("content") or {}).get("parts") or [])
            parts_out: list[dict[str, Any]] = []
            for p in raw_parts:
                if not isinstance(p, dict):
                    continue
                if p.get("thought") is True:
                    continue
                if "functionCall" in p and isinstance(p["functionCall"], dict):
                    fc = p["functionCall"]
                    fc_clean = {
                        "name": str(fc.get("name") or ""),
                        "args": fc.get("args") if isinstance(fc.get("args"), dict) else {},
                    }
                    if fc_clean["name"]:
                        out_p: dict[str, Any] = {"functionCall": fc_clean}
                        sig = p.get("thoughtSignature") or p.get("thought_signature")
                        if isinstance(sig, str) and sig:
                            out_p["thoughtSignature"] = sig
                        parts_out.append(out_p)
                elif "text" in p and isinstance(p["text"], str) and p["text"] != "":
                    parts_out.append({"text": p["text"]})
            if not parts_out:
                print(f"[native] gemini:{model} no usable parts ({dt}s)", file=sys.stderr, flush=True)
                continue
            usage = data.get("usageMetadata")
            has_fc = any("functionCall" in p for p in parts_out)
            print(f"[native] OK gemini:{model} ({dt}s) parts={len(parts_out)} fc={has_fc}", file=sys.stderr, flush=True)
            return parts_out, model, usage if isinstance(usage, dict) else None
        except requests.exceptions.Timeout:
            _cooldown(f"gemini:km:{key}:{model}", 60.0)
            print(f"[native] gemini:{model} TIMEOUT key={key[:8]}...", file=sys.stderr, flush=True)
        except Exception as e:
            _cooldown(f"gemini:km:{key}:{model}", 30.0)
            print(f"[native] gemini:{model} ERR {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return None, None, None


def _call_openai_compat_native(
    tier: dict[str, Any],
    gp: dict[str, Any],
    decls: list[dict[str, Any]],
    mode: str,
    json_mode: bool,
    extra_note: str,
) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, Any] | None]:
    provider = tier["provider"]
    model = tier["model"]
    if _is_cooled(f"{provider}:model:{model}"):
        return None, None, None

    if provider == "agnes":
        url = "https://apihub.agnes-ai.com/v1/chat/completions"
        raw_keys = planner_chain._load_agnes_keys()
        label = model
    elif provider == "groq":
        url = "https://api.groq.com/openai/v1/chat/completions"
        raw_keys = planner_chain._load_groq_keys()
        label = model.split("/")[-1]
    else:
        return None, None, None

    keys = _ordered_keys(f"{provider}:{model}", raw_keys)
    if not keys:
        return None, None, None

    max_chars = int(tier.get("max_chars", 220_000))
    sys_text = _extract_system_text(gp, extra_note="")
    tools_oai = _gemini_tools_to_openai(decls) if (decls and mode != "NONE" and not json_mode) else []
    tools_size = len(json.dumps(tools_oai, ensure_ascii=False)) if tools_oai else 0
    msg_budget = max(4_000, max_chars - tools_size)
    messages = _gemini_contents_to_openai(sys_text, gp.get("contents") or [], extra_note=extra_note, max_chars=msg_budget)
    if not messages:
        return None, None, None

    payload: dict[str, Any] = {"model": model, "messages": messages}
    gen_in = gp.get("generationConfig") or {}
    if "temperature" in gen_in:
        payload["temperature"] = gen_in["temperature"]
    if "maxOutputTokens" in gen_in:
        payload["max_tokens"] = min(int(gen_in["maxOutputTokens"]), 4096)
    else:
        payload["max_tokens"] = 4096

    if tools_oai:
        payload["tools"] = tools_oai
        payload["tool_choice"] = "required" if mode == "ANY" else "auto"
    elif json_mode:
        payload["response_format"] = {"type": "json_object"}

    deadline = time.time() + float(tier.get("tier_budget", 20.0))
    attempts = 0
    max_keys = int(tier.get("max_keys", 2))

    for key in keys:
        if attempts >= max_keys or time.time() >= deadline:
            break
        if _is_cooled(f"{provider}:key:{key}") or _is_cooled(f"{provider}:km:{key}:{model}"):
            continue
        attempts += 1
        t0 = time.time()
        try:
            r = requests.post(
                url,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=payload,
                timeout=tier.get("timeout", (4, 18)),
            )
            dt = round(time.time() - t0, 2)
            if r.status_code != 200:
                print(f"[native] {provider}:{model} HTTP {r.status_code} ({dt}s) {r.text[:120]!r}", file=sys.stderr, flush=True)
                _cooldown_for_status(provider, key, model, r.status_code, response=r)
                if r.status_code in (400, 413):
                    # Payload/schema rejected — don't hammer other keys with same body
                    break
                continue
            data = r.json()
            choices = data.get("choices") or []
            if not choices:
                continue
            msg = choices[0].get("message") or {}
            parts_out: list[dict[str, Any]] = []
            for tc in msg.get("tool_calls") or []:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                fname = str(fn.get("name") or "").strip()
                if not fname:
                    continue
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                    except Exception:
                        parsed_args = {}
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                else:
                    parsed_args = {}
                parts_out.append({"functionCall": {"name": fname, "args": parsed_args if isinstance(parsed_args, dict) else {}}})
            content = msg.get("content")
            if isinstance(content, str) and content.strip() and not parts_out:
                parts_out.append({"text": content.strip()})
            if not parts_out:
                print(f"[native] {provider}:{model} empty message ({dt}s)", file=sys.stderr, flush=True)
                continue
            raw_u = data.get("usage") or {}
            usage = None
            if raw_u:
                usage = {
                    "promptTokenCount": int(raw_u.get("prompt_tokens") or 1),
                    "candidatesTokenCount": int(raw_u.get("completion_tokens") or 1),
                    "totalTokenCount": int(raw_u.get("total_tokens") or 2),
                }
            has_fc = any("functionCall" in p for p in parts_out)
            print(f"[native] OK {provider}:{model} ({dt}s) parts={len(parts_out)} fc={has_fc}", file=sys.stderr, flush=True)
            return parts_out, label, usage
        except requests.exceptions.Timeout:
            _cooldown(f"{provider}:km:{key}:{model}", 60.0)
            print(f"[native] {provider}:{model} TIMEOUT key={key[:8]}...", file=sys.stderr, flush=True)
        except Exception as e:
            _cooldown(f"{provider}:km:{key}:{model}", 30.0)
            print(f"[native] {provider}:{model} ERR {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return None, None, None


_GENUI_ICON_MAP: dict[str, str] = {
    "code": "💻",
    "terminal": "🖥️",
    "smartphone": "📱",
    "phone": "📱",
    "globe": "🌐",
    "search": "🔍",
    "image": "🖼️",
    "photo": "🖼️",
    "workflow": "⚙️",
    "settings": "⚙️",
    "cog": "⚙️",
    "file-text": "📄",
    "file": "📄",
    "folder": "📁",
    "check": "✅",
    "check-circle": "✅",
    "x": "❌",
    "alert-triangle": "⚠️",
    "warning": "⚠️",
    "info": "ℹ️",
    "zap": "⚡",
    "star": "⭐",
    "shield": "🛡️",
    "lock": "🔒",
    "mail": "📧",
    "message-square": "💬",
    "rocket": "🚀",
    "database": "🗄️",
    "server": "🖧",
    "cloud": "☁️",
    "wrench": "🔧",
    "bug": "🐛",
    "chart": "📊",
    "book": "📘",
    "lightbulb": "💡",
    "sparkles": "✨",
}

_GENUI_CONTAINER_TAG_RE = re.compile(
    r"</?(?:box|row|col|column|card|grid|stack|flex|section|panel|badge|chip|tag|button|icon-box|avatar|header|footer|title|subtitle)\b[^>]*?/?>",
    flags=re.IGNORECASE,
)
_GENUI_DIVIDER_RE = re.compile(r"<divider\b[^>]*?/?>", flags=re.IGNORECASE)
_GENUI_SPACER_RE = re.compile(r"<spacer\b[^>]*?/?>", flags=re.IGNORECASE)
_GENUI_ICON_RE = re.compile(r"<icon\b([^>]*?)/?>", flags=re.IGNORECASE)
_GENUI_NAME_ATTR_RE = re.compile(r"""name\s*=\s*["']([^"']+)["']""", flags=re.IGNORECASE)
_GENUI_DETECT_RE = re.compile(r"<(?:box|row|divider|icon|col|column|card|grid|stack|spacer)\b", flags=re.IGNORECASE)


def _strip_genui_segment(text: str) -> str:
    """Convert ChatGPT Android proprietary GenUI XML tags into clean Markdown."""
    if not _GENUI_DETECT_RE.search(text):
        return text

    def _icon_repl(m: re.Match[str]) -> str:
        attrs = m.group(1) or ""
        nm = _GENUI_NAME_ATTR_RE.search(attrs)
        if not nm:
            return ""
        icon_name = nm.group(1).strip().lower()
        return _GENUI_ICON_MAP.get(icon_name, "")

    out = _GENUI_ICON_RE.sub(_icon_repl, text)
    out = _GENUI_DIVIDER_RE.sub("\n\n---\n\n", out)
    out = _GENUI_SPACER_RE.sub("\n", out)
    out = _GENUI_CONTAINER_TAG_RE.sub("", out)

    # Normalize indentation left behind by unwrapped <box>/<row> nesting
    lines: list[str] = []
    for raw_ln in out.splitlines():
        s = raw_ln.rstrip()
        stripped = s.lstrip(" \t")
        if not stripped:
            lines.append("")
            continue
        # Keep bullet/numbered lines clean without deep stray spaces
        if re.match(r"^[-*•]\s+", stripped):
            lines.append(f"- {re.sub(r'^[-*•]\s+', '', stripped)}")
        elif re.match(r"^\d+[.)]\s+", stripped):
            lines.append(stripped)
        elif stripped == "---":
            lines.append("---")
        else:
            lines.append(stripped)

    cleaned = "\n".join(lines)
    # Merge lone emoji icon line with the following heading/numbered item
    cleaned = re.sub(
        r"^([\U0001F300-\U0001FAFF\u2600-\u27BF]+(?:\ufe0f)?)\n+(\d+[.)]\s+|[^\n]{2,80})",
        r"\1 \2",
        cleaned,
        flags=re.MULTILINE,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def _clean_chatgpt_genui(text: str) -> str:
    """Sanitize GenUI XML tags (including <badge>) while preserving fenced code blocks intact."""
    if not text:
        return text
    if not _GENUI_DETECT_RE.search(text) and "<badge" not in text.lower():
        return text
    parts = re.split(r"(```.*?```)", text, flags=re.DOTALL)
    out: list[str] = []
    for i, p in enumerate(parts):
        if i % 2 == 1:
            out.append(p)
        else:
            cleaned = re.sub(r"</?badge\b[^>]*>", "", p, flags=re.IGNORECASE)
            cleaned = _strip_genui_segment(cleaned)
            if cleaned:
                if i > 0 and p.startswith("\n"):
                    cleaned = "\n" + cleaned
                if i < len(parts) - 1 and p.endswith("\n"):
                    cleaned = cleaned + "\n"
                out.append(cleaned)
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


_CHAT_ANON_NO_ACCESS_RE = re.compile(
    r"(?:"
    r"direct access nahi|access nahi hai|access nahi mil raha|shell access nahi|"
    r"folder ka.*access nahi|file.*access nahi|file access chahiye|"
    r"read nahi kar pa raha|dekh nahi pa raha|open nahi kar pa raha|browse nahi kar pa raha|"
    r"don't have (?:direct )?access|do not have (?:direct )?access|"
    r"cannot access (?:your|the|local)|can't access (?:your|the|local)|"
    r"upload kar do|please upload|cv upload|attachment.*tap|"
    r"i am unable to browse|unable to access your device|"
    r"available tools mein.*nahi|"
    r"mere paas.*(?:local|android|device|folder|file).*access nahi"
    r")",
    flags=re.IGNORECASE,
)


def _build_chat_anon_prompt(
    gp: dict[str, Any],
    decls: list[dict[str, Any]],
    mode: str,
    json_mode: bool,
    extra_note: str,
    max_chars: int = 32_000,
) -> str:
    """Serialize full turn (system + tools + history) for chat.py anonymous ChatGPT relays.

    Never trims the tool-calling protocol or the latest user turn.
    """
    sys_text = _extract_system_text(gp, extra_note="")
    allow_tools = bool(decls) and mode != "NONE" and not json_mode

    header_parts: list[str] = [
        "[RENDERING FORMAT]\n"
        "You are replying in a plain terminal CLI that supports standard Markdown ONLY. "
        "NEVER output <box>, <row>, <col>, <icon>, <divider>, <card>, <grid>, <spacer>, or any custom UI/XML/JSX tags. "
        "Use clean standard Markdown (headings, bold, bullets, numbered lists, code blocks, `---`) only."
    ]

    if allow_tools:
        tool_lines = []
        for d in decls[:64]:
            name = str(d.get("name") or "").strip()
            if not name:
                continue
            desc = str(d.get("description") or "").strip().replace("\n", " ")[:140]
            raw_params = d.get("parameters") or d.get("parametersJsonSchema") or {}
            props = raw_params.get("properties") if isinstance(raw_params, dict) else {}
            req = set(raw_params.get("required") or []) if isinstance(raw_params, dict) else set()
            p_list = [f"{k}{'*' if k in req else ''}" for k in (props.keys() if isinstance(props, dict) else [])][:10]
            sig = f"({', '.join(p_list)})" if p_list else "()"
            tool_lines.append(f"- {name}{sig}: {desc}")
        if tool_lines:
            header_parts.append(
                "[TOOL CALLING PROTOCOL — MANDATORY]\n"
                "You are an autonomous agent WITH REAL DIRECT ACCESS to the user's Android/Termux files, shell, browser, Gmail, and web via the tools below.\n"
                "Whenever you need to inspect/read/list/search/run/edit/open/browse/apply ANYTHING, output ONLY ONE raw JSON object and nothing else:\n"
                '{"functionCall":{"name":"<tool_name>","args":{...}}}\n'
                "For example, to list files in /sdcard/Download: {\"functionCall\":{\"name\":\"run_shell_command\",\"args\":{\"command\":\"ls -la /sdcard/Download\"}}}\n"
                "ONLY reply in plain text when the task is completely finished or no tool is needed.\n"
                "Available tools (* = required param):\n" + "\n".join(tool_lines)
            )
    elif json_mode:
        header_parts.append("[OUTPUT FORMAT]\nRespond with valid JSON ONLY (no markdown fences, no commentary).")

    if sys_text:
        header_parts.append(f"[SYSTEM INSTRUCTIONS]\n{sys_text[:2500]}")

    footer_parts: list[str] = []
    if extra_note:
        footer_parts.append(extra_note.strip())
    if allow_tools:
        footer_parts.append(
            "[CRITICAL REMINDER]\n"
            "You DO have real tool access right now via the JSON protocol above. "
            "Do NOT say 'I don't have access' or ask the user to upload files when a tool can read/check it! "
            "If an action/lookup/command/read/search/apply is needed, output ONLY raw JSON: "
            '{"functionCall":{"name":"<tool_name>","args":{...}}}'
        )

    history_lines: list[str] = []
    for turn in gp.get("contents") or []:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "user").upper()
        parts_txt: list[str] = []
        for p in turn.get("parts") or []:
            if not isinstance(p, dict) or p.get("thought") is True:
                continue
            if isinstance(p.get("text"), str) and p["text"].strip():
                parts_txt.append(p["text"].strip())
            elif isinstance(p.get("functionCall"), dict):
                fc = p["functionCall"]
                parts_txt.append(f"CALL {fc.get('name')}({json.dumps(fc.get('args') or {}, ensure_ascii=False)[:600]})")
            elif isinstance(p.get("functionResponse"), dict):
                fr = p["functionResponse"]
                resp = fr.get("response")
                out_s = json.dumps(resp, ensure_ascii=False) if isinstance(resp, dict) else str(resp)
                parts_txt.append(f"TOOL_RESULT({fr.get('name')}): {out_s[:2200]}")
        if parts_txt:
            history_lines.append(f"{role}: " + "\n".join(parts_txt))

    header = "\n\n".join(header_parts)
    footer = "\n\n".join(footer_parts)
    fixed_len = len(header) + len(footer) + 64
    hist_budget = max(2000, max_chars - fixed_len)

    # Keep the most recent conversation turns intact, trimming only older turns from the front
    kept_hist: list[str] = []
    used = 0
    for ln in reversed(history_lines):
        if used + len(ln) + 2 > hist_budget and kept_hist:
            break
        kept_hist.append(ln)
        used += len(ln) + 2
    kept_hist.reverse()

    sections = [header]
    if kept_hist:
        sections.append("[CONVERSATION]\n" + "\n\n".join(kept_hist))
    if footer:
        sections.append(footer)
    return "\n\n".join(sections).strip()


def _parse_chat_anon_tool_calls(reply: str, decls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract one or more {"functionCall": {"name": ..., "args": ...}} objects (handles arrays & comma-separated)."""
    valid_names = {str(d.get("name") or "").strip() for d in decls if d.get("name")}
    if not valid_names or not reply:
        return []
    txt = reply.strip()
    m_f = re.search(r"```(?:json)?\s*(.*)\s*```", txt, flags=re.DOTALL)
    body = m_f.group(1).strip() if m_f else txt

    candidates = [body]
    if "{" in body and "}" in body:
        inner = body[body.find("{"):body.rfind("}") + 1]
        candidates.append(inner)
        if not inner.lstrip().startswith("["):
            candidates.append(f"[{inner}]")

    def _extract_from_obj(obj: Any) -> list[dict[str, Any]]:
        items = obj if isinstance(obj, list) else [obj]
        out: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            fc = it.get("functionCall") or it.get("function_call")
            if isinstance(fc, dict):
                name = str(fc.get("name") or "").strip()
                args = fc.get("args")
                if name in valid_names:
                    out.append({"name": name, "args": args if isinstance(args, dict) else {}})
        return out

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        found = _extract_from_obj(obj)
        if found:
            return found

    # Fallback: streaming raw_decode for consecutive JSON objects (e.g. {...},{...})
    dec = json.JSONDecoder()
    pos = 0
    found_multi: list[dict[str, Any]] = []
    while pos < len(body):
        nxt = body.find("{", pos)
        if nxt == -1:
            break
        try:
            obj, end = dec.raw_decode(body, nxt)
        except Exception:
            pos = nxt + 1
            continue
        found_multi.extend(_extract_from_obj(obj))
        pos = end
    return found_multi


def _parse_chat_anon_tool_call(reply: str, decls: list[dict[str, Any]]) -> dict[str, Any] | None:
    calls = _parse_chat_anon_tool_calls(reply, decls)
    return calls[0] if calls else None


def _build_chat_anon_messages(
    gp: dict[str, Any],
    decls: list[dict[str, Any]],
    mode: str,
    json_mode: bool,
    extra_note: str,
    max_chars: int = 32_000,
) -> list[dict[str, str]]:
    """Build native multi-turn messages array (system/user/assistant) for chat.py relays.

    Preserves turn-by-turn history cleanly for accurate multi-step reasoning and tool loops.
    """
    sys_text = _extract_system_text(gp, extra_note="")
    allow_tools = bool(decls) and mode != "NONE" and not json_mode

    sys_parts: list[str] = [
        "[RENDERING FORMAT]\n"
        "You are replying in a plain terminal CLI that supports standard Markdown ONLY. "
        "NEVER output <box>, <row>, <col>, <icon>, <divider>, <card>, <grid>, <spacer>, or any custom UI/XML/JSX tags. "
        "Use clean standard Markdown (headings, bold, bullets, numbered lists, code blocks, `---`) only."
    ]

    if allow_tools:
        tool_lines = []
        for d in decls[:48]:
            name = str(d.get("name") or "").strip()
            if not name:
                continue
            desc = str(d.get("description") or "").strip().replace("\n", " ")[:120]
            raw_params = d.get("parameters") or d.get("parametersJsonSchema") or {}
            props = raw_params.get("properties") if isinstance(raw_params, dict) else {}
            req = set(raw_params.get("required") or []) if isinstance(raw_params, dict) else set()
            p_list = [f"{k}{'*' if k in req else ''}" for k in (props.keys() if isinstance(props, dict) else [])][:10]
            sig = f"({', '.join(p_list)})" if p_list else "()"
            tool_lines.append(f"- {name}{sig}: {desc}")
        if tool_lines:
            sys_parts.append(
                "[TOOL CALLING PROTOCOL — MANDATORY]\n"
                "You are an autonomous agent WITH REAL DIRECT ACCESS to the user's Android/Termux files, shell, browser, Gmail, and web via the tools below.\n"
                "Whenever you need to inspect/read/list/search/run/edit/open/browse/apply ANYTHING, output ONLY ONE raw JSON object and nothing else:\n"
                '{"functionCall":{"name":"<tool_name>","args":{...}}}\n'
                "For example: {\"functionCall\":{\"name\":\"run_shell_command\",\"args\":{\"command\":\"ls -la\"}}}\n"
                "When all steps are complete or no tool is needed, reply in clean Markdown plain text.\n"
                "Available tools (* = required param):\n" + "\n".join(tool_lines)
            )
    elif json_mode:
        sys_parts.append("[OUTPUT FORMAT]\nRespond with valid JSON ONLY (no markdown fences, no commentary).")

    if sys_text:
        sys_parts.append(f"[SYSTEM INSTRUCTIONS]\n{sys_text[:2500]}")

    system_msg = "\n\n".join(sys_parts).strip()

    conv_msgs: list[dict[str, str]] = []
    for turn in gp.get("contents") or []:
        if not isinstance(turn, dict):
            continue
        raw_role = str(turn.get("role") or "user").lower()
        role = "assistant" if raw_role == "model" else "user"
        parts_txt: list[str] = []
        for p in turn.get("parts") or []:
            if not isinstance(p, dict) or p.get("thought") is True:
                continue
            if isinstance(p.get("text"), str) and p["text"].strip():
                parts_txt.append(p["text"].strip())
            elif isinstance(p.get("functionCall"), dict):
                fc = p["functionCall"]
                parts_txt.append(
                    json.dumps({"functionCall": {"name": fc.get("name"), "args": fc.get("args") or {}}}, ensure_ascii=False)[:1200]
                )
            elif isinstance(p.get("functionResponse"), dict):
                fr = p["functionResponse"]
                resp = fr.get("response")
                out_s = json.dumps(resp, ensure_ascii=False) if isinstance(resp, dict) else str(resp)
                parts_txt.append(f"TOOL_RESULT({fr.get('name')}): {out_s[:2800]}")
        if parts_txt:
            body = "\n".join(parts_txt)
            # Merge consecutive same-role messages to keep turn alternation clean
            if conv_msgs and conv_msgs[-1]["role"] == role:
                conv_msgs[-1]["content"] += "\n\n" + body
            else:
                conv_msgs.append({"role": role, "content": body})

    if extra_note and extra_note.strip():
        note = extra_note.strip()
        if conv_msgs and conv_msgs[-1]["role"] == "user":
            conv_msgs[-1]["content"] += "\n\n" + note
        else:
            conv_msgs.append({"role": "user", "content": note})

    if allow_tools and conv_msgs and conv_msgs[-1]["role"] == "user":
        conv_msgs[-1]["content"] += (
            "\n\n[REMINDER: If a tool is needed, reply ONLY with raw JSON "
            '{"functionCall":{"name":"<tool>","args":{...}}}. Otherwise answer clearly.]'
        )

    # Trim oldest turns first while keeping system message and latest turns intact
    hist_budget = max(2000, max_chars - len(system_msg) - 128)
    kept: list[dict[str, str]] = []
    used = 0
    for m in reversed(conv_msgs):
        mlen = len(m["content"]) + 24
        if used + mlen > hist_budget and kept:
            break
        kept.append(m)
        used += mlen
    kept.reverse()

    out_msgs: list[dict[str, str]] = []
    if system_msg:
        out_msgs.append({"role": "system", "content": system_msg})
    out_msgs.extend(kept)
    return out_msgs


def _call_chat_anon_native(
    tier: dict[str, Any],
    gp: dict[str, Any],
    decls: list[dict[str, Any]],
    mode: str,
    json_mode: bool,
    extra_note: str,
) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, Any] | None]:
    """Call deployed chat.py HTTP relays with strict round-robin server rotation per prompt."""
    global _CHAT_ANON_LAST_SERVER
    servers = _load_chat_anon_servers()
    if not servers:
        return None, None, None

    # Advance round-robin cursor ONCE per prompt so consecutive prompts hit different servers
    with _LOCK:
        start = _RR_CURSOR.get("chat_anon", 0) % len(servers)
        _RR_CURSOR["chat_anon"] = (start + 1) % len(servers)
    ordered = servers[start:] + servers[:start]

    max_chars = int(tier.get("max_chars", 32_000))
    messages = _build_chat_anon_messages(gp, decls, mode, json_mode, extra_note, max_chars=max_chars)
    if not messages:
        return None, None, None
    total_prompt_chars = sum(len(m["content"]) for m in messages)

    allow_tools = bool(decls) and mode != "NONE" and not json_mode
    deadline = time.time() + float(tier.get("tier_budget", 30.0))
    timeout = tier.get("timeout", (4, 22))
    headers = {"Content-Type": "application/json", "X-Relay-Key": CHAT_ANON_RELAY_KEY}

    for srv in ordered:
        if time.time() >= deadline:
            break
        sname = srv["name"]
        surl = srv["url"]
        if _is_cooled(f"chat_anon:srv:{sname}"):
            continue
        t0 = time.time()
        try:
            r = requests.post(surl, headers=headers, json={"messages": messages}, timeout=timeout)
            dt = round(time.time() - t0, 2)
            if r.status_code != 200:
                cd_s = 120.0 if r.status_code == 429 else 45.0
                _cooldown(f"chat_anon:srv:{sname}", cd_s)
                print(f"[native] chat_anon:{sname} HTTP {r.status_code} ({dt}s) cd={int(cd_s)}s", file=sys.stderr, flush=True)
                continue
            data = r.json()
            reply = _clean_chatgpt_genui(str(data.get("reply") or "").strip())
            if not data.get("ok") or not reply:
                _cooldown(f"chat_anon:srv:{sname}", 30.0)
                print(f"[native] chat_anon:{sname} empty/error ({dt}s): {str(data.get('error') or '')[:100]}", file=sys.stderr, flush=True)
                continue

            parts_out: list[dict[str, Any]] = []
            if allow_tools:
                fcs = _parse_chat_anon_tool_calls(reply, decls)
                if fcs:
                    for fc in fcs:
                        parts_out.append({"functionCall": fc})
                elif '"functionCall"' in reply or '"function_call"' in reply:
                    # Broken/truncated raw functionCall JSON -> NEVER leak as plain text; fall back to native brain!
                    print(
                        f"[native] chat_anon:{sname} unparseable/truncated functionCall JSON, falling back to native brain",
                        file=sys.stderr,
                        flush=True,
                    )
                    return None, None, None
                elif _CHAT_ANON_NO_ACCESS_RE.search(reply):
                    # Chat.py falsely claimed it lacks local tool access -> hand off to native tool-calling brain
                    print(
                        f"[native] chat_anon:{sname} false no-access reply, falling back to native tool brain",
                        file=sys.stderr,
                        flush=True,
                    )
                    return None, None, None
            if not parts_out:
                parts_out.append({"text": reply})

            used_model = str(data.get("model") or "gpt-4o-mini")
            label = f"chatpy@{sname}"
            with _LOCK:
                _CHAT_ANON_LAST_SERVER = sname
                _CHAT_ANON_HITS[sname] = _CHAT_ANON_HITS.get(sname, 0) + 1
            in_tok = max(1, total_prompt_chars // 4)
            out_tok = max(1, len(reply) // 4)
            usage = {
                "promptTokenCount": in_tok,
                "candidatesTokenCount": out_tok,
                "totalTokenCount": in_tok + out_tok,
            }
            has_fc = any("functionCall" in p for p in parts_out)
            print(f"[native] OK {label} ({used_model}, {dt}s) parts={len(parts_out)} fc={has_fc}", file=sys.stderr, flush=True)
            return parts_out, label, usage
        except requests.exceptions.Timeout:
            _cooldown(f"chat_anon:srv:{sname}", 60.0)
            print(f"[native] chat_anon:{sname} TIMEOUT", file=sys.stderr, flush=True)
        except Exception as e:
            _cooldown(f"chat_anon:srv:{sname}", 45.0)
            print(f"[native] chat_anon:{sname} ERR {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return None, None, None


_TOOL_ACTION_HINT_RE = re.compile(
    r"(?:"
    r"/sdcard|/storage|/data|~/|\.py\b|\.js\b|\.java\b|\.kt\b|\.php\b|\.apk\b|\.apks\b|\.xapk\b|\.pdf\b|\.docx?\b|\.json\b|\.txt\b|"
    r"https?://|\bwww\.|"
    r"\b(?:ls|cat|grep|find|unzip|apktool|jadx|gradle|npm|git|ssh|curl|python3?)\b|"
    r"\b(?:cv|resume|download|folder|file|email|mail|gmail|inbox|job|jobs|apply|browser|website|search|google|"
    r"run|exec|execute|read|edit|write|create|build|compile|sign|decompile|delete|remove|trash|clean|check|recheck|inspect|analyze|audit|fix|debug|patch|deploy|push|install)\b|"
    r"\b(?:padh\w*|batao.*file|dhundh\w*|khol\w*|dekho|dekh\w*|banao|bhej\w*|hatao|hatado|kardo|karo.*apply|karli|ho gaya)\b"
    r")",
    flags=re.IGNORECASE,
)


def _needs_native_tools(gp: dict[str, Any], decls: list[dict[str, Any]], mode: str, json_mode: bool) -> bool:
    """Return True when the turn requires reliable native multi-step tool calling."""
    if json_mode or mode == "NONE" or not decls:
        return False
    if mode == "ANY":
        return True
    contents = gp.get("contents") or []
    if not contents:
        return False
    # Already inside a multi-step tool loop? Keep it on native tool-calling brains!
    for turn in contents[-3:]:
        for p in turn.get("parts") or []:
            if isinstance(p, dict) and ("functionCall" in p or "functionResponse" in p):
                return True
    # Check latest human prompt for action/file/command/web/job/email intent
    for turn in reversed(contents):
        if turn.get("role") == "user":
            txt = " ".join(
                p["text"] for p in (turn.get("parts") or [])
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            ).strip()
            if txt:
                return bool(_TOOL_ACTION_HINT_RE.search(txt))
    return False


def _extract_last_user_text(gp: dict[str, Any]) -> str:
    for turn in reversed(gp.get("contents") or []):
        if turn.get("role") == "user":
            t = " ".join(
                p["text"] for p in (turn.get("parts") or [])
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            ).strip()
            if t:
                return t
    return ""


def polish_final_with_chat_anon(
    gp: dict[str, Any],
    draft_text: str,
    timeout: tuple[float, float] = (4, 20),
    tier_budget: float = 24.0,
) -> tuple[str | None, str | None]:
    """Rewrite/polish a verified final answer via anon_chat.Sentinel (/polish), letting the AI mirror the user's language."""
    global _CHAT_ANON_LAST_SERVER
    if not draft_text or not draft_text.strip():
        return None, None
    servers = _load_chat_anon_servers()
    if not servers:
        return None, None

    last_user = _extract_last_user_text(gp)

    polish_prompt = (
        "[RENDERING FORMAT]\n"
        "You are replying in a plain terminal CLI that supports standard Markdown ONLY. "
        "NEVER output <box>, <row>, <col>, <icon>, <divider>, <card>, <grid>, <spacer>, or any custom UI/XML/JSX tags. "
        "Use clean standard Markdown (headings, bold, bullets, numbered lists, tables, code blocks, `---`) only.\n\n"
        "[TASK — FINAL ANSWER WRITER]\n"
        "An autonomous agent already executed all needed tools and produced the VERIFIED DRAFT ANSWER below. "
        "Rewrite it into a super-clean, visually polished, scannable multi-line Markdown response.\n"
        "STYLE & RULES:\n"
        "1. Naturally mirror the exact language, script, and tone of `[USER REQUEST]` — ignore the language of `[VERIFIED DRAFT ANSWER]` when choosing which language to write in.\n"
        "2. FORMATTING: Use short headings, crisp multi-line bullet points (`-` / `▸`), subtle relevant emojis (e.g. ✅ 🚀 🎨 🔧 📄), and arrows (`→`) so the answer looks sharp and easy to scan — NEVER dump a flat plain paragraph.\n"
        "3. NO FULL CODE DUMPS: Do NOT paste full source files or long code blocks — files are already written/edited. Summarize only touched file paths and key features/changes.\n"
        "4. Preserve every exact fact, file path, number, URL, command, status, and error from `[VERIFIED DRAFT ANSWER]` — never invent fake edits or features.\n"
        "5. Do NOT say 'I don't have access' or ask the user to save/run things already done. Do NOT output any JSON functionCall.\n\n"
        f"[USER REQUEST]\n{last_user[:1200]}\n\n"
        f"[VERIFIED DRAFT ANSWER]\n{draft_text[:12000]}\n\n"
        "Output ONLY the final Markdown answer in the user's natural language:"
    )

    with _LOCK:
        start = _RR_CURSOR.get("chat_anon", 0) % len(servers)
        _RR_CURSOR["chat_anon"] = (start + 1) % len(servers)
    ordered = servers[start:] + servers[:start]

    deadline = time.time() + tier_budget
    headers = {"Content-Type": "application/json", "X-Relay-Key": CHAT_ANON_RELAY_KEY}

    # Pass 1: try dedicated anon_chat.Sentinel (/polish) across all relays first;
    # Pass 2: only if every /polish endpoint is unavailable, fall back to /chat (chatpy).
    for pass_name in ("polish", "chat"):
        for srv in ordered:
            if time.time() >= deadline:
                break
            sname = srv["name"]
            chat_url = srv["url"]
            polish_url = srv.get("polish_url") or (chat_url[:-5] + "/polish" if chat_url.endswith("/chat") else chat_url)
            if _is_cooled(f"chat_anon:srv:{sname}"):
                continue
            target_url = polish_url if pass_name == "polish" else chat_url
            used_backend = "chatgpt-anon" if pass_name == "polish" else "chatpy"
            t0 = time.time()
            try:
                r = requests.post(target_url, headers=headers, json={"prompt": polish_prompt}, timeout=timeout)
                dt = round(time.time() - t0, 2)
                if r.status_code in (404, 503) and pass_name == "polish":
                    continue
                if r.status_code != 200:
                    _cooldown(f"chat_anon:srv:{sname}", 120.0 if r.status_code == 429 else 45.0)
                    print(f"[native] polish {used_backend}:{sname} HTTP {r.status_code} ({dt}s)", file=sys.stderr, flush=True)
                    continue
                data = r.json()
                reply = _clean_chatgpt_genui(str(data.get("reply") or "").strip())
                if not data.get("ok") or not reply:
                    _cooldown(f"chat_anon:srv:{sname}", 30.0)
                    continue
                if _CHAT_ANON_NO_ACCESS_RE.search(reply):
                    print(f"[native] polish {used_backend}:{sname} false no-access, keeping native draft", file=sys.stderr, flush=True)
                    continue
                label = f"{used_backend}@{sname}"
                with _LOCK:
                    _CHAT_ANON_LAST_SERVER = sname
                    _CHAT_ANON_HITS[sname] = _CHAT_ANON_HITS.get(sname, 0) + 1
                print(f"[native] POLISH OK {label} ({dt}s) in={len(draft_text)} out={len(reply)}", file=sys.stderr, flush=True)
                return reply, label
            except Exception as e:
                _cooldown(f"chat_anon:srv:{sname}", 45.0)
                print(f"[native] polish {used_backend}:{sname} ERR {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return None, None


def call_native_turn(
    gp: dict[str, Any],
    decls: list[dict[str, Any]],
    mode: str,
    json_mode: bool,
    extra_note: str = "",
    is_greeting: bool = False,
    skip_models: set[str] | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, Any] | None]:
    """Run one turn natively across verified live tiers with automatic failover.

    Returns (parts_list, model_label, usage_dict) or (None, None, None).
    Each element in parts_list is either {"functionCall": {"name": ..., "args": {...}}}
    or {"text": "..."}.
    """
    tiers = GREETING_TIERS if is_greeting else DEFAULT_TIERS
    skip = skip_models or set()
    est_chars = _estimate_payload_chars(gp)

    # Smart routing:
    # - Tool/action/file-edit turns -> native JSON-schema brains FIRST (Gemini/Agnes/Groq) with chat.py as fallback
    # - Simple chat/greeting/text turns -> chat.py multi-server relay FIRST (saves API quota)
    p1 = [t for t in tiers if t["provider"] == "chat_anon"]
    rest = [t for t in tiers if t["provider"] != "chat_anon"]
    rest_ordered = [t for t in rest if t["max_chars"] >= est_chars] + [
        t for t in rest if t["max_chars"] < est_chars
    ]
    if is_greeting:
        ordered = tiers
    elif _needs_native_tools(gp, decls, mode, json_mode):
        ordered = rest_ordered + p1
    else:
        ordered = p1 + rest_ordered

    for tier in ordered:
        model_id = tier["model"]
        short_id = model_id.split("/")[-1]
        if (
            model_id in skip
            or short_id in skip
            or any(s.startswith((f"{model_id}@", "chatgpt-anon@")) for s in skip if tier["provider"] == "chat_anon")
            or any(s.startswith(f"{model_id}@") for s in skip)
        ):
            continue
        if tier["provider"] == "chat_anon":
            parts, label, usage = _call_chat_anon_native(tier, gp, decls, mode, json_mode, extra_note)
        elif tier["provider"] == "gemini":
            parts, label, usage = _call_gemini_native(tier, gp, decls, mode, json_mode, extra_note)
        else:
            parts, label, usage = _call_openai_compat_native(tier, gp, decls, mode, json_mode, extra_note)
        if parts:
            return parts, label, usage
    return None, None, None
