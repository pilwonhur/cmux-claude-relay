"""P3: non-interactive runs (T4, V10), the start queue (F3.4), continuing a run
interactively (F6.6), reboot handling (T13), stale sessions (F8.3), failure
recovery (T8), concurrent routing (T3), verify (T6) and audit rotation, at unit level."""

import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import CH_A, CH_B, PROF
from test_p2 import REPORT_OK, P2Base

from cmux_relay import handlers
from cmux_relay.handlers import Relay
from cmux_relay.ledger import AuditLog, Ledger
from cmux_relay.notify import Notifier

QUESTION = "PRD에 출력 형식이 없습니다.\n\n## 질문\n1. CSV\n2. JSON"


class P3Base(P2Base):
    def start_task(self, mode="interactive", path=None, channel=CH_A, expect="running"):
        tid = self.env.propose(channel=channel, path=path, mode=mode)["result"]["task_id"]
        r = self.env.start(tid, f"{tid} 승인", channel=channel)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["state"], expect, r)
        name = self.env.cfg.session_name(tid)
        if expect == "running":
            self.begin(tid)
        return tid, name

    def begin(self, tid):
        """The launcher's record and the first prompt hook, as a real start produces."""
        (self.env.cfg.task_dir(tid) / "launcher.state").write_text(json.dumps({"claude_pid": os.getpid()}))
        prompt = (self.env.cfg.task_dir(tid) / "prompt.txt").read_text()
        if prompt:
            self.s.hook(self.env.cfg.session_name(tid), label="UserPromptSubmit", prompt=prompt)
        self.reconcile(tid)

    def exit_run(self, tid, code=0, output=None):
        """claude -p exits: the launcher records the code and result.json holds the final JSON."""
        tdir = self.env.cfg.task_dir(tid)
        st = json.loads((tdir / "launcher.state").read_text())
        st.update(exit_code=code, ended_at=time.time())
        (tdir / "launcher.state").write_text(json.dumps(st))
        if output is not None:
            (tdir / "result.json").write_text(json.dumps(output))

    def watch(self):
        """One watcher pass (server._watcher)."""
        with self.env.relay.ledger.lock:
            for t in self.env.relay.ledger.list_tasks(handlers.OBSERVED_STATES):
                self.env.relay._reconcile(t)
            return self.env.relay.dequeue()


