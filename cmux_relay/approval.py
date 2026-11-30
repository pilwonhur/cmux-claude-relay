"""Approval verification (PRD §5.4 A, F1).

The relay does not trust Chris's claim that the professor approved. It reads
the approval message through the OpenClaw gateway (`openclaw message read`)
and checks the Discord-side author id, channel, edit state, time and content.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone

from .config import SNOWFLAKE_RE

APPROVE_WORDS = ("승인", "진행해", "진행하", "시작해", "좋아", "확정", "그대로")
APPROVE_LATIN_RE = re.compile(r"\b(ok|okay|yes|go)\b")
# Strong refusals always block. Weak ones ("말고", "아니") are normal when the
# professor names a different folder ("추천 폴더 말고 /x/y에서"), so they block
# only when no path is written in the message.
STRONG_NEGATIVE = ("취소", "보류", "하지 마", "하지마", "멈춰", "중지")
WEAK_NEGATIVE = ("말고", "아니")
# Start of a path written in a message: "/..." or "~/..." after start, space or quote.
# Paths may contain spaces ("My Documents"), so we count path starts instead
# of trying to cut out whole paths.
_PATH_START_RE = re.compile(r"(?:^|(?<=[\s`'\"(\[<]))(?:~?/)(?=[^\s/])")
_PATH_END = set(" \t\r\n`'\")]>,.;:!?")
_TASK_ID_IN_TEXT_RE = re.compile(r"DEV-\d{4,}(?!\d)")


class ApprovalError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _bin_dir_env(binary: str) -> dict:
    """openclaw is a `#!/usr/bin/env node` script: keep its own directory (where
    Homebrew also puts node) on PATH even if relayd started with a minimal PATH."""
    env = dict(os.environ)
    bin_dir = os.path.dirname(binary)
    parts = env.get("PATH", "").split(os.pathsep) if env.get("PATH") else []
    if bin_dir and bin_dir not in parts:
        env["PATH"] = os.pathsep.join([bin_dir, *parts])
    return env


def fetch_message(openclaw_bin: str, account: str, channel_id: str, message_id: str) -> dict:
    """Read one Discord message via the OpenClaw gateway. Read-only."""
    if not (SNOWFLAKE_RE.match(str(channel_id)) and SNOWFLAKE_RE.match(str(message_id))):
        raise ApprovalError("승인 메시지의 채널 ID나 메시지 ID 형식이 올바르지 않음")
    argv = [
        openclaw_bin, "message", "read", "--channel", "discord", "--account", account,
        "--target", f"channel:{channel_id}", "--message-id", str(message_id), "--json",
    ]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=_bin_dir_env(openclaw_bin))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ApprovalError(f"승인 메시지를 읽지 못함: {e}") from e
    if r.returncode != 0:
        raise ApprovalError(f"승인 메시지를 읽지 못함 (exit {r.returncode})")
    try:
        doc = json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise ApprovalError("승인 메시지 응답이 JSON이 아님") from e
    msgs = (doc.get("payload") or {}).get("messages") or []
    for m in msgs:
        if str(m.get("id")) == str(message_id):
            return m
    raise ApprovalError("승인 메시지를 찾지 못함")


def _parse_ts(value) -> float | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def count_path_starts(content: str) -> int:
    return len(_PATH_START_RE.findall(content or ""))


def path_forms(*paths: str) -> set[str]:
    """Spellings of the same folder the professor might write."""
    home = os.path.expanduser("~")
    forms: set[str] = set()
    for p in paths:
        if not p:
            continue
        for q in {p, os.path.expanduser(p), os.path.normpath(os.path.expanduser(p)), os.path.realpath(os.path.expanduser(p))}:
            q = q.rstrip("/") or "/"
            forms.add(q)
            if q == home or q.startswith(home + "/"):
                forms.add("~" + q[len(home):])
    return forms


def mentions_path(content: str, forms: set[str]) -> bool:
    """True if one of forms appears as a whole path (not as a prefix of a longer one)."""
    for f in forms:
        start = 0
        while True:
            i = content.find(f, start)
            if i < 0:
                break
            j = i + len(f)
            if content[j:j + 1] == "/":
                j += 1
            before_ok = i == 0 or content[i - 1] in _PATH_END or content[i - 1] in "([<"
            if before_ok and (j >= len(content) or content[j] in _PATH_END):
                return True
            start = i + 1
    return False


def verify_approval(
    message: dict,
    *,
    professor_id: str,
    task: dict,
    final_forms: set[str],
    path_changed: bool,
    pending_in_channel: int,
    now: float,
    ttl_hours: float,
) -> dict:
    """Return a summary dict on success, raise ApprovalError otherwise."""
    data = task["data"]
    origin = data["origin"]
    author = (message.get("author") or {}).get("id")
    if not professor_id:
        raise ApprovalError("교수님 Discord ID가 중계 설정에 없음")
    if str(author) != str(professor_id):
        raise ApprovalError("승인 메시지 작성자가 교수님이 아님")
    if str(message.get("channel_id")) != str(origin["channel_id"]):
        raise ApprovalError("승인 메시지가 작업을 시작한 채널에 있지 않음")
    if message.get("edited_timestamp"):
        raise ApprovalError("승인 메시지가 수정된 적이 있음")

    ts = _parse_ts(message.get("timestamp"))
    if ts is None:
        raise ApprovalError("승인 메시지 시각을 알 수 없음")
    if now - ts > ttl_hours * 3600:
        raise ApprovalError(f"승인 유효 시간({ttl_hours:g}시간)이 지남")

    content = message.get("content") or ""
    lowered = content.lower()
    is_origin_message = str(message.get("id")) == str(origin["message_id"])
    # An approval answers a proposal, so it must come after it. Only the original
    # instruction (which may name the folder itself, F1.3) may predate it.
    proposed_at = data.get("proposed_at")
    if not is_origin_message and proposed_at and ts + 5 < proposed_at:
        raise ApprovalError("승인 메시지가 경로 제안보다 앞섬")

    # Which task? (F1.4, §5.6.4)
    ids = set(_TASK_ID_IN_TEXT_RE.findall(content))
    if ids and task["task_id"] not in ids:
        raise ApprovalError("승인 메시지의 작업 번호가 다름")
    if len(ids) > 1:
        raise ApprovalError("승인 메시지에 작업 번호가 여러 개 있음")
    if not ids and pending_in_channel != 1:
        raise ApprovalError("승인 대기 작업이 여러 개인데 작업 번호가 없음")

    # Which path? (F1.3) A changed path must be written in the approval itself.
    n_paths = count_path_starts(content)
    path_in_message = mentions_path(content, final_forms)
    if n_paths > 1:
        raise ApprovalError("승인 메시지에 경로가 여러 개 있음. 최종 경로 하나만 적어 주세요")
    if path_changed and not path_in_message:
        raise ApprovalError("수정한 최종 경로가 승인 메시지에 없음")
    if n_paths == 1 and not path_in_message:
        raise ApprovalError("승인 메시지의 경로가 최종 경로와 다름")

    # Is it an approval at all?
    negatives = STRONG_NEGATIVE if path_in_message else STRONG_NEGATIVE + WEAK_NEGATIVE
    if any(w in content for w in negatives):
        raise ApprovalError("승인 메시지에 거부·보류 표현이 있음")
    approves = path_in_message or any(w in content for w in APPROVE_WORDS) or bool(APPROVE_LATIN_RE.search(lowered))
    if not approves:
        raise ApprovalError("승인 표현(예: 'DEV-0001 승인')이 없음")
    if is_origin_message and not path_in_message:
        # The original instruction counts as approval only if it named the path itself.
        raise ApprovalError("개발 지시 메시지에는 승인할 경로가 적혀 있지 않음")

    return {
        "message_id": str(message.get("id")),
        "channel_id": str(message.get("channel_id")),
        "author_id": str(author),
        "timestamp": ts,
        "path_in_message": path_in_message,
        "content_excerpt": content[:200],
    }


CLEANUP_WORDS = ("정리", "닫아", "닫기", "닫자", "닫어", "닫을", "종료", "끝내", "close", "cleanup", "clean up")
CLEANUP_NEGATIVE = STRONG_NEGATIVE + ("하지 말", "말고", "아직")


def verify_cleanup(
    message: dict,
    *,
    professor_id: str,
    task: dict,
    tasks_in_channel: int,
    now: float,
    ttl_hours: float,
    not_before: float | None = None,
) -> dict:
    """R3 session cleanup (F8.2): the professor's own, unedited request in the origin
    channel, written after the task started, naming this task (or the only one there)."""
    data = task["data"]
    author = (message.get("author") or {}).get("id")
    if not professor_id:
        raise ApprovalError("교수님 Discord ID가 중계 설정에 없음")
    if str(author) != str(professor_id):
        raise ApprovalError("정리 요청 메시지 작성자가 교수님이 아님")
    if str(message.get("channel_id")) != str(data["origin"]["channel_id"]):
        raise ApprovalError("정리 요청 메시지가 작업을 시작한 채널에 있지 않음")
    if message.get("edited_timestamp"):
        raise ApprovalError("정리 요청 메시지가 수정된 적이 있음")
    ts = _parse_ts(message.get("timestamp"))
    if ts is None:
        raise ApprovalError("정리 요청 메시지 시각을 알 수 없음")
    if now - ts > ttl_hours * 3600:
        raise ApprovalError(f"정리 요청 유효 시간({ttl_hours:g}시간)이 지남")
    started = data.get("started_at") or data.get("start_requested_at")
    if started and ts + 5 < started:
        raise ApprovalError("정리 요청 메시지가 작업 시작보다 앞섬")
    if not_before and ts + 2 < not_before:
        raise ApprovalError("확인 항목을 알린 뒤에 쓴 정리 요청이 아님")
    content = message.get("content") or ""
    ids = set(_TASK_ID_IN_TEXT_RE.findall(content))
    if ids and task["task_id"] not in ids:
        raise ApprovalError("정리 요청 메시지의 작업 번호가 다름")
    if len(ids) > 1:
        raise ApprovalError("정리 요청 메시지에 작업 번호가 여러 개 있음")
    if not ids and tasks_in_channel != 1:
        raise ApprovalError("이 채널에 작업이 여럿인데 작업 번호가 없음")
    if any(w in content for w in CLEANUP_NEGATIVE):
        raise ApprovalError("정리 요청 메시지에 거부·보류 표현이 있음")
    if not any(w in content.lower() for w in CLEANUP_WORDS):
        raise ApprovalError("정리 요청 표현(예: 'DEV-0001 세션 정리해')이 없음")
    return {
        "message_id": str(message.get("id")),
        "channel_id": str(message.get("channel_id")),
        "author_id": str(author),
        "timestamp": ts,
        "content_excerpt": content[:200],
    }
