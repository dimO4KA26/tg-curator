# -*- coding: utf-8 -*-
"""Готовность к входу: папка сессии и файл, который создаёт Telethon. Сам клиент здесь не соединяется с Telegram."""
import importlib.util
import os
import stat
import tempfile
import types
import unittest
from pathlib import Path

from curator import telegram_login


class PrepareSessionTests(unittest.TestCase):
    def test_creates_private_dir_and_closes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = types.SimpleNamespace(session_path=Path(tmp) / "sessions" / "curator.session")
            telegram_login.prepare_session(st)                # папки нет — создаётся
            self.assertTrue(st.session_path.parent.is_dir())
            st.session_path.write_bytes(b"x")
            telegram_login.prepare_session(st)                # файл есть — закрывается от чужих
            if os.name != "nt":                               # права проверяет только POSIX
                self.assertEqual(stat.S_IMODE(st.session_path.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(st.session_path.stat().st_mode), 0o600)

    def test_unwritable_place_gives_human_message(self):
        with tempfile.TemporaryDirectory() as tmp:            # файл на месте папки → mkdir не сможет
            (Path(tmp) / "sessions").write_bytes(b"")
            st = types.SimpleNamespace(session_path=Path(tmp) / "sessions" / "curator.session")
            with self.assertRaisesRegex(telegram_login.LoginError, "папку для сессии"):
                telegram_login.prepare_session(st)


@unittest.skipUnless(importlib.util.find_spec("telethon"), "нужен Telethon — есть только на VM")
class CheckEnvironmentTests(unittest.TestCase):
    def test_check_passes_and_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = types.SimpleNamespace(session_path=Path(tmp) / "sessions" / "curator.session")
            self.assertRegex(telegram_login.check_environment(st), r"^OK: .*Telethon \d")
            self.assertFalse(st.session_path.exists())


if __name__ == "__main__":
    unittest.main()
