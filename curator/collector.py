#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Сборщик: читает новые посты из выбранных каналов через сессию пользователя и кладёт их в базу.
К Telegram обращается только run_collect(); остальное — чистые функции, их тестируем без сети."""
import asyncio
import os
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone

from . import config, db, prefilter
from .model import Post
from .urlnorm import normalize_url

PAUSE_S = 1.0            # пауза между каналами: не дёргаем Telegram без необходимости
MAX_TEXT = 4000          # длиннее не храним: для оценки темы хватает начала


def post_link(username, channel_id, msg_id):
    """Публичный канал — красивая ссылка, приватный — t.me/c/<внутренний id>/<номер>."""
    if username:
        return f"https://t.me/{username}/{msg_id}"
    internal = -channel_id - 1000000000000 if str(channel_id).startswith("-100") else -channel_id   # отмеченный id → внутренний
    return f"https://t.me/c/{internal}/{msg_id}"


def to_post(channel_id, username, msg):
    """Сообщение Telegram → запись Post. Нюансы: подпись к медиа — это тот же msg.message;
    служебные сообщения (закреп, настройки реакций) несут action; дата у Telegram — UTC."""
    text = (msg.message or "").strip()[:MAX_TEXT]
    media_type = next((kind for attr, kind in (("photo", "photo"), ("video", "video"), ("document", "document"),
                                               ("webpage", "link"), ("poll", "poll"), ("contact", "contact"),
                                               ("geo", "geo")) if getattr(msg, attr, None)), "")
    fwd = ""
    if getattr(msg, "fwd_from", None):
        f = msg.fwd_from
        fwd = getattr(f, "from_name", None) or ("канал" if getattr(f, "channel_post", None) else "пользователь")
    return Post(channel_id=channel_id, msg_id=msg.id, date=int(msg.date.timestamp()), text=text,
                has_media=bool(getattr(msg, "media", None)) or bool(media_type), media_type=media_type, fwd_from=fwd,
                link=post_link(username, channel_id, msg.id), is_service=getattr(msg, "action", None) is not None)


def window(st, last_msg_id, now=None):
    """(параметры для iter_messages, since). Либо всё новее последнего прочитанного, либо — при первом
    запуске — только последние initial_history_hours: история идёт от нового к старому, поэтому
    старое отрезаем по дате, а не через offset_date (он ищет более старое, а не более новое)."""
    if last_msg_id:
        return {"limit": st.max_posts_per_run, "min_id": last_msg_id}, None
    since = (now or datetime.now(timezone.utc)) - timedelta(hours=st.initial_history_hours)
    return {"limit": st.max_posts_per_run}, since


LONG_WAIT_S = 120       # дольше этого места в проходе Telegram просить не будет: закончим проход и вернёмся позже


async def collect(client, st, conn, exclude=None, log=print):
    """Один проход по всем незаглушенным каналам. Возвращает счётчики; ошибка одного канала не мешает остальным."""
    total, seen = Counter(), set()
    dedup_since = db.now() - 14 * 86400   # дублем считаем только свежий пост: старая шапка не отсекает новый
    for row in db.channels(conn, ("core", "peripheral")):
        cid, mode = row["id"], row["mode"]
        last = db.last_msg_id(conn, cid)
        kwargs, since = window(st, last)
        items, channel_seen, top, dropped, failed = [], set(), last, Counter(), False
        try:
            async for msg in client.iter_messages(cid, **kwargs):
                if since and msg.date < since:
                    break
                top = max(top, msg.id)
                post = to_post(cid, row["username"], msg)
                ok, why = prefilter.decide(post, mode, exclude, st.min_chars)
                h = prefilter.text_hash(post.text) if ok else ""
                if not ok:
                    dropped[why] += 1
                elif h in channel_seen or h in seen or db.duplicate_of(
                        conn, h, since=dedup_since, canonical_url=normalize_url(post.link)):
                    dropped["repost"] += 1          # тот же текст уже видели в этом или другом канале
                else:
                    channel_seen.add(h)
                    items.append((post, h))
        except Exception as e:                      # один пропавший канал не должен ронять проход
            failed = True
            seconds = getattr(e, "seconds", None)   # у FloodWaitError есть seconds
            if seconds:
                total["flood_waits"] += 1
                log(f"Telegram просит паузу {seconds} с")
                if seconds > LONG_WAIT_S:
                    break
                await asyncio.sleep(seconds + 1)
            else:
                total["errors"] += 1
                config.append_error_log(
                    st.root / "data" / "collector_error.log",
                    f"{datetime.now():%Y-%m-%d %H:%M:%S} канал {cid}: {type(e).__name__}: {e}\n{traceback.format_exc()}")
                log(f"канал {cid}: ошибка {type(e).__name__}, подробности в data/collector_error.log")
            items = []                              # недочитанный канал оставим на следующий проход целиком
        if not failed:                              # хеши упавшего канала не должны глушить репосты в рабочих каналах
            seen.update(channel_seen)
        total["new"] += db.add_posts(conn, items)
        total.update(dropped)
        if not failed and top > last:               # отметка двигается, только если канал прочитан целиком
            db.set_last_msg_id(conn, cid, top)
        await asyncio.sleep(PAUSE_S)
    return dict(total)


def run_collect(st, log=print):
    """Подключается, делает один проход, отключается: между проходами соединение не держим."""
    from telethon import TelegramClient
    missing = [n for n in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH") if not os.environ.get(n, "").strip()]
    if missing:
        raise config.ConfigError("нет " + ", ".join(missing) + " в .env — сначала войди в Telegram мастером")
    conn = db.connect(st.db_path)
    exclude = prefilter.compile_exclude(st.exclude_regex)
    client = TelegramClient(str(st.session_path), int(os.environ["TELEGRAM_API_ID"]), os.environ["TELEGRAM_API_HASH"])

    async def go():
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise config.ConfigError("сессия Telegram не активна — войди заново мастером")
            return await collect(client, st, conn, exclude, log)
        finally:
            await client.disconnect()
    try:
        return asyncio.run(go())
    finally:
        conn.close()
