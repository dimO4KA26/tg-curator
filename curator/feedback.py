#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Обработка нажатий 👍/👎 и сообщений боту. Фидбек сразу попадает в базу —
следующий же проход оценщика возьмёт эти посты как примеры."""
from . import db
from .bot import BotError
from .digest import keyboard

HELP = ("Я читаю выбранные тобой каналы и присылаю подборку по твоим темам.\n"
        "👍 под постом — пригодилось, 👎 — не нужно. Отбор подстраивается под нажатия.\n"
        "/stats — как идёт отбор.")


def stats_text(conn):
    """Короткая картина отбора: сколько показано, сколько пригодилось."""
    def one(sql, *args):
        return conn.execute(sql, args).fetchone()[0]
    shown = one("SELECT count(*) FROM digest_items")
    up, down = one("SELECT count(*) FROM labels WHERE label=1"), one("SELECT count(*) FROM labels WHERE label=-1")
    scored = one("SELECT count(*) FROM scores")
    lines = [f"Оценено постов: {scored}", f"Показано в подборках: {shown}", f"Твои оценки: 👍 {up} · 👎 {down}"]
    if up + down:
        lines.append(f"Попадание: {100 * up / (up + down):.0f}% постов из оценённых пригодились")
        lines.append("Чем больше 👍/👎, тем точнее отбор: они сразу попадают в примеры для нейросети.")
    return "\n".join(lines)


def on_callback(conn, bot, callback):
    data = callback.get("data") or ""
    if data[:1] not in ("u", "d") or not data[1:].isdigit():
        return
    post_id, label = int(data[1:]), 1 if data[0] == "u" else -1
    kind = conn.execute("SELECT kind FROM digest_items WHERE post_id=? ORDER BY digest_id DESC LIMIT 1",
                        (post_id,)).fetchone()
    db.set_label(conn, post_id, label, source=kind[0] if kind else "digest")
    msg = callback.get("message") or {}
    if msg.get("message_id") and (msg.get("chat") or {}).get("id"):
        try:
            bot.call("editMessageReplyMarkup", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                                "reply_markup": keyboard(post_id, label)})
        except BotError:                            # повторное нажатие той же кнопки: «message is not modified»
            pass
    bot.call("answerCallbackQuery", {"callback_query_id": callback["id"],
                                     "text": "Учту 👍" if label == 1 else "Понял, меньше такого"})


def on_update(st, conn, bot, update):
    callback = update.get("callback_query")
    if callback:
        return on_callback(conn, bot, callback)
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") != "private" or not chat.get("id"):
        return
    if db.get_meta(conn, "chat_id") is None:       # владелец — тот, кто первым написал боту
        db.set_meta(conn, "chat_id", chat["id"])
    text = (msg.get("text") or "").strip()
    if text.startswith("/start"):
        bot.call("sendMessage", {"chat_id": chat["id"], "text": HELP})
    elif text.startswith("/stats"):
        bot.call("sendMessage", {"chat_id": chat["id"], "text": stats_text(conn)})
