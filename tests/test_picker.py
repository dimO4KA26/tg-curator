# -*- coding: utf-8 -*-
"""Страница выбора каналов с подставной VM: что показывается и что уходит на VM."""
import http.client
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from curator import picker

CHANNELS = {"event": "channels",
            "items": [{"id": -1000000000003, "title": "Мастерская", "username": "workshop", "last": None, "mode": "core"},
                      {"id": -1000000000001, "title": "Новости <IT> & софт", "username": "it_news",
                       "last": (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(), "mode": None},
                      {"id": -1000000000002, "title": "Закрытый", "username": "", "last": None, "mode": None}],
            "profile": {"interest": "Нужен Python", "version": 1},
            "digest": {"times": ["09:00", "20:00"], "timezone": "Europe/Chisinau"}}


class FakeRemote:
    def __init__(self):
        self.calls, self.closed = [], 0

    def ask(self, req, timeout=0):
        self.calls.append(req)
        if req["action"] == "list":
            return CHANNELS
        return {"event": "saved", "channels": len(req["items"]), "profile_version": 2, "digest": req["digest"]}

    def close(self):
        self.closed += 1


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.remote = FakeRemote()
        self.p = picker.Picker(SimpleNamespace(), remote_factory=lambda: self.remote)

    def test_form_escapes_titles_and_marks_chosen(self):
        page = self.p.render_get()
        self.assertIn("Новости &lt;IT&gt; &amp; софт", page)
        self.assertIn("Нужен Python", page)
        self.assertIn('value="-1000000000003" id="c-1000000000003" checked', page)     # уже выбранный отмечен
        self.assertIn('name="m-1000000000001"><option value="core" selected>', page)   # по умолчанию — «всё»
        self.assertIn("3 дн. назад", page)
        self.assertIn("без постов", page)
        self.assertIn("Europe/Chisinau", page)
        self.assertEqual(self.remote.calls[0], {"action": "list"})

    def test_save_sends_selection_with_modes(self):
        self.p.render_get()
        self.remote.calls.clear()
        page = self.p.render_post("/save", {"c": ["-1000000000001", "-1000000000002"], "m-1000000000002": ["peripheral"],
                                            "interest": ["Python и self-hosted"], "time": ["08:30", "20:00"], "timezone": [" Europe/Chisinau "]})
        self.assertIn("Выбрано каналов: 2", page)
        self.assertIn("08:30, 20:00 (Europe/Chisinau)", page)
        req = self.remote.calls[0]
        self.assertEqual(req["action"], "save")
        self.assertEqual([(i["id"], i["mode"], i["title"]) for i in req["items"]],
                         [(-1000000000001, "core", "Новости <IT> & софт"), (-1000000000002, "peripheral", "Закрытый")])
        self.assertEqual((req["interest"], req["digest"]), ("Python и self-hosted", {"times": ["08:30", "20:00"], "timezone": "Europe/Chisinau"}))
        self.assertEqual(self.remote.closed, 2)                                         # каждое соединение закрывается

    def test_no_channels_selected_is_refused(self):
        self.p.render_get()
        page = self.p.render_post("/save", {"c": [], "interest": ["Нужен Python"], "time": ["09:00"], "timezone": ["UTC"]})
        self.assertIn("Не отмечен ни один канал", page)
        self.assertIn("Попробовать снова", page)
        self.assertIsNone(self.p.done)                                                 # на VM ничего не ушло
        self.assertEqual([r["action"] for r in self.remote.calls], ["list"])
        self.assertIn('name="csrf"', self.p.render_get())                              # после ошибки форма доступна снова

    def test_vm_error_is_shown_and_retry_works(self):
        def broken(req, timeout=0):
            return {"event": "error", "message": "сессия Telegram не активна"}
        self.p.remote_factory = lambda: SimpleNamespace(ask=broken, close=lambda: None)
        page = self.p.render_get()
        self.assertIn("сессия Telegram не активна", page)
        self.assertIn("Попробовать снова", page)


class PickerHttpTests(unittest.TestCase):
    def setUp(self):
        self.remote = FakeRemote()
        self.p = picker.Picker(SimpleNamespace(), remote_factory=lambda: self.remote)
        self.httpd = picker.make_server(self.p, port=0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def raw_post(self, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.request("POST", path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    def test_bad_content_length_is_400(self):
        status, _ = self.raw_post("/save", body=b"", headers={"Content-Length": "abc"})
        self.assertEqual(status, 400)

    def test_oversized_content_length_is_413(self):
        status, _ = self.raw_post("/save", body=b"", headers={"Content-Length": str(picker.MAX_POST_BYTES + 1)})
        self.assertEqual(status, 413)


if __name__ == "__main__":
    unittest.main()
