# -*- coding: utf-8 -*-
import sqlite3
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

    def test_canonical_url_column_and_index_exist(self):
        cols = {r["name"]: r for r in self.conn.execute("PRAGMA table_info(posts)")}
        self.assertIn("canonical_url", cols)
        self.assertEqual(cols["canonical_url"]["type"], "TEXT")
        self.assertEqual(cols["canonical_url"]["notnull"], 1)
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='posts_canonical_url'").fetchone())

    def test_canonical_url_saved_from_link_and_explicit(self):
        p = Post(channel_id=-1001, msg_id=1, date=1000, text="x",
                 link="https://www.Example.com/Post/?utm_source=tg&id=7#frag")
        db.add_posts(self.conn, [(p, "h")])
        row = self.conn.execute("SELECT canonical_url FROM posts WHERE msg_id=1").fetchone()
        self.assertEqual(row["canonical_url"], "https://example.com/Post?id=7")

        source_id = db.upsert_source(self.conn, "rss", "https://example.test/feed", "RSS")
        db.add_source_posts(self.conn, source_id, [
            {"external_id": "e1", "date": 1000, "text": "y", "link": "https://m.example.com/a/?fbclid=z"},
            {"external_id": "e2", "date": 1000, "text": "z", "link": "https://example.com/b",
             "canonical_url": "https://EXAMPLE.com/a/?gclid=q"},
        ])
        rows = self.conn.execute("SELECT canonical_url FROM posts WHERE source_id=? ORDER BY msg_id",
                                 (source_id,)).fetchall()
        # второй canonical совпал с нормализованным первым — явный тоже нормализуется
        self.assertEqual([r[0] for r in rows], ["https://example.com/a", "https://example.com/a"])

        # add_posts: явный canonical третьим элементом кортежа берётся вместо link-вычисленного
        p2 = Post(channel_id=-1001, msg_id=2, date=1000, text="y", link="https://example.com/other")
        db.add_posts(self.conn, [(p2, "h2", "https://example.com/explicit/?ref=x")])
        row = self.conn.execute("SELECT canonical_url FROM posts WHERE msg_id=2").fetchone()
        self.assertEqual(row["canonical_url"], "https://example.com/explicit")

    def test_duplicate_of_window_and_canonical(self):
        now_ts = db.now()
        old = Post(channel_id=-1001, msg_id=1, date=now_ts - 30 * 86400, text="старый",
                   link="https://example.com/old?utm_source=x")
        fresh = Post(channel_id=-1001, msg_id=2, date=now_ts - 86400, text="свежий",
                     link="https://www.example.com/new/?id=1")
        db.add_posts(self.conn, [(old, "h-old"), (fresh, "h-new")])
        since_14d = now_ts - 14 * 86400

        self.assertIsNotNone(db.duplicate_of(self.conn, "h-old"))                      # без окна — как раньше
        self.assertIsNone(db.duplicate_of(self.conn, "h-old", since=since_14d))        # старый вне окна
        self.assertIsNotNone(db.duplicate_of(self.conn, "h-new", since=since_14d))     # свежий — дубль
        self.assertIsNone(db.duplicate_of(self.conn, "", since=since_14d))             # пустые ключи — не дубликат

        canon_new = "https://example.com/new?id=1"
        found = db.duplicate_of(self.conn, "other-hash", since=since_14d, canonical_url=canon_new)
        self.assertEqual(found["msg_id"], 2)
        # сырой URL с трекингом тоже находится через нормализацию внутри duplicate_of
        found = db.duplicate_of(self.conn, "", since=since_14d,
                                canonical_url="https://www.example.com/new/?id=1&utm_campaign=z")
        self.assertEqual(found["msg_id"], 2)
        # канонический старого поста вне окна — не дубль
        self.assertIsNone(db.duplicate_of(self.conn, "", since=since_14d,
                                          canonical_url="https://example.com/old"))
        self.assertEqual(db.duplicate_of(self.conn, "", canonical_url="https://example.com/old")["msg_id"], 1)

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

    def test_label_reason_set_normalizes_truncates_and_is_returned(self):
        db.add_posts(self.conn, [(post(1), "")])
        pid = self.post_id(1)
        cols = {r["name"]: r for r in self.conn.execute("PRAGMA table_info(labels)")}
        self.assertEqual(cols["reason"]["type"], "TEXT")
        self.assertEqual(cols["reason"]["notnull"], 1)
        cleaned = db.set_label_reason(self.conn, pid, "  много\n\t воды   про другое ")
        self.assertEqual(cleaned, "много воды про другое")
        row = db.labels(self.conn)[0]
        self.assertEqual((row["label"], row["reason"]), (-1, "много воды про другое"))
        self.assertEqual(db.labels_by_sign(self.conn, -1)[0]["reason"], "много воды про другое")
        self.assertEqual(db.labels_by_sign(self.conn, 1), [])
        cleaned = db.set_label_reason(self.conn, pid, "слово " * 100)
        self.assertEqual(len(cleaned), 200)
        self.assertEqual(len(db.labels(self.conn)[0]["reason"]), 200)

    def test_upvote_resets_dislike_reason(self):
        db.add_posts(self.conn, [(post(1), "")])
        pid = self.post_id(1)
        db.set_label(self.conn, pid, -1)
        self.assertEqual(db.labels(self.conn)[0]["reason"], "")
        db.set_label_reason(self.conn, pid, "Реклама")
        db.set_label(self.conn, pid, 1)                      # 👎 → 👍: причина сброшена
        row = db.labels(self.conn)[0]
        self.assertEqual((row["label"], row["reason"]), (1, ""))
        db.set_label(self.conn, pid, -1)
        self.assertEqual(db.labels(self.conn)[0]["reason"], "")

    def test_find_post_by_message_id_from_digest_items(self):
        db.add_posts(self.conn, [(post(1), "")])
        pid = self.post_id(1)
        db.create_digest(self.conn, 1)
        db.add_digest_item(self.conn, 1, pid, "main", 77)
        found = db.find_post_by_message_id(self.conn, 77)
        self.assertEqual(found, pid)
        self.assertEqual(found["post_id"], pid)
        self.assertEqual(found["message_id"], 77)
        self.assertIsNone(db.find_post_by_message_id(self.conn, 999))
        self.assertIsNone(db.find_post_by_message_id(self.conn, None))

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


