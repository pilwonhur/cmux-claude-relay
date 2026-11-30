#!/usr/bin/env python3
"""Fixed launcher that runs inside a task's local-tmux session (F2.5).

Usage: launcher.py <state_dir> <task_id>

Runs Claude Code with argv built from the relay-written launch.json (no shell),
records its PID and exit code, and then stays in the pane without reading
input, so the pane never falls back to a shell that could take relay input as
shell commands. Standalone on purpose: it is started with `python3 -I`.

Modes (launch.json):
- interactive: `claude <prompt> --session-id ...` (the TUI).
- interactive + resume: `claude --resume <session id>` with no prompt (F6.6).
- noninteractive: `claude -p --session-id ... --output-format json`, prompt on
  stdin, final JSON to result.json; the pane shows only a start line and the
  final message.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

TASK_ID_RE = re.compile(r"^DEV-\d{4,}$")


def _write_state(path, **fields):
    state = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
    state.update(fields)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def _resolve_claude(configured):
    if configured:
        return configured
    for p in (os.environ.get("PATH") or "").split(os.pathsep):
        if "cmux-cli-shims" in p:
            continue  # session-specific cmux wrapper paths do not survive
        cand = os.path.join(p, "claude")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("claude")


def main():
    if len(sys.argv) != 3 or not TASK_ID_RE.match(sys.argv[2]):
        print("launcher: invalid arguments", file=sys.stderr)
        sys.exit(2)
    state_dir, task_id = sys.argv[1], sys.argv[2]
    task_dir = os.path.join(state_dir, "tasks", task_id)
    with open(os.path.join(task_dir, "launch.json"), encoding="utf-8") as f:
        launch = json.load(f)
    state_path = os.path.join(task_dir, "launcher.state")

    claude = _resolve_claude(launch.get("claude_bin"))
    if not claude:
        _write_state(state_path, launcher_pid=os.getpid(), error="claude not found", exit_code=127, ended_at=time.time())
        print("Claude Code 실행 파일을 찾지 못했습니다.")
        _hold()
    with open(launch["prompt_path"], encoding="utf-8") as f:
        prompt = f.read()
    mode = launch.get("mode", "interactive")
    sid = launch["claude_session_id"]

    if mode == "noninteractive":
        argv = [claude, "-p", "--session-id", sid, "--settings", launch["settings_path"], "--output-format", "json"]
        if launch.get("permission_mode") in ("auto", "acceptEdits"):  # D14; never bypass modes
            argv += ["--permission-mode", launch["permission_mode"]]
    elif launch.get("resume"):
        argv = [claude, "--resume", sid, "--settings", launch["settings_path"]]
    else:
        # Prompt goes first as one argv element; the variadic --disallowedTools goes last.
        argv = [claude, prompt, "--session-id", sid, "--settings", launch["settings_path"]]
    if launch.get("disallowed_tools"):
        argv += ["--disallowedTools", *launch["disallowed_tools"]]

    os.chdir(launch["cwd"])
    _write_state(state_path, launcher_pid=os.getpid(), claude_bin=claude, started_at=time.time())
    if mode == "noninteractive":
        print(f"[{task_id}] 비대화형으로 실행 중입니다. 결과는 끝난 뒤 Discord로 보고됩니다.\n", flush=True)
        out_path = launch["output_path"]
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(launch["prompt_path"], "rb") as stdin, os.fdopen(fd, "wb") as stdout:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=stdout)
            _write_state(state_path, claude_pid=proc.pid)
            code = proc.wait()
        _write_state(state_path, exit_code=code, ended_at=time.time())
        _show_result(out_path)
    else:
        proc = subprocess.Popen(argv)
        _write_state(state_path, claude_pid=proc.pid)
        code = proc.wait()
        _write_state(state_path, exit_code=code, ended_at=time.time())
    print(f"\n[{task_id}] Claude Code가 종료되었습니다 (exit {code}). 이 창은 입력을 받지 않습니다.")
    _hold()


def _show_result(path):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        text = str(doc.get("result") or "")
    except (OSError, ValueError):
        text = ""
    if text:
        print(text[-6000:])


def _hold():
    for sig in (signal.SIGINT, signal.SIGTSTP, signal.SIGQUIT):
        signal.signal(sig, signal.SIG_IGN)
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
