"""P1 acceptance tests at the relay level (T1, T2, T3-idempotency, T10, T14 parts)."""

import json
import os
import unittest
from pathlib import Path

from helpers import CH_A, CH_B, OTHER, Env


class RelayP1Tests(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    # T1 승인 게이트 -----------------------------------------------------------
    def test_propose_creates_no_session(self):
        r = self.env.propose()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["task_id"], "DEV-0001")
        self.assertEqual(r["result"]["state"], "proposed")
        self.assertEqual(self.env.sessions.started, [])
        self.assertEqual(r["result"]["planned_tmux_session"], "relaytest-DEV-0001")

    def test_start_with_changed_path_runs_there(self):
        self.env.propose()
        r = self.env.start("DEV-0001", f"DEV-0001 추천 폴더 말고 {self.env.alt} 에서 진행해", final_path=self.env.alt)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["state"], "running")
        name, cwd, argv = self.env.sessions.started[0]
        self.assertEqual(cwd, str(self.env.alt))
        self.assertNotEqual(cwd, str(self.env.work))
        launch = json.loads((self.env.cfg.task_dir("DEV-0001") / "launch.json").read_text())
        self.assertEqual(launch["cwd"], str(self.env.alt))
        self.assertEqual(r["result"]["tmux_session"], "relaytest-DEV-0001")
        self.assertIn("relaytest-DEV-0001", r["result"]["attach"]["ssh"])

    def test_changed_path_must_be_in_message(self):
        self.env.propose()
        r = self.env.start("DEV-0001", "DEV-0001 승인", final_path=self.env.alt)
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        self.assertEqual(self.env.sessions.started, [])

    def test_numberless_approval_with_two_pending_in_channel(self):
        self.env.propose()
        self.env.propose(path=self.env.alt)
        r = self.env.start("DEV-0001", "승인")
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        self.assertIn("작업 번호", r["error"]["message"])
        self.assertEqual(self.env.sessions.started, [])

    def test_numberless_approval_single_pending_ok(self):
        self.env.propose()
        r = self.env.start("DEV-0001", "좋아, 승인")
        self.assertTrue(r["ok"], r)

    def test_approval_rules(self):
        cases = [
            ({"author": OTHER}, "작성자"),
            ({"edited": True}, "수정"),
            ({"approval_text": "DEV-0001 보류"}, "거부"),
            ({"approval_text": "DEV-0001 음..."}, "승인 표현"),
        ]
        for i, (kw, needle) in enumerate(cases):
            with self.subTest(i=i):
                env = Env()
                try:
                    env.propose()
                    text = kw.pop("approval_text", "DEV-0001 승인")
                    r = env.start("DEV-0001", text, **kw)
                    self.assertEqual(r["error"]["code"], "NOT_APPROVED", r)
                    self.assertIn(needle, r["error"]["message"])
                    self.assertEqual(env.sessions.started, [])
                finally:
                    env.cleanup()

    def test_other_assistant_cannot_approve_in_shared_channel(self):
        self.env.propose()
        r = self.env.start("DEV-0001", "DEV-0001 승인", author=OTHER)
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")

    # T2 승인 뒤 변경 -------------------------------------------------------
    def test_prd_changed_after_proposal(self):
        self.env.propose()
        self.env.prd.write_text("# PRD\n한 줄 바뀜\n")
        r = self.env.start("DEV-0001", "DEV-0001 승인")
        self.assertEqual(r["error"]["code"], "APPROVAL_STALE")
        self.assertEqual(self.env.sessions.started, [])

    def test_folder_renamed_after_proposal(self):
        self.env.propose()
        os.rename(self.env.work, str(self.env.work) + "-renamed")
        r = self.env.start("DEV-0001", "DEV-0001 승인")
        self.assertEqual(r["error"]["code"], "PATH_INVALID")
        self.assertEqual(self.env.sessions.started, [])

    # T3 멱등 ----------------------------------------------------------------
    def test_same_start_request_twice_runs_once(self):
        self.env.propose()
        r1 = self.env.start("DEV-0001", "DEV-0001 승인", request_id="discord:999")
        r2 = self.env.start("DEV-0001", "DEV-0001 승인", request_id="discord:999")
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["replayed"])
        self.assertEqual(len(self.env.sessions.started), 1)

    def test_new_start_request_for_started_task(self):
        self.env.propose()
        self.env.start("DEV-0001", "DEV-0001 승인")
        r = self.env.start("DEV-0001", "DEV-0001 승인 다시")
        self.assertEqual(r["error"]["code"], "ALREADY_STARTED")
        self.assertEqual(len(self.env.sessions.started), 1)

    def test_same_propose_twice_one_task(self):
        origin = self.env.origin()
        req = {"type": "propose", "request_id": "discord:42", "origin": origin,
               "body": {"project": "p", "prd_path": str(self.env.prd), "mode": "interactive",
                        "recommended_path": str(self.env.work)}}
        self.env.call(req)
        r = self.env.call(req)
        self.assertTrue(r["replayed"])
        self.assertEqual(len(self.env.relay.ledger.list_tasks()), 1)

    # 채널 규칙 (§5.6.4, T14 일부) -------------------------------------------
    def test_wrong_channel_is_redirected(self):
        self.env.propose(channel=CH_A)
        r = self.env.start("DEV-0001", "DEV-0001 승인", channel=CH_B)
        self.assertEqual(r["error"]["code"], "WRONG_CHANNEL")
        self.assertEqual(r["error"]["origin_channel_id"], CH_A)
        origin = self.env.origin(CH_B)
        r = self.env.call({"type": "status", "request_id": "discord:1", "task_id": "DEV-0001", "origin": origin})
        self.assertEqual(r["error"]["code"], "WRONG_CHANNEL")

    def test_numberless_status_is_scoped_to_channel(self):
        self.env.propose(channel=CH_A)
        self.env.propose(channel=CH_B, path=self.env.alt)
        r = self.env.call({"type": "status", "request_id": "discord:s1", "origin": self.env.origin(CH_A)})
        self.assertEqual(r["result"]["task_id"], "DEV-0001")
        r = self.env.call({"type": "status", "request_id": "discord:s2", "origin": self.env.origin(CH_B)})
        self.assertEqual(r["result"]["task_id"], "DEV-0002")

    def test_list_from_any_channel(self):
        self.env.propose(channel=CH_A)
        r = self.env.call({"type": "list", "request_id": "discord:l1", "origin": self.env.origin(CH_B)})
        self.assertEqual(r["result"]["tasks"][0]["origin_channel_id"], CH_A)

    # 권한 등급 ----------------------------------------------------------------
    def test_local_origin_cannot_propose_or_start(self):
        r = self.env.call({"type": "propose", "request_id": "local:1", "origin": {"kind": "local"},
                           "body": {"project": "p", "prd_path": str(self.env.prd), "mode": "interactive",
                                    "recommended_path": str(self.env.work)}})
        self.assertEqual(r["error"]["code"], "UNAUTHORIZED")

    def test_gateway_caller_cannot_claim_local(self):
        r = self.env.call({"type": "list", "request_id": "local:x", "origin": {"kind": "local"}}, via_gateway=True)
        self.assertEqual(r["error"]["code"], "UNAUTHORIZED")
        r = self.env.call({"type": "list", "request_id": "local:y", "origin": {"kind": "local"}}, via_gateway=False)
        self.assertTrue(r["ok"], r)

    def test_discord_origin_requires_gateway_when_configured(self):
        self.env.cfg.values["require_gateway_ancestor"] = True
        origin = self.env.origin()
        r = self.env.call({"type": "status", "request_id": "discord:g", "origin": origin}, via_gateway=False)
        self.assertEqual(r["error"]["code"], "UNAUTHORIZED")

    def test_unknown_request_and_noninteractive_start(self):
        r = self.env.call({"type": "frobnicate", "request_id": "x", "origin": self.env.origin()})
        self.assertEqual(r["error"]["code"], "BAD_REQUEST")
        tid = self.env.propose(mode="noninteractive")["result"]["task_id"]
        r = self.env.start(tid, f"{tid} 승인")  # P3: non-interactive runs start like interactive ones
        self.assertEqual(r["result"]["mode_label"], "비대화형", r)
        self.assertEqual(r["result"]["state"], "running")

    # 경로 검사 ---------------------------------------------------------------
    def test_broad_paths_rejected(self):
        for p in ("/", os.path.expanduser("~"), "/usr/local", "/System"):
            with self.subTest(p=p):
                r = self.env.propose(path=p)
                self.assertFalse(r["result"]["path_check"]["ok"], p)

    def test_missing_folder_not_created_without_flag(self):
        missing = self.env.base / "new-project"
        r = self.env.propose(path=missing)
        self.assertFalse(r["result"]["path_check"]["ok"])
        r = self.env.start("DEV-0001", f"DEV-0001 승인")
        self.assertEqual(r["error"]["code"], "PATH_INVALID")
        self.assertFalse(missing.exists())

    def test_folder_created_only_when_flagged(self):
        newp = self.env.base / "new-project"
        r = self.env.propose(path=newp, create_dir=True)
        self.assertTrue(r["result"]["path_check"]["will_create"])
        self.assertFalse(newp.exists())
        r = self.env.start("DEV-0001", "DEV-0001 승인")
        self.assertTrue(r["ok"], r)
        self.assertTrue(newp.is_dir())

    def test_repo_conflict(self):
        self.env.propose()
        self.env.start("DEV-0001", "DEV-0001 승인")
        self.env.propose()
        r = self.env.start("DEV-0002", "DEV-0002 승인")
        self.assertEqual(r["error"]["code"], "REPO_CONFLICT")

    def test_over_limit_start_is_queued(self):
        """F3.4 (P3): approved work over the limit waits in the queue instead of LIMIT_REACHED."""
        self.env.cfg.values["max_active_tasks"] = 1
        self.env.propose()
        self.env.start("DEV-0001", "DEV-0001 승인")
        self.env.propose(path=self.env.alt)
        r = self.env.start("DEV-0002", "DEV-0002 승인")
        self.assertEqual(r["result"]["state"], "queued", r)
        self.assertEqual(r["result"]["queue_position"], 1)
        self.assertEqual(len(self.env.sessions.started), 1)

    # 시작 확인 실패 -------------------------------------------------------------
    def test_unconfirmed_start_becomes_needs_check(self):
        self.env.sessions.emit_session_start = False
        self.env.propose()
        r = self.env.start("DEV-0001", "DEV-0001 승인")
        self.assertEqual(r["result"]["state"], "needs_check")
        self.assertIn("확인하지 못함", r["result"]["wait_reason"])

    def test_session_disappears_becomes_needs_check(self):
        self.env.propose()
        self.env.start("DEV-0001", "DEV-0001 승인")
        self.env.sessions.live.clear()
        r = self.env.call({"type": "status", "request_id": "discord:x", "task_id": "DEV-0001",
                           "origin": self.env.origin()})
        self.assertEqual(r["result"]["state"], "needs_check")

    # T10 주입 안전 (단위 수준) ---------------------------------------------------
    def test_injection_text_stays_data(self):
        weird = self.env.base / "w$(touch CANARY);`touch CANARY2`"
        weird.mkdir()
        r = self.env.propose(path=weird, reason="$(touch CANARY3); rm -rf ~", project="p; touch CANARY4")
        self.assertTrue(r["ok"], r)
        r = self.env.start("DEV-0001", f"DEV-0001 승인")
        self.assertTrue(r["ok"], r)
        name, cwd, argv = self.env.sessions.started[0]
        # Session command = fixed launcher + state dir + validated task id only.
        self.assertEqual(argv[-1], "DEV-0001")
        self.assertTrue(argv[2].endswith("launcher.py"))
        self.assertNotIn("touch", " ".join(argv))
        prompt = (self.env.cfg.task_dir("DEV-0001") / "prompt.txt").read_text()
        self.assertIn("w$(touch CANARY)", prompt)  # literal text, not executed
        for c in ("CANARY", "CANARY2", "CANARY3", "CANARY4"):
            self.assertFalse((self.env.base / c).exists())

    def test_status_never_contains_commands(self):
        self.env.propose()
        self.env.start("DEV-0001", "DEV-0001 승인")
        task = self.env.relay.ledger.get_task("DEV-0001")
        with open(task["data"]["spool"], "a") as f:
            f.write(json.dumps({"label": "PostToolUse", "t": 1, "session_id": task["data"]["claude_session_id"],
                                "tool_name": "Bash", "bash_command": "rm -rf build"}) + "\n")
        r = self.env.call({"type": "status", "request_id": "discord:st", "task_id": "DEV-0001",
                           "origin": self.env.origin()})
        self.assertNotIn("rm -rf", json.dumps(r, ensure_ascii=False))
        kinds = [e["kind"] for e in self.env.relay.ledger.list_events("DEV-0001")]
        self.assertIn("bash", kinds)  # kept internally as evidence

    def test_audit_written_before_session(self):
        self.env.propose()
        self.env.start("DEV-0001", "DEV-0001 승인")
        kinds = [json.loads(l)["kind"] for l in self.env.cfg.audit_path.read_text().splitlines()]
        self.assertLess(kinds.index("start_intent"), kinds.index("session_started"))



class ApprovalTextTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.spaced = self.env.base / "My Documents" / "proj"
        self.spaced.mkdir(parents=True)

    def tearDown(self):
        self.env.cleanup()

    def test_changed_path_with_space_accepted(self):
        self.env.propose()
        r = self.env.start("DEV-0001", f"DEV-0001 경로 {self.spaced}", final_path=self.spaced)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.env.sessions.started[0][1], str(self.spaced))

    def test_recommended_path_with_space_in_backticks(self):
        self.env.propose(path=self.spaced)
        r = self.env.start("DEV-0001", f"DEV-0001 `{self.spaced}` 그대로 승인")
        self.assertTrue(r["ok"], r)

    def test_two_paths_rejected(self):
        self.env.propose()
        r = self.env.start("DEV-0001", f"DEV-0001 {self.env.work} 말고 {self.env.alt} 에서", final_path=self.env.alt)
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        self.assertIn("여러 개", r["error"]["message"])

    def test_prefix_of_longer_path_is_not_a_match(self):
        longer = Path(str(self.env.alt) + "-old")
        self.env.propose()
        r = self.env.start("DEV-0001", f"DEV-0001 경로 {longer}", final_path=self.env.alt)
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")

    def test_other_task_number_rejected_even_if_single_pending(self):
        self.env.propose()
        r = self.env.start("DEV-0001", "DEV-0002 승인")
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        self.assertIn("작업 번호가 다름", r["error"]["message"])

    def test_task_number_prefix_does_not_match(self):
        self.env.propose()
        r = self.env.start("DEV-0001", "DEV-00012 승인")
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")

    def test_tilde_form(self):
        from cmux_relay.approval import mentions_path, path_forms
        home = os.path.expanduser("~")
        forms = path_forms(home + "/Cloud/My Documents/Project/x")
        self.assertTrue(mentions_path("DEV-0001 경로 ~/Cloud/My Documents/Project/x 로", forms))
        self.assertTrue(mentions_path("경로: ~/Cloud/My Documents/Project/x/.", forms))
        self.assertFalse(mentions_path("~/Cloud/My Documents/Project/xy", forms))

    def test_old_approval_before_proposal_rejected(self):
        import time as _t
        old_mid = self.env.message("좋아", ts=_t.time() - 3600)
        self.env.propose()
        r = self.env.call({"type": "start", "request_id": "discord:old", "task_id": "DEV-0001",
                           "origin": self.env.origin(),
                           "body": {"approval": {"channel_id": CH_A, "message_id": old_mid}}})
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")
        self.assertIn("제안보다 앞섬", r["error"]["message"])

    def test_origin_message_naming_path_counts_as_approval(self):
        mid = self.env.message(f"이 PRD로 {self.env.work} 에서 개발 시작해")
        origin = self.env.origin(message_id=mid)
        self.env.call({"type": "propose", "request_id": f"discord:{mid}", "origin": origin,
                       "body": {"project": "p", "prd_path": str(self.env.prd), "mode": "interactive",
                                "recommended_path": str(self.env.work)}})
        r = self.env.call({"type": "start", "request_id": "discord:s-origin", "task_id": "DEV-0001",
                           "origin": origin, "body": {"approval": {"channel_id": CH_A, "message_id": mid}}})
        self.assertTrue(r["ok"], r)

    def test_approval_message_cannot_be_reused(self):
        self.env.propose()
        mid = self.env.message("승인")
        r1 = self.env.call({"type": "start", "request_id": "discord:r1", "task_id": "DEV-0001",
                            "origin": self.env.origin(), "body": {"approval": {"channel_id": CH_A, "message_id": mid}}})
        self.assertTrue(r1["ok"], r1)
        self.env.propose(path=self.env.alt)
        r2 = self.env.call({"type": "start", "request_id": "discord:r2", "task_id": "DEV-0002",
                            "origin": self.env.origin(), "body": {"approval": {"channel_id": CH_A, "message_id": mid}}})
        self.assertEqual(r2["error"]["code"], "NOT_APPROVED")
        self.assertIn("이미 DEV-0001", r2["error"]["message"])

    def test_path_in_message_but_strong_negative(self):
        self.env.propose()
        r = self.env.start("DEV-0001", f"DEV-0001 {self.env.alt} 보류", final_path=self.env.alt)
        self.assertEqual(r["error"]["code"], "NOT_APPROVED")


if __name__ == "__main__":
    unittest.main()
