# -*- coding: utf-8 -*-
"""Дайджест, кнопки и расписание — на временной базе с подставным ботом."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from curator import db, digest, feedback, service
from curator.model import Post
from curator.bot import BotError

UTC = timezone.utc
ME = 111


def row(i, score, topic="Тема"):
    return {"id": i, "score": score, "topic": topic, "summary": f"Сводка <{i}> & ко", "link": "https://t.me/a/1?x=1&y=2",
            "channel_title": "Канал & Co", "text": "текст"}


class FakeBot:
    def __init__(self):
        self.calls = []

    def call(self, method, payload=None, timeout=0):
        self.calls.append((method, payload or {}))
        return {"message_id": 500 + len(self.calls)}


class ChooseAndFormatTests(unittest.TestCase):
    def test_choose_respects_threshold_topic_cap_and_span(self):
        rows = [row(1, 10, "A"), row(2, 9, "A"), row(3, 8, "A"), row(4, 7, "B"), row(5, 6, "C"), row(6, 5, "D"), row(7, 4, "E"), row(8, 3, "F")]
        main, borderline = digest.choose(rows, 6, 3, 2, 2)
        self.assertEqual([r["id"] for r in main], [1, 2, 4])        # третий пост темы A срезан лимитом на тему
        self.assertEqual([r["id"] for r in borderline], [6, 7])     # 5 и 4 — в двух баллах от порога; 3 — уже мимо

    def test_item_is_escaped_and_keyboard_marks_choice(self):
        text = digest.format_item(row(5, 7), "borderline")
        self.assertIn("<b>Тема · 7/10</b>", text)
        self.assertIn("❓ Не уверен: Сводка &lt;5&gt; &amp; ко", text)
        self.assertIn('<a href="https://t.me/a/1?x=1&amp;y=2">Открыть пост</a> · <i>Канал &amp; Co</i>', text)
        self.assertNotIn("❓", digest.format_item(row(5, 7), "main"))
        kb = digest.keyboard(9, 1)["inline_keyboard"][0]
        self.assertEqual([(b["text"], b["callback_data"]) for b in kb], [("👍 ✅", "u9"), ("👎", "d9")])

    def test_header(self):
        now = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
        self.assertIn("ничего не набралось", digest.header_text([], [], now))
        text = digest.header_text([row(1, 9, "B"), row(2, 8, "a")], [row(3, 5)], now)
        self.assertIn("27.12 09:00", text)
        self.assertIn("2 постов · темы: a, B", text)
        self.assertIn("1 спорных", text)


class SendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.connect(Path(tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = type("St", (), {"lookback_hours": 24, "max_items": 20, "max_items_per_topic": 6, "borderline_items": 3})()
        db.upsert_channel(self.conn, -1001, title="Канал", username="a")
        db.add_profile(self.conn, "Профиль", threshold=6, origin="initial")
        posts = [(Post(channel_id=-1001, msg_id=i, date=db.now() - 60 * i, text=f"Пост {i}"), "") for i in range(1, 7)]
        db.add_posts(self.conn, posts)
        ids = {i: self.conn.execute("SELECT id FROM posts WHERE msg_id=?", (i,)).fetchone()[0] for i in range(1, 7)}
        db.add_scores(self.conn, [(ids[i], 1, s, "A" if i % 2 else "B", f"Сводка {i}", "m", "p")
                                  for i, s in ((1, 9), (2, 8), (3, 5), (4, 7), (5, 6), (6, 1))])
        patcher = mock.patch.object(digest.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def sent_texts(self, bot):
        return [p["text"] for m, p in bot.calls if m == "sendMessage"]

    def test_without_chat_id_nothing_is_sent(self):
        bot = FakeBot()
        with self.assertRaisesRegex(RuntimeError, "напиши боту"):
            digest.send(self.st, self.conn, bot, "UTC", log=lambda line: None)
        self.assertEqual(bot.calls, [])

    def test_real_digest_sends_header_and_items_and_remembers_them(self):
        db.set_meta(self.conn, "chat_id", ME)
        bot = FakeBot()
        digest_id, main, borderline = digest.send(self.st, self.conn, bot, "UTC", log=lambda line: None)
        self.assertEqual((main, borderline), (4, 1))               # 9, 8, 7, 6 — основные; 5 — спорный; 1 — мимо
        texts = self.sent_texts(bot)
        self.assertEqual(len(texts), 6)                             # заголовок + 5 постов
        self.assertIn("4 постов", texts[0])
        items = self.conn.execute("SELECT kind, message_id FROM digest_items WHERE digest_id=?", (digest_id,)).fetchall()
        self.assertEqual(sorted(r[0] for r in items), ["borderline", "main", "main", "main", "main"])
        self.assertTrue(all(r[1] >= 500 for r in items))

    def test_test_digest_is_quiet_and_short(self):
        db.set_meta(self.conn, "chat_id", ME)
        bot = FakeBot()
        digest_id, main, borderline = digest.send(self.st, self.conn, bot, "UTC", test=True)
        self.assertEqual((main, borderline), (2, 1))
        self.assertTrue(all(p["disable_notification"] for m, p in bot.calls if m == "sendMessage"))
        self.assertTrue(all("reply_markup" in p for m, p in bot.calls[1:]))

    def test_shown_posts_are_not_repeated(self):
        db.set_meta(self.conn, "chat_id", ME)
        digest.send(self.st, self.conn, FakeBot(), "UTC", log=lambda line: None)
        bot = FakeBot()
        digest_id, main, borderline = digest.send(self.st, self.conn, bot, "UTC", log=lambda line: None)
        self.assertEqual((main, borderline), (0, 0))
        self.assertEqual(len(self.sent_texts(bot)), 1)             # только заголовок «ничего не набралось»
        self.assertIn("ничего не набралось", self.sent_texts(bot)[0])


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.connect(Path(tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = type("St", (), {})()
        db.set_meta(self.conn, "chat_id", ME)               # владелец закреплён, как после первого /start
        db.upsert_channel(self.conn, -1001, title="Канал")
        db.add_profile(self.conn, "Профиль", threshold=6, origin="initial")
        db.add_posts(self.conn, [(Post(channel_id=-1001, msg_id=1, date=db.now(), text="Пост"), "")])
        self.pid = self.conn.execute("SELECT id FROM posts").fetchone()[0]
        db.create_digest(self.conn, 1)
        db.add_digest_item(self.conn, 1, self.pid, "borderline", 77)

    def test_button_tap_is_stored_with_its_source(self):
        bot = FakeBot()
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {"id": "cq1", "data": f"u{self.pid}",
                                                                        "from": {"id": ME},
                                                                        "message": {"message_id": 77, "chat": {"id": ME}}}})
        labels = db.labels(self.conn)
        self.assertEqual([(r["post_id"], r["label"], r["source"]) for r in labels], [(self.pid, 1, "borderline")])
        methods = [m for m, p in bot.calls]
        self.assertEqual(methods, ["editMessageReplyMarkup", "answerCallbackQuery"])
        self.assertEqual(bot.calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["text"], "👍 ✅")
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {"id": "cq2", "data": f"d{self.pid}",
                                                                        "from": {"id": ME},
                                                                        "message": {"message_id": 77, "chat": {"id": ME}}}})
        self.assertEqual(db.labels(self.conn)[0]["label"], -1)      # можно передумать
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {"id": "cq3", "data": "x1"}})
        self.assertEqual(len(bot.calls), 4)                          # чужие кнопки игнорируются

    def test_foreign_callback_is_ignored(self):
        bot = FakeBot()
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {"id": "cq", "data": f"u{self.pid}",
                                                                        "from": {"id": 999},
                                                                        "message": {"message_id": 77, "chat": {"id": ME}}}})
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {"id": "cq", "data": f"d{self.pid}",
                                                                        "from": {"id": ME},
                                                                        "message": {"message_id": 77, "chat": {"id": 999}}}})
        self.assertEqual(db.labels(self.conn), [])
        self.assertEqual(bot.calls, [])

    def test_owner_chat_id_rejects_foreign_updates(self):
        st = type("St", (), {"owner_chat_id": ME})()
        bot = FakeBot()
        feedback.on_update(st, self.conn, bot, {"message": {"chat": {"id": 999, "type": "private"}, "text": "/start"}})
        feedback.on_update(st, self.conn, bot, {"message": {"chat": {"id": 999, "type": "private"}, "text": "/stats"}})
        feedback.on_update(st, self.conn, bot, {"callback_query": {"id": "cq", "data": f"u{self.pid}",
                                                                   "from": {"id": 999},
                                                                   "message": {"message_id": 77, "chat": {"id": 999}}}})
        self.assertEqual(bot.calls, [])
        self.assertEqual(db.labels(self.conn), [])
        feedback.on_update(st, self.conn, bot, {"message": {"chat": {"id": ME, "type": "private"}, "text": "/start"}})
        self.assertEqual(len(bot.calls), 1)                          # владелец по OWNER_CHAT_ID обслуживается

    def test_pinned_owner_rejects_foreign_messages(self):
        st = type("St", (), {})()
        bot = FakeBot()
        feedback.on_update(st, self.conn, bot, {"message": {"chat": {"id": 999, "type": "private"}, "text": "/start"}})
        self.assertEqual(db.get_meta(self.conn, "chat_id"), ME)     # закреплённый владелец не перезаписывается
        self.assertEqual(bot.calls, [])

    def test_first_private_message_pins_the_owner(self):
        self.conn.execute("DELETE FROM meta WHERE key='chat_id'")
        self.conn.commit()                                # закрепления ещё нет — владельцем станет первый написавший
        bot = FakeBot()
        feedback.on_update(self.st, self.conn, bot, {"message": {"chat": {"id": 222, "type": "private"}, "text": "/start"}})
        self.assertEqual(db.get_meta(self.conn, "chat_id"), 222)
        self.assertIn("подстраивается", bot.calls[0][1]["text"])
        feedback.on_update(self.st, self.conn, bot, {"message": {"chat": {"id": 333, "type": "private"}, "text": "привет"}})
        self.assertEqual(db.get_meta(self.conn, "chat_id"), 222)     # второй человек владельцем не становится
        self.assertEqual(len(bot.calls), 1)
        feedback.on_update(self.st, self.conn, bot, {"message": {"chat": {"id": 222, "type": "private"}, "text": "/stats"}})
        self.assertIn("Твои оценки: 👍 0 · 👎 0", bot.calls[1][1]["text"])

    def test_double_tap_on_same_button_is_quiet(self):
        class AngryBot(FakeBot):
            def call(self, method, payload=None, timeout=0):
                if method == "editMessageReplyMarkup":
                    raise BotError("editMessageReplyMarkup: message is not modified")
                return super().call(method, payload)
        bot = AngryBot()
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {"id": "c", "data": f"u{self.pid}",
                                                                        "from": {"id": ME},
                                                                        "message": {"message_id": 77, "chat": {"id": ME}}}})
        self.assertEqual(bot.calls[0][0], "answerCallbackQuery")


class SlotTests(unittest.TestCase):
    def test_current_slot(self):
        tz = UTC
        times = ["09:00", "20:00"]
        self.assertEqual(service.current_slot(datetime(2026, 12, 27, 10, 0, tzinfo=tz), times).strftime("%Y-%m-%d %H:%M"), "2026-12-27 09:00")
        self.assertEqual(service.current_slot(datetime(2026, 12, 27, 20, 0, tzinfo=tz), times).strftime("%Y-%m-%d %H:%M"), "2026-12-27 20:00")
        self.assertEqual(service.current_slot(datetime(2026, 12, 27, 8, 0, tzinfo=tz), times).strftime("%Y-%m-%d %H:%M"), "2026-12-26 20:00")

    def test_last_digest_slot_compatibility(self):
        """Новый формат — UTC timestamp (int); старый «YYYY-MM-DD HH:MM» читается в зоне профиля."""
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Chisinau")
        slot = datetime(2026, 12, 27, 9, 0, tzinfo=tz)
        ts = int(slot.timestamp())
        self.assertEqual(service.parse_last_slot(slot.strftime("%Y-%m-%d %H:%M"), "Europe/Chisinau"), ts)
        self.assertEqual(service.parse_last_slot(ts, "Europe/Chisinau"), ts)          # новый int
        self.assertEqual(service.parse_last_slot(str(ts), "Europe/Chisinau"), ts)     # int строкой
        self.assertEqual(service.parse_last_slot("", "Europe/Chisinau"), 0)
        self.assertEqual(service.parse_last_slot(None, "Europe/Chisinau"), 0)
        self.assertEqual(service.parse_last_slot("мусор", "Europe/Chisinau"), 0)
        self.assertEqual(service.slot_timestamp(slot), ts)
        self.assertIsNone(service.slot_timestamp(None))

    def test_service_loop_runs_collect_and_score_on_first_turn(self):
        """Первый оборот цикла под настоящей зоной: раньше здесь падало на ZoneInfo(None)."""
        import threading
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = SimpleNamespace(db_path=Path(tmp.name) / "curator.db", root=Path(tmp.name), collect_interval_min=15, score_hours=24,
                             digest_times=("09:00",), timezone="Europe/Chisinau")
        conn = db.connect(st.db_path)
        self.addCleanup(conn.close)
        # Подборка за текущий слот будто уже ушла: в тесте ничего не отправляем.
        slot = service.current_slot(datetime.now(ZoneInfo(st.timezone)), ["09:00"])
        db.set_meta(conn, "last_digest_slot", slot.strftime("%Y-%m-%d %H:%M"))
        stop, calls, logs = threading.Event(), [], []

        def log(line):
            logs.append(line)
            if line.startswith("ошибка"):
                stop.set()                       # с ошибкой цикла служба бы крутилась вечно — останавливаем, тест падает быстро

        def collect_once(st, log=None):
            calls.append("collect")
            stop.set()
            return {"new": 3, "short": 2}

        with mock.patch("curator.service.threading.Thread"), mock.patch.object(service.digest, "send") as send, \
                mock.patch.object(service.collector, "run_collect", side_effect=collect_once), \
                mock.patch.object(service.scorer, "score_pending", return_value=(2, 3)) as score:
            service.run(st, log=log, stop=stop)
        self.assertEqual(calls, ["collect"])
        self.assertEqual(score.call_count, 1)                   # оценка сразу после сбора
        send.assert_not_called()
        self.assertFalse([line for line in logs if line.startswith("ошибка")], logs)
        self.assertIn("новых 3, отброшено предфильтром 2, проблемных каналов 0; оценено 2 из 3", logs[1])   # итог оборота в журнале
        self.assertEqual(logs[-1], "служба остановлена")


if __name__ == "__main__":
    unittest.main()
