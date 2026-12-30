#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Постоянная служба: собирает и оценивает посты по расписанию, шлёт подборку в заданное время
и слушает кнопки бота. Один процесс, два потока; между работой спит."""
import os
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import collector, config, db, dialogs, digest, feedback, scorer, sources
from .bot import Bot

PRUNE_INTERVAL_S = 24 * 60 * 60


def maybe_prune(st, conn, log=print, now=None):
    """Запускает очистку не чаще одного раза в сутки и хранит отметку в meta.

    Отметка ставится и при нулевом результате: на небольшой VM это не даёт делать
    одинаковый full scan таблицы постов в каждом обороте службы.
    """
    timestamp = int(time.time()) if now is None else int(now)
    raw = db.get_meta(conn, "last_prune_at", 0)
    try:
        last_prune_at = int(raw)
    except (TypeError, ValueError):
        last_prune_at = 0
    if last_prune_at and timestamp - last_prune_at < PRUNE_INTERVAL_S:
        return 0
    removed = db.prune_old_posts(conn, keep_days=getattr(st, "keep_days", 60), now=timestamp)
    db.set_meta(conn, "last_prune_at", timestamp)
    if removed:
        log(f"автоочистка: удалено старых постов {removed}")
    return removed


def current_slot(now, times):
    """Последнее уже наступившее время выпуска (сегодня или вчера) или None."""
    best = None
    for back in (0, 1):
        day = (now - timedelta(days=back)).date()
        for t in times:
            hh, mm = map(int, t.split(":"))
            at = datetime(day.year, day.month, day.day, hh, mm, tzinfo=now.tzinfo)
            if at <= now and (best is None or at > best):
                best = at
    return best


def poll_loop(st, bot, stop, log):
    """Поток бота: ждёт нажатия и сообщения. Своё соединение с базой — у своего потока."""
    conn = db.connect(st.db_path)
    try:
        while not stop.is_set():
            try:
                bot.poll(lambda update: feedback.on_update(st, conn, bot, update))
            except Exception as e:                 # включая bot.BotError: обрыв сети не должен ронять службу
                log(f"опрос бота: {type(e).__name__}: {e}")
                stop.wait(10)
    finally:
        conn.close()


def slot_timestamp(slot):
    """UTC timestamp слота (int) для meta.last_digest_slot; None, если слота нет."""
    return int(slot.timestamp()) if slot is not None else None


def parse_last_slot(value, zone):
    """last_digest_slot → UTC timestamp (int). Понимает новый int и старый формат «YYYY-MM-DD HH:MM»
    (местное время зоны zone, как и записывалось раньше)."""
    if value is None or value == "" or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s.lstrip("-").isdigit():
            return int(s)
        try:
            dt = datetime.strptime(s, "%Y-%m-%d %H:%M")
        except ValueError:
            return 0
        return int(dt.replace(tzinfo=ZoneInfo(zone)).timestamp())
    return 0


def note_error(st, error):
    """Полный след ошибки — в файл на VM (в журнале службы только краткая строка)."""
    import traceback
    config.append_error_log(
        st.root / "data" / "service_error.log",
        f"{datetime.now():%Y-%m-%d %H:%M:%S} {type(error).__name__}: {error}\n{traceback.format_exc()}\n")


def run(st, log=print, stop=None):
    """Главный цикл. Останавливается по stop (threading.Event) или Ctrl+C."""
    stop = stop or threading.Event()
    conn = db.connect(st.db_path)
    bot = Bot(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
    poller = threading.Thread(target=poll_loop, args=(st, bot, stop, log), daemon=True)
    poller.start()
    next_collect, last_slot = 0.0, 0
    zone = tz = None
    log(f"служба запущена: сбор каждые {st.collect_interval_min} мин, подборка по расписанию")
    while not stop.is_set():
        pause = 20
        try:
            maybe_prune(st, conn, log=log)
            schedule = dialogs.effective_digest(st, conn)
            if tz is None or zone != schedule["timezone"]:      # расписание можно поменять на странице выбора
                zone = schedule["timezone"]
                tz = ZoneInfo(zone)
                last_slot = parse_last_slot(db.get_meta(conn, "last_digest_slot", ""), zone)
            now = datetime.now(tz)
            if time.time() >= next_collect:
                started = time.time()
                sources.sync_sources(st, conn, log=log)
                result = collector.run_collect(st, log=log)
                src_result = sources.collect_all_sources(st, conn, log=log)
                done, pending = scorer.score_pending(st, conn, db.now() - st.score_hours * 3600, log=log)
                # Сборщик и оценщик пишут только о проблемах, поэтому итог оборота — здесь: по журналу видно, что служба жива
                dropped = sum(v for k, v in result.items() if k not in ("new", "errors", "flood_waits"))
                log(f"оборот за {time.time() - started:.0f} с: новых {result.get('new', 0) + src_result.get('new', 0)}, "
                    f"отброшено предфильтром {dropped}, проблемных каналов {result.get('errors', 0) + result.get('flood_waits', 0)}; "
                    f"оценено {done} из {pending}")
                next_collect = time.time() + st.collect_interval_min * 60
            slot = current_slot(now, schedule["times"])
            key = slot_timestamp(slot)              # UTC timestamp: смена часового пояса не сдвигает отметку
            if key is not None and key > last_slot:
                digest.send(st, conn, bot, zone, now=now, log=log)
                last_slot = key
                db.set_meta(conn, "last_digest_slot", key)
        except Exception as e:
            note_error(st, e)
            log(f"ошибка в цикле: {type(e).__name__}: {e} — подробности в data/service_error.log")
            pause = 60                            # не повторять вплотную: возможно, Telegram или LLM недоступны
            if time.time() >= next_collect:
                next_collect = time.time() + 60
        stop.wait(pause)
    log("служба остановлена")
    conn.close()
