# -*- coding: utf-8 -*-
"""Прогон протокола входа в тестовом режиме: тот же код, но без Telegram и без записи секретов."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GOOD = {"action": "start", "api_id": "12345", "api_hash": "0123456789abcdef0123456789abcdef", "phone": "+79991234567"}
TOKEN = "123456789:" + "A" * 35


class LoginSelftest(unittest.TestCase):
    def run_pipe(self, requests):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            cfg.write_text("[llm]\nproviders = []\n", encoding="utf-8")
            proc = subprocess.run([sys.executable, "-m", "curator", "--config", str(cfg), "login", "--pipe", "--selftest"],
                                  input="".join(json.dumps(r) + "\n" for r in requests), capture_output=True,
                                  text=True, encoding="utf-8", cwd=str(ROOT), timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            events = [json.loads(line) for line in proc.stdout.splitlines()]
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["config.toml"],   # ничего не записано
                             f"тестовый режим что-то создал: {list(Path(tmp).iterdir())}")
        return events

    def test_full_dialog(self):
        events = self.run_pipe([
            {**GOOD, "api_hash": "zzz"},                              # 0 неверный api_hash
            GOOD,                                                    # 1 код отправлен
            {"action": "code", "code": "22222"},                     # 2 неверный код
            {"action": "code", "code": "00000"},                     # 3 нужен пароль
            {"action": "password", "password": "wrong"},             # 4 неверный пароль
            {"action": "password", "password": "right"},             # 5 вошли
            {"action": "create_bot", "name": "Подборка", "username": "taken_bot"},        # 6 username занят
            {"action": "create_bot", "name": "Подборка", "username": "my_digest_1234bot"},  # 7 создан
            {"action": "create_bot", "name": "Подборка", "username": "Bad Name!"},         # 8 неверный username
            {"action": "save_token", "token": TOKEN},                # 9 вручную
            {"action": "save_token", "token": "nope"},               # 10 не токен
            {"action": "check"},                                     # 11 статус
            {"action": "nonsense"},                                  # 12 неизвестное действие
        ])
        self.assertEqual([e["event"] for e in events],
                         ["error", "code_sent", "error", "password_needed", "error", "logged_in",
                          "username_taken", "bot_created", "error", "bot_created", "error", "check", "error"])
        self.assertIn("api_hash", events[0]["message"])
        self.assertEqual(events[5]["name"], "Тест")
        self.assertEqual(events[7]["username"], "my_digest_1234bot")
        self.assertTrue(events[11]["logged_in"])                         # событие check

    def test_direct_login_without_password(self):
        events = self.run_pipe([GOOD, {"action": "code", "code": "12345"}, {"action": "code", "code": "1"}])
        self.assertEqual([e["event"] for e in events], ["code_sent", "logged_in", "error"])


if __name__ == "__main__":
    unittest.main()
