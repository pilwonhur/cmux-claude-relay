"""Caller identification for the Unix socket (PRD §5.1 boundaries 2 and 3)."""

from __future__ import annotations

import socket
import subprocess

# macOS: SOL_LOCAL = 0, LOCAL_PEERPID = 0x002 (sys/un.h)
_SOL_LOCAL = 0
_LOCAL_PEERPID = 0x002


def peer_pid(conn: socket.socket) -> int | None:
    try:
        return int(conn.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID))
    except OSError:
        return None


def process_cwd(pid: int) -> str | None:
    """Working directory of a live process, read by the relay itself (not self-reported)."""
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-w", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in r.stdout.splitlines():
        if line.startswith("n"):
            return line[1:]
    return None


def process_table() -> dict[int, tuple[int, str]]:
    r = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True)
    table: dict[int, tuple[int, str]] = {}
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        table[pid] = (ppid, parts[2] if len(parts) > 2 else "")
    return table


def ancestry(pid: int, table: dict[int, tuple[int, str]] | None = None) -> list[tuple[int, str]]:
    """[(pid, command), ...] from pid up to (excluding) launchd."""
    table = table if table is not None else process_table()
    chain: list[tuple[int, str]] = []
    seen: set[int] = set()
    while pid in table and pid not in seen and pid > 1:
        seen.add(pid)
        ppid, cmd = table[pid]
        chain.append((pid, cmd))
        pid = ppid
    return chain
