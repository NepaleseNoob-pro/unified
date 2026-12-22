"""Prompt builder, tool parser, fast-paths, and Gemini/OpenAI response formatters."""

from __future__ import annotations

import json
import re
import time
from typing import Any


_PURE_GREETING_RE = re.compile(
    r"^(?:hi+|hello+|he+y+|hlo+|yo+|namaste|namaskar|salam|assalam\w*|hola|sup|"
    r"good\s+(?:morning|afternoon|evening|night)|kaise\s+ho|kya\s+haal(?:\s+hai)?|"
    r"how\s+are\s+you|what'?s?\s+up|ok+|okay+|thanks?|thank\s+you|thx|bye+|goodbye)\s*[!.?🙏😊👋]*$",
    re.IGNORECASE,
)

CORE_TOOLS = {
    "read_file",
    "list_directory",
    "glob",
    "grep_search",
    "replace",
    "write_file",
    "run_shell_command",
}

TOOL_DIRECTIVE = (
    "INSTRUCTIONS FOR TOOL USE:\n"
    "1. Skip tools only for pure greetings. For any question or follow-up about files, servers, websites, or commands "
    "(including short follow-ups like 'waha par website hosted hai?' or 'wahi server1 par?'), IMMEDIATELY run tools to check — "
    "NEVER ask the user what command to run or ask permission.\n"
    "2. Dotfiles like `.zshrc`/`.bashrc` live on the local machine (`$HOME/.zshrc`), NOT on remote servers. "
    "If asked '.zshrc padhkar server1 par dekho', read `$HOME/.zshrc` once to get the `server1` SSH alias, then run 1-2 combined SSH commands on `server1`.\n"
    "3. To call a tool, output ONLY 1 raw JSON object (no prose or fences): "
    '{"functionCall":{"name":"<tool_name>","args":{...}}}\n'
    "4. Use real paths/hosts from user input or prior tool results; never repeat an identical executed call.\n"
    "5. Never run destructive recursive deletes (e.g. rm -rf / or find -delete without -maxdepth 1).\n"
    "6. AUTONOMOUS IMPLEMENTATION & VERIFICATION: When the user asks to add, fix, implement, or set up a feature "
    "(e.g. 'set kardo', 'implement', 'add', 'modify'), NEVER stop after grep/search to ask 'Kya main code modify karoon?' or 'Kis tarah ke changes chahiye?'. "
    "Instead: (a) inspect the actual source files (`src/`, `Manifest`, `build.sh`, etc. — NEVER guess that helper/patch `.py` scripts are the app source without reading `build.sh`/source first), "
    "(b) for building/APKs, NEVER blindly assume `gradlew` or give up on a missing binary: read `build.sh`/build scripts and check installed tools (`which aapt aapt2 d8 dx javac gradle apksigner apktool`) first; if a required tool is missing in Termux, install/set it up yourself (`pkg install ...`) and continue, "
    "(c) implement the complete code changes directly (`replace`/`write_file`), "
    "(d) run syntax/build/grep verification comparing BEFORE vs AFTER, and (e) only THEN report what you implemented and verified.\n"
    "7. Reply concisely in the user's language (English/Hindi/Hinglish) once all steps and verification pass. "
    "NEVER append self-introductions or GitHub links unless the user explicitly asks who you are."
)


def is_pure_greeting(msg: str) -> bool:
    s = (msg or "").strip()
    return bool(s) and len(s) <= 48 and bool(_PURE_GREETING_RE.match(s))


def get_tool_declarations(gp: dict[str, Any]) -> list[dict[str, Any]]:
    decls: list[dict[str, Any]] = []
    for t in gp.get("tools") or []:
        if not isinstance(t, dict):
            continue
        for key in ("functionDeclarations", "function_declarations"):
            for fd in t.get(key) or []:
                if isinstance(fd, dict) and fd.get("name"):
                    decls.append(fd)
    return decls


def order_tools(decls: list[dict[str, Any]], max_tools: int = 50) -> list[dict[str, Any]]:
    core, rest = [], []
    for d in decls:
        n = str(d.get("name") or "")
        (core if n in CORE_TOOLS else rest).append(d)
    return (core + rest)[:max_tools]


