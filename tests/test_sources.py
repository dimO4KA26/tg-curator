# -*- coding: utf-8 -*-
"""Миграция старых баз и универсальные не-Telegram источники."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from curator import db


OLD_SCHEMA = """
CREATE TABLE channels (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    username TEXT,
    mode TEXT NOT NULL DEFAULT 'core',
    last_msg_id INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL
);
CREATE TABLE posts (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES channels(id),
    msg_id INTEGER NOT NULL,
    date INTEGER NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    has_media INTEGER NOT NULL DEFAULT 0,
    media_type TEXT NOT NULL DEFAULT '',
    fwd_from TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    text_hash TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE(channel_id, msg_id)
);
CREATE TABLE scores (
    post_id INTEGER NOT NULL REFERENCES posts(id), profile_version INTEGER NOT NULL,
    score INTEGER NOT NULL, topic TEXT NOT NULL, summary TEXT NOT NULL,
    model TEXT NOT NULL, provider TEXT NOT NULL, created_at INTEGER NOT NULL,
    PRIMARY KEY(post_id, profile_version)
);
CREATE TABLE labels (
    post_id INTEGER PRIMARY KEY REFERENCES posts(id), label INTEGER NOT NULL,
    source TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE digests (id INTEGER PRIMARY KEY, sent_at INTEGER NOT NULL, profile_version INTEGER NOT NULL);
CREATE TABLE digest_items (
    digest_id INTEGER NOT NULL REFERENCES digests(id), post_id INTEGER NOT NULL REFERENCES posts(id),
    kind TEXT NOT NULL, message_id INTEGER NOT NULL
);
"""


class SourceMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "legacy.db"

    def test_legacy_database_is_backfilled_idempotently(self):
        legacy = sqlite3.connect(self.path)
        legacy.executescript(OLD_SCHEMA)
        legacy.execute("INSERT INTO channels VALUES (-1007, 'Старый канал', 'old', 'peripheral', 42, 123)")
        legacy.execute("INSERT INTO posts VALUES (9, -1007, 42, 500, 'старый пост', 0, '', '', '', 'h', 501)")
        legacy.execute("INSERT INTO scores VALUES (9, 1, 8, 'Тема', 'Почему', 'm', 'p', 502)")
        legacy.execute("INSERT INTO labels VALUES (9, 1, 'digest', 503, 504)")
        legacy.execute("INSERT INTO digests VALUES (3, 505, 1)")
        legacy.execute("INSERT INTO digest_items VALUES (3, 9, 'main', 77)")
        legacy.commit()
        legacy.close()

        conn = db.connect(self.path)
        self.addCleanup(conn.close)
        columns = {r["name"]: r for r in conn.execute("PRAGMA table_info(posts)")}
        self.assertIn("source_id", columns)
        self.assertIn("category", columns)
        self.assertFalse(columns["channel_id"]["notnull"])  # generic-source posts now possible too
        source = conn.execute("SELECT * FROM sources WHERE kind='telegram' AND external_id='-1007'").fetchone()
        self.assertIsNotNone(source)
        self.assertEqual((source["title"], source["mode"], source["cursor"]), ("Старый канал", "peripheral", "42"))
        post = conn.execute("SELECT channel_id, source_id, category FROM posts WHERE id=9").fetchone()
        self.assertEqual((post["channel_id"], post["source_id"], post["category"]), (-1007, source["id"], "Общее"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM scores WHERE post_id=9").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM labels WHERE post_id=9").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM digest_items WHERE post_id=9").fetchone()[0], 1)
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_health'").fetchone())
        conn.close()

        # Повторное открытие не создаёт второй source и не меняет связь поста.
        conn = db.connect(self.path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sources WHERE kind='telegram'").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT source_id FROM posts WHERE id=9").fetchone()[0], source["id"])
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])


class SourceCrudTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(Path(self.tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)

    def test_rss_sources_categories_and_post_queries(self):
        source_id = db.upsert_source(
            self.conn, "rss", "https://example.test/feed.xml", "Example RSS",
            url="https://example.test", category="Новости", config_json={"lang": "ru"})
        self.assertEqual(db.categories(self.conn), ["Новости"])
        source = db.sources(self.conn, kinds="rss", modes=("core",), category="Новости")[0]
        self.assertEqual((source["id"], source["title"], source["config_json"]),
                         (source_id, "Example RSS", '{"lang": "ru"}'))
        db.set_source_cursor(self.conn, source_id, "etag:2")
        db.set_source_mode(self.conn, source_id, "peripheral")
        db.set_source_category(self.conn, source_id, "Новости")
        self.assertEqual(db.sources(self.conn, modes="peripheral")[0]["cursor"], "etag:2")

        item = {"external_id": "entry-1", "date": 1000, "text": "Новый RSS-пост", "link": "https://example.test/1"}
        self.assertEqual(db.add_source_posts(self.conn, source_id, [item]), 1)
        self.assertEqual(db.add_source_posts(self.conn, source_id, [item]), 0)  # повтор прохода RSS
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertIsNone(post["channel_id"])
        self.assertEqual((post["source_id"], post["category"]), (source_id, "Новости"))

        version = db.add_profile(self.conn, "RSS интересен", threshold=6, origin="initial")
        rows = db.unscored(self.conn, version, since=0)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["channel_title"], rows[0]["source_kind"], rows[0]["category"], rows[0]["channel_mode"]),
                         ("Example RSS", "rss", "Новости", "peripheral"))
        db.add_scores(self.conn, [(post["id"], version, 8, "RSS", "Почему", "model", "provider")])
        profile = db.current_profile(self.conn)
        candidate = db.candidates(self.conn, profile, since=0)[0]
        self.assertEqual((candidate["channel_title"], candidate["source_kind"], candidate["category"]),
                         ("Example RSS", "rss", "Новости"))

        db.set_source_mode(self.conn, source_id, "muted")
        self.assertEqual(db.unscored(self.conn, version + 1, since=0), [])


if __name__ == "__main__":
    unittest.main()
