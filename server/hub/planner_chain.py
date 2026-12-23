#!/usr/bin/env python3
"""Multi-API strategic planner chain for heavy/failing agent turns.

Default execution remains on ChatOn (omni_chaton_gpt4o_mini). When a tool failure,
duplicate loop, or stuck state is detected, this module queries external reasoning
APIs (Gemini -> Groq -> OpenRouter -> Agnes) using keys from /sdcard/apis/ and
/sdcard/termux/cliviperp/ to generate a concise recovery plan for ChatOn to execute.
"""

import json
import os
import re
import sys
import time
import requests

_KEY_COOLDOWNS: dict[str, float] = {}
_PLAN_CACHE: dict[str, tuple[float, str]] = {}

GEMINI_MODELS = (
    "gemini-4-hydrogen",
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemma-4-26b-a4b-it",
)

FAILURE_TEXT_MARKERS = (
    "error:",
    '"error":',
    '"clicked": false',
    '"iserror": true',
    "bad request",
    "element not found",
    "input not found",
    "no clickable element",
    "not found for",
    "invalid selector",
    "timed out",
    "failed to",
    "unable to",
    "session not created",
    "bad zipfile offset",
    "extra bytes at beginning",
    "central directory",
    "cannot find or open",
    "no such file or directory",
    "enoent",
)

MODEL_GAVE_UP_MARKERS = (
    "dikkat aa rahi",
    "nahi mil raha",
    "nahi mil rahe",
    "fail hua",
    "failed",
    "unable to",
    "cannot find",
    "could not find",
    "niche diye",
    "dobara try",
)


def _read_lines(path: str, prefix: str) -> list[str]:
    if not os.path.isfile(path):
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for ln in f:
                s = ln.strip()
                if s.startswith(prefix) and s not in out:
                    out.append(s)
    except Exception:
        pass
    return out


def _env_keys(env_name: str, prefix: str = "") -> list[str]:
    raw = os.environ.get(env_name, "")
    out: list[str] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        if prefix and not s.startswith(prefix):
            continue
        if s not in out:
            out.append(s)
    return out


def _db_contributed_keys(provider: str) -> list[str]:
    """Load globally contributed valid keys from Unified Hub SQLite DB if present."""
    try:
        import sqlite3
        from pathlib import Path
        data_dir = Path(os.environ.get("HUB_DATA_DIR", str(Path(__file__).resolve().parent / "data")))
        if not data_dir.is_absolute():
            data_dir = (Path(__file__).resolve().parent / data_dir).resolve()
        db_path = data_dir / "unified_hub.db"
        if not db_path.is_file():
            return []
        with sqlite3.connect(str(db_path), timeout=3.0) as conn:
            rows = conn.execute(
                "SELECT api_key FROM contributed_keys WHERE provider = ? AND is_active = 1 ORDER BY created_at DESC",
                (provider.lower(),),
            ).fetchall()
        return [str(r[0]) for r in rows if r and r[0]]
    except Exception:
        return []


def _load_gemini_keys() -> list[str]:
    keys = _env_keys("GEMINI_API_KEYS")
    for k in _db_contributed_keys("gemini"):
        if k not in keys:
            keys.append(k)
    for k in _read_lines("/sdcard/apis/geminiapi.txt", "AIza"):
        if k not in keys:
            keys.append(k)
    return keys


def _load_groq_keys() -> list[str]:
    keys = _env_keys("GROQ_API_KEYS")
    for k in _read_lines("/sdcard/apis/groq_api.txt", "gsk_"):
        if k not in keys:
            keys.append(k)
    return keys


def _load_openrouter_keys() -> list[str]:
    keys = _env_keys("OPENROUTER_API_KEYS")
    for k in _db_contributed_keys("openrouter"):
        if k not in keys:
            keys.append(k)
    for k in _read_lines("/sdcard/apis/openrouterapi_key.txt", "sk-or-"):
        if k not in keys:
            keys.append(k)
    return keys


def _load_agnes_keys() -> list[str]:
    keys = _env_keys("AGNES_API_KEYS")
    return keys


def _is_cooled(key: str) -> bool:
    return _KEY_COOLDOWNS.get(key, 0.0) > time.time()


def _cooldown(key: str, status_code: int) -> None:
    if status_code in (401, 403):
        _KEY_COOLDOWNS[key] = time.time() + 21600.0
    elif status_code == 504:
        _KEY_COOLDOWNS[key] = time.time() + 300.0
    elif status_code in (429, 404):
        _KEY_COOLDOWNS[key] = time.time() + 120.0
    else:
        _KEY_COOLDOWNS[key] = time.time() + 45.0


