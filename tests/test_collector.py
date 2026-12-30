# -*- coding: utf-8 -*-
"""Сборщик на фейковом клиенте: никаких обращений к Telegram."""
import asyncio
import os
import stat
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import collector, db, prefilter
from curator.model import Post

# Относительно текущего времени, чтобы тесты не зависели от даты запуска (окно сборщика — последние 24 ч)
NOW = datetime.now(timezone.utc).replace(microsecond=0)
LONG = "Достаточно длинный текст, чтобы пройти порог в восемьдесят символов, и даже с запасом."
LONG2 = "Совсем другой длинный текст, который тоже проходит порог и отличается от первого."
A, B, OFF = -1000000000001, -1000000000002, -1000000000003


def msg(i, text, minutes_ago=10, **kw):
    return SimpleNamespace(**{"id": i, "date": NOW - timedelta(minutes=minutes_ago), "message": text, "media": None,
                              "action": None, "fwd_from": None, **kw})


class FakeClient:
    def __init__(self, feeds, fail=None):
        self.feeds, self.fail, self.calls = feeds, fail or {}, []

    async def iter_messages(self, cid, **kw):
        self.calls.append((cid, kw))
        if cid in self.fail:
            raise self.fail[cid]
        for m in self.feeds.get(cid, []):            # история идёт от нового к старому
            if kw.get("min_id") and m.id <= kw["min_id"]:
                continue
            yield m


def flood(seconds):
    e = RuntimeError("FLOOD_WAIT")
    e.seconds = seconds
    return e


