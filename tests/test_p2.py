"""P2: questions, answers, follow-up instructions, takeover/release, stop, cleanup,
results with evidence, and event delivery to Chris (T5, T7, T11, T14 at unit level)."""

import json
import os
import time
import unittest
from unittest import mock

from helpers import CH_A, CH_B, OTHER, PROF, Env

from cmux_relay import handlers
from cmux_relay.notify import Notifier, render_event

REPORT_OK = "구현했습니다.\n\n## 최종 보고\n- 결과: 성공\n- 변경 요약: hello.txt 추가\n- 실행한 검사와 결과: 단위 시험 3개 통과\n- 생략한 검사: 없음\n- 남은 결정: 없음"
SECRET_CMD = "python3 -m pytest tests/ -k secret_marker_cmd"


class P2Base(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.s = self.env.sessions
        for target in ("process_alive_with", "process_cwd"):
            p = mock.patch.object(handlers, target, (lambda *a: True) if target == "process_alive_with" else (lambda pid: None))
            p.start()
            self.addCleanup(p.stop)
        self.env.cfg.values["input_confirm_timeout_s"] = 0.3
        self.env.cfg.values["stop_confirm_timeout_s"] = 0.3

    # ---- fixtures
    def started(self, channel=CH_A, path=None):
        tid = self.env.propose(channel=channel, path=path)["result"]["task_id"]
        r = self.env.start(tid, f"{tid} 승인", channel=channel)
        self.assertEqual(r["result"]["state"], "running", r)
        (self.env.cfg.task_dir(tid) / "launcher.state").write_text(json.dumps({"claude_pid": os.getpid()}))
        name = self.env.cfg.session_name(tid)
        # The initial prompt arrives as Claude's first UserPromptSubmit.
        prompt = (self.env.cfg.task_dir(tid) / "prompt.txt").read_text()
        self.s.hook(name, label="UserPromptSubmit", prompt=prompt)
        self.reconcile(tid)
        return tid, name

    def reconcile(self, tid):
        with self.env.relay.ledger.lock:
            return self.env.relay._reconcile(self.env.relay.ledger.get_task(tid))

    def task(self, tid):
        return self.env.relay.ledger.get_task(tid)

    def events(self, tid, kind=None, delivered_only=True):
        evs = self.env.relay.ledger.list_events(tid)
        evs = [e for e in evs if e["delivery_state"] != "internal"] if delivered_only else evs
        return [e for e in evs if kind is None or e["kind"] == kind]

    def ask(self, name, text="A와 B 중 어느 쪽으로 할까요?\n1. A: 빠름\n2. B: 안전함"):
        self.s.screens[self.s.panes[name]]["busy"] = False
        self.s.hook(name, label="Stop", last_assistant_message=text)

    def req(self, rtype, tid=None, body=None, channel=CH_A, content="요청", author=PROF, origin=None):
        mid = self.env.message(content, channel=channel, author=author)
        r = {"type": rtype, "request_id": f"discord:{mid}", "body": body or {},
             "origin": origin or {"kind": "discord", "channel_id": channel, "message_id": mid, "author_id": author}}
        if tid:
            r["task_id"] = tid
        return self.env.call(r)

    def local(self, rtype, tid, body=None):
        return self.env.call({"type": rtype, "request_id": f"local:{time.time()}", "task_id": tid,
                              "origin": {"kind": "local"}, "body": body or {}}, via_gateway=False)

    def pasted(self, name):
        pane = self.s.panes[name]
        return [(op, text) for p, op, text in self.s.keys if p == pane]


class QuestionTests(P2Base):
    def test_turn_end_without_report_is_a_question(self):
        tid, name = self.started()
        self.ask(name)
        t = self.reconcile(tid)
        self.assertEqual(t["state"], "waiting")
        st = self.req("status", tid)["result"]
        self.assertEqual(st["open_question"], f"{tid}-Q1")
        self.assertIn("Q1", st["wait_reason"])
        [ev] = self.events(tid, "question")
        self.assertEqual(ev["delivery_state"], "recorded")
        self.assertEqual(ev["payload"]["question_id"], f"{tid}-Q1")
        self.assertFalse(ev["payload"]["question_marked"])  # no '## 질문' heading -> ambiguous
        self.assertTrue(ev["payload"]["auto_answer_allowed"])

    def test_marked_question_and_idle_prompt(self):
        tid, name = self.started()
        self.s.hook(name, label="Notification", notification_type="idle_prompt", message="waiting")
        self.reconcile(tid)
        self.assertEqual(self.events(tid), [])  # idle_prompt alone is never a question
        self.ask(name, "몇 가지 확인이 필요합니다.\n\n## 질문\n출력 형식은 CSV인가요 JSON인가요?")
        self.reconcile(tid)
        [ev] = self.events(tid, "question")
        self.assertTrue(ev["payload"]["question_marked"])
        self.assertTrue(ev["payload"]["claude_message"].startswith("## 질문"))

    def test_professor_answer_reaches_claude_and_resolves(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        r = self.req("answer", tid, {"question_id": f"{tid}-Q1", "text": "B로 해 주세요.\n이유도 남겨 주세요."},
                     content="B로 해")
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["result"]["input_confirmed"])
        self.assertEqual(r["result"]["question_state"], "resolved")
        self.assertEqual(r["result"]["state"], "running")
        ops = self.pasted(name)
        self.assertEqual(ops[0][0], "type")
        self.assertTrue(ops[0][1].startswith(f"[중계 입력 IN-1 · {tid}-Q1 답변 · 출처: 교수님 Discord 메시지]"))
        self.assertEqual(ops[1], ("paste", "B로 해 주세요.\n이유도 남겨 주세요."))
        self.assertEqual(ops[2], ("key", "Enter"))
        self.assertEqual(self.task(tid)["data"]["ownership"], "relay")  # own input is not "someone typing"
        # Late or repeated answer: QUESTION_STALE, nothing typed (§9.3).
        n = len(self.s.keys)
        r = self.req("answer", tid, {"question_id": f"{tid}-Q1", "text": "A로"})
        self.assertEqual(r["error"]["code"], "QUESTION_STALE")
        self.assertEqual(len(self.s.keys), n)

    def test_answer_from_someone_else_is_refused(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        r = self.req("answer", tid, {"question_id": f"{tid}-Q1", "text": "A"}, author=OTHER)
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        self.assertEqual(self.s.keys, [])

    def test_prd_auto_answer_bound_to_event_and_limited(self):
        tid, name = self.started()
        for i in range(1, 5):
            self.ask(name, f"## 질문\n질문 {i}")
            self.reconcile(tid)
            ev = self.events(tid, "question")[-1]
            qid = f"{tid}-Q{i}"
            body = {"question_id": qid, "text": "PRD 2절대로 CSV입니다.",
                    "source": {"kind": "prd", "prd_ref": "§2 '출력은 CSV'", "gist": "출력 형식"}}
            origin = {"kind": "discord", "channel_id": CH_A, "event_id": ev["event_id"]}
            r = self.env.call({"type": "answer", "request_id": f"event:{ev['event_id']}:answer", "task_id": tid,
                               "origin": origin, "body": body})
            if i <= 3:
                self.assertTrue(r["ok"], r)
                self.assertIn("출처: PRD §2", self.pasted(name)[-3][1])
                self.s.screens[self.s.panes[name]]["busy"] = False
            else:  # F5.4: the 4th in a row goes to the professor
                self.assertFalse(ev["payload"]["auto_answer_allowed"])
                self.assertEqual(r["error"]["code"], "BAD_STATE", r)
        self.assertEqual(self.task(tid)["data"]["auto_streak"], 3)
        # An auto answer needs the question's own event.
        r = self.env.call({"type": "answer", "request_id": "event:999:answer", "task_id": tid,
                           "origin": {"kind": "discord", "channel_id": CH_A, "event_id": 999},
                           "body": {"question_id": f"{tid}-Q4", "text": "x", "source": {"kind": "prd", "prd_ref": "§1"}}})
        self.assertEqual(r["error"]["code"], "UNAUTHORIZED")
        # A professor answer resets the streak.
        r = self.req("answer", tid, {"question_id": f"{tid}-Q4", "text": "CSV"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.task(tid)["data"]["auto_streak"], 0)


class InstructTests(P2Base):
    def finish(self, name, report=REPORT_OK, runs=()):
        for cmd, failed, out in runs:
            self.s.hook(name, label="PostToolUseFailure" if failed else "PostToolUse", tool_name="Bash",
                        bash_command=cmd, bash_failed=failed, bash_output_tail=out)
        self.s.screens[self.s.panes[name]]["busy"] = False
        self.s.hook(name, label="Stop", last_assistant_message=report)

    def test_follow_up_after_result_starts_new_round(self):
        tid, name = self.started()
        self.finish(name, runs=[("pytest -q", False, "3 passed in 0.1s")])
        t = self.reconcile(tid)
        self.assertEqual(t["state"], "done")
        r = self.req("instruct", tid, {"text": "README도 고쳐 주세요."}, content="README도 고쳐")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["state"], "running")
        self.assertEqual(r["result"]["round"], 2)
        self.assertTrue(self.pasted(name)[0][1].startswith(f"[중계 입력 IN-1 · {tid} 후속 지시"))

    def test_instruct_refusals(self):
        tid, name = self.started()
        r = self.req("instruct", tid, {"text": "x"})  # turn still running (initial prompt)
        self.assertEqual(r["error"]["code"], "BAD_STATE")
        self.ask(name)
        self.reconcile(tid)
        r = self.req("instruct", tid, {"text": "x"})
        self.assertEqual(r["error"]["code"], "BAD_STATE")
        self.assertEqual(r["error"]["question_id"], f"{tid}-Q1")
        r = self.req("instruct", tid, {"text": "x"}, channel=CH_B)
        self.assertEqual(r["error"]["code"], "WRONG_CHANNEL")
        self.assertEqual(self.s.keys, [])

    def test_draft_in_input_box_refuses_and_hands_over(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        self.s.screens[self.s.panes[name]]["draft"] = "교수님이 쓰던 글"
        r = self.req("answer", tid, {"question_id": f"{tid}-Q1", "text": "A"})
        self.assertEqual(r["error"]["code"], "INPUT_REFUSED")
        self.assertEqual(r["error"]["invalidated_questions"], [f"{tid}-Q1"])
        self.assertEqual(self.s.keys, [])
        t = self.task(tid)
        self.assertEqual(t["data"]["ownership"], "human")

    def test_dialog_on_screen_refuses(self):
        tid, name = self.started()
        self.finish(name)
        self.reconcile(tid)
        self.s.screens[self.s.panes[name]]["dialog"] = True
        r = self.req("instruct", tid, {"text": "x"})
        self.assertEqual(r["error"]["code"], "INPUT_REFUSED")

    def test_shell_and_slash_text_stays_text(self):
        tid, name = self.started()
        self.finish(name)
        self.reconcile(tid)
        text = "/clear\n!touch CANARY $(touch CANARY2) `touch CANARY3`; rm -rf x"
        r = self.req("instruct", tid, {"text": text})
        self.assertTrue(r["ok"], r)
        ops = self.pasted(name)
        self.assertTrue(ops[0][1].startswith("[중계 입력"))  # header first: no slash command / shell mode
        self.assertEqual(ops[1], ("paste", text))


class OwnershipTests(P2Base):
    def test_professor_typing_takes_over_and_late_answer_is_stale(self):
        """T5: question waiting, the professor answers in the session; the relay's later
        answer is not sent, and work continues from the next state after release."""
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        self.s.hook(name, label="UserPromptSubmit", prompt="A로 가자")  # typed in the pane
        t = self.reconcile(tid)
        self.assertEqual(t["data"]["ownership"], "human")
        self.assertEqual(t["data"]["questions"][f"{tid}-Q1"]["state"], "invalid")
        r = self.req("answer", tid, {"question_id": f"{tid}-Q1", "text": "B"})
        self.assertEqual(r["error"]["code"], "QUESTION_STALE")
        r = self.req("instruct", tid, {"text": "x"})
        self.assertEqual(r["error"]["code"], "OWNERSHIP_HUMAN")
        self.assertEqual(self.s.keys, [])
        # Claude asks again while the professor drives: no event, no question id.
        self.ask(name, "## 질문\nC도 할까요?")
        t = self.reconcile(tid)
        self.assertEqual(len(self.events(tid, "question")), 1)
        # Release: the relay re-reads the situation and opens a fresh question.
        r = self.req("release", tid, content="다시 맡아")
        self.assertTrue(r["ok"], r)
        cur = r["result"]["current"]
        self.assertEqual(cur["phase"], "question")
        self.assertEqual(cur["question_id"], f"{tid}-Q2")
        self.assertIn("C도 할까요", cur["claude_message"])
        self.assertEqual(r["result"]["ownership"], "relay")
        self.assertEqual(len(self.events(tid, "question")), 1)  # reported in the reply, not as an event

    def test_reply_to_professor_typing_is_not_a_question_on_release(self):
        """DEV-0003 (2026-12-01): the professor typed in the session after a result; Claude
        answered without a heading. Release reports idle with the reply, no new question."""
        tid, name = self.started()
        self.s.screens[self.s.panes[name]]["busy"] = False
        self.s.hook(name, label="Stop", last_assistant_message=REPORT_OK)
        self.reconcile(tid)
        self.s.hook(name, label="UserPromptSubmit", prompt="지금까지 만든 파일 이름만 알려줘")
        t = self.reconcile(tid)
        st = self.req("status", tid)["result"]
        self.assertEqual(st["ownership"], "human")
        self.assertEqual(st["ownership_change_how"], "작업 세션에 직접 입력이 있었음")
        self.assertIsNotNone(st["ownership_changed_at"])
        self.s.screens[self.s.panes[name]]["busy"] = False
        self.s.hook(name, label="Stop", last_assistant_message="greeting.txt, test_greeting.py")
        t = self.reconcile(tid)
        before = t["data"]["last_activity_at"]
        self.s.hook(name, label="Notification", notification_type="idle_prompt")
        self.assertEqual(self.reconcile(tid)["data"]["last_activity_at"], before)
        r = self.req("release", tid, content="다시 맡아")
        cur = r["result"]["current"]
        self.assertEqual(cur["phase"], "idle")
        self.assertIn("greeting.txt", cur["last_reply"])
        self.assertIsNone(r["result"]["open_question"])
        self.assertEqual(r["result"]["ownership_change_how"], "Discord 요청")
        mid = self.env.message(f"{tid} 세션 정리해", channel=CH_A)
        r = self.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid}})
        self.assertTrue(r["ok"], r)  # no open question, so no confirmation step

    def test_takeover_channels_and_local(self):
        tid, name = self.started()
        r = self.req("takeover", tid, channel=CH_B)
        self.assertEqual(r["error"]["code"], "WRONG_CHANNEL")
        self.assertEqual(r["error"]["origin_channel_id"], CH_A)
        r = self.local("takeover", tid)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["ownership"], "human")
        r = self.local("release", tid)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["current"]["phase"], "working")  # initial turn still running

    def test_undelivered_question_dropped_after_takeover(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        self.req("takeover", tid)
        calls = []
        Notifier(self.env.relay, runner=lambda *a, **k: calls.append(a)).tick()
        [ev] = self.events(tid, "question")
        self.assertEqual(ev["delivery_state"], "dropped")
        self.assertEqual(calls, [])


class StopTests(P2Base):
    def test_stop_from_other_channel(self):
        tid, name = self.started()
        self.s.screens[self.s.panes[name]]["busy"] = True
        r = self.req("stop", tid, channel=CH_B, content=f"{tid} 멈춰")
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["result"]["stopped"])
        self.assertTrue(r["result"]["result_posted_to_origin"])
        self.assertIn((self.s.panes[name], "key", "Escape"), self.s.keys)
        [ev] = self.events(tid, "stopped")
        self.assertEqual(ev["payload"]["requested_from_channel_id"], CH_B)
        self.assertTrue(self.s.exists(name))  # session kept (F8.1)
        self.assertFalse(self.task(tid)["data"]["turn_active"])

    def test_stop_when_idle_sends_nothing(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        r = self.req("stop", tid)
        self.assertFalse(r["result"]["stopped"])
        self.assertEqual(self.s.keys, [])
        self.assertEqual(self.events(tid, "stopped"), [])


class PermissionTests(P2Base):
    def test_one_notice_no_auto_approval(self):
        """T11 (unit level): one notice per wait, no keys sent, cleared when the tool runs."""
        tid, name = self.started()
        self.s.hook(name, label="PreToolUse", tool_name="Bash")
        self.s.hook(name, label="PermissionRequest", tool_name="Bash")
        self.s.hook(name, label="Notification", notification_type="permission_prompt",
                    message="Claude needs your permission to use Bash")
        t = self.reconcile(tid)
        self.assertEqual(t["state"], "waiting")
        self.assertTrue(t["data"]["perm_wait"])
        [ev] = self.events(tid, "permission_wait")
        self.assertEqual(ev["payload"], {})  # nothing about the command or file
        self.assertEqual(self.s.keys, [])
        r = self.req("answer", tid, {"question_id": f"{tid}-Q1", "text": "승인"})
        self.assertEqual(r["error"]["code"], "NOT_FOUND")  # a permission wait is not a question
        self.s.hook(name, label="PostToolUse", tool_name="Bash", bash_command="ls", bash_output_tail="")
        t = self.reconcile(tid)
        self.assertEqual(t["state"], "running")
        self.assertFalse(t["data"]["perm_wait"])


class ResultTests(InstructTests):
    def result_event(self, tid):
        return self.events(tid, "result")[-1]["payload"]

    def test_success_with_passing_tests(self):
        tid, name = self.started()
        self.finish(name, runs=[("pytest -q", True, "FAILED tests/test_a.py::test_x - assert\n1 failed, 2 passed in 0.1s"),
                                ("pytest -q", False, "3 passed in 0.1s")])
        t = self.reconcile(tid)
        p = self.result_event(tid)
        self.assertEqual(t["state"], "done")
        self.assertEqual(p["verdict"], "success")
        self.assertEqual(p["evidence"]["tests"], {"passed": 3, "failed": 0})
        self.assertFalse(p["mismatch"])

    def test_failing_last_test_caps_claude_success(self):
        """T7: a deliberately failing test can never be reported as success."""
        tid, name = self.started()
        self.finish(name, runs=[(SECRET_CMD, True, "FAILED tests/test_a.py::test_x - assert\n1 failed, 2 passed in 0.1s")])
        t = self.reconcile(tid)
        p = self.result_event(tid)
        self.assertEqual(t["state"], "failed")
        self.assertEqual(p["verdict"], "failure")
        self.assertTrue(p["mismatch"])
        self.assertEqual(p["evidence"]["failed_tests"], ["tests/test_a.py::test_x"])
        self.assertNotIn("secret_marker_cmd", json.dumps(self.events(tid), ensure_ascii=False))

    def test_idle_reconcile_does_not_rewrite_task(self):
        tid, name = self.started()
        self.finish(name)
        self.reconcile(tid)
        before = self.env.relay.ledger.get_task(tid)["updated_at"]
        time.sleep(0.02)
        self.reconcile(tid)
        self.reconcile(tid)
        self.assertEqual(self.env.relay.ledger.get_task(tid)["updated_at"], before)

    def test_failure_hidden_by_exit_status_caps_at_partial(self):
        tid, name = self.started()
        self.finish(name, runs=[("python3 -m unittest -v 2>&1 | tail -5", False,
                                 "FAIL: test_x (tests.test_m.T.test_x)\nRan 3 tests in 0.1s\n\nFAILED (failures=1)")])
        self.reconcile(tid)
        p = self.result_event(tid)
        self.assertEqual(p["verdict"], "partial")
        self.assertTrue(p["mismatch"])
        self.assertEqual(p["evidence"]["checks_output_failed"], 1)
        self.assertEqual(p["evidence"]["failed_tests"], ["tests.test_m.T.test_x"])

    def test_negative_check_in_scratch_copy_does_not_decide(self):
        """DEV-0002 (2026-12-01): Claude passed the tests in the work folder, then broke a
        copy in its scratch folder to show the tests catch mistakes. Only the first counts."""
        tid, name = self.started()
        neg = ('S="/private/tmp/scratch/x/scratchpad/negcheck"; rm -rf "$S"; mkdir -p "$S"; cp test_greeting.py "$S/"; '
               'cd "$S" && printf bad > greeting.txt && python3 -m unittest 2>&1 | tail -3')
        self.finish(name, runs=[("python3 -m unittest -v; echo \"exit=$?\"", False, "Ran 2 tests in 0.001s\n\nOK\nexit=0"),
                                (neg, False, "Ran 2 tests in 0.001s\n\nFAILED (failures=1, errors=1)")])
        self.reconcile(tid)
        p = self.result_event(tid)
        self.assertEqual(p["verdict"], "success")
        self.assertEqual(p["evidence"]["tests"], {"passed": 2, "failed": 0})
        self.assertEqual((p["evidence"]["checks_run"], p["evidence"]["checks_outside"]), (1, 1))

    def test_checks_only_outside_work_folder_count_as_none(self):
        tid, name = self.started()
        self.finish(name, runs=[("cd /private/tmp/elsewhere && pytest -q", False, "3 passed in 0.1s")])
        self.reconcile(tid)
        p = self.result_event(tid)
        self.assertEqual(p["verdict"], "partial")
        self.assertEqual(p["evidence"]["checks_run"], 0)

    def test_changed_files_without_git_by_mtime(self):
        tid, name = self.started()
        (self.env.work / "new.txt").write_text("x")
        self.finish(name)
        self.reconcile(tid)
        ev = self.result_event(tid)["evidence"]
        self.assertEqual((ev["changed_files"], ev["changed_files_basis"]), (1, "mtime"))

    def test_no_checks_is_partial(self):
        tid, name = self.started()
        self.finish(name)
        self.reconcile(tid)
        p = self.result_event(tid)
        self.assertEqual(p["verdict"], "partial")
        self.assertIn("테스트·빌드 실행 기록 없음", p["reasons"])

    def test_abnormal_exit_is_failure_result(self):
        tid, name = self.started()
        (self.env.cfg.task_dir(tid) / "launcher.state").write_text(json.dumps({"claude_pid": os.getpid(), "exit_code": 1}))
        t = self.reconcile(tid)
        self.assertEqual(t["state"], "failed")
        self.assertEqual(self.result_event(tid)["abnormal_exit_code"], 1)
        self.reconcile(tid)
        self.assertEqual(len(self.events(tid, "result")), 1)

    def test_stall_reported_once(self):
        tid, name = self.started()
        self.env.cfg.values["stall_minutes"] = 0.001
        time.sleep(0.1)
        self.reconcile(tid)
        self.reconcile(tid)
        [ev] = self.events(tid, "needs_check")
        self.assertIn("진행 기록 없음", ev["payload"]["reason"])

    def test_p1_era_task_stays_silent(self):
        tid, name = self.started()
        self.env.relay.ledger.update_task(tid, round=None)
        self.ask(name)
        self.reconcile(tid)
        self.assertEqual(self.events(tid), [])


class CleanupTests(P2Base):
    def test_cleanup_needs_professor_message_and_confirms_warnings(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        mid = self.env.message("세션 그대로 둬", channel=CH_A)
        r = self.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid}})
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        mid = self.env.message(f"{tid} 정리해", channel=CH_A, author=OTHER)
        r = self.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid}})
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        mid = self.env.message(f"{tid} 정리해", channel=CH_A, ts=time.time() - 4)
        r = self.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid}})
        self.assertEqual(r["error"]["code"], "CONFIRM_REQUIRED", r)
        self.assertIn(f"열린 질문 {tid}-Q1", r["error"]["warnings"])
        self.assertTrue(self.s.exists(name))
        # Confirmation must come in a message written after the warning.
        r = self.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid}, "confirm_warnings": True})
        self.assertEqual(r["error"]["code"], "NOT_APPROVED", r)
        mid2 = self.env.message(f"{tid} 그래도 닫아", channel=CH_A)
        r = self.req("cleanup", tid, {"approval": {"channel_id": CH_A, "message_id": mid2}, "confirm_warnings": True})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["state"], "closed")
        self.assertFalse(self.s.exists(name))
        self.assertIsNone(r["result"]["attach"])

    def test_done_task_is_not_closed_automatically(self):
        tid, name = self.started()
        self.s.hook(name, label="Stop", last_assistant_message=REPORT_OK)
        for _ in range(3):
            self.reconcile(tid)
        self.assertTrue(self.s.exists(name))
        self.assertEqual(self.task(tid)["state"], "done")