def _format_params(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "{}"
    props = schema.get("properties") or {}
    if not isinstance(props, dict) or not props:
        return "{}"
    req = set(schema.get("required") or [])
    items = []
    for k, spec in list(props.items())[:12]:
        t = str((spec or {}).get("type", "any")).lower() if isinstance(spec, dict) else "any"
        if isinstance(spec, dict) and isinstance(spec.get("enum"), list) and spec["enum"]:
            t = "|".join(str(v) for v in spec["enum"][:5])
        items.append(f"{k}{'*' if k in req else ''}:{t}")
    return "{" + ", ".join(items) + "}"


def format_tools_prompt(decls: list[dict[str, Any]], mode: str, has_turn_summaries: bool = False) -> str:
    lines = ["AVAILABLE TOOLS (* = required):"]
    if has_turn_summaries:
        lines.append(
            "- hub_expand_turns{turns*:array}: Expand full raw steps/outputs for earlier turn IDs "
            "(e.g. {\"turns\":[1,3]}) when a Turn Summary lacks needed exact details."
        )
    for d in decls:
        name = str(d.get("name") or "")
        params = d.get("parameters") or d.get("parametersJsonSchema") or {}
        ps = _format_params(params)[:320]
        desc = str(d.get("description") or "").replace("\n", " ")[:120]
        lines.append(f"- {name}{ps}: {desc}")
    if mode == "ANY":
        lines.append("toolConfig.mode=ANY: MUST output a JSON functionCall now.")
    return "\n".join(lines)


def parts_to_text(parts: list[Any], max_len: int = 30000) -> str:
    out = []
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if "text" in p:
            txt = str(p["text"])
            if len(txt) > max_len:
                half = max_len // 2
                txt = txt[:half] + f"\n...(middle {len(txt) - max_len} chars omitted)...\n" + txt[-half:]
            out.append(txt)
        elif "functionCall" in p:
            fc = p["functionCall"]
            out.append(
                json.dumps(
                    {"functionCall": {"name": fc.get("name"), "args": fc.get("args") or {}}},
                    ensure_ascii=False,
                )
            )
        elif "functionResponse" in p:
            fr = p["functionResponse"]
            resp = fr.get("response")
            if isinstance(resp, dict):
                if "error" in resp:
                    val = f"ERROR: {resp['error']}"
                else:
                    val = str(resp.get("output") or resp.get("content") or json.dumps(resp, ensure_ascii=False))
            else:
                val = str(resp)
            if len(val) > max_len:
                half = max_len // 2
                val = val[:half] + f"\n...(middle {len(val) - max_len} chars omitted)...\n" + val[-half:]
            out.append(f"[TOOL RESULT ({fr.get('name')})]:\n{val}")
    return "\n".join(out)


def find_task_context(contents: list[dict[str, Any]]) -> tuple[str, str]:
    human_msgs = []
    for turn in contents or []:
        if turn.get("role", "user") != "user":
            continue
        parts = turn.get("parts") or []
        if any(isinstance(p, dict) and "functionResponse" in p for p in parts):
            continue
        txt = " ".join(str(p["text"]).strip() for p in parts if isinstance(p, dict) and "text" in p).strip()
        if txt and "<session_context>" not in txt:
            human_msgs.append(txt)
    if not human_msgs:
        return "", ""
    return human_msgs[-1], human_msgs[-1]


def canonical_fc_key(fc: dict[str, Any]) -> str:
    return json.dumps(
        {"name": fc.get("name"), "args": fc.get("args") or {}},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def get_executed_keys(contents: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
    keys: set[str] = set()
    labels: list[str] = []
    for turn in contents or []:
        for p in turn.get("parts") or []:
            if isinstance(p, dict) and "functionCall" in p:
                fc = p["functionCall"]
                if isinstance(fc, dict) and fc.get("name"):
                    k = canonical_fc_key(fc)
                    if k not in keys:
                        keys.add(k)
                        labels.append(f"{fc['name']}({json.dumps(fc.get('args') or {}, ensure_ascii=False)[:80]})")
    return keys, labels


def count_recent_web_searches(contents: list[dict[str, Any]]) -> int:
    count = 0
    for t in reversed(contents or []):
        parts = t.get("parts") or []
        is_human = t.get("role", "user") == "user" and not any(
            isinstance(p, dict) and "functionResponse" in p for p in parts
        )
        if is_human:
            break
        for p in parts:
            if isinstance(p, dict) and "functionCall" in p:
                n = str((p["functionCall"] or {}).get("name") or "")
                if n.endswith("web_search"):
                    count += 1
    return count


def group_into_user_turns(contents: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group Gemini contents into discrete user turns [T1, T2, ..., TN]."""
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for item in contents or []:
        role = item.get("role", "user")
        parts = item.get("parts") or []
        has_fr = any(isinstance(p, dict) and "functionResponse" in p for p in parts)
        is_human = role == "user" and not has_fr
        if is_human:
            txt = " ".join(str(p.get("text", "")).strip() for p in parts if isinstance(p, dict) and "text" in p).strip()
            if txt and "<session_context>" not in txt and current:
                turns.append(current)
                current = [item]
                continue
        current.append(item)
    if current:
        turns.append(current)
    return turns


def summarize_user_turn(turn_id: int, items: list[dict[str, Any]]) -> str:
    """Create a compact 1-line summary of a completed user turn (request + steps + outcome)."""
    user_msg = ""
    steps: list[str] = []
    reply_msg = ""
    for item in items:
        role = item.get("role", "user")
        for p in item.get("parts") or []:
            if not isinstance(p, dict):
                continue
            if "text" in p:
                t = str(p["text"]).strip()
                if not t or "<session_context>" in t:
                    continue
                if role == "user" and not user_msg:
                    user_msg = re.sub(r"\s+", " ", t)[:140]
                elif role == "model":
                    reply_msg = re.sub(r"\s+", " ", t)[:180]
            elif "functionCall" in p:
                fc = p["functionCall"]
                name = str(fc.get("name") or "")
                args = fc.get("args") or {}
                arg_preview = ""
                if isinstance(args, dict) and args:
                    first_k = next(iter(args))
                    arg_preview = f"{first_k}={str(args[first_k])[:40]}"
                steps.append(f"{name}({arg_preview})")
            elif "functionResponse" in p:
                fr = p["functionResponse"]
                resp = fr.get("response")
                is_err = isinstance(resp, dict) and (
                    "error" in resp or str(resp.get("status", "")).lower() == "error"
                )
                if steps:
                    steps[-1] = f"{steps[-1]}[{'err' if is_err else 'ok'}]"
    step_str = ", ".join(steps[:10]) + (f" (+{len(steps) - 10} more)" if len(steps) > 10 else "")
    parts_out = [f"T{turn_id}", f"User: {user_msg!r}"]
    if step_str:
        parts_out.append(f"Steps: {step_str}")
    if reply_msg:
        parts_out.append(f"Outcome: {reply_msg!r}")
    return " | ".join(parts_out)


def render_turn_blocks(items: list[dict[str, Any]], max_len: int) -> list[str]:
    blocks: list[str] = []
    for item in items:
        role_raw = item.get("role", "user")
        parts = item.get("parts") or []
        has_fr = any(isinstance(p, dict) and "functionResponse" in p for p in parts)
        txt = parts_to_text(parts, max_len=max_len)
        if not txt:
            continue
        if role_raw == "model":
            blocks.append(f"[ASSISTANT]:\n{txt}")
        elif has_fr:
            blocks.append(txt)
        else:
            blocks.append(f"[USER]:\n{txt}")
    return blocks


def build_gemini_prompt(
    gp: dict[str, Any],
    agent_identity: str,
    max_total_chars: int = 380000,
    max_turn_chars: int = 120000,
    max_sys_chars: int = 8000,
    expanded_turns: set[int] | None = None,
) -> tuple[str, list[dict[str, Any]], str, bool, set[str], str]:
    decls = get_tool_declarations(gp)
    tc = (gp.get("toolConfig") or {}).get("functionCallingConfig") or {}
    mode = str(tc.get("mode") or "AUTO").upper()
    gen = gp.get("generationConfig") or {}
    json_mode = gen.get("responseMimeType") == "application/json"
    resp_schema = gen.get("responseSchema") or gen.get("responseJsonSchema")
    contents = gp.get("contents") or []
    last_human_msg, _ = find_task_context(contents)

    last_turn_has_fr = bool(contents) and any(
        isinstance(p, dict) and "functionResponse" in p for p in (contents[-1].get("parts") or [])
    )
    if not json_mode and mode != "ANY" and not last_turn_has_fr and is_pure_greeting(last_human_msg):
        decls = []
        mode = "NONE"

    allow_tools = bool(decls) and mode != "NONE" and not json_mode
    executed_keys, executed_labels = get_executed_keys(contents)

    header_parts = []
    if agent_identity:
        header_parts.append(
            f"IDENTITY: {agent_identity} "
            "(ONLY state your name/creator/GitHub when the user explicitly asks who you are; "
            "do NOT add self-introductions to normal answers.)"
        )
    if allow_tools:
        header_parts.append(TOOL_DIRECTIVE)

    sys_parts = [
        str(p["text"])
        for p in ((gp.get("systemInstruction") or {}).get("parts") or [])
        if isinstance(p, dict) and "text" in p
    ]
    if sys_parts:
        s = "\n".join(sys_parts).strip()
        if s:
            if len(s) > max_sys_chars:
                s = s[: max_sys_chars // 2] + "\n...(middle omitted)...\n" + s[-(max_sys_chars // 2) :]
            header_parts.append("[SYSTEM CONTEXT]:\n" + s)

    grouped_turns = group_into_user_turns(contents)
    completed_turns = grouped_turns[:-1] if len(grouped_turns) > 1 else []
    has_summaries = len(completed_turns) >= 2

    if allow_tools:
        header_parts.append(format_tools_prompt(order_tools(decls), mode, has_turn_summaries=has_summaries))

    if json_mode:
        jm = "JSON MODE: Return ONLY one valid JSON value. No markdown fences or extra text."
        if resp_schema:
            try:
                jm += "\nSchema: " + json.dumps(resp_schema, ensure_ascii=False, separators=(",", ":"))[:1500]
            except Exception:
                pass
        header_parts.append(jm)

    header = "\n\n".join(header_parts)

    turn_blocks: list[str] = []
    expanded_set = expanded_turns or set()
    if has_summaries:
        summary_lines = [
            f"[TURN SUMMARIES — {len(completed_turns)} earlier turns. Use hub_expand_turns(turns=[...]) if you need full steps/outputs from any turn:]"
        ]
        for tid, t_items in enumerate(completed_turns, 1):
            summary_lines.append(summarize_user_turn(tid, t_items))
        turn_blocks.append("\n".join(summary_lines))
        for tid in sorted(expanded_set):
            if 1 <= tid <= len(completed_turns):
                exp_blocks = render_turn_blocks(completed_turns[tid - 1], max_len=max_turn_chars)
                if exp_blocks:
                    turn_blocks.append(f"[EXPANDED TURN T{tid} FULL STEPS]:\n" + "\n\n".join(exp_blocks))
        # Always include active (latest) turn in full
        if grouped_turns:
            turn_blocks.extend(render_turn_blocks(grouped_turns[-1], max_len=max_turn_chars))
    else:
        n_turns = len(contents)
        for idx, turn in enumerate(contents):
            if idx >= n_turns - 2:
                lim = max_turn_chars
            elif idx >= n_turns - 10:
                lim = min(60000, max_turn_chars)
            else:
                lim = min(20000, max_turn_chars)
            turn_blocks.extend(render_turn_blocks([turn], max_len=lim))

    already = ""
    if executed_labels:
        already = "ALREADY EXECUTED (DO NOT REPEAT): " + ", ".join(executed_labels[-12:]) + "\n"
    if json_mode:
        footer = "Output ONLY the valid JSON response now."
    elif allow_tools:
        footer = (
            f"{already}If a URL from web_search answers the question, open it with web_fetch/browser instead of looping searches. "
            "If the user's request is not yet implemented and verified in real files, output ONLY a JSON functionCall to inspect/edit/verify now (do NOT ask permission); "
            "reply in plain text ONLY when all steps and verification are complete."
        )
    else:
        footer = "Reply concisely and naturally in plain text matching the user's language (English/Hindi/Hinglish)."

    budget = max(800, max_total_chars - len(header) - len(footer) - 64)
    kept: list[str] = []
    used = 0
    for block in reversed(turn_blocks):
        sep = 2 if kept else 0
        if used + len(block) + sep <= budget:
            kept.append(block)
            used += len(block) + sep
        elif not kept:
            kept.append(block[-budget:])
            used = budget
            break
        else:
            break
    kept.reverse()
    prompt = "\n\n".join(p for p in [header, "\n\n".join(kept), footer] if p)
    return prompt, decls, mode, json_mode, executed_keys, last_human_msg


def strip_fences(text: str) -> str:
    s = (text or "").strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, re.DOTALL)
    return m.group(1).strip() if m else s


def parse_tool_call(reply: str, allowed_names: set[str]) -> dict[str, Any] | None:
    if not reply:
        return None
    r = reply.strip()
    decoder = json.JSONDecoder()
    candidates = [m.group(1).strip() for m in re.finditer(r"```(?:json)?\s*(.*?)\s*```", r, re.DOTALL)]
    candidates.append(r)
    for text in candidates:
        idx = 0
        while idx < len(text):
            pos = text.find("{", idx)
            if pos == -1:
                break
            try:
                obj, end = decoder.raw_decode(text, pos)
                idx = end
                if isinstance(obj, dict):
                    fc = obj.get("functionCall") or obj.get("function_call")
                    if isinstance(fc, dict) and fc.get("name"):
                        return fc
                    if obj.get("name") in allowed_names and ("args" in obj or "arguments" in obj):
                        return obj
            except Exception:
                idx = pos + 1
    return None


def normalize_fc(fc: dict[str, Any], decls: list[dict[str, Any]]) -> dict[str, Any] | None:
    name = str(fc.get("name") or "").strip()
    if not name:
        return None
    names = {str(d.get("name")) for d in decls}
    if decls and name not in names:
        low_map = {n.lower(): n for n in names}
        if name.lower() in low_map:
            name = low_map[name.lower()]
        else:
            suffix = [n for n in names if n.lower().endswith("_" + name.lower())]
            if len(suffix) != 1:
                return None
            name = suffix[0]
    args = fc.get("args", fc.get("arguments"))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    return {"name": name, "args": args if isinstance(args, dict) else {}}


def is_destructive_shell_call(fc: dict[str, Any] | None) -> str | None:
    if not fc or fc.get("name") != "run_shell_command":
        return None
    cmd = str((fc.get("args") or {}).get("command") or "")
    if re.search(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+(/|~|\$HOME|\.\.|\*)\s*$", cmd.strip()):
        return f"Blocked destructive rm command: {cmd[:80]}"
    if re.search(r"\bfind\b.*\s-delete\b", cmd) and "-maxdepth" not in cmd:
        return f"Blocked recursive find -delete without -maxdepth: {cmd[:80]}"
    return None


def mk_gemini_response(
    parts: list[dict[str, Any]],
    finish: str | None,
    model: str,
    rid: str,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    cand: dict[str, Any] = {"content": {"parts": parts, "role": "model"}, "index": 0}
    if finish:
        cand["finishReason"] = finish
    return {
        "candidates": [cand],
        "usageMetadata": usage or {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        "modelVersion": model,
        "responseId": rid,
    }


def mk_openai_response(
    text: str,
    model: str,
    rid: str,
    in_chars: int,
    out_chars: int,
) -> dict[str, Any]:
    pt = max(1, in_chars // 4)
    ct = max(1, out_chars // 4)
    return {
        "id": f"chatcmpl-{rid}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct},
    }
