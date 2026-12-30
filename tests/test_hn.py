# -*- coding: utf-8 -*-
"""Hacker News адаптер: режимы top/search, min_score, комментарии, даты, health, дедупликация.

Все сетевые вызовы замоканы на curator.sources._util.fetch_bytes — реальных запросов нет.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db
from curator.http_safe import FetchError
from curator.sources import collect_all_sources, sync_sources
from curator.sources.hn import collect_hn

def noop(*args, **kwargs):
    pass


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def item(idx, **over):
    """Штатный Firebase item (story): свежий, с url, score=100."""
    base = {"id": 100 + idx, "type": "story", "by": f"user{idx}", "time": db.now() - 600,
            "title": f"Story {idx} about python and tools", "url": f"https://blog.example/{idx}",
            "score": 100, "descendants": 5}
    base.update(over)
    return base


def hn_fetch(items, kids=()):
    """Фейк fetch_bytes для Firebase: topstories.json → список id, /v0/item/<id>.json → item."""
    by_id = {it["id"]: it for it in items}
    for kid in kids:
        by_id[kid["id"]] = kid
    calls = []

    def fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
             resolver=None, with_headers=False):
        calls.append(url)
        if url.endswith("topstories.json"):
            return json.dumps([it["id"] for it in items]).encode()
        if "/v0/item/" in url:
            item_id = int(url.rsplit("/", 1)[1].split(".")[0])
            if item_id not in by_id:
                raise FetchError("HTTP 404", status=404)
            return json.dumps(by_id[item_id]).encode()
        raise AssertionError(f"неожиданный url: {url}")

    fake.calls = calls
    return fake


def algolia_fetch(hits):
    calls = []

    def fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
             resolver=None, with_headers=False):
        calls.append(url)
        if "hn.algolia.com" in url:
            return json.dumps({"hits": hits, "nbHits": len(hits)}).encode()
        raise AssertionError(f"неожиданный url: {url}")

    fake.calls = calls
    return fake


class SourceTestsMixin:
    """Общая обвязка: временная база и st."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = SimpleNamespace(root=self.root, min_chars=80)

    def make_source(self, cfg, title="HN", kind="hn", mode="core", url=""):
        db.upsert_source(self.conn, kind, title, title, url=url, category="IT", mode=mode,
                         config_json=cfg)
        return self.conn.execute("SELECT * FROM sources WHERE kind=? AND external_id=?",
                                 (kind, title)).fetchone()


class TopTests(SourceTestsMixin, unittest.TestCase):
    def make(self, **over):
        cfg = {"mode_hn": "top", "limit": 10, "min_score": 50}
        cfg.update(over)
        return self.make_source(cfg)

    def test_top_parses_filters_min_score_and_keeps_threshold(self):
        source = self.make()
        items = [item(1, score=100), item(2, score=60), item(3, score=10), item(4, score=50)]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items)):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 3)                      # 10 отфильтрован; 50 == порог проходит
        self.assertEqual(result["dropped_score"], 1)
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertEqual(post["msg_id"], 101)                   # external_id = str(id)
        self.assertEqual(post["link"], "https://blog.example/1")
        self.assertTrue(post["text"].startswith("Story 1"))
        self.assertEqual(post["canonical_url"], "https://blog.example/1")

    def test_top_limit_caps_item_requests(self):
        source = self.make(limit=3)
        items = [item(i) for i in range(1, 8)]                  # 7 id в топе
        fake = hn_fetch(items)
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=fake):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 3)
        item_calls = [c for c in fake.calls if "/v0/item/" in c]
        self.assertEqual(len(item_calls), 3)                    # последовательно, не больше limit

    def test_deleted_dead_and_no_title_skipped(self):
        source = self.make()
        items = [item(1, deleted=True), item(2, dead=True), item(3, title=""), item(4)]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items)):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["dropped_skip"], 3)

    def test_no_time_skipped_not_stamped_now(self):
        source = self.make()
        items = [item(1, time=None), item(2)]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items)):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["dropped_no_date"], 1)
        post = self.conn.execute("SELECT text FROM posts").fetchone()
        self.assertTrue(post["text"].startswith("Story 2"))

    def test_ask_hn_falls_back_to_item_page(self):
        source = self.make()
        items = [item(1, url="")]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items)):
            collect_hn(self.st, self.conn, source, log=noop)
        post = self.conn.execute("SELECT link FROM posts").fetchone()
        self.assertEqual(post["link"], "https://news.ycombinator.com/item?id=101")

    def test_include_comments_appends_at_most_two(self):
        source = self.make(include_comments=True)
        kids = [{"id": 900, "by": "alice", "text": "<p>First &amp; short</p><script>x()</script>"},
                {"id": 901, "text": "second comment"},
                {"id": 902, "text": "third must stay unfetched"}]
        items = [item(1, kids=[900, 901, 902])]
        fake = hn_fetch(items, kids)
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=fake):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 1)
        text = self.conn.execute("SELECT text FROM posts").fetchone()["text"]
        self.assertIn("💬 alice: First & short", text)          # HTML очищен общим хелпером
        self.assertIn("second comment", text)
        self.assertNotIn("third", text)                         # только 2 верхних
        self.assertNotIn("script", text)

    def test_comment_failure_does_not_kill_pass(self):
        source = self.make(include_comments=True)
        kids = [{"id": 901, "text": "second comment"}]
        items = [item(1, kids=[555, 901])]                      # 555 отсутствует → 404
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items, kids)):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 1)
        text = self.conn.execute("SELECT text FROM posts").fetchone()["text"]
        self.assertIn("second comment", text)

    def test_peripheral_short_title_dropped_by_prefilter(self):
        source = self.make_source({"mode_hn": "top", "min_score": 50}, mode="peripheral")
        items = [item(1, title="коротко")]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items)):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["dropped_short"], 1)


