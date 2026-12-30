# -*- coding: utf-8 -*-
"""dev.to адаптер: URL режимов tag/query, лимиты, даты, health, дедупликация.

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
from curator.sources.devto import collect_devto


def noop(*args, **kwargs):
    pass


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def article(**over):
    """Штатная статья dev.to: свежая, с описанием и счётчиками."""
    base = {"id": 42, "title": "Cool article about testing",
            "description": "How to keep tests fast and honest",
            "url": "https://dev.to/user/cool-article", "published_at": iso(db.now() - 600),
            "positive_reactions_count": 12, "comments_count": 3}
    base.update(over)
    return base


class DevtoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = SimpleNamespace(root=self.root, min_chars=80)

    def make_source(self, cfg, title="dev.to ex", mode="core"):
        db.upsert_source(self.conn, "devto", title, title, category="IT", mode=mode,
                         config_json=cfg)
        return self.conn.execute("SELECT * FROM sources WHERE kind='devto' AND external_id=?",
                                 (title,)).fetchone()

    def devto_fetch(self, payload, capture=None):
        def fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
                 resolver=None, with_headers=False):
            if capture is not None:
                capture.append(url)
            return json.dumps(payload).encode()
        return fake

    def test_tag_mode_url_and_text(self):
        source = self.make_source({"tag": "python", "days": 7, "limit": 20})
        capture = []
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=self.devto_fetch([article()], capture)):
            result = collect_devto(self.st, self.conn, source, log=noop)
        self.assertEqual(capture[0], "https://dev.to/api/articles?tag=python&top=7&per_page=20")
        self.assertEqual(result["new"], 1)
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertEqual(post["msg_id"], 42)                    # external_id = str(id)
        self.assertEqual(post["link"], "https://dev.to/user/cool-article")
        self.assertEqual(post["text"],
                         "Cool article about testing\n\nHow to keep tests fast and honest\n\n"
                         "реакции: 12 · комментарии: 3")

    def test_user_agent_header_is_browser_like_without_python_urllib(self):
        from curator.http_safe import DEFAULT_USER_AGENT as HTTP_USER_AGENT
        from curator.sources.devto import USER_AGENT
        source = self.make_source({"tag": "python"})
        captured = []

        def fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
                 resolver=None, with_headers=False):
            captured.append(headers)
            return json.dumps([article()]).encode()

        with mock.patch("curator.sources._util.fetch_bytes", side_effect=fake):
            result = collect_devto(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 1)
        self.assertEqual(USER_AGENT, HTTP_USER_AGENT)
        headers = captured[0] or {}
        ua = headers.get("User-Agent") or headers.get("user-agent") or ""
        self.assertEqual(ua, USER_AGENT)
        self.assertTrue(ua.startswith("Mozilla/5.0"))
        self.assertIn("tg-curator", ua)
        self.assertNotIn("Python-urllib", ua)
        self.assertNotIn("Python", ua)

    def test_query_mode_url(self):
        source = self.make_source({"query": "sqlite"})
        capture = []
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=self.devto_fetch([article(id=9)], capture)):
            result = collect_devto(self.st, self.conn, source, log=noop)
        self.assertEqual(capture[0],
                         "https://dev.to/api/articles/search?q=sqlite&top=7&per_page=20")
        self.assertEqual(result["new"], 1)

    def test_tag_has_priority_over_query(self):
        source = self.make_source({"tag": "python", "query": "sqlite"})
        capture = []
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=self.devto_fetch([article()], capture)):
            collect_devto(self.st, self.conn, source, log=noop)
        self.assertIn("/api/articles?tag=python", capture[0])

    def test_limit_clamped_to_hard_cap(self):
        source = self.make_source({"tag": "python", "limit": 500})
        capture = []
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=self.devto_fetch([], capture)):
            collect_devto(self.st, self.conn, source, log=noop)
        self.assertIn("per_page=30", capture[0])                # жёсткий потолок за проход

    def test_missing_tag_and_query_raises_without_fetch(self):
        source = self.make_source({})
        with mock.patch("curator.sources._util.fetch_bytes") as fetch:
            with self.assertRaises(ValueError):
                collect_devto(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()

    def test_invalid_date_skipped_not_stamped_now(self):
        source = self.make_source({"tag": "python"})
        payload = [article(published_at="не дата"), article(id=43)]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.devto_fetch(payload)):
            result = collect_devto(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["dropped_no_date"], 1)
        post = self.conn.execute("SELECT msg_id FROM posts").fetchone()
        self.assertEqual(post["msg_id"], 43)

    def test_missing_counts_omitted_from_text(self):
        source = self.make_source({"tag": "python"})
        payload = [article(positive_reactions_count=None, comments_count=None)]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.devto_fetch(payload)):
            collect_devto(self.st, self.conn, source, log=noop)
        text = self.conn.execute("SELECT text FROM posts").fetchone()["text"]
        self.assertEqual(text, "Cool article about testing\n\nHow to keep tests fast and honest")

    def test_peripheral_short_description_dropped(self):
        source = self.make_source({"tag": "python"}, mode="peripheral")
        payload = [article(title="коротко")]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.devto_fetch(payload)):
            result = collect_devto(self.st, self.conn, source, log=noop)
        self.assertEqual(result["dropped_short"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)

    def test_429_sets_pause_and_next_run_skipped(self):
        source = self.make_source({"tag": "python"})
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=FetchError("HTTP 429", status=429)):
            with self.assertRaises(FetchError):
                collect_devto(self.st, self.conn, source, log=noop)
        row = self.conn.execute("SELECT last_status, cooldown_until FROM source_health "
                                "WHERE scope='source' AND target=?", (str(source["id"]),)).fetchone()
        self.assertEqual(row["last_status"], 429)
        self.assertGreaterEqual(row["cooldown_until"], db.now() + 15 * 60 - 10)
        with mock.patch("curator.sources._util.fetch_bytes") as fetch:
            result = collect_devto(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()
        self.assertEqual(result, {})

    def test_second_run_dedups(self):
        source = self.make_source({"tag": "python"})
        payload = [article()]
        for _ in range(2):
            with mock.patch("curator.sources._util.fetch_bytes",
                            side_effect=self.devto_fetch(payload)):
                result = collect_devto(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["dropped_duplicate"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