def _call_gemini(prompt: str) -> tuple[str | None, str | None]:
    keys = _load_gemini_keys()
    deadline = time.time() + 18.0
    for model in GEMINI_MODELS:
        if time.time() >= deadline:
            break
        if _is_cooled(f"gmodel:{model}"):
            continue
        model_attempts = 0
        for key in keys:
            if time.time() >= deadline or model_attempts >= 2:
                break
            if _is_cooled(key) or _is_cooled(f"{key}:{model}"):
                continue
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            try:
                r = requests.post(
                    url,
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 650},
                    },
                    timeout=(3, 6),
                )
                if r.status_code != 200:
                    if r.status_code in (400, 401, 403):
                        _cooldown(key, r.status_code)
                    else:
                        _cooldown(f"{key}:{model}", r.status_code)
                        model_attempts += 1
                    continue
                cands = r.json().get("candidates") or []
                parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                txt = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                if txt:
                    return txt, model
            except requests.exceptions.Timeout:
                _cooldown(f"gmodel:{model}", 504)
                break
            except Exception:
                _cooldown(f"{key}:{model}", 500)
                model_attempts += 1
    return None, None


def _call_openai_compat(url: str, keys: list[str], models: list[str], prompt: str, label: str) -> str | None:
    for key in keys:
        if _is_cooled(key):
            continue
        for model in models:
            try:
                r = requests.post(
                    url,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.2,
                        "max_tokens": 550,
                    },
                    timeout=(4, 15),
                )
                if r.status_code != 200:
                    if r.status_code in (401, 403, 429):
                        _cooldown(key, r.status_code)
                        break
                    continue
                choices = r.json().get("choices") or []
                txt = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                if txt:
                    return txt
            except Exception:
                _cooldown(key, 500)
                break
    return None


def detect_tool_failure(contents: list[dict]) -> str | None:
    """Return a short reason string if recent tool results show an error or repeated empty results."""
    if not contents:
        return None
    recent_fr_texts: list[tuple[str, str]] = []
    for turn in contents[-6:]:
        for p in turn.get("parts") or []:
            if isinstance(p, dict) and "functionResponse" in p:
                fr = p["functionResponse"]
                name = str(fr.get("name") or "")
                resp = fr.get("response")
                if isinstance(resp, dict) and "error" in resp:
                    return f"tool_error:{name}:{str(resp['error'])[:100]}"
                txt = (
                    (resp.get("output") or resp.get("content") or json.dumps(resp, ensure_ascii=False))
                    if isinstance(resp, dict)
                    else str(resp)
                )
                recent_fr_texts.append((name, txt))

    if not recent_fr_texts:
        return None

    last_name, last_txt = recent_fr_texts[-1]
    low = last_txt.lower()
    if any(m in low for m in FAILURE_TEXT_MARKERS):
        return f"tool_failed:{last_name}:{last_txt[:100]}"

    # Detect repeated empty/zero-match/blank-page results across last 2 tool responses
    if len(recent_fr_texts) >= 2:
        zero_hits = sum(
            1
            for _, t in recent_fr_texts[-2:]
            if re.search(r'"(?:count|returned)":\s*0\b', t)
            or (re.search(r'"title":\s*""', t) and re.search(r'"text":\s*""', t))
            or re.search(r'"result":\s*null\b', t)
        )
        if zero_hits >= 2:
            return f"repeated_zero_results:{last_name}"

    return None


def model_looks_stuck(reply: str, contents: list[dict]) -> bool:
    """Return True if ChatOn gave up / stalled right after tool calls or errors."""
    if not reply:
        return True
    low = reply.lower()
    if any(m in low for m in MODEL_GAVE_UP_MARKERS):
        return bool(detect_tool_failure(contents) or len(contents) >= 4)
    return False


def _fit_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    marker = f"\n...(middle trimmed to fit {max_chars:,} char limit)...\n"
    if max_chars <= len(marker) + 64:
        return text[-max_chars:]
    avail = max_chars - len(marker)
    head = int(avail * 0.35)
    return text[:head] + marker + text[-(avail - head):]