class NonInteractiveTests(P3Base):
    def test_launch_files_follow_prd_permission_rule(self):
        tid, name = self.start_task("noninteractive")
        tdir = self.env.cfg.task_dir(tid)
        launch = json.loads((tdir / "launch.json").read_text())
        self.assertEqual(launch["mode"], "noninteractive")
        self.assertIsNone(launch["permission_mode"])  # PRD §5.5: no --permission-mode by default
        prompt = (tdir / "prompt.txt").read_text()
        self.assertIn("비대화형", prompt)
        self.assertNotIn("{{", prompt)
        st = self.env.relay._status(self.task(tid))
        self.assertEqual(st["mode_label"], "비대화형")
        # The -p prompt arrives through UserPromptSubmit: not mistaken for the professor typing.
        self.assertEqual(self.task(tid)["data"]["ownership"], "relay")

    def test_permission_mode_from_config_only_for_noninteractive(self):
        """D14 = B: the configured mode goes to `-p` runs only; interactive starts never get it."""
        self.env.cfg.values["noninteractive_permission_mode"] = "auto"
        n, _ = self.start_task("noninteractive")
        i, _ = self.start_task("interactive", path=self.env.alt)
        ln = json.loads((self.env.cfg.task_dir(n) / "launch.json").read_text())
        li = json.loads((self.env.cfg.task_dir(i) / "launch.json").read_text())
        self.assertEqual((ln["permission_mode"], li["permission_mode"]), ("auto", None))

    def test_config_rejects_bypass_modes(self):
        import tempfile
        from cmux_relay.config import load_config
        for bad in ("bypassPermissions", "dontAsk", "plan", "AUTO"):
            with tempfile.TemporaryDirectory() as d:
                Path(d, "config.json").write_text(json.dumps({"noninteractive_permission_mode": bad}))
                with self.assertRaises(ValueError):
                    load_config(Path(d))
        with tempfile.TemporaryDirectory() as d:
            Path(d, "config.json").write_text(json.dumps({"noninteractive_permission_mode": "auto"}))
            self.assertEqual(load_config(Path(d))["noninteractive_permission_mode"], "auto")

    def test_prompt_carries_the_approved_prd_only_for_noninteractive(self):
        """V10: `claude -p` may not read a PRD outside the work folder, so the approved text goes
        into the prompt (no permission widened). Interactive prompts stay as before."""
        n, _ = self.start_task("noninteractive")
        i, _ = self.start_task("interactive", path=self.env.alt)
        np_ = (self.env.cfg.task_dir(n) / "prompt.txt").read_text()
        ip = (self.env.cfg.task_dir(i) / "prompt.txt").read_text()
        self.assertIn("===== PRD 원문 시작 =====\n# PRD\nhello.txt 를 만든다.\n===== PRD 원문 끝 =====", np_)
        self.assertNotIn("PRD 원문", ip)
        self.assertIn("\n\n작업을 마치면", ip)

    def test_prd_changed_just_before_launch_is_stale(self):
        tid = self.env.propose(mode="noninteractive")["result"]["task_id"]

        def changed(path, sha):
            raise handlers.taskfiles.PRDChanged("승인 뒤 PRD가 바뀜")
        with mock.patch.object(handlers.taskfiles, "approved_prd_text", changed):
            with mock.patch.object(handlers.pathcheck, "check_prd", lambda p, m: {"ok": True, "sha256": self.task(tid)["data"]["prd_sha256"]}):
                r = self.env.start(tid, f"{tid} 승인")
        self.assertEqual(r["error"]["code"], "APPROVAL_STALE", r)
        self.assertEqual(self.s.started, [])

    def test_result_waits_for_exit_and_counts_denied_tools(self):
        tid, name = self.start_task("noninteractive")
        self.s.hook(name, label="PermissionRequest", tool_name="Write")
        t = self.reconcile(tid)
        self.assertFalse(t["data"]["perm_wait"])
        self.assertEqual(self.events(tid, "permission_wait"), [])
        self.s.hook(name, label="PostToolUse", tool_name="Bash", bash_command="pytest -q", bash_failed=False,
                    bash_output_tail="3 passed in 0.1s")
        self.s.hook(name, label="Stop", last_assistant_message=REPORT_OK)
        t = self.reconcile(tid)
        self.assertEqual(t["state"], "running")  # result.json not written yet
        self.assertEqual(self.events(tid, "result"), [])
        work = str(self.env.work)
        self.exit_run(tid, 0, {"type": "result", "subtype": "success", "is_error": False, "num_turns": 4,
                               "result": REPORT_OK, "permission_denials": [
                                   {"tool_name": "Write", "tool_input": {"file_path": f"{work}/out.csv"}},
                                   {"tool_name": "Write", "tool_input": {"file_path": f"{work}/worklog/2026-12-01.md"}}]})
        t = self.reconcile(tid)
        self.assertEqual(t["state"], "done")
        p = self.events(tid, "result")[-1]["payload"]
        self.assertEqual(p["verdict"], "partial")
        self.assertTrue(p["mismatch"])
        self.assertEqual(p["permission_denied"], {"count": 1, "tools": ["Write"], "worklog_only": 1})
        self.assertEqual(p["evidence"]["tests"], {"passed": 3, "failed": 0})
        self.assertNotIn("out.csv", json.dumps(p, ensure_ascii=False))  # no file names to Discord (§5.7)
        self.assertEqual(len(self.events(tid, "result")), 1)
        self.reconcile(tid)
        self.assertEqual(len(self.events(tid, "result")), 1)

    def test_worklog_only_denial_keeps_success(self):
        tid, name = self.start_task("noninteractive")
        self.s.hook(name, label="PostToolUse", tool_name="Bash", bash_command="pytest -q", bash_failed=False,
                    bash_output_tail="3 passed in 0.1s")
        self.s.hook(name, label="Stop", last_assistant_message=REPORT_OK)
        self.reconcile(tid)
        self.exit_run(tid, 0, {"subtype": "success", "is_error": False, "permission_denials": [
            {"tool_name": "Write", "tool_input": {"file_path": f"{self.env.work}/worklog/x.md"}}]})
        self.reconcile(tid)
        self.assertEqual(self.events(tid, "result")[-1]["payload"]["verdict"], "success")

    def test_ending_with_question_is_partial_with_the_question(self):
        tid, name = self.start_task("noninteractive")
        self.s.hook(name, label="Stop", last_assistant_message=QUESTION)
        self.reconcile(tid)
        self.exit_run(tid, 0, {"subtype": "success", "is_error": False})
        t = self.reconcile(tid)
        p = self.events(tid, "result")[-1]["payload"]
        self.assertEqual((t["state"], p["verdict"], p["ended_with_question"]), ("done", "partial", True))
        self.assertIn("CSV", p["claude_message"])
        self.assertEqual(self.events(tid, "question"), [])  # nobody can answer a -p run

    def test_abnormal_exit_without_final_message_fails(self):
        tid, name = self.start_task("noninteractive")
        self.exit_run(tid, 1, {"subtype": "error_during_execution", "is_error": True})
        t = self.reconcile(tid)
        p = self.events(tid, "result")[-1]["payload"]
        self.assertEqual((t["state"], p["verdict"], p["claude_error"]), ("failed", "failure", "error_during_execution"))

    def test_interactive_only_requests_refused(self):
        tid, name = self.start_task("noninteractive")
        for rtype, body in (("instruct", {"text": "x"}), ("answer", {"question_id": f"{tid}-Q1", "text": "x"}),
                            ("takeover", {}), ("release", {})):
            r = self.req(rtype, tid, body)
            self.assertEqual(r["error"]["code"], "NONINTERACTIVE", (rtype, r))
        self.assertEqual(self.s.keys, [])

    def test_stop_sends_sigint_to_its_claude_only(self):
        tid, name = self.start_task("noninteractive")
        tdir = self.env.cfg.task_dir(tid)

        def fake_kill(pid, sig):
            self.assertEqual(pid, os.getpid())
            self.exit_run(tid, 130)
        with mock.patch.object(handlers.os, "kill", side_effect=fake_kill) as k:
            r = self.req("stop", tid, channel=CH_B, content=f"{tid} 멈춰")
        self.assertTrue(r["ok"], r)
        self.assertEqual(k.call_count, 1)
        self.assertTrue(r["result"]["stopped"])
        self.assertEqual(r["result"]["state"], "failed")
        self.assertEqual(self.events(tid, "result"), [])  # the stop reply/event says it; no second post
        self.assertEqual(len(self.events(tid, "stopped")), 1)
        self.assertTrue((tdir / "launcher.state").exists())


