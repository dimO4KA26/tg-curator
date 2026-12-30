#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Дешёвый предфильтр без LLM: повторы, служебные сообщения, явный мусор по регуляркам."""
import hashlib
import re

WS = re.compile(r"\s+")
NON_WORD = re.compile(r"[\W_]+", re.UNICODE)
HASH_CHARS = 600        # для хеша достаточно начала текста


def normalize(text):
    return WS.sub(" ", text or "").strip()


def text_hash(text):
    """Одинаковый текст (репосты) в разных каналах даёт один хеш: без регистра, знаков и лишних пробелов.
    У постов без текста хеш пустой — их дубликатами не считаем."""
    key = NON_WORD.sub(" ", normalize(text).lower())[:HASH_CHARS].strip()
    return hashlib.sha1(key.encode("utf-8")).hexdigest() if key else ""


class Excludes:
    """Несколько регулярок как один фильтр: флаги вроде (?i) в каждой работают отдельно."""

    def __init__(self, patterns):
        self.patterns = patterns

    def search(self, text):
        for rx in self.patterns:
            m = rx.search(text)
            if m:
                return m
        return None


def compile_exclude(patterns):
    """Собирает список регулярок в фильтр; None, если списка нет."""
    compiled = []
    for p in patterns:
        if not p:
            continue
        try:
            compiled.append(re.compile(p))
        except re.error as e:
            raise ValueError(f"exclude_regex: {p!r} — {e}") from None
    return Excludes(compiled) if compiled else None


def decide(post, mode, exclude=None, min_chars=80):
    """Возвращает (ok, причина). Без текста пост не нужен никому: нечего ни оценить, ни показать.
    Короткие посты отбрасываем везде, кроме core-каналов."""
    if post.is_service:
        return False, "service"
    if not post.text.strip():
        return False, "empty" if not post.has_media else "no_text"
    if exclude and exclude.search(post.text):
        return False, "excluded"
    if mode != "core" and len(normalize(post.text)) < min_chars:
        return False, "short"
    return True, "ok"
