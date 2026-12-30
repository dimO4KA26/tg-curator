#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Адаптер DEV Community (kind="devto"): статьи по тегу или поиск, стандартной библиотекой.

По ``config_json`` источника — ``tag`` (приоритет) или ``query``:

- ``tag``   → https://dev.to/api/articles?tag=<tag>&top=<days>&per_page=<limit>
- ``query`` → https://dev.to/api/articles/search?q=<query>&top=<days>&per_page=<limit>

``days`` — «топ за N дней» (1–7, по умолчанию 7), ``limit`` — потолок статей за проход
(по умолчанию 20, жёсткий потолок 30). Один запрос за проход — последовательность
соблюдена. Текст записи: заголовок + описание + число реакций/комментариев, если API
их отдал. Дата — только честная из ``published_at`` (или ``published_timestamp``):
без валидной даты запись пропускается, а не датируется текущим временем.
"""
import urllib.parse
from collections import Counter

from ..http_safe import DEFAULT_USER_AGENT as _HTTP_DEFAULT_USER_AGENT
from ._util import (MAX_TEXT, cfg_int, fetch_json, guarded, iso_date, load_config,
                    save_entries)
from .rss import _clean_html

__all__ = ["collect_devto", "USER_AGENT", "DEFAULT_USER_AGENT"]

API_URL = "https://dev.to/api/articles"
# Явно шлём браузерно-совместимый UA из http_safe: без него dev.to отдавал 403
# на дефолтный Python-urllib. Единый источник с http_safe — расходиться нечему.
USER_AGENT = _HTTP_DEFAULT_USER_AGENT
DEFAULT_USER_AGENT = _HTTP_DEFAULT_USER_AGENT
DEFAULT_LIMIT = 20
MAX_ITEMS = 30              # жёсткий потолок статей за проход: VM слабая
DEFAULT_DAYS = 7
TITLE_CHARS = 200
DESC_CHARS = 1000


def _entries(cfg):
    """Один запрос к API → (записи, пропущенные по причинам)."""
    tag = str(cfg.get("tag", "")).strip()
    query = str(cfg.get("query", "")).strip()
    limit = cfg_int(cfg, "limit", DEFAULT_LIMIT, 1, MAX_ITEMS)
    days = cfg_int(cfg, "days", DEFAULT_DAYS, 1, 7)
    if tag:
        params = urllib.parse.urlencode({"tag": tag, "top": days, "per_page": limit})
        url = f"{API_URL}?{params}"
    elif query:
        params = urllib.parse.urlencode({"q": query, "top": days, "per_page": limit})
        url = f"{API_URL}/search?{params}"
    else:
        raise ValueError("devto: нужен tag или query в config_json")
    data = fetch_json(url, headers={"User-Agent": USER_AGENT})
    if not isinstance(data, list):
        raise ValueError("devto: ожидался список статей")
    dropped, entries = Counter(), []
    for article in data:
        if not isinstance(article, dict):
            dropped["skip"] += 1
            continue
        date = iso_date(article.get("published_at") or article.get("published_timestamp"))
        if date is None:
            dropped["no_date"] += 1
            continue
        entry = _parse_article(article, date)
        if entry is None:
            dropped["skip"] += 1
            continue
        entries.append(entry)
    return entries, dropped


def _parse_article(article, date):
    """dict dev.to → запись или None (нет id/заголовка/ссылки)."""
    external = str(article.get("id") or "").strip()
    title = _clean_html(str(article.get("title") or ""), TITLE_CHARS)
    link = str(article.get("url") or "").strip()
    if not external or not title or not link:
        return None
    parts = [title]
    desc = _clean_html(str(article.get("description") or ""), DESC_CHARS)
    if desc and desc.lower() != title.lower():
        parts.append(desc)
    stats = []
    for key, label in (("positive_reactions_count", "реакции"), ("comments_count", "комментарии")):
        value = article.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            stats.append(f"{label}: {value}")
    if stats:
        parts.append(" · ".join(stats))
    return {"external_id": external, "date": date,
            "text": "\n\n".join(parts)[:MAX_TEXT], "link": link}


@guarded
def collect_devto(st, conn, source, exclude=None, log=print):
    """Адаптер для реестра ADAPTERS: один проход по источнику dev.to."""
    cfg = load_config(source)
    entries, skipped = _entries(cfg)
    return save_entries(st, conn, source, entries, exclude=exclude, log=log, skipped=skipped)
