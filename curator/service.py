#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Постоянная служба: собирает и оценивает посты по расписанию, шлёт подборку в заданное время
и слушает кнопки бота. Один процесс, два потока; между работой спит."""
import os
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import collector, db, dialogs, digest, feedback, scorer
from .bot import Bot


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


def note_error(st, error):
    """Полный след ошибки — в файл на VM (в журнале службы только краткая строка)."""
    import traceback
    (st.root / "data").mkdir(parents=True, exist_ok=True)
    with open(st.root / "data" / "service_error.log", "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {type(error).__name__}: {error}\n{traceback.format_exc()}\n")


def run(st, log=print, stop=None):
    """Главный цикл. Останавливается по stop (threading.Event) или Ctrl+C."""
    stop = stop or threading.Event()
    conn = db.connect(st.db_path)
    bot = Bot(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
    poller = threading.Thread(target=poll_loop, args=(st, bot, stop, log), daemon=True)
    poller.start()
    next_collect, last_slot = 0.0, db.get_meta(conn, "last_digest_slot", "")
    zone = tz = None
    log(f"служба запущена: сбор каждые {st.collect_interval_min} мин, подборка по расписанию")
    while not stop.is_set():
        pause = 20
        try:
            schedule = dialogs.effective_digest(st, conn)
            if tz is None or zone != schedule["timezone"]:      # расписание можно поменять на странице выбора
                zone = schedule["timezone"]
                tz = ZoneInfo(zone)
            now = datetime.now(tz)
            if time.time() >= next_collect:
                started = time.time()
                result = collector.run_collect(st, log=log)
                done, pending = scorer.score_pending(st, conn, db.now() - st.score_hours * 3600, log=log)
                # Сборщик и оценщик пишут только о проблемах, поэтому итог оборота — здесь: по журналу видно, что служба жива
                dropped = sum(v for k, v in result.items() if k not in ("new", "errors", "flood_waits"))
                log(f"оборот за {time.time() - started:.0f} с: новых {result.get('new', 0)}, отброшено предфильтром {dropped}, "
                    f"проблемных каналов {result.get('errors', 0) + result.get('flood_waits', 0)}; оценено {done} из {pending}")
                next_collect = time.time() + st.collect_interval_min * 60
            slot = current_slot(now, schedule["times"])
            key = slot.strftime("%Y-%m-%d %H:%M") if slot else ""
            if key and key > last_slot:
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
