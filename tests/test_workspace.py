"""D12: Discord-origin calls must come from Chris's workspace (caller's real cwd)."""

import json
import os
import unittest

from helpers import Env

from cmux_relay import server as srv
from cmux_relay.handlers import _within


class WithinTests(unittest.TestCase):
    def test_component_wise(self):
        self.assertTrue(_within("/a/workspace", "/a/workspace"))
        self.assertTrue(_within("/a/workspace/tmp/relay", "/a/workspace"))
        self.assertFalse(_within("/a/workspace-other", "/a/workspace"))
        self.assertFalse(_within("/a", "/a/workspace"))
        self.assertFalse(_within(None, "/a/workspace"))


class ChrisWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.ws = self.env.base / "workspace"
        (self.ws / "tmp").mkdir(parents=True)
        self.other = self.env.base / "workspace-other"
        self.other.mkdir()
        self.env.cfg.values.update({"require_chris_workspace": True, "chris_workspace": str(self.ws)})

    def tearDown(self):
        self.env.cleanup()

    def _propose(self, cwd):
        origin = self.env.origin()
        body = {"project": "demo", "prd_path": str(self.env.prd), "mode": "interactive",
                "recommended_path": str(self.env.work)}
        return self.env.call({"type": "propose", "request_id": f"discord:{origin['message_id']}",
                              "origin": origin, "body": body}, cwd=cwd)

    def test_chris_workspace_accepted(self):
        self.assertTrue(self._propose(self.ws)["ok"])
        self.assertTrue(self._propose(self.ws / "tmp")["ok"])

    def test_other_assistant_rejected_and_audited(self):
        r = self._propose(self.other)
        self.assertEqual(r["error"]["code"], "UNAUTHORIZED", r)
        self.assertIn("Chris 작업 폴더", r["error"]["message"])
        self.assertEqual(r["error"]["caller_cwd"], str(self.other))
        self.assertIsNone(self.env.relay.ledger.get_task("DEV-0001"))  # nothing proposed
        audit = [json.loads(l) for l in self.env.cfg.audit_path.read_text().splitlines()]
        rej = [a for a in audit if a["kind"] == "auth_rejected"]
        self.assertEqual(len(rej), 1)
        self.assertEqual(rej[0]["reason"], "envelope")
        self.assertEqual(rej[0]["caller"]["cwd"], str(self.other))
        self.assertFalse(any(a["kind"] == "request" for a in audit))

    def test_unknown_cwd_rejected(self):
        self.assertEqual(self._propose(None)["error"]["code"], "UNAUTHORIZED")

    def test_local_requests_unaffected(self):
        r = self.env.call({"type": "list", "request_id": "local:x", "origin": {"kind": "local"}},
                          via_gateway=False, cwd=self.other)
        self.assertTrue(r["ok"], r)


class IdentifyCallerTests(unittest.TestCase):
    def test_reports_real_cwd(self):
        env = Env()
        try:
            import socket
            a, b = socket.socketpair(socket.AF_UNIX)
            caller = srv.identify_caller(a, env.relay)
            a.close(); b.close()
            self.assertEqual(caller["pid"], os.getpid())
            self.assertEqual(os.path.realpath(caller["cwd"]), os.path.realpath(os.getcwd()))
        finally:
            env.cleanup()


if __name__ == "__main__":
    unittest.main()