class ContinueTests(P3Base):
    def finished_run(self, path=None):
        tid, name = self.start_task("noninteractive", path=path)
        self.s.hook(name, label="Stop", last_assistant_message=QUESTION)
        self.reconcile(tid)
        self.exit_run(tid, 0, {"subtype": "success", "is_error": False})
        self.reconcile(tid)
        return tid

    def test_continue_reopens_same_claude_session_interactively(self):
        src = self.finished_run()
        sid = self.task(src)["data"]["claude_session_id"]
        origin = self.env.origin()
        r = self.env.call({"type": "propose", "request_id": f"discord:{origin['message_id']}", "origin": origin,
                           "body": {"continue_from": src}})
        self.assertTrue(r["ok"], r)
        new = r["result"]["task_id"]
        self.assertEqual((r["result"]["mode"], r["result"]["continue_from"]), ("interactive", src))
        self.assertEqual(r["result"]["conflicts"], [])
        r = self.env.start(new, f"{new} 승인")
        self.assertEqual(r["result"]["state"], "running", r)
        launch = json.loads((self.env.cfg.task_dir(new) / "launch.json").read_text())
        self.assertTrue(launch["resume"])
        self.assertEqual(launch["claude_session_id"], sid)
        self.assertEqual((self.env.cfg.task_dir(new) / "prompt.txt").read_text(), "")
        d = self.task(new)["data"]
        self.assertEqual((d["inputs"], d["wait_reason"]), ([], "다음 지시 대기"))
        self.assertEqual(self.task(src)["data"]["continued_by"], new)
        # Only once.
        origin = self.env.origin()
        r = self.env.call({"type": "propose", "request_id": f"discord:{origin['message_id']}", "origin": origin,
                           "body": {"continue_from": src}})
        self.assertEqual(r["error"]["code"], "BAD_STATE")

    def test_continue_needs_finished_noninteractive_task_in_this_channel(self):
        tid, _ = self.start_task("interactive")
        origin = self.env.origin()
        r = self.env.call({"type": "propose", "request_id": f"discord:{origin['message_id']}", "origin": origin,
                           "body": {"continue_from": tid}})
        self.assertEqual(r["error"]["code"], "BAD_STATE")
        src = self.finished_run(path=self.env.alt)
        origin = self.env.origin(channel=CH_B)
        r = self.env.call({"type": "propose", "request_id": f"discord:{origin['message_id']}", "origin": origin,
                           "body": {"continue_from": src}})
        self.assertEqual(r["error"]["code"], "WRONG_CHANNEL")


