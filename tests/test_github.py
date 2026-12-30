# -*- coding: utf-8 -*-
"""GitHub адаптер: режимы repos/releases, min_stars, draft, GITHUB_TOKEN, health, дедупликация.

Все сетевые вызовы замоканы на curator.sources._util.fetch_bytes — реальных запросов нет.
"""
import json
import os
import time
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db
from curator.http_safe import FetchError
from curator.sources import collect_all_sources
from curator.sources.github import collect_github


def noop(*args, **kwargs):
    pass


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def repo(**over):
    """Штатный репозиторий поиска GitHub: свежий, звёзд много."""
    base = {"full_name": "owner/big", "stargazers_count": 200, "language": "Python",
            "description": "Useful project", "html_url": "https://github.com/owner/big",
            "created_at": iso(db.now() - 3600)}
    base.update(over)
    return base


def release(**over):
    base = {"id": 12, "name": "v1.1", "tag_name": "v1.1", "draft": False,
            "published_at": iso(db.now() - 3600), "body": "Bug fixes and improvements",
            "html_url": "https://github.com/owner/name/releases/v1.1"}
    base.update(over)
    return base


class GithubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "data" / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = SimpleNamespace(root=self.root, min_chars=80)

    def make_source(self, cfg, title="github ex", mode="core"):
        db.upsert_source(self.conn, "github", title, title, category="IT", mode=mode,
                         config_json=cfg)
        return self.conn.execute("SELECT * FROM sources WHERE kind='github' AND external_id=?",
                                 (title,)).fetchone()

    def gh_fetch(self, payload, capture=None):
        def fake(url, timeout=20, max_bytes=2_097_152, headers=None, allow_hosts=None,
                 resolver=None, with_headers=False):
            if capture is not None:
                capture.append((url, headers))
            return json.dumps(payload).encode()
        return fake

    def test_repos_url_min_stars_and_text(self):
        source = self.make_source({"mode_github": "repos", "query": "language:python",
                                   "min_stars": 50, "limit": 15})
        capture = []
        payload = {"items": [repo(), repo(full_name="owner/small", stargazers_count=30)]}
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}), \
                mock.patch("curator.sources._util.fetch_bytes",
                           side_effect=self.gh_fetch(payload, capture)):
            result = collect_github(self.st, self.conn, source, log=noop)
        url, headers = capture[0]
        self.assertTrue(url.startswith("https://api.github.com/search/repositories?"))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        window_start = time.strftime("%Y-%m-%d", time.gmtime(db.now() - 24 * 3600))
        self.assertEqual(query["q"], [f"created:>={window_start} language:python"])
        self.assertEqual(query["sort"], ["stars"])
        self.assertEqual(query["order"], ["desc"])
        self.assertEqual(query["per_page"], ["15"])
        self.assertIn("application/vnd.github+json", headers["Accept"])  # анонимно: без Authorization
        self.assertNotIn("Authorization", headers)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["dropped_stars"], 1)            # 30 < 50
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertIn("owner/big", post["text"])
        self.assertIn("★ 200", post["text"])
        self.assertIn("Python", post["text"])
        self.assertIn("Useful project", post["text"])
        self.assertEqual(post["link"], "https://github.com/owner/big")

    def test_repos_missing_stars_field_kept_with_min_stars(self):
        source = self.make_source({"mode_github": "repos", "min_stars": 50})
        payload = {"items": [repo(stargazers_count=None)]}
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.gh_fetch(payload)):
            result = collect_github(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 1)                      # нет звёзд — фильтр применить не к чему

    def test_repos_without_date_skipped(self):
        source = self.make_source({"mode_github": "repos", "min_stars": 0})
        payload = {"items": [repo(created_at="мусор")]}
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.gh_fetch(payload)):
            result = collect_github(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["dropped_no_date"], 1)

    def test_releases_url_skips_drafts_and_truncates_body(self):
        source = self.make_source({"mode_github": "releases", "repo": "owner/name"})
        capture = []
        payload = [release(draft=True),
                   release(id=13, name="v1.2", body="B" * 5000,
                           html_url="https://github.com/owner/name/releases/tag/v1.2")]
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=self.gh_fetch(payload, capture)):
            result = collect_github(self.st, self.conn, source, log=noop)
        self.assertEqual(capture[0][0],
                         "https://api.github.com/repos/owner/name/releases?per_page=5")
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["dropped_draft"], 1)            # черновики пропускаются
        post = self.conn.execute("SELECT * FROM posts").fetchone()
        self.assertLessEqual(len(post["text"]), 4000)
        self.assertTrue(post["text"].startswith("owner/name: v1.2"))
        self.assertEqual(post["link"], "https://github.com/owner/name/releases/tag/v1.2")

    def test_repo_bad_format_rejected_without_fetch(self):
        # Свой источник на каждый вариант: после первой ошибки health ставит паузу
        # и следующий проход был бы пропущен молча.
        for i, bad in enumerate(("owner", "owner/name/extra", "own er/name", "../etc/passwd",
                                 "owner/name?x=1", "/name", "owner/", "own~er/name")):
            with self.subTest(repo=bad):
                source = self.make_source({"mode_github": "releases", "repo": bad},
                                          title=f"github bad {i}")
                with mock.patch("curator.sources._util.fetch_bytes") as fetch:
                    with self.assertRaises(ValueError):
                        collect_github(self.st, self.conn, source, log=noop)
                    fetch.assert_not_called()               # URL не собирается из мусора

    def test_token_sent_as_header_and_absent_from_errors(self):
        source = self.make_source({"mode_github": "repos", "min_stars": 0})
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_supersecret42"}):
            capture = []
            def boom(url, timeout=20, max_bytes=2_097_152, headers=None, **kwargs):
                capture.append(headers)
                raise FetchError("HTTP 403", status=403)
            with mock.patch("curator.sources._util.fetch_bytes", side_effect=boom):
                with self.assertRaises(FetchError):
                    collect_github(self.st, self.conn, source, log=noop)
            self.assertEqual(capture[0].get("Authorization"), "Bearer ghs_supersecret42")
        # Токен нигде не сохранён: ни в health, ни в журнале ошибок collect_all_sources.
        row = self.conn.execute("SELECT last_error FROM source_health "
                                "WHERE scope='source' AND target=?", (str(source["id"]),)).fetchone()
        self.assertNotIn("ghs_supersecret42", row["last_error"])
        # Отдельный источник: у первого уже пауза после 403, он был бы пропущен молча.
        source2 = self.make_source({"mode_github": "repos"}, title="github ex2")
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_supersecret42"}), \
             mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=FetchError("HTTP 403", status=403)):
            collect_all_sources(self.st, self.conn, log=noop)
        log_text = (self.root / "data" / "sources_error.log").read_text(encoding="utf-8")
        self.assertNotIn("ghs_supersecret42", log_text)
        self.assertIn("HTTP 403", log_text)                     # ошибка записана, но без секрета

    def test_429_sets_pause_and_next_run_skipped(self):
        source = self.make_source({"mode_github": "repos"})
        with mock.patch("curator.sources._util.fetch_bytes",
                        side_effect=FetchError("HTTP 429", status=429)):
            with self.assertRaises(FetchError):
                collect_github(self.st, self.conn, source, log=noop)
        row = self.conn.execute("SELECT last_status, cooldown_until FROM source_health "
                                "WHERE scope='source' AND target=?", (str(source["id"]),)).fetchone()
        self.assertEqual(row["last_status"], 429)
        self.assertGreaterEqual(row["cooldown_until"], db.now() + 15 * 60 - 10)
        with mock.patch("curator.sources._util.fetch_bytes") as fetch:
            result = collect_github(self.st, self.conn, source, log=noop)
        fetch.assert_not_called()
        self.assertEqual(result, {})

    def test_second_run_dedups_by_hash(self):
        source = self.make_source({"mode_github": "repos", "min_stars": 0})
        payload = {"items": [repo()]}
        for _ in range(2):
            with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.gh_fetch(payload)):
                result = collect_github(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["dropped_duplicate"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 1)

    def test_repeated_pass_and_distinct_releases(self):
        source = self.make_source({"mode_github": "releases", "repo": "owner/name"})
        payload = [release(name="v2.0", html_url="https://github.com/owner/name/releases/tag/v2.0"),
                   release(id=14, name="v2.1", html_url="https://github.com/owner/name/releases/tag/v2.1")]
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.gh_fetch(payload)):
            result = collect_github(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 2)                      # разные external_id — обе записи
        with mock.patch("curator.sources._util.fetch_bytes", side_effect=self.gh_fetch(payload)):
            result = collect_github(self.st, self.conn, source, log=noop)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["dropped_duplicate"], 2)        # повторный проход — оба дубля


if __name__ == "__main__":
    unittest.main()
