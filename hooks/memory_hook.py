#!/usr/bin/env python3
"""3-layer dynamic session memory hook for unified-cli.

Handles AfterTool, AfterAgent, and BeforeAgent events with zero extra LLM calls.
Always exits 0 and emits valid JSON on stdout so the CLI never crashes or hangs.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path.home() / ".gemini" / "memory" / "sessions"
ARCHIVE_THRESHOLD_BYTES = 4096
MAX_ADDITIONAL_CONTEXT_BYTES = 2560
RECENT_RICH_TURNS = 3
MAX_SUMMARY_BYTES = 950

FILE_EDIT_TOOLS = {
    "write_file",
    "replace",
    "edit",
    "edit_file",
    "create_file",
    "delete_file",
}


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


def _sanitize_session_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip())
    cleaned = cleaned.strip("._-")
    return cleaned[:96] or "default"


def _slugify(text: str, max_len: int = 36) -> str:
    # Keep ASCII letters/digits so filenames stay shell-safe on Termux/Android.
    ascii_text = text.lower()
    ascii_text = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    if not ascii_text:
        return "turn"
    return ascii_text[:max_len].strip("-") or "turn"


def _clip(text: str, limit: int) -> str:
    collapsed = re.sub(r"\s+", " ", (text or "")).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    clipped = encoded[: max(0, max_bytes - 3)].decode("utf-8", errors="ignore").rstrip()
    return clipped + "…"


def _extract_response_text(tool_response: object) -> str:
    if isinstance(tool_response, str):
        return tool_response
    if isinstance(tool_response, dict):
        if "llmContent" in tool_response:
            val = tool_response["llmContent"]
            if isinstance(val, str):
                return val
            return json.dumps(val, ensure_ascii=False, indent=2)
        return json.dumps(tool_response, ensure_ascii=False, indent=2)
    return json.dumps(tool_response, ensure_ascii=False)


def _extract_target(tool_input: object) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in ("file_path", "path", "Path", "TargetFile", "url", "query"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return _clip(val, 140)
    cmd = tool_input.get("command") or tool_input.get("CommandLine")
    if isinstance(cmd, str) and cmd.strip():
        return _clip(cmd, 120)
    return ""


def _session_paths(session_id: str) -> dict[str, Path]:
    sdir = BASE_DIR / _sanitize_session_id(session_id)
    turns_dir = sdir / "turns"
    archives_dir = sdir / "archives"
    return {
        "root": sdir,
        "turns": turns_dir,
        "archives": archives_dir,
        "index": sdir / "summary_index.jsonl",
        "pending": sdir / "_pending.json",
    }


def _load_pending(pending_path: Path) -> dict:
    if pending_path.exists():
        try:
            data = json.loads(pending_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("tool_counter", 0)
                data.setdefault("tools", [])
                data.setdefault("files_changed", [])
                data.setdefault("archive_refs", [])
                data.setdefault("errors", [])
                return data
        except Exception:
            pass
    return {
        "tool_counter": 0,
        "tools": [],
        "files_changed": [],
        "archive_refs": [],
        "errors": [],
    }


def _save_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_index(index_path: Path) -> list[dict]:
    if not index_path.exists():
        return []
    entries: list[dict] = []
    for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                entries.append(obj)
        except Exception:
            continue
    return entries


def _build_rich_summary(prompt: str, response: str, pending: dict) -> str:
    parts: list[str] = []
    req = _clip(prompt, 160)
    if req:
        parts.append(f"Req: {req}")

    tools = pending.get("tools") or []
    if tools:
        counts = Counter(t.get("name", "unknown") for t in tools)
        tool_str = ", ".join(f"{name}({cnt})" if cnt > 1 else name for name, cnt in counts.most_common(6))
        parts.append(f"Tools: {tool_str}")

    files = pending.get("files_changed") or []
    if files:
        short_files = ", ".join(Path(f).name for f in files[:6])
        if len(files) > 6:
            short_files += f" (+{len(files) - 6})"
        parts.append(f"Edited: {short_files}")

    # Pick informative non-empty lines (preferring status/result lines) from response.
    resp_lines = [ln.strip(" #*->\t") for ln in (response or "").splitlines()]
    resp_lines = [ln for ln in resp_lines if len(ln) >= 8 and not ln.startswith("```")]
    if resp_lines:
        highlights: list[str] = []
        keywords = ("fixed", "patched", "created", "updated", "verified", "pass", "done", "error", "fail", "pending", "बदलाव", "पास", "एरर", "पेंडिंग", "बन")
        for ln in resp_lines:
            if any(k in ln.lower() for k in keywords):
                highlights.append(ln)
            if len(highlights) >= 3:
                break
        if not highlights:
            highlights = resp_lines[:3]
        elif resp_lines[0] not in highlights:
            highlights.insert(0, resp_lines[0])
        parts.append("Result: " + _clip(" ; ".join(highlights), 420))

    errs = pending.get("errors") or []
    if errs:
        parts.append("Errors: " + _clip("; ".join(errs[:2]), 140))

    summary = " | ".join(parts)
    return _truncate_utf8(summary, MAX_SUMMARY_BYTES)


def handle_after_tool(payload: dict) -> dict:
    paths = _session_paths(payload.get("session_id", "default"))
    paths["archives"].mkdir(parents=True, exist_ok=True)

    pending = _load_pending(paths["pending"])
    pending["tool_counter"] = int(pending.get("tool_counter", 0)) + 1
    n = pending["tool_counter"]

    tool_name = str(payload.get("tool_name") or "unknown")
    tool_input = payload.get("tool_input") or {}
    tool_response = payload.get("tool_response")
    target = _extract_target(tool_input)
    resp_text = _extract_response_text(tool_response)
    resp_bytes = len(resp_text.encode("utf-8"))

    archive_ref = ""
    if resp_bytes > ARCHIVE_THRESHOLD_BYTES:
        archive_path = paths["archives"] / f"tool_{n:03d}.log"
        header = (
            f"# Tool Archive #{n:03d}\n"
            f"- timestamp: {payload.get('timestamp', datetime.now(timezone.utc).isoformat())}\n"
            f"- tool_name: {tool_name}\n"
            f"- target: {target}\n"
            f"- raw_bytes: {resp_bytes}\n\n"
            f"## Output\n"
        )
        archive_path.write_text(header + resp_text, encoding="utf-8")
        archive_ref = str(archive_path)
        if archive_ref not in pending["archive_refs"]:
            pending["archive_refs"].append(archive_ref)

    if tool_name in FILE_EDIT_TOOLS or (
        isinstance(tool_input, dict)
        and tool_name.endswith(("_write", "_edit", "_replace"))
    ):
        for key in ("file_path", "path", "Path", "TargetFile"):
            fp = tool_input.get(key) if isinstance(tool_input, dict) else None
            if isinstance(fp, str) and fp.strip() and fp not in pending["files_changed"]:
                pending["files_changed"].append(fp.strip())
                break

    err_msg = ""
    if isinstance(tool_response, dict) and tool_response.get("error"):
        err_obj = tool_response["error"]
        err_msg = _clip(
            err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj),
            120,
        )
        if err_msg:
            pending["errors"].append(f"{tool_name}: {err_msg}")

    pending["tools"].append(
        {
            "n": n,
            "name": tool_name,
            "target": target,
            "bytes": resp_bytes,
            "archive_ref": archive_ref,
            "error": err_msg,
        }
    )
    _save_json_atomic(paths["pending"], pending)
    return {}


def handle_after_agent(payload: dict) -> dict:
    paths = _session_paths(payload.get("session_id", "default"))
    paths["turns"].mkdir(parents=True, exist_ok=True)

    pending = _load_pending(paths["pending"])
    prompt = str(payload.get("prompt") or "")
    response = str(payload.get("prompt_response") or "")
    stop_hook_active = bool(payload.get("stop_hook_active", False))

    # Avoid duplicate entry on retry hook pass when no new tools ran.
    if stop_hook_active and not pending.get("tools"):
        return {}

    entries = _load_index(paths["index"])
    turn_num = len(entries) + 1
    turn_id = f"T{turn_num:02d}"
    ts = str(payload.get("timestamp") or datetime.now(timezone.utc).isoformat())
    title = _clip(prompt, 72) or f"Turn {turn_num}"
    turn_file = paths["turns"] / f"{turn_id}.md"

    tools_md = "\n".join(
        f"- `{t['n']:03d}` **{t['name']}**"
        + (f" — `{t['target']}`" if t.get("target") else "")
        + f" ({t.get('bytes', 0)} B)"
        + (f" [archive]({t['archive_ref']})" if t.get("archive_ref") else "")
        + (f" ERROR: {t['error']}" if t.get("error") else "")
        for t in (pending.get("tools") or [])
    ) or "- (none)"

    files_changed = (pending.get("files_changed") or [])[:15]
    archive_refs = (pending.get("archive_refs") or [])[:15]
    files_md = "\n".join(f"- `{f}`" for f in files_changed) or "- (none)"
    archives_md = "\n".join(f"- `{a}`" for a in archive_refs) or "- (none)"

    turn_doc = (
        f"# {turn_id}: {title}\n\n"
        f"- **timestamp:** {ts}\n"
        f"- **session_id:** {payload.get('session_id', 'default')}\n"
        f"- **cwd:** {payload.get('cwd', '')}\n\n"
        f"## User Prompt\n\n{prompt}\n\n"
        f"## Tools Executed\n\n{tools_md}\n\n"
        f"## Files Changed\n\n{files_md}\n\n"
        f"## Large Output Archives\n\n{archives_md}\n\n"
        f"## Agent Response\n\n{response}\n"
    )
    turn_file.write_text(turn_doc, encoding="utf-8")

    entry = {
        "id": turn_id,
        "ts": ts,
        "title": title,
        "summary": _build_rich_summary(prompt, response, pending),
        "files_changed": files_changed,
        "archive_refs": archive_refs,
        "turn_file": str(turn_file),
    }
    with paths["index"].open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # Reset per-turn staging while keeping tool_counter monotonic so archives never collide.
    _save_json_atomic(
        paths["pending"],
        {
            "tool_counter": int(pending.get("tool_counter", 0)),
            "tools": [],
            "files_changed": [],
            "archive_refs": [],
            "errors": [],
        },
    )
    return {}


def _compact_summary_for_index(entry: dict, summary_limit: int) -> str:
    raw = str(entry.get("summary", ""))
    # Drop redundant "Req: ..." clause in the index view because title already shows the prompt.
    segments = [seg.strip() for seg in raw.split(" | ") if seg.strip()]
    filtered = [seg for seg in segments if not seg.startswith("Req: ")]
    text = " | ".join(filtered) if filtered else raw
    return _clip(text, summary_limit)


def _rel_path(path_str: str, base: Path) -> str:
    try:
        return str(Path(path_str).relative_to(base))
    except Exception:
        return path_str


def _format_compact_line(entry: dict, title_limit: int) -> str:
    tid = entry.get("id", "T??")
    title = _clip(str(entry.get("title", "")), title_limit)
    return f"[{tid}] {title}"


def _format_rich_line(entry: dict, base: Path, summary_limit: int) -> str:
    tid = entry.get("id", "T??")
    title = _clip(str(entry.get("title", "")), 44)
    summary = _compact_summary_for_index(entry, summary_limit)
    turn_file = str(entry.get("turn_file", ""))
    parts = [f"[{tid}] {title}"]
    if summary:
        parts.append(summary)
    if turn_file:
        parts.append(_rel_path(turn_file, base))
    archives = entry.get("archive_refs") or []
    if archives:
        parts.append(f"logs:{len(archives)}({_rel_path(archives[-1], base)})")
    return " | ".join(parts)


def handle_before_agent(payload: dict) -> dict:
    paths = _session_paths(payload.get("session_id", "default"))
    entries = _load_index(paths["index"])
    if not entries:
        return {}

    base = paths["root"]
    header = f"Session Memory Index (base: {base}):\n"
    footer = (
        "\nFull turn/log recall: use read_file on <base>/turns/Tnn.md "
        "or <base>/archives/tool_nnn.log."
    )
    budget = MAX_ADDITIONAL_CONTEXT_BYTES - len((header + footer).encode("utf-8"))

    older = entries[:-RECENT_RICH_TURNS] if len(entries) > RECENT_RICH_TURNS else []
    recent = entries[-RECENT_RICH_TURNS:]

    # 2-Tier adaptive fit: keep ALL older titles (T01..) + rich summaries for the last 3 turns.
    for summary_limit, title_limit in ((280, 44), (210, 38), (160, 34), (115, 28), (80, 22)):
        lines = [_format_compact_line(e, title_limit) for e in older]
        lines.extend(_format_rich_line(e, base, summary_limit) for e in recent)
        body = "\n".join(lines)
        if len(body.encode("utf-8")) <= budget:
            return {"hookSpecificOutput": {"additionalContext": header + body + footer}}

    # Extreme session length fallback (e.g. 60+ turns): preserve recent 3 rich + T01 + newest older titles.
    recent_lines = [_format_rich_line(e, base, 80) for e in recent]
    recent_text = "\n".join(recent_lines)
    rem_budget = budget - len((recent_text + "\n").encode("utf-8"))
    if older and rem_budget > 80:
        first_line = _format_compact_line(older[0], 22)
        gap_reserve = len("[... omitted; read summary_index.jsonl]\n".encode("utf-8"))
        tail_older: list[str] = []
        used = len((first_line + "\n").encode("utf-8")) + gap_reserve
        for e in reversed(older[1:]):
            ln = _format_compact_line(e, 22)
            ln_b = len((ln + "\n").encode("utf-8"))
            if used + ln_b > rem_budget:
                break
            tail_older.append(ln)
            used += ln_b
        tail_older.reverse()
        lines = [first_line]
        if len(tail_older) < len(older) - 1:
            lines.append("[... omitted; read summary_index.jsonl]")
        lines.extend(tail_older)
        lines.extend(recent_lines)
        body = "\n".join(lines)
    else:
        body = recent_text

    text = _truncate_utf8(header + body + footer, MAX_ADDITIONAL_CONTEXT_BYTES)
    return {"hookSpecificOutput": {"additionalContext": text}}


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            _emit({})
            return
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            _emit({})
            return

        event = str(payload.get("hook_event_name") or "")
        if event == "AfterTool":
            out = handle_after_tool(payload)
        elif event == "AfterAgent":
            out = handle_after_agent(payload)
        elif event == "BeforeAgent":
            out = handle_before_agent(payload)
        else:
            out = {}
        _emit(out)
    except Exception:
        # Fail open silently so the CLI never crashes or hangs.
        _emit({})


if __name__ == "__main__":
    main()
