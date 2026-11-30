"""Real cmux local-tmux + real launcher/hooks + fake Claude (T1 end to end, T9, T10).

Runs only with RELAY_INTEGRATION=1, because it creates `relaytest-DEV-####`
sessions on the shared local-tmux server (closed afterwards). Works from a cmux
terminal, plain tmux or SSH (no cmux socket capability needed).
"""

import json
import os
import shutil
import threading
import time
import unittest
from pathlib import Path

from helpers import CH_A, PROF, iso, make_config, short_tmpdir, snowflake

from cmux_relay import server as srv
from cmux_relay.cli import send
from cmux_relay.handlers import Relay
from cmux_relay.ledger import AuditLog, Ledger
from cmux_relay.sessions import LocalTmux

HERE = Path(__file__).resolve().parent
ENABLED = os.environ.get("RELAY_INTEGRATION") == "1"


def wait_for(pred, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.2)
    return None


@unittest.skipUnless(ENABLED, "set RELAY_INTEGRATION=1 (creates relaytest-* local-tmux sessions)")
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.base = short_tmpdir("rlyi")
        self.cfg = make_config(self.base / "state", claude_bin=str(HERE / "fake_claude.py"),
                               start_confirm_timeout_s=20)
        srv.init(self.cfg, None, quiet=True)
        self.messages = {}
        sessions = LocalTmux(self.cfg["cmux_bin"], self.cfg["tmux_bin"], self.cfg["local_tmux_socket"])
        self.relay = Relay(self.cfg, Ledger(self.cfg.db_path), AuditLog(self.cfg.audit_path), sessions,
                           fetch_message=lambda ch, mid: self.messages[mid])
        self.server = srv._Server(str(self.cfg.socket_path), srv._Handler)
        self.server.relay = self.relay
        self.server.token = srv.read_token(self.cfg)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.prd = self.base / "PRD.md"
        self.prd.write_text("# PRD\nhello.txt 를 만든다.\n")
        self.work = self.base / "work with space $(touch CANARY)"
        self.work.mkdir()
        self.started = []

    def tearDown(self):
        for name in self.started:
            self.relay.sessions.close(name)
        self.server.shutdown()
        self.server.server_close()
        self.relay.ledger.conn.close()
        shutil.rmtree(self.base, ignore_errors=True)

    def msg(self, content):
        ts = time.time()
        mid = snowflake(ts)
        self.messages[mid] = {"id": mid, "channel_id": CH_A, "author": {"id": PROF}, "content": content,
                              "timestamp": iso(ts), "edited_timestamp": None}
        return mid

    def req(self, rtype, task_id=None, body=None, mid=None):
        mid = mid or self.msg("요청")
        r = {"type": rtype, "request_id": f"discord:{mid}", "body": body or {},
             "origin": {"kind": "discord", "channel_id": CH_A, "message_id": mid, "author_id": PROF}}
        if task_id:
            r["task_id"] = task_id
        return send(r, self.cfg)

    def test_end_to_end_start_and_status(self):
        r = self.req("propose", body={"project": "demo", "prd_path": str(self.prd), "mode": "interactive",
                                      "recommended_path": str(self.work)})
        self.assertTrue(r["ok"], r)
        tid = r["result"]["task_id"]
        name = self.cfg.session_name(tid)
        self.assertFalse(self.relay.sessions.exists(name))  # T1: proposal starts nothing

        self.started.append(name)
        r = self.req("start", tid, body={"approval": {"channel_id": CH_A, "message_id": self.msg(f"{tid} 승인")}})
        self.assertTrue(r["ok"], r)
        # The fake Claude ends its first turn at once with a final report (P2: done).
        self.assertIn(r["result"]["state"], ("running", "done"), r)
        self.assertEqual(r["result"]["tmux_session"], name)
        self.assertTrue(self.relay.sessions.exists(name))

        tdir = self.cfg.task_dir(tid)
        fake = json.loads(wait_for(lambda: (tdir / "fake_claude.json").exists() and (tdir / "fake_claude.json").read_text()))
        self.assertEqual(fake["cwd"], str(self.work))
        self.assertEqual(fake["disallowed"], ["Bash(tmux *)", "Bash(cmux *)", "AskUserQuestion"])
        self.assertTrue(fake["prompt_head"].startswith("[중계 작업"))
        self.assertEqual(fake["env_cmux"], [], "task session must not inherit cmux socket access")

        # T9: same-user process inside the task session, holding the token, is refused.
        probe = json.loads(wait_for(lambda: (tdir / "fake_probe.json").exists() and (tdir / "fake_probe.json").read_text()))
        self.assertEqual(probe.get("error", {}).get("code"), "UNAUTHORIZED", probe)
        audit = [json.loads(l) for l in self.cfg.audit_path.read_text().splitlines()]
        rejected = [a for a in audit if a["kind"] == "auth_rejected"]
        self.assertEqual([a["reason"] for a in rejected], ["task_session"], rejected)
        self.assertEqual(rejected[0]["caller"]["pid"], fake["pid"])

        # T10: the odd folder name stayed data.
        self.assertTrue((self.work / "hello.txt").exists())
        self.assertFalse((self.base / "CANARY").exists())
        self.assertFalse(Path("CANARY").exists())
        self.assertFalse((self.work / "CANARY").exists())

        # Same-session status (P1 exit criterion) via the local path.
        st = send({"type": "status", "request_id": "local:s1", "task_id": tid, "origin": {"kind": "local"}}, self.cfg)
        self.assertEqual(st["result"]["state"], "done", st)
        kinds = [e["kind"] for e in self.relay.ledger.list_events(tid)]
        self.assertIn("turn_end", kinds)
        self.assertIn("result", kinds)  # final result candidate recorded for Chris

        # Claude exits abnormally -> failed with the exit code; the launcher keeps the pane (no shell fallback).
        (tdir / "quit").write_text("3")
        self.assertTrue(wait_for(lambda: "exit_code" in json.loads((tdir / "launcher.state").read_text())))
        st = send({"type": "status", "request_id": "local:s2", "task_id": tid, "origin": {"kind": "local"}}, self.cfg)
        self.assertEqual(st["result"]["state"], "failed", st)
        self.assertIn("exit 3", st["result"]["wait_reason"])
        self.assertTrue(self.relay.sessions.exists(name))

    def test_restart_recovery(self):
        r = self.req("propose", body={"project": "demo", "prd_path": str(self.prd), "mode": "interactive",
                                      "recommended_path": str(self.work)})
        tid = r["result"]["task_id"]
        self.started.append(self.cfg.session_name(tid))
        self.req("start", tid, body={"approval": {"channel_id": CH_A, "message_id": self.msg(f"{tid} 승인")}})
        # New relay instance on the same ledger (as after a relayd restart).
        relay2 = Relay(self.cfg, Ledger(self.cfg.db_path), AuditLog(self.cfg.audit_path), self.relay.sessions,
                       fetch_message=lambda ch, mid: self.messages[mid])
        report = relay2.recover()
        self.assertEqual(report, [{"task_id": tid, "before": "done", "after": "done"}])
        relay2.sessions.close(self.cfg.session_name(tid))
        report = relay2.recover()
        self.assertEqual(report[0]["after"], "done")  # a finished round stays done; the session is marked gone
        self.assertTrue(relay2.ledger.get_task(tid)["data"]["session_gone"])
        relay2.ledger.conn.close()


if __name__ == "__main__":
    unittest.main()
