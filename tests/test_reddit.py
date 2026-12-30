# -*- coding: utf-8 -*-
"""Reddit адаптер: OAuth (кэш токена, min_score, fallback_rss, паузы) и RSS-режим.

Все сетевые вызовы замоканы на curator.sources.reddit.{post_json,fetch_json,fetch_bytes}.
"""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db, health
from curator.http_safe import FetchError
from curator.sources.reddit import clear_token_cache, collect_reddit

CID = "cid-test-123"
CSECRET = "csecret-test-456"


def noop(*args, **kwargs):
    pass


def oauth_post(**over):
    base = {"id": "abc123", "name": "t3_abc123", "title": "Post title about python",
            "selftext": "Post body with details", "selftext_html": "",
            "created_utc": db.now() - 600, "score": 100,
            "permalink": "/r/python/comments/abc123/post_title/", "subreddit": "python",
            "url": "https://example.com/article"}
    base.update(over)
    return base


def listing(*posts):
    return {"data": {"children": [{"data": p} for p in posts]}}


RSS_FEED = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>r/python</title>
<item><title>RSS post title</title><link>https://www.reddit.com/r/python/comments/xyz/rss_post/</link>
<description>&lt;p&gt;RSS post body&lt;/p&gt;</description>
<pubDate>{when}</pubDate><guid>https://www.reddit.com/r/python/comments/xyz/rss_post/</guid></item>
</channel></rss>"""


def rss_feed():
    when = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return RSS_FEED.format(when=when).encode()


class RedditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = SimpleNamespace(root=self.root, min_chars=80)
        clear_token_cache()
        self.addCleanup(clear_token_cache)
        env = mock.patch.dict(os.environ, {"REDDIT_CLIENT_ID": CID,
                                           "REDDIT_CLIENT_SECRET": CSECRET})
        env.start()
        self.addCleanup(env.stop)

    def make_source(self, cfg, title="Reddit ex", mode="core"):
        db.upsert_source(self.conn, "reddit", title, title, category="IT", mode=mode,
                         config_json=cfg)
        return self.conn.execute("SELECT * FROM sources WHERE kind='reddit' AND external_id=?",
                                 (title,)).fetchone()

    def token_fake(self, capture=None):
        def fake(url, payload_body=None, timeout=20, max_bytes=2_097_152, headers=None,
                 allow_hosts=None, resolver=None, with_headers=False, redact=None, secrets=None):
            if capture is not None:
                capture.append({"url": url, "body": payload_body, "headers": headers})
            return {"access_token": "tok-1", "expires_in": 3600}
        return fake

    def listing_fake(self, payload, capture=None):
        def fake(url, headers=None):
            if capture is not None:
                capture.append({"url": url, "headers": headers})
            return payload
        return fake

    def test_oauth_token_cached_and_listing_url(self):
        source = self.make_source({"subreddit": "python", "sort": "top", "limit": 10})
        tokens, listings = [], []
        with mock.patch("curator.sources.reddit.post_json", side_effect=self.token_fake(tokens)), \
             mock.patch("curator.sources.reddit.fetch_json",
                        side_effect=self.listing_fake(listing(oauth_post()), listings)):
            first = collect_reddit(self.st, self.conn, source, log=noop)
        self.assertEqual(first["new"], 1)
        self.assertEqual(tokens[0]["url"], "https://www.reddit.com/api/v1/access_token")
        self.assertEqual(tokens[0]["body"], {"grant_type": "client_credentials"})
        self.assertIn("Basic ", tokens[0]["headers"]["Authorization"])
        self.assertIn("/r/python/top?", listings[0]["url"])
        self.assertIn("limit=10", listings[0]["url"])
        self.assertIn("t=day", listings[0]["url"])
        self.assertEqual(listings[0]["headers"]["Authorization"], "Bearer tok-1")
        # Второй проход — токен из кэша, нового POST нет.
        source = self.conn.execute("SELECT * FROM sources WHERE id=?", (source["id"],)).fetchone()
        with mock.patch("curator.sources.reddit.post_json", side_effect=self.token_fake(tokens)), \
             mock.patch("curator.sources.reddit.fetch_json",
                        side_effect=self.listing_fake(listing(oauth_post()), listings)):
            collect_reddit(self.st, self.conn, source, log=noop)
        self.assertEqual(len(tokens), 1)                        # кэш до истечения

    def test_min_score_filter(self):
        source = self.make_source({"subreddit": "python", "min_score": 50})
        payload = listing(oauth_post(score=100), oauth_post(id="low", name="t3_low", score=10))
        with mock.patch("curator.sources.reddit.post_json", side_effect=self.token_fake()), \
             mock.patch("curator.sources.reddit.fetch_json", side_effect=self.listing_fake(payload)):
            out = collect_reddit(self.st, self.conn, source, log=noop)
        self.assertEqual(out["new"], 1)
        self.assertEqual(out["dropped_score"], 1)

    def test_silent_skip_without_keys(self):
        with mock.patch.dict(os.environ, {"REDDIT_CLIENT_ID": "", "REDDIT_CLIENT_SECRET": ""}):
            source = self.make_source({"subreddit": "python"})
            with mock.patch("curator.sources.reddit.post_json") as fetch, \
                 mock.patch("curator.sources.reddit.fetch_json") as listing_fetch:
                out = collect_reddit(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()
        listing_fetch.assert_not_called()
        self.assertEqual(out, {})
        row = self.conn.execute("SELECT * FROM source_health WHERE scope='source' AND target=?",
                                (str(source["id"]),)).fetchone()
        self.assertIsNone(row)

    def test_fallback_rss_without_keys(self):
        with mock.patch.dict(os.environ, {"REDDIT_CLIENT_ID": "", "REDDIT_CLIENT_SECRET": ""}):
            source = self.make_source({"subreddit": "python", "fallback_rss": True})
            with mock.patch("curator.sources.reddit.fetch_bytes",
                            return_value=rss_feed()) as fetch:
                out = collect_reddit(self.st, self.conn, source, log=noop)
        fetch.assert_called_once()
        self.assertIn("/r/python/top/.rss", fetch.call_args[0][0])
        self.assertEqual(out["new"], 1)

    def test_rss_mode(self):
        source = self.make_source({"subreddit": "r/python", "reddit_mode": "rss"})
        with mock.patch("curator.sources.reddit.fetch_bytes", return_value=rss_feed()) as fetch:
            out = collect_reddit(self.st, self.conn, source, log=noop)
        self.assertIn("https://www.reddit.com/r/python/top/.rss?t=day", fetch.call_args[0][0])
        self.assertEqual(out["new"], 1)
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertIn("RSS post title", post["text"])
        self.assertIn("RSS post body", post["text"])

    def test_strict_subreddit_validation(self):
        for bad in ("../etc", "a b", "ab", "x" * 21, "python;rm", ""):
            with self.subTest(bad=bad):
                source = self.make_source({"subreddit": bad}, title=f"bad-{bad!r}")
                with mock.patch("curator.sources.reddit.post_json") as fetch:
                    with self.assertRaises(ValueError):
                        collect_reddit(self.st, self.conn, source, log=noop)
                fetch.assert_not_called()

    def test_403_sets_six_hour_pause(self):
        source = self.make_source({"subreddit": "python"})
        with mock.patch("curator.sources.reddit.post_json", side_effect=self.token_fake()), \
             mock.patch("curator.sources.reddit.fetch_json",
                        side_effect=FetchError("HTTP 403", status=403)):
            with self.assertRaises(FetchError):
                collect_reddit(self.st, self.conn, source, log=noop)
        row = self.conn.execute("SELECT last_status, cooldown_until FROM source_health "
                                "WHERE scope='source' AND target=?", (str(source["id"]),)).fetchone()
        self.assertEqual(row["last_status"], 403)
        self.assertGreaterEqual(row["cooldown_until"], db.now() + 6 * 3600 - 60)
        with mock.patch("curator.sources.reddit.fetch_json") as fetch:
            out = collect_reddit(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()
        self.assertEqual(out, {})

    def test_429_sets_pause(self):
        source = self.make_source({"subreddit": "python"})
        with mock.patch("curator.sources.reddit.post_json", side_effect=self.token_fake()), \
             mock.patch("curator.sources.reddit.fetch_json",
                        side_effect=FetchError("HTTP 429", status=429)):
            with self.assertRaises(FetchError):
                collect_reddit(self.st, self.conn, source, log=noop)
        self.assertTrue(health.is_cooling_down(self.conn, "source", str(source["id"])))

    def test_oauth_post_text_and_link(self):
        source = self.make_source({"subreddit": "python"})
        payload = listing(oauth_post(selftext="", selftext_html="<p>HTML <b>body</b></p>"))
        with mock.patch("curator.sources.reddit.post_json", side_effect=self.token_fake()), \
             mock.patch("curator.sources.reddit.fetch_json", side_effect=self.listing_fake(payload)):
            collect_reddit(self.st, self.conn, source, log=noop)
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertEqual(post["text"], "Post title about python\n\nHTML body")
        self.assertEqual(post["link"], "https://www.reddit.com/r/python/comments/abc123/post_title/")


if __name__ == "__main__":
    unittest.main()