class SearchTests(SourceTestsMixin, unittest.TestCase):
    def hit(self, **over):
        base = {"objectID": "1", "title": "Show HN: a tool", "url": "https://tool.example",
                "points": 120, "created_at_i": db.now() - 3600, "author": "dev"}
        base.update(over)
        return base

    def test_search_url_parse_and_min_score(self):
        source = self.make_source({"mode_hn": "search", "query": "self-hosted",
                                   "lookback_hours": 24, "min_score": 10, "limit": 5})
        hits = [self.hit(), self.hit(objectID="2", points=9), self.hit(objectID="3", points=10)]
        fake = algolia_fetch(hits)
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=fake):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 2)
        self.assertEqual(result["dropped_score"], 1)            # 9 < 10
        url = fake.calls[0]
        self.assertIn("hn.algolia.com/api/v1/search_by_date?", url)
        self.assertIn("query=self-hosted", url)
        self.assertIn("tags=story", url)
        self.assertIn("hitsPerPage=5", url)
        self.assertIn("created_at_i%3E", url)                   # numericFilters по окну

    def test_search_without_url_falls_back_to_item_page(self):
        source = self.make_source({"query": "ask hn", "min_score": 0})
        hits = [self.hit(url=None)]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=algolia_fetch(hits)):
            collect_hn(self.st, self.conn, source, log=noop)
        post = self.conn.execute("SELECT link FROM posts").fetchone()
        self.assertEqual(post["link"], "https://news.ycombinator.com/item?id=1")

    def test_search_hit_without_date_skipped(self):
        source = self.make_source({"query": "anything", "min_score": 0})
        hits = [self.hit(created_at_i=None)]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=algolia_fetch(hits)):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["dropped_no_date"], 1)

    def test_search_requires_query(self):
        source = self.make_source({"mode_hn": "search"})
        with mock.patch("curator.sources._util.fetch_bytes") as fetch:
            with self.assertRaises(ValueError):
                collect_hn(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()


class HealthTests(SourceTestsMixin, unittest.TestCase):
    def test_429_sets_pause_and_next_run_skipped(self):
        source = self.make_source({"mode_hn": "top"})
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=FetchError("HTTP 429", status=429)):
            with self.assertRaises(FetchError):
                collect_hn(self.st, self.conn, source, log=noop)
        row = self.conn.execute("SELECT last_status, cooldown_until FROM source_health "
                                "WHERE scope='source' AND target=?", (str(source["id"]),)).fetchone()
        self.assertEqual(row["last_status"], 429)
        self.assertGreaterEqual(row["cooldown_until"], db.now() + 15 * 60 - 10)
        with mock.patch("curator.sources._util.fetch_bytes") as fetch:
            result = collect_hn(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()                               # на паузе запросов нет
        self.assertEqual(result, {})

    def test_403_sets_six_hour_pause(self):
        source = self.make_source({"mode_hn": "top"})
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=FetchError("HTTP 403", status=403)):
            with self.assertRaises(FetchError):
                collect_hn(self.st, self.conn, source, log=noop)
        row = self.conn.execute("SELECT cooldown_until FROM source_health "
                                "WHERE scope='source' AND target=?", (str(source["id"]),)).fetchone()
        self.assertGreaterEqual(row["cooldown_until"], db.now() + 6 * 3600 - 60)


