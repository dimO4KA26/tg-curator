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

    def test_dislike_keyboard_adds_compact_quick_reasons(self):
        plain = [b for line in digest.keyboard(9, 1)["inline_keyboard"] for b in line]
        self.assertEqual(len(plain), 2)                       # 👍 — прежняя одна строка кнопок
        self.assertEqual(len([b for line in digest.keyboard(9)["inline_keyboard"] for b in line]), 2)

        kb = digest.keyboard(9, -1)["inline_keyboard"]
        flat = [b for line in kb for b in line]
        self.assertTrue(all(len(b["callback_data"].encode("utf-8")) <= 64 for b in flat))
        by_code = {b["callback_data"]: b["text"] for b in flat}
        self.assertEqual(by_code["r:9:ad"], "Реклама")
        self.assertEqual(by_code["r:9:off"], "Не тема")
        self.assertEqual(by_code["r:9:dup"], "Повтор")
        self.assertEqual(by_code["r:9:low"], "Вода")
        self.assertEqual(by_code["r:9:txt"], "✍️ Своя причина")
        self.assertEqual(kb[0][1]["text"], "👎 ✅")
        self.assertFalse(any("✅" in b["text"] for b in flat[2:]))

        selected = {b["callback_data"]: b["text"]
                    for line in digest.keyboard(9, -1, reason="Не тема")["inline_keyboard"] for b in line}
        self.assertIn("✅", selected["r:9:off"])
        self.assertNotIn("✅", selected["r:9:ad"])
        custom = {b["callback_data"]: b["text"]
                  for line in digest.keyboard(9, -1, reason="своя причина")["inline_keyboard"] for b in line}
        self.assertIn("✅", custom["r:9:txt"])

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


class MoreButtonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.connect(Path(tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)
        # max_items=2 имитирует топ-20 в миниатюре: в базе остаётся ещё 23 кандидата.
        self.st = type("St", (), {"lookback_hours": 24, "max_items": 2, "max_items_per_topic": 6,
                                  "borderline_items": 0})()
        db.set_meta(self.conn, "chat_id", ME)
        db.upsert_channel(self.conn, -1001, title="Канал", username="a")
        db.add_profile(self.conn, "Профиль", threshold=6, origin="initial")
        base_ts = db.now()
        posts = [(Post(channel_id=-1001, msg_id=i, date=base_ts - 60 * i,
                       text=f"Пост номер {i} уникально{i}"), "") for i in range(1, 26)]
        db.add_posts(self.conn, posts)
        ids = {i: self.conn.execute("SELECT id FROM posts WHERE msg_id=?", (i,)).fetchone()[0]
               for i in range(1, 26)}
        db.add_scores(self.conn, [(ids[i], 1, max(6, 11 - i), f"T{i}", f"Сводка {i} альфа{i} бета{i}",
                                   "m", "p") for i in range(1, 26)])
        patcher = mock.patch.object(digest.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post_texts(self, bot):
        return [p["text"] for m, p in bot.calls if m == "sendMessage" and "Сводка" in p.get("text", "")]

    def _more_buttons(self, bot):
        found = []
        for _method, payload in bot.calls:
            markup = payload.get("reply_markup") or {}
            for line in markup.get("inline_keyboard", []) or []:
                for button in line:
                    if button.get("callback_data") == "more:10":
                        found.append(button)
        return found

    def _tap_more(self, bot, msg_id=999, cq="m1", uid=ME, chat=ME):
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {
            "id": cq, "data": "more:10", "from": {"id": uid},
            "message": {"message_id": msg_id, "chat": {"id": chat}}}})

    def _shown_count(self, digest_id):
        return self.conn.execute("SELECT count(*) FROM digest_items WHERE digest_id=?",
                                 (digest_id,)).fetchone()[0]

    def test_more_button_paginates_without_repeats_until_empty(self):
        bot = FakeBot()
        digest_id, main, borderline = digest.send(self.st, self.conn, bot, "UTC", log=lambda line: None)
        self.assertEqual((main, borderline), (2, 0))
        self.assertEqual(self._more_buttons(bot), [{"text": "Показать ещё 10", "callback_data": "more:10"}])
        self.assertEqual(self._shown_count(digest_id), 2)
        seen = self._post_texts(bot)

        bot1 = FakeBot()
        self._tap_more(bot1, msg_id=900)
        texts1 = self._post_texts(bot1)
        self.assertEqual(len(texts1), 10)
        self.assertIn("Сводка 3 ", texts1[0])
        self.assertIn("Сводка 12 ", texts1[-1])
        self.assertTrue(set(texts1).isdisjoint(seen))
        seen += texts1
        self.assertEqual(self._shown_count(digest_id), 12)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM digests").fetchone()[0], 1)
        self.assertEqual(len(self._more_buttons(bot1)), 1)      # ещё остались — кнопка снова внизу

        bot2 = FakeBot()
        self._tap_more(bot2, msg_id=901, cq="m2")
        texts2 = self._post_texts(bot2)
        self.assertEqual(len(texts2), 10)
        self.assertTrue(set(texts2).isdisjoint(seen))
        seen += texts2
        self.assertEqual(self._shown_count(digest_id), 22)

        bot3 = FakeBot()
        self._tap_more(bot3, msg_id=902, cq="m3")
        texts3 = self._post_texts(bot3)
        self.assertEqual(len(texts3), 3)
        self.assertTrue(set(texts3).isdisjoint(seen))
        self.assertEqual(self._shown_count(digest_id), 25)
        self.assertEqual(self._more_buttons(bot3), [])          # остаток кончился — кнопки больше нет

        bot4 = FakeBot()
        self._tap_more(bot4, msg_id=903, cq="m4")
        self.assertEqual(self._post_texts(bot4), [])
        answers = [p for m, p in bot4.calls if m == "answerCallbackQuery"]
        self.assertEqual(answers[0]["text"], "Больше нет")

    def test_no_more_button_when_everything_already_shown(self):
        self.st.max_items = 100
        self.st.max_items_per_topic = 100
        self.st.max_items_per_source = 100
        bot = FakeBot()
        _digest_id, main, _borderline = digest.send(self.st, self.conn, bot, "UTC", log=lambda line: None)
        self.assertEqual(main, 25)
        self.assertEqual(self._more_buttons(bot), [])

    def test_foreign_more_callback_is_fully_ignored(self):
        digest.send(self.st, self.conn, FakeBot(), "UTC", log=lambda line: None)
        before = self.conn.execute("SELECT count(*) FROM digest_items").fetchone()[0]
        bot = FakeBot()
        self._tap_more(bot, uid=999)
        self._tap_more(bot, chat=999, cq="m2")
        self.assertEqual(bot.calls, [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM digest_items").fetchone()[0], before)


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


    def _tap(self, bot, data, uid=ME, chat=ME, cq="cq"):
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {
            "id": cq, "data": data, "from": {"id": uid},
            "message": {"message_id": 77, "chat": {"id": chat}}}})

    def _say(self, bot, text, uid=ME, reply_id=None):
        msg = {"chat": {"id": uid, "type": "private"}, "text": text}
        if reply_id is not None:
            msg["reply_to_message"] = {"message_id": reply_id}
        feedback.on_update(self.st, self.conn, bot, {"message": msg})

    def test_quick_reason_saves_human_text_updates_keyboard_and_answers(self):
        bot = FakeBot()
        self._tap(bot, f"r:{self.pid}:ad")
        row = db.labels(self.conn)[0]
        self.assertEqual((row["label"], row["reason"]), (-1, "Реклама"))
        self.assertEqual([m for m, p in bot.calls], ["editMessageReplyMarkup", "answerCallbackQuery"])
        buttons = {b["callback_data"]: b["text"]
                   for line in bot.calls[0][1]["reply_markup"]["inline_keyboard"] for b in line}
        self.assertIn("✅", buttons[f"r:{self.pid}:ad"])
        self.assertIn("Реклама", bot.calls[1][1]["text"])
        bot2 = FakeBot()
        self._tap(bot2, f"r:{self.pid}:off", cq="cq2")
        self.assertEqual(db.labels(self.conn)[0]["reason"], "Не тема")
        bot3 = FakeBot()
        self._tap(bot3, f"d{self.pid}", cq="cq3")   # повторный 👎 кнопку причины не сбрасывает
        buttons = {b["callback_data"]: b["text"]
                   for line in bot3.calls[0][1]["reply_markup"]["inline_keyboard"] for b in line}
        self.assertIn("✅", buttons[f"r:{self.pid}:off"])

    def test_custom_reason_txt_then_plain_text(self):
        bot = FakeBot()
        self._tap(bot, f"r:{self.pid}:txt")
        pending = db.get_meta(self.conn, "pending_reason")
        self.assertEqual(pending["post_id"], self.pid)
        self.assertEqual(pending["message_id"], 77)
        self.assertGreater(pending["expires_at"], db.now())
        self.assertLessEqual(pending["expires_at"], db.now() + 600)
        self.assertEqual([m for m, p in bot.calls], ["sendMessage"])
        self.assertEqual(bot.calls[0][1]["text"],
                         "Напиши одной строкой, почему пост не подошёл, или /cancel")
        self.assertEqual(bot.calls[0][1]["reply_markup"], {"force_reply": True})

        bot2 = FakeBot()
        self._say(bot2, "  воды много\n про другое ")
        row = db.labels(self.conn)[0]
        self.assertEqual((row["label"], row["reason"]), (-1, "воды много про другое"))
        self.assertIsNone(db.get_meta(self.conn, "pending_reason"))
        self.assertEqual([m for m, p in bot2.calls], ["editMessageReplyMarkup", "sendMessage"])
        self.assertEqual(bot2.calls[0][1]["message_id"], 77)
        buttons = {b["callback_data"]: b["text"]
                   for line in bot2.calls[0][1]["reply_markup"]["inline_keyboard"] for b in line}
        self.assertIn("✅", buttons[f"r:{self.pid}:txt"])
        self.assertIn("воды много про другое", bot2.calls[1][1]["text"])

    def test_cancel_clears_pending_reason(self):
        bot = FakeBot()
        self._tap(bot, f"r:{self.pid}:txt")
        self.assertIsNotNone(db.get_meta(self.conn, "pending_reason"))
        self._say(bot, "/cancel")
        self.assertIsNone(db.get_meta(self.conn, "pending_reason"))
        self.assertEqual(db.labels(self.conn), [])
        self.assertEqual(bot.calls[-1][0], "sendMessage")
        self.assertIn("Отменено", bot.calls[-1][1]["text"])

    def test_expired_pending_reason_is_ignored_and_cleared(self):
        db.set_meta(self.conn, "pending_reason",
                    {"post_id": self.pid, "message_id": 77, "expires_at": db.now() - 1})
        bot = FakeBot()
        self._say(bot, "старая причина")
        self.assertEqual(db.labels(self.conn), [])
        self.assertEqual(bot.calls, [])
        self.assertIsNone(db.get_meta(self.conn, "pending_reason"))

    def test_reply_to_digest_card_saves_reason(self):
        bot = FakeBot()
        self._say(bot, "не по теме\n вообще", reply_id=77)
        row = db.labels(self.conn)[0]
        self.assertEqual((row["label"], row["reason"]), (-1, "не по теме вообще"))
        self.assertEqual([m for m, p in bot.calls], ["editMessageReplyMarkup", "sendMessage"])
        self.assertEqual(bot.calls[0][1]["message_id"], 77)
        self.assertIn("не по теме вообще", bot.calls[1][1]["text"])

    def test_command_is_not_saved_as_reason(self):
        db.set_meta(self.conn, "pending_reason",
                    {"post_id": self.pid, "message_id": 77, "expires_at": db.now() + 600})
        bot = FakeBot()
        self._say(bot, "/stats", reply_id=77)
        self.assertEqual(db.labels(self.conn), [])
        self.assertIsNotNone(db.get_meta(self.conn, "pending_reason"))

    def test_foreign_reason_callbacks_and_messages_are_fully_ignored(self):
        bot = FakeBot()
        for data in (f"r:{self.pid}:ad", f"r:{self.pid}:txt"):
            self._tap(bot, data, uid=999)
            self._tap(bot, data, chat=999)
        self.assertEqual(db.labels(self.conn), [])
        self.assertIsNone(db.get_meta(self.conn, "pending_reason"))
        self.assertEqual(bot.calls, [])

        db.set_meta(self.conn, "pending_reason",
                    {"post_id": self.pid, "message_id": 77, "expires_at": db.now() + 600})
        self._say(bot, "чужая причина", uid=999, reply_id=77)
        self._say(bot, "/cancel", uid=999)
        self.assertEqual(db.labels(self.conn), [])
        self.assertEqual(db.get_meta(self.conn, "pending_reason")["post_id"], self.pid)
        self.assertEqual(bot.calls, [])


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


