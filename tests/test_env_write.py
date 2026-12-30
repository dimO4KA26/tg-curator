# -*- coding: utf-8 -*-
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from curator import config


class WriteEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / ".env"

    def test_replaces_removes_and_keeps_the_rest(self):
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.write("# комментарий\nA=1\nB=old\r\nC=3\n")        # CRLF, как получается после Windows
        config.write_env(self.path, {"B": "new", "D": "4", "C": ""})
        self.assertEqual(self.path.read_text(encoding="utf-8").splitlines(), ["# комментарий", "A=1", "B=new", "D=4"])
        self.assertNotIn(b"\r", self.path.read_bytes())           # переносы всегда LF
        self.assertTrue(self.path.read_bytes().endswith(b"\n"))

    def test_creates_private_file(self):
        config.write_env(self.path, {"X": "1"})
        self.assertEqual(self.path.read_text(encoding="utf-8"), "X=1\n")
        if os.name != "nt":                                       # права проверяет только POSIX
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_rejects_values_that_break_the_format(self):
        with self.assertRaises(config.ConfigError):
            config.write_env(self.path, {"A": "1\nB=2"})
        self.assertFalse(self.path.exists())

    def test_roundtrip_with_load_env(self):
        config.write_env(self.path, {"TELEGRAM_API_HASH": "abc", "PHONE": "+79991234567"})
        with mock.patch.dict(os.environ, {}, clear=True):
            config.load_env(self.path)
            self.assertEqual(os.environ["PHONE"], "+79991234567")


if __name__ == "__main__":
    unittest.main()
