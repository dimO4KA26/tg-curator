#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Общие помощники JSON-адаптеров (hn/devto/github): config, fetch, хвост записи.

Всё сетевое идёт только через ``http_safe.fetch_bytes`` (таймаут 20 с, потолок 2 МиБ) и
строго последовательно: целевая VM — 1 ГБ RAM, лимит 300 МБ. Даты — только честные:
запись без распознаваемой даты пропускается, а не датируется текущим временем.
"""
import json
import urllib.parse
from collections import Counter

from .. import db, health, prefilter
from ..http_safe import fetch_bytes
from ..model import Post
from ..urlnorm import normalize_url
from .rss import _parse_date

__all__ = ["FETCH_TIMEOUT", "FETCH_MAX_BYTES", "DEDUP_WINDOW_S", "MAX_TEXT",
           "load_config", "cfg_int", "int_or", "fetch_json", "iso_date",
           "save_entries", "guarded"]

FETCH_TIMEOUT = 20
FETCH_MAX_BYTES = 2_097_152
DEDUP_WINDOW_S = 14 * 86400
MAX_TEXT = 4000              # длиннее не храним: для оценки темы хватает начала


def load_config(source):
    """config_json источника → dict. Битый JSON или чужой тип — пустой dict: адаптер
    сам скажет, какого ключа не хватает, вместо тихого падения при каждом проходе."""
    try:
        raw = source["config_json"]
    except (KeyError, IndexError, TypeError):
        raw = None
    if isinstance(raw, dict):
        return raw
    try:
        cfg = json.loads(str(raw or ""))
    except ValueError:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def cfg_int(cfg, key, default, lo=None, hi=None):
    """Целое из config_json с потолками (защищают VM от прохода на тысячу запросов).
    Битое значение → default."""
    try:
        value = int(cfg.get(key, default))
    except (TypeError, ValueError):
        return default
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def int_or(value, default=0):
    """int без исключений: None/мусор → default."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def fetch_json(url, headers=None):
    """GET → разобранный JSON. Только http_safe: публичные адреса, таймаут, потолок размера.
    В тексте ошибки — только host и path: там бывают query с чужим поисковым запросом."""
    body = fetch_bytes(url, timeout=FETCH_TIMEOUT, max_bytes=FETCH_MAX_BYTES, headers=headers)
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError as exc:
        parsed = urllib.parse.urlsplit(url)
        raise ValueError(f"ответ не JSON ({parsed.netloc}{parsed.path}): {exc}") from None


def iso_date(raw):
    """ISO-дата (GitHub/dev.to отдают …Z) → unix time. None без валидной даты — запись пропустят."""
    return _parse_date(str(raw or "").strip())


def save_entries(st, conn, source, entries, exclude=None, log=print, skipped=None):
    """Общий хвост адаптера: prefilter.decide → дедупликация 14 дней → запись в posts → health.

    ``entries`` — записи с external_id/date/text/link; записи без даты сюда не попадают,
    адаптер считает их сам и передаёт в ``skipped``. Счётчики — в стиле RSS-адаптера.
    """
    source_id = source["id"]
    dropped = Counter(skipped or {})
    min_chars = getattr(st, "min_chars", 80)
    try:
        min_chars = int(min_chars)
    except (TypeError, ValueError):
        min_chars = 80
    items, since = [], db.now() - DEDUP_WINDOW_S
    for entry in entries:
        post = Post(channel_id=0, msg_id=0, date=entry["date"], text=entry["text"], link=entry["link"])
        ok, why = prefilter.decide(post, source["mode"], exclude, min_chars)
        if not ok:
            dropped[why] += 1
            continue
        canonical = normalize_url(entry["link"])
        text_hash = prefilter.text_hash(entry["text"])
        if db.duplicate_of(conn, text_hash, since=since, canonical_url=canonical):
            dropped["duplicate"] += 1
            continue
        items.append({"external_id": entry["external_id"], "date": entry["date"], "text": entry["text"],
                      "link": entry["link"], "text_hash": text_hash, "canonical_url": canonical})
    inserted = db.add_source_posts(conn, source_id, items)
    health.record_success(conn, "source", str(source_id))
    log(f"источник {source['title']}: новых {inserted}, записано {len(entries)}, "
        f"пропущено {sum(dropped.values())}")
    return {"new": inserted, **{f"dropped_{k}": v for k, v in sorted(dropped.items())}}


def guarded(collect):
    """Обёртка адаптера: уважает паузу health; ошибку записывает в health и поднимает дальше.

    ``FetchError`` несёт HTTP-код — health сам ставит 6 ч на 401/403 и растущие 15 мин на 429.
    """
    def wrapper(st, conn, source, exclude=None, log=print):
        source_id = source["id"]
        if health.is_cooling_down(conn, "source", str(source_id)):
            log(f"источник {source['title']} на паузе — пропускаем")
            return {}
        try:
            return collect(st, conn, source, exclude=exclude, log=log)
        except Exception as exc:
            health.record_failure(conn, "source", str(source_id),
                                  status=getattr(exc, "status", 0), error=str(exc))
            raise
    return wrapper
