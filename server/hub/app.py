"""FastAPI application for Unified Hub (OpenAI + Gemini compatible single AI gateway)."""

from __future__ import annotations

from collections import defaultdict, deque
import json
import os
import re
import threading
import time
import uuid
from typing import Any

import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import __version__
from . import native_engine
from .auth import (
    BONUS_TOKENS_PER_KEY_DAY,
    DEFAULT_FREE_TOKENS,
    NPR_PER_5M_TOKENS,
    KeyStore,
    extract_api_key,
    verify_admin_secret,
)
from .config import load_settings
from .prompt_engine import (
    build_gemini_prompt,
    count_recent_web_searches,
    is_destructive_shell_call,
    mk_gemini_response,
    mk_openai_response,
    normalize_fc,
    parse_tool_call,
    strip_fences,
)
from .router import SmartRouter


settings = load_settings()
store = KeyStore(settings.db_path)
router = SmartRouter(settings.providers)

app = FastAPI(
    title="Unified Hub AI Gateway",
    version=__version__,
    description=(
        "Multi-provider character-aware AI gateway exposing OpenAI-compatible (/v1/*) "
        "and Gemini-compatible (/v1beta/*) endpoints with multi-tenant API keys and usage metering."
    ),
)


class CreateKeyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    plan: str = Field(default="free", max_length=40)
    daily_request_limit: int = Field(default=0, ge=0)
    daily_char_limit: int = Field(default=0, ge=0)
    free_tokens: int = Field(default=DEFAULT_FREE_TOKENS, ge=0)
    paid_tokens: int = Field(default=0, ge=0)


class TopupRequest(BaseModel):
    amount_npr: float = Field(default=0.0, ge=0.0)
    tokens: int = Field(default=0, ge=0)
    note: str = Field(default="", max_length=200)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=160)
    password: str = Field(..., min_length=8, max_length=128)
    name: str = Field(default="", max_length=100)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=160)
    password: str = Field(..., min_length=1, max_length=128)


class ContributeKeyRequest(BaseModel):
    provider: str = Field(..., pattern="^(gemini|openrouter)$")
    api_key: str = Field(..., min_length=12, max_length=256)
    source_email: str = Field(..., min_length=5, max_length=160)


# Sliding-window per-IP rate limiter for auth endpoints (anti brute-force)
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


def _check_rate_limit(request: Request, bucket: str, max_hits: int = 12, window_s: int = 60) -> None:
    ip = (request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    key = f"{bucket}:{ip}"
    now = time.monotonic()
    with _RATE_LOCK:
        dq = _RATE_BUCKETS[key]
        while dq and now - dq[0] > window_s:
            dq.popleft()
        if len(dq) >= max_hits:
            raise HTTPException(status_code=429, detail=f"Too many requests. Wait {window_s}s and retry.")
        dq.append(now)


def _require_user(
    authorization: str | None = Header(default=None),
    x_session_token: str | None = Header(default=None),
) -> dict[str, Any]:
    tok = x_session_token or ""
    if not tok and authorization:
        parts = authorization.strip().split(" ", 1)
        tok = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else authorization.strip()
    user = store.verify_session(tok)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired session token. Please login.")
    return user


def _validate_external_key_live(provider: str, raw_key: str) -> tuple[bool, str, str]:
    """Validate key by running a real generation call. Returns (ok, verified_model, error_msg)."""
    prov = provider.strip().lower()
    key = raw_key.strip()
    if prov == "gemini":
        # Prefer gemini-3.7-flash as requested; fall back to gemini-2.5-flash if 3.7 returns 404
        for mod in ("gemini-3.7-flash", "gemini-2.5-flash"):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{mod}:generateContent"
            try:
                r = requests.post(
                    url,
                    params={"key": key},
                    json={"contents": [{"parts": [{"text": "Reply with just OK"}]}]},
                    timeout=18,
                )
            except Exception as e:
                return False, "", f"Network error validating Gemini key: {e}"
            if r.status_code == 200:
                try:
                    data = r.json()
                    txt = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [{}])[0].get("text", "")
                    if str(txt).strip():
                        return True, mod, ""
                except Exception:
                    pass
                return False, "", "Gemini key returned empty response."
            if r.status_code == 404:
                continue
            return False, "", f"Gemini key rejected (HTTP {r.status_code}): {r.text[:160]}"
        return False, "", "Gemini validation model unavailable for this key."
    if prov == "openrouter":
        try:
            r = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": "openrouter/free",
                    "messages": [{"role": "user", "content": "Reply with just OK"}],
                    "max_tokens": 8,
                },
                timeout=18,
            )
        except Exception as e:
            return False, "", f"Network error validating OpenRouter key: {e}"
        if r.status_code == 200:
            try:
                data = r.json()
                txt = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
                if str(txt).strip():
                    return True, "openrouter/free", ""
            except Exception:
                pass
            return False, "", "OpenRouter key returned empty response."
        return False, "", f"OpenRouter key rejected (HTTP {r.status_code}): {r.text[:160]}"
    return False, "", "Unsupported provider."


