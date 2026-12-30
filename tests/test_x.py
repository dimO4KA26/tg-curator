# -*- coding: utf-8 -*-
"""Источник kind="x": тонкая обёртка над RSS, хранится как source_kind="x"."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import config, db
from curator.sources import ADAPTERS

FEED = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>X user</title>
<item><title>Tweet text about python</title><link>https://x.com/user/status/1</link>
<description>Tweet body about python and tools</description>
<pubDate>{when}</pubDate><guid>https://x.com/user/status/1</guid></item>
</channel></rss>"""


def noop(*args, **kwargs):
    pass


class XTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = SimpleNamespace(root=self.root, min_chars=80)

    def test_x_in_adapters_and_saved_as_x(self):
        self.assertIn("x", ADAPTERS)
        self.assertIn("tavily", ADAPTERS)
        self.assertIn("reddit", ADAPTERS)
        db.upsert_source(self.conn, "x", "https://nitter.example/user/rss", "X: user",
                         url="https://nitter.example/user/rss", category="Соцсети", mode="core")
        source = self.conn.execute("SELECT * FROM sources WHERE kind='x'").fetchone()
        when = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        feed = FEED.format(when=when).encode()

        def fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
                 resolver=None, with_headers=False):
            return (feed, {}) if with_headers else feed

        with mock.patch("curator.sources.rss.fetch_bytes", side_effect=fake):
            out = ADAPTERS["x"](self.st, self.conn, source, log=noop)
        self.assertEqual(out["new"], 1)
        row = self.conn.execute(
            "SELECT s.kind, p.text FROM posts p JOIN sources s ON s.id = p.source_id").fetchone()
        self.assertEqual(row["kind"], "x")                      # хранится как source_kind="x"
        self.assertIn("Tweet", row["text"])

    def test_config_requires_url_for_x(self):
        text = """
[telegram]
channels = []
[sources]
list = [
  { kind = "x", url = "https://nitter.example/user/rss", title = "X: user", category = "Соцсети", mode = "peripheral" },
]
"""
        (self.root / "config.toml").write_text(text, encoding="utf-8")
        st = config.load(self.root / "config.toml", env=False)
        self.assertEqual((st.sources[0].kind, st.sources[0].url), ("x", "https://nitter.example/user/rss"))
        (self.root / "config.toml").write_text(text.replace('url = "https://nitter.example/user/rss"', 'url = ""'),
                                               encoding="utf-8")
        with self.assertRaisesRegex(config.ConfigError, "url"):
            config.load(self.root / "config.toml", env=False)


if __name__ == "__main__":
    unittest.main()
