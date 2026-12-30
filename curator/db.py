#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""SQLite: Telegram-каналы, универсальные источники, посты, оценки и фидбек.

Старый слой ``channels`` намеренно остаётся: Telegram-сборщик и все старые команды
работают с ним как раньше. ``sources`` — общий слой поверх него, поэтому новые
источники могут хранить посты без искусственного Telegram-канала.
"""
import hashlib
import json
import sqlite3
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from .urlnorm import normalize_url

MODES = ("core", "peripheral", "muted")
SOURCE_KINDS = ("telegram", "rss", "hn", "github", "devto", "reddit", "x", "tavily")
DEFAULT_CATEGORY = "Общее"

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id          INTEGER PRIMARY KEY,              -- id канала в Telegram (-100…)
    title       TEXT NOT NULL,
    username    TEXT,                             -- @имя для публичных
    mode        TEXT NOT NULL DEFAULT 'core' CHECK (mode IN ('core', 'peripheral', 'muted')),
    last_msg_id INTEGER NOT NULL DEFAULT 0,       -- до какого поста дочитали
    added_at    INTEGER NOT NULL
);

-- Универсальный источник. Telegram-каналы зеркалируются сюда при открытии базы.
CREATE TABLE IF NOT EXISTS sources (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('telegram', 'rss', 'hn', 'github', 'devto', 'reddit', 'x', 'tavily')),
    external_id TEXT NOT NULL,
    title       TEXT NOT NULL,
    url         TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT 'Общее',
    mode        TEXT NOT NULL DEFAULT 'core' CHECK (mode IN ('core', 'peripheral', 'muted')),
    cursor      TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    added_at    INTEGER NOT NULL,
    UNIQUE(kind, external_id)
);

-- Отдельное состояние для временно неисправных источников и внешних сервисов.
CREATE TABLE IF NOT EXISTS source_health (
    scope          TEXT NOT NULL,
    target         TEXT NOT NULL,
    cooldown_until INTEGER NOT NULL DEFAULT 0,
    fail_count     INTEGER NOT NULL DEFAULT 0,
    last_status    INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT NOT NULL DEFAULT '',
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY(scope, target)
);

CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY,
    -- В новых базах NULL у не-Telegram поста; старый столбец сохраняем для всего Telegram-кода.
    channel_id INTEGER REFERENCES channels(id),
    msg_id     INTEGER NOT NULL,                  -- номер поста в канале или стабильный id записи источника
    date       INTEGER NOT NULL,                  -- unix time
    text       TEXT NOT NULL DEFAULT '',
    has_media  INTEGER NOT NULL DEFAULT 0,
    media_type TEXT NOT NULL DEFAULT '',
    fwd_from   TEXT NOT NULL DEFAULT '',          -- откуда репост
    link       TEXT NOT NULL DEFAULT '',
    text_hash  TEXT NOT NULL DEFAULT '',          -- '' у постов без текста
    source_id  INTEGER,
    category   TEXT NOT NULL DEFAULT 'Общее',
    canonical_url TEXT NOT NULL DEFAULT '',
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
    updated_at INTEGER NOT NULL,
    reason     TEXT NOT NULL DEFAULT ''           -- почему поставлен 👎 (пусто — без объяснения)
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


def now():
    return int(time.time())


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _table_info(conn, name):
    return {row["name"]: row for row in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def _ensure_post_columns(conn):
    """Добавляет колонки в базы до универсальных источников.

    ``ALTER TABLE`` здесь намеренный: это безопасно для живой SQLite-базы и можно
    повторять при каждом открытии. Для возможности хранить не-Telegram записи один
    раз ослабляем старое NOT NULL у ``channel_id``; сами данные и id при этом копируются
    без изменений.
    """
    cols = _table_info(conn, "posts")
    if "source_id" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN source_id INTEGER")
    if "category" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN category TEXT NOT NULL DEFAULT 'Общее'")
    if "canonical_url" not in cols:
        # Только ALTER: живую таблицу posts не пересобираем и данные не трогаем,
        # кроме дозаполнения нового поля из уже сохранённого link.
        conn.execute("ALTER TABLE posts ADD COLUMN canonical_url TEXT NOT NULL DEFAULT ''")
        for post_id, link in conn.execute("SELECT id, link FROM posts WHERE link != ''").fetchall():
            canonical = normalize_url(link)
            if canonical:
                conn.execute("UPDATE posts SET canonical_url=? WHERE id=?", (canonical, post_id))
    cols = _table_info(conn, "posts")
    if cols.get("channel_id") and cols["channel_id"]["notnull"]:
        _rebuild_posts_with_nullable_channel(conn)


def _rebuild_posts_with_nullable_channel(conn):
    """Старый ``posts.channel_id`` был NOT NULL. SQLite не умеет снять это через ALTER,
    поэтому аккуратно пересоздаём только таблицу постов, сохраняя все строки и id.

    Дочерние таблицы продолжают ссылаться на имя ``posts``: исходную таблицу не
    переименовываем, а заменяем внутри транзакции с временно выключенной проверкой FK.
    """
    conn.commit()                              # PRAGMA foreign_keys нельзя менять внутри транзакции
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        conn.execute("""
            CREATE TABLE posts__source_migration (
                id         INTEGER PRIMARY KEY,
                channel_id INTEGER REFERENCES channels(id),
                msg_id     INTEGER NOT NULL,
                date       INTEGER NOT NULL,
                text       TEXT NOT NULL DEFAULT '',
                has_media  INTEGER NOT NULL DEFAULT 0,
                media_type TEXT NOT NULL DEFAULT '',
                fwd_from   TEXT NOT NULL DEFAULT '',
                link       TEXT NOT NULL DEFAULT '',
                text_hash  TEXT NOT NULL DEFAULT '',
                source_id  INTEGER,
                category   TEXT NOT NULL DEFAULT 'Общее',
                canonical_url TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                UNIQUE (channel_id, msg_id)
            )
        """)
        conn.execute("""
            INSERT INTO posts__source_migration
              (id, channel_id, msg_id, date, text, has_media, media_type, fwd_from, link, text_hash,
               source_id, category, canonical_url, created_at)
            SELECT id, channel_id, msg_id, date, text, has_media, media_type, fwd_from, link, text_hash,
                   source_id, category, canonical_url, created_at
            FROM posts
        """)
        conn.execute("DROP TABLE posts")
        conn.execute("ALTER TABLE posts__source_migration RENAME TO posts")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _ensure_post_indexes(conn):
    # ``posts_source_msg`` даёт idempotency для записей без channel_id: UNIQUE с NULL
    # в SQLite иначе разрешил бы бесконечное число одинаковых строк.
    conn.execute("CREATE INDEX IF NOT EXISTS posts_date ON posts(date)")
    conn.execute("CREATE INDEX IF NOT EXISTS posts_hash ON posts(text_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS posts_canonical_url ON posts(canonical_url)")
    conn.execute("CREATE INDEX IF NOT EXISTS posts_source_id ON posts(source_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS posts_source_msg ON posts(source_id, msg_id) "
                 "WHERE source_id IS NOT NULL")


def _ensure_label_columns(conn):
    """Мягко добавляет ``labels.reason`` в старые базы одним ALTER TABLE.

    Таблица не пересобирается: существующие метки получают пустую причину
    по DEFAULT. Повторные вызовы безопасны (проверка через PRAGMA).
    """
    if not _table_exists(conn, "labels"):
        return
    if "reason" not in _table_info(conn, "labels"):
        conn.execute("ALTER TABLE labels ADD COLUMN reason TEXT NOT NULL DEFAULT ''")


def _backfill_telegram_sources(conn):
    """Зеркалирует старые каналы в sources и связывает уже накопленные посты.

    INSERT OR IGNORE не перезаписывает вручную выбранные category/mode универсального
    источника, поэтому повторный запуск миграции безопасен.
    """
    conn.execute("""
        INSERT OR IGNORE INTO sources
          (kind, external_id, title, url, category, mode, cursor, config_json, added_at)
        SELECT 'telegram', CAST(id AS TEXT), title, '', ?, mode, CAST(last_msg_id AS TEXT), '{}', added_at
        FROM channels
    """, (DEFAULT_CATEGORY,))
    conn.execute("""
        UPDATE posts
        SET source_id=(SELECT s.id FROM sources s
                       WHERE s.kind='telegram' AND s.external_id=CAST(posts.channel_id AS TEXT))
        WHERE source_id IS NULL AND channel_id IS NOT NULL
    """)
    conn.execute("UPDATE posts SET category=? WHERE category IS NULL OR category=''", (DEFAULT_CATEGORY,))


def _migrate_schema(conn):
    _ensure_post_columns(conn)
    _ensure_post_indexes(conn)
    _ensure_label_columns(conn)
    _backfill_telegram_sources(conn)


def dedupe_digest_items(conn):
    """Для старых баз: убирает повторные строки (digest_id, post_id), оставляя самую первую.
    Возвращает число пар, в которых были дубли."""
    if not _table_exists(conn, "digest_items"):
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


def connect(path):
    """Открывает базу (создаёт при первом запуске), применяет схему и мягкие миграции."""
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
    _migrate_schema(conn)
    conn.commit()
    return conn


def _validate_mode(mode):
    if mode not in MODES:
        raise ValueError(f"mode должен быть одним из {MODES}, а не {mode!r}")


def _validate_kind(kind):
    if kind not in SOURCE_KINDS:
        raise ValueError(f"kind должен быть одним из {SOURCE_KINDS}, а не {kind!r}")


def _config_json(value):
    if isinstance(value, str):
        return value
    return json.dumps({} if value is None else value, ensure_ascii=False)


def _source_row(conn, source_id):
    return conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()


def upsert_source(conn, kind, external_id, title=None, url=None, category=None, mode=None, cursor=None, config_json=None):
    """Создаёт или точечно обновляет источник и возвращает его integer id.

    У полей со значением ``None`` при обновлении сохраняется прежнее значение. Так
    сборщик может двигать только cursor, не затирая вручную заданную категорию.
    ``config_json`` принимает готовую JSON-строку либо обычный сериализуемый объект.
    """
    kind = str(kind or "").strip().lower()
    external_id = str(external_id if external_id is not None else "").strip()
    _validate_kind(kind)
    if not external_id:
        raise ValueError("external_id источника не может быть пустым")
    if mode is not None:
        _validate_mode(mode)
    existing = conn.execute("SELECT * FROM sources WHERE kind=? AND external_id=?", (kind, external_id)).fetchone()
    if existing is None:
        cur = conn.execute(
            "INSERT INTO sources (kind, external_id, title, url, category, mode, cursor, config_json, added_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (kind, external_id, str(title or external_id), "" if url is None else str(url),
             str(category or DEFAULT_CATEGORY), mode or "core", "" if cursor is None else str(cursor),
             _config_json(config_json), now()))
        source_id = cur.lastrowid
    else:
        sets, args = [], []
        for column, value in (("title", title), ("url", url), ("category", category),
                              ("mode", mode), ("cursor", cursor)):
            if value is not None:
                sets.append(f"{column}=?")
                args.append(str(value) if column != "mode" else value)
        if config_json is not None:
            sets.append("config_json=?")
            args.append(_config_json(config_json))
        if sets:
            conn.execute(f"UPDATE sources SET {', '.join(sets)} WHERE id=?", [*args, existing["id"]])
        source_id = existing["id"]
    conn.commit()
    return source_id


def sources(conn, kinds=None, modes=None, category=None):
    """Источники с необязательными фильтрами по kind, mode и точной категории."""
    sql, where, args = "SELECT * FROM sources", [], []
    for column, values in (("kind", kinds), ("mode", modes)):
        if values:
            if isinstance(values, str):
                values = (values,)
            values = tuple(values)
            where.append(f"{column} IN ({','.join('?' for _ in values)})")
            args.extend(values)
    if category is not None:
        where.append("category=?")
        args.append(category)
    if where:
        sql += " WHERE " + " AND ".join(where)
    return conn.execute(sql + " ORDER BY title COLLATE NOCASE, id", args).fetchall()


def categories(conn, active_only=False):
    """Отсортированные названия категорий, используемых источниками.

    ``active_only=True`` оставляет только незаглушенные источники: именно их
    категории показываются во вкладках бота. По умолчанию список остаётся
    полным, чтобы страница выбора могла редактировать и заглушенные источники.
    """
    if active_only:
        # Для Telegram-зеркала режим канала — источник истины; у обычного
        # источника channels нет, поэтому используется его собственный mode.
        sql = ("SELECT DISTINCT s.category FROM sources s "
               "LEFT JOIN channels c ON s.kind='telegram' AND c.id=CAST(s.external_id AS INTEGER) "
               "WHERE s.category != '' AND s.mode != 'muted' AND COALESCE(c.mode, s.mode) != 'muted'")
    else:
        sql = "SELECT DISTINCT category FROM sources WHERE category != ''"
    sql += " ORDER BY category COLLATE NOCASE"
    return [row[0] for row in conn.execute(sql).fetchall()]


def active_categories(conn):
    """Категории только активных источников для клавиатуры бота.

    Категории хранятся в небольшой таблице ``sources``; не сканируем posts
    при каждом выпуске и каждом нажатии на вкладку.
    """
    names = {}
    for name in categories(conn, active_only=True):
        clean = str(name or "").strip()
        if clean:
            names[clean.casefold()] = clean
    return sorted(names.values(), key=lambda value: (value.casefold(), value))


def set_source_cursor(conn, source_id, cursor):
    """Ставит курсор источника (он не обязательно числовой, поэтому не сравнивается)."""
    conn.execute("UPDATE sources SET cursor=? WHERE id=?", ("" if cursor is None else str(cursor), source_id))
    conn.commit()


def set_source_mode(conn, source_id, mode):
    _validate_mode(mode)
    conn.execute("UPDATE sources SET mode=? WHERE id=?", (mode, source_id))
    conn.commit()


def set_source_category(conn, source_id, category):
    conn.execute("UPDATE sources SET category=? WHERE id=?", (str(category or DEFAULT_CATEGORY), source_id))
    conn.commit()


def _ensure_telegram_source(conn, channel):
    """Синхронизирует техническое зеркало Telegram-канала без отдельного commit."""
    external_id = str(channel["id"])
    conn.execute("""
        INSERT INTO sources (kind, external_id, title, url, category, mode, cursor, config_json, added_at)
        VALUES ('telegram', ?, ?, '', ?, ?, ?, '{}', ?)
        ON CONFLICT(kind, external_id) DO UPDATE SET
            title=excluded.title, mode=excluded.mode, cursor=excluded.cursor
    """, (external_id, channel["title"], DEFAULT_CATEGORY, channel["mode"],
          str(channel["last_msg_id"]), channel["added_at"]))
    return conn.execute("SELECT id, category FROM sources WHERE kind='telegram' AND external_id=?", (external_id,)).fetchone()


def upsert_channel(conn, tg_id, title=None, username=None, mode=None, category=None):
    """Регистрирует канал, если его ещё нет, и обновляет только переданные поля. Возвращает id канала.

    ``category`` необязателен и относится к техническому Telegram-источнику;
    старый вызов без него не меняет сохранённую категорию.
    """
    if mode is not None:
        _validate_mode(mode)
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
    channel = conn.execute("SELECT * FROM channels WHERE id=?", (tg_id,)).fetchone()
    _ensure_telegram_source(conn, channel)
    if category is not None:
        conn.execute("UPDATE sources SET category=? WHERE kind='telegram' AND external_id=?",
                     (str(category or DEFAULT_CATEGORY).strip() or DEFAULT_CATEGORY, str(tg_id)))
    conn.commit()
    return tg_id


def channels(conn, modes=None):
    """Каналы в базе; modes ограничивает выбор, например ('core', 'peripheral')."""
    sql, args = "SELECT * FROM channels", []
    if modes:
        if isinstance(modes, str):
            modes = (modes,)
        sql += f" WHERE mode IN ({','.join('?' for _ in modes)})"
        args = list(modes)
    return conn.execute(sql + " ORDER BY title", args).fetchall()


def set_mode(conn, channel_id, mode):
    """Меняет режим одного канала (core / peripheral / muted) и его Telegram-source."""
    _validate_mode(mode)
    conn.execute("UPDATE channels SET mode=? WHERE id=?", (mode, channel_id))
    channel = conn.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
    if channel is not None:
        _ensure_telegram_source(conn, channel)
    conn.commit()


def last_msg_id(conn, channel_id):
    row = conn.execute("SELECT last_msg_id FROM channels WHERE id=?", (channel_id,)).fetchone()
    return row[0] if row else 0


def set_last_msg_id(conn, channel_id, msg_id):
    """Сдвигает отметку только вперёд и синхронизирует cursor Telegram-источника."""
    conn.execute("UPDATE channels SET last_msg_id=MAX(last_msg_id, ?) WHERE id=?", (msg_id, channel_id))
    channel = conn.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
    if channel is not None:
        _ensure_telegram_source(conn, channel)
    conn.commit()


def _resolve_canonical(explicit, link):
    """Явно переданный canonical_url нормализуем (не-URL значение как есть); иначе — из link."""
    if explicit:
        text = str(explicit).strip()
        return normalize_url(text) or text
    return normalize_url(link or "")


def _post_item_parts(entry):
    """(post, text_hash[, canonical_url]) или просто post → (post, text_hash, явный canonical)."""
    if isinstance(entry, (tuple, list)):
        post = entry[0] if entry else None
        text_hash = entry[1] if len(entry) > 1 else ""
        explicit = entry[2] if len(entry) > 2 else None
    else:
        post, text_hash, explicit = entry, "", None
    if not explicit:
        explicit = getattr(post, "canonical_url", None) or getattr(post, "canonical", None)
    return post, text_hash, explicit


def add_posts(conn, items):
    """items: [(post, text_hash), …] одной транзакцией. Возвращает число новых; повторы не считаются.

    Третий элемент кортежа или атрибут ``post.canonical_url`` необязателен: иначе
    canonical_url вычисляется из ``post.link``. Старый Telegram API сохранён полностью;
    новые записи дополнительно получают source_id соответствующего Telegram-источника.
    """
    items = [_post_item_parts(entry) for entry in items]
    if not items:
        return 0
    source_data = {}
    for channel_id in {p.channel_id for p, _, _ in items}:
        channel = conn.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
        if channel is not None:
            source = conn.execute("SELECT id, category FROM sources WHERE kind='telegram' AND external_id=?",
                                  (str(channel_id),)).fetchone()
            if source is None:
                source = _ensure_telegram_source(conn, channel)
            source_data[channel_id] = (source["id"], source["category"])
    rows = [
        (p.channel_id, p.msg_id, p.date, p.text, int(p.has_media), p.media_type, p.fwd_from, p.link,
         h, source_data.get(p.channel_id, (None, DEFAULT_CATEGORY))[0],
         source_data.get(p.channel_id, (None, DEFAULT_CATEGORY))[1],
         _resolve_canonical(explicit, p.link), now())
        for p, h, explicit in items
    ]
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO posts (channel_id, msg_id, date, text, has_media, media_type, fwd_from, link, "
        "text_hash, source_id, category, canonical_url, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    inserted = conn.total_changes - before
    conn.commit()
    return inserted


def _item_value(item, *names, default=None):
    """Берёт поле из dict/sqlite.Row/объекта. Небольшая гибкость удобна для будущих collectors."""
    if isinstance(item, Mapping):
        for name in names:
            if name in item:
                return item[name]
    else:
        # sqlite3.Row не является Mapping во всех версиях Python.
        keys = getattr(item, "keys", None)
        if callable(keys):
            available = set(keys())
            for name in names:
                if name in available:
                    return item[name]
        for name in names:
            if hasattr(item, name):
                return getattr(item, name)
    return default


def _source_msg_id(value):
    """SQLite posts.msg_id остаётся INTEGER; строковый GUID превращаем в стабильный 63-bit id."""
    try:
        parsed = int(value)
        if -(1 << 63) <= parsed < (1 << 63):
            return parsed
    except (TypeError, ValueError):
        pass
    digest = hashlib.sha256(str(value).encode("utf-8", "replace")).digest()
    result = int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)
    return result or 1


def _item_timestamp(value):
    if value is None:
        return now()
    if isinstance(value, datetime):
        return int(value.timestamp())
    try:
        return int(float(value))
    except (TypeError, ValueError):
        try:
            return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
        except ValueError:
            return now()


def _source_post_row(item, source, source_id, channel_id=None):
    """Один универсальный item → строка posts.

    Поддерживаются словари/объекты с msg_id (или id/external_id/guid), date, text,
    link и необязательными media полями. Для краткого tuple допустим порядок
    (msg_id, date, text, link[, text_hash]).
    """
    hash_override = None
    if isinstance(item, (tuple, list)) and not isinstance(item, (str, bytes)):
        values = list(item)
        # Удобный аналог старого add_posts: (item, text_hash).
        if len(values) == 2 and (isinstance(values[0], Mapping) or hasattr(values[0], "msg_id")):
            item, hash_override = values
        else:
            item = {
                "msg_id": values[0] if len(values) > 0 else None,
                "date": values[1] if len(values) > 1 else None,
                "text": values[2] if len(values) > 2 else "",
                "link": values[3] if len(values) > 3 else "",
                "text_hash": values[4] if len(values) > 4 else "",
                "canonical_url": values[5] if len(values) > 5 else "",
            }
    link = _item_value(item, "link", "url", default="") or ""
    text = _item_value(item, "text", default=None)
    if text is None:
        text = _item_value(item, "summary", "title", default="")
    date = _item_timestamp(_item_value(item, "date", "published_at", "created_at", "timestamp"))
    external = _item_value(item, "msg_id", "external_id", "guid", "item_id", "id", default=None)
    if external is None or external == "":
        external = link or f"{date}:{text}"
    return (
        channel_id, _source_msg_id(external), date, str(text or ""),
        int(bool(_item_value(item, "has_media", default=False))),
        str(_item_value(item, "media_type", default="") or ""),
        str(_item_value(item, "fwd_from", default="") or ""), str(link),
        str(_item_value(item, "text_hash", "hash", default=hash_override) or hash_override or ""), source_id,
        str(_item_value(item, "category", default=None) or source["category"] or DEFAULT_CATEGORY),
        _resolve_canonical(_item_value(item, "canonical_url", "canonical", default=None), link), now(),
    )


def add_source_posts(conn, source_id, items):
    """Добавляет записи универсального источника и возвращает число действительно новых.

    У не-Telegram источника channel_id остаётся NULL. Уникальность обеспечивается
    (source_id, msg_id), поэтому повторный RSS/HTTP проход безопасен и не зависит от
    поведения NULL в старом UNIQUE(channel_id, msg_id).
    """
    items = list(items)
    if not items:
        return 0
    source = _source_row(conn, source_id)
    if source is None:
        raise ValueError(f"источник {source_id!r} не найден")
    source_for_rows = dict(source)               # sqlite.Row неизменяем
    channel_id = None
    if source_for_rows["kind"] == "telegram":
        try:
            candidate = int(source_for_rows["external_id"])
        except (TypeError, ValueError):
            candidate = None
        if candidate is not None and conn.execute("SELECT 1 FROM channels WHERE id=?", (candidate,)).fetchone():
            channel_id = candidate
    rows = [_source_post_row(item, source_for_rows, source_id, channel_id=channel_id) for item in items]
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO posts (channel_id, msg_id, date, text, has_media, media_type, fwd_from, link, "
        "text_hash, source_id, category, canonical_url, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    inserted = conn.total_changes - before
    conn.commit()
    return inserted


def duplicate_of(conn, text_hash, since=None, canonical_url=""):
    """Уже виденный дубль за окно since (если задано) или None.

    Дубль — совпадение по text_hash или (если передан canonical_url) по нему.
    canonical_url нормализуем перед поиском; значение как есть тоже учитываем,
    чтобы совпадение не зависело от того, в каком виде его передали.
    """
    clauses, args = [], []
    if text_hash:
        clauses.append("text_hash=?")
        args.append(text_hash)
    if canonical_url:
        values = []
        for value in (normalize_url(canonical_url), str(canonical_url).strip()):
            if value and value not in values:
                values.append(value)
        if values:
            clauses.append(f"canonical_url IN ({','.join('?' for _ in values)})")
            args.extend(values)
    if not clauses:
        return None
    sql = "SELECT channel_id, msg_id FROM posts WHERE (" + " OR ".join(clauses) + ")"
    if since is not None:
        sql += " AND date >= ?"
        args.append(since)
    return conn.execute(sql + " LIMIT 1", args).fetchone()


# Во всех читателях постов используем LEFT JOIN: старые записи с одним channel_id и
# новые записи с одним source_id живут рядом. category источника заменяет дефолтное
# «Общее» у поста, но явная индивидуальная категория поста остаётся сильнее.
_POST_COLUMNS = """
    p.id, p.channel_id, p.msg_id, p.date, p.text, p.has_media, p.media_type,
    p.fwd_from, p.link, p.text_hash, p.source_id, p.canonical_url, p.created_at
