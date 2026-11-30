"""Paths, constants and configuration loading."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PKG_DIR.parent

TASK_ID_RE = re.compile(r"^DEV-\d{4,}$")
SNOWFLAKE_RE = re.compile(r"^\d{5,25}$")

# Task states (internal code -> label shown to the professor).
STATE_LABELS = {
    "proposed": "승인 대기",
    "queued": "대기열",
    "starting": "시작 중",
    "running": "진행 중",
    "waiting": "답변 대기",
    "done": "완료",
    "failed": "실패",
    "needs_check": "확인 필요",
    "cancelled": "취소",
    "closed": "정리됨",
}
ACTIVE_STATES = {"starting", "running", "waiting", "needs_check"}
# States whose session the relay keeps watching: finished rounds stay open for
# follow-up instructions and local work until cleanup (F8.3).
OBSERVED_STATES = ACTIVE_STATES | {"done", "failed"}

OWNERSHIP_VIA_LABELS = {
    "discord": "Discord 요청",
    "local": "로컬 명령(relayctl)",
    "implicit_prompt": "작업 세션에 직접 입력",
    "implicit_refusal": "입력창에 쓰다 만 글이나 대화상자가 있어 중계 입력을 멈춤",
}
# States that count against the concurrency limit (F3.4). Over the limit, an approved
# start waits in the queue (P3) and starts when a slot frees.
LIMIT_STATES = {"starting", "running", "waiting"}
# Approved but not started: holds its path against other tasks (F3.2).
CLAIM_STATES = ACTIVE_STATES | {"queued"}
MODE_LABELS = {"interactive": "대화형", "noninteractive": "비대화형"}

DEFAULTS: dict = {
    # Discord account id of the professor (author check for approvals, §5.4 A).
    "professor_discord_id": None,
    "openclaw_bin": None,  # None = PATH, then Homebrew (see BIN_FALLBACKS)
    "openclaw_account": "main",
    # None = PATH, then the usual install location (SSH login shells have no cmux on PATH).
    "cmux_bin": None,
    "tmux_bin": None,
    "local_tmux_socket": str(Path.home() / ".cmux" / "local-tmux" / "server.sock"),
    # Claude binary used inside task sessions. None = resolve inside the session.
    "claude_bin": None,
    "python_bin": sys.executable,
    "session_prefix": "relay-",
    "max_active_tasks": 3,
    "approval_ttl_hours": 24,
    "start_confirm_timeout_s": 30,
    "prd_max_bytes": 5 * 1024 * 1024,
    # Discord-origin requests must come from a process under the OpenClaw gateway.
    "require_gateway_ancestor": True,
    "gateway_cmd_pattern": "openclaw/dist/index.js gateway",
    # D12 (2026-11-30): Discord-origin calls must run from Chris's workspace. Each OpenClaw
    # assistant runs its commands in its own workspace (workspace-<name>), so this keeps
    # other assistants' misdirected calls out. Same-user code can still fake it.
    "require_chris_workspace": True,
    "chris_workspace": str(Path.home() / ".openclaw" / "workspace"),
    # Narrowing only (PRD §5.5): keep task sessions from driving tmux/cmux directly.
    # AskUserQuestion (V8, 2026-11-30): questions come as plain text so the relay can
    # read them from the Stop hook and answer by paste instead of a dialog.
    "disallowed_tools": ["Bash(tmux *)", "Bash(cmux *)", "AskUserQuestion"],
    # P2: events to Chris (§5.6.5, V7/V11).
    "openclaw_agent": "main",
    "deliver_events": True,
    "event_turn_timeout_s": 300,
    "event_agent_attempts": 2,
    "stall_minutes": 30,          # D8 proposal
    "max_auto_answers": 3,        # F5.4 / D3 proposal
    # R2 inputs: re-read the professor's source message through the gateway (author check).
    "verify_r2_source": True,
    "input_max_chars": 8000,
    "input_confirm_timeout_s": 8,
    "stop_confirm_timeout_s": 8,
    # P3. Non-interactive runs (`claude -p`) start in Claude Code's "default" permission
    # mode, where file writes and most commands are denied without a prompt (V10,
    # 2026-12-01), unlike interactive sessions that start in the professor's "auto" mode.
    # D14 (professor, 2026-12-01): B. The professor's config.json sets "auto" so `-p` runs
    # with the same mode as interactive sessions (PRD §5.5 exception for non-interactive
    # only). The code default stays None; only NONINTERACTIVE_PERMISSION_MODES are accepted.
    "noninteractive_permission_mode": None,
    "stale_session_days": 7,            # F8.3 / D5 proposal: notify once, never close
    "audit_max_bytes": 20 * 1024 * 1024,  # rotate audit.jsonl beyond this (§11); D9 decides deletion
}


BIN_FALLBACKS = {
    "cmux_bin": ("cmux", ("/Applications/cmux.app/Contents/Resources/bin/cmux",)),
    "tmux_bin": ("tmux", ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux")),
    "openclaw_bin": ("openclaw", ("/opt/homebrew/bin/openclaw", "/usr/local/bin/openclaw")),
}


def resolve_bin(name: str, fallbacks: tuple[str, ...]) -> str:
    found = shutil.which(name)
    if found:
        return found
    for path in fallbacks:
        if os.access(path, os.X_OK):
            return path
    return name


def default_state_dir() -> Path:
    env = os.environ.get("CMUX_RELAY_STATE_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "state" / "cmux-claude-relay"


class Config:
    def __init__(self, state_dir: Path, values: dict):
        self.state_dir = Path(state_dir)
        self.values = dict(values)
        for key, (name, fallbacks) in BIN_FALLBACKS.items():
            if not self.values.get(key):
                self.values[key] = resolve_bin(name, fallbacks)

    def __getitem__(self, key):
        return self.values[key]

    def get(self, key, default=None):
        return self.values.get(key, default)

    # Derived paths -------------------------------------------------------
    @property
    def socket_path(self) -> Path:
        return self.state_dir / "relay.sock"

    @property
    def token_path(self) -> Path:
        return self.state_dir / "token"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "ledger.sqlite3"

    @property
    def audit_path(self) -> Path:
        return self.state_dir / "audit.jsonl"

    @property
    def tasks_dir(self) -> Path:
        return self.state_dir / "tasks"

    def task_dir(self, task_id: str) -> Path:
        if not TASK_ID_RE.match(task_id):
            raise ValueError(f"invalid task id: {task_id!r}")
        return self.tasks_dir / task_id

    def session_name(self, task_id: str) -> str:
        return f"{self['session_prefix']}{task_id}"


# Never "bypassPermissions"/"dontAsk": the relay must not go past what the professor's
# own interactive sessions are allowed (PRD §5.5, D14).
NONINTERACTIVE_PERMISSION_MODES = (None, "auto", "acceptEdits")


def load_config(state_dir: Path | None = None) -> Config:
    state_dir = Path(state_dir) if state_dir else default_state_dir()
    values = dict(DEFAULTS)
    cfg_file = state_dir / "config.json"
    if cfg_file.exists():
        with open(cfg_file, encoding="utf-8") as f:
            values.update(json.load(f))
    if values.get("noninteractive_permission_mode") not in NONINTERACTIVE_PERMISSION_MODES:
        raise ValueError(f"config.json: noninteractive_permission_mode must be one of "
                         f"{NONINTERACTIVE_PERMISSION_MODES}, got {values['noninteractive_permission_mode']!r}")
    return Config(state_dir, values)


def ensure_state_dir(cfg: Config) -> None:
    for d in (cfg.state_dir, cfg.tasks_dir):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
