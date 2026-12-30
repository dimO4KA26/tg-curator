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


CATEGORY_DATA = dict(CHANNELS)
CATEGORY_DATA["items"] = [dict(item, category="AI <&>" if item["id"] == -1000000000001 else "News")
                          for item in CHANNELS["items"]]
CATEGORY_DATA["sources"] = [{"id": 7, "kind": "rss", "title": "Feed <&>",
                             "url": "https://feed.example/?a=1&b=2", "category": "News <&>",
                             "mode": "peripheral"}]
CATEGORY_DATA["categories"] = ["AI <&>", "News", "News <&>"]


class CategoryRemote(FakeRemote):
    def ask(self, req, timeout=0):
        if req["action"] == "list":
            self.calls.append(req)
            return CATEGORY_DATA
        return super().ask(req, timeout=timeout)


class PickerCategoryTests(unittest.TestCase):
    def setUp(self):
        self.remote = CategoryRemote()
        self.p = picker.Picker(SimpleNamespace(), remote_factory=lambda: self.remote)

    def test_tabs_categories_and_non_telegram_rows_are_escaped(self):
        page = self.p.render_get()
        self.assertIn("Всё", page)
        self.assertIn("AI &lt;&amp;&gt;", page)
        self.assertIn('data-category="AI &lt;&amp;&gt;"', page)
        self.assertIn('name="cat-1000000000001"', page)
        self.assertIn('name="scat7"', page)
        self.assertIn('name="sm7"', page)
        self.assertIn("Feed &lt;&amp;&gt;", page)
        self.assertIn("https://feed.example/?a=1&amp;b=2", page)
        self.assertIn("function f()", page)                              # существующий поиск остаётся
        self.assertNotIn("Feed <&>", page)

    def test_save_sends_channel_and_source_categories_and_modes(self):
        self.p.render_get()
        self.remote.calls.clear()
        page = self.p.render_post("/save", {
            "c": ["-1000000000001"], "m-1000000000001": ["peripheral"],
            "cat-1000000000001": ["AI <&>"], "cat-1000000000003": ["News"],
            "scat7": ["News <&>"], "sm7": ["muted"],
            "interest": ["Python"], "time": ["09:00"], "timezone": ["UTC"]})
        self.assertIn("Выбрано каналов: 1", page)
        request = self.remote.calls[0]
        self.assertEqual(request["sources"], [{"id": 7, "mode": "muted", "category": "News <&>"}])
        self.assertEqual(request["items"][0]["category"], "AI <&>")
        self.assertIn({"id": -1000000000003, "category": "News"}, request["channel_categories"])

    def test_source_only_save_does_not_mute_old_channels(self):
        self.p.render_get()
        self.remote.calls.clear()
        self.p.render_post("/save", {"c": [], "scat7": ["News"], "sm7": ["core"],
                                     "interest": [""], "time": ["09:00"], "timezone": ["UTC"]})
        request = self.remote.calls[0]
        self.assertEqual(request["items"], [])
        self.assertFalse(request["apply_channels"])
        self.assertEqual(request["sources"][0]["id"], 7)


if __name__ == "__main__":
    unittest.main()
