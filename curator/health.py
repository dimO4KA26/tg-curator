#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Короткие паузы для временно неисправных источников и LLM-провайдеров."""
import re
import time

AUTH_COOLDOWN_S = 6 * 60 * 60
RATE_LIMIT_BASE_S = 15 * 60
RATE_LIMIT_MAX_S = 6 * 60 * 60
TRANSIENT_BASE_S = 2 * 60
TRANSIENT_MAX_S = 30 * 60

# Ошибки LLM уже не содержат ключ, но health — общий модуль: не даём случайно
# записать Authorization/API key из нового клиента в SQLite.
_SECRET_VALUE_RE = re.compile(r"(?i)\b(authorization|api[_-]?key|token|secret)\s*([:=])\s*([^\s,;]+)")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:api[_-]?key|key|token|secret)=)[^&#\s]+")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[^\s,;]+")


def _timestamp(value=None):
    return int(time.time()) if value is None else int(value)


def _status(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_error(error):
    text = str(error or "")
    text = _BEARER_RE.sub("Bearer <redacted>", text)
    text = _SECRET_VALUE_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
    text = _QUERY_SECRET_RE.sub(lambda m: m.group(1) + "<redacted>", text)
    return text[:200]


def _cooldown_seconds(status, fail_count):
    """Длительность новой паузы. fail_count уже включает текущую ошибку."""
    if status in (401, 403):
        return AUTH_COOLDOWN_S
    # Ограничиваем степень до расчёта: повреждённый старый счётчик не должен создать
    # огромный int, хотя итог всё равно имеет потолок.
    multiplier = 2 ** min(max(0, fail_count - 1), 20)
    if status == 429:
        return min(RATE_LIMIT_BASE_S * multiplier, RATE_LIMIT_MAX_S)
    # Сюда попадают 5xx, timeout/network (status=0) и прочие временные ошибки.
    return min(TRANSIENT_BASE_S * multiplier, TRANSIENT_MAX_S)


def is_cooling_down(conn, scope, target, now=None):
    """True, пока для (scope, target) не закончился cooldown."""
    row = conn.execute("SELECT cooldown_until FROM source_health WHERE scope=? AND target=?",
                       (str(scope), str(target))).fetchone()
    return bool(row and int(row[0]) > _timestamp(now))


def record_failure(conn, scope, target, status=0, error="", now=None):
    """Записывает ошибку и возвращает timestamp окончания новой/продлённой паузы.

    401/403 дают шесть часов, 429 растёт от 15 минут до шести часов, а сеть/5xx —
    от двух минут до 30 минут. Повторная ошибка не укорачивает уже действующую паузу.
    """
    scope, target = str(scope), str(target)
    timestamp, status = _timestamp(now), _status(status)
    row = conn.execute("SELECT fail_count, cooldown_until FROM source_health WHERE scope=? AND target=?",
                       (scope, target)).fetchone()
    fail_count = int(row[0]) + 1 if row else 1
    previous_until = int(row[1]) if row else 0
    cooldown_until = max(previous_until, timestamp + _cooldown_seconds(status, fail_count))
    conn.execute("""
        INSERT INTO source_health
          (scope, target, cooldown_until, fail_count, last_status, last_error, updated_at)
        VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(scope, target) DO UPDATE SET
          cooldown_until=excluded.cooldown_until,
          fail_count=excluded.fail_count,
          last_status=excluded.last_status,
          last_error=excluded.last_error,
          updated_at=excluded.updated_at
    """, (scope, target, cooldown_until, fail_count, status, _safe_error(error), timestamp))
    conn.commit()
    return cooldown_until


def record_success(conn, scope, target, now=None):
    """Успешный запрос полностью снимает паузу и сбрасывает накопленные ошибки."""
    scope, target = str(scope), str(target)
    timestamp = _timestamp(now)
    conn.execute("""
        INSERT INTO source_health
          (scope, target, cooldown_until, fail_count, last_status, last_error, updated_at)
        VALUES (?,?,0,0,0,'',?)
        ON CONFLICT(scope, target) DO UPDATE SET
          cooldown_until=0,
          fail_count=0,
          last_status=0,
          last_error='',
          updated_at=excluded.updated_at
    """, (scope, target, timestamp))
    conn.commit()
