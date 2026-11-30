#!/usr/bin/env python3
"""Stand-in for Claude Code in integration tests.

Accepts the launcher's argv (prompt, --session-id, --settings, --disallowedTools ...),
records it, fires the SessionStart / Stop hooks from the settings file through a
shell exactly as Claude would, tries to reach the relay from inside the task
session (must be refused), then idles until killed or until a 'quit' file shows up.
"""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path


def fire(settings, event, payload):
    for group in settings["hooks"].get(event, []):
        for h in group["hooks"]:
            subprocess.run(h["command"], shell=True, input=json.dumps(payload), text=True)


def main():
    argv = sys.argv[1:]
    prompt = argv[0]
    sid = argv[argv.index("--session-id") + 1]
    settings_path = Path(argv[argv.index("--settings") + 1])
    disallowed = argv[argv.index("--disallowedTools") + 1:] if "--disallowedTools" in argv else []
    task_dir = settings_path.parent
    state_dir = task_dir.parent.parent
    settings = json.loads(settings_path.read_text())

    (task_dir / "fake_claude.json").write_text(json.dumps({
        "prompt_head": prompt[:80], "session_id": sid, "disallowed": disallowed,
        "cwd": os.getcwd(), "pid": os.getpid(), "env_cmux": sorted(k for k in os.environ if k.startswith("CMUX")),
    }, ensure_ascii=False))

    fire(settings, "SessionStart", {"session_id": sid, "hook_event_name": "SessionStart", "source": "startup",
                                    "cwd": os.getcwd()})

    # A task session holding the token must still be refused (peer ancestry check).
    probe = {"error": "not attempted"}
    try:
        token = (state_dir / "token").read_text().strip()
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(state_dir / "relay.sock"))
        s.sendall((json.dumps({"token": token, "request": {"type": "ping"}}) + "\n").encode())
        with s.makefile() as f:
            probe = json.loads(f.readline())
        s.close()
    except Exception as e:  # noqa: BLE001
        probe = {"error": repr(e)}
    (task_dir / "fake_probe.json").write_text(json.dumps(probe, ensure_ascii=False))

    Path(os.getcwd(), "hello.txt").write_text("hello\n")
    fire(settings, "Stop", {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": False,
                            "last_assistant_message": "## 최종 보고\n- 결과: 성공"})
    while not (task_dir / "quit").exists():
        time.sleep(0.2)
    sys.exit(int((task_dir / "quit").read_text() or 0))


if __name__ == "__main__":
    main()
