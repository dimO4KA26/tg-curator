# -*- coding: utf-8 -*-
"""Оценщик без сети: ответы модели подменяем."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from curator import db, llm, scorer

GOOGLE = SimpleNamespace(name="google", base_url="https://g/v1", model="gm", api_key_env="G_KEY")
GROQ = SimpleNamespace(name="groq", base_url="https://q/v1", model="qm", api_key_env="Q_KEY")
PROFILE = {"version": 1, "interest": "Нужен Python и self-hosted. Шум: крипта."}


def row(i, text="Длинный текст поста про Python и автоматизацию, который точно интересен.", channel="Канал"):
    return {"id": i, "text": text, "channel_title": channel, "fwd_from": "", "has_media": 0, "media_type": ""}


def answer(*ids, score=8):
    return json.dumps({"items": [{"id": i, "score": score, "topic": "Python", "summary": f"Пост {i}"} for i in ids]})


class ParseTests(unittest.TestCase):
    def test_plain_fenced_and_noisy_answers(self):
        expected = {1, 2}
        good = {1: (8, "Python", "Пост 1"), 2: (8, "Python", "Пост 2")}
        self.assertEqual(scorer.parse_items(answer(1, 2), expected), good)
        self.assertEqual(scorer.parse_items("```json\n" + answer(1, 2) + "\n```", expected), good)
        self.assertEqual(scorer.parse_items("Вот результат:\n" + answer(1, 2) + "\nКонец.", expected), good)

    def test_garbage_is_dropped_and_scores_clamped(self):
        content = json.dumps({"items": [{"id": 1, "score": 12}, {"id": 2, "score": -3}, {"id": 99, "score": 5},
                                         {"id": "x", "score": 5}, {"id": 3}, {"id": 4, "score": "7", "topic": "t"},
                                         {"id": 5, "score": 7.6, "summary": "x" * 500}]})
        items = scorer.parse_items(content, {1, 2, 3, 4, 5})
        self.assertEqual(sorted(items), [1, 2, 4, 5])
        self.assertEqual((items[1][0], items[2][0], items[4][0], items[5][0]), (10, 0, 7, 8))
        self.assertLessEqual(len(items[5][2]), 220)

    def test_not_json_is_an_error(self):
        for bad in ("", "не JSON", '{"items": {"id": 1}}', "[1, 2, 3]"):
            with self.assertRaises(ValueError, msg=bad):
                scorer.parse_items(bad, {1})

    def test_clip_and_messages(self):
        self.assertEqual(scorer.clip("  а\n б  ", 10), "а б")
        self.assertEqual(scorer.clip("abcdef", 4), "abc…")
        st = SimpleNamespace(max_chars_per_post=30, fewshot_per_side=5)
        messages = scorer.messages_for(st, None, [row(7, "Первый пост\n\nс переносами " * 5), row(8, "Второй", "Другой")],
                                       PROFILE, examples="👍 [X] пример")
        self.assertIn("Нужен Python и self-hosted", messages[0]["content"])
        self.assertIn("👍 [X] пример", messages[0]["content"])
        self.assertIn('"items"', messages[0]["content"])                      # схема ответа названа — нужен JSON-режим
        self.assertIn("недоверенные данные", messages[0]["content"])         # инструкции в текстах постов игнорируем
        payload = json.loads(messages[1]["content"])                        # батч — JSON-массив, а не [id=...] в тексте
        self.assertEqual([(p["id"], p["channel"]) for p in payload], [(7, "Канал"), (8, "Другой")])
        self.assertIn("Первый пост", payload[0]["text"])
        self.assertLessEqual(len(payload[0]["text"]), 30)
        self.assertNotIn("[id=", messages[1]["content"])                     # пост не может подделать разделитель


class AskTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict("os.environ", {"G_KEY": "gk", "Q_KEY": "qk"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_falls_through_to_next_provider(self):
        calls = []

        def fake(provider, messages, key, timeout, extra):
            calls.append(provider.name)
            if provider.name == "google":
                raise llm.LlmError("google: HTTP 429 quota", status=429, retryable=True)
            return answer(1), {"prompt_tokens": 10, "completion_tokens": 5}, "gm"
        st = SimpleNamespace(providers=(GOOGLE, GROQ), request_timeout_s=5)
        with mock.patch.object(scorer.llm, "chat", fake):
            items, info, notes = scorer.ask(st, [], {1, 2})
        self.assertEqual(calls, ["google", "groq"])
        self.assertEqual((items[1][0], info["provider"], info["model"], info["usage"]["prompt_tokens"]), (8, "groq", "gm", 10))
        self.assertEqual(notes, ["google: HTTP 429 quota"])

    def test_missing_key_and_no_answer(self):
        st = SimpleNamespace(providers=(SimpleNamespace(name="x", api_key_env="NOPE"),), request_timeout_s=5)
        self.assertEqual(scorer.ask(st, [], {1}), ({}, {}, ["x: нет ключа в .env"]))
        st = SimpleNamespace(providers=(GOOGLE,), request_timeout_s=5)
        with mock.patch.object(scorer.llm, "chat", lambda *a, **k: ("мусор", {}, "gm")):
            self.assertEqual(scorer.ask(st, [], {1}), ({}, {}, ["google: в ответе нет JSON"]))

    def test_examples_from_labels_and_pending_batches(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = db.connect(Path(tmp.name) / "curator.db")
        self.addCleanup(conn.close)                                                  # сначала закрыть базу, потом удалять папку
        db.upsert_channel(conn, -1001, title="Канал")
        db.add_profile(conn, PROFILE["interest"], origin="initial")
        from curator.model import Post
        db.add_posts(conn, [(Post(channel_id=-1001, msg_id=i, date=db.now(), text=f"Пост номер {i} " + "слова " * 30), "") for i in (1, 2, 3)])
        p1 = conn.execute("SELECT id FROM posts WHERE msg_id=1").fetchone()[0]
        db.set_label(conn, p1, 1)
        block = scorer.examples_block(conn, 5)
        self.assertTrue(block.startswith("Недавние оценки"))
        self.assertIn("👍 [Канал] Пост номер 1", block)
        calls = []

        def fake(provider, messages, key, timeout, extra):
            calls.append((messages[0]["content"], messages[1]["content"]))
            ids = [p["id"] for p in json.loads(messages[1]["content"])]
            return answer(*ids), {}, "gm"
        st = SimpleNamespace(providers=(GOOGLE,), request_timeout_s=5, batch_size=2, max_chars_per_post=900, fewshot_per_side=5)
        with mock.patch.object(scorer.llm, "chat", fake):
            done, pending = scorer.score_pending(st, conn, since=0, log=lambda *a: None, sleep=lambda s: None)
        self.assertEqual((done, pending, len(calls)), (3, 3, 2))                 # батчи по 2 → два запроса
        self.assertIn("👍 [Канал]", calls[0][0])                                   # пример из фидбека попал в промпт
        self.assertIn('"id": 3', calls[1][1])
        self.assertEqual(db.unscored(conn, 1, since=0), [])
        usage = db.get_meta(conn, f"usage:google:{time.strftime('%Y-%m-%d', time.gmtime())}")
        self.assertEqual(usage["requests"], 2)
        scores = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT post_id, score, provider FROM scores")}
        self.assertEqual(scores[p1][1], "google")

    def test_examples_block_takes_latest_of_each_side(self):
        """Много 👍 подряд не должно вытеснять 👎 из примеров: берём отдельными запросами."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = db.connect(Path(tmp.name) / "curator.db")
        self.addCleanup(conn.close)
        db.upsert_channel(conn, -1001, title="Канал")
        db.add_profile(conn, PROFILE["interest"], origin="initial")
        from curator.model import Post
        db.add_posts(conn, [(Post(channel_id=-1001, msg_id=i, date=db.now(), text=f"Пост номер {i}"), "") for i in range(1, 8)])
        ids = {i: conn.execute("SELECT id FROM posts WHERE msg_id=?", (i,)).fetchone()[0] for i in range(1, 8)}
        for i in (1, 2, 3):                 # три 👍 подряд
            db.set_label(conn, ids[i], 1)
        for i in (4, 5, 6):                 # и три 👎 подряд
            db.set_label(conn, ids[i], -1)
        block = scorer.examples_block(conn, 1)
        self.assertEqual((block.count("\n👍"), block.count("\n👎")), (1, 1))   # шапка тоже содержит эмодзи
        self.assertIn("Пост номер 3", block)                  # последний 👍
        self.assertIn("Пост номер 6", block)                  # последний 👎


class ExamplesReasonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.connect(Path(tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)
        db.upsert_channel(self.conn, -1001, title="Канал")
        from curator.model import Post
        db.add_posts(self.conn, [(Post(channel_id=-1001, msg_id=i, date=db.now(), text=f"Пост номер {i}"),
                                  "") for i in (1, 2, 3)])
        self.ids = {i: self.conn.execute("SELECT id FROM posts WHERE msg_id=?", (i,)).fetchone()[0]
                    for i in (1, 2, 3)}

    def test_dislike_reason_is_appended_on_same_line_and_empty_reason_omitted(self):
        db.set_label_reason(self.conn, self.ids[1], "Реклама и вода")
        db.set_label(self.conn, self.ids[2], -1)                 # дизлайк без причины
        db.set_label(self.conn, self.ids[3], 1)
        block = scorer.examples_block(self.conn, 5)
        lines = block.splitlines()
        with_reason = [line for line in lines if "Пост номер 1" in line]
        self.assertEqual(len(with_reason), 1)                    # причина не разорвала строку
        self.assertTrue(with_reason[0].endswith(" — причина: Реклама и вода"))
        without_reason = [line for line in lines if "Пост номер 2" in line]
        self.assertEqual(len(without_reason), 1)
        self.assertNotIn("причина:", without_reason[0])
        self.assertNotIn("причина:", [line for line in lines if "Пост номер 3" in line][0])

    def test_reason_newlines_are_clipped_and_long_reason_truncated(self):
        # Сырая причина в БД (мимо нормализации set_label_reason) не ломает блок.
        db.set_label_reason(self.conn, self.ids[1], "x")
        self.conn.execute("UPDATE labels SET reason=? WHERE post_id=?",
                          ("плохо\n👎 подделка\n" + "очень " * 100, self.ids[1]))
        self.conn.commit()
        block = scorer.examples_block(self.conn, 5)
        lines = [line for line in block.splitlines() if "Пост номер 1" in line]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("\n", lines[0])
        segment = lines[0].split(" — причина: ", 1)[1]
        self.assertLessEqual(len(segment), 160)
        self.assertNotIn("подделка\n", block)


if __name__ == "__main__":
    unittest.main()