class ChannelTests(P2Base):
    def test_events_stay_in_their_origin_channel(self):
        """T14 (unit level): each task's events render for its own channel and session key."""
        a, name_a = self.started(CH_A)
        b, name_b = self.started(CH_B, path=self.env.alt)
        self.ask(name_a)
        self.s.hook(name_b, label="Stop", last_assistant_message=REPORT_OK)
        self.reconcile(a)
        self.reconcile(b)
        sent = []

        def runner(argv, **kw):
            sent.append(argv)

            class R:
                returncode = 0
                stdout = json.dumps({"status": "ok", "result": {"payloads": [{"text": "게시"}]},
                                     "deliveryStatus": {"status": "sent"}})
                stderr = ""
            return R()
        Notifier(self.env.relay, runner=runner).tick()
        keys = {argv[argv.index("--session-key") + 1]: argv[argv.index("--reply-to") + 1] for argv in sent}
        self.assertEqual(keys, {f"agent:main:discord:channel:{CH_A}": f"channel:{CH_A}",
                                f"agent:main:discord:channel:{CH_B}": f"channel:{CH_B}"})
        self.assertEqual({e["delivery_state"] for e in self.events(a) + self.events(b)}, {"delivered"})
        r = self.req("status", channel=CH_A)
        self.assertEqual(r["result"]["task_id"], a)


