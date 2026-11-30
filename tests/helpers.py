"""Shared test fixtures (stdlib unittest only)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cmux_relay.config import DEFAULTS, Config, ensure_state_dir  # noqa: E402
from cmux_relay.handlers import DISCORD_EPOCH_MS, Relay  # noqa: E402
from cmux_relay.ledger import AuditLog, Ledger  # noqa: E402
from cmux_relay.sessions import LocalTmux  # noqa: E402

PROF = "111111111111111111"
OTHER = "222222222222222222"
CH_A = "300000000000000001"
CH_B = "300000000000000002"


def snowflake(ts: float | None = None) -> str:
    ts = time.time() if ts is None else ts
    snowflake.counter = getattr(snowflake, "counter", 0) + 1
    return str(((int(ts * 1000) - DISCORD_EPOCH_MS) << 22) + snowflake.counter)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def short_tmpdir(prefix: str) -> Path:
    # AF_UNIX paths are limited to ~104 bytes on macOS, so keep it short.
    return Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp")).resolve()


def make_config(state_dir: Path, **overrides) -> Config:
    values = dict(DEFAULTS)
    values.update({"professor_discord_id": PROF, "require_gateway_ancestor": False, "require_chris_workspace": False,
                   "start_confirm_timeout_s": 2, "session_prefix": "relaytest-"})
    values.update(overrides)
    cfg = Config(state_dir, values)
    ensure_state_dir(cfg)
    return cfg


class FakeSessions:
    """Stands in for cmux local-tmux in unit tests. On start it writes a
    SessionStart hook line, as the real launcher+hooks would."""

    socket_path = "/tmp/relay-fake.sock"

    RULE = "─" * 40

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.started: list[tuple[str, str, list[str]]] = []
        self.live: set[str] = set()
        self.emit_session_start = True
        # P2 input emulation: per-pane screen state and what reached each pane.
        self.panes: dict[str, str] = {}          # session name -> pane id
        self.screens: dict[str, dict] = {}       # pane id -> {"draft", "busy", "dialog"}
        self.composed: dict[str, str] = {}       # pane id -> text typed/pasted but not submitted
        self.keys: list[tuple[str, str, str]] = []  # (pane, op, text)
        self.submit_hook = True                  # Enter writes a UserPromptSubmit hook line

    def start(self, name, cwd, argv):
        self.started.append((name, cwd, argv))
        self.live.add(name)
        pane = f"%{len(self.panes) + 10}"
        self.panes[name] = pane
        self.screens[pane] = {"draft": "", "busy": False, "dialog": False}
        task_id = argv[-1]
        tdir = self.cfg.task_dir(task_id)
        launch = json.loads((tdir / "launch.json").read_text())
        if self.emit_session_start:
            with open(tdir / "events.jsonl", "a") as f:
                f.write(json.dumps({"label": "SessionStart", "t": time.time(),
                                    "session_id": launch["claude_session_id"], "source": "startup"}) + "\n")
        return {"local_tmux_id": f"FAKE-{name}", "socket": self.socket_path}

    def close(self, name):
        self.live.discard(name)

    def exists(self, name):
        return name in self.live

    def pane(self, name):
        if name not in self.live:
            return None
        return {"tmux_session_id": "$9", "pane_id": self.panes.get(name, "%9"), "pane_pid": 1, "dead": False, "path": ""}

    # --- P2 -----------------------------------------------------------------
    def _name_of(self, pane):
        return next(n for n, p in self.panes.items() if p == pane)

    def capture(self, pane):
        sc = self.screens[pane]
        if sc["dialog"]:
            return "Do you want to proceed?\n❯ 1. Yes\n  2. No\n"
        footer = "  ⏵⏵ auto mode on (shift+tab to cycle)" + (" · esc to interrupt" if sc["busy"] else "")
        draft = sc["draft"] + self.composed.get(pane, "")
        return f"⏺ 이전 출력\n{self.RULE}\n\x1b[39m❯\xa0{draft}\n{self.RULE}\n{footer}\n"

    def type_text(self, pane, text):
        self.keys.append((pane, "type", text))
        self.composed[pane] = self.composed.get(pane, "") + text

    def paste(self, pane, text):
        self.keys.append((pane, "paste", text))
        self.composed[pane] = self.composed.get(pane, "") + text

    def send_key(self, pane, key):
        self.keys.append((pane, "key", key))
        sc = self.screens[pane]
        if key == "Escape":
            sc["busy"] = False
        elif key == "Enter":
            prompt = sc["draft"] + self.composed.pop(pane, "")
            sc["draft"] = ""
            sc["busy"] = True
            if self.submit_hook:
                self.hook(self._name_of(pane), label="UserPromptSubmit", prompt=prompt)

    def hook(self, name, **rec):
        """Append one hook record to the task's spool, as hook.py would."""
        task_id = name[len(self.cfg["session_prefix"]):]
        tdir = self.cfg.task_dir(task_id)
        sid = json.loads((tdir / "launch.json").read_text())["claude_session_id"]
        with open(tdir / "events.jsonl", "a") as f:
            f.write(json.dumps({"t": time.time(), "session_id": sid, **rec}, ensure_ascii=False) + "\n")

    def server_pid(self):
        return None

    def attach_commands(self, name):
        return LocalTmux.attach_commands(self, name)  # type: ignore[arg-type]


