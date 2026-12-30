#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Адаптер GitHub (kind="github"): новые репозитории и релизы, стандартной библиотекой.

Два режима из ``config_json`` источника — ключ ``mode_github`` или наличие ``repo``:

- ``repos`` — https://api.github.com/search/repositories?q=created:>=YYYY-MM-DD+<query>
  с sort=stars&order=desc&per_page=<limit>. Окно даты — ``lookback_hours`` (по умолчанию
  24, потолок 30 суток); ``limit`` по умолчанию 15; ``min_stars`` по умолчанию 50.
- ``releases`` — релизы репозитория ``repo`` строго в формате ``owner/name``
  (иначе URL собирать нельзя), per_page=5; черновики (``draft``) пропускаются.

Опциональный ``GITHUB_TOKEN`` из .env уходит только в заголовок Authorization; в тексты
ошибок он не попадает никогда — маскирование в http_safe, а здесь заголовки в ошибки
не пишутся. Без токена API работает анонимно (лимит 60 запросов/час на IP). 403/429
через health дают источнику паузу. Дата — только честная из ``created_at`` /
``published_at``: без валидной даты запись пропускается.
"""
import os
import re
import time
import urllib.parse
from collections import Counter

from .. import db
from ._util import (MAX_TEXT, cfg_int, fetch_json, guarded, iso_date, load_config,
                    save_entries)
from .rss import _clean_html

__all__ = ["collect_github"]

API_URL = "https://api.github.com"
DEFAULT_LIMIT = 15
MAX_ITEMS = 30              # жёсткий потолок записей за проход: VM слабая
DEFAULT_MIN_STARS = 50
DEFAULT_LOOKBACK_H = 24
MAX_LOOKBACK_H = 24 * 30
RELEASES_PER_PAGE = 5
DESC_CHARS = 600

# owner: буквы/цифры/. _ -, 1–39 символов без ведущего разделителя; name: то же, не пусто.
# Строгое правило не даст собрать из repo вредоносный URL (../, пробелы, scheme).
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9][A-Za-z0-9._-]{0,100}")


def _mode(cfg):
    """Режим: mode_github, а без него — releases при наличии repo, иначе repos."""
    mode = str(cfg.get("mode_github", "")).strip().lower()
    if mode in ("repos", "releases"):
        return mode
    return "releases" if str(cfg.get("repo", "")).strip() else "repos"


def _headers():
    """Заголовки API. GITHUB_TOKEN живёт только здесь и в ошибки не выводится никогда."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _repos_entries(cfg):
    """Новые репозитории по поиску GitHub: окно created:>=, сортировка по звёздам."""
    query = str(cfg.get("query", "")).strip()
    limit = cfg_int(cfg, "limit", DEFAULT_LIMIT, 1, MAX_ITEMS)
    min_stars = cfg_int(cfg, "min_stars", DEFAULT_MIN_STARS, 0)
    lookback = cfg_int(cfg, "lookback_hours", DEFAULT_LOOKBACK_H, 1, MAX_LOOKBACK_H)
    since = time.strftime("%Y-%m-%d", time.gmtime(db.now() - lookback * 3600))
    params = urllib.parse.urlencode({"q": " ".join(filter(None, (f"created:>={since}", query))),
                                     "sort": "stars", "order": "desc", "per_page": limit})
    data = fetch_json(f"{API_URL}/search/repositories?{params}", headers=_headers())
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("GitHub search: ожидался объект с items")
    dropped, entries = Counter(), []
    for repo in items:
        if not isinstance(repo, dict):
            dropped["skip"] += 1
            continue
        full_name = str(repo.get("full_name") or "").strip()
        if not full_name:
            dropped["skip"] += 1
            continue
        stars = repo.get("stargazers_count")
        stars = stars if isinstance(stars, int) and not isinstance(stars, bool) else None
        if stars is not None and stars < min_stars:
            dropped["stars"] += 1
            continue
        date = iso_date(repo.get("created_at"))
        if date is None:
            dropped["no_date"] += 1
            continue
        parts = [full_name]
        stats = []
        if stars is not None:
            stats.append(f"★ {stars}")
        lang = str(repo.get("language") or "").strip()
        if lang:
            stats.append(lang)
        if stats:
            parts.append(" · ".join(stats))
        desc = _clean_html(str(repo.get("description") or ""), DESC_CHARS)
        if desc:
            parts.append(desc)
        link = str(repo.get("html_url") or "").strip() or f"https://github.com/{full_name}"
        entries.append({"external_id": f"repo:{full_name}", "date": date,
                        "text": "\n".join(parts)[:MAX_TEXT], "link": link})
    return entries, dropped


def _release_entries(cfg):
    """Релизы одного репозитория: per_page=5, без черновиков."""
    repo = str(cfg.get("repo", "")).strip()
    if not _REPO_RE.fullmatch(repo):
        raise ValueError("github: repo должен быть в формате owner/name "
                         "(буквы, цифры, точка, подчёркивание, дефис)")
    limit = cfg_int(cfg, "limit", RELEASES_PER_PAGE, 1, RELEASES_PER_PAGE)
    params = urllib.parse.urlencode({"per_page": limit})
    data = fetch_json(f"{API_URL}/repos/{repo}/releases?{params}", headers=_headers())
    if not isinstance(data, list):
        raise ValueError("GitHub releases: ожидался список релизов")
    dropped, entries = Counter(), []
    for release in data:
        if not isinstance(release, dict):
            dropped["skip"] += 1
            continue
        if release.get("draft"):
            dropped["draft"] += 1
            continue
        release_id = release.get("id")
        if release_id is None:
            dropped["skip"] += 1
            continue
        date = iso_date(release.get("published_at"))
        if date is None:
            dropped["no_date"] += 1
            continue
        name = _clean_html(str(release.get("name") or release.get("tag_name") or ""), 200)
        if not name:
            dropped["skip"] += 1
            continue
        parts = [f"{repo}: {name}"]
        body = _clean_html(str(release.get("body") or ""), MAX_TEXT)
        if body:
            parts.append(body)
        link = str(release.get("html_url") or "").strip() or f"https://github.com/{repo}/releases"
        entries.append({"external_id": f"release:{release_id}", "date": date,
                        "text": "\n\n".join(parts)[:MAX_TEXT], "link": link})
    return entries, dropped


@guarded
def collect_github(st, conn, source, exclude=None, log=print):
    """Адаптер для реестра ADAPTERS: один проход по источнику GitHub."""
    cfg = load_config(source)
    entries, skipped = _release_entries(cfg) if _mode(cfg) == "releases" else _repos_entries(cfg)
    return save_entries(st, conn, source, entries, exclude=exclude, log=log, skipped=skipped)