PAYMENT_INFO = {
    "free_tier_tokens": DEFAULT_FREE_TOKENS,
    "free_tier_reset": "Every week (1,000,000 free tokens refreshed weekly)",
    "paid_rate": f"{NPR_PER_5M_TOKENS} NPR per 5,000,000 tokens",
    "contribute_bonus": f"+{BONUS_TOKENS_PER_KEY_DAY:,} tokens/day per unique verified Gemini or OpenRouter key",
    "whatsapp_approval": "+9779809642422",
    "instructions": (
        "After payment, you MUST send your payment screenshot on WhatsApp to +9779809642422 "
        "along with your registered email and key_id for manual approval."
    ),
}


def _require_tenant(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_goog_api_key: str | None = Header(default=None),
    key: str | None = Query(default=None),
) -> dict[str, Any]:
    if not settings.require_auth:
        return {"key_id": "anonymous", "name": "auth-disabled", "plan": "dev"}
    raw = extract_api_key(authorization, x_api_key, x_goog_api_key, key)
    # Also allow admin key to call inference endpoints conveniently
    if settings.admin_key and verify_admin_secret(raw, settings.admin_key):
        return {"key_id": "admin", "name": "admin", "plan": "unlimited"}
    record, err = store.verify_key(raw)
    if err:
        if "token quota exhausted" in err.lower():
            code = 402
        elif "quota" in err.lower():
            code = 429
        else:
            code = 401
        raise HTTPException(status_code=code, detail=err)
    return record  # type: ignore[return-value]


def _require_admin(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> bool:
    if not settings.admin_key:
        raise HTTPException(status_code=503, detail="HUB_ADMIN_KEY is not configured on the server")
    provided = x_admin_key or extract_api_key(authorization, x_api_key, None, None)
    if not verify_admin_secret(provided, settings.admin_key):
        raise HTTPException(status_code=401, detail="Invalid admin key")
    return True


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "unified-hub",
        "version": __version__,
        "engine": "unified-v8-native",
        "auth_required": settings.require_auth,
        "native": native_engine.get_health_snapshot(),
        "providers": router.public_provider_info(),
    }


@app.get("/pricing")
def pricing() -> dict[str, Any]:
    return PAYMENT_INFO


@app.post("/auth/register")
def auth_register(body: RegisterRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request, "register", max_hits=6, window_s=300)
    rec, err = store.register_user(email=body.email, password=body.password, name=body.name)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return {**rec, "payment": PAYMENT_INFO}


@app.post("/auth/login")
def auth_login(body: LoginRequest, request: Request) -> dict[str, Any]:
    _check_rate_limit(request, "login", max_hits=10, window_s=60)
    rec, err = store.login_user(email=body.email, password=body.password)
    if err:
        code = 429 if "locked" in err.lower() else 401
        raise HTTPException(status_code=code, detail=err)
    return {**rec, "payment": PAYMENT_INFO}


@app.get("/auth/me")
def auth_me(user: dict[str, Any] = Depends(_require_user)) -> dict[str, Any]:
    bal = store.get_balance(user["key_id"]) or {}
    contribs = store.list_user_contributions(user["user_id"])
    return {
        "user": user,
        "balance": bal,
        "contributed_keys": contribs,
        "payment": PAYMENT_INFO,
    }


