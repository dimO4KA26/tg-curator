#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SQLite: каналы, посты, оценки, метки 👍/👎 и версии профиля интересов."""
import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id          INTEGER PRIMARY KEY,              -- id канала в Telegram (-100…)
    title       TEXT NOT NULL,
    username    TEXT,                             -- @имя для публичных
    mode        TEXT NOT NULL DEFAULT 'core' CHECK (mode IN ('core', 'peripheral', 'muted')),
    last_msg_id INTEGER NOT NULL DEFAULT 0,       -- до какого поста дочитали
    added_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES channels(id),
    msg_id     INTEGER NOT NULL,                  -- номер поста в канале
    date       INTEGER NOT NULL,                  -- unix time
    text       TEXT NOT NULL DEFAULT '',
    has_media  INTEGER NOT NULL DEFAULT 0,
    media_type TEXT NOT NULL DEFAULT '',
    fwd_from   TEXT NOT NULL DEFAULT '',          -- откуда репост
    link       TEXT NOT NULL DEFAULT '',
    text_hash  TEXT NOT NULL DEFAULT '',          -- '' у постов без текста
    created_at INTEGER NOT NULL,
    UNIQUE (channel_id, msg_id)
);
CREATE INDEX IF NOT EXISTS posts_date ON posts(date);
CREATE INDEX IF NOT EXISTS posts_hash ON posts(text_hash);

CREATE TABLE IF NOT EXISTS scores (
    post_id         INTEGER NOT NULL REFERENCES posts(id),
    profile_version INTEGER NOT NULL,             -- при новой версии профиля посты оцениваются заново
    score           INTEGER NOT NULL CHECK (score BETWEEN 0 AND 10),
    topic           TEXT NOT NULL,
    summary         TEXT NOT NULL,                -- одна строка: о чём пост и почему может быть интересен
    model          TEXT NOT NULL,
    provider       TEXT NOT NULL,
    created_at     INTEGER NOT NULL,
    PRIMARY KEY (post_id, profile_version)
);

