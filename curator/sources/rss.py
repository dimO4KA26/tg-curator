#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Универсальный адаптер RSS/Atom (RSS 2.0, Atom, RDF/RSS 1.0, YouTube, arXiv).

Парсинг — стандартной ``xml.etree.ElementTree`` без сторонних библиотек, но с
предварительной отсечкой DTD/пользовательских сущностей: ElementTree их не разрешает,
а в чужих XML они чаще всего сигнализируют о попытке обхода. Тела читаются через
``http_safe.fetch_bytes`` с потолком размера; ETag / If-Modified-Since хранятся в
``sources.cursor``, чтобы не разбирать неизменённый фийд при 304.

Даты обязательны: запись без даты или с некорректной не получает текущее время и
пропускается — старый архивный материал не должен попасть в свежий выпуск.
"""
import email.utils
import html
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from .. import db, health, prefilter
from ..http_safe import FetchError, fetch_bytes
from ..urlnorm import normalize_url

__all__ = ["parse_feed", "collect_rss"]

MAX_TEXT = 4000              # длиннее не храним: для оценки темы хватает начала
FETCH_TIMEOUT = 20
FETCH_MAX_BYTES = 2_097_152
DEDUP_WINDOW_S = 14 * 86400

# DTD и пользовательские сущности отклоняем до ET.fromstring: стандартный парсер
# их не разрешает, а в чужих XML они — чаще всего сигнал об обходе.
_DTD_RE = re.compile(r"(?is)<!\s*(?:doctype|entity)\b")
_SCRIPT_RE = re.compile(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_WS_RE = re.compile(r"\s+")

_DATE_FIELDS = ("pubDate", "published", "updated", "date")


def _local(tag):
    """Имя элемента без пространства имён: ``{ns}entry`` → ``entry``."""
    if isinstance(tag, str) and "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag if isinstance(tag, str) else ""


def _ns(tag):
    """Пространство имён элемента (без скобок) или ''."""
    if isinstance(tag, str) and tag.startswith("{"):
        return tag[1:].split("}", 1)[0]
    return ""


def _children(el, localname):
    return [c for c in list(el) if _local(c.tag) == localname]


def _element_text(el):
    """Текст элемента: либо прямой текст, либо serialized-поддетьми (xhtml-content)."""
    if el.text and el.text.strip():
        return el.text
    if len(el):
        try:
            return ET.tostring(el, encoding="unicode")
        except Exception:
            return ""
    return el.text or ""


def _first_text(el, localname):
    """Текст первого непустого дочернего элемента с именем localname (любой ns)."""
    for c in _children(el, localname):
        text = _element_text(c)
        if text and text.strip():
            return text
    return ""


def _extract_link(el):
    """Ссылка записи: Atom — href у link (предпочтительно rel=alternate), RSS — текст."""
    links = _children(el, "link")
    if not links:
        return ""
    for c in links:                               # Atom: предпочитаем канонический link
        href = c.get("href")
        if href and (c.get("rel") or "").lower() in ("", "alternate"):
            return href
    for c in links:                               # любой другой href
        if c.get("href"):
            return c["href"]
    for c in links:                               # RSS 2.0: link как текст
        text = (c.text or "").strip()
        if text:
            return text
    return ""


def _extract_text(el):
    """Чистый текст записи из content/summary/description (media:description тоже ловится)."""
    for name in ("content", "summary", "description"):
        raw = _first_text(el, name)
        if raw and raw.strip():
            return _clean_html(raw)
    return ""


def _extract_date(el):
    """Unix-время записи из pubDate/published/updated/date; None, если нераспознаваемо."""
    for name in _DATE_FIELDS:
        raw = _first_text(el, name)
        if raw and raw.strip():
            ts = _parse_date(raw.strip())
            if ts is not None:
                return ts
    return None


def _parse_date(raw):
    """RFC 2822 и ISO 8601. Некорректная дата → None (не подменяем текущим временем)."""
    # RFC 2822 (pubDate в RSS, dc:date в RDF)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
    except (TypeError, ValueError):
        pass
    # ISO 8601 (Atom: published/updated)
    try:
        text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _clean_html(raw, limit=MAX_TEXT):
    """Разметка → чистый текст: убираем script/style, теги, разворачиваем сущности."""
    if not raw:
        return ""
    text = _SCRIPT_RE.sub(" ", raw)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    return text[:limit]


def _assert_safe_xml(raw):
    if _DTD_RE.search(raw.decode("utf-8", "ignore")):
        raise ValueError("XML with DTD/entity declarations is not allowed")


def parse_feed(body):
    """Разбирает RSS/Atom/RDF → список dict с link/text/date/external_id.

    DTD/сущности отклоняются; запись без даты остаётся в списке с date=None —
    хранитель пропустит её, не подменяя текущим временем.
    """
    raw = body.encode("utf-8", "replace") if isinstance(body, str) else body
    _assert_safe_xml(raw)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"invalid XML feed: {exc}") from None
    entries = []
    for el in root.iter():
        if _local(el.tag) in ("item", "entry"):
            entries.append(_parse_entry(el))
    return entries


def _parse_entry(el):
    link = _extract_link(el)
    external = _first_text(el, "guid") or _first_text(el, "id") or link
    return {
        "title": _clean_html(_first_text(el, "title"), 200),
        "link": link,
        "text": _extract_text(el),
        "date": _extract_date(el),
        "external_id": external.strip() or link,
    }


def _header(headers, name):
    lower = name.lower()
    for key, value in (headers or {}).items():
        if key.lower() == lower:
            return value
    return None


def _read_cursor(cursor):
    if not cursor:
        return {}
    try:
        data = json.loads(cursor)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _build_cursor(old, resp_headers):
    data = dict(old)
    etag = _header(resp_headers, "etag")
    if etag:
        data["etag"] = etag
    last_modified = _header(resp_headers, "last-modified")
    if last_modified:
        data["ims"] = last_modified
    return json.dumps(data, ensure_ascii=False) if data else ""


def _collect_rss(st, conn, source, exclude=None, log=print):
    """Один проход по RSS-источнику: fetch → парсинг → дедупликация → запись в posts."""
    source_id = source["id"]
    url = source["url"]
    if not url:
        return {}
    cursor_data = _read_cursor(source["cursor"])
    request_headers = {}
    if cursor_data.get("etag"):
        request_headers["If-None-Match"] = cursor_data["etag"]
    if cursor_data.get("ims"):
        request_headers["If-Modified-Since"] = cursor_data["ims"]

    try:
        body, resp_headers = fetch_bytes(url, timeout=FETCH_TIMEOUT, max_bytes=FETCH_MAX_BYTES,
                                         headers=request_headers or None, with_headers=True)
    except FetchError as exc:
        if int(exc.status or 0) == 304:                 # неизменён — разбирать нечего
            health.record_success(conn, "source", str(source_id))
            log(f"источник {source['title']}: 304 — без изменений")
            return {}
        raise

    entries = parse_feed(body)                          # ValueError на небезопасном XML
    new_cursor = _build_cursor(cursor_data, resp_headers)
    if new_cursor and new_cursor != source["cursor"]:
        db.set_source_cursor(conn, source_id, new_cursor)

    since = db.now() - DEDUP_WINDOW_S
    items, dropped = [], {"duplicate": 0, "excluded": 0, "no_date": 0}
    for entry in entries:
        if entry["date"] is None:                        # без даты — не подменяем текущим временем
            dropped["no_date"] += 1
            continue
        text = entry["text"]
        if exclude and exclude.search(text):
            dropped["excluded"] += 1
            continue
        canonical = normalize_url(entry["link"])
        h = prefilter.text_hash(text)
        if db.duplicate_of(conn, h, since=since, canonical_url=canonical):
            dropped["duplicate"] += 1
            continue
        items.append({"external_id": entry["external_id"], "date": entry["date"], "text": text,
                      "link": entry["link"], "text_hash": h, "canonical_url": canonical})

    inserted = db.add_source_posts(conn, source_id, items)
    health.record_success(conn, "source", str(source_id))
    log(f"источник {source['title']}: новых {inserted}, записано {len(entries)}, пропущено "
        f"{dropped['no_date'] + dropped['excluded'] + dropped['duplicate']}")
    return {"new": inserted, **{f"dropped_{k}": v for k, v in dropped.items()}}


def collect_rss(st, conn, source, exclude=None, log=print):
    """Адаптер для реестра: обрабатывает паузу health и переводит ошибки в FetchError."""
    source_id = source["id"]
    if health.is_cooling_down(conn, "source", str(source_id)):
        log(f"источник {source['title']} на паузе — пропускаем")
        return {}
    try:
        return _collect_rss(st, conn, source, exclude=exclude, log=log)
    except Exception as exc:
        health.record_failure(conn, "source", str(source_id),
                              status=getattr(exc, "status", 0), error=str(exc))
        raise
