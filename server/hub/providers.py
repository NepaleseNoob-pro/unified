"""Upstream AI provider adapters for Unified Hub (Gemini, OpenAI-compatible, custom HTTP relay)."""

from __future__ import annotations

from dataclasses import dataclass, field
import requests

from .config import ProviderConfig


@dataclass
class ProviderResult:
    ok: bool
    text: str = ""
    parts: list[dict] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    status_code: int = 0
    error: str = ""
    retryable_key: bool = False
    retryable_model: bool = False


class ProviderError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def call_gemini(
    provider: ProviderConfig,
    model: str,
    api_key: str,
    prompt: str,
    json_mode: bool = False,
    temperature: float = 0.2,
    native_payload: dict | None = None,
    session: requests.Session | None = None,
) -> ProviderResult:
    base = provider.get_endpoint_url() or "https://generativelanguage.googleapis.com/v1beta"
    url = f"{base}/models/{model}:generateContent?key={api_key}"
    if native_payload is not None:
        body = native_payload
    else:
        gen_cfg: dict = {
            "temperature": temperature,
            "maxOutputTokens": provider.max_output_tokens,
        }
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }

    http = session or requests
    try:
        r = http.post(
            url,
            json=body,
            headers={"Content-Type": "application/json", **provider.extra_headers},
            timeout=(provider.connect_timeout, provider.read_timeout),
        )
    except requests.exceptions.Timeout as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=504,
            error=f"timeout: {exc}",
            retryable_model=True,
        )
    except Exception as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=502,
            error=str(exc),
            retryable_key=True,
        )

    if r.status_code != 200:
        err_preview = r.text[:200].replace("\n", " ")
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=r.status_code,
            error=f"HTTP {r.status_code}: {err_preview}",
            retryable_key=r.status_code in (400, 401, 403, 429),
            retryable_model=r.status_code in (404, 429, 500, 502, 503, 504),
        )

    try:
        data = r.json()
    except Exception as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=502,
            error=f"invalid JSON: {exc}",
        )

    cands = data.get("candidates") or []
    if not cands:
        block = (data.get("promptFeedback") or {}).get("blockReason") or "no_candidates"
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=200,
            error=f"empty response ({block})",
        )
    parts = (cands[0].get("content") or {}).get("parts") or []
    clean_parts = [p for p in parts if isinstance(p, dict)]
    fc_parts = [p for p in clean_parts if "functionCall" in p]
    text = "".join(p.get("text", "") for p in clean_parts if "text" in p).strip()
    if not text and not fc_parts:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=200,
            error="empty text",
        )
    return ProviderResult(ok=True, text=text, parts=clean_parts, provider=provider.name, model=model, status_code=200)


def call_openai_compat(
    provider: ProviderConfig,
    model: str,
    api_key: str,
    prompt: str,
    json_mode: bool = False,
    temperature: float = 0.2,
    messages: list[dict] | None = None,
    session: requests.Session | None = None,
) -> ProviderResult:
    base = provider.get_endpoint_url()
    if not base:
        return ProviderResult(ok=False, provider=provider.name, model=model, error="missing base_url")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"

    payload: dict = {
        "model": model,
        "messages": messages if messages else [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": provider.max_output_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        **provider.extra_headers,
    }
    http = session or requests
    try:
        r = http.post(
            url,
            headers=headers,
            json=payload,
            timeout=(provider.connect_timeout, provider.read_timeout),
        )
    except requests.exceptions.Timeout as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=504,
            error=f"timeout: {exc}",
            retryable_model=True,
        )
    except Exception as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=502,
            error=str(exc),
            retryable_key=True,
        )

    if r.status_code != 200:
        err_preview = r.text[:200].replace("\n", " ")
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=r.status_code,
            error=f"HTTP {r.status_code}: {err_preview}",
            retryable_key=r.status_code in (401, 403, 429),
            retryable_model=r.status_code in (404, 429, 500, 502, 503, 504),
        )

    try:
        data = r.json()
    except Exception as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=502,
            error=f"invalid JSON: {exc}",
        )

    choices = data.get("choices") or []
    if not choices:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=200,
            error="empty choices",
        )
    msg = choices[0].get("message") or {}
    text = (msg.get("content") or "").strip()
    if not text:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=200,
            error="empty content",
        )
    return ProviderResult(ok=True, text=text, provider=provider.name, model=model, status_code=200)


def call_omni_http(
    provider: ProviderConfig,
    model: str,
    prompt: str,
    session: requests.Session | None = None,
) -> ProviderResult:
    url = provider.get_endpoint_url()
    if not url:
        return ProviderResult(ok=False, provider=provider.name, model=model, error="missing omni url")

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "unified-hub/1.0",
        **provider.extra_headers,
    }
    http = session or requests
    try:
        r = http.post(
            url,
            headers=headers,
            json={"prompt": prompt, "model": model},
            timeout=(provider.connect_timeout, provider.read_timeout),
        )
    except requests.exceptions.Timeout as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=504,
            error=f"timeout: {exc}",
            retryable_model=True,
        )
    except Exception as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=502,
            error=str(exc),
        )

    if r.status_code != 200:
        err_preview = r.text[:200].replace("\n", " ")
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=r.status_code,
            error=f"HTTP {r.status_code}: {err_preview}",
        )

    try:
        data = r.json()
    except Exception as exc:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=502,
            error=f"invalid JSON: {exc}",
        )

    if "status" in data and data.get("status") not in (None, "success"):
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=502,
            error=f"status={data.get('status')}",
        )

    text = str(
        data.get("reply") or data.get("content") or data.get("text") or data.get("response") or ""
    ).strip()
    if not text:
        return ProviderResult(
            ok=False,
            provider=provider.name,
            model=model,
            status_code=200,
            error="empty reply",
        )
    return ProviderResult(ok=True, text=text, provider=provider.name, model=model, status_code=200)
