# -*- coding: utf-8 -*-
"""RSS/Atom адаптер: разбор форматов, безопасный XML, даты, 304, health, дедупликация."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db, health
from curator.http_safe import FetchError
from curator.sources import collect_all_sources, sync_sources
from curator.sources.rss import collect_rss, parse_feed

RSS2 = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>T</title>
<item><title>A</title><link>https://ex.com/a?utm_source=x&amp;utm_campaign=y</link>
<description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;script&gt;evil()&lt;/script&gt;&lt;style&gt;x{color:red}&lt;/style&gt;&lt;/p&gt;</description>
<pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate><guid>g1</guid></item>
</channel></rss>"""

ATOM_YT = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
<entry>
<title>Yt</title><link href="https://youtu.be/1"/>
<media:description>&lt;p&gt;video desc &lt;script&gt;x&lt;/script&gt;&lt;/p&gt;</media:description>
<published>2024-01-01T10:00:00Z</published><id>yt1</id></entry></feed>"""

ATOM_ARXIV = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>arXiv paper</title><link href="https://arxiv.org/abs/2401.00001"/>
<summary>Abstract text here.</summary>
<updated>2024-01-02T12:30:00+00:00</updated><id>arxiv:2401.00001</id></entry></feed>"""

RDF = """<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
 xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<item><title>RDF item</title><link>https://ex.com/rdf</link>
<description>RDF body</description><dc:date>Mon, 01 Jan 2024 10:00:00 GMT</dc:date>
<guid>rdf1</guid></item></rdf:RDF>"""

DTD = """<?xml version="1.0"?>
<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<rss version="2.0"><channel><item><title>e</title></item></channel></rss>"""

NO_DATE = """<?xml version="1.0"?>
<rss version="2.0"><channel><item><title>No date</title>
<link>https://ex.com/nodate</link><description>body</description></item></channel></rss>"""

BAD_DATE = """<?xml version="1.0"?>
<rss version="2.0"><channel><item><title>Bad date</title>
<link>https://ex.com/baddate</link><description>body</description>
<pubDate>не дата</pubDate></item></channel></rss>"""


def recent_rss(link="https://ex.com/a", text="Hello world", external="g1"):
    when = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return f"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>T</title>