class DedupTests(SourceTestsMixin, unittest.TestCase):
    def test_second_run_dedups_by_hash(self):
        source = self.make_source({"mode_hn": "top", "min_score": 0})
        items = [item(1)]
        for _ in range(2):
            with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items)):
                result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["dropped_duplicate"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 1)

    def test_canonical_url_dedup_from_other_source(self):
        source = self.make_source({"mode_hn": "top", "min_score": 0})
        other = self.make_source({}, title="Other", kind="rss", url="https://other.example/feed")
        db.add_source_posts(self.conn, other["id"], [
            {"external_id": "seed", "date": db.now() - 3600, "text": "совсем другой текст",
             "link": "https://blog.example/1", "canonical_url": "https://blog.example/1"}])
        items = [item(1, title="Story 1 with a totally different wording")]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=hn_fetch(items)):
            result = collect_hn(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)                      # тот же canonical_url, другой текст
        self.assertEqual(result["dropped_duplicate"], 1)


class RegistryTests(SourceTestsMixin, unittest.TestCase):
    def test_sync_sources_keeps_config_json_and_title_external_id(self):
        st = SimpleNamespace(sources=(SimpleNamespace(
            kind="hn", url="", title="HN top", category="IT", mode="peripheral",
            config_json='{"mode_hn":"top","min_score":50}'),))
        added = sync_sources(st, self.conn, log=noop)
        self.assertEqual(added, 1)
        row = self.conn.execute("SELECT * FROM sources WHERE kind='hn'").fetchone()
        self.assertEqual(row["external_id"], "HN top")          # без url внешний id — title
        self.assertEqual(row["url"], "")
        self.assertEqual(row["config_json"], '{"mode_hn":"top","min_score":50}')
        # Повторный запуск не плодит дубли.
        self.assertEqual(sync_sources(st, self.conn, log=noop), 0)

    def test_collect_all_sources_handles_all_four_kinds(self):
        feed = f"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>T</title>
<item><title>Rss item</title><link>https://ex.com/a</link><description>Rss body</description>
<pubDate>{datetime.now(timezone.utc):%a, %d %b %Y %H:%M:%S} GMT</pubDate><guid>g1</guid></item>
</channel></rss>"""
        article = {"id": 7, "title": "Dev article", "description": "about dev",
                   "url": "https://dev.to/x/7", "published_at": iso(db.now() - 600),
                   "positive_reactions_count": 3, "comments_count": 1}
        repo = {"full_name": "owner/proj", "stargazers_count": 10, "language": "Python",
                "description": "about proj", "html_url": "https://github.com/owner/proj",
                "created_at": iso(db.now() - 600)}
        db.upsert_source(self.conn, "rss", "RSS ex", url="https://ex.com/feed", mode="core")
        self.make_source({"mode_hn": "top", "min_score": 0}, title="HN ex")
        db.upsert_source(self.conn, "devto", "devto ex", config_json={"tag": "python"}, mode="core")
        db.upsert_source(self.conn, "github", "github ex",
                         config_json={"mode_github": "repos", "min_stars": 0}, mode="core")

        def rss_fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
                     resolver=None, with_headers=False):
            return (feed.encode(), {}) if with_headers else feed.encode()

        def api_fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
                     resolver=None, with_headers=False):
            # hn/devto/github ходят через один _util.fetch_bytes — разводим по URL.
            if "hacker-news.firebaseio.com" in url:
                return hn_fetch([item(1)])(url)
            if "dev.to" in url:
                return json.dumps([article]).encode()
            if "api.github.com" in url:
                return json.dumps({"items": [repo]}).encode()
            raise AssertionError(f"неожиданный url: {url}")

        with mock.patch("curator.sources.rss.fetch_bytes", side_effect=rss_fake), \
             mock.patch("curator.sources._util.fetch_bytes", side_effect=api_fake):
            total = collect_all_sources(self.st, self.conn, log=noop)
        self.assertEqual(total.get("new"), 4)
        counts = self.conn.execute("SELECT source_id, COUNT(*) c FROM posts GROUP BY source_id").fetchall()
        self.assertEqual(len(counts), 4)                        # каждый вид внёс свой пост
        self.assertTrue(all(row["c"] == 1 for row in counts))


if __name__ == "__main__":
    unittest.main()
