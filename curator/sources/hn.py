#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Адаптер Hacker News (kind="hn"): топ дня и поиск по Algolia, без сторонних библиотек.

Режим берётся из ``config_json`` источника — ключ ``mode_hn`` или сам факт наличия
``query``:

- ``top`` — https://hacker-news.firebaseio.com/v0/topstories.json, затем
  /v0/item/<id>.json по каждому из первых ``limit`` id (по умолчанию 25, жёсткий
  потолок 50). Фильтр ``min_score`` (по умолчанию 50); deleted/dead и записи без
  заголовка пропускаются.
- ``search`` — https://hn.algolia.com/api/v1/search_by_date по ``query`` за окно
  ``lookback_hours`` (по умолчанию 24, потолок 30 суток) с фильтром ``min_score``
  (здесь по умолчанию 0: поиск сам сужает выборку).

Запросы строго последовательные, по одному: сначала список id, затем элемент — так
требует VM с 1 ГБ RAM. ``include_comments`` (по умолчанию False — каждый комментарий
это ещё один запрос) дописывает до двух верхних комментариев в конец текста; сбой
одного комментария проход не роняет.

Ссылка записи — ``url`` статьи, а для Ask HN и прочих без url — страница на
news.ycombinator.com. Дата — только честная из unix ``time`` / ``created_at_i``:
без даты запись пропускается, а не датируется текущим временем.
"""
import urllib.parse
from collections import Counter

from .. import db
from ..http_safe import FetchError
from ._util import (MAX_TEXT, cfg_int, fetch_json, guarded, int_or, load_config,
                    save_entries)
from .rss import _clean_html

__all__ = ["collect_hn"]

FIREBASE = "https://hacker-news.firebaseio.com/v0"
ALGOLIA = "https://hn.algolia.com/api/v1/search_by_date"

DEFAULT_LIMIT = 25
MAX_ITEMS = 50              # жёсткий потолок записей за проход: VM слабая
DEFAULT_MIN_SCORE = 50
DEFAULT_LOOKBACK_H = 24
MAX_LOOKBACK_H = 24 * 30
COMMENT_LIMIT = 2           # верхних комментариев на запись
COMMENT_CHARS = 300         # «короткий» комментарий


def _mode(cfg):
    """Режим: mode_hn, а без него — search при наличии query, иначе top."""
    mode = str(cfg.get("mode_hn", "")).strip().lower()
    if mode in ("top", "search"):
        return mode
    return "search" if str(cfg.get("query", "")).strip() else "top"


def _item_page(item_id):
    """Страница записи на HN — куда вести Ask HN и прочее без собственного url."""
    return f"https://news.ycombinator.com/item?id={item_id}"


def _parse_story(item):
    """dict Firebase → (entry, None) или (None, причина пропуска)."""
    if not isinstance(item, dict) or item.get("deleted") or item.get("dead"):
        return None, "skip"
    title = _clean_html(str(item.get("title") or ""), 200)
    item_id = str(item.get("id") or "").strip()
    if not title or not item_id:
        return None, "skip"
    if item.get("time") is None:
        return None, "no_date"
    date = int_or(item.get("time"), -1)
    if date < 0:
        return None, "no_date"
    text = title
    body = _clean_html(str(item.get("text") or ""), 1000)
    if body:
        text = f"{title}\n\n{body}"
    url = str(item.get("url") or "").strip()
    return {"external_id": item_id, "date": date, "text": text[:MAX_TEXT],
            "link": url or _item_page(item_id), "score": int_or(item.get("score"))}, None


def _with_comments(item, entry):
    """Дописывает до COMMENT_LIMIT верхних комментариев. Комментарий — необязательное
    украшение: его сбой (сеть, 404, битый JSON) проход не роняет."""
    parts = [entry["text"]]
    for kid in (item.get("kids") or [])[:COMMENT_LIMIT]:
        try:
            comment = fetch_json(f"{FIREBASE}/item/{int(kid)}.json")
        except (FetchError, ValueError, TypeError):
            continue
        if not isinstance(comment, dict) or comment.get("deleted") or comment.get("dead"):
            continue
        text = _clean_html(str(comment.get("text") or ""), COMMENT_CHARS)
        if not text:
            continue
        author = _clean_html(str(comment.get("by") or ""), 60)
        parts.append(f"💬 {author}: {text}" if author else f"💬 {text}")
    entry["text"] = "\n\n".join(part for part in parts if part)[:MAX_TEXT]
    return entry


def _top_entries(cfg):
    """Записи топа: один список id, затем по элементу — последовательно."""
    limit = cfg_int(cfg, "limit", DEFAULT_LIMIT, 1, MAX_ITEMS)
    min_score = cfg_int(cfg, "min_score", DEFAULT_MIN_SCORE, 0)
    include_comments = bool(cfg.get("include_comments"))
    ids = fetch_json(f"{FIREBASE}/topstories.json")
    if not isinstance(ids, list):
        raise ValueError("topstories.json: ожидался список id")
    dropped, entries = Counter(), []
    for raw_id in ids[:limit]:
        item_id = int_or(raw_id, 0)
        if item_id <= 0:
            dropped["skip"] += 1
            continue
        item = fetch_json(f"{FIREBASE}/item/{item_id}.json")
        entry, reason = _parse_story(item)
        if entry is None:
            dropped[reason or "skip"] += 1
            continue
        if entry["score"] < min_score:
            dropped["score"] += 1
            continue
        if include_comments:
            entry = _with_comments(item, entry)
        entries.append(entry)
    return entries, dropped


def _search_entries(cfg):
    """Записи поиска по Algolia: query обязателен, окно lookback_hours, фильтр min_score."""
    query = str(cfg.get("query", "")).strip()
    if not query:
        raise ValueError("hn: режим search требует query в config_json")
    limit = cfg_int(cfg, "limit", DEFAULT_LIMIT, 1, MAX_ITEMS)
    min_score = cfg_int(cfg, "min_score", 0, 0)
    lookback = cfg_int(cfg, "lookback_hours", DEFAULT_LOOKBACK_H, 1, MAX_LOOKBACK_H)
    since = db.now() - lookback * 3600
    params = urllib.parse.urlencode({
        "query": query,
        "tags": "story",
        "numericFilters": f"created_at_i>{since}",
        "hitsPerPage": limit,
    })
    data = fetch_json(f"{ALGOLIA}?{params}")
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        raise ValueError("Algolia: ожидался объект с hits")
    dropped, entries = Counter(), []
    for hit in hits:
        if not isinstance(hit, dict):
            dropped["skip"] += 1
            continue
        item_id = str(hit.get("objectID") or "").strip()
        title = _clean_html(str(hit.get("title") or ""), 200)
        if not item_id or not title:
            dropped["skip"] += 1
            continue
        date = int_or(hit.get("created_at_i"), -1)
        if date < 0:
            dropped["no_date"] += 1
            continue
        if int_or(hit.get("points")) < min_score:
            dropped["score"] += 1
            continue
        text = title
        body = _clean_html(str(hit.get("story_text") or ""), 1000)
        if body:
            text = f"{title}\n\n{body}"
        url = str(hit.get("url") or "").strip()
        entries.append({"external_id": item_id, "date": date, "text": text[:MAX_TEXT],
                        "link": url or _item_page(item_id)})
    return entries, dropped


@guarded
def collect_hn(st, conn, source, exclude=None, log=print):
    """Адаптер для реестра ADAPTERS: один проход по источнику Hacker News."""
    cfg = load_config(source)
    entries, skipped = _search_entries(cfg) if _mode(cfg) == "search" else _top_entries(cfg)
    return save_entries(st, conn, source, entries, exclude=exclude, log=log, skipped=skipped)