class ClusterAndCategoryTests(unittest.TestCase):
    def test_cluster_similar_keeps_best_and_escapes_other_source_links(self):
        first = row(1, 8)
        first.update(summary="Python release 2026: new API", channel_title="HN <&",
                     source_kind="rss", category="AI", canonical_url="")
        second = row(2, 9)
        second.update(summary="python release 2026 new api", channel_title="Blog <&>",
                      source_kind="hn", category="AI", canonical_url="",
                      link="https://blog.example/post?a=1&b=2")
        other = row(3, 7)
        other.update(summary="Completely unrelated story", channel_title="Other")
        clustered = digest.cluster_similar([first, second, other])
        self.assertEqual(len(clustered), 2)
        best = next(item for item in clustered if item["id"] == 2)
        self.assertEqual([item["id"] for item in best["also"]], [1])
        text = digest.format_item(best, "main")
        self.assertIn("hn · AI", text)
        self.assertIn("Также в:", text)
        self.assertIn("Blog &lt;&amp;&gt;", text)
        self.assertIn("a=1&amp;b=2", text)
        self.assertNotIn("Blog <&>", text)

    def test_cluster_similar_uses_canonical_url(self):
        first = row(1, 4)
        second = row(2, 8)
        first.update(summary="one wording", canonical_url="https://example.com/story?id=7&utm_source=x")
        second.update(summary="another wording", canonical_url="https://www.example.com/story?id=7")
        clustered = digest.cluster_similar([first, second])
        self.assertEqual(len(clustered), 1)
        self.assertEqual(clustered[0]["id"], 2)
        self.assertEqual(clustered[0]["also"][0]["id"], 1)

    def test_source_limit_and_categories_keyboard(self):
        rows = [row(i, 10 - i, topic=f"T{i}") for i in range(1, 7)]
        for item in rows:
            item["source_id"] = 1 if item["id"] <= 4 else 2
            item["channel_title"] = f"Source {item['source_id']}"
        main, borderline = digest.choose(rows, 0, 20, 20, 0, max_items_per_source=2)
        self.assertEqual([item["id"] for item in main], [1, 2, 5, 6])
        self.assertEqual(borderline, [])
        # По умолчанию тоже действует лимит 5 на один источник.
        same_source = [row(i, 10 - i, topic=f"T{i}") for i in range(1, 8)]
        main, _ = digest.choose(same_source, 0, 20, 20, 0)
        self.assertEqual(len(main), 5)

        names = [f"Category {i}" for i in range(15)] + ["AI", "AI"]
        keyboard = digest.categories_keyboard(names)
        buttons = [button for line in keyboard["inline_keyboard"] for button in line]
        self.assertEqual(buttons[0], {"text": "Всё", "callback_data": "t:all"})
        self.assertEqual(len(buttons), 13)                       # Всё + не более 12 категорий
        self.assertEqual(len({button["callback_data"] for button in buttons}), len(buttons))
        self.assertTrue(all(len(button["callback_data"].encode("utf-8")) <= 64 for button in buttons))


class CategoryTabTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.connect(Path(tmp.name) / "curator.db")
        self.addCleanup(self.conn.close)
        self.st = type("St", (), {"lookback_hours": 24})()
        db.set_meta(self.conn, "chat_id", ME)
        db.upsert_channel(self.conn, -1001, title="Channel <&", username="a", category="AI")
        db.upsert_channel(self.conn, -1002, title="News channel", username="b", category="News")
        db.upsert_channel(self.conn, -1003, title="Muted", username="c", mode="muted", category="Hidden")
        db.add_profile(self.conn, "Профиль", threshold=6, origin="initial")
        specs = [(-1001, 1, 10, "AI <&> summary"), (-1001, 2, 9, "AI second"),
                 (-1002, 1, 8, "News post"), (-1003, 1, 10, "Hidden post")]
        posts = [Post(channel_id=channel, msg_id=msg, date=db.now(), text=f"text {channel} {msg}",
                      link=f"https://example.com/{msg}?a=1&b=2") for channel, msg, _, _ in specs]
        db.add_posts(self.conn, [(post, "") for post in posts])
        ids = [self.conn.execute("SELECT id FROM posts WHERE channel_id=? AND msg_id=?",
                                 (channel, msg)).fetchone()[0] for channel, msg, _, _ in specs]
        db.add_scores(self.conn, [(pid, 1, score, "Тема <&>", summary, "m", "p")
                                  for pid, (_, _, score, summary) in zip(ids, specs)])
        digest_id = db.create_digest(self.conn, 1)
        db.add_digest_item(self.conn, digest_id, ids[0], "main", 77)
        self.before = self.conn.execute("SELECT count(*) FROM digest_items").fetchone()[0]

    def callback(self, bot, data, uid=ME, chat=ME):
        feedback.on_update(self.st, self.conn, bot, {"callback_query": {
            "id": "tab-cq", "data": data, "from": {"id": uid}, "message": {"chat": {"id": chat}}}})

    def test_categories_commands_show_only_active_tabs_without_writes(self):
        for command in ("/categories", "/cats"):
            bot = FakeBot()
            feedback.on_update(self.st, self.conn, bot, {"message": {
                "chat": {"id": ME, "type": "private"}, "text": command}})
            payload = bot.calls[-1][1]
            buttons = [button for line in payload["reply_markup"]["inline_keyboard"] for button in line]
            self.assertEqual(buttons[0]["text"], "Всё")
            self.assertIn("AI", [button["text"] for button in buttons])
            self.assertIn("News", [button["text"] for button in buttons])
            self.assertNotIn("Hidden", [button["text"] for button in buttons])
            self.assertEqual(self.conn.execute("SELECT count(*) FROM digest_items").fetchone()[0], self.before)

    def test_owner_tab_is_sorted_compact_and_does_not_touch_digest_items(self):
        bot = FakeBot()
        self.callback(bot, digest.category_callback("AI"))
        sent = [payload for method, payload in bot.calls if method == "sendMessage"]
        self.assertEqual(len(sent), 1)
        text = sent[0]["text"]
        self.assertLessEqual(len(text), 4096)
        self.assertIn("Channel &lt;&amp;", text)
        self.assertIn("10/10", text)
        self.assertLess(text.index("10/10"), text.index("9/10"))
        self.assertNotIn("News post", text)
        self.assertNotIn("Hidden post", text)
        self.assertIn("<a href=", text)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM digest_items").fetchone()[0], self.before)

        bot = FakeBot()
        self.callback(bot, "t:all")
        text = [payload for method, payload in bot.calls if method == "sendMessage"][0]["text"]
        self.assertIn("News post", text)
        self.assertNotIn("Hidden post", text)

    def test_foreign_tab_is_silent_and_long_lists_fit_telegram_limit(self):
        bot = FakeBot()
        self.callback(bot, "t:all", uid=999)
        self.assertEqual(bot.calls, [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM digest_items").fetchone()[0], self.before)

        rows = [{"score": 10 - i, "channel_title": "Source " + "x" * 200,
                 "category": "Category " + "y" * 200, "summary": "<&>" * 300,
                 "link": f"https://example.com/{i}?a=1&b=2"} for i in range(10)]
        text = feedback.category_list_text(rows)
        self.assertLessEqual(len(text), 4096)
        self.assertLessEqual(text.count("<a href="), 10)
        self.assertNotIn("<&>", text)


if __name__ == "__main__":
    unittest.main()
