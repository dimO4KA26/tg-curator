# -*- coding: utf-8 -*-
"""Мастер с подставной VM: проверяем страницы, порядок шагов и что секреты не попадают в HTML."""
import http.client
import re
import threading
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request

from curator import wizard

GOOD = {"api_id": "12345", "api_hash": "0123456789abcdef0123456789abcdef", "phone": "+79991234567"}


def answers(req):
    a = req["action"]
    if a == "start":
        return {"event": "code_sent"}
    if a == "code":
        return {"event": "error", "message": "Код не подошёл"} if req["code"] != "00000" else {"event": "password_needed"}
    if a == "password":
        return {"event": "logged_in", "name": 'Иван<b>"тест"'}
    if a == "create_bot":
        return {"event": "username_taken"} if req["username"] == "taken_bot" else {"event": "bot_created", "username": req["username"]}
    if a == "save_token":
        return {"event": "bot_created", "username": "вручную"}
    return {"event": "check", "missing": [], "logged_in": True}


class FakeRemote:
    def __init__(self):
        self.calls = []
        self.closed = False

    def ask(self, req, timeout=0):
        self.calls.append(req)
        return answers(req)

    def close(self):
        self.closed = True


class DeadRemote:
    def __init__(self):
        pass

    def ask(self, req, timeout=0):
        raise RuntimeError("ssh оборвался")

    def close(self):
        pass


class BotDefaultsTests(unittest.TestCase):
    def test_username_is_valid_and_free_looking(self):
        for name in ("Иван", "Димос", "", "Ω"):
            d = wizard.bot_defaults(name)
            self.assertRegex(d["username"], r"^[a-z0-9_]{5,32}bot$", name)
            self.assertIn(name, d["name"])


class WizardTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRemote()
        st = types.SimpleNamespace(vm_key="k", vm_user="u", vm_host="h", vm_dir="/d")
        self.wiz = wizard.Wizard(st, remote_factory=lambda: self.fake)
        self.httpd = wizard.make_server(self.wiz, port=0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def get(self, path="/"):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.status, r.read().decode("utf-8")

    def post(self, path, **params):
        data = urllib.parse.urlencode({"csrf": self.wiz.csrf, **params}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, data=data), timeout=10) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def raw_post(self, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.request("POST", path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    def test_bad_content_length_is_400(self):
        status, _ = self.raw_post("/start", body=b"", headers={"Content-Length": "abc"})
        self.assertEqual(status, 400)

    def test_oversized_content_length_is_413(self):
        status, _ = self.raw_post("/start", body=b"", headers={"Content-Length": str(wizard.MAX_POST_BYTES + 1)})
        self.assertEqual(status, 413)

    def test_first_page_and_csrf_protection(self):
        status, page = self.get()
        self.assertEqual(status, 200)
        self.assertIn("my.telegram.org", page)
        req = urllib.request.Request(self.base + "/start", data=b"api_id=1")     # без csrf → отказ
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 403)

    def test_full_flow_and_no_secrets_in_html(self):
        status, page = self.post("/start", **GOOD)
        self.assertIn("Код из Telegram", page)
        self.assertNotIn(GOOD["api_hash"], page)
        status, page = self.post("/code", code="99999")
        self.assertIn("Код не подошёл", page)
        status, page = self.post("/code", code="00000")
        self.assertIn("Пароль 2FA", page)
        status, page = self.post("/password", password="s3cret")
        self.assertIn("Создание бота", page)
        self.assertIn("Иван&lt;b&gt;&quot;тест&quot;", page)                 # имя экранировано
        self.assertNotIn("s3cret", page)
        first = self.wiz.bot["username"]
        status, page = self.post("/create_bot", username="taken_bot")
        self.assertIn("Всё готово", page)
        created = [c["username"] for c in self.fake.calls if c["action"] == "create_bot"]
        self.assertEqual(len(created), 2)                                   # занятый username → одна повторная попытка
        self.assertEqual(created[0], "taken_bot")
        self.assertRegex(created[1], r"^[a-z0-9_]+_digest_[a-z0-9]{4}bot$")
        self.assertNotEqual(created[1], first)
        self.assertIn("всё на месте", page)

    def test_manual_token_path(self):
        self.post("/start", **GOOD)
        self.post("/code", code="00000")
        status, page = self.post("/password", password="x")
        self.assertIn("/manual", page)
        status, page = self.post("/manual")
        self.assertIn("BotFather", page)
        status, page = self.post("/save_token", token="123456789:" + "B" * 35)
        self.assertIn("Токен бота запомнен", page)
        self.assertNotIn("B" * 35, page)

    def test_dead_link_offers_restart(self):
        st = types.SimpleNamespace(vm_key="k", vm_user="u", vm_host="h", vm_dir="/d")
        wiz = wizard.Wizard(st, remote_factory=DeadRemote)
        httpd = wizard.make_server(wiz, port=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        data = urllib.parse.urlencode({"csrf": wiz.csrf, **GOOD}).encode()
        with urllib.request.urlopen(urllib.request.Request(base + "/start", data=data), timeout=10) as r:
            page = r.read().decode("utf-8")
        self.assertIn("Связь с VM прервалась", page)
        self.assertIn("ssh оборвался", page)
        with urllib.request.urlopen(base + "/restart", timeout=10) as r:
            self.assertIn("my.telegram.org", r.read().decode("utf-8"))


class AskErrorTests(unittest.TestCase):
    st = types.SimpleNamespace(vm_key="k", vm_user="u", vm_host="h", vm_dir="/d")

    def test_remote_factory_runtime_error_returns_gone_without_ask(self):
        def boom():
            raise RuntimeError("ssh не поднялся")

        wiz = wizard.Wizard(self.st, remote_factory=boom)
        self.assertEqual(wiz.ask({"action": "start"}), {"event": "gone", "message": "ssh не поднялся"})
        self.assertEqual(wiz.step, "failed")

    def test_remote_factory_os_error_returns_gone_without_ask(self):
        def boom():
            raise OSError("нет устройства")

        wiz = wizard.Wizard(self.st, remote_factory=boom)
        self.assertEqual(wiz.ask({"action": "start"}), {"event": "gone", "message": "нет устройства"})
        self.assertEqual(wiz.step, "failed")


if __name__ == "__main__":
    unittest.main()