class QueueTests(P3Base):
    def setUp(self):
        super().setUp()
        self.env.cfg.values["max_active_tasks"] = 1

    def test_queued_task_starts_when_a_slot_frees(self):
        a, an = self.start_task()
        b, bn = self.start_task(path=self.env.alt, expect="queued")
        self.assertEqual(len(self.s.started), 1)
        self.assertIsNone(self.watch())  # A still running
        self.s.hook(an, label="Stop", last_assistant_message=REPORT_OK)
        self.assertEqual(self.watch(), b)  # A done -> B starts
        self.assertEqual(len(self.s.started), 2)
        self.watch()  # SessionStart folds: starting -> running
        t = self.task(b)
        self.assertEqual(t["state"], "running")
        ev = self.events(b, "queue_started")
        self.assertEqual(len(ev), 1)
        self.watch()
        self.assertEqual(len(self.events(b, "queue_started")), 1)

    def test_fifo_and_cancel(self):
        a, an = self.start_task()
        b, _ = self.start_task(path=self.env.alt, expect="queued")
        third = self.env.base / "third"
        third.mkdir()
        c, _ = self.start_task(path=third, expect="queued")
        self.assertEqual(self.env.relay._status(self.task(c))["queue_position"], 2)
        origin = self.env.origin()
        r = self.env.call({"type": "cancel", "request_id": f"discord:{origin['message_id']}", "task_id": b, "origin": origin})
        self.assertEqual(r["result"]["state"], "cancelled", r)
        self.s.hook(an, label="Stop", last_assistant_message=REPORT_OK)
        self.assertEqual(self.watch(), c)

    def test_prd_changed_while_queued_goes_back_to_approval(self):
        a, an = self.start_task()
        b, _ = self.start_task(path=self.env.alt, expect="queued")
        self.env.prd.write_text("# PRD\n바뀐 내용\n")
        self.s.hook(an, label="Stop", last_assistant_message=REPORT_OK)
        self.assertIsNone(self.watch())
        t = self.task(b)
        self.assertEqual((t["state"], t["data"]["wait_reason"]), ("proposed", "승인 뒤 PRD가 바뀜"))
        ev = self.events(b, "queue_failed")[-1]["payload"]
        self.assertTrue(ev["needs_approval"])
        self.assertEqual(len(self.s.started), 1)

    def test_approval_expiry_while_queued(self):
        a, an = self.start_task()
        b, _ = self.start_task(path=self.env.alt, expect="queued")
        d = self.task(b)["data"]
        d["approval"]["timestamp"] -= 25 * 3600
        self.env.relay.ledger.update_task(b, approval=d["approval"])
        self.s.hook(an, label="Stop", last_assistant_message=REPORT_OK)
        self.watch()
        self.assertEqual(self.task(b)["state"], "proposed")

    def test_no_dequeue_while_recovering(self):
        a, an = self.start_task()
        b, _ = self.start_task(path=self.env.alt, expect="queued")
        self.s.hook(an, label="Stop", last_assistant_message=REPORT_OK)
        self.env.relay.recovering = True
        self.assertIsNone(self.watch())
        self.env.relay.recovering = False
        self.assertEqual(self.watch(), b)


