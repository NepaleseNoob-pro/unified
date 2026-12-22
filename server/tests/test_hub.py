#!/usr/bin/env python3
"""Self-contained smoke tests for Unified Hub (no external API quota consumed)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hub.auth import KeyStore, extract_api_key, verify_admin_secret
from hub.config import ProviderConfig
from hub.prompt_engine import (
    build_gemini_prompt,
    count_recent_web_searches,
    is_destructive_shell_call,
    is_pure_greeting,
    normalize_fc,
    parse_tool_call,
)
from hub.providers import ProviderResult
from hub.router import SmartRouter, fit_text_to_limit


def test_key_store_and_quota() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ks = KeyStore(Path(tmp) / "test.db")
        rec = ks.create_key(name="Acme Corp", plan="pro", daily_request_limit=2, daily_char_limit=100)
        raw = rec["api_key"]
        assert raw.startswith("sk-uni-")

        ok_rec, err = ks.verify_key(raw)
        assert err is None and ok_rec is not None and ok_rec["name"] == "Acme Corp"

        # Invalid key
        bad_rec, bad_err = ks.verify_key("sk-uni-wrong")
        assert bad_rec is None and bad_err == "Invalid API key"

        # Record 2 usages to hit request quota
        ks.record_usage(rec["key_id"], "/v1/chat/completions", "gemini", "gemini-2.5-flash", 10, 10, 120)
        ks.record_usage(rec["key_id"], "/v1beta/models", "agnes", "agnes-2.5-flash", 10, 10, 200)
        q_rec, q_err = ks.verify_key(raw)
        assert q_rec is None and q_err is not None and "quota" in q_err.lower()

        # Usage summary
        summary = ks.get_usage_summary()
        assert summary["totals"]["requests"] == 2
        assert summary["totals"]["in_chars"] == 20
        assert len(summary["by_provider"]) == 2

        # Revoke
        assert ks.revoke_key(rec["key_id"]) is True
        r_rec, r_err = ks.verify_key(raw)
        assert r_rec is None and r_err is not None and "revoked" in r_err.lower()

        # Admin secret check
        assert verify_admin_secret("adm_123", "adm_123") is True
        assert verify_admin_secret("adm_bad", "adm_123") is False
        assert extract_api_key("Bearer tok1", None, None, None) == "tok1"
        assert extract_api_key(None, "tok2", None, None) == "tok2"
        assert extract_api_key(None, None, "tok3", None) == "tok3"
        assert extract_api_key(None, None, None, "tok4") == "tok4"


def test_prompt_engine_and_guards() -> None:
    assert is_pure_greeting("hi") is True
    assert is_pure_greeting("Namaste!") is True
    assert is_pure_greeting("hi, read .zshrc please") is False

    gp_greet = {
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        "tools": [{"functionDeclarations": [{"name": "list_directory", "description": "list"}]}],
    }
    _, decls, mode, _, _, _ = build_gemini_prompt(gp_greet, "You are Unified Agent.")
    assert decls == [] and mode == "NONE"

    # Tool parsing + normalization
    decls_full = [{"name": "mcp_omni_omni_web_search", "description": "search"}]
    fc = parse_tool_call('```json\n{"functionCall":{"name":"omni_web_search","args":{"query":"test"}}}\n```', set())
    norm = normalize_fc(fc or {}, decls_full)
    assert norm == {"name": "mcp_omni_omni_web_search", "args": {"query": "test"}}

    # Search-loop counter
    contents = [
        {"role": "user", "parts": [{"text": "check weather"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "mcp_omni_omni_web_search", "args": {"query": "a"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "mcp_omni_omni_web_search", "response": {"output": "x"}}}]},
        {"role": "model", "parts": [{"functionCall": {"name": "mcp_omni_omni_web_search", "args": {"query": "b"}}}]},
    ]
    assert count_recent_web_searches(contents) == 2

    # Destructive command blocker
    assert is_destructive_shell_call({"name": "run_shell_command", "args": {"command": "rm -rf /"}}) is not None
    assert is_destructive_shell_call({"name": "run_shell_command", "args": {"command": "find . -delete"}}) is not None
    assert is_destructive_shell_call({"name": "run_shell_command", "args": {"command": "ls -la"}}) is None

    # Turn-summary memory & selective AI expansion
    multi_turn_gp = {
        "contents": [
            {"role": "user", "parts": [{"text": "check .zshrc"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "run_shell_command", "args": {"command": "cat ~/.zshrc"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "run_shell_command", "response": {"output": "SECRET_LINE_XYZ_123"}}}]},
            {"role": "model", "parts": [{"text": "Read .zshrc successfully."}]},
            {"role": "user", "parts": [{"text": "check server1"}]},
            {"role": "model", "parts": [{"text": "Server1 is up."}]},
            {"role": "user", "parts": [{"text": "what was in .zshrc?"}]},
        ],
        "tools": [{"functionDeclarations": [{"name": "run_shell_command", "description": "run"}]}],
    }
    p_sum, _, _, _, _, _ = build_gemini_prompt(multi_turn_gp, "")
    assert "[TURN SUMMARIES" in p_sum and "hub_expand_turns" in p_sum
    assert "SECRET_LINE_XYZ_123" not in p_sum
    p_exp, _, _, _, _, _ = build_gemini_prompt(multi_turn_gp, "", expanded_turns={1})
    assert "[EXPANDED TURN T1 FULL STEPS]" in p_exp and "SECRET_LINE_XYZ_123" in p_exp


def test_char_aware_routing() -> None:
    os.environ["TEST_SMALL_KEY"] = "k_small"
    os.environ["TEST_BIG_KEY"] = "k_big"
    p_small = ProviderConfig(name="small", type="openai_compat", priority=1, max_chars=100, api_keys_env="TEST_SMALL_KEY", models=["m-s"])
    p_big = ProviderConfig(name="big", type="openai_compat", priority=2, max_chars=1000, api_keys_env="TEST_BIG_KEY", models=["m-b"])
    router = SmartRouter([p_small, p_big])

    called = []
    import hub.router as router_mod
    orig_compat = router_mod.call_openai_compat

    def fake_compat(provider, model, api_key, prompt, **kwargs):
        called.append((provider.name, len(prompt)))
        return ProviderResult(ok=True, text="ok", provider=provider.name, model=model, status_code=200)

    router_mod.call_openai_compat = fake_compat
    try:
        # Short prompt hits priority-1 small provider
        res1, _ = router.route("A" * 50)
        assert res1 and res1.provider == "small"
        # Long prompt automatically skips small (100) and hits big (1000) without trimming
        res2, _ = router.route("B" * 300)
        assert res2 and res2.provider == "big"
        assert called[1] == ("big", 300)
    finally:
        router_mod.call_openai_compat = orig_compat

    trimmed = fit_text_to_limit("X" * 500, 200)
    assert len(trimmed) <= 200 and "middle trimmed" in trimmed


def main() -> None:
    test_key_store_and_quota()
    test_prompt_engine_and_guards()
    test_char_aware_routing()
    print("ALL TESTS PASSED (auth, quotas, prompt engine, guards, char-aware routing)")


if __name__ == "__main__":
    main()
