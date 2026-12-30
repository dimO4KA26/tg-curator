#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Список каналов и универсальных источников для страницы выбора и сохранение выбора.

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
SOURCE_FIELDS = ("id", "kind", "title", "url", "category", "mode")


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


def _category(value):
    return str(value or db.DEFAULT_CATEGORY).strip() or db.DEFAULT_CATEGORY


def source_listing(conn):
    """Не-Telegram источники в формате, удобном для JSON страницы pick."""
    rows = conn.execute(
        "SELECT id, kind, title, url, category, mode FROM sources "
        "WHERE kind != 'telegram' ORDER BY title COLLATE NOCASE, id").fetchall()
    return [{key: row[key] for key in SOURCE_FIELDS} for row in rows]


def _set_channel_category(conn, channel_id, category):
    row = conn.execute("SELECT id FROM sources WHERE kind='telegram' AND external_id=?",
                       (str(channel_id),)).fetchone()
    if row is None:
        return False
    db.set_source_category(conn, row["id"], _category(category))
    return True


def apply_channel_categories(conn, values):
    """Сохраняет category для каналов, не меняя их выбор и режимы.

    Принимает список ``{'id': …, 'category': …}`` или mapping ``id → category``.
    Это отдельное поле нужно для обратной совместимости старого ``items``: категории
    можно редактировать и у снятых с выбора каналов.
    """
    if isinstance(values, dict):
        if "id" in values:
            values = [values]
        else:
            values = [{"id": key, "category": value} for key, value in values.items()]
    count = 0
    for item in values or []:
        if not isinstance(item, dict):
            continue
        try:
            channel_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if _set_channel_category(conn, channel_id, item.get("category")):
            count += 1
    return count


def apply_source_selection(conn, items):
    """Обновляет category/mode существующих не-Telegram источников.

    Неизвестные id игнорируются (страница могла устареть), а некорректный mode
    отклоняется до любой записи. Cursor и config_json источника не затрагиваются.
    """
    if isinstance(items, dict):
        if "id" in items:
            items = [items]
        else:
            normalized = []
            for key, value in items.items():
                if isinstance(value, dict):
                    normalized.append({"id": key, **value})
                else:
                    normalized.append({"id": key, "category": value})
            items = normalized
    prepared = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            source_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            continue
        row = conn.execute("SELECT id, kind FROM sources WHERE id=?", (source_id,)).fetchone()
        if row is None or row["kind"] == "telegram":
            continue
        mode = item.get("mode")
        if mode in (None, ""):
            mode = None
        elif mode not in db.MODES:
            raise ValueError(f"mode должен быть одним из {db.MODES}, а не {mode!r}")
        category = _category(item["category"]) if "category" in item else None
        prepared.append((row["id"], mode, category))
    for source_id, mode, category in prepared:
        if mode is not None:
            db.set_source_mode(conn, source_id, mode)
        if category is not None:
            db.set_source_category(conn, source_id, category)
    return len(prepared)


def apply_selection(conn, items):
    """Выбранные каналы получают свой mode; тех, кого раньше читали, а теперь сняли, заглушаем,
    чтобы накопленные посты не пропали. Возвращает число выбранных."""
    chosen = {}
    categories = {}
    for it in items:
        try:
            cid = int(it["id"])
        except (KeyError, TypeError, ValueError):
            continue                                  # запись без нормального id просто игнорируется
        mode = it.get("mode")
        if mode not in ("core", "peripheral", "muted"):
            continue
        if "category" in it:
            categories[cid] = _category(it.get("category"))
        if mode in ("core", "peripheral"):
            chosen[cid] = it
    for row in db.channels(conn):
        if row["id"] not in chosen and row["mode"] != "muted":
            db.set_mode(conn, row["id"], "muted")
    for cid, it in chosen.items():
        db.upsert_channel(conn, cid, title=(it.get("title") or "").strip() or str(cid),
                          username=(it.get("username") or "").strip(), mode=it["mode"])
    for cid, category in categories.items():
        _set_channel_category(conn, cid, category)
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
    """Применяет то, что передано: выбор каналов, источников, профиль и расписание.

    Старый запрос с только ``items``/``interest``/``digest`` работает как
    прежде: новые поля ``sources`` и ``channel_categories`` необязательны.
    """
    result = {}
    apply_channels = req.get("apply_channels", True)
    if "apply_channels" not in req and "items" in req and not req.get("items"):
        # Пустой старый items по-прежнему глушит каналы, а новый source-only
        # запрос не должен случайно менять Telegram-выбор.
        if any(req.get(key) is not None for key in
               ("sources", "source_items", "channel_categories", "categories")):
            apply_channels = False
    if "items" in req:
        result["channels"] = apply_selection(conn, req["items"]) if apply_channels else 0
    channel_categories = req.get("channel_categories")
    if channel_categories is None and isinstance(req.get("categories"), dict):
        channel_categories = req["categories"]
    if channel_categories is not None:
        apply_channel_categories(conn, channel_categories)
    source_items = req.get("sources", req.get("source_items"))
    if source_items is not None:
        result["sources"] = apply_source_selection(conn, source_items)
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
        categories = {}
        for row in conn.execute("SELECT external_id, category FROM sources WHERE kind='telegram'").fetchall():
            try:
                categories[int(row["external_id"])] = row["category"]
            except (TypeError, ValueError):
                pass
        for it in items:
            it["mode"] = chosen.get(it["id"])
            it["category"] = categories.get(it["id"], db.DEFAULT_CATEGORY)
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
                emit("channels", items=items, profile=db.current_profile(conn), digest=effective_digest(st, conn),
                     sources=source_listing(conn), categories=db.categories(conn))
            elif action == "save":
                if selftest:
                    saved = {"channels": len(req.get("items", [])), "profile_version": 9,
                             "digest": req.get("digest"), "selftest": True}
                    if "sources" in req:
                        saved["sources"] = len(req["sources"])
                    emit("saved", **saved)
                else:
                    emit("saved", **save(conn, req))
            elif action == "stats":
                emit("stats", **db.stats(conn))
            else:
                emit("error", message="неизвестное действие")
        except (ValueError, config.ConfigError) as e:
            emit("error", message=str(e))
        except Exception as e:
            config.append_error_log(st.root / "data" / "dialogs_error.log",
                                    "".join(traceback.format_exception(type(e), e, e.__traceback__)))
            emit("error", message=f"Внутренняя ошибка ({type(e).__name__}). Подробности — в data/dialogs_error.log на VM")
    conn.close()


def run_pipe(st, selftest=False):
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(pipe_loop(st, selftest))