"""
_POST_SOURCE_COLUMNS = """
    COALESCE(s.title, c.title) AS channel_title,
    COALESCE(s.kind, CASE WHEN c.id IS NOT NULL THEN 'telegram' ELSE '' END) AS source_kind,
    COALESCE(NULLIF(p.category, 'Общее'), s.category, p.category, 'Общее') AS category,
    COALESCE(s.mode, c.mode, 'core') AS channel_mode
"""
_POST_SOURCE_JOINS = """
    LEFT JOIN channels c ON c.id = p.channel_id
    LEFT JOIN sources s ON s.id = p.source_id
"""


def unscored(conn, profile_version, since, limit=500):
    """Посты не старше since, ещё не оценённые в этой версии профиля, по активным источникам."""
    return conn.execute(
        "SELECT " + _POST_COLUMNS + ", " + _POST_SOURCE_COLUMNS + " FROM posts p " + _POST_SOURCE_JOINS +
        " LEFT JOIN scores sc ON sc.post_id = p.id AND sc.profile_version = ? "
        "WHERE sc.post_id IS NULL AND COALESCE(s.mode, c.mode, 'core') != 'muted' "
        "AND p.date >= ? ORDER BY p.date, p.id LIMIT ?",
        (profile_version, since, limit)).fetchall()


def add_scores(conn, rows):
    """rows: [(post_id, profile_version, score, topic, summary, model, provider), …]"""
    conn.executemany(
        "INSERT OR REPLACE INTO scores (post_id, profile_version, score, topic, summary, model, provider, "
        "created_at) VALUES (?,?,?,?,?,?,?,?)", [r + (now(),) for r in rows])
    conn.commit()


class _PostByMessageId(int):
    """post_id как int, который дополнительно отдаёт поля digest_items по имени.

    ``find_post_by_message_id`` нужен прежде всего как готовый post_id для
    ``set_label_reason``; доступ по ключу (``result["post_id"]``) оставлен
    для читателей, ожидающих строку таблицы.
    """

    def __new__(cls, post_id, message_id=None, digest_id=None, kind=None):
        obj = super().__new__(cls, int(post_id))
        obj._data = {"post_id": int(post_id), "message_id": message_id,
                     "digest_id": digest_id, "kind": kind}
        obj.post_id = int(post_id)
        obj.message_id = message_id
        obj.digest_id = digest_id
        obj.kind = kind
        return obj

    @property
    def id(self):
        return int(self)

    def __getitem__(self, key):
        if isinstance(key, str):
            if key == "id":
                return int(self)
            try:
                return self._data[key]
            except KeyError:
                raise IndexError(key) from None
        values = tuple(self._data[name] for name in ("post_id", "message_id", "digest_id", "kind"))
        return values[key]

    def keys(self):
        return list(self._data.keys())

    def get(self, key, default=None):
        if key == "id":
            return int(self)
        return self._data.get(key, default)


def set_label(conn, post_id, label, source="digest"):
    """Ставит или меняет метку поста (1 = 👍, -1 = 👎).

    Смена 👎 → 👍 сбрасывает причину дизлайка: у лайка объяснения нет.
    """
    if label not in (-1, 1):
        raise ValueError(f"метка должна быть 1 или -1, а не {label!r}")
    _ensure_label_columns(conn)
    t = now()
    conn.execute(
        "INSERT INTO labels (post_id, label, source, created_at, updated_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(post_id) DO UPDATE SET label=excluded.label, updated_at=excluded.updated_at, "
        "reason=CASE WHEN excluded.label = 1 THEN '' ELSE labels.reason END",
        (post_id, label, source, t, t))
    conn.commit()


def set_label_reason(conn, post_id, reason, source="digest"):
    """Сохраняет причину дизлайка, при отсутствии метки ставит 👎.

    Причина нормализуется в одну строку (пробелы/переносы — в один пробел)
    и обрезается до 200 символов. Возвращает сохранённый текст.
    """
    _ensure_label_columns(conn)
    cleaned = " ".join(str(reason or "").split())[:200]
    t = now()
    conn.execute(
        "INSERT INTO labels (post_id, label, source, reason, created_at, updated_at) "
        "VALUES (?, -1, ?, ?, ?, ?) "
        "ON CONFLICT(post_id) DO UPDATE SET label=-1, reason=excluded.reason, "
        "updated_at=excluded.updated_at",
        (post_id, source, cleaned, t, t))
    conn.commit()
    return cleaned


def find_post_by_message_id(conn, message_id):
    """post_id карточки дайджеста по message_id сообщения бота или None.

    Несколько постов одной склейки могут делить message_id; тогда самый
    свежий выпуск и первая (основная) строка карточки в нём побеждают.
    """
    if message_id is None:
        return None
    try:
        message_id = int(message_id)
    except (TypeError, ValueError):
        return None
    row = conn.execute(
        "SELECT post_id, message_id, digest_id, kind FROM digest_items "
        "WHERE message_id=? ORDER BY digest_id DESC, rowid ASC LIMIT 1", (message_id,)).fetchone()
    if row is None:
        return None
    try:
        return _PostByMessageId(row["post_id"], row["message_id"], row["digest_id"], row["kind"])
    except (IndexError, KeyError, TypeError):
        return _PostByMessageId(row[0], row[1], row[2], row[3])


def labels(conn, limit=200):
    """Последние метки вместе с текстом поста: примеры для промпта и материал для статистики."""
    _ensure_label_columns(conn)
    return conn.execute(
        "SELECT l.post_id, l.label, l.source, l.updated_at, p.text, p.link, " + _POST_SOURCE_COLUMNS + ", l.reason" +
        " FROM labels l JOIN posts p ON p.id = l.post_id " + _POST_SOURCE_JOINS +
        " ORDER BY l.updated_at DESC, l.post_id DESC LIMIT ?", (limit,)).fetchall()


def labels_by_sign(conn, label, limit=5):
    """Последние limit меток одного знака (1 = 👍, -1 = 👎) вместе с текстом поста."""
    _ensure_label_columns(conn)
    return conn.execute(
        "SELECT l.post_id, l.label, l.source, l.updated_at, p.text, p.link, " + _POST_SOURCE_COLUMNS + ", l.reason" +
        " FROM labels l JOIN posts p ON p.id = l.post_id " + _POST_SOURCE_JOINS +
        " WHERE l.label = ? ORDER BY l.updated_at DESC, l.post_id DESC LIMIT ?", (label, limit)).fetchall()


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


def delete_meta(conn, key):
    """Удаляет настройку из meta (get_meta после этого вернёт default)."""
    conn.execute("DELETE FROM meta WHERE key=?", (key,))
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


_POST_CATEGORY_SQL = "COALESCE(NULLIF(p.category, 'Общее'), s.category, p.category, 'Общее')"


def candidates(conn, profile, since, low=None, category=None, include_shown=False,
               active_only=False, limit=None):
    """Оценённые посты текущей версии профиля не старше since.

    По умолчанию сохраняется старое поведение: только ещё непоказанные посты
    без меток, с нижней границей балла на 2 ниже порога. ``category`` фильтр
    по эффективной категории, ``include_shown=True`` нужен для просмотра
    вкладки (включая digest_items и labels), ``active_only=True`` исключает
    заглушенные источники, а ``limit`` ограничивает число строк.
    """
    sql = ("SELECT p.id, p.channel_id, p.source_id, p.text, p.link, p.date, p.canonical_url, "
           "sc.score, sc.topic, sc.summary, " + _POST_SOURCE_COLUMNS +
           " FROM scores sc JOIN posts p ON p.id = sc.post_id " + _POST_SOURCE_JOINS +
           " WHERE sc.profile_version = ? AND p.date >= ? AND sc.score >= ?")
    args = [profile["version"], since, profile["threshold"] - 2 if low is None else low]
    if not include_shown:
        sql += " AND p.id NOT IN (SELECT post_id FROM digest_items) AND p.id NOT IN (SELECT post_id FROM labels)"
    if active_only:
        sql += " AND COALESCE(s.mode, 'core') != 'muted' AND COALESCE(c.mode, 'core') != 'muted'"
    if category is not None:
        sql += " AND TRIM(" + _POST_CATEGORY_SQL + ") = TRIM(?)"
        args.append(category)
    sql += " ORDER BY sc.score DESC, p.date DESC"
    if limit is not None:
        sql += " LIMIT ?"
        args.append(max(0, int(limit)))
    return conn.execute(sql, args).fetchall()


def tab_candidates(conn, profile, since, category=None, limit=10):
    """Оценённые свежие посты для просмотра вкладки, включая уже показанные.

    В отличие от обычного ``candidates`` это чтение не исключает ``digest_items``
    и метки: вкладка — просмотр архива за окно, а не следующий выпуск.
    ``category=None`` означает вкладку «Всё»; заглушенные источники не показываются.
    """
    if profile is None:
        row = conn.execute("SELECT MAX(profile_version) FROM scores").fetchone()
        version = row[0] if row and row[0] is not None else -1
        profile = {"version": version, "threshold": 0}
    return candidates(conn, profile, since, low=0, category=category,
                      include_shown=True, active_only=True, limit=limit)


def prune_old_posts(conn, keep_days=60, now=None):
    """Удаляет старые посты без 👍/👎 и их scores/digest_items одной транзакцией.

    Сохранённые человеком метки — долгосрочные примеры для профиля, поэтому связанные с
    ними старые посты принципиально не затрагиваются.
    """
    try:
        keep_days = int(keep_days)
    except (TypeError, ValueError):
        raise ValueError("keep_days должен быть целым числом") from None
    if keep_days < 0:
        raise ValueError("keep_days не может быть отрицательным")
    timestamp = int(time.time()) if now is None else int(now)
    cutoff = timestamp - keep_days * 86400
    selected = "SELECT p.id FROM posts p LEFT JOIN labels l ON l.post_id=p.id WHERE p.date < ? AND l.post_id IS NULL"
    with conn:
        count = conn.execute(f"SELECT COUNT(*) FROM ({selected})", (cutoff,)).fetchone()[0]
        if count:
            conn.execute(f"DELETE FROM scores WHERE post_id IN ({selected})", (cutoff,))
            conn.execute(f"DELETE FROM digest_items WHERE post_id IN ({selected})", (cutoff,))
            conn.execute(f"DELETE FROM posts WHERE id IN ({selected})", (cutoff,))
    return count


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
