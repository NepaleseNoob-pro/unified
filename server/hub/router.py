"""Character-aware smart router with key rotation, cooldowns, and failover."""

from __future__ import annotations

import threading
import time
from typing import Any

import requests

from .config import ProviderConfig
from .providers import ProviderResult, call_gemini, call_omni_http, call_openai_compat


def fit_text_to_limit(text: str, max_chars: int) -> str:
    """Trim the middle of a prompt only when a backend's verified cap is smaller than len(text)."""
    if len(text) <= max_chars:
        return text
    marker = f"\n...(middle trimmed to fit {max_chars:,} char backend limit)...\n"
    if max_chars <= len(marker) + 64:
        return text[-max_chars:]
    avail = max_chars - len(marker)
    head_len = int(avail * 0.35)
    tail_len = avail - head_len
    return text[:head_len] + marker + text[-tail_len:]


class SmartRouter:
    def __init__(self, providers: list[ProviderConfig]) -> None:
        self.providers = [p for p in providers if p.enabled]
        self._lock = threading.Lock()
        self._cooldowns: dict[str, float] = {}
        self._rr_cursor: dict[str, int] = {}
        self._session = requests.Session()

    def _is_cooled(self, bucket: str) -> bool:
        with self._lock:
            return self._cooldowns.get(bucket, 0.0) > time.time()

    def _set_cooldown(self, bucket: str, status_code: int) -> None:
        if status_code in (401, 403):
            dur = 1800.0
        elif status_code == 504:
            dur = 180.0
        elif status_code == 429:
            dur = 90.0
        elif status_code == 404:
            dur = 300.0
        else:
            dur = 30.0
        with self._lock:
            self._cooldowns[bucket] = time.time() + dur

    def _rotate_keys(self, provider_name: str, keys: list[str]) -> list[str]:
        if len(keys) <= 1:
            return keys
        with self._lock:
            idx = self._rr_cursor.get(provider_name, 0) % len(keys)
            self._rr_cursor[provider_name] = (idx + 1) % len(keys)
        return keys[idx:] + keys[:idx]

    def public_provider_info(self) -> list[dict[str, Any]]:
        """Return safe provider metadata (never exposes secret keys)."""
        out = []
        for p in self.providers:
            configured = bool(p.get_endpoint_url()) if p.type == "omni_http" else bool(p.get_keys())
            out.append(
                {
                    "name": p.name,
                    "type": p.type,
                    "priority": p.priority,
                    "max_chars": p.max_chars,
                    "models": p.models,
                    "configured": configured,
                }
            )
        return out

    def route(
        self,
        prompt: str,
        json_mode: bool = False,
        temperature: float = 0.2,
        messages: list[dict] | None = None,
        preferred_provider: str | None = None,
        native_gemini_payload: dict | None = None,
    ) -> tuple[ProviderResult | None, list[str]]:
        """Route prompt to the best available provider that fits len(prompt) without trimming."""
        prompt_chars = len(prompt)
        errors: list[str] = []

        candidates = list(self.providers)
        if preferred_provider:
            candidates.sort(
                key=lambda p: (
                    0 if p.name == preferred_provider else 1,
                    0 if p.max_chars >= prompt_chars else 1,
                    p.priority,
                )
            )
        else:
            candidates.sort(
                key=lambda p: (
                    0 if p.max_chars >= prompt_chars else 1,
                    p.priority,
                )
            )

        for provider in candidates:
            models = provider.models or ["default"]
            fitted_prompt = fit_text_to_limit(prompt, provider.max_chars)
            fitted_messages = messages if (messages and prompt_chars <= provider.max_chars) else None

            if provider.type == "omni_http":
                if not provider.get_endpoint_url():
                    continue
                if self._is_cooled(f"prov:{provider.name}"):
                    continue
                for model in models:
                    res = call_omni_http(provider, model, fitted_prompt, session=self._session)
                    if res.ok:
                        return res, errors
                    errors.append(f"{provider.name}/{model}: {res.error}")
                    if res.status_code in (401, 403, 502, 503, 504):
                        self._set_cooldown(f"prov:{provider.name}", res.status_code)
                        break
                continue

            keys = self._rotate_keys(provider.name, provider.get_keys())
            if not keys:
                continue

            for model in models:
                model_bucket = f"model:{provider.name}:{model}"
                if self._is_cooled(model_bucket):
                    continue
                attempts = 0
                for key in keys:
                    if attempts >= 3:
                        break
                    key_bucket = f"key:{provider.name}:{hash(key)}"
                    km_bucket = f"km:{provider.name}:{hash(key)}:{model}"
                    if self._is_cooled(key_bucket) or self._is_cooled(km_bucket):
                        continue
                    attempts += 1
                    if provider.type == "gemini":
                        res = call_gemini(
                            provider,
                            model,
                            key,
                            fitted_prompt,
                            json_mode=json_mode,
                            temperature=temperature,
                            native_payload=native_gemini_payload if prompt_chars <= provider.max_chars else None,
                            session=self._session,
                        )
                    elif provider.type == "openai_compat":
                        res = call_openai_compat(
                            provider,
                            model,
                            key,
                            fitted_prompt,
                            json_mode=json_mode,
                            temperature=temperature,
                            messages=fitted_messages,
                            session=self._session,
                        )
                    else:
                        errors.append(f"{provider.name}: unsupported type {provider.type}")
                        break

                    if res.ok:
                        return res, errors
                    errors.append(f"{provider.name}/{model}: {res.error}")
                    if res.status_code in (401, 403):
                        self._set_cooldown(key_bucket, res.status_code)
                    elif res.status_code == 404:
                        self._set_cooldown(model_bucket, 404)
                        break
                    elif res.status_code == 429:
                        self._set_cooldown(km_bucket, 429)
                    elif res.status_code == 504:
                        self._set_cooldown(model_bucket, 504)
                        break
                    elif res.status_code == 400 and res.retryable_key:
                        self._set_cooldown(key_bucket, 400)
                    elif res.status_code in (500, 502, 503):
                        self._set_cooldown(km_bucket, res.status_code)

        return None, errors
