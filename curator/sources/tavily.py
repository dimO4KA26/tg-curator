#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Адаптер Tavily News (kind="tavily"): поиск новостей через бесплатный тариф API.

Ключ ``TAVILY_API_KEY`` читается только из .env и уходит только в заголовок
Authorization; в тексты ошибок он не попадает никогда (``redact`` в post_json).
Без ключа источник тихо пропускается без записи ошибки в health.

Бесплатный лимит — 1000 запросов/мес, поэтому по умолчанию не чаще раза в 6 часов:
``min_interval_min`` в config_json (по умолчанию 360). Unix-время последнего
успешного запроса хранится в ``sources.cursor`` как строка числа.

Запрос: POST https://api.tavily.com/search с телом query, topic (по умолчанию
"news"), days (1–7, по умолчанию 1), max_results (до 10) и опционально
include_domains (например ["x.com"] для громких тредов X). Из ответа берутся
``results``: external_id — нормализованная ссылка, text — заголовок + content
(до 4000 символов), дата — только честная из published_date: без валидной даты
запись пропускается, а не датируется текущим временем.
"""
import os
from collections import Counter

from .. import db
from ._util import MAX_TEXT, cfg_int, guarded, iso_date, load_config, save_entries
from ..http_safe import post_json
from ..urlnorm import normalize_url
from .rss import _clean_html

__all__ = ["collect_tavily"]

API_URL = "https://api.tavily.com/search"
DEFAULT_MIN_INTERVAL_MIN = 360
DEFAULT_DAYS = 1
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS = 10
TITLE_CHARS = 200
CONTENT_CHARS = 2000


def _api_key():
    return os.environ.get("TAVILY_API_KEY", "").strip()


def _last_run(cursor):
    """sources.cursor → unix-время последнего успешного запроса (0, если ещё не было)."""
    try:
        return int(str(cursor or "").strip())
    except (TypeError, ValueError):
        return 0


def _domains(cfg):
    """include_domains из config: список непустых строк или None."""
    raw = cfg.get("include_domains")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return None
    domains = [str(d).strip() for d in raw if str(d).strip()]
    return domains or None


def _entries(cfg, api_key):
    """Один POST к Tavily → (записи, пропущенные по причинам)."""
    query = str(cfg.get("query", "")).strip()
    if not query:
        raise ValueError("tavily: нужен query в config_json")
    topic = str(cfg.get("topic", "") or "").strip() or "news"
    days = cfg_int(cfg, "days", DEFAULT_DAYS, 1, 7)
    max_results = cfg_int(cfg, "max_results", DEFAULT_MAX_RESULTS, 1, MAX_RESULTS)
    payload = {"query": query, "topic": topic, "days": days, "max_results": max_results}
    domains = _domains(cfg)
    if domains:
        payload["include_domains"] = domains
    data = post_json(API_URL, payload,
                     headers={"Authorization": f"Bearer {api_key}"},
                     redact=[api_key])
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise ValueError("tavily: ожидался объект с results")
    dropped, entries = Counter(), []
    for item in results:
        if not isinstance(item, dict):
            dropped["skip"] += 1
            continue
        link = str(item.get("url") or "").strip()
        if not link:
            dropped["skip"] += 1
            continue
        date = iso_date(item.get("published_date"))
        if date is None:
            dropped["no_date"] += 1
            continue
        title = _clean_html(str(item.get("title") or ""), TITLE_CHARS)
        content = _clean_html(str(item.get("content") or ""), CONTENT_CHARS)
        parts = [p for p in (title, content) if p]
        text = "\n\n".join(parts)[:MAX_TEXT]
        if not text:
            dropped["skip"] += 1
            continue
        canonical = normalize_url(link)
        entries.append({"external_id": canonical or link, "date": date,
                        "text": text, "link": link})
    return entries, dropped


@guarded
def collect_tavily(st, conn, source, exclude=None, log=print):
    """Адаптер для реестра ADAPTERS: один проход по источнику Tavily."""
    api_key = _api_key()
    if not api_key:
        log(f"источник {source['title']}: нет TAVILY_API_KEY — пропускаем без ошибки")
        return {}
    cfg = load_config(source)
    min_interval = cfg_int(cfg, "min_interval_min", DEFAULT_MIN_INTERVAL_MIN, 0)
    last = _last_run(source["cursor"])
    now = db.now()
    if last and min_interval and now - last < min_interval * 60:
        log(f"источник {source['title']}: последний запрос {now - last} с назад "
            f"(min_interval_min={min_interval}) — пропускаем")
        return {}
    entries, skipped = _entries(cfg, api_key)
    db.set_source_cursor(conn, source["id"], str(now))
    return save_entries(st, conn, source, entries, exclude=exclude, log=log, skipped=skipped)
