# -*- coding: utf-8 -*-
"""Паузы health и подключение к выбору LLM-провайдеров."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db, health, llm, scorer
from curator.model import Post

GOOGLE = SimpleNamespace(name="google", base_url="https://g/v1", model="gm", api_key_env="G_KEY")
GROQ = SimpleNamespace(name="groq", base_url="https://q/v1", model="qm", api_key_env="Q_KEY")


def answer(*ids):
    return json.dumps({"items": [{"id": i, "score": 8, "topic": "Python", "summary": "Полезно"} for i in ids]})


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(Path(self.tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)

    def row(self, target):
        return self.conn.execute("SELECT * FROM source_health WHERE scope='llm' AND target=?", (target,)).fetchone()

    def test_auth_rate_limit_transient_caps_and_success_reset(self):
        start = 10_000
        until = health.record_failure(self.conn, "llm", "quota", status=429, error="quota", now=start)
        self.assertEqual(until, start + 15 * 60)
        self.assertTrue(health.is_cooling_down(self.conn, "llm", "quota", now=until - 1))
        self.assertFalse(health.is_cooling_down(self.conn, "llm", "quota", now=until))
        for n in range(10):
            until = health.record_failure(self.conn, "llm", "quota", status=429, now=start + n * 100_000)
        self.assertLessEqual(until - (start + 9 * 100_000), 6 * 60 * 60)
        self.assertEqual(self.row("quota")["fail_count"], 11)

        self.assertEqual(health.record_failure(self.conn, "llm", "auth", status=403, now=start),
                         start + 6 * 60 * 60)
        transient = health.record_failure(self.conn, "llm", "network", status=503,
                                          error="Bearer very-secret-token " + "x" * 300, now=start)
        self.assertEqual(transient, start + 2 * 60)
        for n in range(10):
            transient = health.record_failure(self.conn, "llm", "network", status=0, now=start + n * 100_000)
        self.assertLessEqual(transient - (start + 9 * 100_000), 30 * 60)
        self.assertNotIn("very-secret-token", self.row("network")["last_error"])
        self.assertLessEqual(len(self.row("network")["last_error"]), 200)

        health.record_success(self.conn, "llm", "quota", now=start + 1)
        reset = self.row("quota")
        self.assertEqual((reset["cooldown_until"], reset["fail_count"], reset["last_status"], reset["last_error"]),
                         (0, 0, 0, ""))
        self.assertFalse(health.is_cooling_down(self.conn, "llm", "quota", now=start + 1))


class ScorerHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(Path(self.tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)
        env = mock.patch.dict(os.environ, {"G_KEY": "gk", "Q_KEY": "qk"})
        env.start()
        self.addCleanup(env.stop)
        self.st = SimpleNamespace(providers=(GOOGLE, GROQ), request_timeout_s=5,
                                  batch_size=10, max_chars_per_post=900, fewshot_per_side=0)

    def test_ask_skips_paused_provider_switches_and_clears_stale_failure(self):
        health.record_failure(self.conn, "llm", "google", status=403)  # active 6-hour pause
        # Просроченная ошибка не должна мешать следующему успеху, который её сбросит.
        health.record_failure(self.conn, "llm", "groq", status=429, now=0)
        calls = []

        def fake(provider, messages, key, timeout, extra):
            calls.append(provider.name)
            return answer(1), {}, provider.model

        with mock.patch.object(scorer.llm, "chat", fake):
            items, info, notes = scorer.ask(self.st, [], {1}, conn=self.conn)
        self.assertEqual(calls, ["groq"])
        self.assertEqual((items[1][0], info["provider"]), (8, "groq"))
        self.assertTrue(any("google: пауза" in note for note in notes))
        row = self.conn.execute("SELECT cooldown_until, fail_count FROM source_health WHERE scope='llm' AND target='groq'").fetchone()
        self.assertEqual(tuple(row), (0, 0))

    def test_score_pending_records_failure_and_falls_through(self):
        db.upsert_channel(self.conn, -1001, title="Канал")
        version = db.add_profile(self.conn, "Python", origin="initial")
        db.add_posts(self.conn, [(Post(channel_id=-1001, msg_id=1, date=db.now(), text="Пост о Python"), "")])
        calls = []

        def fake(provider, messages, key, timeout, extra):
            calls.append(provider.name)
            if provider.name == "google":
                raise llm.LlmError("google: HTTP 429 quota", status=429, retryable=True)
            ids = [entry["id"] for entry in json.loads(messages[1]["content"])]
            return answer(*ids), {}, provider.model

        with mock.patch.object(scorer.llm, "chat", fake):
            done, pending = scorer.score_pending(self.st, self.conn, since=0, log=lambda _: None, sleep=lambda _: None)
        self.assertEqual((done, pending, calls), (1, 1, ["google", "groq"]))
        failed = self.conn.execute(
            "SELECT fail_count, last_status FROM source_health WHERE scope='llm' AND target='google'").fetchone()
        self.assertEqual(tuple(failed), (1, 429))
        self.assertTrue(health.is_cooling_down(self.conn, "llm", "google"))
        succeeded = self.conn.execute(
            "SELECT cooldown_until, fail_count FROM source_health WHERE scope='llm' AND target='groq'").fetchone()
        self.assertEqual(tuple(succeeded), (0, 0))
        self.assertEqual(db.unscored(self.conn, version, since=0), [])


if __name__ == "__main__":
    unittest.main()