class RebootTests(P3Base):
    def new_relay(self, boot):
        cfg = self.env.cfg
        relay = Relay(cfg, Ledger(cfg.db_path), AuditLog(cfg.audit_path), self.s, fetch_message=self.env._fetch,
                      sleep=lambda s: None, boot_time=lambda: boot)
        self.addCleanup(relay.ledger.conn.close)
        return relay

    def test_reboot_marks_running_work_and_never_reruns(self):
        """T13: after a reboot running tasks become needs_check (with the reason), queued
        ones go back to approval, and nothing is started again."""
        self.env.cfg.values["max_active_tasks"] = 1
        self.new_relay(1000.0).recover()  # remembers the boot time
        a, an = self.start_task()
        b, _ = self.start_task(path=self.env.alt, expect="queued")
        started = len(self.s.started)
        self.s.live.clear()  # reboot: every tmux session is gone
        relay = self.new_relay(5000.0)
        relay.recover()
        t = relay.ledger.get_task(a)
        self.assertEqual(t["state"], "needs_check")
        self.assertEqual(t["data"]["wait_reason"], "Mac 재부팅으로 작업 세션이 사라짐")
        self.assertEqual(relay.ledger.get_task(b)["state"], "proposed")
        with relay.ledger.lock:
            relay.dequeue()
        self.assertEqual(len(self.s.started), started)
        kinds = [e["kind"] for e in relay.ledger.list_events(a) if e["delivery_state"] != "internal"]
        self.assertIn("needs_check", kinds)

    def test_relay_restart_without_reboot_keeps_running_task(self):
        """T8: restarting only the relay keeps a live task running; no extra session or input."""
        self.new_relay(1000.0).recover()
        a, an = self.start_task()
        relay = self.new_relay(1000.0)
        relay.recover()
        self.assertEqual(relay.ledger.get_task(a)["state"], "running")
        self.assertEqual(len(self.s.started), 1)
        self.assertEqual(self.s.keys, [])


class StaleSessionTests(P3Base):
    def test_stale_finished_session_reported_once_never_closed(self):
        tid, name = self.start_task()
        self.s.hook(name, label="Stop", last_assistant_message=REPORT_OK)
        self.reconcile(tid)
        self.env.relay.ledger.update_task(tid, last_activity_at=time.time() - 8 * 86400)
        with self.env.relay.ledger.lock:
            self.env.relay.housekeeping()
            self.env.relay.housekeeping()
        ev = self.events(tid, "stale_session")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["payload"]["idle_days"], 8)
        self.assertTrue(self.s.exists(name))  # F8.3: notify only


