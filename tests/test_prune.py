# -*- coding: utf-8 -*-
"""Автоочистка старых постов и дневная отметка службы."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db, service
from curator.model import Post


class PruneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(Path(self.tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)
        db.upsert_channel(self.conn, -1001, title="Канал")

    def post_id(self, msg_id):
        return self.conn.execute("SELECT id FROM posts WHERE msg_id=?", (msg_id,)).fetchone()[0]

    def test_prune_deletes_only_old_unlabelled_posts_and_dependencies(self):
        timestamp = 100 * 86400
        posts = [
            Post(channel_id=-1001, msg_id=1, date=timestamp - 61 * 86400, text="старый без метки"),
            Post(channel_id=-1001, msg_id=2, date=timestamp - 1 * 86400, text="свежий"),
            Post(channel_id=-1001, msg_id=3, date=timestamp - 62 * 86400, text="старый плюс"),
            Post(channel_id=-1001, msg_id=4, date=timestamp - 63 * 86400, text="старый минус"),
        ]
        db.add_posts(self.conn, [(post, "") for post in posts])
        old, fresh, up, down = (self.post_id(i) for i in range(1, 5))
        db.add_scores(self.conn, [(old, 1, 7, "t", "s", "m", "p"), (fresh, 1, 7, "t", "s", "m", "p")])
        digest_id = db.create_digest(self.conn, 1)
        db.add_digest_item(self.conn, digest_id, old, "main", 10)
        db.set_label(self.conn, up, 1)
        db.set_label(self.conn, down, -1)

        self.assertEqual(db.prune_old_posts(self.conn, keep_days=60, now=timestamp), 1)
        kept = {row["id"] for row in self.conn.execute("SELECT id FROM posts")}
        self.assertEqual(kept, {fresh, up, down})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM scores WHERE post_id=?", (old,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM digest_items WHERE post_id=?", (old,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM labels WHERE post_id IN (?, ?)", (up, down)).fetchone()[0], 2)

    def test_service_marks_even_empty_prune_once_per_day(self):
        st = SimpleNamespace(keep_days=60)
        logs = []
        with mock.patch.object(db, "prune_old_posts", return_value=2) as prune:
            self.assertEqual(service.maybe_prune(st, self.conn, log=logs.append, now=1_000_000), 2)
            self.assertEqual(service.maybe_prune(st, self.conn, log=logs.append, now=1_000_100), 0)
        prune.assert_called_once_with(self.conn, keep_days=60, now=1_000_000)
        self.assertEqual(db.get_meta(self.conn, "last_prune_at"), 1_000_000)
        self.assertEqual(logs, ["автоочистка: удалено старых постов 2"])


if __name__ == "__main__":
    unittest.main()
