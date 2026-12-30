#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Запуск: python -m curator <команда> [--config путь]"""
import argparse
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from . import config, db  # noqa: E402  (после reconfigure, чтобы ошибки настройки печатались нормально)


def cmd_init_db(st, args):
    conn = db.connect(st.db_path)
    for ch in st.channels:
        if ch.id.lstrip("-").isdigit():      # @username превращается в id только после входа в Telegram
            db.upsert_channel(conn, int(ch.id), mode=ch.mode)
    if db.current_profile(conn) is None:
        p = st.profile
        v = db.add_profile(conn, p["interest"], p["include_kw"], p["exclude_kw"], p["threshold"],
                           note="стартовый профиль из config.toml", origin="initial")
        print(f"База создана: {st.db_path}\nПрофиль интересов №{v} записан из config.toml")
    else:
        print(f"База на месте: {st.db_path}\nПрофиль уже есть — config.toml его не перезаписывает")
    conn.close()
    return 0


def cmd_check(st, args):
    missing = config.missing_secrets(st)
    print(f"Каналов в config.toml: {len(st.channels)}")
    for p in st.providers:
        print(f"Провайдер {p.name}: {p.model} (ключ в {p.api_key_env})")
    if not st.providers:
        print("Провайдеры LLM не настроены — оценка работать не будет")
    if missing:
        print("Не хватает секретов — добавь в .env: " + ", ".join(missing))
    else:
        print("Секреты на месте")
    return 1 if missing else 0


def cmd_stats(st, args):
    conn = db.connect(st.db_path)
    for k, v in db.stats(conn).items():
        print(f"{k}: {v}")
    conn.close()
    return 0


def cmd_login(st, args):
    """Диалог входа по stdin/stdout — его вызывает мастер с ПК. Вручную запускать не нужно."""
    from . import telegram_login
    if args.check:
        print(telegram_login.check_environment(st))
        return 0
    if not args.pipe:
        print("Вручную этот режим не нужен: на своём ПК запусти  python -m curator wizard")
        return 0
    telegram_login.run_pipe(st, args.selftest)
    return 0


def cmd_wizard(st, args):
    """Веб-мастер на этом ПК: сам ходит по ssh на VM и ведёт человека по шагам."""
    from . import wizard
    absent = [n for n in ("vm_host", "vm_key", "vm_dir") if not getattr(st, n)]
    if absent:
        print(f"В config.toml не заполнен раздел [vm]: " + ", ".join(absent), file=sys.stderr)
        return 2
    wizard.serve(wizard.Wizard(st, selftest=args.selftest), port=args.port, open_browser=not args.no_browser)
    return 0


def cmd_collect(st, args):
    """Один проход сборщика: подключиться, прочитать новое, отключиться.

    --only-sources прогоняет только не-Telegram источники (без требования Telegram-сессии).
    """
    import time
    from . import collector, sources
    started, notes = time.time(), []
    if args.only_sources:
        conn = db.connect(st.db_path)
        try:
            sources.sync_sources(st, conn, log=notes.append)
            result = sources.collect_all_sources(st, conn, log=notes.append)
        finally:
            conn.close()
    else:
        result = collector.run_collect(st, log=notes.append)
    print("\n".join(notes))
    print(f"Проход за {time.time() - started:.0f} с: " + (", ".join(f"{k}={v}" for k, v in sorted(result.items())) or "ничего нового"))
    return 0


def cmd_score(st, args):
    """Оценить накопившиеся посты. --dry-run показывает результат на экране и ничего не сохраняет."""
    import time
    from . import scorer
    conn = db.connect(st.db_path)
    profile = db.current_profile(conn)
    if profile is None:
        raise config.ConfigError("нет профиля интересов — заполни его на странице выбора каналов")
    rows = db.unscored(conn, profile["version"], db.now() - st.score_hours * 3600)
    if args.limit:
        rows = rows[:args.limit]
    if not rows:
        print("Оценивать нечего: всё свежее уже оценено")
        return 0
    if args.dry_run:
        items, info, notes = scorer.ask(st, scorer.messages_for(st, conn, rows, profile), {r["id"] for r in rows})
        for note in notes:
            print("  ", note)
        texts = {r["id"]: r for r in rows}
        for pid, (score, topic, summary) in sorted(items.items(), key=lambda kv: -kv[1][0]):
            print(f"{score:2d} | {topic} | {summary}")
            print(f"      ← {scorer.clip(texts[pid]['text'], 120)}")
        print(f"модель: {info.get('provider')}/{info.get('model')} | токены: {info.get('usage')} | оценено {len(items)} из {len(rows)}")
        return 0
    started, notes = time.time(), []
    done, pending = scorer.score_pending(st, conn, db.now() - st.score_hours * 3600, log=notes.append)
    print("\n".join(notes))
    print(f"Оценено {done} из {pending} постов за {time.time() - started:.0f} с")
    return 0


