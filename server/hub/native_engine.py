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
import re
import sys
import threading
import time
import uuid
from typing import Any

import requests

from . import planner_chain

_LOCK = threading.Lock()
_COOLDOWNS: dict[str, float] = {}
_RR_CURSOR: dict[str, int] = {}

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

# Verified live tiers ordered by intelligence + native tool reliability + speed
DEFAULT_TIERS: list[dict[str, Any]] = [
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
    dead_g = sum(1 for k in active_cd if k.startswith("gemini:key:"))
    return {
        "tiers": [f"{t['provider']}:{t['model']}" for t in DEFAULT_TIERS],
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

    # Order tiers: keep intelligence order, defer small-cap providers if full payload exceeds them
    ordered = [t for t in tiers if t["max_chars"] >= est_chars] + [
        t for t in tiers if t["max_chars"] < est_chars
    ]
    if is_greeting:
        ordered = tiers

    for tier in ordered:
        model_id = tier["model"]
        short_id = model_id.split("/")[-1]
        if model_id in skip or short_id in skip:
            continue
        if tier["provider"] == "gemini":
            parts, label, usage = _call_gemini_native(tier, gp, decls, mode, json_mode, extra_note)
        else:
            parts, label, usage = _call_openai_compat_native(tier, gp, decls, mode, json_mode, extra_note)
        if parts:
            return parts, label, usage
    return None, None, None
