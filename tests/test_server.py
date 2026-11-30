"""Socket-level checks: token, task-session callers, peer pid (T9 parts)."""

import json
import os
import shutil
import socket
import threading
import unittest

from helpers import Env, make_config, short_tmpdir

from cmux_relay import server as srv
from cmux_relay.cli import send
from cmux_relay.config import Config


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        cfg = self.env.cfg
        srv.init(cfg, None, quiet=True)
        self.cfg = cfg
        self.server = srv._Server(str(cfg.socket_path), srv._Handler)
        self.server.relay = self.env.relay
        self.server.token = srv.read_token(cfg)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.env.cleanup()

    def test_ping_ok(self):
        r = send({"type": "ping"}, self.cfg)
        self.assertTrue(r["ok"], r)

    def test_wrong_token_rejected(self):
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(self.cfg.socket_path))
        s.sendall(json.dumps({"token": "nope", "request": {"type": "ping"}}).encode() + b"\n")
        with s.makefile() as f:
            r = json.loads(f.readline())
        s.close()
        self.assertEqual(r["error"]["code"], "UNAUTHORIZED")

    def test_peer_pid_is_ours(self):
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(self.cfg.socket_path))
        from cmux_relay.peer import peer_pid
        a, b = socket.socketpair(socket.AF_UNIX)
        self.assertEqual(peer_pid(a), os.getpid())
        s.close(); a.close(); b.close()

    def test_caller_inside_task_session_rejected(self):
        # Pretend our parent process is the local-tmux server: we are then "inside a task session".
        self.env.sessions.server_pid = lambda: os.getppid()
        r = send({"type": "ping"}, self.cfg)
        self.assertEqual(r["error"]["code"], "UNAUTHORIZED")
        self.assertIn("작업 세션", r["error"]["message"])

    def test_caller_context_recorded_for_observation(self):
        os.environ["OPENCLAW_SHELL"] = "exec"
        os.environ["OPENCLAW_GATEWAY_TOKEN"] = "do-not-log-me"
        try:
            r = send({"type": "ping"}, self.cfg)
        finally:
            del os.environ["OPENCLAW_SHELL"], os.environ["OPENCLAW_GATEWAY_TOKEN"]
        self.assertTrue(r["ok"], r)
        text = self.cfg.audit_path.read_text()
        self.assertNotIn("do-not-log-me", text)
        req = [json.loads(l) for l in text.splitlines() if json.loads(l)["kind"] == "request"][-1]
        client = req["caller"]["client_reported"]
        self.assertEqual(client["openclaw_env"]["OPENCLAW_SHELL"], "exec")
        self.assertEqual(client["openclaw_env"]["OPENCLAW_GATEWAY_TOKEN"], "<hidden>")
        self.assertEqual(client["cwd"], os.getcwd())
        self.assertTrue(req["caller"]["chain"][0].startswith(str(os.getpid())))

    def test_relay_unavailable(self):
        other = make_config(short_tmpdir("rlyx") / "state")
        srv.init(other, None, quiet=True)
        r = send({"type": "ping"}, other)
        self.assertEqual(r["error"]["code"], "RELAY_UNAVAILABLE")
        shutil.rmtree(other.state_dir.parent, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
