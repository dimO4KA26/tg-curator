#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Дайджест: отбор постов по баллам, оформление и отправка. У каждого поста — своё сообщение
с кнопками 👍/👎: фидбек привязан к конкретному посту. «Не уверен» — посты чуть ниже порога:
их показываем специально, чтобы учиться на сомнительных случаях."""
import time
from collections import Counter
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from . import db

PAUSE_S = 1.0          # Bot API: не больше одного сообщения в секунду в один чат
SPAN = 2               # «не уверен» — это балл в пределах SPAN ниже порога


def choose(rows, threshold, max_items, per_topic, borderline_n, span=SPAN):
    """(основные, спорные). Основные — не ниже порога, не больше per_topic на одну тему.
    Спорные — из диапазона [порог − span, порог). rows уже идут по убыванию балла."""
    main, per, unsure = [], Counter(), []
    for r in rows:
        if r["score"] >= threshold:
            if per[r["topic"]] < per_topic:
                main.append(r)
                per[r["topic"]] += 1
        elif r["score"] >= threshold - span:
            unsure.append(r)
    return main[:max_items], unsure[:borderline_n]


def keyboard(post_id, label=0):
    """Кнопки под постом. label — уже выбранное (1, -1 или 0): отмечается галочкой."""
    return {"inline_keyboard": [[
        {"text": "👍 ✅" if label == 1 else "👍", "callback_data": f"u{post_id}"},
        {"text": "👎 ✅" if label == -1 else "👎", "callback_data": f"d{post_id}"}]]}


def format_item(row, kind):
    mark = "❓ Не уверен: " if kind == "borderline" else ""
    return (f'<b>{escape(row["topic"])} · {row["score"]}/10</b>\n'
            f'{mark}{escape(row["summary"])}\n'
            f'<a href="{escape(row["link"], quote=True)}">Открыть пост</a> · <i>{escape(row["channel_title"])}</i>')


def header_text(main, borderline, now):
    when = now.strftime("%d.%m %H:%M")
    if not main and not borderline:
        return f"📋 Подборка · {when}\nПо твоим темам за последние сутки ничего не набралось."
    parts = [f"📋 Подборка · {when}"]
    if main:
        topics = sorted({r["topic"] for r in main}, key=str.casefold)
        parts.append(f"{len(main)} постов · темы: {', '.join(escape(t) for t in topics)}")
    if borderline:
        parts.append(f"❓ {len(borderline)} спорных — оцени их кнопками, это учитывается в отборе")
    parts.append("Ниже каждый пост отдельно: 👍 — пригодилось, 👎 — не нужно.")
    return "\n".join(parts)


def build(st, conn, test=False):
    """Что показать сейчас: заголовок и списки постов. Ничего не отправляет и не помечает."""
    profile = db.current_profile(conn)
    rows = db.candidates(conn, profile, db.now() - st.lookback_hours * 3600)
    main, borderline = choose(rows, profile["threshold"], st.max_items, st.max_items_per_topic, st.borderline_items)
    if test:
        main, borderline = main[:2], borderline[:1]
    return profile, main, borderline


def send(st, conn, bot, timezone_name, now=None, test=False, log=print):
    """Собирает выпуск и рассылает: заголовок, затем по сообщению на пост с кнопками.
    test — тихая отправка (без звука) и не больше двух постов. Возвращает (id выпуска, основных, спорных)."""
    now = now or datetime.now(ZoneInfo(timezone_name))
    chat_id = db.get_meta(conn, "chat_id")
    if not chat_id:
        raise RuntimeError("не знаю, кому слать подборку — напиши боту любое сообщение, например /start")
    profile, main, borderline = build(st, conn, test)
    base = {"chat_id": chat_id, "parse_mode": "HTML", "disable_web_page_preview": True, "disable_notification": test}
    bot.call("sendMessage", {**base, "text": header_text(main, borderline, now)})
    digest_id = db.create_digest(conn, profile["version"])
    for kind, items in (("main", main), ("borderline", borderline)):
        for row in items:
            time.sleep(PAUSE_S)
            sent = bot.call("sendMessage", {**base, "text": format_item(row, kind), "reply_markup": keyboard(row["id"])})
            db.add_digest_item(conn, digest_id, row["id"], kind, sent["message_id"])
    log(f"выпуск №{digest_id}: постов {len(main)}, спорных {len(borderline)}")
    return digest_id, len(main), len(borderline)
