"""cmux local-tmux session control (F2).

Session creation goes through `cmux local-tmux`. It does not need the cmux
socket capability (works from SSH or plain tmux), but it does need a UTF-8
locale: without one it fails with "could not verify the tmux session
identity" (measured 2026-11-30). Inspection uses the raw tmux socket.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import uuid


class SessionError(Exception):
    pass


def utf8_env(base: dict | None = None) -> dict:
    """Environment for cmux/tmux calls with a UTF-8 character locale.
    Task sessions inherit LANG from here, so Korean text also displays right."""
    env = dict(os.environ if base is None else base)
    effective = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or ""
    if re.search(r"utf-?8", effective, re.IGNORECASE):
        return env
    env.pop("LC_ALL", None)
    env.pop("LC_CTYPE", None)
    env["LANG"] = "en_US.UTF-8"
    return env


class LocalTmux:
    def __init__(self, cmux_bin: str, tmux_bin: str, socket_path: str):
        self.cmux_bin = cmux_bin
        self.tmux_bin = tmux_bin
        self.socket_path = socket_path

    # Creation -------------------------------------------------------------
    def start(self, name: str, cwd: str, command_argv: list[str]) -> dict:
        """Start a detached session running command_argv. The command string
        is built only from fixed paths and a validated task id."""
        cmd = shlex.join(command_argv)
        r = subprocess.run(
            [self.cmux_bin, "local-tmux", "start", name, "--cwd", cwd, "--command", cmd, "--detached"],
            capture_output=True, text=True, timeout=60, env=utf8_env(),
        )
        if r.returncode != 0 or not r.stdout.startswith("OK"):
            raise SessionError((r.stderr or r.stdout or f"exit {r.returncode}").strip()[:300])
        fields = dict(tok.split("=", 1) for tok in r.stdout.split()[1:] if "=" in tok)
        return {"local_tmux_id": fields.get("id"), "socket": fields.get("socket", self.socket_path)}

    def close(self, name: str) -> None:
        subprocess.run([self.cmux_bin, "local-tmux", "close", name], capture_output=True, text=True, timeout=60,
                       env=utf8_env())

    # Inspection -------------------------------------------------------------
    def _tmux(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.tmux_bin, "-S", self.socket_path, *args], capture_output=True, text=True, timeout=10,
            env=utf8_env(),
        )

    def exists(self, name: str) -> bool:
        if not os.path.exists(self.socket_path):
            return False
        return self._tmux("has-session", "-t", f"={name}").returncode == 0

    def pane(self, name: str) -> dict | None:
        r = self._tmux(
            "list-panes", "-t", f"={name}", "-F",
            "#{session_id}\t#{pane_id}\t#{pane_pid}\t#{pane_dead}\t#{pane_current_path}",
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        sid, pane_id, pid, dead, path = r.stdout.splitlines()[0].split("\t")
        return {"tmux_session_id": sid, "pane_id": pane_id, "pane_pid": int(pid), "dead": dead == "1", "path": path}

    def server_pid(self) -> int | None:
        if not os.path.exists(self.socket_path):
            return None
        r = self._tmux("display-message", "-p", "#{pid}")
        try:
            return int(r.stdout.strip()) if r.returncode == 0 else None
        except ValueError:
            return None

    # Input (P2). Targets are pane ids ("%12") checked against the task binding first.
    def capture(self, target: str) -> str:
        """Visible screen with SGR codes (dim text = Claude's suggestion, not a draft)."""
        r = self._tmux("capture-pane", "-p", "-e", "-t", target)
        if r.returncode != 0:
            raise SessionError((r.stderr or "capture-pane failed").strip()[:200])
        return r.stdout

    def type_text(self, target: str, text: str) -> None:
        """Type one line literally (no key names, no newline)."""
        if "\n" in text or "\r" in text:
            raise SessionError("type_text takes a single line")
        r = self._tmux("send-keys", "-t", target, "-l", "--", text)
        if r.returncode != 0:
            raise SessionError((r.stderr or "send-keys failed").strip()[:200])

    def paste(self, target: str, text: str) -> None:
        """Bracketed paste: newlines stay text instead of submitting (measured 2026-11-30).
        The text goes through stdin, never through a shell or argv."""
        buf = f"relay-{uuid.uuid4().hex[:12]}"
        r = subprocess.run([self.tmux_bin, "-S", self.socket_path, "load-buffer", "-b", buf, "-"],
                           input=text, capture_output=True, text=True, timeout=10, env=utf8_env())
        if r.returncode != 0:
            raise SessionError((r.stderr or "load-buffer failed").strip()[:200])
        r = self._tmux("paste-buffer", "-p", "-d", "-b", buf, "-t", target)
        if r.returncode != 0:
            self._tmux("delete-buffer", "-b", buf)
            raise SessionError((r.stderr or "paste-buffer failed").strip()[:200])

    def send_key(self, target: str, key: str) -> None:
        if key not in ("Enter", "Escape"):
            raise SessionError(f"key not allowed: {key}")
        r = self._tmux("send-keys", "-t", target, key)
        if r.returncode != 0:
            raise SessionError((r.stderr or "send-keys failed").strip()[:200])

    def clients(self, name: str) -> list[dict]:
        """Clients attached to the session (cmux tabs, tmux over SSH, ...)."""
        r = self._tmux("list-clients", "-t", f"={name}", "-F", "#{client_tty}\t#{client_termname}\t#{client_pid}")
        if r.returncode != 0:
            return []
        out = []
        for line in r.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                out.append({"tty": parts[0], "term": parts[1], "pid": parts[2]})
        return out

    def attach_commands(self, name: str) -> dict:
        return {
            "cmux": f"cmux local-tmux attach {name}",
            # Raw tmux works outside cmux (no socket capability needed). SSH itself untested (V4).
            "ssh": f"tmux -S ~/.cmux/local-tmux/server.sock attach -t {name}",
        }


def process_alive_with(pid: int | None, needle: str) -> bool:
    """True if pid is alive and its command line contains needle."""
    if not pid:
        return False
    r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    return r.returncode == 0 and needle in r.stdout


def claude_processes(session_id: str) -> list[dict]:
    """Running Claude Code processes bound to this session id (--session-id or --resume).
    T6: attaching from another client must not start a second one."""
    if not session_id:
        return []
    r = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
    out = []
    for line in r.stdout.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if session_id in cmd and ("--session-id" in cmd or "--resume" in cmd) and "launcher.py" not in cmd:
            out.append({"pid": int(pid), "print_mode": " -p " in f" {cmd} "})
    return out
