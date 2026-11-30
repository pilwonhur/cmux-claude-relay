"""Per-task files written by the relay before a session starts."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
from pathlib import Path

from .config import PKG_DIR, Config

HOOK_EVENTS = (
    "SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure",
    "Notification", "PermissionRequest", "Stop", "StopFailure", "SessionEnd",
)
LAUNCHER = PKG_DIR / "launcher.py"
HOOK = PKG_DIR / "hook.py"
TEMPLATE = PKG_DIR / "templates" / "initial_prompt.md"

QUESTION_RULES = {
    "interactive": (
        "- PRD로 판단할 수 없거나 여러 방안 중 하나를 골라야 하면 추측하지 말고 질문으로 멈추세요. "
        "질문은 응답 맨 끝에 `## 질문` 제목을 달고 그 아래 일반 텍스트로 쓰세요. 선택지가 있으면 번호를 붙여 "
        "각 영향을 함께 적고, 관련 PRD 위치가 있으면 적으세요. 질문 도구(대화상자)는 쓰지 마세요."
    ),
    "noninteractive": (
        "- 이 작업은 비대화형(결과만 회수)입니다. 중간에 답을 받을 수 없으니, PRD로 정할 수 있는 것은 PRD를 따르고 "
        "사소한 것은 합리적으로 가정해 끝까지 진행한 뒤 가정을 최종 보고의 `남은 결정`에 적으세요.\n"
        "- 위에서 묻고 멈추라고 한 일(요구사항 변경, 덮어쓰기·삭제, 외부 전송, 범위 확장, 비용)이나 여러 방안 중 "
        "교수님이 골라야 하는 일이 나오면 하지 말고, 응답 맨 끝에 `## 질문` 제목을 달고 질문을 쓴 뒤 끝내세요. "
        "이때는 최종 보고 형식을 쓰지 마세요.\n"
        "- 이 실행에서는 일부 도구가 권한 없이 거부될 수 있습니다. 거부되면 다른 방법으로 우회하지 말고, "
        "무엇을 하지 못했는지 최종 보고에 적으세요(`worklog/` 기록이 거부된 경우 포함)."
    ),
}


def _write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


PRD_EMBED_MAX = 200 * 1024


class PRDChanged(Exception):
    pass


def approved_prd_text(prd_path: str, prd_sha256: str) -> str | None:
    """The PRD exactly as approved, for a `claude -p` run: in that mode reading a file outside
    the work folder can be denied (V10). Embedding it widens no permission. None if too big."""
    data = Path(prd_path).read_bytes()
    if hashlib.sha256(data).hexdigest() != prd_sha256:
        raise PRDChanged("승인 뒤 PRD가 바뀜")
    if len(data) > PRD_EMBED_MAX:
        return None
    return data.decode("utf-8", errors="replace")


def _prd_block(prd_text: str | None, prd_sha256: str) -> str:
    if prd_text is None:
        return ""
    return (f"\n아래는 중계가 승인 때의 해시(앞 8자리 {prd_sha256[:8]})와 같음을 확인한 PRD 원문입니다. "
            "해시를 다시 계산할 필요가 없습니다. 이 실행에서는 작업 폴더 밖 파일 읽기가 거부될 수 있으니 "
            "PRD 파일 대신 이 원문을 PRD로 쓰세요.\n\n===== PRD 원문 시작 =====\n"
            f"{prd_text.rstrip()}\n===== PRD 원문 끝 =====\n")


def render_prompt(task_id: str, prd_path: str, prd_sha256: str, cwd: str, mode: str = "interactive",
                  prd_text: str | None = None) -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    for key, val in {
        "{{TASK_ID}}": task_id,
        "{{PRD_PATH}}": prd_path,
        "{{PRD_SHA8}}": prd_sha256[:8],
        "{{CWD}}": cwd,
        "{{QUESTION_RULES}}": QUESTION_RULES[mode],
        "{{PRD_BLOCK}}": _prd_block(prd_text, prd_sha256),
    }.items():
        text = text.replace(key, val)
    if text.startswith("-"):
        text = " " + text  # never let the prompt be parsed as a CLI option
    return text


def prepare(cfg: Config, task_id: str, *, prd_path: str, prd_sha256: str, cwd: str, claude_session_id: str,
            mode: str = "interactive", resume: bool = False) -> dict:
    """resume=True reopens an earlier Claude session interactively (F6.6): no initial prompt."""
    tdir = cfg.task_dir(task_id)
    tdir.mkdir(parents=True, exist_ok=True)
    os.chmod(tdir, 0o700)
    spool = tdir / "events.jsonl"
    if not spool.exists():
        _write(spool, "")
    prompt_path = tdir / "prompt.txt"
    prd_text = approved_prd_text(prd_path, prd_sha256) if mode == "noninteractive" and not resume else None
    _write(prompt_path, "" if resume else render_prompt(task_id, prd_path, prd_sha256, cwd, mode, prd_text))

    python = cfg["python_bin"]
    hooks = {
        ev: [{"matcher": "*", "hooks": [{"type": "command", "command": shlex.join([python, "-I", str(HOOK), str(spool), ev])}]}]
        for ev in HOOK_EVENTS
    }
    settings_path = tdir / "settings.json"
    _write(settings_path, json.dumps({"hooks": hooks}, ensure_ascii=False, indent=1))

    launch = {
        "cwd": cwd,
        "claude_session_id": claude_session_id,
        "settings_path": str(settings_path),
        "prompt_path": str(prompt_path),
        "disallowed_tools": list(cfg["disallowed_tools"] or []),
        "claude_bin": cfg["claude_bin"],
        "mode": mode,
        "resume": bool(resume),
        "output_path": str(tdir / "result.json"),
        "permission_mode": (cfg.get("noninteractive_permission_mode") if mode == "noninteractive" and not resume
                            else None),
    }
    _write(tdir / "launch.json", json.dumps(launch, ensure_ascii=False, indent=1))
    return {"task_dir": str(tdir), "spool": str(spool), "settings": str(settings_path), "prompt": str(prompt_path),
            "output": launch["output_path"]}


def launcher_argv(cfg: Config, task_id: str) -> list[str]:
    return [cfg["python_bin"], "-I", str(LAUNCHER), str(cfg.state_dir), task_id]


def read_output(cfg: Config, task_id: str) -> dict:
    """Final JSON of a non-interactive run (`claude -p --output-format json`), or {}."""
    p = cfg.task_dir(task_id) / "result.json"
    try:
        with open(p, encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def read_launcher_state(cfg: Config, task_id: str) -> dict:
    p = cfg.task_dir(task_id) / "launcher.state"
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}
