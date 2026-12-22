#!/usr/bin/env python3
"""Stdio MCP server providing PTY-backed interactive commands, task management, and timers."""

import atexit
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import threading
import time

SERVER_INFO = {"name": "task-manager-mcp-server", "version": "1.0.0"}

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
TASKS = {}
TASKS_LOCK = threading.Lock()
TASK_COUNTER = 0


def _clean_output(text):
    return ANSI_RE.sub("", text)


def _reader_loop(task):
    fd = task["master_fd"]
    try:
        while True:
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                decoded = _clean_output(data.decode("utf-8", errors="replace"))
                with task["lock"]:
                    task["output"] += decoded
                    if len(task["output"]) > 200000:
                        task["output"] = task["output"][-150000:]
            elif task["proc"].poll() is not None:
                # Drain any remaining bytes
                try:
                    while select.select([fd], [], [], 0.02)[0]:
                        data = os.read(fd, 4096)
                        if not data:
                            break
                        decoded = _clean_output(data.decode("utf-8", errors="replace"))
                        with task["lock"]:
                            task["output"] += decoded
                except OSError:
                    pass
                break
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        rc = task["proc"].poll()
        with task["lock"]:
            task["exit_code"] = rc
            task["done"] = True


def _cleanup_all():
    with TASKS_LOCK:
        for task in TASKS.values():
            proc = task["proc"]
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass


atexit.register(_cleanup_all)


def _task_snapshot(task, tail_chars=8000, from_offset=None):
    with task["lock"]:
        rc = task["proc"].poll()
        if rc is not None:
            task["exit_code"] = rc
            task["done"] = True
        out = task["output"]
        if from_offset is not None:
            out_slice = out[from_offset:]
        else:
            out_slice = out[-tail_chars:] if len(out) > tail_chars else out
        return {
            "task_id": task["id"],
            "command": task["command"],
            "cwd": task["cwd"],
            "pid": task["proc"].pid,
            "status": "completed" if task["done"] else "running",
            "exit_code": task["exit_code"],
            "output": out_slice,
            "total_output_chars": len(out),
        }


def tool_run_command(args):
    global TASK_COUNTER
    command = (args.get("command") or "").strip()
    if not command:
        raise ValueError("command is required")
    cwd = args.get("cwd") or os.getcwd()
    if not os.path.isdir(cwd):
        cwd = os.path.expanduser("~")
    wait_ms = max(200, min(int(args.get("wait_ms", 5000)), 30000))

    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        ["bash", "-lc", command],
        cwd=cwd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave_fd)

    with TASKS_LOCK:
        TASK_COUNTER += 1
        task_id = f"task-{TASK_COUNTER}"
        task = {
            "id": task_id,
            "command": command,
            "cwd": cwd,
            "proc": proc,
            "master_fd": master_fd,
            "output": "",
            "done": False,
            "exit_code": None,
            "lock": threading.Lock(),
        }
        TASKS[task_id] = task

    t = threading.Thread(target=_reader_loop, args=(task,), daemon=True)
    t.start()

    deadline = time.monotonic() + (wait_ms / 1000.0)
    while time.monotonic() < deadline:
        if task["done"] or proc.poll() is not None:
            time.sleep(0.05)
            break
        time.sleep(0.08)

    snap = _task_snapshot(task)
    if snap["status"] == "running":
        snap["hint"] = (
            "Command is still running in the background (may be waiting for interactive input). "
            "Use send_input(task_id, input_text) to respond or check_task(task_id) to monitor."
        )
    return snap


def tool_send_input(args):
    task_id = args.get("task_id")
    if not task_id or task_id not in TASKS:
        raise ValueError(f"Unknown task_id: {task_id}")
    task = TASKS[task_id]
    if task["done"] or task["proc"].poll() is not None:
        return _task_snapshot(task)

    text = args.get("input_text", "")
    append_newline = args.get("append_newline", True)
    wait_ms = max(200, min(int(args.get("wait_ms", 3000)), 15000))

    with task["lock"]:
        prev_len = len(task["output"])

    payload = (text + ("\n" if append_newline else "")).encode("utf-8")
    os.write(task["master_fd"], payload)

    deadline = time.monotonic() + (wait_ms / 1000.0)
    while time.monotonic() < deadline:
        if task["done"] or task["proc"].poll() is not None:
            time.sleep(0.05)
            break
        time.sleep(0.08)

    snap = _task_snapshot(task, from_offset=prev_len)
    return snap


