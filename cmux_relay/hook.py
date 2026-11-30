#!/usr/bin/env python3
"""Claude Code hook entrypoint for task sessions (V3).

Usage (from the per-task settings.json): hook.py <spool_path> <label>

Reads the hook JSON from stdin and appends one compact line to the task spool.
Never blocks or fails Claude: always exits 0. The relay treats spool lines as
untrusted observations (they cannot trigger execution). Standalone on purpose.
"""

import json
import os
import re
import sys
import time

KEEP = (
    "session_id", "hook_event_name", "cwd", "source", "reason", "permission_mode",
    "tool_name", "notification_type", "message", "title", "stop_hook_active",
    "last_assistant_message", "transcript_path", "prompt", "error", "is_interrupt",
)
MAX_TEXT = 4000
# Text fields the relay must see whole or by their end (final report / question sit at the end).
LONG_FIELDS = {"prompt": 20000, "last_assistant_message": 10000}
EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(?:'([^']*)'|\"([^\"]*)\"|\\?([A-Za-z_][\w.-]*))")


def command_skeleton(cmd: str) -> str:
    """The command without heredoc bodies. Claude often writes a file inline and runs the
    tests in the same command; the body (file contents) is not needed and must not push
    the test line past the size limit (P3 demo, 2026-12-01). A body is dropped only when
    its terminator line is found; otherwise the text is kept as it is."""
    lines = cmd.splitlines()
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in _HEREDOC.finditer(line):
            tabs, word = m.group(1) == "-", m.group(2) or m.group(3) or m.group(4)
            j = i
            while j < len(lines) and (lines[j].lstrip("\t") if tabs else lines[j]) != word:
                j += 1
            if j == len(lines):
                break
            out.append(lines[j])
            i = j + 1
    return "\n".join(out)


def _clip(key, v):
    if not isinstance(v, str):
        return v
    limit = LONG_FIELDS.get(key, MAX_TEXT)
    if len(v) <= limit:
        return v
    if key == "last_assistant_message":
        return v[:2000] + "\n…(중략)…\n" + v[-(limit - 2000):]
    return v[:limit]


def main():
    try:
        spool, label = sys.argv[1], sys.argv[2]
        payload = json.load(sys.stdin)
        rec = {"label": label, "t": time.time()}
        for k in KEEP:
            if k in payload:
                rec[k] = _clip(k, payload[k])
        # Tool evidence for result judgement (kept inside the relay, never posted).
        if label in ("PostToolUse", "PostToolUseFailure") and payload.get("tool_name") == "Bash":
            ti = payload.get("tool_input") or {}
            tr = payload.get("tool_response")
            rec["bash_command"] = command_skeleton(str(ti.get("command", "")))[:MAX_TEXT]
            rec["bash_failed"] = label == "PostToolUseFailure"
            if isinstance(tr, dict):
                for k in ("exit_code", "exitCode", "returncode", "interrupted", "is_error"):
                    if k in tr:
                        rec["bash_" + k] = tr[k]
                out = str(tr.get("stdout") or "") + "\n" + str(tr.get("stderr") or "")
                rec["bash_output_tail"] = out[-3000:]
            if label == "PostToolUseFailure":
                err = str(payload.get("error") or "")
                rec["bash_output_tail"] = err[-3000:]
                rec["error"] = err[:300]
        elif payload.get("tool_name") in EDIT_TOOLS and label == "PostToolUse":
            ti = payload.get("tool_input") or {}
            path = ti.get("file_path") or ti.get("notebook_path")
            if isinstance(path, str):
                rec["edit_path"] = path[:1000]
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        fd = os.open(spool, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
