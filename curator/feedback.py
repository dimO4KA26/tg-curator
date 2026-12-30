#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Обработка нажатий 👍/👎, вкладок категорий и сообщений боту. Фидбек сразу
попадает в базу — следующий же проход оценщика возьмёт эти посты как примеры.
Команды и кнопки принимаются только от владельца: chat_id из .env (OWNER_CHAT_ID)
или первый закреплённый в meta chat_id; чужие обновления молча игнорируются."""
from html import escape

from . import db, digest
from .bot import BotError
from .digest import (REASON_TEXT_BY_CODE, TEXT_REASON_CODE, categories_keyboard,
                     categories_text, category_callback, keyboard)

HELP = ("Я читаю выбранные тобой каналы и присылаю подборку по твоим темам.\n"
        "👍 под постом — пригодилось, 👎 — не нужно. Отбор подстраивается под нажатия.\n"
        "/categories или /cats — вкладки «Всё» и активных категорий.\n"
        "/stats — как идёт отбор.")

TELEGRAM_TEXT_LIMIT = 4096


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


def _clip(value, limit):
    """Одна строка без HTML-разметки; обрезаем до escape, а не после него."""
    text = " ".join(str(value or "").split())
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 1)].rstrip() + "…"


def _value(row, name, default=""):
    if isinstance(row, dict):
        return row.get(name, default)
    keys = getattr(row, "keys", None)
    if callable(keys) and name in keys():
        return row[name]
    return getattr(row, name, default)


def _category_entry(row, summary_limit=160, compact=False):
    """Один кликабельный элемент вкладки; все динамические части экранированы."""
    source = str(_value(row, "channel_title", "") or _value(row, "source_title", "") or
                 _value(row, "source_kind", "") or _value(row, "source", "") or
                 _value(row, "platform", "") or "источник")
    category = str(_value(row, "category", "") or _value(row, "source_category", "") or "")
    score = _value(row, "score", 0)
    label_parts = [source]
    if category:
        label_parts.append(category)
    label_parts.append(f"{score}/10")
    label = _clip(" · ".join(label_parts), 45 if compact else 80)
    link = str(_value(row, "link", "") or _value(row, "url", "") or
               _value(row, "canonical_url", "") or _value(row, "canonical", "") or "#")
    if len(link) > 1000:
        canonical = str(_value(row, "canonical_url", "") or _value(row, "canonical", "") or "")
        if canonical and len(canonical) < len(link):
            link = canonical             # предпочитаем короткий канонический адрес
    summary = _clip(_value(row, "summary", "") or _value(row, "text", ""), summary_limit)
    text = f'<a href="{escape(link, quote=True)}">{escape(label)}</a>'
    if summary:
        text += "\n" + escape(summary)
    return text


def _category_message(header, entries):
    return header + ("\n" + "\n".join(entries) if entries else "")


def _row_sort_key(row):
    try:
        score = float(_value(row, "score", 0) or 0)
    except (TypeError, ValueError):
        score = 0.0
    try:
        date = int(_value(row, "date", 0) or 0)
    except (TypeError, ValueError):
        date = 0
    return -score, -date


def category_list_text(rows, category=None, lookback_hours=24, max_chars=TELEGRAM_TEXT_LIMIT):
    """Компактный HTML-список для вкладки, не длиннее лимита Telegram.

    Сначала пытаемся оставить сводку, затем постепенно укорачиваем её. Если
    даже короткий элемент не помещается, пропускаем его; заголовок и все
    динамические значения заранее ограничены по длине.
    """
    label = "Всё" if category is None else str(category)
    try:
        hours = max(0, int(lookback_hours))
    except (TypeError, ValueError):
        hours = 24
    try:
        max_chars = max(1, int(max_chars))
    except (TypeError, ValueError):
        max_chars = TELEGRAM_TEXT_LIMIT
    header = f"📋 {escape(_clip(label, 60))} · за {hours} ч"
    rows = sorted(list(rows or []), key=_row_sort_key)[:10]
    entries = []

    def fits(candidate):
        return len(_category_message(header, [*entries, candidate])) <= max_chars

    for row in rows:
        for summary_limit in (160, 100, 60, 30, 0):
            candidate = _category_entry(row, summary_limit)
            if fits(candidate):
                entries.append(candidate)
                break
        else:
            # Даже в самом компактном варианте оставляем короткую сводку,
            # если она есть в исходной строке.
            candidate = _category_entry(row, 10, compact=True)
            if fits(candidate):
                entries.append(candidate)

    text = _category_message(header, entries)
    if not entries:
        note = "Свежих оценённых постов нет." if not rows else "Посты не помещаются в сообщение."
        if len(header) + 1 + len(note) <= max_chars:
            text = header + "\n" + note
    # Страховка для нестандартного max_chars: никогда не отправляем больше.
    while len(text) > max_chars and entries:
        entries.pop()
        text = _category_message(header, entries)
    if len(text) > max_chars:
        text = escape(_clip(label, max(1, max_chars // 6)))[:max_chars]
    return text


# Короткий алиас полезен для внешних проверок и не меняет основной API.
category_text = category_list_text


def _category_for_callback(conn, data):
    """(найдена ли вкладка, категория или None для «Всё», подпись)."""
    if data == "t:all":
        return True, None, "Всё"
    if not data.startswith("t:"):
        return False, None, ""
    categories = db.active_categories(conn)[:12]
    for index, category in enumerate(categories):
        expected = category_callback(category)
        if data == expected or data == f"{expected}:{index}":
            return True, category, category
    token = data[2:]
    # Индексная форма тоже понятна ручным/старым callback: t:0 или t:i0.
    if token.startswith("i") and token[1:].isdigit():
        index = int(token[1:])
    elif token.isdigit():
        index = int(token)
    else:
        return False, None, ""
    if 0 <= index < len(categories):
        return True, categories[index], categories[index]
    return False, None, ""


def _show_category(st, conn, bot, callback, category, label, chat_id):
    try:
        hours = max(0, int(getattr(st, "lookback_hours", 24)))
    except (TypeError, ValueError):
        hours = 24
    cutoff = db.now() - hours * 3600
    rows = list(db.tab_candidates(conn, db.current_profile(conn), cutoff,
                                  category=category, limit=10))
    fresh = []
    for row in rows:
        date = _value(row, "date", None)
        if date is not None:
            try:
                if int(date) < cutoff:
                    continue
            except (TypeError, ValueError):
                pass
        fresh.append(row)
    rows = fresh
    if category is not None:
        rows = [row for row in rows if str(_value(row, "category", "") or
                                           _value(row, "source_category", "") or "") == category]
    text = category_list_text(rows, category=category, lookback_hours=hours)
    bot.call("answerCallbackQuery", {"callback_query_id": callback.get("id", ""), "text": label})
    bot.call("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                             "disable_web_page_preview": True,
                             "reply_markup": categories_keyboard(conn)})


PENDING_REASON_TTL_S = 600
REASON_PROMPT = "Напиши одной строкой, почему пост не подошёл, или /cancel"


def _clear_pending_reason(conn):
    if hasattr(db, "delete_meta"):
        db.delete_meta(conn, "pending_reason")
    else:
        db.set_meta(conn, "pending_reason", None)


def _active_pending_reason(conn):
    """Живой (неистёкший) pending_reason или None; истёкший сразу чистим."""
    pending = db.get_meta(conn, "pending_reason")
    if not pending:
        return None
    if not isinstance(pending, dict):
        _clear_pending_reason(conn)
        return None
    try:
        post_id = int(pending.get("post_id"))
    except (TypeError, ValueError):
        _clear_pending_reason(conn)
        return None
    expires_at = pending.get("expires_at")
    if expires_at is not None:
        try:
            expires_at = int(expires_at)
        except (TypeError, ValueError):
            _clear_pending_reason(conn)
            return None
        if expires_at <= db.now():
            _clear_pending_reason(conn)
            return None
    return {"post_id": post_id, "message_id": pending.get("message_id"),
            "expires_at": expires_at}


def _edit_keyboard(bot, chat_id, message_id, post_id, label, reason=""):
    if not chat_id or not message_id:
        return
    try:
        bot.call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
                                            "reply_markup": keyboard(post_id, label, reason)})
    except BotError:                            # повторное нажатие: «message is not modified»
        pass


MORE_EMPTY_TEXT = "Больше нет"


def _hide_more_button(conn, bot, chat_id, message_id):
    """Снимает кнопку «ещё» с исходного сообщения (но не с карточки поста)."""
    if not chat_id or not message_id:
        return
    if db.find_post_by_message_id(conn, message_id) is not None:
        return                                    # сообщение карточки: там кнопки 👍/👎, не трогаем
    try:
        bot.call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
                                            "reply_markup": {"inline_keyboard": []}})
    except BotError:
        pass


def _handle_more_callback(st, conn, bot, callback, msg, msg_chat, frm, limit):
    chat_id = msg_chat.get("id", frm.get("id"))
    message_id = msg.get("message_id")
    cards = digest.more_candidates(conn, st, limit=limit)
    if not cards:
        bot.call("answerCallbackQuery", {"callback_query_id": callback.get("id", ""),
                                         "text": MORE_EMPTY_TEXT})
        _hide_more_button(conn, bot, chat_id, message_id)
        return
    bot.call("answerCallbackQuery", {"callback_query_id": callback.get("id", ""),
                                     "text": digest.MORE_BUTTON_TEXT})
    _hide_more_button(conn, bot, chat_id, message_id)
    sent, _digest_id = digest.send_next(st, conn, bot, chat_id, limit=limit, cards=cards)
    if sent and digest.has_more_candidates(conn, st):
        bot.call("sendMessage", {"chat_id": chat_id, "text": digest.MORE_TEXT,
                                 "reply_markup": digest.more_keyboard()})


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
    if data.startswith("t:"):
        found, category, label = _category_for_callback(conn, data)
        if found:
            _show_category(st, conn, bot, callback, category, label, msg_chat.get("id", frm.get("id")))
        return                                     # просмотр вкладки не пишет digest_items/labels
    if data == "more:10" or data.startswith("more:"):
        parts = data.split(":")
        if len(parts) != 2 or (parts[1] and not parts[1].isdigit()):
            return
        limit = int(parts[1]) if parts[1] else digest.MORE_BATCH_SIZE
        _handle_more_callback(st, conn, bot, callback, msg, msg_chat, frm, limit)
        return
    if data.startswith("r:"):
        parts = data.split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            return
        post_id, code = int(parts[1]), parts[2]
        if code == TEXT_REASON_CODE:
            db.set_meta(conn, "pending_reason",
                        {"post_id": post_id, "message_id": msg.get("message_id"),
                         "expires_at": db.now() + PENDING_REASON_TTL_S})
            bot.call("sendMessage", {"chat_id": msg_chat.get("id", frm.get("id")),
                                     "text": REASON_PROMPT,
                                     "reply_markup": {"force_reply": True}})
            return
        reason = REASON_TEXT_BY_CODE.get(code)
        if reason is None:
            return
        db.set_label_reason(conn, post_id, reason)
        _edit_keyboard(bot, msg_chat.get("id"), msg.get("message_id"), post_id, -1, reason)
        bot.call("answerCallbackQuery", {"callback_query_id": callback.get("id", ""),
                                         "text": f"Учту: {reason}"})
        return
    if data[:1] not in ("u", "d") or not data[1:].isdigit():
        return
    post_id, label = int(data[1:]), 1 if data[0] == "u" else -1
    kind = conn.execute("SELECT kind FROM digest_items WHERE post_id=? ORDER BY digest_id DESC LIMIT 1",
                        (post_id,)).fetchone()
    db.set_label(conn, post_id, label, source=kind[0] if kind else "digest")
    reason = ""
    if label == -1:                               # повторный 👎 не должен терять уже выбранную причину на клавиатуре
        row = conn.execute("SELECT reason FROM labels WHERE post_id=?", (post_id,)).fetchone()
        if row:
            reason = row[0] or ""
    if msg.get("message_id"):
        try:
            bot.call("editMessageReplyMarkup", {"chat_id": msg_chat["id"], "message_id": msg["message_id"],
                                                "reply_markup": keyboard(post_id, label, reason)})
        except BotError:                            # повторное нажатие той же кнопки: «message is not modified»
            pass
    bot.call("answerCallbackQuery", {"callback_query_id": callback["id"],
                                     "text": "Учту 👍" if label == 1 else "Понял, меньше такого"})


def _handle_reason_text(conn, bot, msg, uid, text):
    """Текст владельца как причина дизлайка: сначала прямой Reply на карточку,
    иначе активный pending_reason. Возвращает True, если причина сохранена."""
    reply = msg.get("reply_to_message") or {}
    reply_id = reply.get("message_id") if isinstance(reply, dict) else getattr(reply, "message_id", None)
    if reply_id is None:                          # запасной плоский вид того же поля
        reply_id = (reply.get("reply_to_message_id") if isinstance(reply, dict)
                    else getattr(reply, "reply_to_message_id", None)) or msg.get("reply_to_message_id")
    if reply_id is not None:
        found = db.find_post_by_message_id(conn, reply_id)
        if found is not None:
            post_id = int(found)
            cleaned = db.set_label_reason(conn, post_id, text) or " ".join(str(text).split())[:200]
            _edit_keyboard(bot, uid, reply_id, post_id, -1, cleaned)
            bot.call("sendMessage", {"chat_id": uid, "text": f"Учту причину: {cleaned}"})
            return True
    pending = _active_pending_reason(conn)
    if pending is None:
        return False
    post_id = pending["post_id"]
    cleaned = db.set_label_reason(conn, post_id, text) or " ".join(str(text).split())[:200]
    _clear_pending_reason(conn)
    if pending.get("message_id"):
        _edit_keyboard(bot, uid, pending["message_id"], post_id, -1, cleaned)
    bot.call("sendMessage", {"chat_id": uid, "text": f"Учту причину: {cleaned}"})
    return True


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
    command = text.split()[0].split("@")[0] if text else ""
    if command == "/cancel":
        _clear_pending_reason(conn)
        bot.call("sendMessage", {"chat_id": uid, "text": "Отменено."})
    elif text.startswith("/start"):
        bot.call("sendMessage", {"chat_id": uid, "text": HELP})
    elif text.startswith(("/categories", "/cats")):
        bot.call("sendMessage", {"chat_id": uid, "text": categories_text(),
                                 "reply_markup": categories_keyboard(conn)})
    elif text.startswith("/stats"):
        bot.call("sendMessage", {"chat_id": uid, "text": stats_text(conn)})
    elif text and not text.startswith("/"):
        _handle_reason_text(conn, bot, msg, uid, text)