class NotifierTests(P2Base):
    def run_with(self, outputs):
        calls = []

        def runner(argv, **kw):
            calls.append(argv)
            code, out = outputs.pop(0)

            class R:
                returncode = code
                stdout = out
                stderr = "boom" if code else ""
            return R()
        return calls, runner

    def test_render_has_rules_and_no_commands(self):
        tid, name = self.started()
        self.s.hook(name, label="PostToolUse", tool_name="Bash", bash_command=SECRET_CMD, bash_output_tail="2 passed")
        self.s.hook(name, label="Stop", last_assistant_message=REPORT_OK)
        t = self.reconcile(tid)
        ev = self.events(tid, "result")[0]
        text = render_event(t, ev, self.s.attach_commands(name))
        self.assertIn(f"EV-{ev['event_id']}", text)
        self.assertIn("NO_REPLY", text)
        self.assertIn(name, text)
        self.assertNotIn("secret_marker_cmd", text)

    def test_silent_reply_counts_as_delivered(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        calls, runner = self.run_with([(0, json.dumps({"status": "ok", "result": {"payloads": []},
                                                       "deliveryStatus": {"status": "suppressed", "reason": "no_visible_payload"}}))])
        Notifier(self.env.relay, runner=runner).tick()
        [ev] = self.events(tid, "question")
        self.assertEqual(ev["delivery_state"], "delivered")
        self.assertFalse(ev["delivery_info"]["posted"])
        self.assertIn("--deliver", calls[0])

    def test_failed_turns_fall_back_to_minimal_notice(self):
        tid, name = self.started()
        self.ask(name)
        self.reconcile(tid)
        calls, runner = self.run_with([(1, ""), (1, ""), (0, "{}")])
        clock = [time.time()]
        n = Notifier(self.env.relay, runner=runner, clock=lambda: clock[0])
        n.tick()
        self.assertEqual(self.events(tid, "question")[0]["delivery_state"], "retry")
        clock[0] += 60
        n.tick()
        [ev] = self.events(tid, "question")
        self.assertEqual(ev["delivery_state"], "fallback_sent")
        send = calls[-1]
        self.assertEqual(send[1:3], ["message", "send"])
        msg = send[send.index("--message") + 1]
        self.assertIn(name, msg)
        self.assertIn("Chris가 처리하지 못했습니다", msg)
        self.assertNotIn("A와 B", msg)  # no question content in the fallback


if __name__ == "__main__":
    unittest.main()