class RecoveryDeliveryTests(P3Base):
    def test_event_left_attempting_by_a_crash_is_delivered_after_restart(self):
        """T8: the relay died during a Chris turn; after restart the event goes out once
        (Chris drops repeats by event id)."""
        tid, name = self.start_task()
        self.ask(name)
        self.reconcile(tid)
        ev = self.events(tid, "question")[-1]
        self.env.relay.ledger.set_delivery(ev["event_id"], "attempting", attempts=1)
        calls = []

        def runner(argv, **kw):
            calls.append(argv[1])

            class R:
                returncode = 0
                stdout = json.dumps({"status": "ok", "result": {"payloads": []},
                                     "deliveryStatus": {"status": "suppressed"}})
                stderr = ""
            return R()
        n = Notifier(self.env.relay, runner=runner)
        n.tick()
        n.tick()
        self.assertEqual(calls, ["agent"])
        self.assertEqual(self.env.relay.ledger.get_event(ev["event_id"])["delivery_state"], "delivered")

    def test_question_answered_during_outage_is_not_reported(self):
        """T8: Discord/OpenClaw down when the question came; the professor answered in the
        session meanwhile. After reconnect the stale question is dropped, not posted."""
        tid, name = self.start_task()
        self.ask(name)
        self.reconcile(tid)
        down = lambda argv, **kw: (_ for _ in ()).throw(OSError("gateway down"))
        n = Notifier(self.env.relay, runner=down)
        n.tick()
        ev = self.events(tid, "question")[-1]
        self.assertEqual(self.env.relay.ledger.get_event(ev["event_id"])["delivery_state"], "retry")
        self.s.hook(name, label="UserPromptSubmit", prompt="1번으로 해")  # typed in the session
        self.reconcile(tid)
        self.env.relay.ledger.set_delivery(ev["event_id"], "retry", next_attempt_at=0)
        sent = []
        n2 = Notifier(self.env.relay, runner=lambda argv, **kw: sent.append(argv))
        n2.tick()
        self.assertEqual(sent, [])
        self.assertEqual(self.env.relay.ledger.get_event(ev["event_id"])["delivery_state"], "dropped")

    def test_resent_instruction_is_typed_once(self):
        """T8: Chris lost the response and sends the same request again: one input only."""
        tid, name = self.start_task()
        self.s.hook(name, label="Stop", last_assistant_message=REPORT_OK)
        self.reconcile(tid)
        mid = self.env.message("README도 고쳐")
        req = {"type": "instruct", "request_id": f"discord:{mid}", "task_id": tid, "body": {"text": "README도 고쳐 주세요."},
               "origin": {"kind": "discord", "channel_id": CH_A, "message_id": mid, "author_id": PROF}}
        r1 = self.env.call(req)
        r2 = self.env.call(req)
        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r2["replayed"])
        self.assertEqual(sum(1 for k in self.s.keys if k[1] == "paste"), 1)


class ConcurrencyTests(P3Base):
    def test_instruction_reaches_only_its_own_pane(self):
        """T3: two tasks at once; an instruction to A puts nothing into B."""
        a, an = self.start_task()
        b, bn = self.start_task(path=self.env.alt)
        for n in (an, bn):
            self.s.hook(n, label="Stop", last_assistant_message=REPORT_OK)
        self.reconcile(a)
        self.reconcile(b)
        r = self.req("instruct", a, {"text": "A만 고쳐"}, content="A만 고쳐")
        self.assertTrue(r["ok"], r)
        panes = {k[0] for k in self.s.keys}
        self.assertEqual(panes, {self.s.panes[an]})
        self.assertEqual(self.task(b)["data"]["inputs"][1:], [])


class VerifyAndAuditTests(P3Base):
    def test_verify_reports_binding_locally(self):
        tid, name = self.start_task()
        self.s.clients = lambda n: [{"tty": "/dev/ttys009", "term": "xterm-256color", "pid": "1"}]
        with mock.patch.object(handlers, "claude_processes", lambda sid: [{"pid": 42, "print_mode": False}]):
            r = self.env.call({"type": "verify", "request_id": "local:v", "task_id": tid, "origin": {"kind": "local"}},
                              via_gateway=False)
        self.assertTrue(r["ok"], r)
        res = r["result"]
        self.assertTrue(res["same_pane"])
        self.assertEqual(len(res["claude_processes"]), 1)
        self.assertEqual(len(res["attached_clients"]), 1)
        r = self.env.call({"type": "verify", "request_id": "discord:v", "task_id": tid, "origin": self.env.origin()})
        self.assertFalse(r["ok"])

    def test_audit_rotates_when_big(self):
        path = self.env.base / "a.jsonl"
        log = AuditLog(path, max_bytes=200)
        for i in range(10):
            log.write("x", n=i, pad="y" * 50)
        rotated = list(self.env.base.glob("a-*.jsonl"))
        self.assertTrue(rotated)
        self.assertLess(path.stat().st_size, 400)


