# -*- coding: utf-8 -*-
"""Tavily адаптер: тихий пропуск без ключа, min_interval_min, даты, домены, маскировка.

Все сетевые вызовы замоканы на curator.sources.tavily.post_json — реальных запросов нет.
"""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db
from curator.http_safe import FetchError
from curator.sources.tavily import collect_tavily

KEY = "tvly-test-key-12345"


def noop(*args, **kwargs):
    pass


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def result(**over):
    base = {"title": "Python news title", "url": "https://news.example/python",
            "content": "Some news content about python and tools",
            "published_date": iso(db.now() - 600)}
    base.update(over)
    return base


class TavilyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = SimpleNamespace(root=self.root, min_chars=80)
        env = mock.patch.dict(os.environ, {"TAVILY_API_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)

    def make_source(self, cfg, title="Tavily ex", mode="core", cursor=""):
        db.upsert_source(self.conn, "tavily", title, title, category="Новости", mode=mode,
                         config_json=cfg, cursor=cursor)
        return self.conn.execute("SELECT * FROM sources WHERE kind='tavily' AND external_id=?",
                                 (title,)).fetchone()

    def tavily_fetch(self, payload, capture=None):
        def fake(url, payload_body=None, timeout=20, max_bytes=2_097_152, headers=None,
                 allow_hosts=None, resolver=None, with_headers=False, redact=None, secrets=None):
            if capture is not None:
                capture.append({"url": url, "body": payload_body, "headers": headers,
                                "redact": redact})
            return payload
        return fake

    def test_silent_skip_without_key(self):
        with mock.patch.dict(os.environ, {"TAVILY_API_KEY": ""}):
            source = self.make_source({"query": "python"})
            with mock.patch("curator.sources.tavily.post_json") as fetch:
                result_ = collect_tavily(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()
        self.assertEqual(result_, {})
        row = self.conn.execute("SELECT * FROM source_health WHERE scope='source' AND target=?",
                                (str(source["id"]),)).fetchone()
        self.assertIsNone(row)                                  # без записи в health

    def test_request_body_defaults_and_clamping(self):
        source = self.make_source({"query": "python", "days": 99, "max_results": 99})
        capture = []
        with mock.patch("curator.sources.tavily.post_json",
                        side_effect=self.tavily_fetch({"results": []}, capture)):
            collect_tavily(self.st, self.conn, source, log=noop)
        call = capture[0]
        self.assertEqual(call["url"], "https://api.tavily.com/search")
        self.assertEqual(call["body"]["query"], "python")
        self.assertEqual(call["body"]["topic"], "news")          # по умолчанию
        self.assertEqual(call["body"]["days"], 7)               # потолок 1–7
        self.assertEqual(call["body"]["max_results"], 10)       # потолок ≤10
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(call["redact"], [KEY])                 # ключ маскируется в ошибках

    def test_min_interval_skips_and_cursor_updated(self):
        source = self.make_source({"query": "python", "min_interval_min": 360})
        capture = []
        with mock.patch("curator.sources.tavily.post_json",
                        side_effect=self.tavily_fetch({"results": [result()]}, capture)):
            first = collect_tavily(self.st, self.conn, source, log=noop)
        self.assertEqual(first["new"], 1)
        cursor = self.conn.execute("SELECT cursor FROM sources WHERE id=?",
                                   (source["id"],)).fetchone()[0]
        self.assertGreater(int(cursor), 0)                      # timestamp успешного запроса
        # Сразу после успеха — пропуск без запроса (экономия бесплатного лимита).
        source = self.conn.execute("SELECT * FROM sources WHERE id=?", (source["id"],)).fetchone()
        with mock.patch("curator.sources.tavily.post_json") as fetch:
            second = collect_tavily(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()
        self.assertEqual(second, {})

    def test_min_interval_expired_runs_again(self):
        old = str(db.now() - 361 * 60)
        source = self.make_source({"query": "python", "min_interval_min": 360}, cursor=old)
        with mock.patch("curator.sources.tavily.post_json",
                        side_effect=self.tavily_fetch({"results": []})):
            collect_tavily(self.st, self.conn, source, log=noop)
        cursor = self.conn.execute("SELECT cursor FROM sources WHERE id=?",
                                   (source["id"],)).fetchone()[0]
        self.assertGreater(int(cursor), int(old))

    def test_entries_without_valid_date_skipped(self):
        source = self.make_source({"query": "python"})
        payload = {"results": [result(published_date="не дата"),
                               result(url="https://news.example/ok", published_date=None),
                               result(url="https://news.example/good")]}
        with mock.patch("curator.sources.tavily.post_json",
                        side_effect=self.tavily_fetch(payload)):
            out = collect_tavily(self.st, self.conn, source, log=noop)
        self.assertEqual(out["new"], 1)
        self.assertEqual(out["dropped_no_date"], 2)
        post = self.conn.execute("SELECT link FROM posts").fetchone()
        self.assertEqual(post["link"], "https://news.example/good")

    def test_include_domains_x_com(self):
        source = self.make_source({"query": "python", "include_domains": ["x.com"]})
        capture = []
        with mock.patch("curator.sources.tavily.post_json",
                        side_effect=self.tavily_fetch({"results": []}, capture)):
            collect_tavily(self.st, self.conn, source, log=noop)
        self.assertEqual(capture[0]["body"]["include_domains"], ["x.com"])

    def test_text_title_plus_content_and_external_id(self):
        source = self.make_source({"query": "python"})
        payload = {"results": [result(url="https://news.example/a?utm_source=x")]}
        with mock.patch("curator.sources.tavily.post_json",
                        side_effect=self.tavily_fetch(payload)):
            collect_tavily(self.st, self.conn, source, log=noop)
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertEqual(post["text"], "Python news title\n\nSome news content about python and tools")
        self.assertEqual(post["canonical_url"], "https://news.example/a")   # external_id нормализован

    def test_key_never_in_error_or_health(self):
        source = self.make_source({"query": "python"})

        def boom(url, payload_body=None, **kwargs):
            raise FetchError(f"HTTP 401 for key {KEY}", status=401,
                             redact=kwargs.get("redact"))

        with mock.patch("curator.sources.tavily.post_json", side_effect=boom):
            with self.assertRaises(FetchError) as ctx:
                collect_tavily(self.st, self.conn, source, log=noop)
        self.assertNotIn(KEY, str(ctx.exception))
        row = self.conn.execute("SELECT last_error FROM source_health WHERE scope='source' AND target=?",
                                (str(source["id"]),)).fetchone()
        self.assertNotIn(KEY, row["last_error"])

    def test_second_run_dedups(self):
        source = self.make_source({"query": "python", "min_interval_min": 0})
        payload = {"results": [result()]}
        for _ in range(2):
            with mock.patch("curator.sources.tavily.post_json",
                            side_effect=self.tavily_fetch(payload)):
                out = collect_tavily(self.st, self.conn, source, log=noop)
        self.assertEqual(out["new"], 0)
        self.assertEqual(out["dropped_duplicate"], 1)


if __name__ == "__main__":
    unittest.main()