def tool_check_task(args):
    task_id = args.get("task_id")
    if not task_id or task_id not in TASKS:
        raise ValueError(f"Unknown task_id: {task_id}")
    task = TASKS[task_id]
    wait_ms = max(0, min(int(args.get("wait_ms", 0)), 30000))
    if wait_ms > 0 and not task["done"]:
        deadline = time.monotonic() + (wait_ms / 1000.0)
        while time.monotonic() < deadline:
            if task["done"] or task["proc"].poll() is not None:
                time.sleep(0.05)
                break
            time.sleep(0.1)
    return _task_snapshot(task)


def tool_list_tasks(_args):
    with TASKS_LOCK:
        items = []
        for task in TASKS.values():
            snap = _task_snapshot(task, tail_chars=300)
            items.append({
                "task_id": snap["task_id"],
                "command": snap["command"],
                "status": snap["status"],
                "exit_code": snap["exit_code"],
            })
        return {"tasks": items, "count": len(items)}


def tool_kill_task(args):
    task_id = args.get("task_id")
    if not task_id or task_id not in TASKS:
        raise ValueError(f"Unknown task_id: {task_id}")
    task = TASKS[task_id]
    proc = task["proc"]
    if proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            time.sleep(0.3)
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        time.sleep(0.1)
    return _task_snapshot(task)


def tool_schedule_wait(args):
    seconds = max(1, min(float(args.get("seconds", 5)), 300))
    task_id = args.get("task_id")
    reason = args.get("reason", "")
    start = time.monotonic()
    deadline = start + seconds
    early_done = False

    while time.monotonic() < deadline:
        if task_id and task_id in TASKS:
            task = TASKS[task_id]
            if task["done"] or task["proc"].poll() is not None:
                early_done = True
                break
        time.sleep(0.25)

    res = {
        "waited_seconds": round(time.monotonic() - start, 2),
        "early_wakeup": early_done,
        "reason": reason,
    }
    if task_id and task_id in TASKS:
        res["task"] = _task_snapshot(TASKS[task_id])
    return res


TOOLS = [
    {
        "name": "run_command",
        "description": (
            "Run a shell command in an interactive PTY. Waits up to wait_ms (default 5000ms); "
            "if still running (e.g. waiting for prompt like 'Continue? [yes, no]' or long build), "
            "backgrounds it and returns task_id + live output so you can use send_input/check_task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to execute."},
                "cwd": {"type": "string", "description": "Working directory (optional)."},
                "wait_ms": {"type": "integer", "description": "Milliseconds to wait before returning (200-30000, default 5000)."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "send_input",
        "description": (
            "Send text or Enter to a running background PTY task (e.g. 'yes', 'y', '1', or '' for Enter) "
            "and return new output."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID returned by run_command."},
                "input_text": {"type": "string", "description": "Text to type (empty string sends just Enter if append_newline is true)."},
                "append_newline": {"type": "boolean", "description": "Append newline/Enter (default true)."},
                "wait_ms": {"type": "integer", "description": "Milliseconds to wait for response (default 3000)."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "check_task",
        "description": "Check status and recent output of a background task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to inspect."},
                "wait_ms": {"type": "integer", "description": "Optional ms to wait for completion (0-30000)."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "list_tasks",
        "description": "List all active and completed background tasks.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "kill_task",
        "description": "Terminate a running background task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to kill."},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "schedule_wait",
        "description": "Timer/wait tool: wait up to N seconds (1-300), waking early if an optional task_id finishes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "number", "description": "Seconds to wait (1-300)."},
                "task_id": {"type": "string", "description": "Optional task_id to wake early on completion."},
                "reason": {"type": "string", "description": "Optional reason for waiting."},
            },
            "required": ["seconds"],
        },
    },
]

HANDLERS = {
    "run_command": tool_run_command,
    "send_input": tool_send_input,
    "check_task": tool_check_task,
    "list_tasks": tool_list_tasks,
    "kill_task": tool_kill_task,
    "schedule_wait": tool_schedule_wait,
}


def _send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                if name not in HANDLERS:
                    raise ValueError(f"Unknown tool: {name}")
                out = HANDLERS[name](args)
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                })
            except Exception as e:
                _send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {e}"}],
                        "isError": True,
                    },
                })
        elif req_id is not None:
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })


if __name__ == "__main__":
    main()