class Env:
    """Temp state dir + PRD + work folders + fake Discord messages."""

    def __init__(self):
        self.base = short_tmpdir("rly")
        self.state = self.base / "state"
        self.cfg = make_config(self.state)
        self.sessions = FakeSessions(self.cfg)
        self.messages: dict[str, dict] = {}
        self.relay = Relay(self.cfg, Ledger(self.cfg.db_path), AuditLog(self.cfg.audit_path), self.sessions,
                           fetch_message=self._fetch, sleep=lambda s: time.sleep(0.01))
        self.prd = self.base / "PRD.md"
        self.prd.write_text("# PRD\nhello.txt 를 만든다.\n")
        self.work = self.base / "work"
        self.work.mkdir()
        self.alt = self.base / "alt"
        self.alt.mkdir()

    def cleanup(self):
        self.relay.ledger.conn.close()
        shutil.rmtree(self.base, ignore_errors=True)

    def _fetch(self, channel_id, message_id):
        from cmux_relay.approval import ApprovalError
        m = self.messages.get(message_id)
        if not m or m["channel_id"] != channel_id:
            raise ApprovalError("승인 메시지를 찾지 못함")
        return m

    def message(self, content: str, *, author=PROF, channel=CH_A, edited=False, ts=None) -> str:
        ts = time.time() if ts is None else ts
        mid = snowflake(ts)
        self.messages[mid] = {"id": mid, "channel_id": channel, "author": {"id": author}, "content": content,
                              "timestamp": iso(ts), "edited_timestamp": iso(ts + 5) if edited else None}
        return mid

    def origin(self, channel=CH_A, message_id=None):
        return {"kind": "discord", "channel_id": channel, "message_id": message_id or self.message("개발 지시", channel=channel),
                "author_id": PROF}

    def call(self, req: dict, via_gateway=True, cwd=None):
        caller = {"pid": os.getpid(), "via_gateway": via_gateway, "in_task_session": False}
        if cwd is not None:
            caller["cwd"] = str(cwd)
        return self.relay.handle(req, caller)

    def propose(self, channel=CH_A, path=None, **body):
        b = {"project": "demo", "prd_path": str(self.prd), "mode": "interactive",
             "recommended_path": str(path or self.work), "reason": "테스트"}
        b.update(body)
        origin = self.origin(channel)
        return self.call({"type": "propose", "request_id": f"discord:{origin['message_id']}", "origin": origin, "body": b})

    def start(self, task_id, approval_text, *, channel=CH_A, final_path=None, author=PROF, edited=False,
              request_id=None, approval_channel=None):
        mid = self.message(approval_text, author=author, channel=approval_channel or channel, edited=edited)
        body = {"approval": {"channel_id": approval_channel or channel, "message_id": mid}}
        if final_path:
            body["final_path"] = str(final_path)
        return self.call({"type": "start", "request_id": request_id or f"discord:{mid}", "task_id": task_id,
                          "origin": {"kind": "discord", "channel_id": channel, "message_id": mid, "author_id": author},
                          "body": body})
