"""Task ledger (SQLite) and append-only audit log (F9)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    state TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    task_id TEXT,
    response TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    delivery_state TEXT NOT NULL DEFAULT 'recorded',
    created_at REAL NOT NULL
);
"""


class AuditLog:
    """Append-only JSONL. Write failures propagate so callers do not execute
    without a record (F9.2)."""

    def __init__(self, path: Path, max_bytes: int | None = None):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def write(self, kind: str, **fields) -> None:
        rec = {"t": time.time(), "kind": kind, **fields}
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            self._rotate_if_big()
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)


    def _rotate_if_big(self) -> None:
        """§11: keep audit.jsonl bounded. Old files are kept (deletion waits for D9)."""
        if not self.max_bytes:
            return
        try:
            if self.path.stat().st_size < self.max_bytes:
                return
        except OSError:
            return
        stamp = time.strftime("%Y%m%d-%H%M%S")
        os.replace(self.path, self.path.with_name(f"{self.path.stem}-{stamp}{self.path.suffix}"))


class Ledger:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        new = not self.db_path.exists()
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(events)")}
        for col, decl in (("attempts", "INTEGER NOT NULL DEFAULT 0"),
                          ("next_attempt_at", "REAL NOT NULL DEFAULT 0"),
                          ("delivery_info", "TEXT")):
            if col not in cols:  # P1 ledgers predate event delivery
                self.conn.execute(f"ALTER TABLE events ADD COLUMN {col} {decl}")
        if new:
            os.chmod(self.db_path, 0o600)
        self.lock = threading.RLock()

    # Meta (boot time, ...) -------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, value))

    # Tasks -----------------------------------------------------------------
    def next_task_id(self) -> tuple[str, int]:
        row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM tasks").fetchone()
        seq = int(row[0]) + 1
        return f"DEV-{seq:04d}", seq

    def insert_task(self, task_id: str, seq: int, state: str, data: dict) -> None:
        now = time.time()
        self.conn.execute(
            "INSERT INTO tasks(task_id, seq, state, data, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (task_id, seq, state, json.dumps(data, ensure_ascii=False), now, now),
        )

    def get_task(self, task_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT task_id, state, data, created_at, updated_at FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        return _row_to_task(row) if row else None

    def update_task(self, task_id: str, state: str | None = None, **changes) -> dict:
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        data = task["data"]
        data.update(changes)
        new_state = state or task["state"]
        self.conn.execute(
            "UPDATE tasks SET state=?, data=?, updated_at=? WHERE task_id=?",
            (new_state, json.dumps(data, ensure_ascii=False), time.time(), task_id),
        )
        return self.get_task(task_id)

    def list_tasks(self, states: set[str] | None = None) -> list[dict]:
        rows = self.conn.execute(
            "SELECT task_id, state, data, created_at, updated_at FROM tasks ORDER BY seq"
        ).fetchall()
        tasks = [_row_to_task(r) for r in rows]
        if states is not None:
            tasks = [t for t in tasks if t["state"] in states]
        return tasks

    # Requests (idempotency, §8.1) ------------------------------------------
    def get_request(self, request_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT type, task_id, response FROM requests WHERE request_id=?", (request_id,)
        ).fetchone()
        if not row:
            return None
        return {"type": row[0], "task_id": row[1], "response": json.loads(row[2])}

    def save_request(self, request_id: str, rtype: str, task_id: str | None, response: dict) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO requests(request_id, type, task_id, response, created_at) VALUES (?,?,?,?,?)",
            (request_id, rtype, task_id, json.dumps(response, ensure_ascii=False), time.time()),
        )

    # Events -----------------------------------------------------------------
    def add_event(self, task_id: str, kind: str, payload: dict, delivery_state: str = "internal") -> int:
        """delivery_state: 'internal' (kept for state and evidence only) or 'recorded'
        (to be delivered to Chris, §9.4: recorded -> attempting -> delivered | retry | ...)."""
        cur = self.conn.execute(
            "INSERT INTO events(task_id, kind, payload, delivery_state, created_at) VALUES (?,?,?,?,?)",
            (task_id, kind, json.dumps(payload, ensure_ascii=False), delivery_state, time.time()),
        )
        return int(cur.lastrowid)

    _EV_COLS = "event_id, task_id, kind, payload, delivery_state, created_at, attempts, next_attempt_at, delivery_info"

    def list_events(self, task_id: str, kinds: tuple[str, ...] | None = None) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {self._EV_COLS} FROM events WHERE task_id=? ORDER BY event_id", (task_id,),
        ).fetchall()
        evs = [_row_to_event(r) for r in rows]
        return [e for e in evs if e["kind"] in kinds] if kinds else evs

    def get_event(self, event_id: int) -> dict | None:
        row = self.conn.execute(f"SELECT {self._EV_COLS} FROM events WHERE event_id=?", (event_id,)).fetchone()
        return _row_to_event(row) if row else None

    def due_events(self, now: float, kinds: tuple[str, ...] | None = None) -> list[dict]:
        # 'attempting' left over from a crash is retried (at-least-once, §11); Chris drops repeats by event ID.
        # P1-era rows (bash, turn_end, ...) are 'recorded' too, so callers pass the kinds they deliver.
        sql = (f"SELECT {self._EV_COLS} FROM events WHERE delivery_state IN ('recorded','retry','attempting') "
               "AND next_attempt_at <= ?")
        args: list = [now]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        rows = self.conn.execute(sql + " ORDER BY event_id", args).fetchall()
        return [_row_to_event(r) for r in rows]

    def set_delivery(self, event_id: int, state: str, *, info: dict | None = None,
                     attempts: int | None = None, next_attempt_at: float | None = None) -> None:
        sets, args = ["delivery_state=?"], [state]
        if info is not None:
            sets.append("delivery_info=?")
            args.append(json.dumps(info, ensure_ascii=False))
        if attempts is not None:
            sets.append("attempts=?")
            args.append(attempts)
        if next_attempt_at is not None:
            sets.append("next_attempt_at=?")
            args.append(next_attempt_at)
        self.conn.execute(f"UPDATE events SET {', '.join(sets)} WHERE event_id=?", (*args, event_id))


def _row_to_event(r) -> dict:
    return {"event_id": r[0], "task_id": r[1], "kind": r[2], "payload": json.loads(r[3]), "delivery_state": r[4],
            "created_at": r[5], "attempts": r[6], "next_attempt_at": r[7],
            "delivery_info": json.loads(r[8]) if r[8] else None}


def _row_to_task(row) -> dict:
    return {
        "task_id": row[0],
        "state": row[1],
        "data": json.loads(row[2]),
        "created_at": row[3],
        "updated_at": row[4],
    }