class ToPostTests(unittest.TestCase):
    def test_fields_links_and_service(self):
        p = collector.to_post(A, "pub", msg(7, "  Текст поста  ", photo=object()))
        self.assertEqual((p.channel_id, p.msg_id, p.text, p.date, p.has_media, p.media_type, p.is_service),
                         (A, 7, "Текст поста", int(NOW.timestamp()) - 600, True, "photo", False))
        self.assertEqual(p.link, "https://t.me/pub/7")
        self.assertEqual(collector.to_post(B, "", msg(8, "x")).link, "https://t.me/c/2/8")      # приватный канал
        self.assertTrue(collector.to_post(B, "", msg(9, "", action=object())).is_service)
        fwd = collector.to_post(B, "", msg(10, "x", fwd_from=SimpleNamespace(from_name=None, channel_post=5)))
        self.assertEqual(fwd.fwd_from, "канал")

    def test_window(self):
        st = SimpleNamespace(max_posts_per_run=50, initial_history_hours=6)
        self.assertEqual(collector.window(st, 40), ({"limit": 50, "min_id": 40}, None))
        self.assertEqual(collector.window(st, 0, now=NOW), ({"limit": 50}, NOW - timedelta(hours=6)))


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.st = SimpleNamespace(max_posts_per_run=200, initial_history_hours=24, min_chars=80, root=root)
        self.conn = db.connect(root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        db.upsert_channel(self.conn, A, title="А", username="a", mode="core")
        db.upsert_channel(self.conn, B, title="Б", mode="peripheral")
        db.upsert_channel(self.conn, OFF, title="Выключен", mode="muted")
        patcher = mock.patch.object(collector.asyncio, "sleep", new=mock.AsyncMock())   # паузы между каналами не ждём
        patcher.start()
        self.addCleanup(patcher.stop)
        self.feeds = {A: [msg(4, LONG), msg(3, "коротко"), msg(2, "", action=object()), msg(1, LONG2, minutes_ago=3000)],
                      B: [msg(3, LONG), msg(2, "короче"), msg(1, LONG2)],
                      OFF: [msg(9, LONG)]}

    def collect(self, fail=None):
        client = FakeClient(self.feeds, fail)
        return client, asyncio.run(collector.collect(client, self.st, self.conn, None, log=lambda *a: None))

    def titles(self):
        return [r[0] for r in self.conn.execute("SELECT c.title FROM posts p JOIN channels c ON c.id=p.channel_id ORDER BY p.id")]

    def test_first_run_filters_and_moves_marks(self):
        client, total = self.collect()
        self.assertEqual(total, {"new": 3, "service": 1, "short": 1, "repost": 1})
        self.assertEqual(self.titles(), ["А", "А", "Б"])
        self.assertEqual((db.last_msg_id(self.conn, A), db.last_msg_id(self.conn, B)), (4, 3))
        self.assertNotIn(OFF, dict(client.calls))                        # заглушенный канал не читаем

    def _seed_lookalike(self, days_ago):
        """Пост с тем же текстом LONG в канале A давностью days_ago дней — в базе до сбора."""
        seed = Post(channel_id=A, msg_id=99, date=int(NOW.timestamp()) - days_ago * 86400,
                    text=LONG, link="https://t.me/a/99")
        db.add_posts(self.conn, [(seed, prefilter.text_hash(LONG))])

    def test_old_lookalike_outside_14_day_window_does_not_block_fresh(self):
        self._seed_lookalike(days_ago=30)          # та же шапка годовой/месячной давности — не дубль
        self.feeds = {B: [msg(3, LONG)]}
        client, total = self.collect()
        self.assertEqual(total.get("new", 0), 1)
        self.assertEqual(total.get("repost", 0), 0)

    def test_recent_lookalike_inside_14_day_window_blocks_fresh(self):
        self._seed_lookalike(days_ago=1)           # свежий такой же текст в базе — репост, как раньше
        self.feeds = {B: [msg(3, LONG)]}
        client, total = self.collect()
        self.assertEqual(total.get("new", 0), 0)
        self.assertEqual(total.get("repost", 0), 1)

    def test_collect_passes_14_day_window_and_canonical_to_duplicate_of(self):
        calls = []
        real_duplicate_of = db.duplicate_of

        def spy(conn, text_hash, since=None, canonical_url=""):
            calls.append((since, canonical_url))
            return real_duplicate_of(conn, text_hash, since=since, canonical_url=canonical_url)

        self.feeds = {A: [msg(4, LONG)]}
        with mock.patch.object(db, "duplicate_of", spy):
            asyncio.run(collector.collect(FakeClient(self.feeds), self.st, self.conn, None, log=lambda *a: None))
        self.assertTrue(calls)
        expected_since = int(time.time()) - 14 * 86400
        for since, canonical_url in calls:
            self.assertIsNotNone(since)
            self.assertLessEqual(abs(since - expected_since), 60)
            self.assertTrue(canonical_url.startswith("https://t.me/"))

    def test_second_run_asks_only_newer(self):
        self.collect()
        self.feeds[A].insert(0, msg(5, "Третий длинный текст, непохожий на остальные, чтобы пройти все проверки."))
        client, total = self.collect()
        self.assertEqual(total.get("new", 0), 1)
        self.assertEqual(dict(client.calls)[A], {"limit": 200, "min_id": 4})
        self.assertEqual(db.last_msg_id(self.conn, A), 5)

    def test_broken_channel_does_not_stop_the_run(self):
        _, total = self.collect({A: flood(5)})
        self.assertEqual((total.get("flood_waits", 0), total.get("new", 0)), (1, 2))   # Б прочитан целиком, А отложен
        self.assertEqual(db.last_msg_id(self.conn, A), 0)                              # отметку не двигаем
        self.assertEqual(db.last_msg_id(self.conn, B), 3)
        _, total = self.collect({A: RuntimeError("нет канала")})
        self.assertEqual((total.get("errors", 0), total.get("new", 0)), (1, 0))        # у Б ничего нового, А снова отложен
        self.assertIn("нет канала", (self.st.root / "data" / "collector_error.log").read_text(encoding="utf-8"))

    def test_failed_channel_does_not_poison_shared_seen(self):
        """Пост из упавшего канала не должен считаться репостом в следующем рабочем канале."""
        shared = LONG

        class FailsAfterFirst(FakeClient):
            async def iter_messages(self, cid, **kw):
                if cid == A:
                    yield msg(5, shared)
                    raise RuntimeError("обрыв после прочтения поста")
                async for m in super().iter_messages(cid, **kw):
                    yield m

        self.feeds = {B: [msg(3, shared)]}
        client = FailsAfterFirst(self.feeds)
        total = asyncio.run(collector.collect(client, self.st, self.conn, None, log=lambda *a: None))
        self.assertEqual((total.get("errors"), total.get("new"), total.get("repost", 0)), (1, 1, 0))
        self.assertEqual(self.titles(), ["Б"])
        self.assertEqual((db.last_msg_id(self.conn, A), db.last_msg_id(self.conn, B)), (0, 3))
        self.assertIn("обрыв после прочтения поста",
                      (self.st.root / "data" / "collector_error.log").read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.st.root / "data" / "collector_error.log").stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