def cmd_digest(st, args):
    """Прислать пробный выпуск сейчас: тихо (без звука) и не больше двух постов."""
    import os
    from . import dialogs, digest
    from .bot import Bot
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise config.ConfigError("нет TELEGRAM_BOT_TOKEN в .env — сначала войди мастером")
    conn = db.connect(st.db_path)
    zone = dialogs.effective_digest(st, conn)["timezone"]
    digest_id, main, borderline = digest.send(st, conn, Bot(token), zone, test=True, log=print)
    print(f"Пробный выпуск №{digest_id} отправлен: постов {main}, спорных {borderline}")
    return 0


def cmd_run(st, args):
    """Постоянная служба: сбор, оценка, подборка по расписанию, кнопки бота."""
    from . import service
    service.run(st, log=lambda line: print(line, flush=True))
    return 0


def cmd_dialogs(st, args):
    """Протокол страницы выбора каналов — её вызывает pick с этого ПК."""
    if not args.pipe:
        print("Этот режим вызывает страница выбора:  python -m curator pick")
        return 0
    from . import dialogs
    dialogs.run_pipe(st, args.selftest)
    return 0


def cmd_pick(st, args):
    """Страница выбора каналов на этом ПК: список и выбор ходят на VM по ssh."""
    from . import picker
    absent = [n for n in ("vm_host", "vm_key", "vm_dir") if not getattr(st, n)]
    if absent:
        print(f"В config.toml не заполнен раздел [vm]: " + ", ".join(absent), file=sys.stderr)
        return 2
    picker.serve(picker.Picker(st, selftest=args.selftest), port=args.port, open_browser=not args.no_browser)
    return 0


COMMANDS = {"init-db": cmd_init_db, "check": cmd_check, "stats": cmd_stats, "login": cmd_login, "wizard": cmd_wizard,
            "collect": cmd_collect, "score": cmd_score, "digest": cmd_digest, "run": cmd_run,
            "dialogs": cmd_dialogs, "pick": cmd_pick}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="curator", description="Личная подборка из Telegram-каналов")
    ap.add_argument("--config", help="путь к config.toml (по умолчанию — папка проекта)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db", help="создать базу и записать стартовый профиль интересов")
    sub.add_parser("check", help="проверить настройки; называет недостающие секреты (только имена)")
    sub.add_parser("stats", help="счётчики по базе")
    p = sub.add_parser("login", help="диалог входа в Telegram по stdin/stdout (его вызывает мастер)")
    p.add_argument("--pipe", action="store_true")
    p.add_argument("--selftest", action="store_true")
    p.add_argument("--check", action="store_true", help="проверить готовность к входу, не соединяясь с Telegram")
    p = sub.add_parser("wizard", help="мастер первого входа: веб-страница на этом ПК")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--selftest", action="store_true")
    p = sub.add_parser("collect", help="один проход: прочитать новые посты из выбранных каналов")
    p.add_argument("--only-sources", action="store_true",
                   help="только не-Telegram источники (RSS/Atom и т.п.), без Telegram-сессии")
    p = sub.add_parser("score", help="оценить накопившиеся посты нейросетью (--dry-run — только показать)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--limit", type=int, default=0, help="не больше столько постов")
    sub.add_parser("digest", help="прислать пробный выпуск (тихий, до двух постов)")
    sub.add_parser("run", help="постоянная служба: работает, пока её не остановят")
    p = sub.add_parser("dialogs", help="протокол страницы выбора каналов (её вызывает pick)")
    p.add_argument("--pipe", action="store_true")
    p.add_argument("--selftest", action="store_true")
    p = sub.add_parser("pick", help="страница выбора каналов на этом ПК")
    p.add_argument("--port", type=int, default=8767)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    try:
        return COMMANDS[args.cmd](config.load(args.config), args)
    except config.ConfigError as e:
        print(f"Ошибка настроек: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
