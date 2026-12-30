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

    def test_keeps_600_and_leaves_no_temp_files(self):
        config.write_env(self.path, {"A": "1"})
        config.write_env(self.path, {"A": "2"})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [".env"])

    def test_replace_failure_keeps_old_env_and_no_temp(self):
        self.path.write_text("A=1\n", encoding="utf-8")
        self.path.chmod(0o644)
        with mock.patch("curator.config.os.replace", side_effect=OSError("диск переполнен")):
            with self.assertRaises(OSError):
                config.write_env(self.path, {"A": "2"})
        self.assertEqual(self.path.read_text(encoding="utf-8"), "A=1\n")     # старый .env не тронут
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [".env"])


class AppendErrorLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "logs" / "collector_error.log"

    def test_creates_parent_and_private_file(self):
        config.append_error_log(self.path, "первая строка\n")
        config.append_error_log(self.path, "вторая строка\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "первая строка\nвторая строка\n")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_rotates_when_size_exceeds_limit(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("старый лог\n", encoding="utf-8")
        limit = self.path.stat().st_size - 1
        config.append_error_log(self.path, "новая строка\n", max_bytes=limit)
        rotated = self.path.with_name(self.path.name + ".1")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "новая строка\n")
        self.assertEqual(rotated.read_text(encoding="utf-8"), "старый лог\n")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_exact_limit_does_not_rotate(self):
        config.append_error_log(self.path, "x", max_bytes=1)
        config.append_error_log(self.path, "y", max_bytes=1)
        self.assertFalse(self.path.with_name(self.path.name + ".1").exists())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "xy")


if __name__ == "__main__":
    unittest.main()