def _query_chain(prompt_text: str) -> tuple[str | None, str | None]:
    """Query capacity-matched providers: Gemini (400K) -> Agnes (500K) -> OpenRouter (200K) -> Groq (24K)."""
    n = len(prompt_text)
    providers = [
        ("gemini", 400_000, lambda txt: _call_gemini(txt)),
        (
            "agnes-2.5-pro",
            500_000,
            lambda txt: (
                _call_openai_compat(
                    "https://apihub.agnes-ai.com/v1/chat/completions",
                    _load_agnes_keys(),
                    ["agnes-2.5-pro", "agnes-2.5-flash"],
                    txt,
                    "agnes",
                ),
                "agnes-2.5-pro",
            ),
        ),
        (
            "openrouter-free",
            200_000,
            lambda txt: (
                _call_openai_compat(
                    "https://openrouter.ai/api/v1/chat/completions",
                    _load_openrouter_keys(),
                    ["openrouter/free"],
                    txt,
                    "openrouter",
                ),
                "openrouter-free",
            ),
        ),
        (
            "groq",
            24_000,
            lambda txt: (
                _call_openai_compat(
                    "https://api.groq.com/openai/v1/chat/completions",
                    _load_groq_keys(),
                    ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
                    txt,
                    "groq",
                ),
                "groq",
            ),
        ),
    ]

    # Pass 1: only providers that fit full prompt without trimming; Pass 2: fallback with per-provider fit
    ordered = [p for p in providers if p[1] >= n] + [p for p in providers if p[1] < n]
    for label, cap, fn in ordered:
        txt, prov = fn(_fit_text(prompt_text, cap))
        if txt:
            return txt, prov or label
    return None, None


def call_big_model_turn(exec_prompt: str) -> tuple[str | None, str | None]:
    """Directly execute a tool/reply turn via capacity-aware external model chain."""
    capped = _fit_text(exec_prompt, 500_000)
    res, provider = _query_chain(capped)
    if res:
        print(f"[big_model_exec] provider={provider} in_chars={len(exec_prompt)} sent_chars={len(capped)} out_len={len(res)}", file=sys.stderr, flush=True)
    return res, provider


def build_recovery_plan(
    user_goal: str,
    recent_trace: str,
    tool_names: list[str],
    failure_reason: str,
) -> tuple[str | None, str | None]:
    """Query Gemini -> Groq -> OpenRouter -> Agnes to create a concise recovery plan for ChatOn."""
    cache_key = f"{user_goal[:160]}|{failure_reason[:120]}"
    cached = _PLAN_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < 60.0:
        return cached[1], "cache"

    planner_prompt = (
        "You are a senior troubleshooting planner helping a smaller executor model (ChatOn) recover from a failed or stuck step.\n"
        "Analyze WHY the step failed and output ONLY a concise, actionable recovery plan (max 5 numbered steps) telling ChatOn:\n"
        "1. Root cause of the failure.\n"
        "2. Exact next tool call + exact arguments/strategy to use (never repeat the failed call unchanged; "
        "use browser_eval_js / browser_get_text / browser_get_inputs / analyze_email_senders / search_emails when stuck; "
        "remember ChatOn executes the tools, you only write the plan).\n"
        "3. If a page returns blank title='' and text='' and count=0 twice (e.g. headless bot/JS block on naukrigulf.com), tell ChatOn to call browser_back ONLY if an earlier working job page was loaded, or else STOP calling DOM getters and report the blank-page block & URL directly to the user.\n"
        "4. If any hard blocker exists (CAPTCHA, missing password, 2FA, blank blocked page), instruct ChatOn to report the exact blocker & URL to the user.\n"
        "5. STRICT TARGET FIDELITY: NEVER tell ChatOn to switch to, unzip, decompile, or inspect a different app/APK/folder than the exact target named in USER GOAL (even if the requested file fails, is missing, or is corrupt). If an .apks/.apk gives ZIP/header errors, instruct ChatOn to run 'ls -lh', 'file', and 'unzip -l' (never 'ls -R /storage/emulated/0/') and report the exact issue to the user.\n\n"
        f"USER GOAL: {user_goal[:500]}\n"
        f"FAILURE SIGNAL: {failure_reason[:250]}\n"
        f"AVAILABLE TOOLS: {', '.join(tool_names[:48])}\n"
        f"RECENT TRACE:\n{recent_trace[-2600:]}\n\n"
        "Output ONLY the concise recovery plan in plain text (no JSON functionCall):"
    )

    raw_plan, label = _query_chain(planner_prompt)
    if raw_plan and label:
        clean_plan = re.sub(r"\s+", " ", raw_plan).strip()[:900]
        _PLAN_CACHE[cache_key] = (time.time(), clean_plan)
        if len(_PLAN_CACHE) > 40:
            oldest = next(iter(_PLAN_CACHE))
            _PLAN_CACHE.pop(oldest, None)
        print(f"[planner] trigger={failure_reason[:70]} provider={label} plan_len={len(clean_plan)}", file=sys.stderr, flush=True)
        return clean_plan, label

    print(f"[planner] all external planner APIs failed for trigger={failure_reason[:70]}", file=sys.stderr, flush=True)
    return None, None