@app.post("/auth/contribute-key")
def auth_contribute_key(
    body: ContributeKeyRequest,
    request: Request,
    user: dict[str, Any] = Depends(_require_user),
) -> dict[str, Any]:
    _check_rate_limit(request, "contrib", max_hits=8, window_s=300)
    prov = body.provider.strip().lower()
    env_name = "GEMINI_API_KEYS" if prov == "gemini" else "OPENROUTER_API_KEYS"
    env_keys = {k.strip() for k in os.environ.get(env_name, "").split(",") if k.strip()}
    err = store.check_contribution_allowed(prov, body.source_email, body.api_key, existing_env_keys=env_keys)
    if err:
        raise HTTPException(status_code=409, detail=err)
    ok, verified_model, val_err = _validate_external_key_live(prov, body.api_key)
    if not ok:
        raise HTTPException(status_code=400, detail=val_err)
    rec, save_err = store.save_contributed_key(
        user_id=user["user_id"],
        key_id=user["key_id"],
        provider=prov,
        source_email=body.source_email,
        raw_api_key=body.api_key,
        verified_model=verified_model,
    )
    if save_err:
        raise HTTPException(status_code=409, detail=save_err)
    return {
        "status": "accepted",
        "message": f"Key verified on {verified_model} and saved globally! +{BONUS_TOKENS_PER_KEY_DAY:,} tokens/day unlocked.",
        **rec,
    }


@app.get("/v1/balance")
def tenant_balance(tenant: dict[str, Any] = Depends(_require_tenant)) -> dict[str, Any]:
    if tenant["key_id"] in ("admin", "anonymous"):
        return {
            "key_id": tenant["key_id"],
            "plan": tenant.get("plan", "unlimited"),
            "tokens_remaining": -1,
            "pricing": {"free_tier_tokens": DEFAULT_FREE_TOKENS, "npr_per_5m_tokens": NPR_PER_5M_TOKENS},
        }
    bal = store.get_balance(tenant["key_id"])
    if not bal:
        raise HTTPException(status_code=404, detail="Key not found")
    return bal


