#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Реестр адаптеров универсальных (не-Telegram) источников.

``ADAPTERS`` сопоставляет kind источника с функцией-адаптером. Адаптер получает
(st, conn, source, exclude, log) и возвращает словарь счётчиков; ошибка одного
источника логируется и не роняет проход по остальным.
"""
from .. import config, db
from .devto import collect_devto
from .github import collect_github
from .hn import collect_hn
from .reddit import collect_reddit
from .rss import collect_rss
from .tavily import collect_tavily

__all__ = ["ADAPTERS", "sync_sources", "collect_all_sources"]


def collect_x(st, conn, source, exclude=None, log=print):
    """Алиас X/Twitter: тонкая обёртка над RSS-адаптером (Nitter/RSSHub URL).

    В БД источник хранится с kind="x" и своей категорией, а читается как обычный RSS.
    """
    return collect_rss(st, conn, source, exclude=exclude, log=log)


# kind источника → адаптер-коллектор.
ADAPTERS = {"rss": collect_rss, "hn": collect_hn, "devto": collect_devto, "github": collect_github,
            "tavily": collect_tavily, "reddit": collect_reddit, "x": collect_x}


def sync_sources(st, conn, log=print):
    """Синхронизирует [sources] из config.toml в БД: добавляет новые, не перетирает cursor.

    Уже существующие источники не трогаются (особенно cursor с ETag/If-Modified-Since),
    поэтому повторный запуск безопасен и не требует Telegram-сессии. Внешний id — url,
    а для источников без url (hn/devto/github живут на config_json) — title.
    """
    added = 0
    for src in getattr(st, "sources", ()):
        external = src.url or src.title
        existing = conn.execute("SELECT id FROM sources WHERE kind=? AND external_id=?",
                               (src.kind, external)).fetchone()
        if existing is not None:
            continue
        conn.execute(
            "INSERT INTO sources (kind, external_id, title, url, category, mode, cursor, config_json, added_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (src.kind, external, src.title or external, src.url, src.category, src.mode, "",
             getattr(src, "config_json", "{}") or "{}", db.now()))
        added += 1
    if added:
        log(f"источников из config.toml добавлено: {added}")
    conn.commit()
    return added


def collect_all_sources(st, conn, exclude=None, log=print):
    """Проходит по всем не-Telegram источникам с адаптером; ошибка одного не ломает проход."""
    from collections import Counter
    total = Counter()
    for row in _active_sources(conn):
        kind = row["kind"]
        adapter = ADAPTERS.get(kind)
        if adapter is None:
            continue
        source_id = row["id"]
        try:
            result = adapter(st, conn, row, exclude=exclude, log=log) or {}
            total.update(result)
        except Exception as e:                     # один плохой источник — не ронять остальных
            total["errors"] += 1
            config.append_error_log(
                st.root / "data" / "sources_error.log",
                f"источник {source_id} ({row['title']}): {type(e).__name__}: {e}\n")
            log(f"источник {row['title']}: ошибка {type(e).__name__}, подробности в data/sources_error.log")
    return dict(total)


def _active_sources(conn):
    """Незаглушённые не-Telegram источники, у которых есть адаптер в реестре."""
    rows = conn.execute("SELECT * FROM sources WHERE mode != 'muted' ORDER BY id").fetchall()
    return [r for r in rows if r["kind"] in ADAPTERS]
