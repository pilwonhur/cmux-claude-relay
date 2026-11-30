"""Request handling and task state.

P1: propose, cancel, start, status, list, ping.
P2: instruct, answer, takeover, release, stop, cleanup, plus the hook-driven
question / final-result / permission / needs-check events (§9) that
notify.Notifier delivers to Chris.

Rules map to PRD v0.5: §5.3 risk tiers, §5.6.4 channel rules, §5.7 posting
scope, §8 request contract, F1–F8, §9 state models, §10 recovery.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import time
import uuid
from pathlib import Path

from . import __version__, approval, evidence, pathcheck, screen, taskfiles
from .config import (ACTIVE_STATES, CLAIM_STATES, LIMIT_STATES, MODE_LABELS, OBSERVED_STATES, OWNERSHIP_VIA_LABELS,
                     SNOWFLAKE_RE, STATE_LABELS, TASK_ID_RE, Config)
from .ledger import AuditLog, Ledger
from .notify import DELIVER_KINDS
from .peer import process_cwd
from .sessions import LocalTmux, SessionError, claude_processes, process_alive_with

DISCORD_EPOCH_MS = 1420070400000

# type -> (tier, origins allowed). SAFE = stop-direction requests (§5.3).
REQUEST_TYPES = {
    "ping": ("R0", {"local", "discord"}),
    "status": ("R0", {"local", "discord"}),
    "list": ("R0", {"local", "discord"}),
    "propose": ("R1", {"discord"}),
    "cancel": ("R1", {"discord"}),
    "start": ("R3", {"discord"}),
    "instruct": ("R2", {"discord"}),
    "answer": ("R2", {"discord"}),
    "release": ("R2", {"local", "discord"}),
    "takeover": ("SAFE", {"local", "discord"}),
    "stop": ("SAFE", {"local", "discord"}),
    "cleanup": ("R3", {"local", "discord"}),
    "verify": ("R0", {"local"}),  # P3: binding check for SSH reattach (T6), local only
}
TRANSIENT_ERRORS = {"INTERNAL", "RELAY_RECOVERING"}
QUESTION_ID_RE = re.compile(r"^(DEV-\d{4,})-Q\d+$")
QUESTION_STATE_LABELS = {"open": "열림", "answer_sent": "답변 전송", "resolved": "해결", "invalid": "무효"}
INPUT_MARK_RE = re.compile(r"^\s*\[중계 입력 (IN-\d+)")
_PASTE_TAG = re.compile(r'</?pasted_content(?:\s+id="[^"]*")?>')
# Prompts Claude Code itself submits (background task results), not a person typing.
SYSTEM_PROMPT_PREFIXES = ("<task-notification",)


class RelayError(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


def snowflake_ts(snowflake: str) -> float:
    return ((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000.0


def _within(path: str | None, root: str) -> bool:
    """path is root or inside it (component-wise: workspace-other is not inside workspace)."""
    if not path:
        return False
    p, r = os.path.realpath(path), os.path.realpath(os.path.expanduser(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def norm_hash(text: str) -> str:
    """Hash of a prompt as Claude Code reports it: long pastes come back wrapped in
    <pasted_content> tags and whitespace may differ (measured 2026-11-30)."""
    flat = re.sub(r"\s+", " ", _PASTE_TAG.sub(" ", text or "")).strip()
    return hashlib.sha256(flat.encode("utf-8")).hexdigest()


def _copy(data: dict) -> dict:
    return json.loads(json.dumps(data, ensure_ascii=False))


def _one_line(s, limit: int) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:limit]


class Relay:
    def __init__(self, cfg: Config, ledger: Ledger, audit: AuditLog, sessions: LocalTmux,
                 fetch_message=None, clock=time.time, sleep=time.sleep, boot_time=None):
        self.cfg = cfg
        self.ledger = ledger
        self.audit = audit
        self.sessions = sessions
        self.fetch_message = fetch_message or (
            lambda ch, mid: approval.fetch_message(cfg["openclaw_bin"], cfg["openclaw_account"], ch, mid)
        )
        self.clock = clock
        self.sleep = sleep
        self.boot_time = boot_time or _boot_time
        self.recovering = False
        self.rebooted = False  # set during recover() when the Mac rebooted since the last run (T13)

    # ------------------------------------------------------------------ entry
    def handle(self, req: dict, caller: dict) -> dict:
        try:
            rid, rtype, origin = self._validate_envelope(req, caller)
        except RelayError as e:
            rid0 = req.get("request_id") if isinstance(req, dict) else None
            if e.code == "UNAUTHORIZED":
                self.audit.write("auth_rejected", reason="envelope", message=e.message, request_id=rid0,
                                 type=req.get("type") if isinstance(req, dict) else None, caller=caller)
            return self._envelope(rid0, error=e)

        with self.ledger.lock:
            prior = self.ledger.get_request(rid) if rtype != "ping" else None
            if prior is not None:
                if prior["type"] != rtype:
                    return self._envelope(rid, error=RelayError("REQUEST_ID_REUSED", "같은 요청 ID가 다른 요청에 이미 쓰였습니다."))
                resp = dict(prior["response"])
                resp["replayed"] = True
                return resp
            if self.recovering and REQUEST_TYPES[rtype][0] in ("R2", "R3"):
                return self._envelope(rid, error=RelayError("RELAY_RECOVERING", "중계가 재시작 후 대조 중입니다."))
            self.audit.write("request", request_id=rid, type=rtype, origin=origin, caller=caller,
                             body=_redact_body(req.get("body")))
            try:
                result = getattr(self, f"_do_{rtype}")(req, origin)
                resp = self._envelope(rid, result=result)
            except RelayError as e:
                resp = self._envelope(rid, error=e)
            except Exception as e:  # pragma: no cover - defensive
                self.audit.write("internal_error", request_id=rid, error=repr(e))
                resp = self._envelope(rid, error=RelayError("INTERNAL", f"중계 내부 오류: {type(e).__name__}"))
            self._store(rid, rtype, resp)

        # start: wait for Claude's SessionStart outside the lock (§6 step 3).
        if rtype == "start" and resp["ok"] and resp["result"].get("state") == "starting":
            task_id = resp["result"]["task_id"]
            self._wait_started(task_id)
            with self.ledger.lock:
                resp = self._envelope(rid, result=self._status(self.ledger.get_task(task_id)))
                self._store(rid, rtype, resp)
        return resp

    def _store(self, rid, rtype, resp):
        if rtype == "ping":
            return
        if resp.get("error") and resp["error"]["code"] in TRANSIENT_ERRORS:
            return
        task_id = (resp.get("result") or {}).get("task_id")
        self.ledger.save_request(rid, rtype, task_id, resp)
        self.audit.write("response", request_id=rid, type=rtype, ok=resp["ok"],
                         error=(resp.get("error") or {}).get("code"), task_id=task_id)

    def _envelope(self, rid, result=None, error: RelayError | None = None) -> dict:
        if error is not None:
            return {"ok": False, "request_id": rid, "result": None, "replayed": False,
                    "error": {"code": error.code, "message": error.message, **error.extra}}
        return {"ok": True, "request_id": rid, "result": result, "replayed": False, "error": None}

    def _validate_envelope(self, req, caller):
        if not isinstance(req, dict):
            raise RelayError("BAD_REQUEST", "요청이 JSON 객체가 아닙니다.")
        rtype = req.get("type")
        if rtype not in REQUEST_TYPES:
            raise RelayError("BAD_REQUEST", f"알 수 없는 요청 종류: {rtype!r}")
        rid = req.get("request_id")
        if rtype != "ping" and (not isinstance(rid, str) or not (1 <= len(rid) <= 200)):
            raise RelayError("BAD_REQUEST", "request_id가 필요합니다.")
        origin = req.get("origin") or {"kind": "local"}
        if not isinstance(origin, dict):
            raise RelayError("BAD_REQUEST", "origin이 올바르지 않습니다.")
        kind = origin.get("kind", "discord" if origin.get("channel_id") else "local")
        origin = {**origin, "kind": kind}
        tier, allowed = REQUEST_TYPES[rtype]
        if kind == "local" and caller.get("via_gateway"):
            raise RelayError("UNAUTHORIZED", "OpenClaw을 거친 요청은 Discord 원 채널 정보(origin)를 담아야 합니다.")
        if kind not in allowed:
            raise RelayError("UNAUTHORIZED", f"'{rtype}' 요청은 Discord에서 온 요청만 받습니다.")
        if kind == "discord":
            if not SNOWFLAKE_RE.match(str(origin.get("channel_id", ""))):
                raise RelayError("BAD_REQUEST", "origin.channel_id 형식이 올바르지 않습니다.")
            # A PRD-based auto answer runs inside a relay event turn, so it has no Discord
            # message; it is bound to the question event instead (checked in _do_answer).
            event_bound = rtype == "answer" and origin.get("event_id") is not None and not origin.get("message_id")
            if not event_bound and not SNOWFLAKE_RE.match(str(origin.get("message_id", ""))):
                raise RelayError("BAD_REQUEST", "origin.message_id 형식이 올바르지 않습니다.")
            if self.cfg["require_gateway_ancestor"] and not caller.get("via_gateway"):
                raise RelayError("UNAUTHORIZED", "Discord 요청은 OpenClaw 게이트웨이를 통해서만 받습니다.")
            if self.cfg.get("require_chris_workspace") and not _within(caller.get("cwd"), self.cfg["chris_workspace"]):
                raise RelayError("UNAUTHORIZED", "Chris 작업 폴더에서 온 호출이 아닙니다(다른 비서의 호출이거나 작업 위치를 바꾼 호출). "
                                 "작업 위치를 바꾸지 말고 relayctl을 실행하세요.", caller_cwd=caller.get("cwd"))
        return rid, rtype, origin

    # ---------------------------------------------------------------- ping
    def _do_ping(self, req, origin):
        return {"relay": "cmux-claude-relay", "version": __version__, "pid": os.getpid(),
                "recovering": self.recovering}

    # ------------------------------------------------------------- propose
    def _do_propose(self, req, origin):
        body = req.get("body") or {}
        if body.get("continue_from"):
            return self._propose_continue(body, origin)
        project = _req_str(body, "project", 200)
        prd_path = _req_str(body, "prd_path", 4096)
        mode = body.get("mode", "interactive")
        if mode not in ("interactive", "noninteractive"):
            raise RelayError("BAD_REQUEST", "mode는 interactive 또는 noninteractive 입니다.")
        recommended = _req_str(body, "recommended_path", 4096)
        reason = str(body.get("reason") or "")[:2000]
        create_dir = bool(body.get("create_dir", False))
        return self._insert_proposal(origin, project=project, prd_path=prd_path, mode=mode,
                                     recommended=recommended, reason=reason, create_dir=create_dir)

    def _propose_continue(self, body, origin):
        """F6.6: reopen a finished non-interactive task's Claude session interactively.
        A new task (new approval, R3 start) in the same folder with `claude --resume`."""
        src = self._task_for({"task_id": body.get("continue_from")}, origin)
        sd = src["data"]
        if sd.get("mode") != "noninteractive":
            raise RelayError("BAD_STATE", "비대화형 작업만 대화형으로 이어 열 수 있습니다.")
        if src["state"] not in ("done", "failed", "needs_check", "closed") or \
                "exit_code" not in taskfiles.read_launcher_state(self.cfg, src["task_id"]):
            raise RelayError("BAD_STATE", "비대화형 실행이 아직 끝나지 않았습니다.", state=src["state"])
        if sd.get("continued_by"):
            other = self.ledger.get_task(sd["continued_by"])
            if other and other["state"] not in ("cancelled",):
                raise RelayError("BAD_STATE", f"이미 {sd['continued_by']}로 이어 열었습니다.", task_id=sd["continued_by"])
        reason = str(body.get("reason") or f"{src['task_id']}의 비대화형 실행을 같은 Claude 세션으로 이어 엶")[:2000]
        out = self._insert_proposal(origin, project=sd["project"], prd_path=sd["prd_path"], mode="interactive",
                                    recommended=sd.get("final_realpath") or sd["recommended_path"], reason=reason,
                                    create_dir=False, continue_from=src["task_id"],
                                    resume_session_id=sd.get("claude_session_id"))
        self.ledger.update_task(src["task_id"], continued_by=out["task_id"])
        return out

    def _insert_proposal(self, origin, *, project, prd_path, mode, recommended, reason, create_dir,
                         continue_from=None, resume_session_id=None):

        prd = pathcheck.check_prd(prd_path, self.cfg["prd_max_bytes"])
        if not prd["ok"]:
            raise RelayError("PRD_INVALID", "PRD 파일을 확인할 수 없습니다.", problems=prd["problems"])
        wd = pathcheck.check_workdir(recommended, self.cfg.state_dir, create_dir=create_dir)
        task_id, seq = self.ledger.next_task_id()
        data = {
            "project": project,
            "prd_path": prd_path,
            "prd_realpath": prd["realpath"],
            "prd_sha256": prd["sha256"],
            "mode": mode,
            "recommended_path": recommended,
            "reason": reason,
            "create_dir": create_dir,
            "origin": origin,
            "origin_message_ts": snowflake_ts(origin["message_id"]),
            "path_check": wd,
            "ownership": "relay",
            "wait_reason": None,
            "proposed_at": self.clock(),
        }
        if continue_from:
            data.update(continue_from=continue_from, resume_session_id=resume_session_id)
        self.ledger.insert_task(task_id, seq, "proposed", data)
        task = self.ledger.get_task(task_id)
        return {**self._status(task), "conflicts": self._conflicts(task, wd)}

    # -------------------------------------------------------------- cancel
    def _do_cancel(self, req, origin):
        task = self._task_for(req, origin)
        if task["state"] not in ("proposed", "queued"):
            raise RelayError("BAD_STATE", "승인 대기나 대기열에 있는 작업만 취소할 수 있습니다.", state=task["state"])
        task = self.ledger.update_task(task["task_id"], state="cancelled", cancelled_at=self.clock())
        src = task["data"].get("continue_from")
        if src:
            self.ledger.update_task(src, continued_by=None)
        return self._status(task)

    # --------------------------------------------------------------- start
    def _do_start(self, req, origin):
        body = req.get("body") or {}
        task = self._task_for(req, origin)
        d = task["data"]
        tid = task["task_id"]
        if task["state"] == "cancelled":
            raise RelayError("BAD_STATE", "취소된 작업입니다.")
        if task["state"] != "proposed":
            raise RelayError("ALREADY_STARTED", "이미 시작된 작업입니다.", status=self._status(self._reconcile(task)))

        final_path = body.get("final_path") or d["recommended_path"]
        if not isinstance(final_path, str):
            raise RelayError("BAD_REQUEST", "final_path가 올바르지 않습니다.")
        wd = pathcheck.check_workdir(final_path, self.cfg.state_dir, create_dir=d["create_dir"])
        if not wd["ok"]:
            raise RelayError("PATH_INVALID", "최종 경로를 쓸 수 없습니다.", problems=wd["problems"], path=final_path)
        path_changed = os.path.normpath(final_path) != os.path.normpath(d["recommended_path"])
        if not path_changed and wd["realpath"] != d["path_check"].get("realpath"):
            raise RelayError("APPROVAL_STALE", "제안 뒤 추천 폴더의 실제 경로가 바뀌었습니다.",
                             before=d["path_check"].get("realpath"), now=wd["realpath"])

        prd = pathcheck.check_prd(d["prd_path"], self.cfg["prd_max_bytes"])
        if not prd["ok"] or prd["sha256"] != d["prd_sha256"]:
            raise RelayError("APPROVAL_STALE", "제안 뒤 PRD가 바뀌었습니다. 바뀐 PRD로 다시 제안해야 합니다.",
                             before=d["prd_sha256"][:8], now=(prd.get("sha256") or "")[:8] or None,
                             problems=prd["problems"])

        appr = body.get("approval") or {}
        if not (appr.get("channel_id") and appr.get("message_id")):
            raise RelayError("NOT_APPROVED", "승인 메시지(channel_id, message_id)가 필요합니다.")
        used_by = [t["task_id"] for t in self.ledger.list_tasks()
                   if (t["data"].get("approval") or {}).get("message_id") == str(appr["message_id"])]
        if used_by:
            raise RelayError("NOT_APPROVED", f"이 승인 메시지는 이미 {used_by[0]}에 쓰였습니다.")
        try:
            msg = self.fetch_message(str(appr["channel_id"]), str(appr["message_id"]))
            pending = sum(1 for t in self.ledger.list_tasks({"proposed"})
                          if t["data"]["origin"]["channel_id"] == d["origin"]["channel_id"])
            summary = approval.verify_approval(
                msg, professor_id=self.cfg["professor_discord_id"], task=task,
                final_forms=approval.path_forms(final_path, wd["realpath"]), path_changed=path_changed,
                pending_in_channel=pending, now=self.clock(), ttl_hours=self.cfg["approval_ttl_hours"],
            )
        except approval.ApprovalError as e:
            code = "APPROVAL_STALE" if "유효 시간" in e.reason else "NOT_APPROVED"
            raise RelayError(code, e.reason) from e

        conflicts = self._conflicts(task, wd)
        if conflicts:
            raise RelayError("REPO_CONFLICT", "같은 저장소에서 진행 중인 작업이 있습니다. 별도 작업 사본을 고려하세요.",
                             conflicts=conflicts)
        active = [t for t in self.ledger.list_tasks(LIMIT_STATES)]
        if len(active) >= self.cfg["max_active_tasks"] or self.ledger.list_tasks({"queued"}):
            # F3.4 (P3): approved work waits its turn instead of being refused.
            task = self.ledger.update_task(tid, state="queued", final_path=final_path, final_realpath=wd["realpath"],
                                           path_check=wd, approval=summary, approved_at=self.clock(),
                                           queued_at=self.clock(), wait_reason="동시 작업 상한으로 대기열에서 기다림")
            self.audit.write("queued", task_id=tid, active=[t["task_id"] for t in active], approval=summary)
            return {**self._status(task), "active": [t["task_id"] for t in active], "limit": self.cfg["max_active_tasks"]}
        return self._launch(task, wd, final_path, summary)

    def _launch(self, task: dict, wd: dict, final_path: str, summary: dict) -> dict:
        """Create the task session (approval already verified). Used by start and the queue."""
        tid, d = task["task_id"], task["data"]
        name = self.cfg.session_name(tid)
        if self.sessions.exists(name):
            self.ledger.update_task(tid, state="needs_check", wait_reason="같은 이름의 tmux 세션이 이미 있음")
            raise RelayError("SESSION_EXISTS", f"tmux 세션 {name}이 이미 있습니다. 확인이 필요합니다.")

        if wd["will_create"]:
            os.mkdir(wd["realpath"])
            os.chmod(wd["realpath"], 0o755)  # normal project folder, not relay-private
            wd = pathcheck.check_workdir(wd["realpath"], self.cfg.state_dir)
        resume = bool(d.get("resume_session_id"))
        claude_session_id = d["resume_session_id"] if resume else str(uuid.uuid4())
        try:
            files = taskfiles.prepare(self.cfg, tid, prd_path=d["prd_realpath"], prd_sha256=d["prd_sha256"],
                                      cwd=wd["realpath"], claude_session_id=claude_session_id, mode=d["mode"],
                                      resume=resume)
        except (taskfiles.PRDChanged, OSError) as e:
            raise RelayError("APPROVAL_STALE", f"시작 직전 PRD를 확인하지 못했습니다: {e}") from e
        # Write-ahead (F9.2): record intent before creating anything.
        self.audit.write("start_intent", task_id=tid, session=name, cwd=wd["realpath"],
                         claude_session_id=claude_session_id, approval=summary)
        now = self.clock()
        initial = {"input_id": "IN-0", "kind": "initial", "qid": None, "sent_at": now, "confirmed_at": None,
                   "norm": norm_hash(Path(files["prompt"]).read_text(encoding="utf-8"))}
        # A resumed session starts idle: no prompt until the professor's next instruction.
        inputs = [] if resume else [initial]
        self.ledger.update_task(
            tid, state="starting", final_path=final_path, final_realpath=wd["realpath"], path_check=wd,
            approval=summary, approved_at=now, claude_session_id=claude_session_id,
            session_name=name, git_base=wd.get("git"), spool=files["spool"], spool_offset=0,
            start_requested_at=now,
            # P2 state (§9): input ownership, questions, rounds (one final result per round).
            ownership="relay", turn_active=False, perm_wait=False, questions={}, q_seq=0,
            inputs=inputs, in_seq=0, round=1, round_started_at=now, auto_streak=0, auto_answers=[],
            wait_reason="다음 지시 대기" if resume else None,
        )
        try:
            info = self.sessions.start(name, wd["realpath"], taskfiles.launcher_argv(self.cfg, tid))
        except SessionError as e:
            self.ledger.update_task(tid, state="failed", wait_reason=f"세션 생성 실패: {e}")
            self.audit.write("start_failed", task_id=tid, error=str(e))
            raise RelayError("SESSION_START_FAILED", f"작업 세션을 만들지 못했습니다: {e}") from e
        task = self.ledger.update_task(tid, local_tmux_id=info.get("local_tmux_id"), started_at=self.clock())
        self.audit.write("session_started", task_id=tid, session=name, local_tmux_id=info.get("local_tmux_id"))
        return self._status(task)

    def _wait_started(self, task_id: str) -> None:
        deadline = self.clock() + self.cfg["start_confirm_timeout_s"]
        while self.clock() < deadline:
            with self.ledger.lock:
                task = self._reconcile(self.ledger.get_task(task_id))
            if task["state"] != "starting":
                return
            self.sleep(0.5)
        with self.ledger.lock:
            task = self.ledger.get_task(task_id)
            if task["state"] == "starting":
                self.ledger.update_task(task_id, state="needs_check",
                                        wait_reason="제한 시간 안에 Claude 세션 시작을 확인하지 못함")
                self.audit.write("start_unconfirmed", task_id=task_id)

    # -------------------------------------------------------------- status
    def _channel_tasks(self, channel_id: str | None) -> list[dict]:
        """Tasks a numberless request in this channel can mean (F4.2): open proposals,
        active work, and finished rounds whose session is still open."""
        out = []
        for t in self.ledger.list_tasks(OBSERVED_STATES | {"proposed", "queued"}):
            if t["state"] in ("done", "failed") and t["data"].get("session_gone"):
                continue
            if channel_id is None or t["data"]["origin"]["channel_id"] == channel_id:
                out.append(t)
        return out

    def _do_status(self, req, origin):
        if req.get("task_id"):
            task = self._task_for(req, origin)
            return self._status(self._reconcile(task))
        tasks = self._channel_tasks(origin["channel_id"] if origin["kind"] == "discord" else None)
        if len(tasks) == 1:
            return self._status(self._reconcile(tasks[0]))
        if not tasks:
            return {"no_task_in_channel": True, "tasks": self._list_items()}
        raise RelayError("AMBIGUOUS_TASK", "이 채널에서 진행 중인 작업이 여럿입니다. 작업 번호를 붙여 주세요.",
                         candidates=[{"task_id": t["task_id"], "project": t["data"]["project"],
                                      "state_label": STATE_LABELS[t["state"]]} for t in tasks])

    def _do_list(self, req, origin):
        return {"tasks": self._list_items()}

    def _list_items(self):
        items = []
        for t in self.ledger.list_tasks():
            if t["state"] == "cancelled":
                continue
            if t["state"] in OBSERVED_STATES:
                t = self._reconcile(t)
            d = t["data"]
            items.append({
                "task_id": t["task_id"], "state": t["state"], "state_label": STATE_LABELS[t["state"]],
                "project": d["project"], "mode_label": MODE_LABELS.get(d["mode"], d["mode"]),
                "origin_channel_id": d["origin"]["channel_id"],
                "tmux_session": d.get("session_name"), "ownership": d.get("ownership", "relay"),
                "open_question": self._open_q(d), "session_closed": t["state"] == "closed" or bool(d.get("session_gone")),
            })
        return items

    # ------------------------------------------------------------- helpers
    def _task_for(self, req, origin, any_channel: bool = False) -> dict:
        tid = req.get("task_id")
        if not isinstance(tid, str) or not TASK_ID_RE.match(tid):
            raise RelayError("BAD_REQUEST", "task_id가 필요합니다 (예: DEV-0001).")
        task = self.ledger.get_task(tid)
        if task is None:
            raise RelayError("NOT_FOUND", f"{tid} 작업이 없습니다.")
        if (not any_channel and origin["kind"] == "discord"
                and task["data"]["origin"]["channel_id"] != origin["channel_id"]):
            raise RelayError("WRONG_CHANNEL", f"{tid}은 다른 채널에서 진행 중입니다.",
                             origin_channel_id=task["data"]["origin"]["channel_id"])
        return task

    @staticmethod
    def _open_q(d: dict) -> str | None:
        for qid, q in (d.get("questions") or {}).items():
            if q.get("state") in ("open", "answer_sent"):
                return qid
        return None

    def _status(self, task: dict) -> dict:
        d = task["data"]
        name = d.get("session_name")
        started = d.get("started_at")
        closed = task["state"] == "closed" or bool(d.get("session_gone"))
        out = {
            "task_id": task["task_id"],
            "state": task["state"],
            "state_label": STATE_LABELS[task["state"]],
            "project": d["project"],
            "mode": d["mode"],
            "mode_label": MODE_LABELS.get(d["mode"], d["mode"]),
            "ownership": d.get("ownership", "relay"),
            "ownership_label": "교수님(직접 조작)" if d.get("ownership") == "human" else "중계",
            "ownership_changed_at": d.get("ownership_changed_at"),
            "ownership_change_how": (d.get("ownership_note") or OWNERSHIP_VIA_LABELS.get(d.get("ownership_via"), d.get("ownership_via")))
            if d.get("ownership_changed_at") else None,
            "wait_reason": d.get("wait_reason"),
            "open_question": self._open_q(d),
            "claude_working": bool(d.get("turn_active")),
            "permission_wait": bool(d.get("perm_wait")),
            "round": d.get("round"),
            "last_result": d.get("last_result"),
            "prd_sha8": d["prd_sha256"][:8],
            "path": d.get("final_realpath") or d["path_check"].get("realpath") or d["recommended_path"],
            "origin_channel_id": d["origin"]["channel_id"],
            "elapsed_s": round(self.clock() - started) if started else None,
            "last_activity_at": d.get("last_activity_at"),
            "tmux_session": name,
            "session_closed": closed,
            "attach": self.sessions.attach_commands(name) if name and not closed else None,
        }
        if d.get("continue_from"):
            out["continue_from"] = d["continue_from"]
        if d.get("continued_by"):
            out["continued_by"] = d["continued_by"]
        if task["state"] == "queued":
            queue = sorted(self.ledger.list_tasks({"queued"}), key=lambda t: t["data"].get("queued_at") or 0)
            out["queue_position"] = [t["task_id"] for t in queue].index(task["task_id"]) + 1
            out["planned_tmux_session"] = self.cfg.session_name(task["task_id"])
        if task["state"] == "proposed":
            pc = d["path_check"]
            out["path_check"] = {
                "ok": pc["ok"], "problems": pc["problems"], "realpath": pc.get("realpath"),
                "will_create": pc.get("will_create"),
                "git": {k: pc["git"][k] for k in ("toplevel", "branch", "uncommitted_changes")} if pc.get("git") else None,
            }
            out["planned_tmux_session"] = self.cfg.session_name(task["task_id"])
        return out

    def _conflicts(self, task, wd) -> list[str]:
        key = pathcheck.repo_key(wd)
        if not key:
            return []
        out = []
        for t in self.ledger.list_tasks(CLAIM_STATES):
            if t["task_id"] in (task["task_id"], task["data"].get("continue_from")):
                continue
            if pathcheck.repo_key(t["data"].get("path_check") or {}) == key:
                out.append(t["task_id"])
        return out

    # ============================================================ P2 inputs
    def _check_binding(self, task: dict) -> dict:
        """F2.4: session, pane, live Claude with the bound session id, approved cwd."""
        d, tid = task["data"], task["task_id"]
        name = d.get("session_name")
        if task["state"] == "closed" or not name:
            raise RelayError("BAD_STATE", "세션이 열려 있지 않은 작업입니다.", state=task["state"])
        if not self.sessions.exists(name):
            raise RelayError("TARGET_MISMATCH", f"작업 세션 {name}이 없습니다.")
        pane = self.sessions.pane(name)
        if not pane or pane["dead"]:
            raise RelayError("TARGET_MISMATCH", "작업 pane을 찾을 수 없습니다.")
        if d.get("pane_id") and pane["pane_id"] != d["pane_id"]:
            raise RelayError("TARGET_MISMATCH", "작업 pane이 시작 때와 다릅니다.")
        ls = taskfiles.read_launcher_state(self.cfg, tid)
        if "exit_code" in ls:
            raise RelayError("TARGET_MISMATCH", f"Claude Code가 종료됐습니다 (exit {ls['exit_code']}). 창은 입력을 받지 않습니다.")
        pid = ls.get("claude_pid")
        if not pid or not process_alive_with(pid, d.get("claude_session_id") or "\0"):
            raise RelayError("TARGET_MISMATCH", "Claude Code 프로세스(지정한 세션 ID)를 확인할 수 없습니다.")
        cwd = process_cwd(pid)
        if cwd and d.get("final_realpath") and os.path.realpath(cwd) != d["final_realpath"]:
            raise RelayError("TARGET_MISMATCH", "Claude Code의 작업 경로가 승인된 경로와 다릅니다.")
        return pane

    def _screen(self, pane: dict) -> dict:
        try:
            return screen.parse(self.sessions.capture(pane["pane_id"]))
        except SessionError as e:
            raise RelayError("TARGET_MISMATCH", f"작업 화면을 읽지 못했습니다: {e}") from e

    def _verify_source(self, origin: dict, task: dict) -> dict:
        """R2: record where the content came from; re-read the professor's message (author check)."""
        if origin["kind"] != "discord":
            return {"kind": "local"}
        mid = str(origin.get("message_id"))
        if not self.cfg.get("verify_r2_source"):
            return {"kind": "professor_message", "message_id": mid, "verified": False}
        try:
            msg = self.fetch_message(origin["channel_id"], mid)
        except Exception as e:
            reason = getattr(e, "reason", None) or type(e).__name__
            raise RelayError("NOT_APPROVED", f"원문 메시지를 확인하지 못했습니다: {reason}") from e
        if str((msg.get("author") or {}).get("id")) != str(self.cfg["professor_discord_id"]):
            raise RelayError("NOT_APPROVED", "지시·답변의 원문 메시지 작성자가 교수님이 아닙니다.")
        if str(msg.get("channel_id")) != str(task["data"]["origin"]["channel_id"]):
            raise RelayError("NOT_APPROVED", "원문 메시지가 작업을 시작한 채널에 있지 않습니다.")
        return {"kind": "professor_message", "message_id": mid, "verified": True}

    @staticmethod
    def _input_header(iid: str, kind: str, tid: str, qid: str | None, source: dict) -> str:
        # Typed first, so a pasted body can never start a slash command or '!' shell mode.
        if kind == "answer" and source.get("kind") == "prd":
            return f"[중계 입력 {iid} · {qid} 답변 · 출처: PRD {_one_line(source.get('prd_ref'), 80)} (Chris가 PRD 근거로 답함)] "
        if kind == "answer":
            return f"[중계 입력 {iid} · {qid} 답변 · 출처: 교수님 Discord 메시지] 질문에 대한 교수님의 답입니다: "
        return f"[중계 입력 {iid} · {tid} 후속 지시 · 출처: 교수님 Discord 메시지] 다음은 교수님의 지시입니다: "

    def _send_input(self, task: dict, kind: str, text: str, *, qid: str | None = None,
                    source: dict) -> tuple[dict, str, bool]:
        tid, d = task["task_id"], task["data"]
        pane = self._check_binding(task)
        if d.get("turn_active"):
            raise RelayError("BAD_STATE", "Claude가 아직 작업 중입니다. 결과가 오면 보내거나, 바로 바꾸려면 중지한 뒤 다시 보내세요.")
        scr = self._screen(pane)
        if scr["busy"]:
            raise RelayError("BAD_STATE", "Claude가 아직 작업 중입니다(화면 기준). 결과가 오면 보내거나, 중지한 뒤 다시 보내세요.")
        if not scr["box"] or scr["draft"]:
            note = "입력창에 보내지 않은 글(초안)이 있음" if scr["draft"] else "입력창 대신 다른 화면(대화상자 등)이 떠 있음"
            _, inv = self._take_over_now(task, via="implicit_refusal", note=note)
            raise RelayError("INPUT_REFUSED", f"{note}. 교수님이 작업 세션을 쓰고 계신 것으로 보고 입력하지 않았으며 "
                             "직접 조작으로 전환했습니다(F2.6).", ownership="human", invalidated_questions=inv)
        n = (d.get("in_seq") or 0) + 1
        iid = f"IN-{n}"
        header = self._input_header(iid, kind, tid, qid, source)
        full = header + text
        rec = {"input_id": iid, "kind": kind, "qid": qid, "norm": norm_hash(full), "sent_at": self.clock(),
               "confirmed_at": None}
        # Write-ahead (F9.2): the record exists before any key reaches the pane.
        self.audit.write("input_intent", task_id=tid, input_id=iid, input_kind=kind, question_id=qid, source=source,
                         pane=pane["pane_id"], header=header, text=text[:4000],
                         sha256=hashlib.sha256(full.encode("utf-8")).hexdigest())
        self.ledger.update_task(tid, in_seq=n, inputs=(d.get("inputs") or [])[-19:] + [rec])
        try:
            self.sessions.type_text(pane["pane_id"], header)
            self.sleep(0.2)
            self.sessions.paste(pane["pane_id"], text)
            self.sleep(0.8)
            self.sessions.send_key(pane["pane_id"], "Enter")
        except SessionError as e:
            self.audit.write("input_failed", task_id=tid, input_id=iid, error=str(e))
            raise RelayError("TARGET_MISMATCH", f"입력하지 못했습니다: {e}") from e
        self.audit.write("input_sent", task_id=tid, input_id=iid)
        deadline = self.clock() + self.cfg["input_confirm_timeout_s"]
        while True:
            task = self._reconcile(self.ledger.get_task(tid))
            if any(i["input_id"] == iid and i.get("confirmed_at") for i in task["data"].get("inputs") or []):
                return task, iid, True
            if self.clock() >= deadline:
                return task, iid, False
            self.sleep(0.5)

    def _req_text(self, body: dict) -> str:
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RelayError("BAD_REQUEST", "body.text가 필요합니다.")
        if len(text) > self.cfg["input_max_chars"]:
            raise RelayError("BAD_REQUEST", f"body.text가 너무 깁니다 (최대 {self.cfg['input_max_chars']}자).")
        if "\x1b" in text or "\x00" in text:
            raise RelayError("BAD_REQUEST", "body.text에 제어 문자가 있습니다.")
        return text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")

    def _interactive_only(self, task: dict, what: str) -> None:
        if task["data"].get("mode") == "noninteractive":
            raise RelayError("NONINTERACTIVE", f"비대화형 작업에는 {what}할 수 없습니다. 끝난 뒤 이어서 하려면 "
                             f"'{task['task_id']} 대화형으로 이어 열기'(continue_from)로 새 작업을 시작하세요.",
                             task_id=task["task_id"])

    def _live_task(self, req, origin, any_channel=False) -> dict:
        task = self._task_for(req, origin, any_channel=any_channel)
        if task["state"] not in OBSERVED_STATES:
            raise RelayError("BAD_STATE", f"지금 상태({STATE_LABELS[task['state']]})에서는 할 수 없는 요청입니다.",
                             state=task["state"])
        return self._reconcile(task)

    # ------------------------------------------------------------ instruct
    def _do_instruct(self, req, origin):
        text = self._req_text(req.get("body") or {})
        task = self._live_task(req, origin)
        self._interactive_only(task, "후속 지시를 ")
        tid, d = task["task_id"], task["data"]
        if d.get("ownership") == "human":
            raise RelayError("OWNERSHIP_HUMAN", "교수님이 직접 조작 중이라 지시를 보내지 않았습니다. '다시 맡아'(release) 뒤에 보내세요.")
        oq = self._open_q(d)
        if oq:
            raise RelayError("BAD_STATE", f"열린 질문 {oq}이 있습니다. 질문 답변(answer)으로 보내세요.", question_id=oq)
        source = self._verify_source(origin, task)
        prev = {k: d.get(k) for k in ("round", "round_started_at", "auto_answers", "auto_streak")}
        self.ledger.update_task(tid, round=(d.get("round") or 1) + 1, round_started_at=self.clock(),
                                auto_answers=[], auto_streak=0)
        try:
            task, iid, confirmed = self._send_input(self.ledger.get_task(tid), "instruct", text, source=source)
        except RelayError:
            self.ledger.update_task(tid, **prev)
            raise
        state = "running" if task["state"] in ("done", "failed", "waiting", "needs_check") else task["state"]
        task = self.ledger.update_task(tid, state=state, wait_reason=None if state == "running" else task["data"].get("wait_reason"))
        self.audit.write("instruct_done", task_id=tid, input_id=iid, confirmed=confirmed)
        return {**self._status(task), "input_id": iid, "input_confirmed": confirmed}

    # -------------------------------------------------------------- answer
    def _do_answer(self, req, origin):
        body = req.get("body") or {}
        qid = body.get("question_id")
        if not isinstance(qid, str) or not QUESTION_ID_RE.match(qid):
            raise RelayError("BAD_REQUEST", "body.question_id가 필요합니다 (예: DEV-0001-Q1).")
        text = self._req_text(body)
        src = body.get("source") or {"kind": "professor"}
        if not isinstance(src, dict) or src.get("kind") not in ("professor", "prd"):
            raise RelayError("BAD_REQUEST", "body.source.kind는 professor 또는 prd입니다.")
        task = self._live_task(req, origin)
        self._interactive_only(task, "답변을 보낼 ")
        tid, d = task["task_id"], task["data"]
        if QUESTION_ID_RE.match(qid).group(1) != tid:
            raise RelayError("BAD_REQUEST", f"{qid}은 {tid}의 질문이 아닙니다.")
        q = (d.get("questions") or {}).get(qid)
        if q is None:
            raise RelayError("NOT_FOUND", f"{qid} 질문이 없습니다.")
        if q["state"] != "open":
            raise RelayError("QUESTION_STALE", f"{qid}은 이미 '{QUESTION_STATE_LABELS[q['state']]}' 상태라 답을 보내지 않았습니다.",
                             question_state=q["state"])
        if d.get("ownership") == "human":
            raise RelayError("OWNERSHIP_HUMAN", "교수님이 직접 조작 중이라 답을 보내지 않았습니다.")
        if src["kind"] == "prd":
            ev_id = origin.get("event_id")
            ev = self.ledger.get_event(int(ev_id)) if str(ev_id or "").isdigit() else None
            if not ev or ev["kind"] != "question" or ev["task_id"] != tid or ev["payload"].get("question_id") != qid:
                raise RelayError("UNAUTHORIZED", "PRD 근거 자동 답변은 그 질문의 중계 이벤트 안에서만 보낼 수 있습니다.")
            limit = self.cfg["max_auto_answers"]
            if not q.get("auto_answer_allowed") or (d.get("auto_streak") or 0) >= limit:
                raise RelayError("BAD_STATE", f"자동 답변이 연속 {limit}회에 이르렀습니다. 이 질문은 교수님께 물어야 합니다(F5.4).")
            prd_ref = _one_line(src.get("prd_ref"), 200)
            if not prd_ref:
                raise RelayError("BAD_REQUEST", "body.source.prd_ref(근거가 된 PRD 절과 문장)가 필요합니다.")
            source = {"kind": "prd", "prd_ref": prd_ref, "event_id": int(ev_id), "gist": _one_line(src.get("gist"), 300)}
        else:
            if not origin.get("message_id"):
                raise RelayError("BAD_REQUEST", "교수님 답변에는 그 교수님 메시지의 ID(origin.message_id)가 필요합니다.")
            source = self._verify_source(origin, task)
        task, iid, confirmed = self._send_input(task, "answer", text, qid=qid, source=source)
        w = _copy(task["data"])
        q = w["questions"][qid]
        if q["state"] == "open":
            q["state"] = "answer_sent"
        q["answer_input"] = iid
        q["answer_source"] = source["kind"]
        if source["kind"] == "prd":
            w["auto_streak"] = (w.get("auto_streak") or 0) + 1
            w["auto_answers"] = (w.get("auto_answers") or []) + [
                {"question_id": qid, "prd_ref": source["prd_ref"], "gist": source["gist"]}]
        else:
            w["auto_streak"] = 0
        state = "running" if task["state"] == "waiting" else task["state"]
        if state == "running":
            w["wait_reason"] = None
        task = self.ledger.update_task(tid, state=state, **w)
        self.audit.write("answer_done", task_id=tid, question_id=qid, input_id=iid, source=source["kind"],
                         confirmed=confirmed)
        return {**self._status(task), "input_id": iid, "input_confirmed": confirmed, "question_id": qid,
                "question_state": q["state"]}

    # --------------------------------------------------- takeover / release
    def _to_human(self, tid: str, w: dict, *, via: str, note: str | None = None) -> list[str]:
        w["ownership"] = "human"
        w["ownership_changed_at"] = self.clock()
        w["ownership_via"] = via
        w["ownership_note"] = note
        inv = self._invalidate_questions(w, note or "직접 조작 전환")
        self.audit.write("ownership_change", task_id=tid, to="human", via=via, note=note, invalidated=inv)
        return inv

    def _take_over_now(self, task: dict, *, via: str, note: str | None = None) -> tuple[dict, list[str]]:
        w = _copy(task["data"])
        inv = self._to_human(task["task_id"], w, via=via, note=note)
        if task["state"] == "waiting" and not w.get("perm_wait"):
            w["wait_reason"] = "교수님 직접 조작 중"
        return self.ledger.update_task(task["task_id"], **w), inv

    def _invalidate_questions(self, w: dict, reason: str) -> list[str]:
        inv = []
        for qid, q in (w.get("questions") or {}).items():
            if q.get("state") in ("open", "answer_sent"):
                q["state"] = "invalid"
                q["invalid_reason"] = reason
                inv.append(qid)
        return inv

    def _do_takeover(self, req, origin):
        task = self._live_task(req, origin)
        self._interactive_only(task, "직접 조작으로 전환")
        if task["data"].get("ownership") == "human":
            return {**self._status(task), "already": True, "invalidated_questions": []}
        task, inv = self._take_over_now(task, via=origin["kind"])
        return {**self._status(task), "already": False, "invalidated_questions": inv}

    def _do_release(self, req, origin):
        task = self._live_task(req, origin)
        self._interactive_only(task, "자동 조작으로 복귀")
        tid = task["task_id"]
        already = task["data"].get("ownership", "relay") == "relay"
        pane = self._check_binding(task)
        scr = self._screen(pane)
        w = _copy(task["data"])
        state = task["state"]
        current: dict = {"draft_present": bool(scr["draft"])}
        lt = w.get("last_turn") or {}
        q_of_lt = (w.get("questions") or {}).get(lt.get("question_id") or "", {})
        if w.get("perm_wait"):
            current["phase"] = "permission_wait"
        elif w.get("turn_active") or scr["busy"]:
            current["phase"] = "working"
        elif lt.get("kind") == "question" and lt.get("by") == "human" and not lt.get("explicit"):
            # Claude answered what the professor typed in the session; the professor saw it.
            lt["reported"] = True
            current.update(phase="idle", last_reply=(lt.get("question") or "")[-1500:])
            if state == "waiting":
                state = "running"
            if state == "running":
                w["wait_reason"] = "다음 지시 대기"
        elif lt.get("kind") == "question" and (not lt.get("reported") or q_of_lt.get("state") == "invalid"):
            qid = self._new_question(tid, w, lt)
            lt.update(reported=True, question_id=qid)
            state, w["wait_reason"] = "waiting", f"Claude 질문 {qid} 답변 대기"
            current.update(phase="question", question_id=qid, claude_message=lt.get("question"),
                           question_marked=lt.get("explicit"), auto_answer_allowed=w["questions"][qid]["auto_answer_allowed"])
        elif lt.get("kind") == "result" and not lt.get("reported"):
            lt["reported"] = True
            current.update(phase="result", **self._result_payload(w, lt))
            state = "failed" if lt["verdict"]["verdict"] == "failure" else "done"
        else:
            current["phase"] = "idle"
            if state == "waiting":
                state = "running"
            if state == "running":
                w["wait_reason"] = "다음 지시 대기"
        w["last_turn"] = lt or None
        if not already:
            w.update(ownership="relay", ownership_changed_at=self.clock(), ownership_via=origin["kind"], ownership_note=None)
            self.audit.write("ownership_change", task_id=tid, to="relay", via=origin["kind"], phase=current["phase"])
        task = self.ledger.update_task(tid, state=state, **w)
        return {**self._status(task), "already": already, "current": current}

    # ---------------------------------------------------------------- stop
    def _do_stop(self, req, origin):
        # Any channel (§5.6.4 exception); the result goes to the origin channel.
        task = self._live_task(req, origin, any_channel=True)
        tid, d = task["task_id"], task["data"]
        if d.get("mode") == "noninteractive":
            return self._stop_noninteractive(task, origin)
        pane = self._check_binding(task)
        scr = self._screen(pane)
        running = bool(d.get("turn_active") or d.get("perm_wait") or scr["busy"])
        w = _copy(d)
        state = task["state"]
        if not running:
            result = {"stopped": False, "was_running": False, "message": "진행 중인 Claude 턴이 없습니다."}
        else:
            self.audit.write("stop_intent", task_id=tid, origin=origin)
            try:
                self.sessions.send_key(pane["pane_id"], "Escape")
            except SessionError as e:
                raise RelayError("TARGET_MISMATCH", f"중지 키를 보내지 못했습니다: {e}") from e
            stopped = False
            deadline = self.clock() + self.cfg["stop_confirm_timeout_s"]
            while True:
                self.sleep(0.5)
                if not self._screen(pane)["busy"]:
                    stopped = True
                    break
                if self.clock() >= deadline:
                    break
            if stopped:
                w.update(turn_active=False, perm_wait=False, stopped_at=self.clock(), wait_reason="중지됨, 다음 지시 대기")
                if state in ("waiting", "needs_check"):
                    state = "running"
            self.audit.write("stop_result", task_id=tid, stopped=stopped)
            result = {"stopped": stopped, "was_running": True,
                      "message": "턴을 멈췄습니다. 세션과 대화는 남아 있습니다." if stopped else "중지 키를 보냈지만 멈춘 것을 확인하지 못했습니다."}
        task = self.ledger.update_task(tid, state=state, **w)
        other = origin["kind"] == "discord" and origin["channel_id"] != d["origin"]["channel_id"]
        if other:
            self._emit(task, "stopped", {**result, "requested_from_channel_id": origin["channel_id"]})
        return {**self._status(task), **result, "result_posted_to_origin": other}

    def _stop_noninteractive(self, task: dict, origin: dict) -> dict:
        tid, d = task["task_id"], task["data"]
        ls = taskfiles.read_launcher_state(self.cfg, tid)
        pid = ls.get("claude_pid")
        running = "exit_code" not in ls and bool(pid) and process_alive_with(pid, d.get("claude_session_id") or "\0")
        if not running:
            result = {"stopped": False, "was_running": False, "message": "실행 중인 비대화형 Claude가 없습니다."}
        else:
            self.audit.write("stop_intent", task_id=tid, origin=origin, mode="noninteractive", pid=pid)
            self.ledger.update_task(tid, stop_requested_at=self.clock())
            try:
                os.kill(pid, signal.SIGINT)
            except OSError as e:
                raise RelayError("TARGET_MISMATCH", f"중지 신호를 보내지 못했습니다: {e}") from e
            deadline = self.clock() + self.cfg["stop_confirm_timeout_s"]
            stopped = False
            while self.clock() < deadline:
                self.sleep(0.5)
                if "exit_code" in taskfiles.read_launcher_state(self.cfg, tid):
                    stopped = True
                    break
            self.audit.write("stop_result", task_id=tid, stopped=stopped)
            result = {"stopped": stopped, "was_running": True,
                      "message": "비대화형 실행을 멈췄습니다. 창은 남아 있습니다." if stopped
                      else "중지 신호를 보냈지만 종료를 확인하지 못했습니다."}
        task = self._reconcile(self.ledger.get_task(tid))
        other = origin["kind"] == "discord" and origin["channel_id"] != d["origin"]["channel_id"]
        if other:
            self._emit(task, "stopped", {**result, "requested_from_channel_id": origin["channel_id"]})
        return {**self._status(task), **result, "result_posted_to_origin": other}

    # ------------------------------------------------------------- cleanup
    def _do_cleanup(self, req, origin):
        body = req.get("body") or {}
        task = self._task_for(req, origin)
        tid = task["task_id"]
        if task["state"] in ("proposed", "queued", "cancelled"):
            raise RelayError("BAD_STATE", "시작 전 작업은 제안 취소(cancel)를 쓰세요.")
        if task["state"] == "closed":
            return {**self._status(task), "already": True}
        task = self._reconcile(task)
        d = task["data"]
        warnings = []
        if self._open_q(d):
            warnings.append(f"열린 질문 {self._open_q(d)}")
        if d.get("turn_active"):
            warnings.append("Claude가 작업 중")
        if d.get("perm_wait"):
            warnings.append("권한 요청 대기 중")
        gi = pathcheck.git_info(d["final_realpath"]) if d.get("final_realpath") and os.path.isdir(d["final_realpath"]) else None
        if gi and gi.get("uncommitted_changes"):
            warnings.append(f"커밋되지 않은 변경 {gi['uncommitted_changes']}건")
        summary = None
        if origin["kind"] == "discord":
            appr = body.get("approval") or {}
            if not (appr.get("channel_id") and appr.get("message_id")):
                raise RelayError("NOT_APPROVED", "정리를 요청한 교수님 메시지(channel_id, message_id)가 필요합니다.")
            mid = str(appr["message_id"])
            used = [t["task_id"] for t in self.ledger.list_tasks()
                    if mid in ((t["data"].get("approval") or {}).get("message_id"),
                               (t["data"].get("cleanup_approval") or {}).get("message_id"))]
            if used:
                raise RelayError("NOT_APPROVED", f"이 메시지는 이미 {used[0]}에 쓰였습니다.")
            try:
                msg = self.fetch_message(str(appr["channel_id"]), mid)
                summary = approval.verify_cleanup(
                    msg, professor_id=self.cfg["professor_discord_id"], task=task,
                    tasks_in_channel=len([t for t in self._channel_tasks(d["origin"]["channel_id"]) if t["state"] != "proposed"]),
                    now=self.clock(), ttl_hours=self.cfg["approval_ttl_hours"],
                    not_before=d.get("cleanup_warned_at") if body.get("confirm_warnings") else None)
            except approval.ApprovalError as e:
                raise RelayError("NOT_APPROVED", e.reason) from e
        if warnings and not body.get("confirm_warnings"):
            self.ledger.update_task(tid, cleanup_warned_at=self.clock())
            raise RelayError("CONFIRM_REQUIRED", "정리 전에 교수님 확인이 필요한 항목이 있습니다. 확인을 받은 뒤 새 메시지로 다시 요청하세요.",
                             warnings=warnings)
        name = d.get("session_name")
        self.audit.write("cleanup_intent", task_id=tid, session=name, approval=summary, warnings=warnings)
        if name and self.sessions.exists(name):
            self.sessions.close(name)
            if self.sessions.exists(name):
                raise RelayError("CLEANUP_FAILED", f"tmux 세션 {name}을 닫지 못했습니다.")
        w = _copy(d)
        inv = self._invalidate_questions(w, "세션 정리")
        w.update(closed_at=self.clock(), cleanup_approval=summary, warnings_acknowledged=warnings,
                 turn_active=False, perm_wait=False, wait_reason=None)
        task = self.ledger.update_task(tid, state="closed", **w)
        self.audit.write("session_closed", task_id=tid, session=name, invalidated=inv)
        return {**self._status(task), "already": False, "closed": True, "warnings_acknowledged": warnings}

    # ------------------------------------------------------------- events
    def _emit(self, task: dict, kind: str, payload: dict) -> int:
        ev_id = self.ledger.add_event(task["task_id"], kind, payload, delivery_state="recorded")
        self.audit.write("event_recorded", event_id=ev_id, task_id=task["task_id"], event_kind=kind,
                         question_id=payload.get("question_id"))
        return ev_id

    def event_validity(self, task: dict | None, ev: dict) -> str | None:
        """None if the event should still be reported (§10: only still-valid ones after an outage)."""
        if task is None:
            return "작업 없음"
        d = task["data"]
        if task["state"] == "closed" and ev["kind"] != "result":
            return "세션이 정리됨"
        if ev["kind"] in ("question", "permission_wait") and d.get("ownership") == "human":
            return "교수님 직접 조작 중"
        if ev["kind"] == "question":
            q = (d.get("questions") or {}).get(ev["payload"].get("question_id"))
            if not q or q.get("state") != "open":
                return "질문이 이미 해결됐거나 무효"
        if ev["kind"] == "permission_wait" and not d.get("perm_wait"):
            return "권한 요청이 이미 처리됨"
        if ev["kind"] == "queue_started" and task["state"] in ("cancelled", "proposed", "queued"):
            return "대기열 시작이 취소됨"
        if ev["kind"] == "stale_session" and (task["state"] not in ("done", "failed", "needs_check") or d.get("session_gone")):
            return "세션이 이미 정리됐거나 다시 쓰임"
        return None

    def _new_question(self, tid: str, w: dict, lt: dict) -> str:
        n = (w.get("q_seq") or 0) + 1
        w["q_seq"] = n
        qid = f"{tid}-Q{n}"
        w.setdefault("questions", {})[qid] = {
            "state": "open", "created_at": self.clock(), "explicit": bool(lt.get("explicit")),
            "auto_answer_allowed": (w.get("auto_streak") or 0) < self.cfg["max_auto_answers"],
        }
        return qid

    def _question_payload(self, w: dict, qid: str, lt: dict) -> dict:
        return {
            "question_id": qid,
            "claude_message": lt.get("question"),
            "question_marked": bool(lt.get("explicit")),
            "auto_answer_allowed": w["questions"][qid]["auto_answer_allowed"],
            "auto_answers_in_row": w.get("auto_streak") or 0,
            "auto_answer_limit": self.cfg["max_auto_answers"],
            "prd_path": w.get("prd_realpath"),
            "prd_sha8": (w.get("prd_sha256") or "")[:8],
        }

    @staticmethod
    def _result_payload(w: dict, lt: dict) -> dict:
        ev = lt.get("evidence") or {}
        v = lt.get("verdict") or {}
        return {
            "round": lt.get("round"),
            "verdict": v.get("verdict"),
            "verdict_label": v.get("verdict_label"),
            "claude_result_label": v.get("claude_result_label"),
            "mismatch": v.get("mismatch"),
            "reasons": v.get("reasons"),
            "evidence": {k: ev.get(k) for k in ("tests", "failed_tests", "checks_run", "checks_failed",
                                                 "checks_output_failed", "checks_outside", "changed_files",
                                                 "changed_files_basis")},
            "report": lt.get("report"),
            "auto_answers": w.get("auto_answers") or [],
        }

    # ======================================================= hook folding (§9)
    def _reconcile(self, task: dict) -> dict:
        """Fold new hook records into the task, compare with reality (§10), record events.
        Hook records are untrusted observations (F5.2): they change state and trigger
        reports, never inputs."""
        if task is None or task["state"] not in OBSERVED_STATES:
            return task
        tid = task["task_id"]
        w = _copy(task["data"])
        ctx = {"state": task["state"], "before": task["state"], "events": []}
        spool = w.get("spool")
        if spool and os.path.exists(spool):
            with open(spool, "rb") as f:
                f.seek(w.get("spool_offset", 0))
                chunk = f.read()
            complete = chunk[: chunk.rfind(b"\n") + 1] if b"\n" in chunk else b""
            w["spool_offset"] = w.get("spool_offset", 0) + len(complete)
            for line in complete.decode("utf-8", "replace").splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("session_id") != w.get("claude_session_id"):
                    self.audit.write("spool_mismatch", task_id=tid, session_id=ev.get("session_id"))
                    continue
                self._fold(tid, w, ctx, ev)
        self._check_reality(tid, w, ctx)
        if ctx["state"] != task["state"]:
            self.audit.write("state_change", task_id=tid, before=task["state"], after=ctx["state"],
                             reason=w.get("wait_reason"))
        if ctx["state"] == task["state"] and not ctx["events"] and w == task["data"]:
            return task  # nothing new: no write (the watcher runs every 2 s)
        task = self.ledger.update_task(tid, state=ctx["state"], **w)
        for kind, payload in ctx["events"]:
            self._emit(task, kind, payload)
        return task

    @staticmethod
    def _reports_on(w: dict) -> bool:
        """Events go to Chris only while the relay holds input and the task was started
        by P2 code (P1-era tasks have no round and stay silent)."""
        return w.get("ownership", "relay") == "relay" and w.get("round") is not None

    def _needs_check(self, w: dict, ctx: dict, reason: str, needed: str) -> None:
        if ctx["state"] != "needs_check":
            ctx["state"] = "needs_check"
            if self._reports_on(w):
                ctx["events"].append(("needs_check", {"reason": reason, "needed": needed}))
        w["wait_reason"] = reason

    def _fold(self, tid: str, w: dict, ctx: dict, ev: dict) -> None:
        label = ev.get("label")
        t = ev.get("t") or self.clock()
        ntype = ev.get("notification_type")
        if label == "Notification" and ntype == "idle_prompt":
            return  # comes 60 s after every Stop; neither a question nor activity (P1 finding)
        w["last_activity_at"] = t
        if label == "SessionStart":
            if ctx["state"] == "starting":
                ctx["state"] = "running"
                w["claude_started_at"] = t
                if w.get("from_queue") and not w.get("queue_start_reported") and self._reports_on(w):
                    w["queue_start_reported"] = True
                    ctx["events"].append(("queue_started", {"mode_label": MODE_LABELS.get(w.get("mode"), w.get("mode")),
                                                            "path": w.get("final_realpath")}))
            return
        if label == "UserPromptSubmit":
            self._fold_prompt(tid, w, ctx, ev, t)
            return
        if label in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            w["last_progress_at"] = t
            if w.get("stalled_notified"):
                w["stalled_notified"] = False
                if ctx["state"] == "running":
                    w["wait_reason"] = None
            if w.get("perm_wait"):  # any later tool event means the dialog was answered
                w["perm_wait"] = False
                if ctx["state"] == "waiting" and not self._open_q(w):
                    ctx["state"] = "running"
                    w["wait_reason"] = None
            if "bash_command" in ev:
                self.ledger.add_event(tid, "bash", {"t": t, "cmd": ev["bash_command"], "failed": bool(ev.get("bash_failed")),
                                                    "output": (ev.get("bash_output_tail") or "")[-3000:],
                                                    "cwd": ev.get("cwd")})
            elif ev.get("edit_path"):
                self.ledger.add_event(tid, "edit", {"t": t, "path": ev["edit_path"]})
            return
        if w.get("mode") == "noninteractive" and (
                label == "PermissionRequest" or (label == "Notification" and ntype == "permission_prompt")):
            # `claude -p` has nobody to ask: the request is denied automatically (V10).
            if label == "PermissionRequest":
                w["perm_denied"] = (w.get("perm_denied") or 0) + 1
            w["last_progress_at"] = t
            return
        if label == "PermissionRequest" or (label == "Notification" and ntype == "permission_prompt"):
            w["last_progress_at"] = t
            if not w.get("perm_wait"):  # PermissionRequest and its Notification count once
                w["perm_wait"] = True
                w["perm_since"] = t
                if ctx["state"] in ("running", "waiting"):
                    ctx["state"] = "waiting"
                    w["wait_reason"] = "권한 요청 대기 (cmux나 tmux로 접속해 직접 승인·거부)"
                if self._reports_on(w):
                    ctx["events"].append(("permission_wait", {}))
            return
        if label == "Notification":
            self.ledger.add_event(tid, "notification", {"t": t, "notification_type": ntype,
                                                        "message": (ev.get("message") or "")[:300]})
            return
        if label == "Stop":
            self._fold_stop(tid, w, ctx, ev, t)
            return
        if label == "StopFailure":
            w["turn_active"] = False
            w["perm_wait"] = False
            err = _one_line(ev.get("error") or ev.get("reason") or "알 수 없는 오류", 200)
            self._needs_check(w, ctx, f"Claude 턴이 오류로 멈춤: {err}",
                              "사용량 한도나 네트워크 문제인지 확인하고, 다시 지시할지 정해 주세요.")
            return
        if label == "SessionEnd":
            w["claude_session_end_at"] = t
            w["turn_active"] = False

    def _fold_prompt(self, tid: str, w: dict, ctx: dict, ev: dict, t: float) -> None:
        prompt = ev.get("prompt") or ""
        w["turn_active"] = True
        w["perm_wait"] = False
        w["stalled_notified"] = False
        w["last_progress_at"] = t
        inputs = w.get("inputs") or []
        h = norm_hash(prompt)
        pending = [i for i in inputs if not i.get("confirmed_at")]
        match = next((i for i in pending if i["norm"] == h), None)
        altered = False
        if match is None:
            m = INPUT_MARK_RE.match(prompt)
            if m:
                match = next((i for i in pending if i["input_id"] == m.group(1)), None)
            elif prompt.lstrip().startswith(f"[중계 작업 {tid}]"):
                match = next((i for i in pending if i["kind"] == "initial"), None)
            altered = match is not None
        if match is None and prompt.lstrip().startswith(SYSTEM_PROMPT_PREFIXES):
            self.audit.write("system_prompt_seen", task_id=tid)
            return
        if ctx["state"] in ("waiting", "done", "failed", "needs_check"):
            ctx["state"] = "running"
        if ctx["state"] == "running":
            w["wait_reason"] = None
        if match is not None:
            w["turn_by"] = "relay"
            match["confirmed_at"] = t
            if match["kind"] == "answer" and match.get("qid"):
                q = (w.get("questions") or {}).get(match["qid"])
                if q and q.get("state") in ("open", "answer_sent"):
                    q["state"] = "resolved"
                    q["resolved_at"] = t
            self.audit.write("input_confirmed", task_id=tid, input_id=match["input_id"], altered=altered)
            if altered and w.get("ownership", "relay") == "relay":
                self._to_human(tid, w, via="implicit_prompt", note="중계 입력에 다른 글이 섞여 제출됨")
            return
        # Someone typed into the session (F6.2 implicit detection, V5).
        w["turn_by"] = "human"
        self.audit.write("human_prompt", task_id=tid, length=len(prompt), sha256=h[:16])
        if w.get("ownership", "relay") == "relay":
            self._to_human(tid, w, via="implicit_prompt", note="작업 세션에 직접 입력이 있었음")

    def _fold_stop(self, tid: str, w: dict, ctx: dict, ev: dict, t: float) -> None:
        w["turn_active"] = False
        w["perm_wait"] = False
        w["last_progress_at"] = t
        msg = ev.get("last_assistant_message") or ""
        self.ledger.add_event(tid, "turn_end", {"t": t, "last_assistant_message": msg[:4000]})
        c = evidence.classify_turn(msg, ev.get("transcript_path"))
        lt = {"t": t, "kind": c["kind"], "round": w.get("round"), "reported": False, "by": w.get("turn_by") or "relay"}
        reports = self._reports_on(w)
        if c["kind"] == "result":
            since = w.get("round_started_at") or w.get("started_at") or 0
            runs = [e["payload"] for e in self.ledger.list_events(tid, ("bash",))
                    if "cmd" in e["payload"] and (e["payload"].get("t") or 0) >= since]
            edits = [e["payload"]["path"] for e in self.ledger.list_events(tid, ("edit",))]
            ev_sum = evidence.summarize(runs, edits, w.get("git_base"), w.get("final_realpath"),
                                        since=w.get("started_at"))
            verdict = evidence.combine(ev_sum, c.get("claude_result"))
            lt.update(report=c["report"], evidence=ev_sum, verdict=verdict)
            if w.get("mode") == "noninteractive":
                w["last_turn"] = lt
                w["wait_reason"] = "결과 정리 중"
                return
            ctx["state"] = "failed" if verdict["verdict"] == "failure" else "done"
            w["wait_reason"] = None
            w["last_result"] = {"t": t, "round": w.get("round"), "verdict": verdict["verdict"],
                                "verdict_label": verdict["verdict_label"]}
            if reports:
                lt["reported"] = True
                ctx["events"].append(("result", self._result_payload(w, lt)))
        else:
            lt.update(question=c["question"], explicit=c["explicit"])
            if w.get("mode") == "noninteractive":
                w["last_turn"] = lt
                w["wait_reason"] = "결과 정리 중"
                return
            ctx["state"] = "waiting"
            if reports:
                qid = self._new_question(tid, w, lt)
                lt.update(reported=True, question_id=qid)
                w["wait_reason"] = f"Claude 질문 {qid} 답변 대기"
                ctx["events"].append(("question", self._question_payload(w, qid, lt)))
            else:
                w["wait_reason"] = "교수님 직접 조작 중, Claude가 입력을 기다림"
        w["last_turn"] = lt

    def _check_reality(self, tid: str, w: dict, ctx: dict) -> None:
        ls = taskfiles.read_launcher_state(self.cfg, tid)
        if ls.get("claude_pid"):
            w["claude_pid"] = ls["claude_pid"]
        name = w.get("session_name")
        if ctx["state"] == "starting" and w.get("from_queue"):
            since = w.get("start_requested_at") or self.clock()
            if self.clock() - since > self.cfg["start_confirm_timeout_s"] + 5:
                self._needs_check(w, ctx, "제한 시간 안에 Claude 세션 시작을 확인하지 못함",
                                  "대기열에서 시작한 세션을 확인해 주세요.")
            return
        if not name or ctx["state"] == "starting":
            return
        reports = self._reports_on(w)
        if "exit_code" in ls:
            if not w.get("exit_handled") and w.get("mode") == "noninteractive":
                w.update(exit_handled=True, turn_active=False, perm_wait=False)
                self._finish_noninteractive(tid, w, ctx, ls["exit_code"])
            elif not w.get("exit_handled"):
                w.update(exit_handled=True, turn_active=False, perm_wait=False)
                self._invalidate_questions(w, "Claude Code 종료")
                code = ls["exit_code"]
                if ctx["state"] in ("needs_check", "failed"):
                    pass  # already reported (or a P1-era task)
                elif code == 0:
                    self._needs_check(w, ctx, "Claude Code가 종료됨 (exit 0)",
                                      "이어 가려면 같은 Claude 세션을 새로 여는 시작이 필요합니다. 이어 갈지 정리할지 정해 주세요.")
                else:
                    ctx["state"] = "failed"
                    w["wait_reason"] = f"Claude Code 비정상 종료 (exit {code})"
                    w["last_result"] = {"t": self.clock(), "round": w.get("round"), "verdict": "failure",
                                        "verdict_label": evidence.VERDICT_LABELS["failure"]}
                    if reports:
                        ctx["events"].append(("result", {
                            "round": w.get("round"), "verdict": "failure",
                            "verdict_label": evidence.VERDICT_LABELS["failure"], "claude_result_label": None,
                            "mismatch": False, "reasons": [w["wait_reason"]], "evidence": None, "report": None,
                            "abnormal_exit_code": code, "auto_answers": w.get("auto_answers") or []}))
            return
        if not self.sessions.exists(name):
            if not w.get("session_gone"):
                w.update(session_gone=True, turn_active=False, perm_wait=False)
                self._invalidate_questions(w, "작업 세션 없음")
                if ctx["state"] in ACTIVE_STATES:
                    if self.rebooted:  # T13: report, never re-run
                        self._needs_check(w, ctx, "Mac 재부팅으로 작업 세션이 사라짐",
                                          "자동으로 다시 실행하지 않았습니다. 이어 가려면 새로 시작해야 합니다.")
                    else:
                        self._needs_check(w, ctx, "작업 세션이 없음", "세션이 닫힌 이유를 확인해 주세요.")
            return
        pane = self.sessions.pane(name)
        if pane:
            if not w.get("pane_id"):
                w["pane_id"] = pane["pane_id"]
                w["tmux_session_id"] = pane["tmux_session_id"]
            elif pane["pane_id"] != w["pane_id"] and ctx["state"] != "needs_check":
                self._needs_check(w, ctx, "작업 pane이 시작 때와 다름", "세션을 확인해 주세요.")
                return
        pid = ls.get("claude_pid")
        if ctx["state"] in ("running", "waiting") and pid and not process_alive_with(pid, w.get("claude_session_id", "")):
            self._needs_check(w, ctx, "Claude Code 프로세스를 확인할 수 없음", "세션에 접속해 상태를 확인해 주세요.")
            return
        stall_s = self.cfg["stall_minutes"] * 60
        last = w.get("last_progress_at") or w.get("claude_started_at")
        if (ctx["state"] == "running" and w.get("turn_active") and not w.get("perm_wait")
                and not w.get("stalled_notified") and last and self.clock() - last > stall_s):
            w["stalled_notified"] = True
            w["wait_reason"] = f"{self.cfg['stall_minutes']}분 넘게 진행 기록 없음"
            if reports:
                ctx["events"].append(("needs_check", {
                    "reason": w["wait_reason"], "needed": "접속해 상태를 보거나, 멈춰 있으면 중지할지 정해 주세요."}))

    # ------------------------------------------------------------- queue (F3.4)
    def dequeue(self) -> str | None:
        """Start the oldest queued task if a slot is free. Called by the watcher under the
        ledger lock. Re-checks the approval binding (F1.2, F1.8); a stale one goes back to
        approval instead of starting."""
        if self.recovering:
            return None
        queue = sorted(self.ledger.list_tasks({"queued"}), key=lambda t: t["data"].get("queued_at") or 0)
        if not queue or len(self.ledger.list_tasks(LIMIT_STATES)) >= self.cfg["max_active_tasks"]:
            return None
        for task in queue:
            tid, d = task["task_id"], task["data"]
            problem = None
            appr_ts = (d.get("approval") or {}).get("timestamp") or d.get("approved_at") or 0
            if self.clock() - appr_ts > self.cfg["approval_ttl_hours"] * 3600:
                problem = "대기열에 있는 동안 승인 유효 시간이 지남"
            wd = pathcheck.check_workdir(d["final_path"], self.cfg.state_dir, create_dir=d["create_dir"])
            if not problem and (not wd["ok"] or (wd["realpath"] != d["final_realpath"] and not wd.get("will_create"))):
                problem = "승인한 폴더가 바뀌었거나 쓸 수 없음"
            prd = pathcheck.check_prd(d["prd_path"], self.cfg["prd_max_bytes"])
            if not problem and (not prd["ok"] or prd["sha256"] != d["prd_sha256"]):
                problem = "승인 뒤 PRD가 바뀜"
            if problem:
                self._back_to_approval(task, problem)
                continue
            if self._conflicts(task, wd):
                continue  # same repo still busy; try the next one
            try:
                started = self._launch(task, wd, d["final_path"], d["approval"])
            except RelayError as e:
                self.audit.write("queue_start_failed", task_id=tid, code=e.code, message=e.message)
                t2 = self.ledger.get_task(tid)
                if t2["state"] == "queued":
                    t2 = self.ledger.update_task(tid, state="needs_check", wait_reason=e.message)
                self._emit(t2, "queue_failed", {"reason": e.message, "code": e.code, "needs_approval": False})
                return None
            self.ledger.update_task(tid, from_queue=True)
            self.audit.write("dequeued", task_id=tid, state=started["state"])
            return tid
        return None

    def _back_to_approval(self, task: dict, reason: str) -> None:
        tid = task["task_id"]
        t = self.ledger.update_task(tid, state="proposed", wait_reason=reason, approval=None, queued_at=None,
                                    requeue_reason=reason)
        self.audit.write("queue_approval_stale", task_id=tid, reason=reason)
        self._emit(t, "queue_failed", {"reason": reason, "code": "APPROVAL_STALE", "needs_approval": True})

    # ------------------------------------------------------------- housekeeping
    def housekeeping(self) -> None:
        """F8.3: a finished task whose session has sat untouched for stale_session_days is
        reported once. Sessions are never closed automatically."""
        days = self.cfg.get("stale_session_days")
        if not days:
            return
        for t in self.ledger.list_tasks({"done", "failed", "needs_check"}):
            d = t["data"]
            if d.get("session_gone") or d.get("stale_notified_at") or d.get("round") is None:
                continue
            last = d.get("last_activity_at") or d.get("started_at") or 0
            if self.clock() - last < days * 86400:
                continue
            t = self.ledger.update_task(t["task_id"], stale_notified_at=self.clock())
            self._emit(t, "stale_session", {"idle_days": int((self.clock() - last) // 86400),
                                            "last_activity_at": last, "state_label": STATE_LABELS[t["state"]]})

    # ------------------------------------------------------------- verify (T6)
    def _do_verify(self, req, origin):
        """Local binding check for reattach tests: same pane, same Claude session, one process."""
        task = self._task_for(req, origin)
        d = task["data"]
        name = d.get("session_name")
        ls = taskfiles.read_launcher_state(self.cfg, task["task_id"])
        out = {"task_id": task["task_id"], "state_label": STATE_LABELS[task["state"]], "tmux_session": name,
               "session_exists": bool(name) and self.sessions.exists(name), "recorded_pane_id": d.get("pane_id"),
               "claude_session_id": d.get("claude_session_id"), "claude_pid": ls.get("claude_pid"),
               "claude_exit_code": ls.get("exit_code")}
        if out["session_exists"]:
            pane = self.sessions.pane(name) or {}
            out["pane_id"] = pane.get("pane_id")
            out["same_pane"] = pane.get("pane_id") == d.get("pane_id")
            out["attached_clients"] = self.sessions.clients(name)
        sid = d.get("claude_session_id")
        out["claude_processes"] = claude_processes(sid) if sid else []
        out["claude_alive"] = bool(ls.get("claude_pid")) and process_alive_with(ls["claude_pid"], sid or "\0")
        return out

    def _finish_noninteractive(self, tid: str, w: dict, ctx: dict, code: int) -> None:
        """A `claude -p` run has exited: one result per run (T4). Evidence: hooks (tests,
        files), the exit code, and the final JSON (denied tools, error subtype)."""
        out = taskfiles.read_output(self.cfg, tid)
        denials = []
        worklog = os.path.join(w.get("final_realpath") or "/nonexistent", "worklog") + os.sep
        for dn in out.get("permission_denials") or []:
            inp = dn.get("tool_input") or {}
            path = str(inp.get("file_path") or inp.get("notebook_path") or "")
            denials.append({"tool": dn.get("tool_name"), "worklog": bool(path) and path.startswith(worklog)})
        work_denied = [d_["tool"] for d_ in denials if not d_["worklog"]]
        lt = w.get("last_turn") or {}
        stopped = bool(w.get("stop_requested_at"))
        reports = self._reports_on(w)
        base = {"round": w.get("round"), "mode": "noninteractive", "exit_code": code,
                "claude_error": out.get("subtype") if out.get("is_error") else None,
                "permission_denied": {"count": len(work_denied), "tools": sorted(set(work_denied)),
                                      "worklog_only": len(denials) - len(work_denied)},
                "auto_answers": [], "num_turns": out.get("num_turns")}
        if stopped:
            ctx["state"] = "failed"
            w["wait_reason"] = "교수님 요청으로 중지됨"
            w["last_result"] = {"t": self.clock(), "round": w.get("round"), "verdict": "failure",
                                "verdict_label": evidence.VERDICT_LABELS["failure"], "stopped": True}
            return  # the stop reply (or a `stopped` event) already tells the professor
        if code == 0 and lt.get("kind") == "result" and lt.get("round") == w.get("round"):
            v = dict(lt["verdict"])
            reasons = list(v.get("reasons") or [])
            if work_denied and v["verdict"] == "success":
                v.update(verdict="partial", verdict_label=evidence.VERDICT_LABELS["partial"])
                reasons.append(f"권한이 없어 거부된 도구 실행 {len(work_denied)}건")
                v["mismatch"] = bool(v.get("mismatch") or v.get("claude_result") == "success")
            v["reasons"] = reasons
            lt["verdict"] = v
            payload = {**self._result_payload(w, lt), **base}
        elif code == 0 and lt.get("kind") == "question":
            v = {"verdict": "partial", "verdict_label": evidence.VERDICT_LABELS["partial"]}
            payload = {**base, **v, "claude_result_label": None, "mismatch": False,
                       "reasons": ["Claude가 질문으로 끝냄 (비대화형이라 답을 받을 수 없음)"],
                       "ended_with_question": True, "claude_message": lt.get("question"),
                       "question_marked": lt.get("explicit"), "evidence": None, "report": None}
        else:
            why = f"Claude Code 비정상 종료 (exit {code})" if code else "최종 응답을 받지 못함"
            if out.get("is_error"):
                why += f", 오류 {out.get('subtype')}"
            v = {"verdict": "failure", "verdict_label": evidence.VERDICT_LABELS["failure"]}
            payload = {**base, **v, "claude_result_label": None, "mismatch": False, "reasons": [why],
                       "evidence": None, "report": None, "abnormal_exit_code": code or None}
        ctx["state"] = "failed" if payload["verdict"] == "failure" else "done"
        w["wait_reason"] = None
        w["last_result"] = {"t": self.clock(), "round": w.get("round"), "verdict": payload["verdict"],
                            "verdict_label": payload["verdict_label"]}
        if lt:
            lt["reported"] = True
            w["last_turn"] = lt
        if reports:
            ctx["events"].append(("result", payload))

    # ---------------------------------------------------------- recovery
    def recover(self) -> list[dict]:
        """On relay start: compare ledger with reality before accepting R2/R3 (F10.2)."""
        self.recovering = True
        report = []
        try:
            with self.ledger.lock:
                boot = self.boot_time()
                prev = self.ledger.get_meta("boot_time")
                self.rebooted = bool(boot and prev and abs(float(prev) - boot) > 5)
                if boot:
                    self.ledger.set_meta("boot_time", str(boot))
                if self.rebooted:
                    self.audit.write("reboot_detected", previous_boot=float(prev), boot=boot)
                    for q in self.ledger.list_tasks({"queued"}):
                        self._back_to_approval(q, "Mac 재부팅으로 대기열 시작을 보류함")
                for t in self.ledger.list_tasks(OBSERVED_STATES):
                    before = t["state"]
                    t = self._reconcile(t)
                    if t["state"] == "starting":
                        t = self.ledger.update_task(t["task_id"], state="needs_check",
                                                    wait_reason="중계 재시작 시 시작 여부를 확인하지 못함")
                    report.append({"task_id": t["task_id"], "before": before, "after": t["state"]})
                self.audit.write("recovered", tasks=report, rebooted=self.rebooted)
        finally:
            self.recovering = False
            self.rebooted = False
        return report


def _boot_time() -> float | None:
    """macOS boot time (`sysctl kern.boottime`: "{ sec = 1796..., usec = ... } ...")."""
    try:
        r = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5)
        m = re.search(r"sec = (\d+)", r.stdout)
        return float(m.group(1)) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def _req_str(body: dict, key: str, max_len: int) -> str:
    v = body.get(key)
    if not isinstance(v, str) or not v.strip() or len(v) > max_len:
        raise RelayError("BAD_REQUEST", f"body.{key}가 필요합니다.")
    return v


def _redact_body(body):
    if not isinstance(body, dict):
        return body
    return {k: (v[:300] if isinstance(v, str) else v) for k, v in body.items()}