@app.get("/v1/models")
def openai_list_models(tenant: dict[str, Any] = Depends(_require_tenant)) -> dict[str, Any]:
    now = int(time.time())
    data = [
        {"id": "unified-auto", "object": "model", "created": now, "owned_by": "unified-hub"},
    ]
    seen = {"unified-auto"}
    for p in router.providers:
        for m in p.models:
            if m not in seen:
                seen.add(m)
                data.append({"id": m, "object": "model", "created": now, "owned_by": p.name})
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
async def openai_chat_completions(
    request: Request,
    tenant: dict[str, Any] = Depends(_require_tenant),
):
    body = await request.json()
    messages = body.get("messages") or []
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=400, detail="messages array is required")
    req_model = str(body.get("model") or "unified-auto")
    stream = bool(body.get("stream", False))
    temperature = float(body.get("temperature", 0.2))
    json_mode = (body.get("response_format") or {}).get("type") == "json_object"
    preferred = body.get("provider") or None

    parts = []
    if settings.agent_identity and not any(m.get("role") == "system" for m in messages):
        parts.append(f"IDENTITY: {settings.agent_identity}")
    for m in messages:
        role = str(m.get("role", "user")).upper()
        content = m.get("content", "")
        if isinstance(content, list):
            content = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
        parts.append(f"[{role}]:\n{content}")
    prompt = "\n\n".join(parts)

    t0 = time.monotonic()
    res, errors = router.route(
        prompt,
        json_mode=json_mode,
        temperature=temperature,
        messages=messages if len(prompt) <= settings.max_total_chars else None,
        preferred_provider=preferred,
    )
    latency_ms = int((time.monotonic() - t0) * 1000)

    if not res or not res.ok:
        store.record_usage(tenant["key_id"], "/v1/chat/completions", "none", req_model, len(prompt), 0, latency_ms, 503)
        raise HTTPException(status_code=503, detail={"message": "All upstream providers failed", "errors": errors[-5:]})

    text = strip_fences(res.text) if json_mode else res.text
    rid = uuid.uuid4().hex
    store.record_usage(
        tenant["key_id"],
        "/v1/chat/completions",
        res.provider,
        res.model,
        len(prompt),
        len(text),
        latency_ms,
        200,
    )
    reported = f"{res.provider}/{res.model}"

    if stream:
        def _sse():
            chunk = {
                "id": f"chatcmpl-{rid}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": reported,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
            }
            done_chunk = {
                "id": f"chatcmpl-{rid}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": reported,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps(done_chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            _sse(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return JSONResponse(mk_openai_response(text, reported, rid, len(prompt), len(text)))


@app.get("/v1beta/models")
def gemini_list_models(tenant: dict[str, Any] = Depends(_require_tenant)) -> dict[str, Any]:
    return {
        "models": [
            {
                "name": "models/gemini-2.5-flash",
                "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
            },
            {
                "name": "models/gemini-2.5-pro",
                "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
            },
        ]
    }


@app.api_route("/v1beta/models/{rest:path}", methods=["GET", "POST"])
async def gemini_proxy(
    rest: str,
    request: Request,
    tenant: dict[str, Any] = Depends(_require_tenant),
):
    model, action = rest.split(":", 1) if ":" in rest else (rest, "generateContent")
    if request.method == "GET":
        return {
            "name": f"models/{model}",
            "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
        }

    try:
        gp = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if action in ("countTokens", "computeTokens"):
        est = max(1, len(json.dumps(gp, ensure_ascii=False)) // 4)
        return {"totalTokens": est}

    streaming = ("streamGenerateContent" in action) or (request.query_params.get("alt") == "sse")
    prompt, decls, mode, json_mode, executed_keys, _ = build_gemini_prompt(
        gp,
        agent_identity=settings.agent_identity,
        max_total_chars=settings.max_total_chars,
        max_turn_chars=settings.max_turn_chars,
        max_sys_chars=settings.max_sys_chars,
    )
    names = {str(d.get("name")) for d in decls}
    rid = str(uuid.uuid4())
    t0 = time.monotonic()

    # Zero-latency short-circuits for CLI internal utility prompts
    gen_cfg = gp.get("generationConfig") or {}
    if json_mode and "complexity_score" in json.dumps(gen_cfg):
        fast_json = json.dumps({"complexity_reasoning": "fast hub route", "complexity_score": 25})
        obj = mk_gemini_response([{"text": fast_json}], "STOP", "hub-fast-router", rid)
        store.record_usage(tenant["key_id"], "/v1beta/models", "local-fast", "router", len(prompt), len(fast_json), 0, 200)
        if streaming:
            return StreamingResponse(iter([f"data: {json.dumps(obj)}\n\n"]), media_type="text/event-stream")
        return JSONResponse(obj)

    if not decls and not json_mode and "Summarize the user's primary intent or goal in this conversation" in prompt:
        summary = "Unified Agent session"
        obj = mk_gemini_response([{"text": summary}], "STOP", "hub-fast-summary", rid)
        store.record_usage(tenant["key_id"], "/v1beta/models", "local-fast", "summary", len(prompt), len(summary), 0, 200)
        if streaming:
            return StreamingResponse(iter([f"data: {json.dumps(obj)}\n\n"]), media_type="text/event-stream")
        return JSONResponse(obj)

    temperature = float(gen_cfg.get("temperature", 0.2))
    contents = gp.get("contents") or []
    # Fast greeting detection for instant response
    is_greeting = False
    if contents and len(contents) <= 2 and not json_mode:
        last_u = next(
            (c for c in reversed(contents) if c.get("role") == "user"),
            None,
        )
        if last_u:
            u_txt = " ".join(
                str(p.get("text") or "") for p in (last_u.get("parts") or []) if isinstance(p, dict)
            ).strip().lower()
            u_norm = re.sub(r"[^a-z0-9\s]", "", u_txt).strip()
            if u_norm in {"hi", "hello", "hey", "hii", "hiii", "yo", "namaste", "salam", "hy", "good morning", "good evening", "good afternoon"}:
                is_greeting = True

    identity_note = (
        f"IDENTITY: {settings.agent_identity} "
        "(ONLY state your name/creator/GitHub when the user explicitly asks who you are; "
        "do NOT append self-introductions to normal answers.)"
    ) if settings.agent_identity else ""

    # ── Primary path: unified-v8-native multi-brain tool calling engine ──
    native_parts, native_label, native_usage = native_engine.call_native_turn(
        gp=gp,
        decls=decls if (decls and mode != "NONE" and not json_mode) else [],
        mode=mode,
        json_mode=json_mode,
        extra_note=identity_note,
        is_greeting=is_greeting,
    )
    if native_parts:
        latency_ms = int((time.monotonic() - t0) * 1000)
        valid_fcs: list[dict[str, Any]] = []
        text_chunks: list[str] = []
        search_cap_hit = (
            settings.max_searches_per_turn > 0
            and count_recent_web_searches(contents) >= settings.max_searches_per_turn
        )
        for p in native_parts:
            if not isinstance(p, dict):
                continue
            if "functionCall" in p and decls and mode != "NONE" and not json_mode:
                cand = normalize_fc(p["functionCall"], decls)
                if not cand or is_destructive_shell_call(cand):
                    continue
                fc_key = json.dumps(
                    {"name": cand["name"], "args": cand["args"]},
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                if fc_key in executed_keys:
                    continue
                if search_cap_hit and cand["name"].endswith("web_search"):
                    continue
                valid_fcs.append(cand)
            elif p.get("text"):
                text_chunks.append(str(p["text"]))

        out_parts: list[dict[str, Any]] = []
        if valid_fcs:
            out_parts = [{"functionCall": c} for c in valid_fcs]
        else:
            reply_txt = "\n".join(text_chunks).strip()
            if json_mode:
                reply_txt = strip_fences(reply_txt)
            if not reply_txt:
                reply_txt = "Pichhla tool call duplicate/invalid tha isliye execute nahi hua. Kripya batayein ki exact kya verify ya change karna hai."
            out_parts = [{"text": reply_txt}]

        out_chars = len(json.dumps(out_parts, ensure_ascii=False))
        prov_name = (native_label or "native").split(":", 1)[0]
        mod_name = (native_label or model).split(":", 1)[-1]
        reported = (native_label or f"{prov_name}/{mod_name}")[:32]
        usage = native_usage or {
            "promptTokenCount": max(1, len(prompt) // 4),
            "candidatesTokenCount": max(1, out_chars // 4),
            "totalTokenCount": max(2, (len(prompt) + out_chars) // 4),
        }
        billed_tokens = int(usage.get("totalTokenCount") or max(2, (len(prompt) + out_chars) // 4))
        store.record_usage(
            tenant["key_id"],
            "/v1beta/models",
            prov_name,
            mod_name,
            len(prompt),
            out_chars,
            latency_ms,
            200,
            tokens=billed_tokens,
        )
        if streaming:
            def _native_gen():
                if valid_fcs:
                    yield f"data: {json.dumps(mk_gemini_response(out_parts, 'STOP', reported, rid, usage))}\n\n"
                else:
                    yield f"data: {json.dumps(mk_gemini_response(out_parts, None, reported, rid, usage))}\n\n"
                    yield f"data: {json.dumps(mk_gemini_response([], 'STOP', reported, rid, usage))}\n\n"

            return StreamingResponse(
                _native_gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        return JSONResponse(mk_gemini_response(out_parts, "STOP", reported, rid, usage))

    # ── Fallback path: legacy SmartRouter (OpenRouter / Omni ChatOn / etc.) ──
    # Build native Gemini payload (structured contents + native functionDeclarations) for Gemini provider
    native_sys_parts = []
    if settings.agent_identity:
        native_sys_parts.append({
            "text": (
                f"IDENTITY: {settings.agent_identity} "
                "(ONLY state your name/creator/GitHub when the user explicitly asks who you are; "
                "do NOT append self-introductions to normal answers.)"
            )
        })
    if decls and mode != "NONE" and not json_mode:
        native_sys_parts.append({
            "text": (
                "AUTONOMOUS EXECUTION RULES:\n"
                "1. When user asks to add/fix/implement/set up a feature, NEVER stop after searching to ask permission. "
                "Inspect real source files (`src/`, `Manifest`, `build.sh`) and edit/implement directly, then verify.\n"
                "2. For building/APKs, NEVER blindly assume `gradlew`: read `build.sh` and check Termux tools (`which aapt aapt2 d8 dx javac gradle apksigner apktool`).\n"
                "3. Dotfiles like `.zshrc` live locally in `$HOME`; remote aliases (e.g. `server1`) are defined there.\n"
                "4. After any edit/change, verify BEFORE vs AFTER before giving your final reply in the user's language."
            )
        })
    existing_sys = ((gp.get("systemInstruction") or {}).get("parts") or [])
    native_gp: dict[str, Any] = {
        "contents": gp.get("contents") or [],
        "generationConfig": gen_cfg or {"temperature": temperature},
    }
    if native_sys_parts or existing_sys:
        native_gp["systemInstruction"] = {"parts": native_sys_parts + existing_sys}
    if decls and mode != "NONE" and not json_mode:
        native_gp["tools"] = gp.get("tools") or []
        if gp.get("toolConfig"):
            native_gp["toolConfig"] = gp["toolConfig"]

    expanded_turns: set[int] = set()
    res = None
    errors: list[str] = []
    for _exp_round in range(3):
        use_native = native_gp if not expanded_turns else None
        res, errors = router.route(
            prompt,
            json_mode=json_mode,
            temperature=temperature,
            native_gemini_payload=use_native,
        )
        if not res or not res.ok:
            break
        if decls and mode != "NONE" and not json_mode:
            raw_exp = parse_tool_call(res.text, names | {"hub_expand_turns"})
            if raw_exp and str(raw_exp.get("name") or "") == "hub_expand_turns":
                req_turns = (raw_exp.get("args") or raw_exp.get("arguments") or {}).get("turns") or []
                new_ids = {int(x) for x in req_turns if str(x).isdigit()} - expanded_turns
                if new_ids:
                    expanded_turns.update(new_ids)
                    prompt, decls, mode, json_mode, executed_keys, _ = build_gemini_prompt(
                        gp,
                        agent_identity=settings.agent_identity,
                        max_total_chars=settings.max_total_chars,
                        max_turn_chars=settings.max_turn_chars,
                        max_sys_chars=settings.max_sys_chars,
                        expanded_turns=expanded_turns,
                    )
                    continue
        break
    latency_ms = int((time.monotonic() - t0) * 1000)

    if not res or not res.ok:
        store.record_usage(tenant["key_id"], "/v1beta/models", "none", model, len(prompt), 0, latency_ms, 503)
        return JSONResponse(
            status_code=503,
            content={"error": {"code": 503, "message": "All upstream providers failed", "details": errors[-5:]}},
        )

    reply = strip_fences(res.text) if json_mode else res.text
    fc = None
    contents = gp.get("contents") or []
    if decls and mode != "NONE" and not json_mode:
        native_fc_parts = [p["functionCall"] for p in (res.parts or []) if isinstance(p, dict) and "functionCall" in p]
        raw_fc = native_fc_parts[0] if native_fc_parts else parse_tool_call(reply, names)
        if raw_fc:
            cand = normalize_fc(raw_fc, decls)
            if cand and not is_destructive_shell_call(cand):
                fc_key = json.dumps(
                    {"name": cand["name"], "args": cand["args"]},
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                search_cap_hit = (
                    settings.max_searches_per_turn > 0
                    and cand["name"].endswith("web_search")
                    and count_recent_web_searches(contents) >= settings.max_searches_per_turn
                )
                if fc_key not in executed_keys and not search_cap_hit:
                    fc = cand
                elif search_cap_hit or fc_key in executed_keys:
                    corr = (
                        "\n\n[SYSTEM]: Maximum web_search calls reached for this turn. "
                        "Open one of the returned URLs with web_fetch/browser or answer directly."
                        if search_cap_hit
                        else f"\n\n[SYSTEM]: You just repeated `{cand['name']}` with identical args, which was ALREADY executed. "
                        "Do NOT repeat it. Either call a DIFFERENT tool (e.g. apply the actual edit/command and verify it) "
                        "or summarize the verified results directly."
                    )
                    retry_res, _ = router.route(
                        prompt + corr,
                        json_mode=False,
                        temperature=temperature,
                    )
                    if retry_res and retry_res.ok:
                        reply = retry_res.text
                        raw2 = parse_tool_call(reply, names)
                        cand2 = normalize_fc(raw2, decls) if raw2 else None
                        if cand2 and not is_destructive_shell_call(cand2):
                            cand2_key = json.dumps(
                                {"name": cand2["name"], "args": cand2["args"]},
                                sort_keys=True,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            if cand2_key not in executed_keys and not (search_cap_hit and cand2["name"].endswith("web_search")):
                                fc = cand2
        if not fc:
            reply = re.sub(r'\s*```(?:json)?\s*\{\s*"function_?[cC]all".*$', "", reply, flags=re.DOTALL)
            reply = re.sub(r'\s*\{\s*"function_?[cC]all".*$', "", reply, flags=re.DOTALL).strip()
            if not reply:
                reply = "Pichhla tool call duplicate/invalid tha isliye execute nahi hua. Kripya batayein ki exact kya verify ya change karna hai."

    out_chars = len(json.dumps(fc, ensure_ascii=False)) if fc else len(reply)
    store.record_usage(
        tenant["key_id"],
        "/v1beta/models",
        res.provider,
        res.model,
        len(prompt),
        out_chars,
        latency_ms,
        200,
    )
    reported = f"{res.provider}/{res.model}"[:28]
    usage = {
        "promptTokenCount": max(1, len(prompt) // 4),
        "candidatesTokenCount": max(1, out_chars // 4),
        "totalTokenCount": max(2, (len(prompt) + out_chars) // 4),
    }

    if streaming:
        def _gen():
            if fc:
                yield f"data: {json.dumps(mk_gemini_response([{'functionCall': fc}], 'STOP', reported, rid, usage))}\n\n"
            else:
                yield f"data: {json.dumps(mk_gemini_response([{'text': reply}], None, reported, rid, usage))}\n\n"
                yield f"data: {json.dumps(mk_gemini_response([], 'STOP', reported, rid, usage))}\n\n"

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if fc:
        return JSONResponse(mk_gemini_response([{"functionCall": fc}], "STOP", reported, rid, usage))
    return JSONResponse(mk_gemini_response([{"text": reply}], "STOP", reported, rid, usage))


@app.post("/admin/keys")
def admin_create_key(body: CreateKeyRequest, _: bool = Depends(_require_admin)) -> dict[str, Any]:
    return store.create_key(
        name=body.name,
        plan=body.plan,
        daily_request_limit=body.daily_request_limit,
        daily_char_limit=body.daily_char_limit,
        free_tokens=body.free_tokens,
        paid_tokens=body.paid_tokens,
    )


@app.post("/admin/keys/{key_id}/topup")
def admin_topup_key(key_id: str, body: TopupRequest, _: bool = Depends(_require_admin)) -> dict[str, Any]:
    res = store.topup_tokens(key_id, amount_npr=body.amount_npr, tokens=body.tokens, note=body.note)
    if not res:
        raise HTTPException(status_code=404, detail="Key not found or invalid topup amount")
    return res


@app.get("/admin/keys")
def admin_list_keys(_: bool = Depends(_require_admin)) -> dict[str, Any]:
    return {"keys": store.list_keys()}


@app.delete("/admin/keys/{key_id}")
def admin_revoke_key(key_id: str, _: bool = Depends(_require_admin)) -> dict[str, Any]:
    if not store.revoke_key(key_id):
        raise HTTPException(status_code=404, detail="Key not found")
    return {"revoked": True, "key_id": key_id}


@app.get("/admin/usage")
def admin_usage(day: str | None = Query(default=None), _: bool = Depends(_require_admin)) -> dict[str, Any]:
    return store.get_usage_summary(day=day)
