#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Адаптер Reddit (kind="reddit"): два бесплатных режима через config_json.

- ``reddit_mode="oauth"`` (по умолчанию): токен приложения через
  POST https://www.reddit.com/api/v1/access_token (grant_type=client_credentials,
  Basic auth, кэш в памяти до истечения), затем
  GET https://oauth.reddit.com/r/<subreddit>/<sort> (sort: top|new|hot, t=day,
  limit до 25, фильтр min_score). Ключи REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET
  (и опционально REDDIT_USER_AGENT) читаются только из .env и в ошибки не попадают
  (redact). Без ключей — тихий пропуск без ошибки, либо RSS при fallback_rss=True.
- ``reddit_mode="rss"``: https://www.reddit.com/r/<subreddit>/top/.rss?t=day
  через готовый парсер curator/sources/rss.py.

Имя сабреддита валидируется строгим regex (3–20 символов: буквы, цифры, _),
чтобы из config нельзя было собрать вредоносный URL. external_id — из id/name/guid,
text — заголовок + selftext (или очищенный HTML), дата — только честная из
created_utc / даты ленты. health (403/429), prefilter.decide и duplicate_of
(14 дней) — как у остальных адаптеров.
"""
import base64
import os
import re
import time
import urllib.parse
from collections import Counter

from .. import db
from ..http_safe import fetch_bytes, post_json
from ._util import (MAX_TEXT, cfg_int, fetch_json, guarded, int_or, load_config,
                    save_entries)
from .rss import _clean_html, parse_feed

__all__ = ["collect_reddit", "clear_token_cache"]

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
OAUTH_URL = "https://oauth.reddit.com/r/{subreddit}/{sort}"
RSS_URL = "https://www.reddit.com/r/{subreddit}/top/.rss?t=day"
DEFAULT_USER_AGENT = "tg-curator/1.0 (personal use)"
DEFAULT_LIMIT = 10
MAX_LIMIT = 25
DEFAULT_SORT = "top"
SORTS = ("top", "new", "hot")
TIME_WINDOWS = ("day", "week", "month", "year", "all")
TITLE_CHARS = 200
BODY_CHARS = 2000

# Имена сабреддитов: 3–20 символов, буквы/цифры/подчёркивание (как у Reddit).
_SUBREDDIT_RE = re.compile(r"[A-Za-z0-9_]{3,20}")

# Кэш токена в процессе: один на приложение (ключи в .env общие для всех источников).
_TOKEN_CACHE = {"token": None, "expires_at": 0.0, "client_id": None}


def clear_token_cache():
    """Сбрасывает кэш токена (для тестов и смены ключей)."""
    _TOKEN_CACHE.update(token=None, expires_at=0.0, client_id=None)


def _subreddit(cfg):
    """Имя сабреддита из config (допускается префикс r/) — строго валидируется."""
    raw = str(cfg.get("subreddit", "") or "").strip()
    if raw.lower().startswith("r/"):
        raw = raw[2:]
    raw = raw.strip().strip("/")
    if not _SUBREDDIT_RE.fullmatch(raw):
        raise ValueError("reddit: subreddit должен быть 3–20 символов "
                         "(буквы, цифры, подчёркивание)")
    return raw


def _mode(cfg):
    mode = str(cfg.get("reddit_mode", "") or "").strip().lower()
    return mode if mode in ("oauth", "rss") else "oauth"


def _user_agent():
    return os.environ.get("REDDIT_USER_AGENT", "").strip() or DEFAULT_USER_AGENT


def _creds():
    client_id = os.environ.get("REDDIT_CLIENT_ID", "").strip()
    client_secret = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
    return client_id, client_secret


def _get_token(client_id, client_secret):
    """Токен приложения с кэшем до истечения (запас 60 с)."""
    now = time.time()
    if (_TOKEN_CACHE["token"] and _TOKEN_CACHE["client_id"] == client_id
            and now < _TOKEN_CACHE["expires_at"]):
        return _TOKEN_CACHE["token"]
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    data = post_json(TOKEN_URL, {"grant_type": "client_credentials"},
                     headers={"Authorization": f"Basic {basic}",
                              "User-Agent": _user_agent()},
                     redact=[client_secret, client_id, basic])
    token = data.get("access_token") if isinstance(data, dict) else None
    if not token:
        raise ValueError("reddit: не удалось получить токен доступа")
    expires_in = data.get("expires_in")
    try:
        expires_in = int(expires_in)
    except (TypeError, ValueError):
        expires_in = 3600
    _TOKEN_CACHE.update(token=str(token), expires_at=now + max(60, expires_in - 60),
                        client_id=client_id)
    return str(token)


def _oauth_entries(cfg, subreddit, client_id, client_secret):
    """Записи через OAuth API: токен → листинг → фильтр min_score."""
    sort = str(cfg.get("sort", "") or "").strip().lower()
    if sort not in SORTS:
        sort = DEFAULT_SORT
    window = str(cfg.get("t", "") or "").strip().lower()
    if window not in TIME_WINDOWS:
        window = "day"
    limit = cfg_int(cfg, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
    min_score = cfg_int(cfg, "min_score", 0, 0)
    token = _get_token(client_id, client_secret)
    params = urllib.parse.urlencode({"t": window, "limit": limit, "raw_json": 1})
    url = OAUTH_URL.format(subreddit=subreddit, sort=sort) + f"?{params}"
    data = fetch_json(url, headers={"Authorization": f"Bearer {token}",
                                    "User-Agent": _user_agent()})
    children = None
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        children = data["data"].get("children")
    if not isinstance(children, list):
        raise ValueError("reddit: ожидался объект с data.children")
    dropped, entries = Counter(), []
    for child in children[:limit]:
        post = child.get("data") if isinstance(child, dict) else None
        if not isinstance(post, dict):
            dropped["skip"] += 1
            continue
        score = int_or(post.get("score"))
        if score < min_score:
            dropped["score"] += 1
            continue
        entry = _parse_oauth_post(post)
        if entry is None:
            dropped["skip"] += 1
            continue
        entries.append(entry)
    return entries, dropped


def _parse_oauth_post(post):
    """dict записи OAuth → запись или None (нет id/даты)."""
    external = str(post.get("id") or post.get("name") or "").strip()
    if not external:
        return None
    created = post.get("created_utc")
    try:
        date = int(float(created)) if created is not None else -1
    except (TypeError, ValueError):
        date = -1
    if date < 0:
        return None
    title = _clean_html(str(post.get("title") or ""), TITLE_CHARS)
    body = _clean_html(str(post.get("selftext") or ""), BODY_CHARS)
    if not body:
        body = _clean_html(str(post.get("selftext_html") or ""), BODY_CHARS)
    parts = [p for p in (title, body) if p]
    text = "\n\n".join(parts)[:MAX_TEXT]
    if not text:
        return None
    permalink = str(post.get("permalink") or "").strip()
    if permalink.startswith("/"):
        link = f"https://www.reddit.com{permalink}"
    elif permalink:
        link = permalink
    else:
        link = str(post.get("url") or "").strip()
    if not link:
        link = f"https://www.reddit.com/r/{post.get('subreddit', '')}/comments/{external}/"
    return {"external_id": external, "date": date, "text": text, "link": link}


def _rss_entries(subreddit):
    """Записи через RSS-ленту сабреддита готовым парсером rss.py."""
    url = RSS_URL.format(subreddit=subreddit)
    body = fetch_bytes(url, timeout=20, max_bytes=2_097_152,
                       headers={"User-Agent": _user_agent()})
    parsed = parse_feed(body)
    dropped, entries = Counter(), []
    for entry in parsed:
        if entry["date"] is None:
            dropped["no_date"] += 1
            continue
        title = entry.get("title") or ""
        text = entry.get("text") or ""
        if title and text and not text.startswith(title):
            text = f"{title}\n\n{text}"
        elif title and not text:
            text = title
        entries.append({"external_id": entry["external_id"], "date": entry["date"],
                        "text": text[:MAX_TEXT], "link": entry["link"]})
    return entries, dropped


@guarded
def collect_reddit(st, conn, source, exclude=None, log=print):
    """Адаптер для реестра ADAPTERS: один проход по источнику Reddit."""
    cfg = load_config(source)
    subreddit = _subreddit(cfg)
    mode = _mode(cfg)
    if mode == "oauth":
        client_id, client_secret = _creds()
        if not client_id or not client_secret:
            if bool(cfg.get("fallback_rss")):
                log(f"источник {source['title']}: нет ключей Reddit — fallback на RSS")
                entries, skipped = _rss_entries(subreddit)
            else:
                log(f"источник {source['title']}: нет ключей Reddit — пропускаем без ошибки")
                return {}
        else:
            entries, skipped = _oauth_entries(cfg, subreddit, client_id, client_secret)
    else:
        entries, skipped = _rss_entries(subreddit)
    return save_entries(st, conn, source, entries, exclude=exclude, log=log, skipped=skipped)
