"""Locale and binary resolution for running the relay outside a cmux terminal."""

import os
import unittest

import helpers  # noqa: F401  (puts the project root on sys.path)
from cmux_relay.approval import _bin_dir_env
from cmux_relay.config import BIN_FALLBACKS, resolve_bin
from cmux_relay.sessions import utf8_env


class Utf8EnvTests(unittest.TestCase):
    def test_keeps_existing_utf8(self):
        for env in ({"LANG": "ko_KR.UTF-8"}, {"LANG": "C.UTF-8"}, {"LC_CTYPE": "UTF-8"}, {"LC_ALL": "en_US.utf8"}):
            self.assertEqual(utf8_env(env), env)

    def test_adds_utf8_when_missing(self):
        self.assertEqual(utf8_env({"HOME": "/x"}), {"HOME": "/x", "LANG": "en_US.UTF-8"})

    def test_non_utf8_override_removed(self):
        env = utf8_env({"LANG": "ko_KR.UTF-8", "LC_ALL": "C", "LC_CTYPE": "C"})
        self.assertNotIn("LC_ALL", env)
        self.assertNotIn("LC_CTYPE", env)
        self.assertEqual(env["LANG"], "en_US.UTF-8")

    def test_does_not_mutate_input(self):
        base = {"LC_ALL": "C"}
        utf8_env(base)
        self.assertEqual(base, {"LC_ALL": "C"})


class ResolveBinTests(unittest.TestCase):
    def test_fallback_when_not_on_path(self):
        old = os.environ.get("PATH")
        os.environ["PATH"] = "/nonexistent"
        try:
            self.assertEqual(resolve_bin("sh", ("/bin/sh",)), "/bin/sh")
            self.assertEqual(resolve_bin("no-such-tool-xyz", ("/no/such",)), "no-such-tool-xyz")
        finally:
            os.environ["PATH"] = old

    def test_cmux_known_location(self):
        name, fallbacks = BIN_FALLBACKS["cmux_bin"]
        self.assertEqual(name, "cmux")
        self.assertIn("/Applications/cmux.app/Contents/Resources/bin/cmux", fallbacks)


    def test_openclaw_known_location(self):
        name, fallbacks = BIN_FALLBACKS["openclaw_bin"]
        self.assertEqual(name, "openclaw")
        self.assertIn("/opt/homebrew/bin/openclaw", fallbacks)


class BinDirEnvTests(unittest.TestCase):
    def test_prepends_binary_dir_once(self):
        old = os.environ.get("PATH")
        os.environ["PATH"] = "/usr/bin:/bin"
        try:
            self.assertEqual(_bin_dir_env("/opt/homebrew/bin/openclaw")["PATH"], "/opt/homebrew/bin:/usr/bin:/bin")
            self.assertEqual(_bin_dir_env("/usr/bin/true")["PATH"], "/usr/bin:/bin")
        finally:
            os.environ["PATH"] = old


if __name__ == "__main__":
    unittest.main()
