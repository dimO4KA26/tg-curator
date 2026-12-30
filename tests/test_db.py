# -*- coding: utf-8 -*-
import tempfile
import unittest
from itertools import count
from pathlib import Path
from unittest import mock

from curator import db
from curator.model import Post


def post(msg_id, text="текст поста", channel=-1001, date=1000):
    return Post(channel_id=channel, msg_id=msg_id, date=date, text=text, link=f"https://t.me/c/{msg_id}")


class DbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(Path(self.tmp.name) / "data" / "curator.db")   # папка data создаётся сама
        self.addCleanup(self.conn.close)
        db.upsert_channel(self.conn, -1001, title="Канал", username="c")
        db.upsert_channel(self.conn, -1002, title="Тихий", mode="muted")

    def post_id(self, msg_id):
        return self.conn.execute("SELECT id FROM posts WHERE msg_id=?", (msg_id,)).fetchone()[0]

    def test_channel_upsert_keeps_existing_fields(self):
        db.upsert_channel(self.conn, -1001, title="Новое название")
        row = self.conn.execute("SELECT title, username, mode FROM channels WHERE id=-1001").fetchone()
        self.assertEqual(tuple(row), ("Новое название", "c", "core"))
        self.assertEqual([r["id"] for r in db.channels(self.conn)], [-1001, -1002])
        self.assertEqual([r["id"] for r in db.channels(self.conn, ("core",))], [-1001])

    def test_posts_are_unique_per_channel(self):
        self.assertEqual(db.add_posts(self.conn, [(post(1), "h1"), (post(2), "h2")]), 2)
        self.assertEqual(db.add_posts(self.conn, [(post(2), "h2"), (post(3), "h3")]), 1)   # повтор не считается
        self.assertEqual(db.add_posts(self.conn, []), 0)
        self.assertEqual(db.duplicate_of(self.conn, "h2")["msg_id"], 2)
        self.assertIsNone(db.duplicate_of(self.conn, ""))       # без текста — не дубликат

    def test_high_water_mark_only_moves_forward(self):
        db.set_last_msg_id(self.conn, -1001, 50)
        db.set_last_msg_id(self.conn, -1001, 40)
        self.assertEqual(db.last_msg_id(self.conn, -1001), 50)
        self.assertEqual(db.last_msg_id(self.conn, -9999), 0)

    def test_unscored_respects_profile_window_and_muted(self):
        db.add_posts(self.conn, [(post(1, date=500), ""), (post(2, date=1500), ""),
                                 (post(3, date=1600, channel=-1002), "")])
        self.assertEqual([r["msg_id"] for r in db.unscored(self.conn, 1, since=1000)], [2])   # старый и заглушенный — мимо
        db.add_scores(self.conn, [(self.post_id(2), 1, 8, "Тема", "Почему", "m", "x")])
        self.assertEqual(db.unscored(self.conn, 1, since=1000), [])
        self.assertEqual([r["msg_id"] for r in db.unscored(self.conn, 2, since=1000)], [2])   # новая версия профиля — заново

    def test_labels_toggle_and_list_newest_first(self):
        db.add_posts(self.conn, [(post(1), ""), (post(2), "")])
        p1, p2 = self.post_id(1), self.post_id(2)
        with mock.patch.object(db, "now", side_effect=count(1000, step=1)):   # у каждой метки своё время
            db.set_label(self.conn, p1, 1)
            db.set_label(self.conn, p2, -1)
            db.set_label(self.conn, p1, -1)                               # передумали
        with self.assertRaises(ValueError):
            db.set_label(self.conn, p1, 0)
        rows = db.labels(self.conn)
        self.assertEqual([(r["post_id"], r["label"]) for r in rows], [(p1, -1), (p2, -1)])
        self.assertEqual(rows[0]["channel_title"], "Канал")
        st = db.stats(self.conn)
        self.assertEqual((st["👍"], st["👎"], st["Постов в базе"]), (0, 2, 2))

    def test_digest_items_unique_index_and_migration(self):
        db.add_posts(self.conn, [(post(1), "")])
        pid = self.post_id(1)
        db.create_digest(self.conn, 1)
        db.add_digest_item(self.conn, 1, pid, "main", 500)
        with self.assertRaises(Exception):                     # индекс на месте — дубли не проходят
            self.conn.execute("INSERT INTO digest_items VALUES (1, ?, 'main', 500)", (pid,))
        # Симулируем старую базу: снимаем индекс, вставляем дубль, переоткрываем — миграция чистит дубли.
        self.conn.execute("DROP INDEX IF EXISTS digest_items_unique")
        self.conn.execute("INSERT INTO digest_items VALUES (1, ?, 'main', 500)", (pid,))
        self.conn.commit()
        self.conn.close()
        self.conn = db.connect(Path(self.tmp.name) / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM digest_items").fetchone()[0], 1)
        self.assertIsNotNone(self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='digest_items_unique'").fetchone())
        with self.assertRaises(Exception):
            self.conn.execute("INSERT INTO digest_items VALUES (1, ?, 'main', 500)", (pid,))

    def test_profiles_are_versioned(self):
        self.assertIsNone(db.current_profile(self.conn))
        self.assertEqual(db.add_profile(self.conn, "Профиль 1", ["ai"], ["шум"], 6, origin="initial"), 1)
        self.assertEqual(db.add_profile(self.conn, "Профиль 2", threshold=7), 2)
        cur = db.current_profile(self.conn)
        self.assertEqual((cur["version"], cur["interest"], cur["include_kw"], cur["exclude_kw"], cur["threshold"]),
                         (2, "Профиль 2", [], [], 7))


if __name__ == "__main__":
    unittest.main()
