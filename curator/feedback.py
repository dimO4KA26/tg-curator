#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Обработка нажатий 👍/👎 и сообщений боту. Фидбек сразу попадает в базу —
следующий же проход оценщика возьмёт эти посты как примеры.
Команды и кнопки принимаются только от владельца: chat_id из .env (OWNER_CHAT_ID)
или первый закреплённый в meta chat_id; чужие обновления молча игнорируются."""
from . import db
from .bot import BotError
from .digest import keyboard

HELP = ("Я читаю выбранные тобой каналы и присылаю подборку по твоим темам.\n"
        "👍 под постом — пригодилось, 👎 — не нужно. Отбор подстраивается под нажатия.\n"
        "/stats — как идёт отбор.")


def same_id(a, b):
    """Сравнение Telegram id (в .env/Meta может лежать и число, и строка)."""
    if a is None or b is None or isinstance(a, bool) or isinstance(b, bool):
        return False
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return False


def owner_id(st, conn):
    """Настроенный владелец (OWNER_CHAT_ID) или закреплённый в meta, либо None."""
    configured = getattr(st, "owner_chat_id", None)
    if configured not in (None, ""):
        return configured
    return db.get_meta(conn, "chat_id")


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


def on_callback(st, conn, bot, callback):
    owner = owner_id(st, conn)
    if owner is None:
        return                                     # владелец ещё не известен: кнопки не принимаем
    frm = callback.get("from") or {}
    msg = callback.get("message") or {}
    msg_chat = msg.get("chat") or {}
    if not (same_id(frm.get("id"), owner) and same_id(msg_chat.get("id"), owner)):
        return                                     # чужой callback или чужой чат — молча игнорируем
    data = callback.get("data") or ""
    if data[:1] not in ("u", "d") or not data[1:].isdigit():
        return
    post_id, label = int(data[1:]), 1 if data[0] == "u" else -1
    kind = conn.execute("SELECT kind FROM digest_items WHERE post_id=? ORDER BY digest_id DESC LIMIT 1",
                        (post_id,)).fetchone()
    db.set_label(conn, post_id, label, source=kind[0] if kind else "digest")
    if msg.get("message_id"):
        try:
            bot.call("editMessageReplyMarkup", {"chat_id": msg_chat["id"], "message_id": msg["message_id"],
                                                "reply_markup": keyboard(post_id, label)})
        except BotError:                            # повторное нажатие той же кнопки: «message is not modified»
            pass
    bot.call("answerCallbackQuery", {"callback_query_id": callback["id"],
                                     "text": "Учту 👍" if label == 1 else "Понял, меньше такого"})


def on_update(st, conn, bot, update):
    callback = update.get("callback_query")
    if callback:
        return on_callback(st, conn, bot, callback)
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") != "private" or not chat.get("id"):
        return
    uid = chat["id"]
    configured = getattr(st, "owner_chat_id", None)
    if configured not in (None, ""):
        if not same_id(uid, configured):
            return                                 # OWNER_CHAT_ID задан — остальные молча игнорируются
        if not same_id(db.get_meta(conn, "chat_id"), configured):
            db.set_meta(conn, "chat_id", int(configured))   # чтобы дайджест уходил владельцу
    else:
        pinned = db.get_meta(conn, "chat_id")
        if pinned is None:                         # владелец — тот, кто первым написал боту
            db.set_meta(conn, "chat_id", uid)
        elif not same_id(uid, pinned):
            return                                 # чужой чат: не отвечаем и ничего не меняем
    text = (msg.get("text") or "").strip()
    if text.startswith("/start"):
        bot.call("sendMessage", {"chat_id": uid, "text": HELP})
    elif text.startswith("/stats"):
        bot.call("sendMessage", {"chat_id": uid, "text": stats_text(conn)})