<item><title>A</title><link>{link}</link>
<description>{text}</description>
<pubDate>{when}</pubDate><guid>{external}</guid></item>
</channel></rss>"""


class ParseTests(unittest.TestCase):
    def test_rss_20_item(self):
        (item,) = parse_feed(RSS2)
        self.assertEqual(item["title"], "A")
        self.assertEqual(item["link"], "https://ex.com/a?utm_source=x&utm_campaign=y")
        self.assertEqual(item["external_id"], "g1")
        self.assertEqual(item["date"], 1704103200)
        # script/style убраны, теги раскрыты, пробелы нормализованы
        self.assertEqual(item["text"], "Hello world")
        self.assertNotIn("script", item["text"])
        self.assertNotIn("<", item["text"])

    def test_atom_youtube_media_description(self):
        (item,) = parse_feed(ATOM_YT)
        self.assertEqual(item["link"], "https://youtu.be/1")
        self.assertEqual(item["external_id"], "yt1")
        self.assertEqual(item["date"], 1704103200)
        self.assertEqual(item["text"], "video desc")

    def test_atom_arxiv(self):
        (item,) = parse_feed(ATOM_ARXIV)
        self.assertEqual(item["link"], "https://arxiv.org/abs/2401.00001")
        self.assertEqual(item["external_id"], "arxiv:2401.00001")
        self.assertEqual(item["date"], 1704198600)
        self.assertEqual(item["text"], "Abstract text here.")

    def test_rdf_rss_10(self):
        (item,) = parse_feed(RDF)
        self.assertEqual(item["link"], "https://ex.com/rdf")
        self.assertEqual(item["external_id"], "rdf1")
        self.assertEqual(item["date"], 1704103200)
        self.assertEqual(item["text"], "RDF body")

    def test_dtd_and_entities_rejected(self):
        for xml in (DTD, DTD.replace("<!ENTITY", "<!entity")):
            with self.subTest(xml=xml[:40]):
                with self.assertRaises(ValueError):
                    parse_feed(xml)

    def test_invalid_xml_rejected(self):
        with self.assertRaises(ValueError):
            parse_feed("<rss><channel><item>")

    def test_no_date_and_bad_date_stay_none(self):
        (item,) = parse_feed(NO_DATE)
        self.assertIsNone(item["date"])
        (item,) = parse_feed(BAD_DATE)
        self.assertIsNone(item["date"])


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.source_id = db.upsert_source(self.conn, "rss", "https://ex.com/feed", "Example",
                                          url="https://ex.com/feed", category="IT", mode="core")
        self.source = db.sources(self.conn, kinds="rss")[0]

    def _patch_fetch(self, body, resp_headers=None, status=0):
        def fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None, resolver=None,
                 with_headers=False):
            if status:
                raise FetchError(f"HTTP {status}", status=status, retryable=status >= 500)
            return (body, resp_headers or {}) if with_headers else body
        return mock.patch("curator.sources.rss.fetch_bytes", side_effect=fake)

    def test_collect_rss_writes_posts_and_dedups(self):
        with self._patch_fetch(RSS2.encode(), {"ETag": '"abc"', "Last-Modified": "Mon, 01 Jan 2024 10:00:00 GMT"}):
            result = collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        self.assertEqual(result.get("new"), 1)
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertEqual(post["source_id"], self.source_id)
        self.assertEqual(post["category"], "IT")
        self.assertEqual(post["canonical_url"], "https://ex.com/a")   # трекинг вырезан
        self.assertEqual(post["text"], "Hello world")
        # cursor сохранил ETag/Last-Modified
        cursor = db.sources(self.conn, kinds="rss")[0]["cursor"]
        self.assertEqual(json.loads(cursor)["etag"], '"abc"')

    def test_second_run_dedups_by_canonical_and_hash(self):
        feed = recent_rss().encode()
        with self._patch_fetch(feed, {"ETag": '"abc"'}):
            collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        with self._patch_fetch(feed, {"ETag": '"abc"'}):
            result = collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        self.assertEqual(result.get("new"), 0)
        self.assertEqual(result.get("dropped_duplicate"), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 1)

    def test_old_post_outside_14_day_window_not_deduped(self):
        # той же шапки, но давностью 30 дней — вне окна, не дубль
        old = db.now() - 30 * 86400
        db.add_source_posts(self.conn, self.source_id, [
            {"external_id": "old1", "date": old, "text": "Hello world",
             "link": "https://ex.com/a", "canonical_url": "https://ex.com/a"}])
        with self._patch_fetch(recent_rss().encode(), {"ETag": '"abc"'}):
            result = collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        self.assertEqual(result.get("new"), 1)

    def test_no_date_entry_skipped_not_stamped_now(self):
        with self._patch_fetch(NO_DATE.encode(), {"ETag": '"n"'}):
            result = collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        self.assertEqual(result.get("new"), 0)
        self.assertEqual(result.get("dropped_no_date"), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)

    def test_bad_date_entry_skipped(self):
        with self._patch_fetch(BAD_DATE.encode(), {"ETag": '"n"'}):
            result = collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        self.assertEqual(result.get("dropped_no_date"), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)

    def test_304_not_modified_skips_parse(self):
        with self._patch_fetch(b"", status=304):
            result = collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        self.assertEqual(result, {})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)
        # успех записан, пауза снята
        row = self.conn.execute("SELECT fail_count FROM source_health WHERE scope='source' AND target=?",
                               (str(self.source_id),)).fetchone()
        self.assertEqual(row[0], 0)

    def test_fetch_error_records_failure_and_raises(self):
        with self._patch_fetch(b"", status=500):
            with self.assertRaises(FetchError):
                collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        row = self.conn.execute("SELECT fail_count, last_status FROM source_health WHERE scope='source' AND target=?",
                               (str(self.source_id),)).fetchone()
        self.assertEqual((row[0], row[1]), (1, 500))

    def test_cooling_down_skips_source(self):
        health.record_failure(self.conn, "source", str(self.source_id), status=429, error="rate")
        self.assertTrue(health.is_cooling_down(self.conn, "source", str(self.source_id)))
        with mock.patch("curator.sources.rss.fetch_bytes") as fetch:
            result = collect_rss(SimpleNamespace(), self.conn, self.source, log=lambda *a: None)
        fetch.assert_not_called()
        self.assertEqual(result, {})

    def test_collect_all_sources_survives_one_error(self):
        # два источника: один упадёт, второй должен пройти
        db.upsert_source(self.conn, "rss", "https://ex.com/feed2", "Second", url="https://ex.com/feed2",
                         category="IT", mode="core")
        sources = db.sources(self.conn, kinds="rss")
        good = sources[1]
        st = SimpleNamespace(root=self.root)

        def boom(st, conn, source, exclude=None, log=print):
            if source["id"] == self.source_id:
                raise RuntimeError("сломался")
            return {"new": 1}
        with mock.patch("curator.sources.ADAPTERS", {"rss": boom}):
            total = collect_all_sources(st, self.conn, log=lambda *a: None)
        self.assertEqual(total.get("errors"), 1)
        self.assertEqual(total.get("new"), 1)
        self.assertIn("сломался", (self.root / "data" / "sources_error.log").read_text(encoding="utf-8"))

    def test_sync_sources_adds_new_without_overwriting_cursor(self):
        st = SimpleNamespace(sources=(SimpleNamespace(kind="rss", url="https://ex.com/feed",
                                                       title="Example", category="IT", mode="core"),))
        db.set_source_cursor(self.conn, self.source_id, '{"etag":"keep"}')
        added = sync_sources(st, self.conn, log=lambda *a: None)
        self.assertEqual(added, 0)                       # уже есть — не добавляем заново
        self.assertEqual(db.sources(self.conn, kinds="rss")[0]["cursor"], '{"etag":"keep"}')

        st2 = SimpleNamespace(sources=(SimpleNamespace(kind="rss", url="https://ex.com/new",
                                                        title="New", category="IT", mode="core"),))
        added = sync_sources(st2, self.conn, log=lambda *a: None)
        self.assertEqual(added, 1)
        self.assertEqual(len(db.sources(self.conn, kinds="rss")), 2)


if __name__ == "__main__":
    unittest.main()