class CheckDetectionTests(unittest.TestCase):
    """Claude often writes files and runs the tests in one multi-line Bash command
    (P3 demo, 2026-12-01). Only real command positions count."""

    MULTI = ("printf 'alpha\\n' > alpha.txt\ncat > test_alpha.py <<'EOF'\nimport unittest\n"
             "class T(unittest.TestCase):\n    def test(self): pass\nEOF\npython3 -m unittest -v")

    def test_command_positions_only(self):
        from cmux_relay.evidence import find_check
        w = "/w"
        cases = [
            (self.MULTI, ("python unittest", w)),
            ("cat > t.sh <<EOF\npytest -q\nEOF\necho done", None),
            ("git commit -m \"fix; make sure tests pass\"", None),
            ("git commit -m \"first line\nmake sure\npytest later\"", None),
            ("# run pytest later\necho hi", None),
            ("cd sub\npython3 -m pytest", ("python pytest", "/w/sub")),
            ("(cd /tmp/y && echo hi)\npytest", ("pytest", w)),
            ("for f in a b; do\n  pytest $f\ndone", ("pytest", w)),
            ("python3 -m pytest \\\n  -q tests/", ("python pytest", w)),
            ("cat <<-EOF > x\n\tpytest\n\tEOF\nnpm run build", ("npm run build", w)),
            ("echo $((1<<2)); cargo test", ("cargo test", w)),
            ("cat <<< 'pytest'; go test ./...", ("go test", w)),
            ("cat <<< 'x'\npytest", ("pytest", w)),
            ("echo \"don't\" # it's fine\npytest", ("pytest", w)),
            ("cd \"$(mktemp -d)\" && pytest", ("pytest", None)),
        ]
        for cmd, exp in cases:
            self.assertEqual(find_check(cmd, w), exp, cmd)

    def test_hook_keeps_command_lines_after_a_long_heredoc(self):
        import subprocess
        import sys
        import tempfile
        from cmux_relay import evidence
        from cmux_relay.config import PKG_DIR
        body = "\n".join(f"line {i} = 'x' * 40" for i in range(200))
        cmd = f"cat > big.py <<'EOF'\n{body}\nEOF\ncat <<< 'x'\necho $((1<<2))\npython3 -m unittest -v"
        with tempfile.TemporaryDirectory() as d:
            spool = os.path.join(d, "events.jsonl")
            payload = {"tool_name": "Bash", "tool_input": {"command": cmd},
                       "tool_response": {"stdout": "Ran 1 test\n\nOK", "stderr": ""}}
            subprocess.run([sys.executable, "-I", str(PKG_DIR / "hook.py"), spool, "PostToolUse"],
                           input=json.dumps(payload), text=True, check=True)
            rec = json.loads(open(spool).read())
        self.assertNotIn("line 5 =", rec["bash_command"])
        self.assertTrue(rec["bash_command"].endswith("python3 -m unittest -v"))
        self.assertEqual(evidence.find_check(rec["bash_command"], "/w"), ("python unittest", "/w"))
        # No terminator: nothing is dropped.
        from cmux_relay.hook import command_skeleton
        self.assertEqual(command_skeleton("echo '<<x'\npytest"), "echo '<<x'\npytest")

    def test_multiline_run_counts_as_evidence(self):
        from cmux_relay import evidence
        out = "test (test_alpha.T) ... ok\n\n----\nRan 1 test in 0.000s\n\nOK\n"
        ev = evidence.summarize([{"cmd": self.MULTI, "failed": False, "output": out, "cwd": "/w"}], [], None, "/w")
        self.assertEqual((ev["verdict_cap"], ev["tests"], ev["checks_run"]), ("success", {"passed": 1, "failed": 0}, 1))


if __name__ == "__main__":
    unittest.main()
