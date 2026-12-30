# -*- coding: utf-8 -*-
"""Выбор каналов, профиль и расписание — всё на временной базе, без Telegram."""
import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from curator import db, dialogs

A, B, C = -1000000000001, -1000000000002, -1000000000003


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(Path(self.tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)          # Windows не даст удалить папку при открытой базе

    def test_selection_modes_and_muting(self):
        n = dialogs.apply_selection(self.conn, [{"id": A, "mode": "core", "title": " А ", "username": "a"},
                                                {"id": B, "mode": "peripheral", "title": "Б"}])
        self.assertEqual(n, 2)
        rows = {r["id"]: dict(r) for r in db.channels(self.conn)}
        self.assertEqual((rows[A]["mode"], rows[A]["title"], rows[A]["username"]), ("core", "А", "a"))
        self.assertEqual((rows[B]["mode"], rows[B]["username"]), ("peripheral", None))
        dialogs.apply_selection(self.conn, [{"id": B, "mode": "core", "title": "Б"}])       # A сняли
        rows = {r["id"]: r["mode"] for r in db.channels(self.conn)}
        self.assertEqual(rows, {A: "muted", B: "core"})                                   # А остался в базе, но заглушен
        self.assertEqual([r["id"] for r in db.channels(self.conn, ("core", "peripheral"))], [B])

    def test_invalid_items_are_ignored(self):
        self.assertEqual(dialogs.apply_selection(self.conn, [{"id": A, "mode": "loud"}, {"mode": "core"}]), 0)
        self.assertEqual(db.channels(self.conn), [])

    def test_save_profile_and_digest(self):
        v1 = db.add_profile(self.conn, "Старый текст", ["ai"], threshold=7, origin="initial")
        result = dialogs.save(self.conn, {"interest": "Новый текст", "digest": {"times": ["09:00", "20:00"], "timezone": "Europe/Chisinau"}})
        self.assertEqual(result, {"profile_version": v1 + 1, "digest": {"times": ["09:00", "20:00"], "timezone": "Europe/Chisinau"}})
        cur = db.current_profile(self.conn)
        self.assertEqual((cur["interest"], cur["include_kw"], cur["threshold"], cur["origin"]), ("Новый текст", ["ai"], 7, "manual"))
        self.assertEqual(dialogs.save(self.conn, {"interest": "Новый текст"}), {})        # тот же текст — новой версии нет
        self.assertEqual(dialogs.save(self.conn, {"interest": "   "}), {})                # пустой текст не стирает профиль

    def test_bad_digest_is_rejected(self):
        for bad in ({"times": ["9 утра"]}, {"times": []}, {"timezone": "Марс/Олимп"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                dialogs.save(self.conn, {"digest": bad})
        self.assertEqual(dialogs.check_digest({"times": ["07:30"], "extra": 1}), {"times": ["07:30"]})   # лишние ключи отрезаются

    def test_effective_digest_prefers_saved_value(self):
        st = type("St", (), {"digest_times": ("09:00", "20:00"), "timezone": "UTC"})()
        self.assertEqual(dialogs.effective_digest(st, self.conn), {"times": ["09:00", "20:00"], "timezone": "UTC"})
        db.set_meta(self.conn, "digest", {"timezone": "Europe/Chisinau"})
        self.assertEqual(dialogs.effective_digest(st, self.conn), {"times": ["09:00", "20:00"], "timezone": "Europe/Chisinau"})


class SourceSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "curator.db"
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)

    def test_list_payload_contains_non_telegram_sources_and_categories(self):
        source_id = db.upsert_source(self.conn, "rss", "https://feed.example", "Feed <&>",
                                     "https://feed.example/?a=1&b=2", "IT <&>", "peripheral")
        st = type("St", (), {})()
        st.db_path, st.root = self.path, Path(self.tmp.name)
        st.digest_times, st.timezone = ("09:00",), "UTC"
        stdin, stdout = io.StringIO('{"action": "list"}\n'), io.StringIO()
        with mock.patch.object(dialogs.sys, "stdin", stdin), mock.patch.object(dialogs.sys, "stdout", stdout):
            asyncio.run(dialogs.pipe_loop(st, True))
        event = json.loads(stdout.getvalue().strip())
        self.assertEqual(event["event"], "channels")
        self.assertEqual(event["sources"], [{"id": source_id, "kind": "rss", "title": "Feed <&>",
                                             "url": "https://feed.example/?a=1&b=2",
                                             "category": "IT <&>", "mode": "peripheral"}])
        self.assertIn("IT <&>", event["categories"])

    def test_save_categories_modes_and_old_telegram_fields(self):
        channel_id = db.upsert_channel(self.conn, A, title="Channel", username="c")
        source_id = db.upsert_source(self.conn, "rss", "feed", "Feed", "https://feed", "Old", "core",
                                     cursor="keep", config_json={"x": 1})
        result = dialogs.save(self.conn, {
            "items": [{"id": channel_id, "mode": "core", "title": "Channel", "category": "AI <&>"}],
            "channel_categories": [{"id": channel_id, "category": "AI <&>"}],
            "sources": [{"id": source_id, "mode": "muted", "category": "News <&>"}],
        })
        self.assertEqual((result["channels"], result["sources"]), (1, 1))
        telegram = self.conn.execute("SELECT category FROM sources WHERE kind='telegram' AND external_id=?",
                                     (str(channel_id),)).fetchone()[0]
        source = self.conn.execute("SELECT category, mode, cursor, config_json FROM sources WHERE id=?",
                                   (source_id,)).fetchone()
        self.assertEqual(telegram, "AI <&>")
        self.assertEqual((source["category"], source["mode"], source["cursor"]), ("News <&>", "muted", "keep"))
        self.assertEqual(json.loads(source["config_json"]), {"x": 1})

        # Старый формат не стирает категорию и не требует новых полей.
        old = dialogs.save(self.conn, {"items": [{"id": channel_id, "mode": "peripheral", "title": "Channel"}]})
        self.assertEqual(old, {"channels": 1})
        self.assertEqual(self.conn.execute("SELECT mode FROM channels WHERE id=?", (channel_id,)).fetchone()[0],
                         "peripheral")
        self.assertEqual(self.conn.execute("SELECT category FROM sources WHERE kind='telegram' AND external_id=?",
                                           (str(channel_id),)).fetchone()[0], "AI <&>")


if __name__ == "__main__":
    unittest.main()