class CanonicalMigrationTests(unittest.TestCase):
    def test_legacy_posts_table_gains_canonical_url_via_alter(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "legacy.db"
        legacy = sqlite3.connect(path)
        legacy.executescript("""
            CREATE TABLE channels (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, username TEXT,
                mode TEXT NOT NULL DEFAULT 'core', last_msg_id INTEGER NOT NULL DEFAULT 0,
                added_at INTEGER NOT NULL);
            CREATE TABLE posts (
                id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES channels(id),
                msg_id INTEGER NOT NULL, date INTEGER NOT NULL, text TEXT NOT NULL DEFAULT '',
                has_media INTEGER NOT NULL DEFAULT 0, media_type TEXT NOT NULL DEFAULT '',
                fwd_from TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '',
                text_hash TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
                UNIQUE(channel_id, msg_id));
        """)
        legacy.execute("INSERT INTO channels VALUES (-1007, 'Старый', 'old', 'core', 1, 1)")
        legacy.execute("INSERT INTO posts VALUES (5, -1007, 1, 500, 'пост', 0, '', '', "
                       "'https://www.example.com/a/?utm_source=x', 'h', 501)")
        legacy.commit()
        legacy.close()

        conn = db.connect(path)
        self.addCleanup(conn.close)
        row = conn.execute("SELECT id, canonical_url FROM posts WHERE id=5").fetchone()
        self.assertEqual((row["id"], row["canonical_url"]), (5, "https://example.com/a"))  # дозаполнено из link
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='posts_canonical_url'").fetchone())
        # повторное открытие идемпотентно
        conn.close()
        conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT canonical_url FROM posts WHERE id=5").fetchone()[0],
                         "https://example.com/a")


class LabelReasonMigrationTests(unittest.TestCase):
    def test_legacy_labels_gains_reason_via_alter_without_rebuild(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "legacy.db"
        legacy = sqlite3.connect(path)
        legacy.executescript("""
            CREATE TABLE channels (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, username TEXT,
                mode TEXT NOT NULL DEFAULT 'core', last_msg_id INTEGER NOT NULL DEFAULT 0,
                added_at INTEGER NOT NULL);
            CREATE TABLE posts (
                id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES channels(id),
                msg_id INTEGER NOT NULL, date INTEGER NOT NULL, text TEXT NOT NULL DEFAULT '',
                has_media INTEGER NOT NULL DEFAULT 0, media_type TEXT NOT NULL DEFAULT '',
                fwd_from TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '',
                text_hash TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
                UNIQUE(channel_id, msg_id));
            CREATE TABLE labels (
                post_id INTEGER PRIMARY KEY REFERENCES posts(id),
                label INTEGER NOT NULL CHECK (label IN (-1, 1)),
                source TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
        """)
        legacy.execute("INSERT INTO channels VALUES (-1007, 'Старый', 'old', 'core', 1, 1)")
        legacy.execute("INSERT INTO posts VALUES (5, -1007, 1, 500, 'пост', 0, '', '', '', 'h', 501)")
        legacy.execute("INSERT INTO labels VALUES (5, -1, 'digest', 503, 504)")
        legacy.commit()
        legacy.close()

        conn = db.connect(path)
        self.addCleanup(conn.close)
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(labels)")}
        self.assertIn("reason", cols)
        self.assertEqual(cols["reason"]["type"], "TEXT")
        self.assertEqual(cols["reason"]["notnull"], 1)
        self.assertEqual(cols["reason"]["dflt_value"], "''")
        row = db.labels(conn)[0]
        self.assertEqual((row["post_id"], row["label"], row["reason"]), (5, -1, ""))
        # повторное открытие идемпотентно, данные целы
        conn.close()
        conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(db.labels(conn)[0]["reason"], "")


if __name__ == "__main__":
    unittest.main()
