#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Список каналов пользователя для страницы выбора и сохранение выбора.

Протокол по stdin/stdout, как у входа: запрос в stdin, событие в stdout. Секретов здесь нет —
только названия каналов и настройки. --selftest отдаёт выдуманный список и ничего не пишет."""
import asyncio
import json
import sys
import time
import traceback

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import config, db

FAKE = [
    {"id": -1000000000003, "title": "Мастерская", "username": "workshop", "last": "2026-12-27T10:00:00+00:00"},
    {"id": -1000000000001, "title": "Новости <IT>", "username": "it_news", "last": "2026-12-20T10:00:00+00:00"},
    {"id": -1000000000002, "title": "Закрытый канал", "username": "", "last": None},
]
DIGEST_KEYS = ("times", "timezone")


def emit(event, **data):
    print(json.dumps({"event": event, **data}, ensure_ascii=False), flush=True)


async def list_channels(client):
    """Каналы (не группы и не чаты), на которые подписан пользователь, по алфавиту."""
    from telethon import utils
    items = []
    async for d in client.iter_dialogs():
        e = d.entity
        if not getattr(e, "broadcast", False) or getattr(e, "megagroup", False) or getattr(e, "left", False):
            continue
        when = getattr(d, "date", None)
        items.append({"id": utils.get_peer_id(e), "title": d.name or "", "username": getattr(e, "username", None) or "",
                      "last": when.isoformat() if when else None})
    return sorted(items, key=lambda x: x["title"].casefold())


def apply_selection(conn, items):
    """Выбранные каналы получают свой mode; тех, кого раньше читали, а теперь сняли, заглушаем,
    чтобы накопленные посты не пропали. Возвращает число выбранных."""
    chosen = {}
    for it in items:
        try:
            cid = int(it["id"])
        except (KeyError, TypeError, ValueError):
            continue                                  # запись без нормального id просто игнорируется
        if it.get("mode") in ("core", "peripheral"):
            chosen[cid] = it
    for row in db.channels(conn):
        if row["id"] not in chosen and row["mode"] != "muted":
            db.set_mode(conn, row["id"], "muted")
    for cid, it in chosen.items():
        db.upsert_channel(conn, cid, title=(it.get("title") or "").strip() or str(cid),
                          username=(it.get("username") or "").strip(), mode=it["mode"])
    return len(chosen)


def effective_digest(st, conn):
    """Расписание дайджеста: то, что сохранено на лету, поверх значений из config.toml."""
    return {"times": list(st.digest_times), "timezone": st.timezone, **db.get_meta(conn, "digest", {})}


def check_digest(digest):
    """Проверяет расписание и возвращает его же или падает с понятной причиной."""
    digest = {k: v for k, v in digest.items() if k in DIGEST_KEYS}
    times = digest.get("times")
    if "times" in digest:
        times = digest["times"]
        if not isinstance(times, list) or not times:
            raise ValueError("Укажи хотя бы одно время дайджеста")
        for t in times:
            time.strptime(str(t), "%H:%M")
        digest["times"] = [str(t) for t in times]
    if digest.get("timezone"):
        try:
            ZoneInfo(digest["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Не знаю часовой пояс «{digest['timezone']}» — напиши как Europe/Chisinau") from None
        digest["timezone"] = str(digest["timezone"])
    return digest


def save(conn, req):
    """Применяет то, что передано: выбор каналов, текст профиля, расписание."""
    result = {}
    if "items" in req:
        result["channels"] = apply_selection(conn, req["items"])
    interest = (req.get("interest") or "").strip()
    if interest:
        cur = db.current_profile(conn) or {}
        if interest != cur.get("interest"):
            cur = cur or {}
            result["profile_version"] = db.add_profile(
                conn, interest, cur.get("include_kw", []), cur.get("exclude_kw", []), cur.get("threshold", 6),
                note="вписан на странице выбора каналов", origin="manual")
    if req.get("digest"):
        digest = check_digest(req["digest"])
        if digest:
            db.set_meta(conn, "digest", digest)
            result["digest"] = db.get_meta(conn, "digest", {})
    return result


async def listing(st, selftest):
    """Список каналов с отметкой, кто уже выбран; в тестовом режиме — выдуманный."""
    conn = db.connect(st.db_path)
    try:
        if selftest:
            items = [dict(x) for x in FAKE]
        else:
            from telethon import TelegramClient
            import os
            api_id, api_hash = os.environ.get("TELEGRAM_API_ID", "").strip(), os.environ.get("TELEGRAM_API_HASH", "").strip()
            if not (api_id and api_hash):
                raise config.ConfigError("нет TELEGRAM_API_ID/TELEGRAM_API_HASH в .env — сначала войди мастером")
            client = TelegramClient(str(st.session_path), int(api_id), api_hash)
            await client.connect()
            try:
                if not await client.is_user_authorized():
                    raise config.ConfigError("сессия Telegram не активна — войди заново мастером")
                items = await list_channels(client)
            finally:
                await client.disconnect()
        chosen = {r["id"]: r["mode"] for r in db.channels(conn)}
        for it in items:
            it["mode"] = chosen.get(it["id"])
        return items
    finally:
        conn.close()


async def pipe_loop(st, selftest):
    conn, loop = db.connect(st.db_path), asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        try:
            req = json.loads(line)
            action = req.get("action")
            if action == "list":
                items = await listing(st, selftest)
                emit("channels", items=items, profile=db.current_profile(conn), digest=effective_digest(st, conn))
            elif action == "save":
                if selftest:
                    emit("saved", channels=len(req.get("items", [])), profile_version=9, digest=req.get("digest"), selftest=True)
                else:
                    emit("saved", **save(conn, req))
            elif action == "stats":
                emit("stats", **db.stats(conn))
            else:
                emit("error", message="неизвестное действие")
        except (ValueError, config.ConfigError) as e:
            emit("error", message=str(e))
        except Exception as e:
            (st.root / "data").mkdir(parents=True, exist_ok=True)
            with open(st.root / "data" / "dialogs_error.log", "a", encoding="utf-8") as f:
                traceback.print_exc(file=f)
            emit("error", message=f"Внутренняя ошибка ({type(e).__name__}). Подробности — в data/dialogs_error.log на VM")
    conn.close()


def run_pipe(st, selftest=False):
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(pipe_loop(st, selftest))