CREATE TABLE IF NOT EXISTS labels (
    post_id    INTEGER PRIMARY KEY REFERENCES posts(id),
    label      INTEGER NOT NULL CHECK (label IN (-1, 1)),   -- 1 = 👍, -1 = 👎
    source     TEXT NOT NULL,                     -- digest | audit | borderline
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    version    INTEGER PRIMARY KEY,
    interest   TEXT NOT NULL,                     -- текст профиля для промпта
    include_kw TEXT NOT NULL DEFAULT '[]',        -- JSON-список
    exclude_kw TEXT NOT NULL DEFAULT '[]',
    threshold  REAL NOT NULL,                     -- минимальный балл для попадания в дайджест
    note       TEXT NOT NULL DEFAULT '',
    origin     TEXT NOT NULL,                     -- initial | proposed | manual
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (                  -- настройки, которые меняют на лету (JSON по ключу)
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS digests (
    id              INTEGER PRIMARY KEY,
    sent_at         INTEGER NOT NULL,
    profile_version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS digest_items (           -- что уже показано: повторно не присылаем
    digest_id  INTEGER NOT NULL REFERENCES digests(id),
    post_id    INTEGER NOT NULL REFERENCES posts(id),
    kind       TEXT NOT NULL CHECK (kind IN ('main', 'borderline')),
    message_id INTEGER NOT NULL                     -- сообщение бота с кнопками 👍/👎
);
CREATE UNIQUE INDEX IF NOT EXISTS digest_items_unique ON digest_items(digest_id, post_id);
"""


def dedupe_digest_items(conn):
    """Для старых баз: убирает повторные строки (digest_id, post_id), оставляя самую первую.
    Возвращает число пар, в которых были дубли."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='digest_items'").fetchone() is None:
        return 0
    dupes = conn.execute("SELECT digest_id, post_id FROM digest_items "
                         "GROUP BY digest_id, post_id HAVING COUNT(*) > 1").fetchall()
    for digest_id, post_id in dupes:
        keep = conn.execute("SELECT MIN(rowid) FROM digest_items WHERE digest_id=? AND post_id=?",
                            (digest_id, post_id)).fetchone()[0]
        conn.execute("DELETE FROM digest_items WHERE digest_id=? AND post_id=? AND rowid != ?",
                     (digest_id, post_id, keep))
    conn.commit()
    return len(dupes)


def now():
    return int(time.time())


def connect(path):
    """Открывает базу (создаёт при первом запуске) и применяет схему."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.executescript(SCHEMA)
    except sqlite3.IntegrityError:
        # В старых базах без уникального индекса могли накопиться дубли (digest_id, post_id):
        # чистим их и применяем схему снова. Остальные ошибки целостности уходят наверх.
        conn.rollback()
        dedupe_digest_items(conn)
        conn.executescript(SCHEMA)
    conn.commit()
    return conn


def upsert_channel(conn, tg_id, title=None, username=None, mode=None):
    """Регистрирует канал, если его ещё нет, и обновляет только переданные поля. Возвращает id канала."""
    conn.execute("INSERT INTO channels (id, title, added_at) VALUES (?, ?, ?) "
                 "ON CONFLICT(id) DO NOTHING", (tg_id, title or str(tg_id), now()))
    sets, args = [], []
    if title:
        sets.append("title=?")
        args.append(title)
    if username is not None:
        sets.append("username=?")
        args.append(username or None)
    if mode:
        sets.append("mode=?")
        args.append(mode)
    if sets:
        conn.execute(f"UPDATE channels SET {', '.join(sets)} WHERE id=?", [*args, tg_id])
    conn.commit()
    return tg_id


def channels(conn, modes=None):
    """Каналы в базе; modes ограничивает выбор, например ('core', 'peripheral')."""
    sql, args = "SELECT * FROM channels", []
    if modes:
        sql += f" WHERE mode IN ({','.join('?' * len(modes))})"
        args = list(modes)
    return conn.execute(sql + " ORDER BY title", args).fetchall()


def set_mode(conn, channel_id, mode):
    """Меняет режим одного канала (core / peripheral / muted)."""
    conn.execute("UPDATE channels SET mode=? WHERE id=?", (mode, channel_id))
    conn.commit()


def last_msg_id(conn, channel_id):
    row = conn.execute("SELECT last_msg_id FROM channels WHERE id=?", (channel_id,)).fetchone()
    return row[0] if row else 0


def set_last_msg_id(conn, channel_id, msg_id):
    """Сдвигает отметку только вперёд."""
    conn.execute("UPDATE channels SET last_msg_id=MAX(last_msg_id, ?) WHERE id=?", (msg_id, channel_id))
    conn.commit()


def add_posts(conn, items):
    """items: [(post, text_hash), …] одной транзакцией. Возвращает число новых; повторы не считаются."""
    if not items:
        return 0
    rows = [(p.channel_id, p.msg_id, p.date, p.text, int(p.has_media), p.media_type, p.fwd_from, p.link,
             h, now()) for p, h in items]
    cur = conn.executemany(
        "INSERT OR IGNORE INTO posts (channel_id, msg_id, date, text, has_media, media_type, fwd_from, link, "
        "text_hash, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    return cur.rowcount


def duplicate_of(conn, text_hash):
    """Уже виденный такой же текст (репост в другом канале) или None."""
    if not text_hash:
        return None
    return conn.execute("SELECT channel_id, msg_id FROM posts WHERE text_hash=? LIMIT 1",
                        (text_hash,)).fetchone()


def unscored(conn, profile_version, since, limit=500):
    """Посты не старше since, ещё не оценённые в этой версии профиля, по не заглушенным каналам."""
    return conn.execute(
        "SELECT p.*, c.title AS channel_title, c.mode AS channel_mode FROM posts p "
        "JOIN channels c ON c.id = p.channel_id "
        "LEFT JOIN scores s ON s.post_id = p.id AND s.profile_version = ? "
        "WHERE s.post_id IS NULL AND c.mode != 'muted' AND p.date >= ? ORDER BY p.date, p.id LIMIT ?",
        (profile_version, since, limit)).fetchall()


def add_scores(conn, rows):
    """rows: [(post_id, profile_version, score, topic, summary, model, provider), …]"""
    conn.executemany(
        "INSERT OR REPLACE INTO scores (post_id, profile_version, score, topic, summary, model, provider, "
        "created_at) VALUES (?,?,?,?,?,?,?,?)", [r + (now(),) for r in rows])
    conn.commit()


def set_label(conn, post_id, label, source="digest"):
    """Ставит или меняет метку поста (1 = 👍, -1 = 👎)."""
    if label not in (-1, 1):
        raise ValueError(f"метка должна быть 1 или -1, а не {label!r}")
    t = now()
    conn.execute(
        "INSERT INTO labels (post_id, label, source, created_at, updated_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(post_id) DO UPDATE SET label=excluded.label, updated_at=excluded.updated_at",
        (post_id, label, source, t, t))
    conn.commit()


def labels(conn, limit=200):
    """Последние метки вместе с текстом поста: примеры для промпта и материал для статистики."""
    return conn.execute(
        "SELECT l.post_id, l.label, l.source, l.updated_at, p.text, p.link, c.title AS channel_title "
        "FROM labels l JOIN posts p ON p.id = l.post_id JOIN channels c ON c.id = p.channel_id "
        "ORDER BY l.updated_at DESC, l.post_id DESC LIMIT ?", (limit,)).fetchall()


def labels_by_sign(conn, label, limit=5):
    """Последние limit меток одного знака (1 = 👍, -1 = 👎) вместе с текстом поста."""
    return conn.execute(
        "SELECT l.post_id, l.label, l.source, l.updated_at, p.text, p.link, c.title AS channel_title "
        "FROM labels l JOIN posts p ON p.id = l.post_id JOIN channels c ON c.id = p.channel_id "
        "WHERE l.label = ? ORDER BY l.updated_at DESC, l.post_id DESC LIMIT ?", (label, limit)).fetchall()


def current_profile(conn):
    """Активный профиль интересов как словарь (ключевые слова уже раскрыты в списки) или None."""
    row = conn.execute("SELECT * FROM profiles ORDER BY version DESC LIMIT 1").fetchone()
    if not row:
        return None
    prof = dict(row)
    prof["include_kw"] = json.loads(prof["include_kw"])
    prof["exclude_kw"] = json.loads(prof["exclude_kw"])
    return prof


def add_profile(conn, interest, include_kw=(), exclude_kw=(), threshold=6, note="", origin="manual"):
    """Записывает новую версию профиля и возвращает её номер."""
    cur = conn.execute(
        "INSERT INTO profiles (interest, include_kw, exclude_kw, threshold, note, origin, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (interest, json.dumps(list(include_kw), ensure_ascii=False),
         json.dumps(list(exclude_kw), ensure_ascii=False), threshold, note, origin, now()))
    conn.commit()
    return cur.lastrowid


def get_meta(conn, key, default=None):
    """Настройка из таблицы meta или default, если её там нет."""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value, ensure_ascii=False)))
    conn.commit()


def bump_usage(conn, provider, prompt_tokens, completion_tokens):
    """Счётчик токенов за сутки по провайдеру — видно, сколько уходит из бесплатного лимита."""
    key = f"usage:{provider}:{time.strftime('%Y-%m-%d', time.gmtime())}"
    usage = get_meta(conn, key, {"requests": 0, "prompt": 0, "completion": 0})
    usage["requests"] += 1
    usage["prompt"] += int(prompt_tokens or 0)
    usage["completion"] += int(completion_tokens or 0)
    set_meta(conn, key, usage)
    return usage


def candidates(conn, profile, since, low=None):
    """Оценённые в текущей версии профиля посты не старше since, ещё не показанные и без метки.
    low — нижняя граница балла (по умолчанию на 2 ниже порога: чтобы было из чего взять «не уверен»)."""
    return conn.execute(
        "SELECT p.id, p.text, p.link, p.date, s.score, s.topic, s.summary, c.title AS channel_title "
        "FROM scores s JOIN posts p ON p.id = s.post_id JOIN channels c ON c.id = p.channel_id "
        "WHERE s.profile_version = ? AND p.date >= ? AND s.score >= ? "
        "AND p.id NOT IN (SELECT post_id FROM digest_items) AND p.id NOT IN (SELECT post_id FROM labels) "
        "ORDER BY s.score DESC, p.date DESC",
        (profile["version"], since, profile["threshold"] - 2 if low is None else low)).fetchall()


def create_digest(conn, profile_version):
    cur = conn.execute("INSERT INTO digests (sent_at, profile_version) VALUES (?, ?)", (now(), profile_version))
    conn.commit()
    return cur.lastrowid


def add_digest_item(conn, digest_id, post_id, kind, message_id):
    conn.execute("INSERT OR IGNORE INTO digest_items (digest_id, post_id, kind, message_id) VALUES (?, ?, ?, ?)",
                 (digest_id, post_id, kind, message_id))
    conn.commit()


def stats(conn):
    """Счётчики для команды stats."""
    def one(sql, *args):
        return conn.execute(sql, args).fetchone()[0]
    return {
        "Каналов": one("SELECT COUNT(*) FROM channels"),
        "из них заглушено": one("SELECT COUNT(*) FROM channels WHERE mode='muted'"),
        "Постов в базе": one("SELECT COUNT(*) FROM posts"),
        "за последние сутки": one("SELECT COUNT(*) FROM posts WHERE date >= ?", now() - 86400),
        "Оценок": one("SELECT COUNT(*) FROM scores"),
        "👍": one("SELECT COUNT(*) FROM labels WHERE label=1"),
        "👎": one("SELECT COUNT(*) FROM labels WHERE label=-1"),
        "Версий профиля": one("SELECT COUNT(*) FROM profiles"),
    }
