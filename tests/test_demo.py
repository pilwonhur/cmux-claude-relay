"""The demo's wait loop must pick up hook records itself (no relayd watcher runs there)."""

import json
import time
import unittest

from helpers import Env

import demo_e2e


class DemoWaitTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    def _started(self):
        tid = self.env.propose()["result"]["task_id"]
        r = self.env.start(tid, f"{tid} 승인")
        self.assertEqual(r["result"]["state"], "running", r)
        return tid

    def _hook(self, tid, **rec):
        tdir = self.env.cfg.task_dir(tid)
        sid = json.loads((tdir / "launch.json").read_text())["claude_session_id"]
        with open(tdir / "events.jsonl", "a") as f:
            f.write(json.dumps({"t": time.time(), "session_id": sid, **rec}) + "\n")

    def test_turn_end_is_noticed(self):
        tid = self._started()
        self._hook(tid, label="Stop", last_assistant_message="## 최종 보고\n- 결과: 성공")
        t0 = time.time()
        demo_e2e.wait_for_turn(self.env.relay, tid, timeout=10, t0=t0, poll=0.05, log=lambda m: None)
        self.assertLess(time.time() - t0, 2)
        ends = [e for e in self.env.relay.ledger.list_events(tid) if e["kind"] == "turn_end"]
        self.assertEqual(len(ends), 1)

    def test_timeout_and_progress_notes(self):
        tid = self._started()
        notes = []
        demo_e2e.wait_for_turn(self.env.relay, tid, timeout=0.3, t0=time.time(), note_every=0.1, poll=0.05,
                               log=notes.append)
        self.assertTrue(any("작업 중" in n for n in notes), notes)
        self.assertIn("끝나지 않았습니다", notes[-1])

    def test_session_gone_stops_waiting(self):
        tid = self._started()
        self.env.sessions.close(self.env.cfg.session_name(tid))
        task = demo_e2e.wait_for_turn(self.env.relay, tid, timeout=10, t0=time.time(), poll=0.05, log=lambda m: None)
        self.assertEqual(task["state"], "needs_check")


if __name__ == "__main__":
    unittest.main()
