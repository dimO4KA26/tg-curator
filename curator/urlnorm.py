#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Нормализация URL для дедупликации: один и тот же материал с utm/www/fragment
должен выглядеть одинаково. Невалидные и не-http(s) ссылки дают "" (без дедупликации)."""
import urllib.parse

__all__ = ["normalize_url"]

_TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "yclid", "mc_cid", "mc_eid", "ref", "ref_src", "igshid",
})
_HOST_PREFIXES = ("www.", "mobile.", "old.", "m.")


def normalize_url(url):
    """Канонический вид URL или "" для невалидных/не-http(s).

    Lowercase scheme/host, без www./m./mobile./old. префиксов, без fragment и
    трекинговых параметров (utm_*, fbclid, …); query отсортирован; лишний
    trailing '/' убран (кроме корневого "/").
    """
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return ""
        if parsed.username is not None or parsed.password is not None:
            return ""
        host = parsed.hostname
        if not host:
            return ""
        host = host.lower().rstrip(".")
        if not host:
            return ""
        while True:
            for prefix in _HOST_PREFIXES:
                if host.startswith(prefix) and len(host) > len(prefix):
                    host = host[len(prefix):]
                    break
            else:
                break
        port = parsed.port
    except ValueError:
        return ""

    netloc_host = f"[{host}]" if ":" in host else host
    default_port = 80 if scheme == "http" else 443
    netloc = netloc_host if not port or port == default_port else f"{netloc_host}:{port}"

    path = parsed.path or ""
    if len(path) > 1:
        path = path.rstrip("/") or "/"

    kept = []
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered.startswith("utm_") or lowered in _TRACKING_PARAMS:
            continue
        kept.append((key, value))
    kept.sort(key=lambda pair: (pair[0], pair[1]))
    query = urllib.parse.urlencode(kept)

    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))
